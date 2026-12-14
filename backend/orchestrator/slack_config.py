"""Backend-only registration settings for workspace-local Slack apps."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

from slack_api import identifier


@dataclass(frozen=True)
class SlackApp:
    workspace_id: str
    app_id: str
    client_id: str
    client_secret: str = field(repr=False)
    signing_secret: str = field(repr=False)
    name: str = ""


@dataclass(frozen=True)
class SlackConfig:
    apps: dict[str, SlackApp]
    redirect_uri: str
    token_encryption_key: Fernet = field(repr=False)

    def workspace(self, workspace_id: str | None) -> SlackApp:
        if workspace_id is None and len(self.apps) == 1:
            return next(iter(self.apps.values()))
        if workspace_id is not None and (app := self.apps.get(workspace_id)):
            return app
        raise LookupError("slack_workspace_not_configured")


_APP_KEYS = {"workspace_id", "app_id", "client_id", "client_secret", "signing_secret"}


def _registrations() -> list:
    filename = os.getenv("SLACK_APPS_FILE", "").strip()
    inline = os.getenv("SLACK_APPS_JSON", "").strip()
    if filename and inline:
        raise ValueError("slack_multiple_registration_sources")
    if filename or inline:
        try:
            raw = Path(filename).read_text(encoding="utf-8") if filename else inline
            apps = json.loads(raw)
        except (OSError, ValueError):
            raise ValueError("slack_invalid_registration_json") from None
        if not isinstance(apps, list) or not apps:
            raise ValueError("slack_invalid_registration_list")
        return apps
    legacy = {key: os.getenv(f"SLACK_{key.upper()}", "").strip() for key in _APP_KEYS}
    if not any(legacy.values()):
        return []
    return [legacy]


@lru_cache(maxsize=1)
def config() -> SlackConfig | None:
    registrations = _registrations()
    if not registrations:
        return None
    redirect_uri = os.getenv("SLACK_REDIRECT_URI", "").strip()
    redirect = urlsplit(redirect_uri)
    if (
        redirect.scheme != "https"
        or not redirect.hostname
        or redirect.username is not None
        or redirect.path != "/api/slack/callback"
        or redirect.query
        or redirect.fragment
    ):
        raise ValueError("slack_invalid_redirect_uri")
    try:
        encryption = Fernet(os.getenv("SLACK_TOKEN_ENCRYPTION_KEY", "").strip().encode())
    except ValueError:
        raise ValueError("slack_invalid_encryption_key") from None
    apps = {}
    app_ids = set()
    signing_secrets = set()
    for entry in registrations:
        if (
            not isinstance(entry, dict)
            or not _APP_KEYS.issubset(entry)
            or entry.keys() - (_APP_KEYS | {"name"})
            or any(not isinstance(value, str) for value in entry.values())
        ):
            raise ValueError("slack_invalid_registration")
        app = SlackApp(**{key: value.strip() for key, value in entry.items()})
        if (
            not identifier(app.workspace_id)
            or not app.workspace_id.startswith("T")
            or not identifier(app.app_id)
            or not app.app_id.startswith("A")
            or not app.client_id
            or not app.client_secret
            or not app.signing_secret
            or len(app.name) > 160
            or "\0" in app.name
        ):
            raise ValueError("slack_invalid_registration")
        if (
            app.workspace_id in apps
            or app.app_id in app_ids
            or app.signing_secret in signing_secrets
        ):
            raise ValueError("slack_duplicate_registration")
        apps[app.workspace_id] = app
        app_ids.add(app.app_id)
        signing_secrets.add(app.signing_secret)
    return SlackConfig(apps=apps, redirect_uri=redirect_uri, token_encryption_key=encryption)
