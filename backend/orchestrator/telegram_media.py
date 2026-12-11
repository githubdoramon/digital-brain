"""Download archived Telegram media using the account's existing Telethon session."""

from __future__ import annotations

import asyncio

import messaging_media_jobs as jobs
import messaging_media_storage as storage
from messaging_media_processing import MAX_SOURCE_BYTES


def peer_from_archive(chat: str):
    from telethon.tl.types import PeerChannel, PeerChat, PeerUser

    number, separator, suffix = chat.partition("@telegram.")
    types = {"user": PeerUser, "group": PeerChat, "channel": PeerChannel}
    if not separator or suffix not in types or not number.isdigit() or int(number) <= 0:
        raise ValueError("invalid_chat")
    return types[suffix](int(number))


def media_kind(message):
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

    media = getattr(message, "media", None)
    if getattr(message, "ttl_period", None) or getattr(media, "ttl_seconds", None):
        return None
    if isinstance(media, MessageMediaPhoto):
        return "image"
    if isinstance(media, MessageMediaDocument) and getattr(media, "document", None):
        mime = str(getattr(media.document, "mime_type", "") or "").lower()
        attributes = getattr(media.document, "attributes", []) or []
        if mime.startswith("audio/") or any(type(a).__name__ == "DocumentAttributeAudio" for a in attributes):
            return "audio"
        if mime.startswith("image/"):
            return "image"
    return None


async def download_one(client, job):
    """Fetch one exact message; do not download another account's media."""
    from telethon.errors import FloodWaitError

    try:
        peer = peer_from_archive(job["chat_id"])
        message = await asyncio.wait_for(
            client.get_messages(peer, ids=int(job["external_message_id"])), timeout=30
        )
        if message is None or getattr(message, "media", None) is None:
            jobs.fail(job, "message_unavailable", terminal="unavailable")
            return
        # A newer provider revision must be archived before its media is used.
        if (getattr(message, "edit_date", None) or message.date) != job["effective_at"]:
            jobs.fail(job, "download_failed")
            return
        kind = media_kind(message)
        if not kind:
            jobs.fail(job, "unsupported_kind", terminal="unsupported")
            return
        if job["declared_kind"] in ("audio", "image") and job["declared_kind"] != kind:
            jobs.fail(job, "unsupported_kind", terminal="unsupported")
            return
        size = getattr(getattr(message.media, "document", None), "size", None)
        if size is not None and int(size) > MAX_SOURCE_BYTES:
            jobs.fail(job, "download_too_large", terminal="unsupported")
            return
        with storage.temporary_download(job) as (output, path):
            async def transfer():
                total = 0
                async for chunk in client.iter_download(message.media, request_size=65536):
                    total += len(chunk)
                    if total > MAX_SOURCE_BYTES:
                        raise OverflowError("download_too_large")
                    output.write(chunk)
                if total == 0:
                    raise ValueError("empty_download")
            await asyncio.wait_for(transfer(), timeout=120)
            output.flush()
            import os
            os.fsync(output.fileno())
            storage.save_download(job, path, kind)
    except asyncio.CancelledError:
        raise
    except FloodWaitError as error:
        delay = max(1, error.seconds)
        jobs.defer(job, delay)
        return delay
    except OverflowError:
        jobs.fail(job, "download_too_large", terminal="unsupported")
    except (OSError, ValueError):
        jobs.fail(job, "download_failed")
    except Exception:
        # Provider exception text can contain IDs or message content.
        jobs.fail(job, "download_failed")


async def run(client, account_id: str, generation: int):
    while client.is_connected():
        try:
            job = await asyncio.to_thread(jobs.claim_download, "telegram", account_id, generation)
            if job:
                delay = await download_one(client, job)
                if delay:
                    await asyncio.sleep(delay)
            else:
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(5)
