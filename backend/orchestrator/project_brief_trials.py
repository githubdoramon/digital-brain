"""Durable, isolated evaluation of incoming evidence against real project briefs."""

from __future__ import annotations

import threading
from uuid import uuid4

from fastapi import HTTPException
from psycopg import errors
from psycopg.types.json import Jsonb

import db
import graph_projects
import llm_admission
import project_brief_evidence as evidence
import project_brief_model as model
from auth import ALLOWED_USERS, DEV_BYPASS_AUTH, DEV_USER_EMAIL
from observability import learning_activity
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def selected_projects(cur, owner, project_ids):
    cur.execute(
        """SELECT project_id,user_email,title,description,goal FROM intelligence_projects
        WHERE user_email=%s AND project_id=ANY(%s) AND status='ongoing' AND NOT archived
          AND graph_read_origin('project','intelligence_projects',jsonb_build_array(project_id)) IS NOT NULL""",
        (owner, project_ids),
    )
    projects = {p["project_id"]: p for p in cur.fetchall()}
    if len(projects) != len(project_ids):
        raise HTTPException(404, "An ongoing project is unavailable")
    return projects


def start(owner, project_ids):
    trial_id = uuid4()
    try:
        with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
            graph_projects.bind(cur, owner)
            projects = selected_projects(cur, owner, project_ids)
            initial = {
                ident: {
                    "id": ident,
                    "title": project["title"],
                    "generated": False,
                    "items": {},
                    "drafts": {},
                    "records": {},
                }
                for ident, project in projects.items()
            }
            cur.execute(
                "INSERT INTO project_brief_trials(trial_id,owner_email,state) VALUES (%s,%s,%s)",
                (
                    trial_id,
                    owner,
                    Jsonb({"projects": initial, "order": project_ids, "baseline_pending": True}),
                ),
            )
            conn.commit()
    except errors.UniqueViolation as exc:
        raise HTTPException(409, "Stop the active trial before starting another") from exc
    except (errors.LockNotAvailable, errors.SerializationFailure, errors.QueryCanceled) as exc:
        log_failure("start", exc)
        raise HTTPException(503, "Brain couldn’t start the trial. Try again.") from exc
    logger.info("[project_brief_trial] trial queued projects=%d", len(project_ids))
    return trial_id


def log_failure(stage, exc, arrival=None):
    detail = model.rejection_detail(exc)
    logger.warning(
        "[project_brief_trial] failed stage=%s reason=%s sqlstate=%s detail=%s attempt=%s replay=%s",
        stage,
        type(exc).__name__,
        getattr(exc, "sqlstate", None) or "none",
        detail,
        arrival["review_attempts"] + 1 if arrival else None,
        bool(arrival and arrival["replay"]),
    )
    return detail


@learning_activity.stage("brief_load_baseline")
def capture_baseline(job):
    state = job["state"]
    owner = job["owner_email"]
    order = state["order"]
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        graph_projects.bind(cur, owner)
        cur.execute("SELECT pg_current_snapshot()::text AS snapshot")
        snapshot = cur.fetchone()["snapshot"]
        projects = selected_projects(cur, owner, order)
        initial = {ident: evidence.baseline(cur, projects[ident]) for ident in order}
        if any(project is None for project in initial.values()):
            raise HTTPException(404, "An ongoing project is unavailable")
    state["projects"] = initial
    state.pop("baseline_pending")
    inputs = [packet for project in initial.values() for packet in project["baseline"]]
    return inputs, snapshot


@learning_activity.stage("brief_dispatch_arrivals")
def dispatch_arrivals():
    # A source committed before a trial becomes visible here will already be
    # available to that trial's later baseline snapshot. Sources committed
    # during the baseline are delivered even if the snapshot is still running.
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """WITH ready AS MATERIALIZED (
                SELECT q.source_id,q.owner_email,q.source_transaction,q.arrived_at
                FROM project_brief_source_queue q JOIN intelligence_sources s USING(source_id)
                ORDER BY q.source_id LIMIT 128
                FOR UPDATE OF q SKIP LOCKED FOR KEY SHARE OF s SKIP LOCKED
            ), delivered AS (
                INSERT INTO project_brief_arrivals(trial_id,source_id,source_transaction,arrived_at)
                SELECT t.trial_id,s.source_id,s.source_transaction,s.arrived_at
                FROM ready s JOIN project_brief_trials t
                  ON t.stopped_at IS NULL AND (s.owner_email IS NULL OR t.owner_email=s.owner_email)
                WHERE t.baseline_snapshot IS NULL
                   OR NOT pg_visible_in_snapshot(s.source_transaction,t.baseline_snapshot)
                ORDER BY s.source_id,t.trial_id
                ON CONFLICT DO NOTHING
            )
            DELETE FROM project_brief_source_queue q USING ready r WHERE q.source_id=r.source_id"""
        )
        count = cur.rowcount
        conn.commit()
    return count


def list_trials(owner):
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT trial_id,started_at,stopped_at FROM project_brief_trials
            WHERE owner_email=%s ORDER BY started_at DESC LIMIT 30""",
            (owner,),
        )
        return cur.fetchall()


def get(owner, trial_id, *, before=None, project_id=None):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        graph_projects.bind(cur, owner)
        trial = read_trial(cur, owner, trial_id)
        if not evidence.inputs_readable(cur, trial_id):
            return {"trial_id": trial_id, "stopped_at": trial["stopped_at"], "unavailable": True}
        state = trial["state"]
        projects = []
        for ident in state["order"]:
            project = state["projects"][ident]
            projects.append(
                {k: v for k, v in project.items() if k not in {"baseline", "routing", "links", "excluded", "assigned"}}
                | {
                    "sources_used": sum(
                        1 for p in project.get("baseline", ()) if p.get("source_id")
                    )
                }
            )
        cur.execute(
            f"""SELECT a.arrival_id,a.arrived_at,a.outcome,a.review
            FROM project_brief_arrivals a
            JOIN graph_node_origins o ON o.relation='intelligence_sources'
              AND o.row_key=jsonb_build_array(a.source_id::text)
            WHERE trial_id=%s AND outcome IN ('reviewed','quiet','failed','superseded')
              AND (%s::bigint IS NULL OR arrival_id<%s)
              AND (%s::text IS NULL OR (review->'projects') ? %s)
              AND {evidence.READABLE.format(node="o.node_id")}
            ORDER BY arrival_id DESC LIMIT 31""",
            (trial_id, before, before, project_id, project_id),
        )
        activity = cur.fetchall()
        cur.execute(
            """SELECT count(*) FILTER(WHERE a.outcome IS NULL AND NOT coalesce(
                        pg_visible_in_snapshot(a.source_transaction,t.baseline_snapshot), false
                    )) AS pending,
                      count(*) FILTER(WHERE a.outcome='failed') AS failed
               FROM project_brief_arrivals a JOIN project_brief_trials t USING(trial_id)
               WHERE trial_id=%s""",
            (trial_id,),
        )
        totals = cur.fetchone()
        return {
            "trial_id": trial_id,
            "started_at": trial["started_at"],
            "stopped_at": trial["stopped_at"],
            "version": trial["version"],
            "failures": trial["failures"],
            "working": trial["working"],
            "baseline_pending": bool(state.get("baseline_pending")),
            "projects": projects,
            "activity": activity[:30],
            "totals": totals,
            "next_before": activity[29]["arrival_id"] if len(activity) > 30 else None,
        }


def read_trial(cur, owner, trial_id, *, lock=False, deleting=False):
    # Ordinary trial changes never modify the primary key. Let concurrent
    # source transactions take KEY SHARE to insert their arrival receipts.
    clause = " FOR NO KEY UPDATE" if lock else ""
    if deleting:
        clause = " FOR UPDATE"
    cur.execute(
        """SELECT *,coalesce(lease_until>clock_timestamp(),false) AS working
           FROM project_brief_trials WHERE owner_email=%s AND trial_id=%s"""
        + clause,
        (owner, trial_id),
    )
    trial = cur.fetchone()
    if not trial:
        raise HTTPException(404, "Trial not found")
    return trial


def control(owner, trial_id, action):
    with db.get_conn() as conn, conn.cursor() as cur:
        trial = read_trial(cur, owner, trial_id, lock=True, deleting=action in {"delete", "discard"})
        if action == "stop":
            cur.execute(
                """UPDATE project_brief_trials SET stopped_at=coalesce(stopped_at,clock_timestamp()),
                       lease_token=NULL,lease_until=NULL WHERE trial_id=%s""",
                (trial_id,),
            )
        elif action in ("retry", "replay"):
            if trial["stopped_at"]:
                raise HTTPException(409, "This trial has stopped")
            if action == "retry":
                cur.execute(
                    "UPDATE project_brief_trials SET failures=0,retry_at=now() WHERE trial_id=%s",
                    (trial_id,),
                )
            else:
                cur.execute(
                    """UPDATE project_brief_arrivals SET outcome=NULL,review_attempts=0,replay=true
                       WHERE trial_id=%s AND outcome='failed'""",
                    (trial_id,),
                )
                logger.info("[project_brief_trial] replay queued arrivals=%d", cur.rowcount)
        else:
            cur.execute("DELETE FROM project_brief_trials WHERE trial_id=%s", (trial_id,))
        conn.commit()


def edit(owner, trial_id, project_id, kind, ident, version, *, text, pinned):
    if (text is None and pinned is None) or (kind == "items" and text and len(text) > 500):
        raise HTTPException(422, "Enter a brief item of 500 characters or fewer")
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        trial = read_trial(cur, owner, trial_id, lock=True)
        if trial["version"] != version:
            raise HTTPException(409, "The brief changed. Refresh and retry your edit.")
        if not evidence.inputs_readable(cur, trial_id):
            raise HTTPException(409, "This trial’s original evidence is no longer available")
        state = trial["state"]
        entry = state["projects"].get(project_id, {}).get(kind, {}).get(ident)
        if entry is None:
            raise HTTPException(404, "Brief entry not found")
        if text is not None:
            entry.update(text=text, edited=True)
        if pinned is not None:
            entry["pinned"] = pinned
        cur.execute(
            "UPDATE project_brief_trials SET state=%s,version=version+1 WHERE trial_id=%s",
            (Jsonb(state), trial_id),
        )
        conn.commit()


def _matching(rule, source):
    return source.get("kind") == "message" and (
        source.get("container") == rule["container"]
        if rule.get("container")
        else source.get("entity_id") == rule["entity_id"]
    )


def _matches(project, name, source):
    return any(_matching(rule, source) for rule in project.get(name, []))


def _pins(entry):
    return [*entry.get("evidence", []), *entry.get("resolution_evidence", [])]


def _remove_affected(project, rule):
    """Undo trial-only effects supported by the corrected source, preserving manual work."""
    affected = set()
    initial = {item["id"]: item for item in project.get("initial_items", [])}
    for kind in ("items", "drafts", "records"):
        entries = project.get(kind, {})
        for key, entry in list(entries.items()):
            if not any(_matching(rule, pin) for pin in _pins(entry)):
                continue
            if entry.get("pinned"):
                raise HTTPException(409, "Unpin the matching brief item before correcting it.")
            if entry.get("edited"):
                raise HTTPException(
                    409, "This would remove an entry you edited. Your changes have been preserved."
                )
            affected.update(pin["source_id"] for pin in _pins(entry) if pin.get("source_id"))
            if not any(_matching(rule, pin) for pin in entry["evidence"]):
                entry.pop("resolution", None)
                entry.pop("resolution_evidence", None)
                entry["state"] = "open" if kind == "items" else "ready"
            elif (
                kind == "items"
                and key in initial
                and not any(_matching(rule, p) for p in _pins(initial[key]))
            ):
                entries[key] = initial[key].copy()
            else:
                del entries[key]
    return affected


def correct(owner, trial_id, project_id, source_id, version, *, conversation, destination):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        trial = read_trial(cur, owner, trial_id, lock=True)
        if trial["stopped_at"] or trial["version"] != version:
            raise HTTPException(409, "Refresh the active trial before correcting a project.")
        if not evidence.inputs_readable(cur, trial_id):
            raise HTTPException(409, "The original evidence is no longer available.")
        state = trial["state"]
        projects = state["projects"]
        project = projects.get(project_id)
        if (
            not project
            or destination == project_id
            or (destination and destination not in projects)
        ):
            raise HTTPException(400, "Choose another project in this trial.")
        source = next(
            (
                pin
                for kind in ("items", "drafts", "records")
                for entry in project.get(kind, {}).values()
                for pin in _pins(entry)
                if pin.get("kind") == "message" and pin.get("source_id") == source_id
            ),
            None,
        )
        if (
            not source
            or not source.get("entity_id")
            or (conversation and not source.get("container"))
        ):
            raise HTTPException(404, "Message evidence not found in this brief.")
        rule = (
            {"container": source["container"]}
            if conversation
            else {"entity_id": source["entity_id"]}
        )
        affected = _remove_affected(project, rule)
        project.setdefault("excluded", []).append(rule)
        if destination:
            target = projects[destination]
            if _matches(target, "excluded", source):
                raise HTTPException(409, "That project already excludes this message.")
            target.setdefault("assigned", []).append(rule)
        # Recheck only affected projects. Retain the other projects’ decisions,
        # including when an arrival is deferred or has to be retried.
        cur.execute(
            """WITH affected AS MATERIALIZED (
                SELECT source_id,bool_or(direct) AS direct FROM (
                    SELECT source_id,true AS direct FROM intelligence_sources
                    WHERE owner_email=%(owner)s AND kind='message'
                      AND ((%(whole)s AND learning_context_id=%(conversation)s)
                        OR (NOT %(whole)s AND entity_id=%(entity)s))
                    UNION ALL
                    SELECT source_id,false FROM intelligence_sources
                    WHERE owner_email=%(owner)s AND source_id=ANY(%(affected)s)
                ) candidates GROUP BY source_id
            )
            UPDATE project_brief_arrivals a SET outcome=NULL,review_attempts=0,replay=true,failure_reason=NULL,
                review=coalesce(a.review,'{}'::jsonb)||jsonb_build_object('recheck',
                    coalesce(a.review->'recheck','[]'::jsonb) ||
                    CASE WHEN a.outcome='failed' AND NOT coalesce(a.review ? 'recheck',false)
                      THEN %(all_projects)s::jsonb
                    WHEN f.direct AND %(destination)s::text IS NOT NULL AND
                      NOT coalesce((a.review->'projects'->(%(destination)s::text)->>'relevant')::boolean,false)
                    THEN jsonb_build_array(%(project)s::text,%(destination)s::text)
                    ELSE jsonb_build_array(%(project)s::text) END)
            FROM affected f WHERE a.source_id=f.source_id AND a.trial_id=%(trial)s
               AND (a.outcome IN ('reviewed','quiet','failed','superseded') OR a.review ? 'recheck')""",
            {
                "whole": conversation,
                "conversation": source.get("container"),
                "entity": source["entity_id"],
                "trial": trial_id,
                "project": project_id,
                "owner": owner,
                "destination": destination,
                "affected": list(affected),
                "all_projects": Jsonb(list(projects)),
            },
        )
        queued = cur.rowcount
        cur.execute(
            """UPDATE project_brief_trials SET state=%s,version=version+1,retry_at=now(),
                       failures=0,lease_token=NULL,lease_until=NULL WHERE trial_id=%s""",
            (Jsonb(state), trial_id),
        )
        conn.commit()
        logger.info(
            "[project_brief_trial] corrected conversation=%s redirected=%s queued=%d",
            conversation,
            bool(destination),
            queued,
        )
        return {"queued": queued}


@learning_activity.stage("brief_claim")
def claim():
    owners = [DEV_USER_EMAIL] if DEV_BYPASS_AUTH else sorted(ALLOWED_USERS)
    token = uuid4()
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """WITH candidate AS (
                SELECT trial_id FROM project_brief_trials t
                WHERE stopped_at IS NULL AND NOT (state ? 'proactive') AND owner_email=ANY(%s) AND (lease_until IS NULL OR lease_until<now())
                  AND failures<3 AND retry_at<=now() AND (
                    EXISTS(SELECT FROM jsonb_each(t.state->'projects') p WHERE p.value->>'generated'='false')
                    OR EXISTS(SELECT FROM project_brief_arrivals a WHERE a.trial_id=t.trial_id AND outcome IS NULL)
                  )
                ORDER BY retry_at,started_at LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE project_brief_trials t SET lease_token=%s,lease_until=clock_timestamp()+interval '8 minutes'
            FROM candidate c WHERE t.trial_id=c.trial_id
            RETURNING t.trial_id,t.owner_email,t.state,t.lease_token,t.version,t.started_at""",
            (owners, token),
        )
        job = cur.fetchone()
        conn.commit()
    return job


@learning_activity.stage("brief_select_arrival")
def next_arrival(job, *, generating):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, job["owner_email"])
        if not evidence.inputs_readable(cur, job["trial_id"]):
            return False, None
        if generating:
            return True, None
        learning_activity.execute(
            cur, "brief_next_arrival",
            """WITH pending AS MATERIALIZED (
                    SELECT trial_id,arrival_id,source_id,arrived_at,review_attempts,failure_reason,replay,source_transaction,
                           CASE WHEN review ? 'recheck' THEN review END AS correction
                    FROM project_brief_arrivals WHERE trial_id=%s AND outcome IS NULL
                    ORDER BY arrival_id LIMIT 1
                )
                SELECT a.correction,a.arrival_id,a.source_id,a.arrived_at,a.review_attempts,a.failure_reason,a.replay,coalesce(
                    pg_visible_in_snapshot(a.source_transaction,t.baseline_snapshot), false
                ) AS in_baseline,
                    CASE WHEN a.replay THEN EXISTS(
                        SELECT FROM intelligence_sources original
                        JOIN intelligence_sources newer ON newer.kind=original.kind
                           AND newer.entity_id=original.entity_id AND newer.source_id>original.source_id
                           AND newer.owner_email IS NOT DISTINCT FROM original.owner_email
                        JOIN project_brief_arrivals later ON later.source_id=newer.source_id
                           AND later.trial_id=a.trial_id AND (later.outcome IN ('reviewed','quiet','unrelated')
                              OR (a.correction IS NOT NULL AND later.review ? 'recheck'))
                        WHERE original.source_id=a.source_id
                    ) ELSE false END AS superseded
                FROM pending a JOIN project_brief_trials t USING(trial_id)""",
            (job["trial_id"],),
        )
        return True, cur.fetchone()


@learning_activity.stage("brief_load_arrival")
def arrival_inputs(job, arrival):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, job["owner_email"])
        packet, context = evidence.arrival_context(
            cur, arrival["source_id"], arrival["arrived_at"], job["started_at"], job["owner_email"]
        )
        return packet, context


def message_context(job, packet):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, job["owner_email"])
        cur.execute("""SELECT project_id,title,left(goal,300) AS goal FROM intelligence_projects
                WHERE user_email=%s AND status='ongoing' AND NOT archived
                AND graph_read_origin('project','intelligence_projects',jsonb_build_array(project_id)) IS NOT NULL
                ORDER BY project_id""", (job["owner_email"],))
        packet["alternatives"] = [dict(row) for row in cur.fetchall()]
        packet["prior_refs"] = [pin["ref"] for project in job["state"]["projects"].values()
                                for kind in ("items", "drafts") for entry in project[kind].values()
                                for pin in _pins(entry) if pin.get("kind") == "message" and pin.get("entity_id") == packet["entity_id"]
                                and pin["ref"] != packet["ref"]]
        packet["edited_message"] = bool(packet["prior_refs"])


@learning_activity.stage("brief_save")
def finish(
    job,
    *,
    state=None,
    arrival=None,
    outcome=None,
    review=None,
    inputs=(),
    failed=False,
    failure_reason=None,
    defer_seconds=0,
    blocked=False,
    baseline_snapshot=None,
):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, job["owner_email"])
        cur.execute(
            """SELECT version,failures FROM project_brief_trials WHERE trial_id=%s AND lease_token=%s
               AND stopped_at IS NULL AND lease_until>clock_timestamp() FOR UPDATE""",
            (job["trial_id"], job["lease_token"]),
        )
        current = cur.fetchone()
        if not current:
            return
        trial_id = job["trial_id"]
        changed = current["version"] != job["version"]
        failures = current["failures"] + 1 if failed and not arrival and not changed else 0
        delay = defer_seconds or 15 * failures
        if defer_seconds:
            failures = current["failures"]
        if not changed and not blocked and (state is not None or inputs):
            # Foreign-key checks serialize a concurrent source erasure with the
            # derivation receipt. The complete result is committed atomically.
            evidence.remember_inputs(cur, trial_id, inputs)
            blocked = not evidence.inputs_readable(cur, trial_id)
            if blocked:
                conn.rollback()
                if baseline_snapshot is not None:
                    logger.warning(
                        "[project_brief_trial] starting evidence became unavailable before it was saved"
                    )
                    finish(job, failed=True)
                else:
                    logger.warning("[project_brief_trial] original evidence is no longer available")
                    finish(job, blocked=True)
                return
        if not changed and not blocked and arrival and not defer_seconds:
            if correction := arrival.get("correction"):
                if failed:
                    review = correction
                else:
                    saved = dict(correction.get("projects", {}))
                    for ident in correction["recheck"]:
                        saved.pop(ident, None)
                    if review:
                        saved.update(review.get("projects", {}))
                    if saved or review:
                        review = {"source": (review or correction).get("source"), "projects": saved}
                        if saved:
                            outcome = "reviewed"
            attempts = arrival["review_attempts"] + int(failed)
            if failed:
                outcome = "failed" if attempts >= 3 else None
                delay = 0 if outcome else 15 * attempts
            cur.execute(
                """UPDATE project_brief_arrivals SET outcome=%s,review=%s,review_attempts=%s,failure_reason=%s
                WHERE trial_id=%s AND arrival_id=%s AND outcome IS NULL""",
                (
                    outcome,
                    Jsonb(review) if review else None,
                    attempts,
                    failure_reason,
                    trial_id,
                    arrival["arrival_id"],
                ),
            )
        save = not changed and not blocked and not failed and state is not None
        if save and baseline_snapshot is not None:
            cur.execute(
                """UPDATE project_brief_arrivals SET outcome='baseline'
                   WHERE trial_id=%s AND outcome IS NULL
                     AND pg_visible_in_snapshot(source_transaction,%s::pg_snapshot)""",
                (trial_id, baseline_snapshot),
            )
            snapshot_arrivals = cur.rowcount
        cur.execute(
            """UPDATE project_brief_trials SET lease_token=NULL,lease_until=NULL,
                   failures=%s,retry_at=clock_timestamp()+make_interval(secs=>%s),
                   stopped_at=CASE WHEN %s THEN clock_timestamp() ELSE stopped_at END,
                   state=coalesce(%s,state),version=version+%s,
                   baseline_snapshot=coalesce(%s::pg_snapshot,baseline_snapshot) WHERE trial_id=%s""",
            (
                failures,
                delay,
                blocked,
                Jsonb(state) if save else None,
                int(save),
                baseline_snapshot if save else None,
                trial_id,
            ),
        )
        conn.commit()
    if save and baseline_snapshot is not None:
        logger.info(
            "[project_brief_trial] starting evidence saved projects=%d arrivals_in_snapshot=%d",
            len(state["projects"]),
            snapshot_arrivals,
        )


def extend_lease(job):
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE project_brief_trials SET lease_until=clock_timestamp()+interval '8 minutes'
            WHERE trial_id=%s AND lease_token=%s AND lease_until>clock_timestamp()
              AND version=%s AND stopped_at IS NULL""",
            (job["trial_id"], job["lease_token"], job["version"]),
        )
        renewed = cur.rowcount == 1
        conn.commit()
        return renewed


def process_once():
    # An empty poll during retry_at must not withdraw a queued model request.
    # Only a claimed job can consume the turn. Abandoned waiters still expire.
    job = claim()
    if not job:
        return False
    return _process_job(job)


@llm_admission.background_work("project_briefs", poll_seconds=5)
def _process_job(job):
    arrival = None
    generating = None
    stage = "arrival"
    try:
        state = job["state"]
        if state.get("baseline_pending"):
            stage = "baseline"
            inputs, snapshot = capture_baseline(job)
            stage = "baseline_save"
            finish(job, state=state, inputs=inputs, baseline_snapshot=snapshot)
            return True
        projects = state["projects"]
        generating = next((p for p in projects.values() if not p["generated"]), None)
        if generating:
            stage = "generate"
        readable, arrival = next_arrival(job, generating=generating is not None)
        if not readable:
            logger.warning("[project_brief_trial] original evidence is no longer available")
            finish(job, blocked=True)
            return True
        if generating:
            with learning_activity.stage("brief_generate"):
                projects[generating["id"]] = model.generate(generating)
            if finish(job, state=state):
                logger.info("[project_brief_trial] brief generated")
            return True
        stage = "arrival_read"
        packet, context = (
            arrival_inputs(job, arrival) if arrival and not arrival["in_baseline"] else (None, [])
        )
        if not arrival or not packet:
            outcome = "baseline" if arrival and arrival.get("in_baseline") else "unavailable"
            finish(job, arrival=arrival, outcome=outcome)
            return True
        stage = "arrival_route"
        if packet.get("unchanged_meeting"):
            finish(job, arrival=arrival, outcome="unchanged")
            return True
        if arrival["superseded"]:
            finish(
                job,
                arrival=arrival,
                outcome="superseded",
                review={"source": model.projection(packet), "projects": {}},
                inputs=[packet],
            )
            return True
        correction = arrival.get("correction")
        scope = list(dict.fromkeys(correction["recheck"])) if correction else list(projects)
        excluded = {ident for ident in scope if _matches(projects[ident], "excluded", packet)}
        contexts = {}
        hints = {}
        # A rejected message must not get back in through a later reply.
        if packet.get("kind") == "message" and any(p.get("excluded") or p.get("assigned") for p in projects.values()):
            for ident in scope:
                if ident in excluded:
                    continue
                project = projects[ident]
                contexts[ident] = [p for p in context if not _matches(project, "excluded", p)]
                hints.update(evidence.candidates({ident: project}, packet, contexts[ident]))
                if _matches(project, "assigned", packet):
                    hints.setdefault(ident, {"linked": False, "known_source": False, "terms": []})["assigned"] = True
        else:
            hints = evidence.candidates({key: projects[key] for key in scope}, packet, context)
        if not hints and packet.get("kind") == "event":
            finish(job, arrival=arrival, outcome="unrelated")
            return True
        if hints and packet.get("kind") == "message":
            message_context(job, packet)
        revised = {}
        reviews = {ident: {"relevant": False, "changes": [], "reason": "Excluded by your project correction.",
                           "hint": {"linked": False, "known_source": False, "terms": []}} for ident in excluded}
        candidates = list(hints)
        width = 1 if contexts else model.REVIEW_BATCH_SIZE
        stage = "arrival_review"
        for offset in range(0, len(candidates), width):
            if offset and (_STOP.is_set() or not extend_lease(job)):
                finish(job)
                return True
            batch = {
                ident: hints[ident]
                for ident in candidates[offset : offset + width]
            }
            with learning_activity.stage("brief_review", candidates=len(batch), replay=arrival["replay"]):
                batch_projects, batch_reviews = model.review(
                    projects,
                    batch,
                    packet,
                    contexts.get(candidates[offset], context),
                    previous_failure=arrival["failure_reason"],
                    replay=arrival["replay"],
                )
            revised.update(batch_projects)
            reviews.update(batch_reviews)
        stage = "arrival_save"
        changed = any(projects[ident] != updated for ident, updated in revised.items())
        projects.update(revised)
        entry = {"source": model.projection(packet), "projects": reviews}
        finish(
            job,
            state=state if changed else None,
            arrival=arrival,
            outcome="reviewed" if hints or reviews else "quiet",
            review=entry,
            inputs=[packet, *context] if hints else [],
        )
    except llm_admission.BackgroundDeferred as exc:
        finish(job, defer_seconds=exc.delay)
    except (errors.QueryCanceled, errors.LockNotAvailable, errors.SerializationFailure) as exc:
        # A transient database wait says nothing about the evidence or model
        # response. Keep the pending arrival and its validation retry budget.
        log_failure(stage, exc, arrival)
        finish(job, defer_seconds=60)
    except Exception as exc:
        detail = log_failure(stage, exc, arrival)
        finish(job, arrival=arrival, failed=True, failure_reason=detail)
    return True


@learning_activity.worker("project_briefs")
def _loop():
    while not _STOP.is_set():
        try:
            dispatched = dispatch_arrivals()
            from proactive_worker import tick

            proactive = tick()
            if process_once() or dispatched or proactive:
                continue
        except Exception as exc:
            log_failure("worker", exc)
        _STOP.wait(5)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="project-brief-trial", daemon=True)
    _THREAD.start()


def stop_worker():
    _STOP.set()
    if _THREAD:
        _THREAD.join(timeout=5)
