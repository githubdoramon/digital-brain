"""Content-free samples of the learning workers, independent of their leases."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic
from uuid import uuid4

from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_worker = ContextVar("learning_worker", default=None)
_instance = uuid4().hex[:12]
_active = {}
_lock = Lock()


@contextmanager
def worker(name):
    token = _worker.set(name)
    try:
        yield
    finally:
        _worker.reset(token)


def database_application_name():
    name = _worker.get()
    return f"brain-{_instance}-{name}" if name else None


@contextmanager
def stage(name, **details):
    lane = _worker.get()
    if lane is None:
        yield
        return
    started = monotonic()
    with _lock:
        previous = _active.get(lane)
        _active[lane] = (name, started, {**(previous[2] if previous else {}), **details})
    try:
        yield
    finally:
        with _lock:
            if previous is None:
                _active.pop(lane, None)
            else:
                _active[lane] = previous
        elapsed = monotonic() - started
        if elapsed >= 10:
            logger.info(
                "[learning] slow_stage worker=%s stage=%s elapsed_s=%.1f", lane, name, elapsed
            )


def sample():
    with _lock:
        now = monotonic()
        return {
            lane: {"stage": name, "elapsed_s": round(now - started, 1), **details}
            for lane, (name, started, details) in _active.items()
        }


def execute(cur, operation, statement, params=None):
    """Track static operation names without exporting SQL or its parameters."""
    lane = _worker.get()
    if lane is None:
        return cur.execute(statement, params)
    with stage(operation, database_pid=cur.connection.info.backend_pid):
        try:
            return cur.execute(statement, params)
        except Exception as exc:
            logger.warning(
                "[learning] database_operation_failed worker=%s operation=%s error=%s sqlstate=%s",
                lane, operation, type(exc).__name__, getattr(exc, "sqlstate", None),
            )
            raise


def database_waits(cur, lanes):
    applications = {f"brain-{_instance}-{lane}": lane for lane in lanes}
    cur.execute(
        """SELECT application_name, pid, state, wait_event_type, wait_event, query_id::text AS query_id,
            CASE WHEN wait_event_type='Lock' THEN pg_blocking_pids(pid) END AS blocking_pids,
            extract(epoch FROM clock_timestamp()-query_start)::bigint AS query_age_s
        FROM pg_stat_activity WHERE datname=current_database() AND application_name=ANY(%s)""",
        (list(applications),),
    )
    return [
        {
            "worker": applications[row["application_name"]],
            "pid": row["pid"],
            "operation": (
                lanes[applications[row["application_name"]]]["stage"]
                if lanes[applications[row["application_name"]]].get("database_pid") == row["pid"] else None
            ),
            "state": row["state"],
            "wait_type": row["wait_event_type"],
            "wait_event": row["wait_event"],
            "blockers": len(row["blocking_pids"]) if row["blocking_pids"] is not None else None,
            "blocking_pids": row["blocking_pids"],
            "query_id": row["query_id"] if row["state"] == "active" else None,
            "query_age_s": row["query_age_s"] if row["state"] == "active" else None,
        }
        for row in cur.fetchall()
    ]
