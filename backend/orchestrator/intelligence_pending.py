"""Revisit outstanding proposals, including those created before graph-backed review."""

import json

from psycopg.types.json import Jsonb
from pydantic import ValidationError

import feedback as capture
import feedback_trace
import graph_projects
import intelligence
import intelligence_followup as followup
import intelligence_work
import intelligence_work_feedback as feedback
import work_resolution
from intelligence_context import json_for
from llm_helpers import LLMEmptyContentError, LLMOutputExhaustedError
from llm_policy import LLMRequestRejected


@feedback_trace.operation('pending_review')
def review_next(run, *, targeted=False):
    owner = run["user_email"]
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        if targeted:
            cur.execute(
                f"""SELECT * FROM {graph_projects.PROPOSALS}
                        WHERE user_email=%s AND proposal_id=%s AND kind IN ('task','event')
                          AND (status='pending' OR (kind='task' AND status='accepted'))""",
                (owner, run["proposal_id"]),
            )
        else:
            cur.execute(
                f"""SELECT * FROM {graph_projects.PROPOSALS} WHERE user_email=%s AND status='pending'
                AND kind IN ('task','event') AND created_at<=%s
                AND (work_reviewed_at IS NULL OR work_reviewed_at<%s)
                ORDER BY work_reviewed_at NULLS FIRST,created_at,proposal_id LIMIT 1""",
                (owner, run["cutoff"], run["cutoff"]),
            )
        proposal = cur.fetchone()
        accepted = proposal and proposal["status"] == "accepted"
        task = followup.active_task(cur, owner, proposal) if accepted else None
        if not proposal or (accepted and not task):
            if targeted:
                followup.finish(cur, run, "closed")
                conn.commit()
                return True
            return False
        arrivals = followup.sources(cur, run) if targeted else []
        facts = followup.facts(cur, run) if targeted else []
        ids = list({e["source_id"] for e in proposal["evidence"]})
        cur.execute(
            "SELECT * FROM intelligence_sources WHERE source_id=ANY(%s) AND (owner_email IS NULL OR owner_email=%s)",
            (ids, owner),
        )
        sources = {r["source_id"]: r for r in cur.fetchall()}
        rows = []
        stale = len(sources) != len(ids)
        for e in proposal["evidence"]:
            row = sources.get(e["source_id"])
            if not row or not intelligence._current(cur, row, owner):
                stale = True
                break
            part = e["part"]
            rows.append(
                {
                    **row,
                    "part": part,
                    "ref": f"{row['source_id']}:{part}",
                    "actionable": False,
                    "text": row["payload"]["text"][part * intelligence.CHUNK_SIZE :][
                        : intelligence.CHUNK_SIZE + 400
                    ],
                }
            )
        arrivals = [r for r in arrivals if r["source_id"] not in ids]
        if targeted and (
            stale or (not arrivals and (accepted or (run["arrivals"] and not run["knowledge_ids"])))
        ):
            followup.finish(cur, run, "stale")
            conn.commit()
            return True
    if accepted:
        return followup.review_task(run, proposal, task, rows, arrivals)
    candidate = {
        **proposal["payload"],
        "proposal_id": proposal["proposal_id"],
        "evidence": proposal["evidence"],
    }
    outcome, decision = "stale", candidate
    context = {}
    review_key = None
    prediction = None
    if not stale:
        context = intelligence.context_for(
            owner, rows + arrivals, candidate["statement"], work_graph=True
        )
        if facts:
            pinned = {k["knowledge_id"] for k in facts}
            context["knowledge"] = facts + [
                k for k in context["knowledge"] if k["knowledge_id"] not in pinned
            ]
        if arrivals:
            extra = {r["ref"]: r for r in arrivals}
            context["graph_sources"] = arrivals + [
                r for r in context["graph_sources"] if r["ref"] not in extra
            ]
        review_key = intelligence.key(
            "work-review-v5",
            candidate["statement"],
            candidate.get("event_date"),
            json_for(
                [
                    (r["source_id"], r["fingerprint"], r.get("project_id"))
                    for r in rows + context["graph_sources"]
                ]
            ),
            json_for([(t["todo_id"], t["updated_at"], t["status"]) for t in context["tasks"]]),
            json_for([(p["project_id"], p["version"]) for p in context["projects"]]),
            json_for(
                [
                    (k["knowledge_id"], k["updated_at"], k["deleted_at"])
                    for k in context["knowledge"]
                ]
            ),
            json_for([(r["id"], r.get("record_date"), r["title"]) for r in context["related"]]),
            json_for([(p["identity_id"], p["contact_id"]) for p in context["people"]]),
            candidate.get("event_date")
            and candidate["event_date"] < intelligence.utcnow().date().isoformat(),
        )
        outcome = "unchanged"
        if review_key != proposal.get("work_review_key"):
            try:
                outcome, decision = intelligence_work.review(
                    candidate, rows, context, now=intelligence.utcnow(), owner=owner
                )
                prediction = decision.get("_work_prediction")
                if targeted and outcome == "event" and not arrivals:
                    # A learned fact alone cannot create a new attendance proposal.
                    outcome = "uncertain"
                if outcome in {
                    "irrelevant",
                    "cancelled",
                } and not intelligence_work.dismissal_supported(candidate, outcome, decision, rows):
                    outcome = "uncertain"
                candidates = arrivals if targeted else context["graph_sources"]
                if (
                    (targeted or (prediction or {}).get("check_resolution"))
                    and proposal["kind"] == "task"
                    and outcome in {"owner_task", "tracked_dependency", "uncertain"}
                    and any(r["kind"] == "message" for r in candidates)
                ):
                    import intelligence_model

                    check = dict(candidate)
                    intelligence_model._review_resolved_request(check, rows, context, owner=owner)
                    proof = check.get("verified_resolution")
                    if proof:
                        later = next(
                            (
                                r
                                for r in candidates
                                if r["kind"] == "message"
                                and r["entity_id"] == proof["message_id"]
                                and proof["quote"] in r["text"]
                            ),
                            None,
                        )
                        if later:
                            citation = intelligence.evidence_for(
                                {
                                    "kind": "complete",
                                    "evidence": [{"ref": later["ref"], "quote": proof["quote"]}],
                                },
                                [later],
                            )
                            outcome = "resolved"
                            decision = {**check, "work_basis": outcome, "review_evidence": citation}
            except (
                ValidationError,
                json.JSONDecodeError,
                LLMEmptyContentError,
                LLMOutputExhaustedError,
            ):
                outcome = "uncertain"
                review_key = None
            except LLMRequestRejected as exc:
                if exc.code != "context_length_exceeded":
                    raise
                outcome = "uncertain"
                review_key = None
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        if not targeted:
            cur.execute(
                """SELECT 1 FROM intelligence_runs WHERE run_id=%s AND user_email=%s AND
                        lease_token=%s AND lease_until>now() FOR UPDATE""",
                (run["run_id"], owner, run["lease_token"]),
            )
            if not cur.fetchone():
                raise ValueError("lease_expired")
        cur.execute(
            f"""SELECT v.* FROM {graph_projects.PENDING_PROPOSALS}
            WHERE v.proposal_id=%s AND v.user_email=%s FOR UPDATE OF locked""",
            (proposal["proposal_id"], owner),
        )
        live_proposal = cur.fetchone()
        if targeted:
            changed = not live_proposal or any(
                live_proposal[k] != proposal[k]
                for k in ("payload", "evidence", "work_reviewed_at", "work_review_key")
            )
            if (
                changed
                or followup.facts(cur, run) != facts
                or any(
                    not followup.routing_refs(cur, owner, r).intersection(run["subjects"])
                    for r in arrivals
                )
                or any(not intelligence._current(cur, r, owner) for r in rows + arrivals)
            ):
                followup.finish(cur, run, "stale")
                conn.commit()
                return True
        if not live_proposal or live_proposal["status"] != "pending":
            if targeted:
                followup.finish(cur, run, "closed")
                conn.commit()
            return True
        proof = decision.get("review_evidence", [])
        all_rows = rows + context.get("graph_sources", [])
        proof_ids = {e["source_id"] for e in proof}
        live = {
            r["source_id"]
            for r in all_rows
            if r["source_id"] in proof_ids and intelligence._current(cur, r, owner)
        }
        if proof_ids != live:
            outcome = "uncertain"
            review_key = None
        if any(not intelligence._current(cur, r, owner) for r in rows):
            outcome = "stale"
        expire = outcome in ("irrelevant", "duplicate", "stale")
        if outcome == "duplicate":
            duplicate = decision["duplicate_id"]
            graph_projects.bind(cur, owner)
            cur.execute(
                f"""SELECT EXISTS(SELECT 1 FROM events WHERE id=%s AND NOT is_cancelled)
                OR EXISTS(SELECT 1 FROM todos t JOIN {graph_projects.RECORDS} r ON r.kind='task' AND r.record_id=t.todo_id
                    WHERE t.todo_id=%s AND (t.analysis_owner IS NULL OR t.analysis_owner=%s)
                    AND (r.owner_email IS NULL OR r.owner_email=%s))
                OR EXISTS(SELECT 1 FROM {graph_projects.PROPOSALS} WHERE proposal_id=%s AND user_email=%s
                    AND status='pending' AND proposal_id<>%s) AS present""",
                (duplicate, duplicate, owner, owner, duplicate, owner, proposal["proposal_id"]),
            )
            expire = cur.fetchone()["present"]
        if outcome in {"resolved", "cancelled", "owner_task", "tracked_dependency"}:
            verified = work_resolution.proposal_proof(cur, owner, decision, all_rows, rows)
            if verified:
                expire = True
                proof = verified
            elif outcome in {"resolved", "cancelled"}:
                review_key = None
                outcome = "uncertain"
        if targeted and not followup.finish(cur, run, outcome):
            conn.commit()
            return True
        if prediction and review_key and outcome != "stale":
            feedback.record(
                cur,
                owner,
                proposal["proposal_id"],
                "followup" if targeted else "scheduled",
                prediction,
            )
        if outcome == "event":
            changed = any(
                candidate.get(k) != decision.get(k) for k in ("kind", "event_date", "event_time")
            )
            if changed:
                intelligence._save_proposal(cur, owner, decision)
                expire = True
        if outcome in ("owner_task", "tracked_dependency", "event") and not expire:
            followup.register(cur, owner, proposal["proposal_id"], candidate, decision["evidence"])
            cur.execute(
                f"UPDATE {graph_projects.PROPOSALS} SET reason=%s,evidence=%s WHERE proposal_id=%s",
                (decision["reason"], Jsonb(decision["evidence"]), proposal["proposal_id"]),
            )
        cur.execute(
            f"""UPDATE {graph_projects.PROPOSALS} SET work_reviewed_at=%s,work_review_key=%s,
            status=CASE WHEN %s THEN 'expired' ELSE status END,
            resolved_at=CASE WHEN %s THEN now() ELSE resolved_at END,
            resolution_evidence=CASE WHEN %s THEN %s ELSE resolution_evidence END WHERE proposal_id=%s""",
            (
                run["cutoff"],
                review_key,
                expire,
                expire,
                expire,
                Jsonb(proof),
                proposal["proposal_id"],
            ),
        )
        if not expire:
            capture.origin(cur, owner, proposal["proposal_id"], review=True)
        conn.commit()
        intelligence.logger.info(
            "[work_resolution] stage=commit lane=%s result=%s expired=%s proof_count=%d",
            "targeted" if targeted else "pending",
            outcome,
            expire,
            len(proof),
        )
        return True
