"""Authenticated Slack controls and the separately signed Slack Events endpoint."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import OperationalError
from psycopg.errors import QueryCanceled
from pydantic import BaseModel, Field, SecretStr
from starlette.concurrency import run_in_threadpool

import messaging_sources
import slack_api
import slack_connection
import slack_events
from auth import get_current_user
from db import get_conn
from routes.messaging import SourceSelection, _owner
from slack_config import SlackConfig, config

router = APIRouter(prefix="/messaging/slack", tags=["messaging"])


class OAuthCode(BaseModel):
    code: SecretStr = Field(min_length=1, max_length=1024)
    workspace_id: str | None = Field(default=None, max_length=40)


def _settings() -> SlackConfig | None:
    try:
        return config()
    except ValueError:
        raise HTTPException(503, "Slack connection setup needs attention.") from None


def _workspace_id(workspace_id: str | None) -> str:
    if workspace_id is not None:
        if not workspace_id.startswith("T") or not slack_api.identifier(workspace_id):
            raise HTTPException(404, "Slack workspace is unavailable.")
        return workspace_id
    settings = _settings()
    if settings is not None and len(settings.apps) == 1:
        return next(iter(settings.apps))
    raise HTTPException(400, "Choose a Slack workspace.")


def _workspace_status(owner: str, settings: SlackConfig | None) -> dict[str, dict]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT a.enabled,a.state,a.error_code,c.last_error,c.workspace_id,c.workspace_name,c.app_id,
            c.discovery_complete,(SELECT max(j.last_sync_at) FROM slack_source_sync j
              JOIN messaging_sources s USING(account_id,source_key)
              WHERE s.account_id=a.account_id AND s.selected AND s.selection_version=j.selection_version
                AND j.generation=a.generation) AS last_sync_at
            FROM messaging_accounts a JOIN slack_connections c USING(account_id)
            WHERE a.provider='slack' AND a.user_email=%s""",
            (owner,),
        )
        rows = {row["workspace_id"]: row for row in cur.fetchall()}
    apps = settings.apps if settings else {}
    workspaces = {}
    for workspace_id in sorted(rows.keys() | apps.keys()):
        row = rows.get(workspace_id, {})
        app = apps.get(workspace_id)
        stored_app = row.get("app_id")
        state = row.get("state", "disconnected")
        if state == "connected" and (app is None or stored_app != app.app_id):
            state = "attention"
        workspaces[workspace_id] = {
            "workspace_id": workspace_id,
            "workspace_name": (app.name if app else "")
            or row.get("workspace_name")
            or workspace_id,
            "configured": app is not None,
            "enabled": row.get("enabled", False),
            "state": state,
            "error_code": row.get("error_code"),
            "last_error": row.get("last_error"),
            "last_sync_at": row.get("last_sync_at"),
            "discovery_complete": row.get("discovery_complete", False),
        }
    return workspaces


@router.get("/workspaces")
def workspaces(response: Response, user: dict = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    by_id = _workspace_status(_owner(user), _settings())
    return {"workspaces": sorted(by_id.values(), key=lambda row: row["workspace_name"].casefold())}


@router.get("/oauth")
def oauth_settings(
    response: Response, workspace_id: str | None = None, user: dict = Depends(get_current_user)
):
    response.headers["Cache-Control"] = "no-store"
    settings = _settings()
    try:
        if settings is None:
            raise LookupError
        app = settings.workspace(workspace_id)
    except LookupError:
        raise HTTPException(404, "Slack workspace is unavailable.") from None
    return {
        "client_id": app.client_id,
        "workspace_id": app.workspace_id,
        "redirect_uri": settings.redirect_uri,
        "user_scope": ",".join(sorted(slack_api.USER_SCOPES)),
    }


@router.post("/connection")
def connect(payload: OAuthCode, user: dict = Depends(get_current_user)):
    try:
        workspace_id = slack_connection.connect(
            _owner(user), payload.code.get_secret_value(), _workspace_id(payload.workspace_id)
        )
    except LookupError:
        raise HTTPException(404, "Slack workspace is unavailable.") from None
    except ValueError:
        raise HTTPException(409, "Slack authorization did not match this connection.") from None
    except slack_api.SlackError:
        raise HTTPException(502, "Slack authorization failed.") from None
    return {"ok": True, "workspace_id": workspace_id}


@router.get("/connection")
def status(
    response: Response, workspace_id: str | None = None, user: dict = Depends(get_current_user)
):
    response.headers["Cache-Control"] = "no-store"
    target = _workspace_id(workspace_id)
    row = _workspace_status(_owner(user), _settings()).get(target)
    if row is None:
        raise HTTPException(404, "Slack workspace is unavailable.")
    return row


@router.delete("/connection")
def disconnect(workspace_id: str | None = None, user: dict = Depends(get_current_user)):
    slack_connection.disconnect(_owner(user), _workspace_id(workspace_id))
    return {"ok": True}


@router.get("/sources")
def sources(
    response: Response, workspace_id: str | None = None, user: dict = Depends(get_current_user)
):
    response.headers["Cache-Control"] = "no-store"
    target = _workspace_id(workspace_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT s.source_key,s.kind,s.title,s.parent_title,s.selected,s.available,
            s.source_metadata->>'chat_type' AS chat_type,
            CASE WHEN s.selected AND s.available THEN
              CASE WHEN j.backfill_complete AND NOT EXISTS(
                  SELECT FROM slack_thread_sync t WHERE (t.account_id,t.source_key)=(s.account_id,s.source_key)
                    AND t.latest_seen IS NULL
              ) THEN CASE WHEN j.older_threads_partial THEN 'partial' ELSE 'current' END
              ELSE 'importing' END
            END AS sync_status
            FROM messaging_accounts a JOIN messaging_sources s USING(account_id)
            LEFT JOIN slack_source_sync j ON (j.account_id,j.source_key,j.selection_version,j.generation)
                =(s.account_id,s.source_key,s.selection_version,a.generation)
            WHERE a.user_email=%s AND a.provider='slack' AND a.slack_workspace_id=%s AND a.enabled
            ORDER BY s.parent_title NULLS FIRST,s.title,s.source_key""",
            (_owner(user), target),
        )
        return {"sources": cur.fetchall()}


def _connected_workspace(owner: str, target: str) -> dict:
    settings = _settings()
    app = settings.apps.get(target) if settings else None
    if app is None:
        raise HTTPException(404, "Slack workspace is unavailable.")
    row = slack_connection.account(owner, target)
    if not row or not row["enabled"] or row["state"] != "connected" or row["app_id"] != app.app_id:
        raise HTTPException(409, "Connect this Slack workspace first.")
    return row


@router.put("/sources")
def select(
    payload: SourceSelection,
    workspace_id: str | None = None,
    user: dict = Depends(get_current_user),
):
    owner = _owner(user)
    account = _connected_workspace(owner, _workspace_id(workspace_id))
    try:
        messaging_sources.set_selected(
            owner,
            account["account_id"],
            payload.source_key,
            payload.selected,
            generation=account["generation"],
        )
    except LookupError:
        raise HTTPException(404, "Conversation is unavailable.") from None
    return {"ok": True}


@router.post("/refresh")
def refresh(workspace_id: str | None = None, user: dict = Depends(get_current_user)):
    owner = _owner(user)
    account = _connected_workspace(owner, _workspace_id(workspace_id))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE slack_connections c SET discovery_due_at=NOW()
            FROM messaging_accounts a WHERE a.account_id=c.account_id AND a.user_email=%s
              AND a.account_id=%s AND a.generation=%s AND a.enabled AND a.state='connected'""",
            (owner, account["account_id"], account["generation"]),
        )
        conn.commit()
    return {"ok": True}


@router.post("/events")
async def events(request: Request):
    settings = _settings()
    if settings is None:
        raise HTTPException(503, "Slack connection setup is required.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > slack_events.MAX_BODY:
            raise HTTPException(413, "Request too large.")
        body.extend(chunk)
    raw = bytes(body)
    timestamp = request.headers.get("x-slack-request-timestamp", "")
    signature = request.headers.get("x-slack-signature", "")
    # URL verification can omit the app ID, so select the app by its signature first.
    app = next(
        (
            app
            for app in settings.apps.values()
            if slack_events.verified(raw, timestamp, signature, app.signing_secret)
        ),
        None,
    )
    if app is None:
        raise HTTPException(401, "Invalid Slack signature.")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid Slack event.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid Slack event.")
    if payload.get("type") == "url_verification":
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge or len(challenge) > 1024:
            raise HTTPException(400, "Invalid Slack challenge.")
        return {"challenge": challenge}
    try:
        await run_in_threadpool(slack_events.capture, payload, app)
    except (OperationalError, QueryCanceled, slack_api.SlackError):
        raise HTTPException(503, "Could not accept Slack event.") from None
    return Response(status_code=200)
