"""Selected Teams message media via Microsoft Graph and scoped file access."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlsplit

import requests

import messaging_media_jobs as jobs
import messaging_media_storage as storage
import teams_connection
import teams_graph
from db import get_conn
from messaging_media_processing import MAX_SOURCE_BYTES
from visual_inspection import _sniff_mime_type

_STOP = threading.Event()
_THREAD = None
MAX_HOSTED = 100


class TeamsMediaError(Exception):
    def __init__(self, code: str, *, terminal=None, retry_after=0):
        super().__init__(code)
        self.terminal = terminal
        self.retry_after = retry_after


def message_path(job):
    meta = job.get("source_metadata") or {}
    def q(value):
        return quote(str(value), safe="")
    message = q(job["external_message_id"])
    if job.get("source_kind") == "chat" and meta.get("chat_id"):
        return f"/v1.0/chats/{q(meta['chat_id'])}/messages/{message}"
    if job.get("source_kind") == "channel" and meta.get("team_id") and meta.get("channel_id"):
        root = q(job.get("thread_parent") or job["external_message_id"])
        base = f"/v1.0/teams/{q(meta['team_id'])}/channels/{q(meta['channel_id'])}/messages/{root}"
        return base + (f"/replies/{message}" if job.get("thread_parent") else "")
    raise TeamsMediaError("message_unavailable", terminal="unavailable")


def _read(response, limit):
    if response.status_code == 429:
        value = response.headers.get("Retry-After", "60")
        delay = int(value) if value.isdigit() else 60
        raise TeamsMediaError("download_failed", retry_after=max(5, min(delay, 3600)))
    if response.status_code in (401, 403):
        raise TeamsMediaError("permission_denied")
    if response.status_code in (404, 410):
        raise TeamsMediaError("media_unavailable", terminal="unavailable")
    if response.status_code != 200:
        raise TeamsMediaError("download_failed")
    size = response.headers.get("Content-Length")
    if size and size.isdigit() and int(size) > limit:
        raise TeamsMediaError("download_too_large", terminal="unsupported")
    started = time.monotonic()
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        if time.monotonic() - started > 120:
            raise TeamsMediaError("download_failed")
        body.extend(chunk)
        if len(body) > limit:
            raise TeamsMediaError("download_too_large", terminal="unsupported")
    return bytes(body)


def graph_get(path, token, *, binary=False):
    if not path.startswith("/v1.0/"):
        raise TeamsMediaError("download_failed")
    try:
        with requests.get(teams_graph.GRAPH_ORIGIN + path, headers={"Authorization": f"Bearer {token}"},
                          timeout=(5, 30), allow_redirects=False, stream=True) as response:
            data = _read(response, MAX_SOURCE_BYTES if binary else 1024 * 1024)
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    except requests.RequestException:
        raise TeamsMediaError("download_failed") from None
    if binary:
        return data, content_type
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeError):
        raise TeamsMediaError("download_failed") from None
    if not isinstance(obj, dict):
        raise TeamsMediaError("download_failed")
    return obj


def current_message(path, token, job):
    message = graph_get(path, token)
    if message.get("deletedDateTime"):
        raise TeamsMediaError("message_unavailable", terminal="unavailable")
    try:
        effective = datetime.fromisoformat((message.get("lastEditedDateTime") or message["createdDateTime"]).replace("Z", "+00:00"))
    except (KeyError, ValueError, TypeError):
        raise TeamsMediaError("download_failed") from None
    if effective != job["effective_at"]:
        raise TeamsMediaError("download_failed")
    return message


def hosted_items(path, token):
    items = []
    next_path = path + "/hostedContents"
    seen = set()
    started = time.monotonic()
    while next_path:
        if next_path in seen or time.monotonic() - started > 120:
            raise TeamsMediaError("download_failed")
        seen.add(next_path)
        page = graph_get(next_path, token)
        values = page.get("value")
        if not isinstance(values, list):
            raise TeamsMediaError("download_failed")
        items.extend(values)
        if len(items) > MAX_HOSTED:
            raise TeamsMediaError("download_too_large", terminal="unsupported")
        next_url = page.get("@odata.nextLink")
        if next_url:
            parsed = urlsplit(next_url)
            if (parsed.scheme != "https" or parsed.hostname != "graph.microsoft.com"
                    or parsed.port not in (None, 443) or parsed.username or parsed.password
                    or not parsed.path.startswith("/v1.0/")):
                raise TeamsMediaError("download_failed")
            next_path = parsed.path + ("?" + parsed.query if parsed.query else "")
        else:
            next_path = None
    ids = [item.get("id") for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)]
    if len(ids) != len(items) or len(set(ids)) != len(ids):
        raise TeamsMediaError("download_failed")
    return sorted(ids)


def hosted_key(identifier):
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()


def finish_discovery(job, ids):
    with get_conn() as conn, conn.cursor() as cur:
        if not jobs.lock_current(cur, job):
            return False
        for index, identifier in enumerate(ids, 100):
            cur.execute("""INSERT INTO messaging_media_jobs(account_id,message_id,attachment_index,
                source_fingerprint,declared_kind,hosted_key,historical)
                SELECT %s,%s,%s,%s,'attachment',%s,%s WHERE NOT EXISTS (
                  SELECT 1 FROM messaging_media_erased e WHERE e.message_id=%s
                    AND (e.attachment_index=%s OR e.hosted_key=%s))
                ON CONFLICT(message_id,attachment_index,source_fingerprint) DO NOTHING""",
                (job["account_id"], job["message_id"], index, job["source_fingerprint"],
                 hosted_key(identifier), job["historical"], job["message_id"], index, hosted_key(identifier)))
        cur.execute("""UPDATE messaging_media_jobs SET status='discovered',completed_at=NOW(),
            cleaned_at=NOW(),lease_token=NULL,lease_until=NULL,error_code=NULL
            WHERE job_id=%s AND lease_token=%s""", (job["job_id"], job["lease_token"]))
        conn.commit()
        return cur.rowcount == 1


def _share_url(url):
    if not isinstance(url, str) or len(url) > 8192:
        raise TeamsMediaError("unsupported_kind", terminal="unsupported")
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
            or not hostname.endswith((".sharepoint.com", ".sharepoint-df.com"))):
        raise TeamsMediaError("unsupported_kind", terminal="unsupported")
    return "u!" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _download_share(share, token):
    path = f"/v1.0/shares/{quote(share, safe='')}/driveItem/content"
    try:
        with requests.get(teams_graph.GRAPH_ORIGIN + path, headers={"Authorization": f"Bearer {token}"},
                          timeout=(5, 30), allow_redirects=False, stream=True) as response:
            if response.status_code == 200:
                return _read(response, MAX_SOURCE_BYTES), response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            if response.status_code not in (301, 302, 303, 307, 308):
                _read(response, MAX_SOURCE_BYTES)
            location = response.headers.get("Location", "")
        parsed = urlsplit(location)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not any(host.endswith(suffix) for suffix in (".sharepoint.com", ".sharepoint-df.com", ".1drv.com"))):
            raise TeamsMediaError("download_failed")
        # A preauthenticated download URL is fetched without the Graph token.
        with requests.get(location, timeout=(5, 30), allow_redirects=False, stream=True) as response:
            return _read(response, MAX_SOURCE_BYTES), response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    except requests.RequestException:
        raise TeamsMediaError("download_failed") from None


def classify(data, content_type):
    if _sniff_mime_type(data) in {"image/jpeg", "image/png", "image/webp", "image/tiff", "image/bmp", "image/gif"}:
        return "image"
    if content_type.startswith("video/"):
        raise TeamsMediaError("unsupported_kind", terminal="unsupported")
    if content_type.startswith("audio/") or (data.startswith((b"OggS", b"fLaC", b"ID3", b"RIFF")) or
            (len(data) >= 12 and data[4:8] == b"ftyp")):
        return "audio"
    raise TeamsMediaError("unsupported_kind", terminal="unsupported")


def download_one(job):
    try:
        token = teams_connection.access_token(job["account_id"])
        path = message_path(job)
        message = current_message(path, token, job)
        if job["declared_kind"] == "discover":
            finish_discovery(job, hosted_items(path, token))
            return
        if job.get("hosted_key"):
            ids = hosted_items(path, token)
            identifier = next((value for value in ids if hosted_key(value) == job["hosted_key"]), None)
            if not identifier:
                raise TeamsMediaError("media_unavailable", terminal="unavailable")
            data, mime = graph_get(path + "/hostedContents/" + quote(identifier, safe="") + "/$value", token, binary=True)
        else:
            attachments = message.get("attachments") or []
            index = job["attachment_index"]
            if not isinstance(attachments, list) or not 0 <= index < len(attachments):
                raise TeamsMediaError("media_unavailable", terminal="unavailable")
            attachment = attachments[index]
            if not isinstance(attachment, dict) or attachment.get("contentType") != "reference" or not attachment.get("contentUrl"):
                raise TeamsMediaError("unsupported_kind", terminal="unsupported")
            file_token = teams_connection.access_token(job["account_id"], files=True)
            data, mime = _download_share(_share_url(attachment["contentUrl"]), file_token)
        kind = classify(data, mime)
        with storage.temporary_download(job) as (output, temporary):
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            storage.save_download(job, temporary, kind)
    except TeamsMediaError as error:
        jobs.fail(job, str(error), terminal=error.terminal)
        return error.retry_after
    except ValueError:
        jobs.fail(job, "permission_denied")
    except Exception:
        jobs.fail(job, "download_failed")


def _run():
    while not _STOP.is_set():
        try:
            job = jobs.claim_teams_download()
            if job:
                delay = download_one(job)
                _STOP.wait(max(0.5, delay or 0))
            else:
                _STOP.wait(5)
        except Exception:
            _STOP.wait(5)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_run, name="teams-media", daemon=True)
    _THREAD.start()


def stop_worker():
    _STOP.set()
    if _THREAD:
        _THREAD.join(timeout=3)
