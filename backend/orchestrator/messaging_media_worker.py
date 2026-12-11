"""One bounded inference lane for downloaded messenger media."""

from __future__ import annotations

import logging
import threading
import time

import messaging_media_jobs as jobs
import messaging_media_processing as processing
import messaging_media_storage as storage
from source_inspection import SourceContext

logger = logging.getLogger(__name__)
_STOP = threading.Event()
_THREAD = None
PERMANENT = {"invalid_source_size", "unsupported_image", "audio_decode_failed", "audio_too_long",
             "image_dimensions_invalid", "image_decode_failed", "unsupported_kind"}


def process_one() -> bool:
    job = jobs.claim_processing()
    if not job:
        return False
    try:
        try:
            data = storage.read_download(job["job_id"])
        except FileNotFoundError:
            jobs.reset_missing_file(job)
            return True
        context = SourceContext(job["user_email"], job["provider"], job["message_id"], job["detected_kind"])
        result = processing.process(data, job["detected_kind"], context)
        if jobs.complete(job, result):
            storage.cleanup_complete(job["job_id"])
    except processing.MediaProcessingError as exc:
        code = str(exc)
        jobs.fail(job, code, terminal="unsupported" if code in PERMANENT else None)
    except Exception:
        # Never log source material, inference output, URLs or provider errors.
        jobs.fail(job, "processing_failed")
    return True


def _run():
    next_cleanup = 0.0
    while not _STOP.is_set():
        try:
            if time.monotonic() >= next_cleanup:
                storage.reconcile()
                next_cleanup = time.monotonic() + 60
            if not process_one():
                _STOP.wait(5)
        except Exception:
            logger.warning("[messaging_media] worker_failed")
            _STOP.wait(5)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_run, name="messaging-media", daemon=True)
    _THREAD.start()


def stop_worker():
    _STOP.set()
    if _THREAD:
        _THREAD.join(timeout=3)
