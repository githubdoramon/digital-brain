"""Read-only Slack Web API and archive projections."""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import requests

from messaging_normalization import MAX_TEXT

USER_SCOPES = frozenset(
    f"{kind}:{access}"
    for kind in ("channels", "groups", "im", "mpim")
    for access in ("read", "history")
) | {"users:read"}
CONVERSATION_TYPES = "public_channel,private_channel,im,mpim"
TIMEOUT = (3, 10)
_ID = re.compile(r"[A-Z][A-Z0-9]{1,39}")
_TS = re.compile(r"[1-9][0-9]{0,10}\.[0-9]{6}")
_WORKSPACE_HOST = re.compile(r"https://([a-z0-9-]+\.slack\.com)/?")


class SlackError(Exception):
    def __init__(self, code: str, retry_after: int = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def identifier(value) -> str:
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def message_ts(value) -> str:
    return value if isinstance(value, str) and _TS.fullmatch(value) else ""


def instant(ts: str) -> datetime:
    seconds, micros = ts.split(".")
    return datetime.fromtimestamp(int(seconds), timezone.utc) + timedelta(microseconds=int(micros))


def boundary(value: datetime) -> str:
    delta = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return f"{delta.days * 86400 + delta.seconds}.{delta.microseconds:06d}"


def chat_key(team: str, channel: str) -> str:
    return f"{team}/{channel}@slack.conversation"


def actor_key(team: str, actor: str) -> str:
    return f"{team}/{actor}@slack.user"


def workspace_host(url) -> str:
    match = _WORKSPACE_HOST.fullmatch(url) if isinstance(url, str) else None
    return match[1] if match else ""


def request(method: str, *, token=None, data=None, params=None, auth=None) -> dict:
    try:
        response = requests.request(
            "POST" if data is not None else "GET",
            f"https://slack.com/api/{method}",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            params=params,
            data=data,
            auth=auth,
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        if response.status_code == 429:
            delay = response.headers.get("Retry-After", "")
            raise SlackError(
                "rate_limited",
                max(1, int(delay))
                if delay.isascii() and delay.isdigit() and len(delay) <= 8
                else 60,
            )
        if not response.ok:
            raise SlackError("slack_unavailable")
        result = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise SlackError("slack_unavailable") from exc
    if not isinstance(result, dict):
        raise SlackError("invalid_response")
    if result.get("ok") is not True:
        code = result.get("error")
        known = {
            "invalid_auth",
            "account_inactive",
            "token_revoked",
            "token_expired",
            "missing_scope",
            "channel_not_found",
            "not_in_channel",
            "thread_not_found",
            "invalid_cursor",
            "user_not_found",
            "invalid_code",
            "access_denied",
            "team_access_not_granted",
        }
        raise SlackError(code if isinstance(code, str) and code in known else "slack_unavailable")
    return result


def page_cursor(page: dict) -> str:
    return str((page.get("response_metadata") or {}).get("next_cursor") or "")


def source(team: str, channel: dict, label: Callable[[str], str]) -> dict | None:
    channel_id = identifier(channel.get("id"))
    if (
        not channel_id
        or channel.get("is_ext_shared")
        or channel.get("is_org_shared")
        or channel.get("is_pending_ext_shared")
    ):
        return None
    if channel.get("is_im"):
        user_id = identifier(channel.get("user"))
        title, kind, subtype = label(user_id) or user_id or "Direct message", "direct", "oneOnOne"
    elif channel.get("is_mpim"):
        title, kind, subtype = str(channel.get("name") or "Group message"), "group", "group"
    elif channel.get("is_member") is True or (
        channel.get("is_private") and "is_member" not in channel
    ):
        title, kind = f"#{channel.get('name') or channel_id}", "channel"
        subtype = "private" if channel.get("is_private") or channel.get("is_group") else "public"
    else:
        return None
    return {
        "source_key": f"{team}/{channel_id}",
        "archive_chat": chat_key(team, channel_id),
        "title": title[:250].replace("\x00", ""),
        "kind": "channel" if kind == "channel" else "chat",
        "parent_title": {"private": "Private", "public": "Public"}.get(subtype),
        "source_metadata": {
            "channel_id": channel_id,
            "archive_kind": kind,
            "chat_type": subtype,
            **({"peer": user_id} if subtype == "oneOnOne" and user_id else {}),
        },
    }


def projection(
    team: str,
    self_id: str,
    source: dict,
    message: dict,
    *,
    origin: str,
    event: dict | None = None,
    label: Callable[[str], str] = lambda _: "",
    host: str = "",
) -> dict | None:
    """Normalize Slack's exact message key, preserving observed edit and delete times."""
    kind = "message"
    event = event or {}
    subtype = event.get("subtype")
    if subtype == "message_deleted":
        kind, message = "revoke", event.get("previous_message") or {}
        sent = message_ts(event.get("deleted_ts"))
        effective = message_ts(event.get("event_ts") or event.get("ts"))
        if message_ts(message.get("ts")) not in ("", sent):
            return None
    else:
        if subtype == "message_changed":
            message = event.get("message") or {}
        if message.get("subtype") not in (
            None,
            "bot_message",
            "file_share",
            "thread_broadcast",
            "reply_broadcast",
            "me_message",
        ):
            return None
        sent = message_ts(message.get("ts"))
        edited = message_ts((message.get("edited") or {}).get("ts"))
        effective = edited or sent
        if subtype == "message_changed":
            previous = event.get("previous_message") or {}
            if (
                not edited
                and previous
                and (message.get("text"), message.get("files"))
                == (previous.get("text"), previous.get("files"))
            ):
                return None
            effective = edited or message_ts(event.get("event_ts"))
        if edited or subtype == "message_changed":
            kind = "edit"
    if not sent or not effective or instant(effective) < instant(sent):
        return None
    user = identifier(message.get("user"))
    bot = identifier(message.get("bot_id"))
    actor = user or bot
    if not actor and kind != "revoke":
        return None
    thread = message_ts(message.get("thread_ts"))
    parent = thread if thread and thread != sent else ""
    files = message.get("files") or []
    attachments = (
        [
            {
                "type": (
                    str(item.get("mimetype") or "").replace("\x00", "")[:32]
                    if "/" in str(item.get("mimetype") or "")
                    else "file"
                ),
                "filename": str(item.get("name") or item.get("title") or "")[:512].replace(
                    "\x00", ""
                ),
                "size": item["size"]
                if isinstance(item.get("size"), int) and 0 <= item["size"] < 2**53
                else 0,
            }
            for item in files[:5]
            if isinstance(item, dict)
        ]
        if kind != "revoke"
        else []
    )
    body = (
        ""
        if kind == "revoke"
        else html.unescape(str(message.get("text") or "")).replace("\x00", "")[:MAX_TEXT]
    )
    metadata = source["source_metadata"]
    return {
        "kind": kind,
        "origin": origin,
        "chat": source["archive_chat"],
        "conversation_kind": metadata["archive_kind"],
        "id": sent,
        "sent_at": instant(sent).isoformat(),
        "effective_at": instant(effective).isoformat(),
        "sender": actor_key(team, actor) if actor else "",
        "self_jid": actor_key(team, self_id),
        "outgoing": bool(user and user == self_id),
        "name": label(user)[:250].replace("\x00", "") if user else "",
        "title": source["title"],
        "body": body,
        "attachments": attachments,
        "forwarded": False,
        "reply_id": parent or None,
        "thread_parent": parent,
        "partial_metadata": kind == "revoke" and not actor,
        "source_username": host.removesuffix(".slack.com"),
        "source_metadata_known": bool(host),
    }
