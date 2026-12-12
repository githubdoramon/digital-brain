"""Read selected Teams conversations into the existing sanitized inbox."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import quote

import db
import teams_connection
import teams_graph
from db import get_conn
from messaging_archive import stage_records
from messaging_history import history_cutoff
from messaging_normalization import stable_id

logger = logging.getLogger(__name__)
_stop = threading.Event()
_thread = None


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.has_hosted_media = False

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "div", "li"):
            self.parts.append("\n")
        if any("/hostedcontents/" in (value or "").lower() for _, value in attrs):
            self.has_hosted_media = True


def projection(item, source, tenant, self_id, cutoff, reply_id=None):
    if item.get("messageType", "message") != "message":
        return None
    sender = ((item.get("from") or {}).get("user") or {})
    sender_id = sender.get("id")
    sender_tenant = sender.get("tenantId") or tenant
    sent = item.get("createdDateTime")
    message_id = item.get("id")
    deleted = item.get("deletedDateTime")
    edited = item.get("lastEditedDateTime")
    partial = not sender_id or not sent
    if not message_id or (partial and (not db.GRAPH_TASK_SCHEMA or not (deleted or edited))):
        return None
    try:
        sent_time = datetime.fromisoformat((sent or deleted or edited).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if sent_time.tzinfo is None or (sent_time < cutoff and not (deleted or edited)):
        return None
    body = item.get("body") or {}
    value = str(body.get("content") or "")
    has_hosted_media = False
    if body.get("contentType") == "html":
        parser = Text()
        parser.feed(value)
        value = "".join(parser.parts).strip()
        has_hosted_media = parser.has_hosted_media
    if len(value) > 65536:
        return None
    attachments = [{"type": "attachment", "filename": str(a.get("name") or "")[:512], "size": 0}
                   for a in (item.get("attachments") or [])[:5] if isinstance(a, dict)]
    if not value and not attachments and not deleted and not has_hosted_media:
        return None
    return {"kind": "revoke" if deleted else "edit" if edited else "message", "origin": "history", "chat": source["archive_chat"],
            "sender": (stable_id(sender_tenant, sender_id) + "@teams.user") if sender_id else "", "id": str(message_id),
            "sent_at": sent_time.isoformat(), "effective_at": (deleted or edited or sent).replace("Z", "+00:00"),
            "outgoing": sender_id == self_id and sender_tenant == tenant, "name": str(sender.get("displayName") or "")[:512],
            "title": source["title"], "self_jid": stable_id(tenant, self_id) + "@teams.user",
            "body": value, "attachments": attachments, "reply_id": reply_id or item.get("replyToId"),
            "partial_metadata": partial, "thread_parent": (reply_id or item.get("replyToId") or "") if source["kind"]=="channel" else "",
            "forwarded": False, "conversation_kind": ("channel" if source["kind"] == "channel" else
                                  "direct" if source.get("source_metadata", {}).get("chat_type") == "oneOnOne" else "group")}


def sync_source(token, account, source):
    meta = source["source_metadata"]
    def q(value):
        return quote(value, safe="")
    if source["kind"] == "chat":
        base = f"/v1.0/chats/{q(meta['chat_id'])}/messages"
    else:
        base = f"/v1.0/teams/{q(meta['team_id'])}/channels/{q(meta['channel_id'])}/messages"
    cutoff = history_cutoff()
    batch = []

    def append(item, reply=None):
        record = projection(item, source, account["tenant_id"], account["microsoft_user_id"], cutoff, reply)
        if record:
            batch.append(record)
        if len(batch) >= 50:
            stage_records(account["account_id"], account["generation"], batch, selection_version=source["selection_version"])
            batch.clear()

    for items, next_url in teams_graph.page_batches(token, source.get("scan_next_url") or base):
        for item in items:
            if _stop.is_set():
                return
            append(item)
            if source["kind"] == "channel" and item.get("id"):
                for reply in teams_graph.pages(token, f"{base}/{q(item['id'])}/replies"):
                    if _stop.is_set():
                        return
                    append(reply, str(item["id"]))
        if batch:
            stage_records(account["account_id"], account["generation"], batch, selection_version=source["selection_version"])
            batch.clear()
        # Staging commits before the checkpoint. A crash between them replays safely.
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE messaging_sources s SET scan_next_url=%s FROM messaging_accounts a
                WHERE s.account_id=%s AND s.source_key=%s AND s.selected AND s.available
                AND s.selection_version=%s AND a.account_id=s.account_id AND a.enabled AND a.generation=%s""",
                (next_url, account["account_id"], source["source_key"], source["selection_version"], account["generation"]))
            if not cur.rowcount:
                return
            conn.commit()


def run_once():
    from auth import allowed_account_ids

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT a.account_id, a.user_email, a.generation, t.tenant_id, t.microsoft_user_id
            FROM messaging_accounts a JOIN teams_connections t USING(account_id)
            WHERE a.provider='teams' AND a.enabled AND a.user_email = ANY(%s)""", (list(allowed_account_ids()),))
        accounts = cur.fetchall()
    for account in accounts:
        try:
            token = teams_connection.access_token(account["account_id"])
            # Discover new chats even when the management screen is closed.
            # Failed discovery does not prevent already selected sources syncing.
            try:
                import messaging_sources

                discovered = teams_graph.discover_chats(token)
                messaging_sources.replace_discovery(account["user_email"], account["account_id"], discovered,
                                                    complete=False, generation=account["generation"])
                discovery_failed = False
            except teams_graph.TeamsRateLimited as exc:
                _stop.wait(exc.retry_after)
                continue
            except (teams_graph.TeamsGraphError, LookupError, ValueError):
                discovery_failed = True
                logger.warning("[teams] source_discovery_failed")
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT * FROM messaging_sources WHERE account_id=%s AND selected AND available", (account["account_id"],))
                sources = cur.fetchall()
            failed = discovery_failed
            for source in sources:
                if _stop.is_set():
                    return
                try:
                    sync_source(token, account, source)
                except teams_graph.TeamsRateLimited as exc:
                    failed = True
                    _stop.wait(exc.retry_after)
                    break
                except Exception:
                    failed = True
                    logger.warning("[teams] source_sync_failed")
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("""UPDATE teams_connections SET
                    last_sync_at=CASE WHEN %s THEN last_sync_at ELSE NOW() END,
                    last_error=CASE WHEN %s THEN 'sync_failed' ELSE NULL END WHERE account_id=%s""",
                    (failed, failed, account["account_id"]))
                conn.commit()
        except Exception:
            logger.warning("[teams] sync_failed")
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("UPDATE teams_connections SET last_error='sync_failed' WHERE account_id=%s", (account["account_id"],))
                conn.commit()


def _loop():
    while not _stop.is_set():
        try:
            with get_conn() as lease, lease.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(732141978) AS acquired")
                acquired = cursor.fetchone()["acquired"]
                lease.commit()
                if acquired:
                    run_once()
        except Exception:
            logger.warning("[teams] worker_failed")
        _stop.wait(300)


def start_worker():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="teams-sync", daemon=True)
    _thread.start()


def stop_worker():
    _stop.set()
    if _thread:
        _thread.join(timeout=8)
