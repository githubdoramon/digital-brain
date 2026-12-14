"""Authenticated Slack controls and the separately signed Slack Events endpoint."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import OperationalError
from psycopg.errors import QueryCanceled
from pydantic import BaseModel, Field, SecretStr
from starlette.concurrency import run_in_threadpool

import messaging_archive as archive
import messaging_sources
import slack_api
import slack_connection
import slack_events
from auth import get_current_user
from db import get_conn
from messaging_normalization import Provider
from routes.messaging import SourceSelection, _owner

router = APIRouter(prefix="/messaging/slack", tags=["messaging"])


class OAuthCode(BaseModel):
    code: SecretStr = Field(min_length=1, max_length=1024)


@router.get("/oauth")
def oauth_settings(user: dict = Depends(get_current_user)):
    try:
        settings = slack_connection.config()
    except ValueError:
        raise HTTPException(503, "Slack connection setup is required.") from None
    return {
        "client_id": settings["client_id"],
        "workspace_id": settings["workspace_id"],
        "redirect_uri": settings["redirect_uri"],
        "user_scope": ",".join(sorted(slack_api.USER_SCOPES)),
    }


@router.post("/connection")
def connect(payload: OAuthCode, user: dict = Depends(get_current_user)):
    try:
        slack_connection.connect(_owner(user), payload.code.get_secret_value())
    except ValueError:
        raise HTTPException(409, "Slack authorization did not match this connection.") from None
    except slack_api.SlackError:
        raise HTTPException(502, "Slack authorization failed.") from None
    return {"ok": True}


@router.get("/connection")
def status(response: Response, user: dict = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT a.enabled,a.state,a.error_code,c.last_error,c.workspace_name,c.discovery_complete,
            (SELECT max(j.last_sync_at) FROM slack_source_sync j JOIN messaging_sources s USING(account_id,source_key)
              WHERE s.account_id=a.account_id AND s.selected AND s.selection_version=j.selection_version
                AND j.generation=a.generation) AS last_sync_at
            FROM messaging_accounts a JOIN slack_connections c USING(account_id)
            WHERE a.provider='slack' AND a.user_email=%s""",
            (_owner(user),),
        )
        row = cur.fetchone()
    try:
        slack_connection.config()
        configured = True
    except ValueError:
        configured = False
    return {**(row or {"enabled": False}), "configured": configured}


@router.delete("/connection")
def disconnect(user: dict = Depends(get_current_user)):
    slack_connection.disconnect(_owner(user))
    return {"ok": True}


@router.get("/sources")
def sources(response: Response, user: dict = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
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
            WHERE a.user_email=%s AND a.provider='slack' AND a.enabled
            ORDER BY s.parent_title NULLS FIRST,s.title,s.source_key""",
            (_owner(user),),
        )
        return {"sources": cur.fetchall()}


@router.put("/sources")
def select(payload: SourceSelection, user: dict = Depends(get_current_user)):
    owner = _owner(user)
    account = archive.account(owner, Provider.SLACK)
    if not account.get("enabled"):
        raise HTTPException(409, "Connect Slack first.")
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
def refresh(user: dict = Depends(get_current_user)):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE slack_connections c SET discovery_due_at=NOW()
            FROM messaging_accounts a WHERE a.account_id=c.account_id AND a.user_email=%s
              AND a.enabled AND a.state='connected'""",
            (_owner(user),),
        )
        conn.commit()
    return {"ok": True}


@router.post("/events")
async def events(request: Request):
    try:
        settings = slack_connection.config()
    except ValueError:
        raise HTTPException(503, "Slack connection setup is required.") from None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > slack_events.MAX_BODY:
            raise HTTPException(413, "Request too large.")
        body.extend(chunk)
    if not slack_events.verified(
        bytes(body),
        request.headers.get("x-slack-request-timestamp", ""),
        request.headers.get("x-slack-signature", ""),
        settings["signing_secret"],
    ):
        raise HTTPException(401, "Invalid Slack signature.")
    try:
        payload = json.loads(body)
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
        await run_in_threadpool(slack_events.capture, payload, settings)
    except (OperationalError, QueryCanceled, slack_api.SlackError):
        raise HTTPException(503, "Could not accept Slack event.") from None
    return Response(status_code=200)
