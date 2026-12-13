from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

import project_brief_trials as trials
from auth import get_current_user


class StartTrial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_ids: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_projects(self):
        if len(set(self.project_ids)) != len(self.project_ids) or any(
            not p or len(p) > 200 for p in self.project_ids
        ):
            raise ValueError("Choose distinct ongoing projects")
        return self


class EditEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    version: int = Field(ge=1)
    text: str | None = Field(default=None, min_length=1, max_length=5000)
    pinned: bool | None = None


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/project-brief-trials", dependencies=[Depends(no_store)])


@router.get("")
def list_trials(user=Depends(get_current_user)):
    return {"trials": trials.list_trials(user["email"])}


@router.post("", status_code=201)
def start(body: StartTrial, user=Depends(get_current_user)):
    return {"trial_id": trials.start(user["email"], body.project_ids)}


@router.get("/{trial_id}")
def get(
    trial_id: UUID,
    before: int | None = Query(default=None, gt=0),
    project_id: str | None = Query(default=None, max_length=200),
    user=Depends(get_current_user),
):
    return trials.get(user["email"], trial_id, before=before, project_id=project_id)


@router.post("/{trial_id}/{action}", status_code=204)
def control(trial_id: UUID, action: Literal["stop", "retry", "replay"], user=Depends(get_current_user)):
    trials.control(user["email"], trial_id, action)


@router.delete("/{trial_id}", status_code=204)
def discard(trial_id: UUID, user=Depends(get_current_user)):
    trials.control(user["email"], trial_id, "discard")


@router.patch("/{trial_id}/projects/{project_id}/{kind}/{ident}", status_code=204)
def edit(
    trial_id: UUID,
    project_id: str,
    kind: Literal["items", "drafts"],
    ident: str,
    body: EditEntry,
    user=Depends(get_current_user),
):
    trials.edit(
        user["email"],
        trial_id,
        project_id,
        kind,
        ident,
        body.version,
        text=body.text,
        pinned=body.pinned,
    )


class CorrectProject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    source_id: int = Field(gt=0)
    conversation: bool = False
    destination: str | None = Field(default=None, min_length=1, max_length=200)


@router.post("/{trial_id}/projects/{project_id}/correct")
def correct(trial_id: UUID, project_id: str, body: CorrectProject, user=Depends(get_current_user)):
    return trials.correct(user["email"], trial_id, project_id, **body.model_dump())
