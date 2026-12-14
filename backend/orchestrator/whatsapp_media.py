"""Private, short-lived WhatsApp download descriptors and native downloads.

Tryx requires the original media protobuf. Only its allow-listed download fields
are retained; captions, thumbnails, quoted content and raw messages are excluded.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from contextlib import suppress
from datetime import datetime
from uuid import uuid4

import messaging_media_jobs as jobs
import messaging_media_storage as storage
from db import get_conn
from messaging_media_processing import MAX_SOURCE_BYTES
from messaging_normalization import present, stable_id

FIELDS = ("mimetype", "fileSha256", "fileLength", "mediaKey", "fileEncSha256", "directPath")
WRAPPERS = ("ephemeralMessage", "documentWithCaptionMessage", "editedMessage")
MEDIA = (("imageMessage", "image"), ("audioMessage", "audio"), ("documentMessage", "document"),
         ("stickerMessage", "image"))


def valid_download_fields(media):
    # Tryx joins directPath to an authenticated CDN hostname. Without a leading
    # slash an attacker-controlled value could alter the URL authority.
    path = str(getattr(media, "directPath", "") or "")
    return (bool(re.match(r"^/(?:o[0-9]+/)?v/|^/mms/", path)) and "\\" not in path
            and "#" not in path and len(path) <= 4096
            and not any(ord(ch) <= 32 or ord(ch) >= 127 for ch in path)
            and len(getattr(media, "mediaKey", b"")) == 32
            and len(getattr(media, "fileEncSha256", b"")) == 32)


def _key(account_id, chat, sender, ident, effective_at, index):
    value = effective_at if isinstance(effective_at, datetime) else datetime.fromisoformat(effective_at)
    if value.tzinfo is None:
        raise ValueError("invalid_timestamp")
    return stable_id(account_id, chat, sender, ident, str(int(value.timestamp() * 1000)), str(index))


def seed_dir():
    path = storage.root() / "seeds"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("invalid_seed_directory")
    os.chmod(path, 0o700)
    return path


def seed_path(account_id, chat, sender, ident, effective_at, index):
    return seed_dir() / (_key(account_id, chat, sender, ident, effective_at, index) + ".seed")


def _unwrap(proto):
    for _ in range(4):
        # Explicitly avoid retaining/download of view-once content.
        if any(present(proto, name) for name in ("viewOnceMessage", "viewOnceMessageV2", "viewOnceMessageV2Extension")):
            return None
        wrapper = next((name for name in WRAPPERS if present(proto, name)), None)
        if not wrapper:
            return proto
        proto = getattr(proto, wrapper).message
    return proto


def store_seed(account_id: str, record: dict, proto, *, allowed_indices=None):
    proto = _unwrap(proto)
    if proto is None:
        return 0
    stored = 0
    # The normalizer orders all five media kinds, including unsupported ones.
    all_fields = ("imageMessage", "videoMessage", "audioMessage", "documentMessage", "stickerMessage")
    attachments = [name for name in all_fields if present(proto, name)]
    for field, kind in MEDIA:
        if field not in attachments:
            continue
        if allowed_indices is not None and attachments.index(field) not in allowed_indices:
            continue
        source = getattr(proto, field)
        if getattr(source, "viewOnce", False):
            continue
        if not valid_download_fields(source):
            continue
        length = int(getattr(source, "fileLength", 0) or 0)
        if not 0 < length <= MAX_SOURCE_BYTES:
            continue
        if kind == "document":
            mime = str(getattr(source, "mimetype", "") or "").lower()
            kind = "audio" if mime.startswith("audio/") else "image" if mime.startswith("image/") else ""
            if not kind:
                continue
        copy = type(source)()
        for name in FIELDS:
            if present(source, name):
                setattr(copy, name, getattr(source, name))
        serialized = copy.SerializeToString()
        if not serialized or len(serialized) > 16384:
            continue
        data = json.dumps({"field": field, "kind": kind, "length": length,
                           "account": account_id, "chat": record["chat"], "sender": record["sender"],
                           "message": record["id"], "effective_at": str(record["effective_at"]),
                           "index": attachments.index(field),
                           "proto": base64.b64encode(serialized).decode("ascii")}).encode("ascii")
        if sum(1 for _ in seed_dir().iterdir()) >= 10000:
            raise OSError("seed_spool_full")
        destination = seed_path(account_id, record["chat"], record["sender"], record["id"],
                                record["effective_at"], attachments.index(field))
        temporary = seed_dir() / (uuid4().hex + ".part")
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            directory = os.open(seed_dir(), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            stored += 1
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()
    return stored


def read_seed(job):
    from tryx.waproto.whatsapp_pb2 import Message
    path = seed_path(job["account_id"], job["chat_id"], job["sender_id"],
                     job["external_message_id"], job["effective_at"], job["attachment_index"])
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(32769)
    if len(raw) > 32768:
        raise ValueError("invalid_seed")
    data = json.loads(raw)
    expected_key = _key(data.get("account", ""), data.get("chat", ""), data.get("sender", ""),
                        data.get("message", ""), data.get("effective_at", ""), data.get("index", -1))
    if path.name != expected_key + ".seed":
        raise ValueError("invalid_seed")
    classes = {"imageMessage": Message.ImageMessage, "audioMessage": Message.AudioMessage,
               "documentMessage": Message.DocumentMessage, "stickerMessage": Message.StickerMessage}
    if data.get("field") not in classes or data.get("kind") not in ("audio", "image"):
        raise ValueError("invalid_seed")
    length = data.get("length")
    if not isinstance(length, int) or not 0 < length <= MAX_SOURCE_BYTES:
        raise ValueError("invalid_seed")
    media = classes[data["field"]]()
    media.ParseFromString(base64.b64decode(data["proto"], validate=True))
    if getattr(media, "viewOnce", False) or int(media.fileLength) != length or not valid_download_fields(media):
        raise ValueError("invalid_seed")
    return path, media, data["kind"], length


def reconcile_seed(path, *, connect=None):
    """Remove descriptors whose account, source revision, or completed work no longer needs them."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(32769)
    try:
        if len(raw) > 32768:
            raise ValueError("invalid_seed")
        data = json.loads(raw)
        key = _key(data["account"], data["chat"], data["sender"], data["message"], data["effective_at"], data["index"])
        if path.name != key + ".seed":
            raise ValueError("invalid_seed")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        path.unlink()
        return
    with (connect or get_conn)() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM messaging_accounts WHERE account_id=%s", (data["account"],))
        if not cur.fetchone():
            path.unlink()
            return
        cur.execute("""SELECT j.status FROM messaging_messages m
            JOIN messaging_conversations c USING(conversation_id)
            JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
            JOIN messaging_media_jobs j ON j.message_id=m.message_id
            WHERE m.account_id=%s AND c.external_id=%s AND i.external_id=%s AND m.external_id=%s
              AND m.effective_at=%s AND NOT m.deleted AND j.attachment_index=%s
              AND j.source_fingerprint=messaging_media_fingerprint(m)""",
            (data["account"], data["chat"], data["sender"], data["message"],
             data["effective_at"], data["index"]))
        row = cur.fetchone()
        if not row or row["status"] in {"downloaded", "processing", "complete", "superseded", "unsupported"}:
            path.unlink()


async def download_one(client, job):
    try:
        path, media, kind, expected = read_seed(job)
        if job["declared_kind"] in ("image", "audio") and job["declared_kind"] != kind:
            jobs.fail(job, "unsupported_kind", terminal="unsupported")
            return
        data = await asyncio.wait_for(client.download_media_bounded(media, MAX_SOURCE_BYTES), timeout=120)
        if not isinstance(data, bytes) or len(data) != expected or len(data) > MAX_SOURCE_BYTES:
            jobs.fail(job, "download_failed")
            return
        with storage.temporary_download(job) as (output, temporary):
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            if storage.save_download(job, temporary, kind):
                with suppress(FileNotFoundError):
                    path.unlink()
    except asyncio.CancelledError:
        raise
    except FileNotFoundError:
        # Old sanitized archive entries may not have recoverable descriptors.
        await request_historical_window(client, job)
        jobs.fail(job, "media_unavailable")
    except Exception:
        jobs.fail(job, "download_failed")


async def request_historical_window(client, job):
    """Ask the primary phone for a bounded window around an archived message."""
    from tryx.types import JID

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT later.external_id,later.outgoing,later.sent_at FROM messaging_messages target
            JOIN messaging_messages later ON later.account_id=target.account_id
              AND later.conversation_id=target.conversation_id AND NOT later.deleted
              AND (later.sent_at,later.message_id)>(target.sent_at,target.message_id)
            JOIN messaging_accounts a ON a.account_id=target.account_id
            WHERE target.message_id=%s AND a.enabled AND a.generation=%s
              AND NOT a.history_backfill_paused
            ORDER BY later.sent_at,later.message_id LIMIT 1""", (job["message_id"], job["generation"]))
        anchor = cur.fetchone()
    if not anchor:
        return
    user, separator, server = job["chat_id"].partition("@")
    if not separator or not user or not server:
        return
    # The descriptor may still arrive later; job retry remains bounded.
    with suppress(Exception):
        await asyncio.wait_for(client.advanced.fetch_message_history(
            JID(user, server), anchor["external_id"], anchor["outgoing"],
            int(anchor["sent_at"].timestamp() * 1000), 100), timeout=30)


def recover_history_seeds(account_id: str, generation: int, proto, self_jid: str, *, connect=None):
    """Recover descriptors only for exact, already archived current messages."""
    from messaging_normalization import history_records

    for record, message_proto in history_records(proto, self_jid, cutoff=None, include_proto=True, on_error=lambda: None):
        if not any(item["type"] in {"audio", "image", "document", "sticker"} for item in record["attachments"]):
            continue
        with (connect or get_conn)() as conn, conn.cursor() as cur:
            cur.execute("""SELECT 1 FROM messaging_accounts WHERE account_id=%s AND enabled
                AND generation=%s AND provider='whatsapp' FOR SHARE""", (account_id, generation))
            if not cur.fetchone():
                continue
            cur.execute("""SELECT m.message_id,messaging_media_fingerprint(m) AS fingerprint
                FROM messaging_messages m
                JOIN messaging_conversations c ON c.conversation_id=m.conversation_id
                JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
                WHERE m.account_id=%s AND c.external_id=%s AND i.external_id=%s
                  AND m.external_id=%s AND m.effective_at=%s AND NOT m.deleted FOR SHARE OF m""",
                (account_id, record["chat"], record["sender"], record["id"], record["effective_at"]))
            message = cur.fetchone()
            if not message:
                continue
            cur.execute("""SELECT job_id,attachment_index FROM messaging_media_jobs
                WHERE message_id=%s AND source_fingerprint=%s
                  AND status IN ('pending','downloading','failed','unavailable') FOR UPDATE""",
                (message["message_id"], message["fingerprint"]))
            matching = cur.fetchall()
            if not matching:
                continue
            count = store_seed(account_id, record, message_proto, allowed_indices={row["attachment_index"] for row in matching})
            if not count:
                continue
            cur.execute("""UPDATE messaging_media_jobs SET status='pending',attempts=0,next_attempt_at=NOW(),
                error_code=NULL WHERE job_id=ANY(%s) AND status IN ('failed','unavailable')""",
                ([row["job_id"] for row in matching],))
            conn.commit()


def wake_seeded_jobs(account_id: str, generation: int, record: dict):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE messaging_media_jobs j SET status='pending',attempts=0,next_attempt_at=NOW(),
            error_code=NULL FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
            JOIN messaging_conversations c USING(conversation_id)
            JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
            WHERE j.message_id=m.message_id AND a.account_id=%s AND a.enabled AND a.generation=%s
              AND c.external_id=%s AND i.external_id=%s AND m.external_id=%s AND m.effective_at=%s
              AND NOT m.deleted AND j.source_fingerprint=messaging_media_fingerprint(m)
              AND j.status IN ('failed','unavailable') AND j.error_code='media_unavailable'""",
            (account_id, generation, record["chat"], record["sender"], record["id"], record["effective_at"]))
        conn.commit()


async def run(connected, client_holder, account_id: str, generation: int):
    next_request = 0.0
    while True:
        try:
            await connected.wait()
            job = await asyncio.to_thread(jobs.claim_download, "whatsapp", account_id, generation)
            if job and connected.is_set() and client_holder:
                # Bound historical requests even when many old attachments have
                # no descriptor. Native retrieval itself is a best-effort hint.
                delay = next_request - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                await download_one(client_holder[0], job)
                next_request = time.monotonic() + 10
            else:
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(5)
