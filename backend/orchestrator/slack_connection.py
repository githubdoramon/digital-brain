"""Owner-bound authorization for the internal Slack workspace app."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

from db import get_conn
from messaging_normalization import stable_id
from slack_api import USER_SCOPES, SlackError, actor_key, identifier, request, workspace_host


def config() -> dict:
    settings = {
        key: os.getenv(f"SLACK_{key.upper()}", "").strip()
        for key in (
            "app_id",
            "client_id",
            "client_secret",
            "workspace_id",
            "redirect_uri",
            "token_encryption_key",
            "signing_secret",
        )
    }
    redirect = urlsplit(settings["redirect_uri"])
    if (
        not all(settings.values())
        or not identifier(settings["app_id"])
        or not identifier(settings["workspace_id"])
        or redirect.scheme != "https"
        or not redirect.hostname
        or redirect.username is not None
        or redirect.path != "/api/slack/callback"
        or redirect.query
        or redirect.fragment
    ):
        raise ValueError("slack_not_configured")
    Fernet(settings["token_encryption_key"].encode())
    return settings


def allowed_owners() -> list[str]:
    from auth import ALLOWED_USERS, DEV_BYPASS_AUTH, DEV_USER_EMAIL

    return [DEV_USER_EMAIL] if DEV_BYPASS_AUTH else sorted(ALLOWED_USERS)


def connect(owner: str, code: str) -> None:
    settings = config()
    grant = request(
        "oauth.v2.access",
        data={"code": code, "redirect_uri": settings["redirect_uri"]},
        auth=(settings["client_id"], settings["client_secret"]),
    )
    user = grant.get("authed_user") or {}
    team = grant.get("team") or {}
    workspace_id, user_id = identifier(team.get("id")), identifier(user.get("id"))
    token = user.get("access_token")
    if (
        grant.get("app_id") != settings["app_id"]
        or grant.get("is_enterprise_install")
        or workspace_id != settings["workspace_id"]
        or not user_id
        or user.get("token_type") != "user"
        or not isinstance(token, str)
        or not token
        or user.get("refresh_token")
        or not USER_SCOPES.issubset(str(user.get("scope") or "").split(","))
    ):
        raise ValueError("unexpected_slack_grant")
    actual = request("auth.test", token=token)
    host = workspace_host(actual.get("url"))
    if actual.get("team_id") != workspace_id or actual.get("user_id") != user_id or not host:
        raise ValueError("slack_identity_mismatch")

    account_id = stable_id(owner, "slack")
    encrypted = Fernet(settings["token_encryption_key"].encode()).encrypt(token.encode()).decode()
    self_id = actor_key(workspace_id, user_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO messaging_accounts(account_id,user_email,provider,enabled,state,context)
            VALUES (%s,%s,'slack',TRUE,'connected','work') ON CONFLICT (user_email,provider) DO NOTHING""",
            (account_id, owner),
        )
        cur.execute(
            "SELECT account_id FROM messaging_accounts WHERE account_id=%s AND user_email=%s FOR UPDATE",
            (account_id, owner),
        )
        cur.execute(
            "SELECT workspace_id,slack_user_id FROM slack_connections WHERE account_id=%s",
            (account_id,),
        )
        old = cur.fetchone()
        if old and (old["workspace_id"], old["slack_user_id"]) != (workspace_id, user_id):
            raise ValueError("slack_identity_mismatch")
        cur.execute(
            """INSERT INTO slack_connections
            (account_id,workspace_id,workspace_name,workspace_host,slack_user_id,token_encrypted)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(account_id) DO UPDATE SET
            token_encrypted=excluded.token_encrypted,workspace_name=excluded.workspace_name,
            workspace_host=excluded.workspace_host,last_error=NULL,connected_at=NOW(),
            discovery_complete=FALSE,discovery_cursor='',discovery_started_at=NULL,discovery_due_at=NOW()""",
            (
                account_id,
                workspace_id,
                str(actual.get("team") or workspace_id)[:250],
                host,
                user_id,
                encrypted,
            ),
        )
        cur.execute(
            """UPDATE messaging_accounts SET enabled=TRUE,state='connected',generation=generation+1,
            self_jid=%s,error_code=NULL WHERE account_id=%s""",
            (self_id, account_id),
        )
        cur.execute(
            """INSERT INTO messaging_identities(identity_id,account_id,external_id,display_name,is_self)
            VALUES (%s,%s,%s,%s,TRUE) ON CONFLICT (account_id,external_id) DO NOTHING""",
            (
                stable_id(account_id, self_id),
                account_id,
                self_id,
                str(actual.get("user") or "")[:250],
            ),
        )
        conn.commit()


def token(row: dict, settings: dict) -> str:
    if row["workspace_id"] != settings["workspace_id"] or not row["token_encrypted"]:
        raise SlackError("invalid_auth")
    try:
        return (
            Fernet(settings["token_encryption_key"].encode())
            .decrypt(row["token_encrypted"].encode())
            .decode()
        )
    except (InvalidToken, ValueError) as exc:
        raise SlackError("invalid_auth") from exc


def disconnect(owner: str) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_accounts SET enabled=FALSE,state='disconnected',generation=generation+1
            WHERE provider='slack' AND user_email=%s AND enabled RETURNING account_id""",
            (owner,),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "UPDATE slack_connections SET token_encrypted=NULL WHERE account_id=%s",
                (row["account_id"],),
            )
            cur.execute(
                "UPDATE slack_event_inbox SET record=NULL WHERE account_id=%s AND record IS NOT NULL",
                (row["account_id"],),
            )
        conn.commit()
