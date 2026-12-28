from __future__ import annotations

import threading
import time
from typing import Any

import async_jobs
import documents as documents_service
import llm_admission
from db import record_job_owner
from graph_request_context import as_viewer
from job_leases import lease_heartbeat
from observability import learning_activity
from observability.logger import get_runtime_logger
from scheduled_jobs import DOCUMENT_ENHANCEMENT

logger = get_runtime_logger(__name__)
JOB_TYPE = DOCUMENT_ENHANCEMENT.job_type
RETRY_SECONDS = DOCUMENT_ENHANCEMENT.retry_seconds or 60
POLL_SECONDS = DOCUMENT_ENHANCEMENT.poll_seconds
_WORKER_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()


def enqueue_document_enhancement(
    document_id: str,
    *,
    user_email: str | None = None,
    source: str = "document_upload",
    delay_seconds: int = 0,
) -> dict[str, Any] | None:
    cleaned = str(document_id or "").strip()
    if not cleaned:
        return None
    owner = record_job_owner("documents", cleaned)
    if owner is None:
        return None

    job = async_jobs.enqueue_job(
        job_type=JOB_TYPE,
        user_email=owner,
        dedupe_key=cleaned,
        payload={
            "document_id": cleaned,
            "user_email": str(user_email or "").strip() or None,
            "source": str(source or "document_upload").strip() or "document_upload",
        },
        status_message="Queued",
        delay_seconds=delay_seconds,
        replace_existing=True,
    )
    return {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "revision": job.get("revision"),
        "document_id": cleaned,
        "next_run_at": job.get("next_run_at"),
    }


def start_worker() -> None:
    global _WORKER_THREAD
    if _WORKER_THREAD and _WORKER_THREAD.is_alive():
        return
    _STOP_EVENT.clear()
    _WORKER_THREAD = threading.Thread(target=_worker_loop, name="document-enhancement-jobs", daemon=True)
    _WORKER_THREAD.start()
    logger.info("[document_enhancement_jobs] worker started")


def stop_worker(timeout: float = 5.0) -> None:
    _STOP_EVENT.set()
    if _WORKER_THREAD and _WORKER_THREAD.is_alive():
        _WORKER_THREAD.join(timeout=timeout)


def get_worker_status() -> dict[str, Any]:
    return {
        "job_type": JOB_TYPE,
        "worker_alive": bool(_WORKER_THREAD and _WORKER_THREAD.is_alive()),
        "poll_seconds": POLL_SECONDS,
        "retry_seconds": RETRY_SECONDS,
    }


@async_jobs.background_worker("document_enhancement_jobs", poll_seconds=POLL_SECONDS)
def process_due_once() -> bool:
    job = async_jobs.claim_due_job(job_type=JOB_TYPE)
    if not job:
        return False
    job_id = str(job["job_id"])
    revision = int(job["revision"])
    started = time.monotonic()
    logger.info("[document_enhancement_jobs] started job_id=%s revision=%s", job_id, revision)
    with (
        lease_heartbeat(lambda: async_jobs.heartbeat_job(job_id, revision)),
        learning_activity.worker(JOB_TYPE),
        learning_activity.stage("enhance", revision=revision),
    ):
        return _process_claim(job, job_id, revision, started)


def _process_claim(job, job_id, revision, started):
    payload = dict(job.get("payload") or {})
    document_id = str(payload.get("document_id") or "").strip()
    user_email = str(payload.get("user_email") or "").strip() or None
    try:
        with as_viewer(job["user_email"]):
            if not document_id:
                raise ValueError("document_id is required")
            documents_service._set_enhancement_status(
                document_id,
                documents_service.DocumentEnhancementStatus.PROCESSING,
            )
            result = documents_service.enhance_document(document_id, user_email=user_email) or {}
            ocr = (result.get("raw_metadata") or {}).get("normalization_metadata") or {}
            status = documents_service.DocumentEnhancementStatus.COMPLETE
            message = None
            if ocr.get("ocr_status") in {"failed", "partial", "page_check_failed"}:
                status = documents_service.DocumentEnhancementStatus.FAILED
                message = "The file is available. Text couldn’t be read from some pages."
            documents_service._set_enhancement_status(
                document_id,
                status,
                **({"error": message} if message else {}),
            )
    except llm_admission.BackgroundDeferred:
        raise
    except async_jobs.JobSuperseded:
        # A newer revision owns the document or recovery must reclaim an expired lease.
        logger.warning(
            "[document_enhancement_jobs] claim_lost job_id=%s revision=%s elapsed_s=%.1f",
            job_id, revision, time.monotonic() - started,
        )
        return True
    except documents_service.DocumentUnavailableError:
        async_jobs.mark_succeeded(
            job_id, result={"document_id": document_id}, status_message="No changes", revision=revision,
        )
        return True
    except Exception as exc:
        logger.exception(
            "[document_enhancement_jobs] processing failed job_id=%s revision=%s document_id=%s; retrying in %ss",
            job_id,
            revision,
            document_id,
            RETRY_SECONDS,
        )
        try:
            with as_viewer(job["user_email"]):
                documents_service._set_enhancement_status(
                    document_id,
                    documents_service.DocumentEnhancementStatus.FAILED,
                    error=str(exc),
                )
        except Exception:
            logger.exception("[document_enhancement_jobs] could not persist failure state for %s", document_id)
        async_jobs.mark_failed(
            job_id,
            error=str(exc),
            status_message="Retry scheduled",
            revision=revision,
            retry_delay_seconds=RETRY_SECONDS,
        )
        return True

    published = async_jobs.mark_succeeded(
        job_id,
        result={"document_id": document_id, "enhancement_status": status.value},
        status_message="Text extraction incomplete" if message else "Completed",
        revision=revision,
    )
    logger.info(
        "[document_enhancement_jobs] finished job_id=%s revision=%s status=%s elapsed_s=%.1f",
        job_id, revision, status.value if published else "superseded", time.monotonic() - started,
    )
    return True


def _worker_loop() -> None:
    next_recovery = 0.0
    while not _STOP_EVENT.is_set():
        try:
            if time.monotonic() >= next_recovery:
                async_jobs.recover_stale_jobs(job_type=JOB_TYPE)
                next_recovery = time.monotonic() + 30
            processed = process_due_once()
        except Exception:
            logger.exception("[document_enhancement_jobs] worker tick failed")
            processed = False
        if processed:
            time.sleep(0)
        else:
            llm_admission.wait_for_poll(_STOP_EVENT, "document_enhancement_jobs", POLL_SECONDS)
