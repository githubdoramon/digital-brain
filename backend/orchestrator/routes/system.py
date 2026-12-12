from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse

import action_logs
import devices
import immich_client
import scheduled_jobs
from auth import ALLOWED_USERS, get_current_user, require_service_api_key
from notifications.channels.push import send_push_notification
from observability.log_stream import LOG_BUFFER_MAX_ENTRIES, LOG_LEVELS, get_log_buffer
from schemas import (
    PushNotificationTestIn,
    PushNotificationTestOut,
    ServiceVersionCollection,
    UserDeviceListOut,
)
from versioning import get_service_versions


def _require_single_account_diagnostics() -> None:
    from db import get_conn
    with get_conn() as conn:
        single = conn.execute("SELECT brain.single_personal_installation() AS single").fetchone()["single"]
    if len(ALLOWED_USERS) > 1 or not single:
        raise HTTPException(status_code=403, detail="System logs are available through the server on this installation.")


def create_system_router() -> APIRouter:
    router = APIRouter()

    @router.get("/system/versions", response_model=ServiceVersionCollection)
    @router.get("/mobile/system/versions", response_model=ServiceVersionCollection)
    def read_service_versions(user: dict = Depends(get_current_user)):
        return get_service_versions()

    @router.get("/system/logs/stream")
    async def stream_system_logs(
        level: str | None = Query(default=None),
        _: dict = Depends(get_current_user),
    ):
        _require_single_account_diagnostics()
        if level:
            normalized = level.lower()
            if normalized not in LOG_LEVELS:
                raise HTTPException(status_code=400, detail=f"Invalid log level: {level}")
            level = normalized

        buffer = get_log_buffer()

        async def event_generator():
            loop = asyncio.get_running_loop()
            last_id = 0
            heartbeat_interval_seconds = 5.0
            last_emit_at = loop.time()
            try:
                while True:
                    entries = buffer.get_since(last_id, level=level)
                    if entries:
                        for entry in entries:
                            last_id = entry.entry_id
                            yield f"data: {json.dumps(entry.to_dict(), default=str)}\n\n"
                        last_emit_at = loop.time()
                    else:
                        now = loop.time()
                        if now - last_emit_at >= heartbeat_interval_seconds:
                            yield ": keep-alive\n\n"
                            last_emit_at = now
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/system/logs")
    def list_system_logs(
        level: str | None = Query(default=None),
        since_minutes: int | None = Query(default=10 * 60, ge=1, le=1440),
        limit: int = Query(default=LOG_BUFFER_MAX_ENTRIES, ge=1, le=LOG_BUFFER_MAX_ENTRIES),
        _: dict = Depends(get_current_user),
    ):
        _require_single_account_diagnostics()
        if level:
            normalized = level.lower()
            if normalized not in LOG_LEVELS:
                raise HTTPException(status_code=400, detail=f"Invalid log level: {level}")
            level = normalized

        buffer = get_log_buffer()
        entries = buffer.get_recent(
            since_minutes=since_minutes,
            level=level,
            limit=limit,
        )
        return {"entries": [entry.to_dict() for entry in entries]}

    @router.get("/system/jobs")
    @router.get("/mobile/system/jobs")
    def list_system_jobs(_: dict = Depends(get_current_user)):
        return {"jobs": scheduled_jobs.list_scheduled_job_statuses()}

    @router.get("/system/notifications/devices", response_model=UserDeviceListOut)
    def list_notification_devices(user: dict = Depends(get_current_user)):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        return {"devices": devices.list_user_devices(email)}

    @router.post("/system/notifications/test", response_model=PushNotificationTestOut)
    def send_test_notification(
        payload: PushNotificationTestIn,
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        device = devices.get_user_device(email, payload.device_id)
        if not device:
            raise HTTPException(status_code=404, detail="Device not found")

        push_result = send_push_notification(
            payload.title,
            payload.message,
            [device["expo_push_token"]],
        )
        return {"device": device, **push_result}

    @router.post("/access/gate")
    def validate_gate_access(
        image: UploadFile = File(...),
        _: None = Depends(require_service_api_key),
    ):
        try:
            image_bytes = image.file.read()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to read image: {exc}") from exc

        try:
            contacts, _ = immich_client.identify_contacts_from_image(
                image_bytes=image_bytes,
                filename=image.filename,
                mime_type=image.content_type,
            )
        except immich_client.ImmichClientError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except immich_client.ImmichIdentifyError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if not contacts:
            raise HTTPException(status_code=403, detail="Not authorized")

        open_gate = False
        for contact in contacts:
            contact_name = contact.get("display_name") or contact.get("contact_id") or "unknown"
            action_logs.insert_action_log(
                action_logs.PERSON_IDENTIFIED,
                {"name": contact_name, "location": "gate"},
            )
            tags = [tag.lower() for tag in (contact.get("tags") or []) if isinstance(tag, str)]
            if "gate-access" in tags:
                open_gate = True
                action_logs.insert_action_log(
                    action_logs.LOG_TYPE_GATE_OPENED,
                    {"name": contact_name, "location": "gate"},
                )

        contact_names = ", ".join(
            [
                contact.get("display_name") or contact.get("contact_id") or "unknown"
                for contact in contacts
            ]
        )

        return {"contact_names": contact_names, "open_gate": open_gate}

    return router
