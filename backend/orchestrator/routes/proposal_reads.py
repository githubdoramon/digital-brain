"""Record each list separately so a slow or failed request is attributable."""

from time import monotonic

from db import bounded_graph_reads
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def read_proposals(section, reader, *args, **kwargs):
    started = monotonic()
    try:
        with bounded_graph_reads():
            rows = reader(*args, **kwargs)
    except Exception as exc:
        logger.warning(
            "[proposals] list=%s elapsed_ms=%.0f error=%s sqlstate=%s",
            section, 1000 * (monotonic() - started), type(exc).__name__, getattr(exc, "sqlstate", None),
        )
        raise
    logger.info("[proposals] list=%s elapsed_ms=%.0f rows=%s", section, 1000 * (monotonic() - started), len(rows))
    return rows
