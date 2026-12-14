"""Controller-derived links; never accept a URL from message text or the model."""

import re

_SLACK_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SLACK_KEY = r"([A-Z][A-Z0-9]{1,39})/([A-Z][A-Z0-9]{1,39})"


def slack_workspace_label(value):
    return value if isinstance(value, str) and re.fullmatch(_SLACK_LABEL, value) else None


def trusted_url(value):
    return isinstance(value, str) and bool(
        re.fullmatch(
            r"https://(?:wa\.me/[1-9][0-9]{6,14}|t\.me/(?:c/[1-9][0-9]*/[1-9][0-9]*|[A-Za-z][A-Za-z0-9_]{0,31}|\+[1-9][0-9]{6,14}))",
            value,
        ) or re.fullmatch(
            rf"https://{_SLACK_LABEL}\.slack\.com/archives/[A-Z][A-Z0-9]{{1,39}}"
            r"(?:/p[1-9][0-9]{6,16}(?:\?thread_ts=[1-9][0-9]{0,10}\.[0-9]{6}&cid=[A-Z][A-Z0-9]{1,39})?)?",
            value,
        )
    )


def username(value):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", value)
        else None
    )


def phone(value):
    if not isinstance(value, str):
        return None
    digits = value.removeprefix("+")
    return digits if re.fullmatch(r"[1-9][0-9]{6,14}", digits) else None


def source_link(
    provider, chat, message_id=None, *, source_username=None, source_phone=None, deleted=False, thread_parent=None
):
    if provider == "whatsapp":
        match = re.fullmatch(r"([1-9][0-9]{6,14})@s\.whatsapp\.net", chat or "")
        return (
            {
                "url": f"https://wa.me/{match[1]}",
                "label": "Open in WhatsApp",
                "target": "conversation",
            }
            if match
            else None
        )
    if provider == "slack":
        match = re.fullmatch(rf"{_SLACK_KEY}@slack\.conversation", chat or "")
        workspace = slack_workspace_label(source_username)
        if not match or not workspace:
            return None
        channel = match[2]
        url = f"https://{workspace}.slack.com/archives/{channel}"
        timestamp = r"[1-9][0-9]{0,10}\.[0-9]{6}"
        if not deleted and re.fullmatch(timestamp, message_id or ""):
            url += f"/p{message_id.replace('.', '')}"
            if re.fullmatch(timestamp, thread_parent or ""):
                url += f"?thread_ts={thread_parent}&cid={channel}"
            return {"url": url, "label": "Open in Slack", "target": "message"}
        return {"url": url, "label": "Open in Slack", "target": "conversation"}
    if provider != "telegram":
        return None
    channel = re.fullmatch(r"([1-9][0-9]*)@telegram\.channel", chat or "")
    if channel and not deleted and re.fullmatch(r"[1-9][0-9]*", message_id or ""):
        return {
            "url": f"https://t.me/c/{channel[1]}/{message_id}",
            "label": "Open in Telegram",
            "target": "message",
        }
    handle = username(source_username)
    number = phone(source_phone) if (chat or "").endswith("@telegram.user") else None
    target = handle or (f"+{number}" if number else None)
    return (
        {"url": f"https://t.me/{target}", "label": "Open in Telegram", "target": "conversation"}
        if target
        else None
    )


def enrich(row):
    return {
        **row,
        "source_link": source_link(
            row.get("provider"),
            row.get("conversation_external_id"),
            row.get("external_id"),
            source_username=row.get("source_username"),
            source_phone=row.get("source_phone"),
            deleted=row.get("deleted", False),
            thread_parent=row.get("reply_id"),
        ),
    }
