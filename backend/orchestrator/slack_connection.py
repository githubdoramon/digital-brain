"""Owner-bound authorization for the internal Slack workspace app."""

from __future__ import annotations

from cryptography.fernet import InvalidToken

from db import get_conn
from messaging_normalization import stable_id
from slack_api import USER_SCOPES, SlackError, actor_key, identifier, request, workspace_host
from slack_config import SlackApp, SlackConfig, config


def allowed_owners() -> list[str]:
    from auth import ALLOWED_USERS, DEV_BYPASS_AUTH, DEV_USER_EMAIL

    return [DEV_USER_EMAIL] if DEV_BYPASS_AUTH else sorted(ALLOWED_USERS)


def connect(owner: str, code: str, workspace_id: str | None = None) -> str:
    settings = config()
    if settings is None:
        raise LookupError("slack_workspace_not_configured")
    app = settings.workspace(workspace_id)
    grant = request(
        "oauth.v2.access",
        data={"code": code, "redirect_uri": settings.redirect_uri},
        auth=(app.client_id, app.client_secret),
    )
    user = grant.get("authed_user") or {}
    team = grant.get("team") or {}
    workspace_id, user_id = identifier(team.get("id")), identifier(user.get("id"))
    token = user.get("access_token")
    if (
        grant.get("app_id") != app.app_id
        or grant.get("is_enterprise_install")
        or workspace_id != app.workspace_id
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

    new_account_id = stable_id(owner, "slack", workspace_id)
    encrypted = settings.token_encryption_key.encrypt(token.encode()).decode()
    self_id = actor_key(workspace_id, user_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO messaging_accounts(account_id,user_email,provider,enabled,state,context,slack_workspace_id)
            VALUES (%s,%s,'slack',TRUE,'connected','work',%s)
            ON CONFLICT (user_email,slack_workspace_id) WHERE provider='slack' DO NOTHING""",
            (new_account_id, owner, workspace_id),
        )
        cur.execute(
            """SELECT account_id FROM messaging_accounts WHERE user_email=%s AND provider='slack'
            AND slack_workspace_id=%s FOR UPDATE""",
            (owner, workspace_id),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("slack_connection_unavailable")
        account_id = row["account_id"]
        cur.execute(
            "SELECT workspace_id,slack_user_id FROM slack_connections WHERE account_id=%s",
            (account_id,),
        )
        old = cur.fetchone()
        if old and (old["workspace_id"], old["slack_user_id"]) != (workspace_id, user_id):
            raise ValueError("slack_identity_mismatch")
        cur.execute(
            """INSERT INTO slack_connections
            (account_id,workspace_id,workspace_name,workspace_host,slack_user_id,token_encrypted,app_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(account_id) DO UPDATE SET
            token_encrypted=excluded.token_encrypted,workspace_name=excluded.workspace_name,app_id=excluded.app_id,
            workspace_host=excluded.workspace_host,last_error=NULL,connected_at=NOW(),
            discovery_complete=FALSE,discovery_cursor='',discovery_started_at=NULL,discovery_due_at=NOW()""",
            (
                account_id,
                workspace_id,
                str(actual.get("team") or workspace_id)[:250],
                host,
                user_id,
                encrypted,
                app.app_id,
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
    return workspace_id


def adopt_legacy_connections(settings: SlackConfig) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        for app in settings.apps.values():
            cur.execute(
                "UPDATE slack_connections SET app_id=%s WHERE workspace_id=%s AND app_id IS NULL",
                (app.app_id, app.workspace_id),
            )
        conn.commit()


def token(row: dict, settings: SlackConfig, app: SlackApp) -> str:
    if (
        row["workspace_id"] != app.workspace_id
        or row["app_id"] != app.app_id
        or not row["token_encrypted"]
    ):
        raise SlackError("invalid_auth")
    try:
        return settings.token_encryption_key.decrypt(row["token_encrypted"].encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise SlackError("invalid_auth") from exc


def account(owner: str, workspace_id: str) -> dict | None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT a.account_id,a.generation,a.enabled,a.state,c.app_id
            FROM messaging_accounts a JOIN slack_connections c USING(account_id)
            WHERE a.user_email=%s AND c.workspace_id=%s""",
            (owner, workspace_id),
        )
        return cur.fetchone()


def disconnect(owner: str, workspace_id: str) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_accounts SET enabled=FALSE,state='disconnected',generation=generation+1
            WHERE provider='slack' AND user_email=%s AND slack_workspace_id=%s AND enabled RETURNING account_id""",
            (owner, workspace_id),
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
