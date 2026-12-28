"""Shared knowledge API, through the existing authenticated mobile proxy."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.errors import InsufficientPrivilege
from pydantic import BaseModel, Field

import db
import graph_saved_waits
import knowledge
import knowledge_jobs
import knowledge_review
import learning_progress
from auth import get_current_user


class ReviewDecision(BaseModel):
    source_id: int = Field(gt=0, le=2**63 - 1)
    part: int = Field(ge=0, le=2**31 - 1)
    key: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=64, max_length=64)
    action: Literal["archive", "restore", "confirm"]
    contact_id: str | None = Field(default=None, max_length=512)
    display_name: str | None = Field(default=None, max_length=512)


class Correction(BaseModel):
    statement: str = Field(min_length=3, max_length=2000)
    category: str | None = None


def create_knowledge_router():
    def private(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(
        prefix="/mobile/knowledge", tags=["knowledge"], dependencies=[Depends(private)]
    )

    @router.get("")
    def listing(
        query: str | None = None,
        subject: str | None = None,
        limit: int = Query(40, ge=1, le=100),
        offset: int = Query(0, ge=0),
        profile: bool = False,
        conflicts_only: bool = False,
        user=Depends(get_current_user),
    ):
        return {
            "knowledge": knowledge.list_items(
                user["email"],
                query=query,
                subject=subject,
                limit=limit,
                offset=offset,
                profile=profile,
                conflicts_only=conflicts_only,
            )
        }

    @router.get("/entities")
    def entities(query: str | None = None, user=Depends(get_current_user)):
        return {"entities": knowledge.entities_for(user["email"], query=query)}

    @router.get("/summary")
    def summary(subject: str, user=Depends(get_current_user)):
        return knowledge.summary_for(user["email"], subject)

    @router.get("/questions")
    def questions(
        archived: bool = False, offset: int = Query(0, ge=0, le=2**31 - 1),
        counts_only: bool = False, user=Depends(get_current_user),
    ):
        return knowledge_review.questions(user["email"], archived, offset, counts_only)

    @router.post("/questions")
    def decide(payload: ReviewDecision, user=Depends(get_current_user)):
        if payload.action == "confirm" and not (payload.contact_id and payload.display_name):
            raise HTTPException(422, "Choose a contact")
        if not knowledge_review.decide(user["email"], payload):
            raise HTTPException(409, "Question or contact changed. Refresh and try again.")
        return {"ok": True}

    @router.get("/progress")
    def progress(user=Depends(get_current_user)):
        report = learning_progress.snapshot(user["email"])
        return {**report.pop("counts"), "details": report}

    @router.post("/retry")
    def retry(user=Depends(get_current_user)):
        return knowledge_jobs.retry_failed(user["email"])

    @router.post("/erasure")
    def erase(node_id: int = Query(gt=0), user=Depends(get_current_user)):
        if not db.GRAPH_TASK_SCHEMA:
            raise HTTPException(404, "Erasure target not found")
        try:
            with db.get_conn() as conn, conn.cursor() as cur:
                graph_saved_waits.viewer(cur, user["email"])
                cur.execute("SELECT graph_explicit_erase(%s) AS result", (node_id,))
                result = cur.fetchone()["result"]
                conn.commit()
        except InsufficientPrivilege:
            raise HTTPException(404, "Erasure target not found") from None
        return result

    @router.get("/{knowledge_id}/wait-history")
    def wait_history(knowledge_id: str, as_of: datetime, user=Depends(get_current_user)):
        if as_of.tzinfo is None:
            raise HTTPException(422, "Include a timezone")
        result = (
            graph_saved_waits.history(user["email"], knowledge_id, as_of)
            if db.GRAPH_TASK_SCHEMA
            else None
        )
        if not result:
            raise HTTPException(404, "Wait history not found")
        return result

    @router.patch("/{knowledge_id}")
    def correct(knowledge_id: str, payload: Correction, user=Depends(get_current_user)):
        if payload.category is not None and payload.category not in knowledge.CATEGORIES:
            raise HTTPException(422, "Unknown category")
        row = knowledge.change(
            user["email"], knowledge_id, statement=payload.statement, category=payload.category
        )
        if not row:
            raise HTTPException(404, "Knowledge not found")
        return {"knowledge": row}

    @router.delete("/{knowledge_id}", status_code=204)
    def remove(knowledge_id: str, user=Depends(get_current_user)):
        if not knowledge.change(user["email"], knowledge_id, delete=True):
            raise HTTPException(404, "Knowledge not found")
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
