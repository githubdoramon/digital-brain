"""Read-only Microsoft Graph discovery for selectable Teams sources."""

from __future__ import annotations

from urllib.parse import quote, unquote, urlsplit

import requests

from messaging_normalization import stable_id

GRAPH_ORIGIN = "https://graph.microsoft.com"
GRAPH_TIMEOUT = 30


class TeamsGraphError(RuntimeError):
    """A safe error without response bodies, credentials, or source identifiers."""


class TeamsRateLimited(TeamsGraphError):
    def __init__(self, retry_after: int):
        super().__init__("graph_rate_limited")
        self.retry_after = retry_after


def page_batches(access_token: str, path: str):
    url = path if path.startswith("https://") else GRAPH_ORIGIN + path
    seen = set()
    while url:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname != "graph.microsoft.com"
                or parsed.port not in (None, 443) or parsed.username or parsed.password
                or not parsed.path.startswith("/v1.0/") or url in seen):
            raise TeamsGraphError("invalid_pagination")
        seen.add(url)
        try:
            response = requests.get(url, headers={"Authorization": f"Bearer {access_token}"},
                                    timeout=GRAPH_TIMEOUT, allow_redirects=False)
        except requests.RequestException as exc:
            raise TeamsGraphError("graph_unreachable") from exc
        if response.status_code == 429:
            raw_delay = response.headers.get("Retry-After", "300")
            delay = int(raw_delay) if raw_delay.isdigit() else 300
            raise TeamsRateLimited(max(1, min(delay, 3600)))
        if not response.ok or 300 <= response.status_code < 400:
            raise TeamsGraphError(f"graph_http_{response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise TeamsGraphError("invalid_response") from exc
        if not isinstance(data, dict) or not isinstance(data.get("value"), list):
            raise TeamsGraphError("invalid_response")
        next_url = data.get("@odata.nextLink")
        if next_url is not None and not isinstance(next_url, str):
            raise TeamsGraphError("invalid_pagination")
        yield data["value"], next_url
        url = next_url


def pages(access_token: str, path: str):
    for items, _ in page_batches(access_token, path):
        yield from items


def discover_chats(access_token: str) -> list[dict]:
    """List chats separately so background discovery avoids polling every team."""
    sources = []
    for chat in pages(access_token, "/v1.0/me/chats?$expand=members"):
        chat_id = chat.get("id")
        if not isinstance(chat_id, str) or not chat_id:
            raise TeamsGraphError("invalid_chat")
        chat_type = chat.get("chatType")
        members = chat.get("members") or []
        if not isinstance(members, list):
            raise TeamsGraphError("invalid_chat_members")
        member_next = chat.get("members@odata.nextLink")
        if member_next:
            if not isinstance(member_next, str):
                raise TeamsGraphError("invalid_pagination")
            members = [*members, *pages(access_token, member_next)]
        names = [str(member.get("displayName")) for member in members
                 if isinstance(member, dict) and member.get("displayName")]
        people = [{"user_id": member["userId"], "tenant_id": member.get("tenantId"),
                   "display_name": str(member.get("displayName") or "")[:512]}
                  for member in members if isinstance(member, dict)
                  and member.get("@odata.type") == "#microsoft.graph.aadUserConversationMember"
                  and isinstance(member.get("userId"), str) and member["userId"]]
        sources.append({"source_key": f"chat:{chat_id}", "archive_chat": stable_id("chat", chat_id) + "@teams.chat", "source_metadata": {"chat_id": chat_id, "chat_type": chat_type}, "kind": "chat",
                        "people": people,
                        "title": chat.get("topic") or ", ".join(names) or ("Direct chat" if chat_type == "oneOnOne" else "Group chat")})
    return sources


def discover(access_token: str) -> tuple[list[dict], bool]:
    """Return discovered sources and whether all accessible teams were listed."""
    sources = discover_chats(access_token)
    seen_channels = set()
    incomplete = False
    for team in pages(access_token, "/v1.0/me/teamwork/associatedTeams"):
        team_id = team.get("id")
        if not isinstance(team_id, str) or not team_id:
            raise TeamsGraphError("invalid_team")
        try:
            channels = list(pages(access_token, f"/v1.0/teams/{quote(team_id, safe='')}/allChannels"))
        except TeamsGraphError as exc:
            if str(exc) not in ("graph_http_403", "graph_http_404"):
                raise
            incomplete = True
            continue
        for channel in channels:
            channel_id = channel.get("id")
            if not isinstance(channel_id, str) or not channel_id:
                raise TeamsGraphError("invalid_channel")
            # Incoming shared channels identify their host in @odata.id.
            host_team = team_id
            odata_id = channel.get("@odata.id")
            if isinstance(odata_id, str):
                parts = urlsplit(odata_id).path.split("/")
                if "teams" in parts and parts.index("teams") + 1 < len(parts):
                    host_team = unquote(parts[parts.index("teams") + 1])
            channel_key = stable_id("channel", host_team, channel_id)
            if channel_key in seen_channels:
                continue
            seen_channels.add(channel_key)
            sources.append({"source_key": channel_key, "archive_chat": channel_key + "@teams.channel", "source_metadata": {"team_id": host_team, "channel_id": channel_id}, "kind": "channel",
                            "title": channel.get("displayName") or "Channel",
                            "parent_key": team_id, "parent_title": team.get("displayName") or "Team"})
    return sources, not incomplete
