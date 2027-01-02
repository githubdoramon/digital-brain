"""Private, owner-authored examples. No feedback is fed back to a model."""

import json
from uuid import UUID

from fastapi import HTTPException
from psycopg.types.json import Jsonb

import feedback_trace as trace
import graph_projects
import work_decisions
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
PROPOSALS = {"task", "task_change", "event"}


def fields(row, names):
    return {k: row[k] for k in names.split() if k in row}


def proposal_snapshot(row, visit=False):
    if visit:
        return fields(
            row,
            "suggested_title suggested_summary timezone start_at end_at place_id place_name suggested_contact_ids "
            "reason evidence confidence duration_minutes event_update selected_place_candidate_id",
        )
    return fields(row, "kind payload reason evidence")


def version(row, visit=False):
    return trace.digest(proposal_snapshot(row, visit))


def origin(cur, owner, ident, *, visit=False, review=False):
    refs = trace.calls()
    if not refs:
        return
    if review:
        cur.execute(
            """INSERT INTO feedback_origins(owner_email,proposal_id,initial_calls,latest_review)
          VALUES(%s,%s,'[]',%s) ON CONFLICT(proposal_id) DO UPDATE SET latest_review=excluded.latest_review
          WHERE feedback_origins.owner_email=excluded.owner_email""",
            (owner, ident, Jsonb(refs)),
        )
    else:
        cur.execute(
            """INSERT INTO feedback_origins(owner_email,proposal_id,visit_id,initial_calls)
          VALUES(%s,%s,%s,%s)""",
            (owner, None if visit else ident, ident if visit else None, Jsonb(refs)),
        )


def record(
    cur,
    owner,
    kind,
    title,
    original,
    refs,
    action,
    *,
    trial=None,
    work=None,
    subject=None,
    job=None,
    proposal=None,
    visit=None,
    changes=None,
    reason="",
    note="",
    expected="",
):
    cur.execute(
        """INSERT INTO feedback_cases(owner_email,kind,title,original,action,trial_id,work_id,
      subject_ref,job_id,proposal_id,visit_id,changes,reason,note,expected)
      VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            owner,
            kind,
            str(title or kind)[:300],
            Jsonb(json.loads(json.dumps(original, default=str))),
            action,
            trial,
            work,
            subject,
            job,
            proposal,
            visit,
            Jsonb(json.loads(json.dumps(changes or {}, default=str))),
            reason,
            note,
            expected,
        ),
    )
    ident = cur.fetchone()["id"]
    if refs:
        cur.execute(
            """INSERT INTO feedback_calls(case_id,position,reference)
              SELECT %s,ordinality,ref FROM jsonb_array_elements(%s) WITH ORDINALITY AS r(ref,ordinality)""",
            (ident, Jsonb(refs)),
        )
    logger.info(
        "[feedback] recorded kind=%s action=%s calls=%d note=%s expected=%s",
        kind,
        action,
        len(refs),
        bool(note),
        bool(expected),
    )
    return ident


def shown_visit(row):
    import proposed_events

    # Apply the same stay window and cleaned description as the review surface.
    # Media is separate and must never be fetched or retained for an evaluation.
    return proposed_events._serialize_proposal({**row, "media_suggestions": []})


def proposal_action(cur, owner, row, action, *, visit=False, **options):
    if not visit and row["kind"] not in PROPOSALS:
        return None
    ident = row["proposal_id"]
    column = "visit_id" if visit else "proposal_id"
    cur.execute(
        f"SELECT initial_calls,latest_review FROM feedback_origins WHERE owner_email=%s AND {column}=%s",
        (owner, ident),
    )
    links = cur.fetchone() or {}
    title = row.get("suggested_title") if visit else row["payload"].get("statement")
    return record(
        cur,
        owner,
        "visit" if visit else row["kind"],
        title,
        proposal_snapshot(shown_visit(row) if visit else row, visit),
        links.get("initial_calls", []) + links.get("latest_review", []),
        action,
        **{("visit" if visit else "proposal"): ident},
        **options,
    )


def trial_action(cur, owner, tid, kind, row, action, **options):
    if kind == "work":
        original = fields(row, "version ref kind title body status presentation links basis pinned")
        target = {"work": row["id"]}
        title = row["title"]
    elif kind == "subject":
        original = fields(row, "ref version record note correction")
        target = {"subject": row["ref"]}
        title = row["record"].get("title")
    else:
        original = fields(row, "ref trigger_kind result created_at finished_at")
        original.update(fields(row["payload"], "incoming hint screen_vote"))
        target = {"job": row["id"]}
        title = (row.get("result") or {}).get("title") or row["trigger_kind"]
    return record(
        cur,
        owner,
        kind,
        title,
        original,
        row.get("model_calls", []),
        action,
        trial=tid,
        **target,
        **options,
    )


def changed():
    raise HTTPException(409, "This suggestion changed. Refresh and review it again.")


def submit(cur, owner, cmd):
    import proactive
    import proposed_events

    options = {"reason": cmd.reason, "note": cmd.note.strip(), "expected": cmd.expected.strip()}
    if not any(options.values()):
        raise HTTPException(422, "Choose a reason or add a note.")
    if cmd.kind in ("visit", "proposal"):
        visit = cmd.kind == "visit"
        if visit:
            cur.execute(
                f"""SELECT pe.*,{proposed_events.DRAFT_COLUMNS},p.name AS canonical_place_name FROM proposed_events pe
              LEFT JOIN places p ON p.place_id=pe.place_id
              WHERE pe.user_email=%s AND pe.proposal_id=%s AND pe.status='pending' AND pe.expires_at>now()
              {proposed_events.DRAFT_VISIBLE} FOR UPDATE OF pe""",
                (owner, cmd.target),
            )
        else:
            cur.execute(
                f"""SELECT v.* FROM {graph_projects.PENDING_PROPOSALS}
                WHERE v.user_email=%s AND v.proposal_id=%s AND v.kind IN ('task','task_change','event')
                AND {graph_projects.show_work("v")} FOR UPDATE OF locked""",
                (owner, cmd.target),
            )
        row = cur.fetchone()
        if not row or version(shown_visit(row) if visit else row, visit) != cmd.version:
            changed()
        return proposal_action(cur, owner, row, "feedback", visit=visit, **options)

    tid = cmd.trial
    if not tid:
        changed()
    proactive.check_trial(cur, owner, tid, mutation=True)
    if cmd.kind == "work":
        try:
            target = UUID(cmd.target)
        except ValueError:
            changed()
        cur.execute(
            "SELECT * FROM proactive_work WHERE trial_id=%s AND id=%s AND NOT withheld",
            (tid, target),
        )
    elif cmd.kind == "subject":
        cur.execute(
            "SELECT * FROM proactive_subjects WHERE trial_id=%s AND ref=%s AND active",
            (tid, cmd.target),
        )
    else:
        if not cmd.target.isascii() or not cmd.target.isdecimal() or len(cmd.target) > 18:
            changed()
        cur.execute(
            "SELECT * FROM proactive_jobs WHERE trial_id=%s AND id=%s AND finished_at IS NOT NULL AND NOT withheld",
            (tid, int(cmd.target)),
        )
    row = cur.fetchone()
    if not row:
        changed()
    current = trace.digest(row["result"]) if cmd.kind == "activity" else str(row["version"])
    if current != cmd.version:
        changed()
    proactive.visible(cur, tid, row.get("links") or ([row["ref"]] if row["ref"] else []))
    return trial_action(cur, owner, tid, cmd.kind, row, "feedback", **options)


def analysis_case(row):
    """Export the observed suggestion and human edits, without evidence or raw identifiers."""
    original = row["original"]
    shown = fields(original, "kind title body status pinned correction trigger_kind reason")
    if row["kind"] == "work":
        presentation = original.get("presentation") or {}
        shown.update(fields(presentation, "summary form recipients purpose channel research last_run investigation_counts attempt_history reviewer"))
        decisions = presentation.get("decisions") or {}
        shown["decisions"] = {
            k: work_decisions.signal(decisions[k]) for k in ("intake", "candidate") if decisions.get(k)
        }
    elif row["kind"] == "subject":
        shown.update(fields(original.get("record") or {}, "title kind state detail day"))
        shown["note"] = (original.get("note") or {}).get("text")
    elif row["kind"] == "activity":
        result = original.get("result") or {}
        shown.update(fields(
            result, "title reason outcome owner value resolution note text saved route error "
            "writer_form decline_reason contribution purpose query research channel guard pages received found "
            "investigation_counts attempt_history reviewer elapsed_ms",
        ))
        if "intake_threshold" in result:
            shown["decisions"] = {"intake": work_decisions.signal(result)}
            shown.update(fields(result, "routing_outcome intake_threshold"))
        shown.update(fields(result.get("presentation") or {}, "summary form recipients"))
        shown["actions"] = [
            fields(action, "action title purpose query saved") for action in result.get("actions") or []
        ]
    elif row["kind"] in PROPOSALS:
        shown.update(fields(
            original.get("payload") or {},
            "statement due_date applicable_at valid_from valid_until requested_status assignee_kind confidence",
        ))
    elif row["kind"] == "visit":
        shown.update(fields(original, "suggested_title suggested_summary timezone start_at end_at duration_minutes"))
    changes = fields(row["changes"], "body status pinned correction title summary start_at end_at")
    if event := row["changes"].get("event"):
        changes["event"] = fields(event, "title summary start end tags types")
    if row["changes"].get("assignee"):
        changes["assignee_changed"] = True
    return {
        **fields(row, "id kind title created_at revision action reason note expected"),
        "original": shown,
        "changes": changes,
        "review": fields(row["review"] or {}, "selected position verdict expected note"),
        "calls": [],
    }
