"""Content-free timing for chat preparation in local service logs."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from observability.logger import get_runtime_logger

_run = ContextVar("chat_preparation_run", default=None)
logger = get_runtime_logger(__name__)


@contextmanager
def chat_preparation(run_id: str):
    token = _run.set(run_id)
    try:
        yield
    finally:
        _run.reset(token)


@contextmanager
def chat_stage(stage: str):
    run_id = _run.get()
    if run_id is None:
        yield
        return
    started = monotonic()
    logger.info("[chat_context] run=%s stage=%s status=started", run_id, stage)
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = type(exc).__name__
        raise
    finally:
        logger.info(
            "[chat_context] run=%s stage=%s status=%s seconds=%.3f",
            run_id, stage, outcome, monotonic() - started,
        )
