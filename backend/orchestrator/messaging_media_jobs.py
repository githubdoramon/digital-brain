"""Durable, account-scoped messenger media job claims and guarded transitions."""

from __future__ import annotations

from uuid import uuid4

import db
from auth import allowed_account_ids
from db import get_conn

LEASE_SECONDS = 600
MAX_ATTEMPTS = 5
RETRY_SECONDS = (30, 120, 600, 1800, 3600)
ERROR_CODES = frozenset({
    "account_unavailable", "message_unavailable", "media_unavailable", "download_failed",
    "download_too_large", "unsupported_kind", "unsupported_image", "invalid_source_size",
    "audio_decode_failed", "audio_too_long", "audio_inference_failed", "image_decode_failed",
    "image_dimensions_invalid", "image_inference_failed", "image_empty_result", "empty_result",
    "storage_failed", "processing_failed", "permission_denied",
})


def claim(provider: str | None, *, download: bool, account_id: str | None = None,
          generation: int | None = None):
    """Claim one eligible row, allowing a crashed lease to be reclaimed."""
    allowed = ("pending", "downloading") if download else ("downloaded", "processing")
    new_status = "downloading" if download else "processing"
    token = uuid4().hex
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT j.job_id FROM messaging_media_jobs j
               JOIN messaging_messages m ON m.message_id=j.message_id AND m.account_id=j.account_id
               JOIN messaging_conversations c ON c.conversation_id=m.conversation_id
               JOIN messaging_accounts a ON a.account_id=j.account_id
               WHERE j.status=ANY(%s) AND j.next_attempt_at<=NOW()
                 AND (j.lease_until IS NULL OR j.lease_until<=NOW())
                 AND a.enabled AND (%s::text IS NULL OR a.provider=%s)
                 AND a.user_email=ANY(%s)
                 AND (%s::text IS NULL OR a.account_id=%s)
                 AND (%s::bigint IS NULL OR a.generation=%s)
                 AND NOT m.deleted AND j.source_fingerprint=messaging_media_fingerprint(m)
                 AND (a.provider<>'teams' OR EXISTS (
                     SELECT 1 FROM messaging_sources s WHERE s.account_id=a.account_id
                     AND s.archive_chat=c.external_id AND s.selected AND s.available))
               ORDER BY j.created_at,j.job_id FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
            (list(allowed), provider, provider, list(allowed_account_ids()), account_id, account_id, generation, generation),
        )
        row = cur.fetchone()
        if not row:
            return None
        cur.execute(
            """UPDATE messaging_media_jobs SET status=%s,lease_token=%s,
               lease_until=NOW()+(%s * INTERVAL '1 second'),attempts=attempts+1
               WHERE job_id=%s RETURNING *""",
            (new_status, token, LEASE_SECONDS, row["job_id"]),
        )
        job = dict(cur.fetchone())
        cur.execute(
            """SELECT a.provider,a.user_email,a.generation,c.external_id AS chat_id,
                      i.external_id AS sender_id,m.external_id AS external_message_id,m.thread_parent,m.attachments,m.effective_at,m.sent_at
                      ,s.kind AS source_kind,s.source_metadata,
                      EXISTS (SELECT 1 FROM messaging_revisions r WHERE r.message_id=m.message_id
                              AND r.kind='message' AND r.origin='live') AS observed_live
               FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
               JOIN messaging_conversations c USING(conversation_id)
               JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
               LEFT JOIN messaging_sources s ON s.account_id=a.account_id AND s.archive_chat=c.external_id
               WHERE m.message_id=%s AND a.account_id=%s""",
            (job["message_id"], job["account_id"]),
        )
        job.update(cur.fetchone())
        if job["provider"] in {"telegram", "whatsapp"} and not job["observed_live"]:
            job["historical"] = True
            cur.execute("UPDATE messaging_media_jobs SET historical=TRUE WHERE job_id=%s", (job["job_id"],))
        conn.commit()
        return job


def claim_download(provider: str, account_id: str, generation: int):
    return claim(provider, download=True, account_id=account_id, generation=generation)


def claim_teams_download():
    return claim("teams", download=True)


def claim_processing():
    return claim(None, download=False)


def lock_current(cur, job: dict) -> bool:
    """Fence slow work against a stolen lease, source edit, disconnect or deselection."""
    # Match the archive writer's account -> message -> job lock order.
    cur.execute("""SELECT 1 FROM messaging_accounts WHERE account_id=%s AND enabled
        AND generation=%s AND user_email=ANY(%s) FOR SHARE""",
        (job["account_id"], job["generation"], list(allowed_account_ids())))
    if cur.fetchone() is None:
        return False
    cur.execute("""SELECT 1 FROM messaging_messages m WHERE m.message_id=%s AND m.account_id=%s
        AND NOT m.deleted AND messaging_media_fingerprint(m)=%s FOR UPDATE""",
        (job["message_id"], job["account_id"], job["source_fingerprint"]))
    if cur.fetchone() is None:
        return False
    if job["provider"] == "teams":
        cur.execute("""SELECT 1 FROM messaging_sources WHERE account_id=%s AND archive_chat=%s
            AND selected AND available FOR SHARE""", (job["account_id"], job["chat_id"]))
        if cur.fetchone() is None:
            return False
    cur.execute("""SELECT 1 FROM messaging_media_jobs WHERE job_id=%s AND account_id=%s
        AND message_id=%s AND lease_token=%s AND lease_until>NOW() FOR UPDATE""",
        (job["job_id"], job["account_id"], job["message_id"], job["lease_token"]))
    return cur.fetchone() is not None


def fail(job: dict, code: str, *, terminal: str | None = None):
    if code not in ERROR_CODES:
        code = "processing_failed"
    if terminal not in {None, "failed", "unavailable", "unsupported"}:
        raise ValueError("invalid_terminal_status")
    attempts = int(job["attempts"])
    if terminal is None and attempts >= MAX_ATTEMPTS:
        terminal = "failed"
    retry_status = "pending" if job["status"] == "downloading" else "downloaded"
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_media_jobs SET status=%s,error_code=%s,
               next_attempt_at=NOW()+(%s * INTERVAL '1 second'),lease_token=NULL,lease_until=NULL
               WHERE job_id=%s AND lease_token=%s""",
            (terminal or retry_status, code, RETRY_SECONDS[min(attempts - 1, len(RETRY_SECONDS) - 1)],
             job["job_id"], job["lease_token"]),
        )
        changed = cur.rowcount == 1
        conn.commit()
    return changed


def complete(job: dict, result) -> bool:
    """Publish the result and a source revision atomically before deleting bytes."""
    with get_conn() as conn, conn.cursor() as cur:
        if not lock_current(cur, job):
            return False
        cur.execute("""UPDATE messaging_media_jobs SET status='complete',result_kind=%s,
            result_text=%s,model=%s,inspection_status=%s,completed_at=NOW(),
            lease_token=NULL,lease_until=NULL,error_code=NULL
            WHERE job_id=%s AND lease_token=%s""",
            (result.kind, result.text, result.model, result.inspection_status,
             job["job_id"], job["lease_token"]))
        if cur.rowcount != 1:
            return False
        # A new evidence revision lets the existing learning jobs observe the
        # enriched source without changing the original message or its revision.
        cur.execute("""SELECT source_id,historical FROM intelligence_sources
            WHERE kind='message' AND entity_id=%s AND owner_email=%s
            ORDER BY source_id DESC LIMIT 1""", (job["message_id"], job["user_email"]))
        prior = cur.fetchone()
        cur.execute("""SELECT intelligence_store_source('message',m.message_id,%s,
            intelligence_message_payload(m))
            FROM messaging_messages m WHERE m.message_id=%s""", (job["user_email"], job["message_id"]))
        cur.execute("""UPDATE intelligence_sources SET historical=TRUE
            WHERE source_id=(SELECT max(source_id) FROM intelligence_sources
                WHERE kind='message' AND entity_id=%s AND owner_email=%s)
              AND source_id > %s AND %s""",
            (job["message_id"], job["user_email"], prior["source_id"] if prior else 0,
             bool(job["historical"] or (prior and prior["historical"]))))
        if db.GRAPH_TASK_SCHEMA:
            cur.execute("SELECT graph_sync_message(%s)", (job["message_id"],))
        conn.commit()
        return True


def reset_missing_file(job: dict) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE messaging_media_jobs SET status='pending',detected_kind=NULL,
            next_attempt_at=NOW(),lease_token=NULL,lease_until=NULL,error_code='storage_failed'
            WHERE job_id=%s AND lease_token=%s""", (job["job_id"], job["lease_token"]))
        changed = cur.rowcount == 1
        conn.commit()
        return changed


def defer(job: dict, seconds: int) -> bool:
    """Honor a provider's rate-limit delay without consuming a retry attempt."""
    delay = max(1, int(seconds))
    retry_status = "pending" if job["status"] == "downloading" else "downloaded"
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE messaging_media_jobs SET status=%s,attempts=greatest(0,attempts-1),
            next_attempt_at=NOW()+(%s * INTERVAL '1 second'),lease_token=NULL,lease_until=NULL,
            error_code='download_failed' WHERE job_id=%s AND lease_token=%s""",
            (retry_status, delay, job["job_id"], job["lease_token"]))
        changed = cur.rowcount == 1
        conn.commit()
        return changed
