"""Read-only learning coverage shared by APIs and an independent log heartbeat."""

from __future__ import annotations

import json
from time import monotonic

from psycopg import Error

import db
import graph_knowledge
import graph_projects
import intelligence
import knowledge_routing
import learning_fairness
import learning_ownership
import llm_admission
import whatsapp_history
from db import get_conn
from learning_failures import subject_failure_reason
from observability import learning_activity
from observability.logger import get_runtime_logger

LOG_INTERVAL_SECONDS = 15 * 60
DELIVERY_LOG_INTERVAL_SECONDS = 5 * 60
logger = get_runtime_logger(__name__)
_PHASES = (
    "processed",
    "ready",
    "running",
    "retrying",
    "paused",
    "deferred",
    "not_enqueued",
    "delayed",
    "available_on_demand",
)
# Reporting also recognizes old-dated sources in the prioritized queue. This does
# not change worker ordering or historical action permissions.
_HISTORY_SQL = """(COALESCE(j.historical,s.historical OR s.kind NOT IN ('chat','contact_note'))
    OR s.historical OR COALESCE(s.observed_at<st.started_at,FALSE)
    OR COALESCE({stamp}::timestamptz<st.started_at,FALSE))"""


def _empty(unit="source_parts"):
    return {
        "unit": unit,
        "total": 0,
        "remaining": 0,
        **dict.fromkeys(_PHASES, 0),
        "oldest_pending_observed_at": None,
        "oldest_pending_source_at": None,
        "next_retry_at": None,
        "last_success_at": None,
        "errors": {},
        "active": [],
    }


def _merge(rows, *, unit="source_parts"):
    result = _empty(unit)
    for row in rows:
        if row["phase"] != "available_on_demand":
            result["total"] += row["count"]
        result[row["phase"]] += row["count"]
        if row["phase"] not in {"processed", "available_on_demand"}:
            for field in (
                "oldest_pending_observed_at",
                "oldest_pending_source_at",
                "next_retry_at",
            ):
                value = row.get(field)
                if value is not None and (result[field] is None or value < result[field]):
                    result[field] = value
        success = row.get("last_success_at")
        if success is not None and (
            result["last_success_at"] is None or success > result["last_success_at"]
        ):
            result["last_success_at"] = success
        if row.get("error_code") and row["phase"] not in {"processed", "available_on_demand"}:
            code = row["error_code"]
            result["errors"][code] = result["errors"].get(code, 0) + row["count"]
    result["remaining"] = result["total"] - result["processed"]
    return result


def _state(counts, initialized):
    if not initialized:
        return "initializing"
    if counts["running"] or counts.get("active"):
        return "processing"
    if counts["ready"] or counts["not_enqueued"]:
        return "pending"
    if counts["remaining"] or counts.get("review_retrying") or counts.get("review_paused"):
        return "waiting"
    return "caught_up"


def _learning(cur, owner):
    # Include eligible parts not yet enqueued by the bounded 500-part seeder.
    # Eligibility matches initialize_owner; reporting also recognizes old dates.
    jobs, bounds = "knowledge_learning", ""
    if db.GRAPH_TASK_SCHEMA:
        source_parts = "intelligence_source_parts s"
        part, stamp, learnable = "s.part", "s.sent_at", "s.learnable"
        # Aggregate occupied source-ID ranges independently. PostgreSQL can
        # hash or sort each slice without spilling the entire archive to disk.
        bounds = "AND s.source_id BETWEEN bucket.lo AND bucket.lo+2047"
        jobs = """(SELECT * FROM knowledge_learning WHERE user_email=%(owner)s
            AND source_id BETWEEN bucket.lo AND bucket.lo+2047 OFFSET 0)"""
    else:
        source_parts = """intelligence_sources s CROSS JOIN LATERAL generate_series(0,greatest(0,
            (length(coalesce(s.payload->>'text',''))-1)/%(chunk)s)) p(part)"""
        part, stamp = "p.part", learning_ownership.SOURCE_TIME
        learnable = "s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)"
    coverage = f"""WITH parts AS (
            SELECT {_HISTORY_SQL.format(stamp=stamp)} AS historical,
                s.kind,j.status,j.error_code,j.last_success_at,s.observed_at,
                {stamp}::timestamptz AS source_at,
                CASE WHEN j.status='done' THEN 'processed'
                    WHEN NOT {learning_ownership.learning_scope_sql(stamp)}
                        AND NOT COALESCE(j.status='running' AND j.lease_until>NOW(),FALSE) THEN 'available_on_demand'
                    WHEN j.source_id IS NULL THEN 'not_enqueued'
                    WHEN j.status='deferred' THEN 'deferred'
                    WHEN j.status='running' AND j.lease_until>NOW() THEN 'running'
                    WHEN j.status='running' THEN 'ready'
                    WHEN j.attempts>=3 THEN 'paused'
                    WHEN j.next_attempt_at>NOW() THEN 'retrying'
                    ELSE 'ready' END AS phase,
                j.next_attempt_at
            FROM {source_parts}
            LEFT JOIN {jobs} j ON j.user_email=%(owner)s AND j.source_id=s.source_id AND j.part={part}
            LEFT JOIN knowledge_backfills b ON b.user_email=%(owner)s
            LEFT JOIN intelligence_state st ON st.user_email=COALESCE(b.user_email,j.user_email)
            WHERE (s.owner_email IS NULL OR s.owner_email=%(owner)s) AND {learnable} {bounds}
                AND (j.source_id IS NOT NULL OR (b.version>=1 AND
                    {learning_ownership.seed_scope_sql(stamp)}))
        ) SELECT kind,historical,status,phase,error_code,COUNT(*) AS count,
            MIN(observed_at) AS oldest_pending_observed_at,MIN(source_at) AS oldest_pending_source_at,
            MIN(next_attempt_at) FILTER (WHERE phase='retrying') AS next_retry_at,
            MAX(last_success_at) AS last_success_at
        FROM parts GROUP BY kind,historical,status,phase,error_code"""
    if db.GRAPH_TASK_SCHEMA:
        coverage = f"""SELECT result.* FROM (
            SELECT DISTINCT source_id/2048*2048 AS lo FROM intelligence_source_parts
            WHERE owner_email=%(owner)s AND learnable
        ) bucket CROSS JOIN LATERAL ({coverage}) result"""
    learning_activity.execute(cur, "knowledge_part_coverage", coverage, {"chunk": intelligence.CHUNK_SIZE, "owner": owner})
    rows = [dict(row) for row in cur.fetchall()]
    lanes = {
        name: _merge([r for r in rows if r["historical"] == historical])
        for name, historical in (("ongoing", False), ("history", True))
    }
    counts = {}
    for row in rows:
        lane = lanes["history" if row["historical"] else "ongoing"]
        kinds = lane.setdefault("remaining_by_kind", {})
        if row["phase"] not in ("processed", "available_on_demand"):
            kinds[row["kind"]] = kinds.get(row["kind"], 0) + row["count"]
        if row["status"]:
            status = row["status"]
            if row["phase"] == "available_on_demand":
                status = "available_on_demand"
            elif status == "running" and row["phase"] == "ready":
                status = "pending"
            counts[status] = counts.get(status, 0) + row["count"]
    cur.execute(
        f"""SELECT {_HISTORY_SQL.format(stamp=learning_ownership.SOURCE_TIME)} AS historical,j.historical AS queue_historical,
            s.kind,j.source_id::text||':'||j.part::text AS source_ref,
            j.started_at,j.lease_until,j.attempts,
            EXTRACT(EPOCH FROM (NOW()-j.started_at))::bigint AS elapsed_s
        FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
        LEFT JOIN intelligence_state st ON st.user_email=j.user_email
        WHERE j.user_email=%s AND j.status='running' AND j.lease_until>NOW() AND s.duplicate_of_source_id IS NULL
        ORDER BY j.started_at LIMIT 10""",
        (owner,),
    )
    for row in cur.fetchall():
        item = dict(row)
        lanes["history" if item.pop("historical") else "ongoing"]["active"].append(item)
    return lanes, counts


def _summaries(cur, owner):
    cur.execute(
        f"""WITH subjects AS (
            SELECT *, CASE WHEN version=rendered_version THEN 'processed'
                WHEN lease_until>NOW() THEN 'running'
                WHEN history_dirty AND dirty_since>NOW()-INTERVAL '15 minutes' THEN 'delayed'
                WHEN next_attempt_at>NOW() AND error_code IS NOT NULL THEN 'retrying'
                WHEN {learning_ownership.SUMMARY_REPEAT_DELAY_SQL} THEN 'delayed'
                WHEN NOT history_dirty AND next_attempt_at>NOW() THEN 'delayed' ELSE 'ready' END AS phase
            FROM knowledge_summaries WHERE user_email=%s
        ) SELECT phase,error_code,COUNT(*) AS count,MAX(last_success_at) AS last_success_at,
            MIN(next_attempt_at) FILTER (WHERE phase='retrying') AS next_retry_at
        FROM subjects GROUP BY phase,error_code""",
        (owner,),
    )
    counts = _merge(cur.fetchall(), unit="subjects")
    cur.execute(
        """SELECT subject_ref,started_at,lease_until,
            EXTRACT(EPOCH FROM (NOW()-started_at))::bigint AS elapsed_s
        FROM knowledge_summaries WHERE user_email=%s AND version<>rendered_version AND lease_until>NOW()
        ORDER BY started_at LIMIT 10""",
        (owner,),
    )
    counts["active"] = [dict(row) for row in cur.fetchall()]
    return counts


def _intelligence(cur, owner, cutoff):
    lanes = {}
    for name, historical in (("scheduled", False),):
        coverage = intelligence.progress_with_cursor(cur, owner, cutoff, knowledge_only=historical)
        counts = _empty()
        counts.update({key.removesuffix("_parts"): value for key, value in coverage.items()})
        cur.execute(
            f"""SELECT f.error_code,f.review,COUNT(*) AS count,
                CASE WHEN f.error_code='invalid_subject' THEN f.error_details#>>'{{details,reason}}' END AS reason
            FROM intelligence_failures f
            JOIN intelligence_sources s USING(source_id)
            WHERE f.user_email=%s AND f.knowledge_only=%s AND s.observed_at<=%s
                AND (s.owner_email IS NULL OR s.owner_email=%s)
                AND {intelligence.outstanding_failure_sql()}
            GROUP BY f.error_code,f.review,4""",
            (owner, historical, cutoff, owner),
        )
        failures = cur.fetchall()
        counts.update(errors={}, review_errors={})
        for failure in failures:
            prefix = "review_" if failure["review"] else ""
            errors = counts[prefix + "errors"]
            code = failure["error_code"]
            errors[code] = errors.get(code, 0) + failure["count"]
            if code == "invalid_subject":
                reasons = counts.setdefault(prefix + "subject_errors", {})
                reason = subject_failure_reason(failure["reason"])
                reasons[reason] = reasons.get(reason, 0) + failure["count"]
        lanes[name] = counts
    # Retained as an explicit retired lane for older clients; no work is scheduled here.
    lanes["history"] = {**_empty(), "retired": True, "review_retrying": 0, "review_paused": 0}
    cur.execute(
        """SELECT DISTINCT ON (knowledge_only) knowledge_only,slot,status,cutoff,started_at,
            next_attempt_at,lease_until,batches,error_code,reviewed
        FROM intelligence_runs WHERE user_email=%s ORDER BY knowledge_only,cutoff DESC""",
        (owner,),
    )
    for row in cur.fetchall():
        item = dict(row)
        if not item.pop("knowledge_only"):
            lanes["scheduled"]["latest_run"] = item
    cur.execute(
        """SELECT knowledge_only,slot,cutoff,started_at,lease_until,batches,
            EXTRACT(EPOCH FROM (NOW()-started_at))::bigint AS elapsed_s
        FROM intelligence_runs WHERE user_email=%s AND status='running' AND lease_until>NOW()
        ORDER BY started_at LIMIT 10""",
        (owner,),
    )
    for row in cur.fetchall():
        item = dict(row)
        if not item.pop("knowledge_only"):
            lanes["scheduled"]["active"].append(item)
    lanes["scheduled"]["review_backlog"] = intelligence.review_backlog(cur, owner)
    # Runs claim batches, not individual parts. Do not count active runs as parts.
    for counts in lanes.values():
        counts["running_runs"] = len(counts["active"])
    return lanes


def capture_coverage(cur, owner):
    """Report already recorded work in the caller's snapshot without opening archive bodies."""
    cur.execute(
        """SELECT EXISTS(SELECT 1 FROM intelligence_state WHERE user_email=%(owner)s AND seeded)
            AND EXISTS(SELECT 1 FROM knowledge_backfills WHERE user_email=%(owner)s AND version>=1) AS initialized,
            max(cutoff) FILTER (WHERE status='succeeded') AS last_review_cutoff,
            count(*) FILTER (WHERE status<>'succeeded') AS open_runs
        FROM intelligence_runs WHERE user_email=%(owner)s AND NOT knowledge_only""",
        {"owner": owner},
    )
    work = dict(cur.fetchone())
    initialized = work.pop("initialized")
    cur.execute(
        f"""SELECT count(*) FILTER (WHERE next_attempt_at IS NOT NULL) AS retrying,
            count(*) FILTER (WHERE next_attempt_at IS NULL) AS paused
        FROM intelligence_failures f WHERE user_email=%s AND NOT knowledge_only
        AND {intelligence.outstanding_failure_sql()}""",
        (owner,),
    )
    work.update(cur.fetchone())
    jobs = learning_ownership.recorded_jobs_sql(indexed=bool(db.GRAPH_TASK_SCHEMA))
    cur.execute(
        f"""SELECT historical, count(*) FILTER (WHERE status='done') AS processed,
            count(*) FILTER (WHERE status NOT IN ('done','available_on_demand')) AS remaining,
            count(*) FILTER (WHERE status='available_on_demand') AS available_on_demand,
            count(*) FILTER (WHERE status='failed' AND attempts<3) AS retrying,
            count(*) FILTER (WHERE status='failed' AND attempts>=3) AS paused,
            count(*) FILTER (WHERE status='deferred') AS deferred
        FROM ({jobs}) receipts GROUP BY historical""",
        {"owner": owner},
    )
    empty = dict.fromkeys(("processed", "remaining", "retrying", "paused", "deferred", "available_on_demand"), 0)
    lanes = {r["historical"]: {k: r[k] for k in empty} for r in cur.fetchall()}
    return {"initialized": initialized, "work": work,
            "ongoing": lanes.get(False, empty), "history": lanes.get(True, empty)}


def snapshot(owner):
    import intelligence_jobs
    import knowledge_jobs

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if db.GRAPH_TASK_SCHEMA:
            cur.execute("SET LOCAL jit=off")
        cur.execute(
            """SELECT NOW() AS as_of,st.started_at,st.seeded,b.version,b.seeded_at
            FROM (SELECT %s::text AS owner) o
            LEFT JOIN intelligence_state st ON st.user_email=o.owner
            LEFT JOIN knowledge_backfills b ON b.user_email=o.owner""",
            (owner,),
        )
        state = dict(cur.fetchone())
        initialized = bool(state["seeded"] and (state["version"] or 0) >= 1)
        learning, counts = _learning(cur, owner)
        cur.execute("""SELECT claim->>'reason' AS reason,count(*) AS total,
            count(*) FILTER (WHERE wake IS NOT NULL) AS signalled
            FROM knowledge_waits WHERE user_email=%s GROUP BY 1""", (owner,))
        waits = {row["reason"]: {"total": row["total"], "signalled": row["signalled"]}
                 for row in cur.fetchall()}
        analysis = _intelligence(cur, owner, state["as_of"])
        summaries = _summaries(cur, owner)
        cur.execute(
            f"""SELECT COUNT(*) AS total,COUNT(*) FILTER (WHERE embedding IS NOT NULL) AS processed,
                COUNT(*) FILTER (WHERE embedding IS NULL) AS remaining
            FROM {graph_knowledge.ITEMS} WHERE user_email=%s AND deleted_at IS NULL""",
            (owner,),
        )
        indexing = {"unit": "facts", **dict(cur.fetchone())}
        fairness = learning_fairness.status(cur, owner)
        whatsapp_cursors = whatsapp_history.cursor_progress(cur, owner)
        cur.execute(
            """SELECT COUNT(*) AS ignored_note_versions FROM intelligence_sources
            WHERE duplicate_of_source_id IS NOT NULL AND (owner_email IS NULL OR owner_email=%s)""",
            (owner,),
        )
        deduplication = dict(cur.fetchone())
    for lane in (*learning.values(), *analysis.values(), summaries):
        lane["state"] = _state(lane, initialized)
    knowledge_workers = knowledge_jobs.get_worker_status()
    return {
        "as_of": state["as_of"],
        "knowledge_waits": waits,
        "identity_review": knowledge_routing.configuration(),
        "initialized": initialized,
        "history_caught_up": initialized
        and all(
            lane["state"] == "caught_up" for lane in (learning["history"], analysis["history"])
        ),
        "learning_cutoff": state["seeded_at"],
        "history_policy": {
            "automatic_months": learning_ownership.history_months(),
            "older_on_demand": True,
        },
        "activation_at": state["started_at"],
        "workers": {
            "learning": knowledge_workers["worker_alive"],
            "summaries": knowledge_workers["summary_worker_alive"],
            "progress": knowledge_workers["progress_worker_alive"],
            "intelligence": intelligence_jobs.get_worker_status()["worker_alive"],
        },
        "schedule": {
            "times": [f"{hour:02d}:00" for hour in intelligence_jobs.HOURS],
            "timezone": intelligence_jobs.TIMEZONE,
        },
        "counts": counts,
        "learning": learning,
        "intelligence": analysis,
        "summaries": summaries,
        "indexing": indexing,
        "whatsapp_history_cursors": whatsapp_cursors,
        "llm_admission": llm_admission.status(),
        "fairness": fairness,
        "deduplication": deduplication,
    }


_previous = {}


def coverage_delta(owner, name, stamp, counts):
    key = (owner, name)
    current = (stamp, counts["total"], counts["processed"], counts["remaining"],
               counts.get("eligible", counts["ready"]), counts.get("last_success_at"))
    prior = _previous.get(key)
    _previous[key] = current
    if not prior:
        return None
    elapsed = (stamp - prior[0]).total_seconds()
    stalled = bool(elapsed >= LOG_INTERVAL_SECONDS and prior[4] and current[4]
                   and current[5] == prior[5] and current[2] == prior[2])
    return {"window_s": round(elapsed), "total_delta": current[1]-prior[1],
                "processed_delta": current[2]-prior[2], "remaining_delta": current[3]-prior[3],
                "ready_without_progress": stalled}


def log_snapshot(owner):
    report = snapshot(owner)
    header = {
        key: report[key]
        for key in (
            "as_of",
            "initialized",
            "history_caught_up",
            "knowledge_waits",
            "identity_review",
            "workers",
            "learning_cutoff",
            "history_policy",
            "whatsapp_history_cursors",
            "activation_at",
            "schedule",
            "fairness",
            "llm_admission",
            "deduplication",
        )
    }
    logger.info("[learning] progress owner=%s %s", owner, json.dumps(header, default=str))
    lanes = {
        **{f"knowledge_{name}": value for name, value in report["learning"].items()},
        **{f"intelligence_{name}": value for name, value in report["intelligence"].items()},
        "summaries": report["summaries"],
        "indexing": report["indexing"],
    }
    for name, counts in lanes.items():
        if "ready" in counts and not counts.get("retired"):
            delta = coverage_delta(owner, name, report["as_of"], counts)
            if delta:
                counts["throughput"] = delta
                if delta["ready_without_progress"]:
                    logger.warning("[learning] ready_without_progress lane=%s ready=%d window_s=%d active=%s",
                                   name, counts.get("eligible", counts["ready"]), delta["window_s"], json.dumps(learning_activity.sample(), default=str))
        if backlog := counts.get("review_backlog"):
            # Keep long queues readable even where log lines are truncated.
            for start in range(0, len(backlog), 8):
                logger.info("[learning] review_backlog owner=%s runs=%s",
                            owner, json.dumps(backlog[start:start+8], default=str))
            counts = {**counts, "review_backlog": {"runs": len(backlog)}}
        logger.info(
            "[learning] progress owner=%s lane=%s %s", owner, name, json.dumps(counts, default=str)
        )


def log_worker_sample():
    active = learning_activity.sample()
    logger.info(
        "[learning] worker_sample active=%s admission=%s",
        json.dumps(active, default=str), json.dumps(llm_admission.status()),
    )
    if active:
        with get_conn(connect_timeout=3, options="-c statement_timeout=3000") as conn, conn.cursor() as cur:
            waits = learning_activity.database_waits(cur, active)
        logger.info("[learning] database_sample sessions=%s", json.dumps(waits))


def log_delivery_sample(owner):
    """Report durable proposals and brief receipts even if a worker is stalled."""
    with (
        get_conn(connect_timeout=3, options="-c statement_timeout=3000 -c lock_timeout=1000") as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        graph_projects.bind(cur, owner)
        probes = {
            "proposal_storage": (
                """SELECT count(*) FILTER (WHERE status='pending') AS pending,
                          count(*) FILTER (WHERE created_at>=now()-interval '24 hours') AS created_24h,
                          max(created_at) AS latest_created_at
                   FROM intelligence_proposals WHERE user_email=%s""",
                (owner,),
            ),
            "proposal_visibility": (
                f"""SELECT count(*) AS pending FROM {graph_projects.PROPOSALS} p
                    WHERE user_email=%s AND status='pending' AND {graph_projects.show_work("p")}""",
                (owner,),
            ),
            "whatsapp_history": (
                """SELECT count(*) FILTER (WHERE h.state='ready' AND h.next_attempt_at<=now()) AS ready,
                          count(*) FILTER (WHERE h.state='ready' AND h.next_attempt_at>now()) AS retry_delayed,
                          count(*) FILTER (WHERE h.state='waiting' AND h.request_id IS NOT NULL) AS sent_waiting,
                          count(*) FILTER (WHERE h.state='waiting' AND h.request_id IS NULL) AS send_unconfirmed,
                          count(*) FILTER (WHERE h.state='waiting' AND h.next_attempt_at<=now()) AS overdue,
                          count(*) FILTER (WHERE h.state IN ('waiting','stalled') AND h.reason='empty_response') AS empty_responses,
                          count(*) FILTER (WHERE h.state IN ('waiting','stalled') AND h.reason='repeated_page') AS repeated_pages,
                          count(*) FILTER (WHERE h.state='stalled') AS stalled,
                          count(*) FILTER (WHERE h.state='stalled' AND h.reason='response_timeout') AS response_timeouts,
                          count(*) FILTER (WHERE h.state='stalled' AND h.reason='request_failed') AS send_failures,
                          count(*) FILTER (WHERE h.state='stalled' AND h.reason='send_unconfirmed') AS stalled_unconfirmed,
                          count(*) FILTER (WHERE h.state='stalled' AND h.reason='source_unavailable') AS source_unavailable,
                          count(*) FILTER (WHERE h.state='complete') AS complete,
                          count(*) FILTER (WHERE h.reason='alias_covered') AS alias_covered,
                          count(*) FILTER (WHERE h.state='stalled' AND h.recovery_proof IS NULL
                             AND h.reason IN ('empty_response','repeated_page','response_timeout')) AS archive_checks_due,
                          count(*) FILTER (WHERE h.state='stalled' AND h.recovery_proof IS NOT NULL) AS checked_stalled,
                          min(h.next_attempt_at) FILTER (WHERE h.state IN ('ready','waiting')) AS next_check_at
                   FROM whatsapp_history_cursors h JOIN messaging_accounts a USING(account_id)
                   WHERE a.user_email=%s AND a.provider='whatsapp'""",
                (owner,),
            ),
            "whatsapp_stalled_archive": (
                """SELECT count(*) FILTER (WHERE h.external_chat_id LIKE '%%@g.us') AS groups,
                          count(*) FILTER (WHERE h.alternate_attempted) AS alternate_tried,
                          count(*) FILTER (WHERE NOT EXISTS (
                            SELECT FROM messaging_conversations c JOIN messaging_messages m
                              USING(account_id,conversation_id)
                            WHERE c.account_id=h.account_id AND c.external_id=h.external_chat_id
                          )) AS without_archived_messages,
                          count(*) FILTER (WHERE h.recovery_proof='peer_not_covered' AND NOT EXISTS (
                            SELECT FROM messaging_identity_mappings x JOIN whatsapp_history_cursors p
                              ON p.account_id=x.account_id AND p.external_chat_id=
                                CASE WHEN h.external_chat_id=x.lid THEN x.phone ELSE x.lid END
                            WHERE x.account_id=h.account_id AND NOT x.conflicted
                              AND h.external_chat_id IN (x.lid,x.phone)
                          )) AS without_peer_cursor
                   FROM whatsapp_history_cursors h JOIN messaging_accounts a USING(account_id)
                   WHERE a.user_email=%s AND a.provider='whatsapp' AND h.state='stalled'""",
                (owner,),
            ),
            "whatsapp_recovery": (
                """SELECT coalesce(jsonb_object_agg(proof,n),'{}') AS stalled_by_proof FROM (
                       SELECT h.recovery_proof AS proof,count(*) AS n
                       FROM whatsapp_history_cursors h JOIN messaging_accounts a USING(account_id)
                       WHERE a.user_email=%s AND a.provider='whatsapp' AND h.state='stalled'
                         AND h.recovery_proof IS NOT NULL GROUP BY h.recovery_proof
                   ) groups_by_proof""",
                (owner,),
            ),
            "whatsapp_inbox": (
                """SELECT a.state,a.enabled,a.last_capture_at AS last_staged_at,a.capture_failures,
                          count(*) FILTER (WHERE i.attempts<5 AND i.next_attempt_at<=now()) AS ready,
                          count(*) FILTER (WHERE i.attempts<5 AND i.next_attempt_at>now()) AS retry_delayed,
                          count(*) FILTER (WHERE i.attempts>=5) AS failed,
                          min(i.created_at) AS oldest_unprocessed_at
                   FROM messaging_accounts a LEFT JOIN messaging_inbox i
                        ON i.account_id=a.account_id AND i.processed_at IS NULL
                   WHERE a.user_email=%s AND a.provider='whatsapp' GROUP BY a.account_id""",
                (owner,),
            ),
            "brief_delivery": (
                """SELECT t.started_at,t.retry_at,t.failures AS trial_failures,
                          coalesce(t.lease_until>now(),false) AS leased,
                          coalesce((t.state->>'baseline_pending')::boolean,false) AS baseline_pending,
                          (SELECT count(*) FROM jsonb_each(t.state->'projects') p WHERE p.value->>'generated'='true')
                            AS generated_projects,
                          count(*) FILTER (WHERE a.outcome IS NULL AND a.arrival_id IS NOT NULL AND NOT coalesce(
                            pg_visible_in_snapshot(a.source_transaction,t.baseline_snapshot),false)) AS pending,
                          min(a.arrived_at) FILTER (WHERE a.outcome IS NULL AND NOT coalesce(
                            pg_visible_in_snapshot(a.source_transaction,t.baseline_snapshot),false)) AS oldest_pending_at,
                          count(*) FILTER (WHERE a.outcome='failed') AS failed,
                          count(*) FILTER (WHERE a.outcome IS NULL AND a.replay) AS replay_pending,
                          count(*) FILTER (WHERE a.outcome='reviewed') AS reviewed,
                          count(*) FILTER (WHERE a.outcome IN ('quiet','unchanged','unrelated','superseded')) AS skipped,
                          max(a.arrived_at) FILTER (WHERE a.outcome='reviewed') AS latest_reviewed_arrival_at,
                          max(a.arrived_at) FILTER (WHERE a.outcome IS NOT NULL) AS latest_settled_arrival_at,
                          (SELECT count(*) FROM project_brief_source_queue q
                            WHERE q.owner_email IS NULL OR q.owner_email=t.owner_email) AS awaiting_dispatch
                   FROM project_brief_trials t LEFT JOIN project_brief_arrivals a USING(trial_id)
                   WHERE t.owner_email=%s AND t.stopped_at IS NULL
                   GROUP BY t.trial_id""",
                (owner,),
            ),
        }
        counts = {}
        for name, (query, params) in probes.items():
            try:
                # Preserve the storage count if graph visibility is slow or unavailable.
                with conn.transaction():
                    cur.execute(query, params)
                    counts[name] = cur.fetchone()
            except Error as exc:
                counts[name] = {"error": type(exc).__name__, "sqlstate": exc.sqlstate}
        counts["graph_enabled"] = graph_projects.enabled()
        logger.info("[learning] delivery_sample %s", json.dumps(counts, default=str))


def sample_slow_queries(previous):
    # A minute between regular samples misses even a full ten-second timeout.
    # Only open an observer connection when a new statement crosses one second.
    current = learning_activity.slow_queries()
    pending = {lane: info for lane, (start, info) in current.items() if previous.get(lane) != start}
    if pending:
        with get_conn(connect_timeout=2, options="-c statement_timeout=1500") as conn, conn.cursor() as cur:
            waits = learning_activity.database_waits(cur, pending)
        # A connection may already have moved to another statement.
        active = learning_activity.slow_queries()
        matches = [w for w in waits if w["operation"] and w["state"] == "active"
                   and active.get(w["worker"]) == current[w["worker"]]]
        if matches:
            logger.info("[learning] slow_database_sample sessions=%s", json.dumps(matches))
    return {lane: start for lane, (start, _) in current.items()}


def worker_sample_loop(stop):
    from intelligence_jobs import _owners

    next_delivery_log = next_worker_log = 0.0
    sampled = {}
    while not stop.is_set():
        try:
            if monotonic() >= next_worker_log:
                next_worker_log = monotonic() + 60
                log_worker_sample()
            sampled = sample_slow_queries(sampled)
        except Exception as exc:
            logger.warning("[learning] worker_sample_failed error=%s", type(exc).__name__)
        if monotonic() >= next_delivery_log:
            logger.info("[learning] model_seconds %s", json.dumps(llm_admission.drain_utilization()))
            queries = learning_activity.drain_queries()
            for offset in range(0, len(queries), 10):
                logger.info("[learning] database_costs %s", json.dumps(queries[offset:offset+10]))
            for owner in sorted(_owners()):
                try:
                    log_delivery_sample(owner)
                except Exception as exc:
                    logger.warning("[learning] delivery_sample_failed error=%s sqlstate=%s",
                                   type(exc).__name__, getattr(exc, "sqlstate", None))
            next_delivery_log = monotonic() + DELIVERY_LOG_INTERVAL_SECONDS
        stop.wait(1)


def log_loop(stop):
    from intelligence_jobs import _owners

    while not stop.is_set():
        for owner in _owners():
            try:
                log_snapshot(owner)
            except Exception:
                logger.exception("[learning] progress_snapshot_failed owner=%s", owner)
        stop.wait(LOG_INTERVAL_SECONDS)
