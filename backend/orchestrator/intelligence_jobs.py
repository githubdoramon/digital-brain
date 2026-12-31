"""Twice-daily analysis with durable runs, recoverable leases and quiet results."""

from __future__ import annotations

import threading
from datetime import datetime, time, timedelta
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.errors import LockNotAvailable, QueryCanceled

import db
import feedback_trace
import graph_saved_waits
import intelligence
import intelligence_followup
import intelligence_model
import intelligence_pending
import intelligence_reanalysis
import learning_fairness
import llm_admission
from db import get_conn
from job_leases import HEARTBEAT_SECONDS, LEASE_INTERVAL_SQL, LEASE_SECONDS, lease_heartbeat
from learning_failures import rejection_details
from llm_policy import LLMRequestRejected, failure_code
from observability import learning_activity
from observability.instrumentation import traced_intelligence_run
from observability.logger import get_runtime_logger

JOB_TYPE = "scheduled_intelligence"
TIMEZONE = "Europe/Lisbon"
HOURS = (5, 19)
POLL_SECONDS = 30
MAX_SKIPPED_BATCHES_PER_TURN = 16
_STOP = threading.Event()
_THREAD = None
logger = get_runtime_logger(__name__)


def latest_slot(now):
    local = now.astimezone(ZoneInfo(TIMEZONE))
    day = local.date()
    hour = next((h for h in reversed(HOURS) if local.hour >= h), None)
    if hour is None:
        day -= timedelta(days=1)
        hour = HOURS[-1]
    return datetime.combine(day, time(hour), ZoneInfo(TIMEZONE))


@learning_activity.stage("schedule")
def enqueue_due(owner, *, now=None):
    now = now or intelligence.utcnow()
    intelligence.initialize(owner)
    requeue_deferred(owner)
    slot = latest_slot(now)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT started_at FROM intelligence_state WHERE user_email = %s", (owner,))
        started = cur.fetchone()["started_at"]
        if slot < started:
            return False
        cur.execute(
            """INSERT INTO intelligence_runs(run_id, user_email, slot, cutoff)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (intelligence.key(owner, slot.isoformat()), owner, slot.isoformat(), now),
        )
        created = cur.rowcount > 0
        conn.commit()
        return created


@learning_activity.stage("claim")
def claim_run(owners):
    if not owners:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        # Lock owner state before choosing a run: backlog and scheduled work for
        # the same owner cannot infer/apply concurrently across server instances.
        cur.execute(
            """SELECT s.user_email,s.recovery_turn FROM intelligence_state s WHERE s.user_email = ANY(%s)
            AND EXISTS(SELECT 1 FROM intelligence_runs r WHERE r.user_email = s.user_email
                AND NOT r.knowledge_only AND r.status <> 'succeeded' AND r.next_attempt_at <= NOW()
                AND (r.lease_until IS NULL OR r.lease_until <= NOW()))
            AND NOT EXISTS(SELECT 1 FROM intelligence_runs active WHERE active.user_email = s.user_email
                AND NOT active.knowledge_only AND active.lease_until > NOW())
            AND NOT EXISTS(SELECT FROM intelligence_work_watch w
                WHERE w.user_email=s.user_email AND w.lease_until>now())
            ORDER BY s.last_claimed_at NULLS FIRST,s.user_email FOR UPDATE SKIP LOCKED LIMIT 1""",
            (list(owners),),
        )
        owner = cur.fetchone()
        if not owner:
            return None
        # Keep recovery turns on the newest covering cutoff. Rotate older
        # runs on the other fresh turn, independent of failed admission polls.
        cur.execute(
            """SELECT * FROM intelligence_runs WHERE user_email = %s AND NOT knowledge_only AND status <> 'succeeded'
            AND next_attempt_at <= NOW() AND (lease_until IS NULL OR lease_until <= NOW())
            ORDER BY CASE WHEN %s THEN cutoff END DESC,
                started_at NULLS FIRST,cutoff,run_id FOR UPDATE LIMIT 1""",
            (owner["user_email"], owner["recovery_turn"] not in (2, 5)),
        )
        run = dict(cur.fetchone())
        token = uuid4().hex
        cur.execute(
            f"""UPDATE intelligence_runs SET status='running', lease_token=%s,
            lease_until=NOW() + {LEASE_INTERVAL_SQL}, error_code=NULL,started_at=NOW() WHERE run_id=%s""",
            (token, run["run_id"]),
        )
        if run["status"] == "running":
            logger.info(
                "[intelligence] run_recovered run_id=%s previous_lease_until=%s",
                run["run_id"],
                run["lease_until"],
            )
        learning_fairness.record_claim(
            cur, "intelligence", run["user_email"], run["knowledge_only"]
        )
        conn.commit()
        return {**run, "lease_token": token, "recovery_turn": owner["recovery_turn"]}


def requeue_deferred(owner):
    with get_conn() as conn, conn.cursor() as cur:
        proposal_retry = ""
        if db.GRAPH_TASK_SCHEMA:
            intelligence.graph_projects.bind(cur, owner)
            proposal_retry = f"OR EXISTS({intelligence_reanalysis.DUE_RETRY})"
        # A pending covering run already owns retry work. Wake at most the latest
        # completed covering run; never reset a successful normal review.
        cur.execute(
            f"""UPDATE intelligence_runs SET status='pending',next_attempt_at=NOW()
            WHERE run_id=(SELECT r.run_id FROM intelligence_runs r
                WHERE r.user_email=%s AND NOT r.knowledge_only AND r.status='succeeded'
                AND NOT EXISTS(SELECT 1 FROM intelligence_runs active WHERE active.user_email=r.user_email
                    AND NOT active.knowledge_only AND active.status<>'succeeded')
                AND (EXISTS(SELECT 1 FROM intelligence_failures f JOIN intelligence_sources s USING(source_id)
                    WHERE f.user_email=r.user_email AND f.knowledge_only=r.knowledge_only
                    AND s.observed_at<=r.cutoff AND f.next_attempt_at<=NOW()
                    AND {intelligence.outstanding_failure_sql()}) {proposal_retry})
                ORDER BY r.cutoff DESC,r.run_id LIMIT 1)""",
            (owner,),
        )
        conn.commit()


@learning_activity.stage("finish_run")
def finish_run(run, *, more=False, failed=False):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE intelligence_runs SET status=%s, lease_until=NULL, lease_token=NULL,
            error_code=%s, next_attempt_at=NOW() + (%s * INTERVAL '1 second')
            WHERE run_id=%s AND lease_token=%s""",
            (
                "failed" if failed else "pending" if more else "succeeded",
                "analysis_failed" if failed else None,
                300 if failed else 1,
                run["run_id"],
                run["lease_token"],
            ),
        )
        changed = bool(cur.rowcount)
        if changed and more and not run["knowledge_only"]:
            cur.execute(
                "UPDATE intelligence_state SET recovery_turn=mod(recovery_turn+1,6) WHERE user_email=%s",
                (run["user_email"],),
            )
        if changed and not more and not failed and not run["knowledge_only"]:
            cur.execute(
                "UPDATE intelligence_state SET last_success_at=NOW() WHERE user_email=%s",
                (run["user_email"],),
            )
        conn.commit()
    if changed:
        if more:
            return
        try:
            counts = intelligence.progress(
                run["user_email"], run["cutoff"], knowledge_only=run["knowledge_only"]
            )
            logger.info(
                "[intelligence] run_%s mode=%s %s",
                "failed" if failed else "drained",
                "history" if run["knowledge_only"] else "scheduled",
                " ".join(f"{name}={value}" for name, value in counts.items()),
            )
        except Exception:
            # Reporting must never turn a committed run into a failure.
            logger.warning("[intelligence] progress_snapshot_unavailable")


@llm_admission.background_work("intelligence", poll_seconds=POLL_SECONDS)
def process_once(owners, *, prefer_followup=False):
    if llm_admission.still_waiting():
        return True  # Poll promptly without rotating leases while the model is busy.
    if prefer_followup and owners and intelligence_followup.process(owners):
        return True
    run = claim_run(owners)
    if not run:
        return intelligence_followup.process(owners) if owners and not prefer_followup else False
    try:
        with (
            learning_activity.stage("process_batch", cutoff=run["cutoff"], batches_at_claim=run.get("batches")),
            _heartbeat(run),
            feedback_trace.operation('intelligence'),
        ):
            return _process_run(run)
    except llm_admission.BackgroundDeferred as exc:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE intelligence_runs SET status='pending',lease_token=NULL,lease_until=NULL,
                error_code=%s,next_attempt_at=NOW()+(%s*INTERVAL '1 second')
                WHERE run_id=%s AND lease_token=%s""",
                (exc.reason, exc.delay, run["run_id"], run["lease_token"]),
            )
            conn.commit()
        logger.debug("[intelligence] run_deferred cutoff=%s reason=%s delay_s=%d", run["cutoff"], exc.reason, exc.delay)
        return True
    except Exception as exc:
        finish_run(run, failed=True)
        logger.warning(
            "[intelligence] analysis batch failed; retry scheduled reason=%s error=%s sqlstate=%s cutoff=%s",
            failure_code(exc), type(exc).__name__, getattr(exc, "sqlstate", None), run["cutoff"],
        )
        return True


def _heartbeat(run):
    def renew():
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""UPDATE intelligence_runs SET lease_until=NOW() + {LEASE_INTERVAL_SQL}
                WHERE run_id=%s AND lease_token=%s AND status='running' AND lease_until>NOW()""",
                (run["run_id"], run["lease_token"]),
            )
            conn.commit()
            return bool(cur.rowcount)

    return lease_heartbeat(renew)


def _select_work(run):
    """Two fresh turns per recovery turn. Alternate initial and review retries."""
    owner, cutoff = run["user_email"], run["cutoff"]
    turn = run.get("recovery_turn", 0)
    if run["knowledge_only"]:
        return intelligence.next_batch(owner, cutoff, knowledge_only=True), [], False
    # Fall through immediately when a lane is empty. A retry never advances
    # the normal review cursor, even when it runs ahead of initial processing.
    recovery = ("review_retry", "retry") if turn >= 3 else ("retry", "review_retry")
    # When older cutoffs have no fresh work, share their unused turns
    # between both recovery queues instead of always draining extraction first.
    order = (*recovery, "fresh", "review") if turn in (1, 4) else ("fresh", "review", *recovery)
    for lane in order:
        if lane == "review" and run["reviewed"]:
            continue
        review = lane in ("review", "review_retry")
        retry = lane in recovery
        rows = intelligence.next_batch(
            owner, cutoff, review=review, retry_only=retry, fresh_only=not retry,
            after_source=run.get("review_cursor", 0) if lane == "review" else 0,
        )
        if rows:
            logger.info("[intelligence] selected lane=%s turn=%d parts=%d", lane, turn, len(rows))
            return ([], rows, retry) if review else (rows, [], False)
    return [], [], False


@traced_intelligence_run()
def _process_run(run):
    logger.debug(
        "[intelligence] run_started mode=%s owner=%s run_id=%s cutoff=%s",
        "history" if run["knowledge_only"] else "scheduled",
        run["user_email"],
        run["run_id"],
        run["cutoff"],
    )
    model_batches = 0
    for _ in range(MAX_SKIPPED_BATCHES_PER_TURN):
        if _STOP.is_set():
            finish_run(run, more=True)
            return True
        if db.GRAPH_TASK_SCHEMA and not run["knowledge_only"]:
            with learning_activity.stage("reanalyse_pending_proposal"):
                if intelligence_reanalysis.review_next(run):
                    finish_run(run, more=True)
                    return True
        batch, review_batch, review_retry = _select_work(run)
        if not batch:
            if review_batch or (not run["knowledge_only"] and not run["reviewed"]):
                if intelligence_model.eligible_sources(review_batch):
                    llm_admission.background_ready(raise_if_blocked=True)
                try:
                    with learning_activity.stage(
                        "review_batch", source_parts=len(review_batch), review_retry=review_retry,
                    ):
                        context, findings = (
                            intelligence_model.analyze(run["user_email"], review_batch, durable_splits=True)
                            if review_batch
                            else ({}, [])
                        )
                except (
                    intelligence_model.InvalidModelOutput,
                    intelligence_model.LLMOutputExhaustedError,
                    intelligence_model.SourceBatchSplit,
                    LLMRequestRejected,
                ) as exc:
                    _reject_batch(run, review_batch, exc, review=True)
                    break
                except (QueryCanceled, LockNotAvailable) as exc:
                    _defer_database_batch(run, review_batch, exc, review=True)
                    break
                llm_admission.release_after_inference()
                intelligence.apply_batch(
                    run["user_email"],
                    run,
                    review_batch,
                    context,
                    findings,
                    review=True,
                    advance_review=bool(review_batch) and not review_retry,
                    finish_review=not review_batch,
                )
            more = bool(review_batch)
            if not more and not run["knowledge_only"]:
                if db.GRAPH_TASK_SCHEMA:
                    with learning_activity.stage("review_saved_waits"):
                        try:
                            more = graph_saved_waits.review_next(run["user_email"])
                        except intelligence_model.LLMOutputExhaustedError as exc:
                            # review_next already committed this item's five-minute
                            # delay. Yield the model turn without delaying the run.
                            logger.warning("[intelligence] saved_wait_postponed reason=%s", exc.code)
                            more = True
                if not more:
                    with learning_activity.stage("review_pending"):
                        more = intelligence_pending.review_next(run)
            finish_run(run, more=more)
            return True
        needs_model = bool(intelligence_model.eligible_sources(batch))
        try:
            if needs_model:
                llm_admission.background_ready(raise_if_blocked=True)
                model_batches += 1
                with learning_activity.stage("extract_batch", source_parts=len(batch)):
                    context, findings = intelligence_model.analyze(
                        run["user_email"], batch, knowledge_only=run["knowledge_only"], durable_splits=True
                    )
            else:
                context, findings = {}, []
        except (
            intelligence_model.InvalidModelOutput,
            intelligence_model.LLMOutputExhaustedError,
            intelligence_model.SourceBatchSplit,
            LLMRequestRejected,
        ) as exc:
            _reject_batch(run, batch, exc)
            break
        except (QueryCanceled, LockNotAvailable) as exc:
            _defer_database_batch(run, batch, exc)
            break
        if _STOP.is_set():
            finish_run(run, more=True)
            return True
        llm_admission.release_after_inference()
        intelligence.apply_batch(run["user_email"], run, batch, context, findings)
        if needs_model:
            if model_batches >= learning_fairness.INTELLIGENCE_BATCHES_PER_TURN:
                break
        else:
            logger.info("[intelligence] skipped_sources_drained source_parts=%d", len(batch))
    finish_run(run, more=True)
    return True


@learning_activity.stage("persist_rejection")
def _reject_batch(run, batch, error, *, review=False):
    code = getattr(error, "reason", None) or error.code
    # Multi-source failures narrow their claims without spending every source's
    # retry budget. Even invalid JSON cannot identify an individual bad source.
    size = max(1, len(batch) // 2) if len(batch) > 1 else None
    if isinstance(error, intelligence_model.SourceBatchSplit):
        size = error.size
    intelligence.defer_batch(
        run["user_email"], run, batch, code, review=review,
        details=rejection_details(error, batch), split_size=size,
    )
    log = logger.info if size else logger.warning
    log(
        "[intelligence] batch_%s reason=%s parts=%d retry_batch_limit=%s refs=%s",
        "split" if size else "rejected", code, len(batch), size or 1,
        [row.get("ref") for row in batch],
    )


def _defer_database_batch(run, batch, error, *, review=False):
    intelligence.defer_batch(
        run["user_email"], run, batch, "database_wait", review=review, transient=True,
        split_size=max(1, len(batch) // 2), details={"sqlstate": error.sqlstate},
    )
    logger.warning("[intelligence] batch_deferred reason=database_wait review=%s parts=%d sqlstate=%s",
                   review, len(batch), error.sqlstate)


def _owners():
    from auth import ALLOWED_USERS, DEV_BYPASS_AUTH, DEV_USER_EMAIL

    return {DEV_USER_EMAIL} if DEV_BYPASS_AUTH else set(ALLOWED_USERS)


@learning_activity.worker("intelligence")
def _loop():
    next_schedule_check = 0.0
    turn = 0
    while not _STOP.is_set():
        try:
            owners = _owners()
            if monotonic() >= next_schedule_check:
                for owner in owners:
                    enqueue_due(owner)
                    intelligence_followup.bootstrap(owner)
                next_schedule_check = monotonic() + POLL_SECONDS
            turn = (turn + 1) % 3
            processed = process_once(owners, prefer_followup=turn == 0)
        except Exception as exc:
            logger.warning("[intelligence] worker_tick_failed error=%s sqlstate=%s",
                           type(exc).__name__, getattr(exc, "sqlstate", None))
            processed = False
        llm_admission.wait_for_poll(_STOP, "intelligence", 1 if processed else POLL_SECONDS)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="scheduled-intelligence", daemon=True)
    _THREAD.start()


def stop_worker(timeout=5):
    _STOP.set()
    if _THREAD and _THREAD.is_alive():
        _THREAD.join(timeout=timeout)


def get_worker_status():
    return {
        "job_type": JOB_TYPE,
        "worker_alive": bool(_THREAD and _THREAD.is_alive()),
        "time_local": [f"{hour:02d}:00" for hour in HOURS],
        "timezone_name": TIMEZONE,
        "poll_seconds": POLL_SECONDS,
        "lease_seconds": LEASE_SECONDS,
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "max_current_turns": learning_fairness.MAX_CURRENT_TURNS,
        "batches_per_turn": learning_fairness.INTELLIGENCE_BATCHES_PER_TURN,
    }
