from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

import intelligence
import intelligence_jobs
import learning_progress
import messaging_archive
import top_of_mind
from auth import get_current_user
from db import get_conn
from routes.projects import create_projects_router


def create_intelligence_router():
    def private_response(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(
        prefix="/mobile/intelligence",
        tags=["intelligence"],
        dependencies=[Depends(private_response)],
    )

    router.include_router(create_projects_router())

    @router.post("/top-of-mind")
    def run_top_of_mind(
        timezone: str = Query(default="Europe/Lisbon", max_length=100),
        user=Depends(get_current_user),
        snapshot_id: UUID | None = Header(default=None, alias="x-brain-snapshot-id"),
    ):
        try:
            zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Unknown timezone")
        try:
            return top_of_mind.snapshot(user["email"], zone, request_id=snapshot_id)
        except top_of_mind.SnapshotUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc

    @router.get("/sources/{source_id}")
    def source(
        source_id: int,
        part: int = Query(default=0, ge=0, le=1000000),
        user=Depends(get_current_user),
    ):
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM intelligence_sources WHERE source_id=%s
                AND (owner_email IS NULL OR owner_email=%s)""",
                (source_id, user["email"]),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Source not found")
            actor = None
            if row["kind"] == "message":
                cur.execute(
                    """SELECT i.display_name FROM messaging_identities i
                    JOIN messaging_accounts a USING(account_id)
                    WHERE i.identity_id=%s AND a.user_email=%s""",
                    (row["payload"].get("identity_id"), user["email"]),
                )
                identity = cur.fetchone()
                actor = (
                    "You"
                    if row["payload"].get("outgoing")
                    else (identity or {}).get("display_name")
                )
            return {
                "kind": row["kind"],
                "source_link": messaging_archive.message_link(user["email"], row["entity_id"])
                if row["kind"] == "message"
                else None,
                "entity_id": row["entity_id"],
                "current": intelligence._current(cur, row, user["email"]),
                "speaker": actor,
                **row["payload"],
                "text": row["payload"].get("text", "")[
                    part * intelligence.CHUNK_SIZE : (part + 1) * intelligence.CHUNK_SIZE + 400
                ],
            }

    @router.get("/status")
    def status(user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT started_at, seeded, last_success_at FROM intelligence_state WHERE user_email=%s",
                (user["email"],),
            )
            state = cur.fetchone()
            cur.execute(
                """SELECT slot,status,batches,error_code,knowledge_only,cutoff,started_at,lease_until,next_attempt_at
                FROM intelligence_runs
                WHERE user_email=%s ORDER BY cutoff DESC LIMIT 8""",
                (user["email"],),
            )
            runs = [dict(r) for r in cur.fetchall()]
            cur.execute(
                f"""SELECT COUNT(*) FILTER (WHERE next_attempt_at IS NOT NULL) AS retrying,
                COUNT(*) FILTER (WHERE next_attempt_at IS NULL) AS paused
                FROM intelligence_failures f WHERE user_email=%s AND NOT knowledge_only
                AND {intelligence.outstanding_failure_sql()}""",
                (user["email"],),
            )
            failures = dict(cur.fetchone())
        return {
            "schedule": [f"{hour:02d}:00" for hour in intelligence_jobs.HOURS],
            "timezone": intelligence_jobs.TIMEZONE,
            "state": state,
            "runs": runs,
            "failures": failures,
            "progress": learning_progress.snapshot(user["email"])["intelligence"],
        }

    @router.post("/retry-failures")
    def retry_failures(user=Depends(get_current_user)):
        return {"retrying": intelligence.retry_failures(user["email"])}

    return router
