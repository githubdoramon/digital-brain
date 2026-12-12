from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

import devices as devices_service
import user_locations
from auth import get_current_user
from notifications.preferences import (
    get_notification_settings,
    get_push_settings,
    update_notification_channels,
    update_push_settings,
)
from observability.logger import get_runtime_logger
from schemas import (
    DeviceRegisterIn,
    NotificationSettingsListOut,
    NotificationSettingsOut,
    NotificationTypeChannelsUpdateIn,
    NotificationTypeSettingsOut,
    PushNotificationsUpdateIn,
    UserLocationOut,
    UserLocationUpdateIn,
)

logger = get_runtime_logger(__name__)


def _parse_location_datetime(value: str) -> datetime:
    normalized = str(value or "").strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    parsed = datetime.fromisoformat(normalized)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)




def create_user_router() -> APIRouter:
    router = APIRouter()

    @router.get("/mobile/account")
    def mobile_account(response: Response, user: dict = Depends(get_current_user)):
        from db import get_conn

        response.headers["Cache-Control"] = "private, no-store"
        with get_conn() as conn:
            installation = conn.execute("SELECT 1 FROM graph_installation_owner WHERE owner_email=%s",
                                        (user["account_id"],)).fetchone()
        return {
            "accountId": user["account_id"],
            "subject": user.get("sub"),
            "storageKey": hashlib.sha256(user["storage_namespace"].lower().encode()).hexdigest(),
            "originalInstallationOwner": bool(installation),
        }

    @router.get("/mobile/settings", response_model=NotificationSettingsOut)
    def read_user_settings(user: dict = Depends(get_current_user)):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        return get_push_settings(email)

    @router.put("/mobile/settings/push-notifications", response_model=NotificationSettingsOut)
    def update_push_notifications(
        payload: PushNotificationsUpdateIn,
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        return update_push_settings(email, payload.enabled)

    @router.get("/mobile/settings/notifications", response_model=NotificationSettingsListOut)
    def read_notification_settings(user: dict = Depends(get_current_user)):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        return get_notification_settings(email)

    @router.put(
        "/mobile/settings/notifications/{notification_type}",
        response_model=NotificationTypeSettingsOut,
    )
    def update_notification_type_settings(
        notification_type: str,
        payload: NotificationTypeChannelsUpdateIn,
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        try:
            return update_notification_channels(email, notification_type, payload.channels)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/mobile/devices/register")
    def register_device(payload: DeviceRegisterIn, user: dict = Depends(get_current_user)):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        return devices_service.register_device(
            user_email=email,
            expo_push_token=payload.expo_push_token,
            platform=payload.platform,
            device_name=payload.device_name,
            app_version=payload.app_version,
            os_version=payload.os_version,
        )

    @router.delete("/mobile/devices/unregister")
    def unregister_device(
        expo_push_token: str = Query(..., alias="expoPushToken"),
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        deleted = devices_service.unregister_device(email, expo_push_token)
        if not deleted:
            raise HTTPException(status_code=404, detail="Device not found")
        return {"ok": True}

    @router.post("/mobile/location", response_model=None)
    def update_mobile_location(
        payload: UserLocationUpdateIn,
        request: Request,
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        if (
            payload.accuracy_m is not None
            and payload.accuracy_m > user_locations.MAX_STORABLE_LOCATION_ACCURACY_METERS
        ):
            logger.info(
                "[mobile/location] Discarded low-accuracy fix accuracy_m=%.1f threshold_m=%.1f source=%s debug_request_id=%s",
                payload.accuracy_m,
                user_locations.MAX_STORABLE_LOCATION_ACCURACY_METERS,
                payload.source or "unknown",
                request.headers.get("x-location-debug-request-id") or "none",
            )
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        logger.info(
            "[mobile/location] Received location update user=%s lat=%.6f lon=%.6f source=%s captured_at=%s debug_request_id=%s batch_id=%s sample_index=%s/%s app_state=%s",
            email,
            payload.lat,
            payload.lon,
            payload.source or "unknown",
            payload.captured_at.isoformat() if payload.captured_at else "none",
            request.headers.get("x-location-debug-request-id") or "none",
            request.headers.get("x-location-debug-batch-id") or "none",
            request.headers.get("x-location-debug-sample-index") or "none",
            request.headers.get("x-location-debug-sample-count") or "none",
            request.headers.get("x-location-debug-app-state") or "unknown",
        )
        return user_locations.upsert_user_location(
            user_email=email,
            lat=payload.lat,
            lon=payload.lon,
            accuracy_m=payload.accuracy_m,
            captured_at=payload.captured_at,
            source=payload.source,
            timezone_name=payload.timezone,
            place_name=payload.place_name,
            city=payload.city,
            country=payload.country,
            debug_context={
                "debug_request_id": request.headers.get("x-location-debug-request-id"),
                "batch_id": request.headers.get("x-location-debug-batch-id"),
                "sample_index": request.headers.get("x-location-debug-sample-index"),
                "sample_count": request.headers.get("x-location-debug-sample-count"),
                "client_captured_at": request.headers.get("x-location-debug-captured-at"),
                "app_state": request.headers.get("x-location-debug-app-state"),
            },
        )

    @router.get("/mobile/location", response_model=UserLocationOut)
    def read_mobile_location(user: dict = Depends(get_current_user)):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        location = user_locations.get_last_known_location(email)
        if not location:
            raise HTTPException(status_code=404, detail="Location not found")
        return location

    @router.get("/mobile/location/history/nearest")
    def read_nearest_mobile_location(
        captured_at: str = Query(...),
        user: dict = Depends(get_current_user),
    ):
        email = user.get("account_id")
        if not email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        try:
            normalized = _parse_location_datetime(captured_at)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="captured_at must be ISO 8601") from exc
        location = user_locations.get_nearest_location(
            user_email=email,
            captured_at=normalized,
        )
        if not location:
            raise HTTPException(status_code=404, detail="Location not found near capture time")
        return {"location": location}

    return router
