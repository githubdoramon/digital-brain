from __future__ import annotations

from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

import daily_briefing_jobs
import daily_briefings
from auth import get_current_user, require_service_api_key
from schemas import DailyBriefingEventSummaryDebugIn, DailyBriefingIn, DailyBriefingOut


def create_daily_briefing_router() -> APIRouter:
    router = APIRouter()

    @router.get("/mobile/briefings/daily", response_model=DailyBriefingOut)
    def get_daily_briefing(
        response: Response,
        date_value: str = Query(..., alias="date"),
        timezone: str | None = Query(default=None),
        user: dict = Depends(get_current_user),
    ):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        briefing_date = _parse_iso_date(date_value)
        timezone_value = (timezone or "UTC").strip() or "UTC"

        briefing = daily_briefings.get_daily_briefing(
            user_email=user_email,
            briefing_date=briefing_date,
            timezone=timezone_value,
        )
        if briefing:
            return _format_briefing_response(briefing, status="ready")

        queued = _enqueue_daily_briefing_job(
            user_email=user_email,
            briefing_date=briefing_date,
            timezone=timezone_value,
        )
        if queued.get("status") == "succeeded":
            # A completed job without its artifact must not stay pending forever.
            briefing = daily_briefings.get_daily_briefing(
                user_email=user_email,
                briefing_date=briefing_date,
                timezone=timezone_value,
            )
            if briefing:
                return _format_briefing_response(briefing, status="ready")
            queued = daily_briefing_jobs.enqueue_daily_briefing_job(
                user_email=user_email,
                briefing_date=briefing_date,
                timezone_name=timezone_value,
                replace_existing=True,
            )
        response.status_code = 202
        return _pending_briefing_response(
            briefing_date=briefing_date,
            timezone=timezone_value,
            job_id=str(queued.get("job_id") or ""),
            message=_job_message(queued),
            status="failed" if queued.get("status") == "cancelled" else "pending",
        )

    @router.get("/mobile/briefings/latest", response_model=DailyBriefingOut)
    def get_latest_briefing(user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        briefing = daily_briefings.get_latest_daily_briefing(user_email=user_email)
        if not briefing:
            raise HTTPException(status_code=404, detail="Briefing not found")
        return _format_briefing_response(briefing, status="ready")

    @router.post(
        "/agents/daily-briefing/run",
        response_model=DailyBriefingOut,
        dependencies=[Depends(require_service_api_key)],
    )
    def run_daily_briefing_agent(
        payload: DailyBriefingIn,
        response: Response,
    ):
        briefing_date = _parse_iso_date(payload.date)
        timezone_value = (payload.timezone or "UTC").strip() or "UTC"
        from personal_accounts import AccountConflict, service_account
        try:
            user_email = service_account((payload.user_email or "default_user").strip() or "default_user")
        except AccountConflict as exc:
            raise HTTPException(400, str(exc)) from exc

        queued = _enqueue_daily_briefing_job(
            user_email=user_email,
            briefing_date=briefing_date,
            timezone=timezone_value,
        )
        response.status_code = 202
        return _pending_briefing_response(
            briefing_date=briefing_date,
            timezone=timezone_value,
            job_id=str(queued.get("job_id") or ""),
            message=_job_message(queued),
            status="failed" if queued.get("status") == "cancelled" else "pending",
        )

    @router.post("/debug/daily-briefing/event-summary")
    def debug_daily_briefing_event_summary(
        payload: DailyBriefingEventSummaryDebugIn,
        user: dict = Depends(get_current_user),
    ):
        from agents.daily_briefing.executor import build_daily_briefing_event_summary_debug

        user_email = (user.get("account_id") or "").strip()
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        try:
            return build_daily_briefing_event_summary_debug(
                event_id=payload.event_id,
                timezone_name=payload.timezone,
                user_email=user_email,
            )
        except ValueError as exc:
            detail = str(exc)
            status_code = 404 if detail.startswith("Event not found:") else 400
            raise HTTPException(status_code=status_code, detail=detail) from exc

    return router


def _enqueue_daily_briefing_job(
    *,
    user_email: str,
    briefing_date: date,
    timezone: str,
) -> dict[str, Any]:
    queued = daily_briefing_jobs.enqueue_daily_briefing_job(
        user_email=user_email,
        briefing_date=briefing_date,
        timezone_name=timezone,
    )
    return queued


def _job_message(job):
    if job.get("status") == "cancelled":
        return "This briefing was replaced by a newer day."
    if job.get("status") == "running":
        return "Your daily briefing is being prepared."
    if job.get("status") == "failed":
        return "We couldn't prepare your briefing. We'll retry shortly."
    return "Your daily briefing is queued."


def _parse_iso_date(value: str | None) -> date:
    if not value:
        raise HTTPException(status_code=400, detail="date is required")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid date: {value}") from exc


def _format_briefing_response(
    briefing: dict[str, Any],
    *,
    status: str = "ready",
    job_id: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "job_id": job_id,
        "message": message,
        "briefing_id": briefing.get("briefing_id"),
        "date": briefing.get("briefing_date"),
        "timezone": briefing.get("timezone"),
        "event_count": briefing.get("event_count") or 0,
        "todo_count": briefing.get("todo_count") or 0,
        "summary": briefing.get("summary") or "",
        "markdown": briefing.get("markdown") or "",
        "news_items": briefing.get("news_items") or [],
    }


def _pending_briefing_response(
    *,
    briefing_date: date,
    timezone: str,
    job_id: str,
    message: str,
    status: str = "pending",
) -> dict[str, Any]:
    return {
        "status": status,
        "job_id": job_id,
        "message": message,
        "briefing_id": None,
        "date": briefing_date.isoformat(),
        "timezone": timezone,
        "event_count": 0,
        "todo_count": 0,
        "summary": "",
        "markdown": "",
        "news_items": [],
    }
