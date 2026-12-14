from __future__ import annotations

import io
from contextlib import suppress

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable, QueryCanceled
from pydantic import BaseModel, Field, SecretStr

import messaging_archive as archive
import whatsapp_history
import whatsapp_runtime
from auth import get_current_user
from messaging_normalization import Provider
from telegram_native import configured


class TeamsCredential(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    email: str = Field(min_length=1, max_length=512)
    refresh_token: SecretStr = Field(min_length=1)


class SourceSelection(BaseModel):
    source_key: str = Field(min_length=1, max_length=1024)
    selected: bool


class ConnectionUpdate(BaseModel):
    enabled: bool


class WhatsAppBackfillUpdate(BaseModel):
    paused: bool


class ClassificationUpdate(BaseModel):
    context: archive.Context
    conversation_id: str | None = None


class TelegramPassword(BaseModel):
    challenge: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=256)


class IdentityLink(BaseModel):
    contact_id: str | None = Field(default=None, max_length=256)
    expected_contact_id: str | None = Field(default=None, max_length=256)


class AnnouncementGroup(BaseModel):
    conversation_id: str
    announcement_only: bool


def _owner(user: dict) -> str:
    owner = user.get("email") or user.get("user_email")
    if not owner:
        raise HTTPException(401, "Sign in to continue.")
    return owner


def create_messaging_router() -> APIRouter:
    router = APIRouter(prefix="/messaging", tags=["messaging"])
    mobile = APIRouter(prefix="/mobile/messaging", tags=["messaging"])

    @router.post("/teams/connection")
    def teams_connect(payload: TeamsCredential, user: dict = Depends(get_current_user)):
        import teams_connection
        try:
            teams_connection.store(_owner(user), payload.tenant_id, payload.user_id,
                                   payload.email, payload.refresh_token.get_secret_value())
        except ValueError as exc:
            raise HTTPException(409, "Microsoft account does not match the existing connection.") from exc
        return {"ok": True}

    @router.get("/teams/connection")
    def teams_status(user: dict = Depends(get_current_user)):
        from db import get_conn
        owner = _owner(user)
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT a.enabled, t.connected_email, t.last_sync_at, t.last_error
                FROM messaging_accounts a JOIN teams_connections t USING(account_id)
                WHERE a.user_email=%s AND a.provider='teams'""", (owner,))
            row = cur.fetchone()
        return row or {"enabled": False}

    @router.delete("/teams/connection")
    def teams_disconnect(user: dict = Depends(get_current_user)):
        from db import get_conn
        owner = _owner(user)
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE messaging_accounts SET enabled=FALSE, state='disconnected', generation=generation+1
                WHERE user_email=%s AND provider='teams' RETURNING account_id""", (owner,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE teams_connections SET refresh_token_encrypted=NULL WHERE account_id=%s", (row["account_id"],))
            conn.commit()
        return {"ok": True}

    @router.get("/teams/sources")
    def teams_sources(refresh: bool = False, user: dict = Depends(get_current_user)):
        import messaging_sources
        import teams_connection
        import teams_graph
        owner = _owner(user)
        account = archive.account(owner, Provider.TEAMS)
        if not account.get("enabled"):
            raise HTTPException(409, "Connect Teams first.")
        complete = True
        if refresh:
            try:
                sources, complete = teams_graph.discover(teams_connection.access_token(account["account_id"]))
                messaging_sources.replace_discovery(owner, account["account_id"], sources, complete=complete,
                                                    generation=account["generation"])
            except (teams_graph.TeamsGraphError, ValueError, LookupError) as exc:
                raise HTTPException(502, "Could not refresh Teams conversations.") from exc
        rows = messaging_sources.list_sources(owner, account["account_id"])
        return {"complete": complete, "sources": [{**{k: row[k] for k in ("source_key", "kind", "title", "parent_title", "selected", "available")},
                "chat_type": row["source_metadata"].get("chat_type")} for row in rows]}

    @router.put("/teams/sources")
    def teams_select(payload: SourceSelection, user: dict = Depends(get_current_user)):
        import messaging_sources
        owner = _owner(user)
        account = archive.account(owner, Provider.TEAMS)
        if not account.get("enabled"):
            raise HTTPException(409, "Connect Teams first.")
        try:
            messaging_sources.set_selected(owner, account["account_id"], payload.source_key, payload.selected)
        except LookupError as exc:
            raise HTTPException(404, "Conversation is unavailable.") from exc
        return {"ok": True}

    @router.put("/analysis")
    def analysis(payload: AnnouncementGroup, provider: Provider = Provider.WHATSAPP,
                 user: dict = Depends(get_current_user)):
        from db import get_conn

        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE messaging_conversations c SET analysis_excluded=%s
                FROM messaging_accounts a WHERE c.account_id=a.account_id
                AND a.user_email=%s AND a.provider=%s AND c.conversation_id=%s AND c.kind='group'""",
                        (payload.announcement_only, _owner(user), provider.value, payload.conversation_id))
            if not cur.rowcount:
                raise HTTPException(404, "Group not found.")
            conn.commit()
        return {"ok": True}

    @router.get("/status")
    def status(
        response: Response,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        response.headers["Cache-Control"] = "no-store"
        owner = _owner(user)
        row = archive.account(owner, provider)
        try:
            totals = archive.counts(owner, provider)
        except (LockNotAvailable, QueryCanceled, OperationalError):
            raise HTTPException(503, "Could not load archive status. Please try again.") from None
        slack_configured = False
        if provider == Provider.SLACK:
            from slack_config import config

            with suppress(ValueError):
                slack_configured = config() is not None
        return {
            "enabled": row["enabled"],
            "state": row["state"],
            "context": row["context"],
            "error_code": row.get("error_code"),
            "last_capture_at": row.get("last_capture_at"),
            **totals,
            **(
                whatsapp_history.counts(owner)
                if provider == Provider.WHATSAPP
                else {"history_pending": 0, "history_stalled": 0}
            ),
            "provider": provider.value,
            "configured": slack_configured if provider == Provider.SLACK else (provider != Provider.TELEGRAM or configured()),
            "password_challenge": whatsapp_runtime.password_challenge(row.get("account_id", "")),
            "capture_failures": row.get("capture_failures", 0),
            "history_coverage": "observed_only",
            "history_backfill_paused": row.get("history_backfill_paused", False) if provider == Provider.WHATSAPP else False,
        }

    @router.put("/whatsapp/backfill")
    def update_whatsapp_backfill(payload: WhatsAppBackfillUpdate, user: dict = Depends(get_current_user)):
        archive.set_whatsapp_backfill_paused(_owner(user), payload.paused)
        return {"paused": payload.paused}

    @router.put("/connection")
    def connection(
        payload: ConnectionUpdate,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        owner = _owner(user)
        if provider in (Provider.TEAMS, Provider.SLACK):
            raise HTTPException(400, "Use the provider connection controls.")
        old = archive.account(owner, provider)
        if payload.enabled and provider == Provider.TELEGRAM and not configured():
            raise HTTPException(409, "Telegram connection setup is required.")
        if old["enabled"] != payload.enabled:
            archive.set_connection(owner, payload.enabled, provider)
            if old.get("account_id"):
                whatsapp_runtime.clear_qr(old["account_id"])
        return {"ok": True}

    @router.post("/telegram/password")
    def telegram_password(payload: TelegramPassword, user: dict = Depends(get_current_user)):
        row = archive.account(_owner(user), Provider.TELEGRAM)
        if not row["enabled"] or not row.get("account_id"):
            raise HTTPException(409, "Connect Telegram first.")
        try:
            whatsapp_runtime.submit_password(
                row["account_id"],
                row["generation"],
                payload.challenge,
                payload.password.get_secret_value(),
            )
        except LookupError:
            raise HTTPException(409, "Login expired. Link Telegram again.")
        return {"ok": True}

    @router.get("/pairing")
    def pairing(
        response: Response,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        response.headers["Cache-Control"] = "no-store"
        row = archive.account(_owner(user), provider)
        code = whatsapp_runtime.pairing_qr(row["account_id"]) if row["enabled"] and row.get("account_id") else None
        if not code:
            return {"svg": None}
        import qrcode
        import qrcode.image.svg

        image = qrcode.make(code, image_factory=qrcode.image.svg.SvgPathImage)
        output = io.BytesIO()
        image.save(output)
        return {"svg": output.getvalue().decode()}

    @router.put("/context")
    def context(
        payload: ClassificationUpdate,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        try:
            archive.set_context(_owner(user), payload.context, payload.conversation_id, provider)
        except LookupError:
            raise HTTPException(404, "Conversation not found.")
        return {"ok": True}

    @mobile.get("/identities")
    @router.get("/identities")
    def identities(
        contact_id: str | None = None,
        provider: Provider = Provider.WHATSAPP,
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=500, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        include_recent_message: bool = True,
        user: dict = Depends(get_current_user),
    ):
        return {"identities": archive.identities(
            _owner(user), contact_id, provider, query=q, limit=limit, offset=offset,
            include_recent_message=include_recent_message,
        )}

    @mobile.put("/identities/{identity_id}/contact")
    @router.put("/identities/{identity_id}/contact")
    def link(
        identity_id: str,
        payload: IdentityLink,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        try:
            archive.link_identity(
                _owner(user), identity_id, payload.contact_id, provider,
                expected_contact_id=payload.expected_contact_id,
                require_unchanged="expected_contact_id" in payload.model_fields_set,
            )
        except LookupError:
            raise HTTPException(404, "Identity or contact not found.")
        except ValueError:
            raise HTTPException(409, "This link has changed. Refresh and try again.")
        return {"ok": True}

    @router.get("/conversations")
    def conversations(
        provider: Provider = Provider.WHATSAPP,
        include_message_counts: bool = True,
        user: dict = Depends(get_current_user),
    ):
        try:
            rows = archive.conversations(_owner(user), provider, include_message_counts=include_message_counts)
        except (LockNotAvailable, QueryCanceled, OperationalError):
            raise HTTPException(503, "Could not load conversations. Please try again.") from None
        return {"conversations": rows}

    @router.post("/retry")
    def retry(provider: Provider = Provider.WHATSAPP, user: dict = Depends(get_current_user)):
        archive.retry_pending(_owner(user), provider)
        if provider == Provider.WHATSAPP:
            whatsapp_history.retry(_owner(user))
        return {"ok": True}

    @router.get("/messages")
    def messages(
        q: str = Query("", max_length=512),
        conversation_id: str | None = None,
        before_id: str | None = Query(None, max_length=64),
        limit: int = Query(30, ge=1, le=100),
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        if before_id and (q or not conversation_id):
            raise HTTPException(422, "Choose a conversation to browse older messages.")
        try:
            rows = archive.search(
                _owner(user),
                q,
                conversation_id=conversation_id,
                limit=limit,
                before_id=before_id,
                provider=provider,
            )
        except (LockNotAvailable, QueryCanceled, OperationalError):
            raise HTTPException(503, "Could not load messages. Please try again.") from None
        return {"messages": rows}

    @router.get("/messages/{message_id}")
    def message(
        message_id: str,
        provider: Provider = Provider.WHATSAPP,
        user: dict = Depends(get_current_user),
    ):
        try:
            return archive.message_context(_owner(user), message_id, provider)
        except LookupError:
            raise HTTPException(404, "Message not found.")

    combined = APIRouter()
    combined.include_router(router)
    combined.include_router(mobile)
    return combined
