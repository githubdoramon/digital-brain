from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

import proactive
from auth import get_current_user


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/proactive", dependencies=[Depends(private)])


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "retry",
        "stop",
        "delete",
        "refresh",
        "replay",
        "exclude",
        "check",
        "correct",
        "pause",
        "redirect",
        "checklist",
        "edit",
        "pin",
        "dismissed",
        "useful",
    ]
    job: int | None = None
    work: UUID | None = None
    ref: str | None = None
    version: int | None = None
    text: str = Field(default="", max_length=12000)


@router.get("")
def listing(user=Depends(get_current_user)):
    with proactive.page_request("listing"), proactive.session(user["email"], snapshot=True) as cur:
        cur.execute(
            """SELECT trial_id,started_at,stopped_at,state?'proactive' AS proactive
        FROM project_brief_trials WHERE owner_email=%s AND (state?'proactive' OR stopped_at IS NULL)
        ORDER BY started_at DESC LIMIT 30""",
            (user["email"],),
        )
        return {"trials": cur.fetchall()}


@router.post("")
def start(timezone: str = Query("Europe/Lisbon", max_length=100), user=Depends(get_current_user)):
    try:
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Unknown timezone") from None
    return proactive.start(user["email"], timezone)


class View(BaseModel):
    activity: Literal["all", "writing", "issues", "research"] = "all"
    before: int | None = None
    ref: str | None = None
    offset: int = Field(0, ge=0)
    search: str = Field("", max_length=200)


@router.post("/{tid}/view")
def get(tid: UUID, view: View, user=Depends(get_current_user)):
    with proactive.page_request("view"):
        return proactive.feed(user["email"], tid, **view.model_dump())


@router.post("/{tid}")
def control(tid: UUID, cmd: Control, user=Depends(get_current_user)):
    if cmd.action in {"stop", "delete"}:
        proactive.trials.control(user["email"], tid, cmd.action)
        return {"ok": True}
    return proactive.change(user["email"], tid, cmd)
