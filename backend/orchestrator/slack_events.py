"""Verify Slack webhooks and stage events for the authorized selected source."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import datetime

from psycopg.types.json import Jsonb

import slack_api
import slack_connection
from db import get_conn
from messaging_normalization import Origin
from slack_config import SlackApp

MAX_BODY = 512 * 1024
EVENT_ID = re.compile(r"Ev[A-Z0-9]{1,39}")


def verified(body: bytes, timestamp: str, signature: str, secret: str, *, now=None) -> bool:
    if len(timestamp) != 10 or not timestamp.isascii() or not timestamp.isdecimal():
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > 300:
        return False
    expected = hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256)
    return hmac.compare_digest(b"v0=" + expected.hexdigest().encode(), signature.encode())


def _revoke(app: SlackApp, users: list[str] | None, event_time) -> None:
    if type(event_time) is not int or not 1 <= event_time <= 253402300799:
        return
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout='1500ms'")
        cur.execute(
            """UPDATE messaging_accounts a SET state='attention',error_code='token_revoked',
            generation=generation+1 FROM slack_connections c
            WHERE (a.account_id,a.provider)=(c.account_id,'slack') AND a.enabled AND a.state='connected'
              AND c.workspace_id=%s AND c.app_id=%s AND c.connected_at < to_timestamp(%s)
              AND (%s::text[] IS NULL OR c.slack_user_id=ANY(%s))
            RETURNING a.account_id""",
            (app.workspace_id, app.app_id, event_time, users, users),
        )
        ids = [row["account_id"] for row in cur.fetchall()]
        if ids:
            cur.execute(
                "UPDATE slack_connections SET token_encrypted=NULL WHERE account_id=ANY(%s)", (ids,)
            )
        conn.commit()


def capture(payload: dict, app: SlackApp) -> None:
    team = payload.get("team_id")
    if (
        payload.get("type") != "event_callback"
        or payload.get("api_app_id") != app.app_id
        or team != app.workspace_id
        or payload.get("is_ext_shared_channel")
    ):
        return
    event_id = payload.get("event_id")
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        return
    event = payload.get("event") or {}
    if event.get("type") == "app_uninstalled":
        _revoke(app, None, payload.get("event_time"))
        return
    if event.get("type") == "tokens_revoked":
        revoked = [
            slack_api.identifier(id_) for id_ in (event.get("tokens") or {}).get("oauth", [])
        ]
        if any(revoked):
            _revoke(app, list(filter(None, revoked)), payload.get("event_time"))
        return
    users = [
        item["user_id"]
        for item in payload.get("authorizations") or []
        if item.get("team_id") == team
        and not item.get("is_bot")
        and slack_api.identifier(item.get("user_id"))
        and not item.get("is_enterprise_install")
    ]
    channel = slack_api.identifier(event.get("channel"))
    if event.get("type") != "message" or not channel or not users:
        return
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout='1500ms'")
        cur.execute(
            """SELECT a.account_id,a.generation,c.slack_user_id,s.selection_version,
            s.archive_chat,s.source_metadata,s.title,s.selected_since,c.workspace_host
            FROM slack_connections c JOIN messaging_accounts a USING(account_id)
            JOIN messaging_sources s USING(account_id)
            WHERE c.workspace_id=%s AND c.app_id=%s AND c.slack_user_id=ANY(%s) AND a.enabled
              AND a.state='connected' AND a.user_email=ANY(%s) AND s.source_key=%s AND s.selected AND s.available""",
            (team, app.app_id, users, slack_connection.allowed_owners(), f"{team}/{channel}"),
        )
        for row in cur.fetchall():
            record = slack_api.projection(
                team,
                row["slack_user_id"],
                row,
                event,
                origin=Origin.LIVE.value,
                event=event,
                host=row["workspace_host"],
            )
            if record and event.get("subtype") not in (
                None,
                "message_changed",
                "message_deleted",
                "bot_message",
                "file_share",
                "thread_broadcast",
                "reply_broadcast",
                "me_message",
            ):
                continue
            if record:
                if datetime.fromisoformat(record["sent_at"]) < row["selected_since"]:
                    record["origin"] = Origin.HISTORY.value
                cur.execute(
                    """SELECT 1 FROM slack_event_inbox WHERE account_id=%s AND event_id=%s""",
                    (row["account_id"], event_id),
                )
                if cur.fetchone():
                    continue
                cur.execute(
                    """SELECT 1 FROM slack_event_inbox
                    WHERE account_id=%s AND record IS NOT NULL OFFSET 999 LIMIT 1""",
                    (row["account_id"],),
                )
                if cur.fetchone():
                    raise slack_api.SlackError("event_queue_full")
                cur.execute(
                    """INSERT INTO slack_event_inbox
                    (account_id,event_id,generation,selection_version,record)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (
                        row["account_id"],
                        event_id,
                        row["generation"],
                        row["selection_version"],
                        Jsonb(record),
                    ),
                )
        conn.commit()
