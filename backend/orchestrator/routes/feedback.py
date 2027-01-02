"""Private feedback inbox. Caller never supplies a gateway call ID or model input."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

import feedback
import graph_projects
import proactive
import proposed_events
from auth import get_current_user


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/feedback", dependencies=[Depends(private)])


class Submit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["work", "activity", "subject", "proposal", "visit"]
    trial: UUID | None = None
    target: str = Field(min_length=1, max_length=512)
    version: str = Field(min_length=1, max_length=80)
    reason: Literal[
        "",
        "useful",
        "already_done",
        "duplicate",
        "not_mine",
        "wrong_subject",
        "wrong_details",
        "wrong_voice",
        "timing",
        "too_verbose",
        "unfinished",
        "wrong_research",
        "monitor_noise",
        "missed_context",
        "irrelevant",
        "missed",
        "other",
    ] = ""
    note: str = Field(default="", max_length=4000)
    expected: str = Field(default="", max_length=12000)


class Missed(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["missed_work", "missed_task", "missed_event"]
    note: str = Field(default="", max_length=4000)
    expected: str = Field(min_length=1, max_length=12000)


@router.post("")
def submit(cmd: Submit | Missed, user=Depends(get_current_user)):
    owner = user["email"]
    with proactive.session(owner) as cur:
        if isinstance(cmd, Missed):
            ident = feedback.record(
                cur,
                owner,
                cmd.kind,
                cmd.expected,
                {},
                [],
                "feedback",
                reason="missed",
                note=cmd.note,
                expected=cmd.expected,
            )
            return {"id": ident}
        return {"id": feedback.submit(cur, owner, cmd)}


def readable(cur, owner, rows):
    """Recheck the current owner projection. No retrieval by arbitrary source ID."""
    allowed = set()
    trials = {}
    for row in rows:
        if tid := row["trial_id"]:
            trials.setdefault(tid, []).append(row)
    for tid, items in sorted(trials.items()):
        proactive.check_trial(cur, owner, tid)
        cur.execute(
            """SELECT id,original->'links' links,original->>'ref' ref FROM feedback_cases
            WHERE owner_email=%s AND trial_id=%s AND id=ANY(%s)""",
            (owner, tid, [r["id"] for r in items]),
        )
        live = cur.fetchall()
        refs = {r["id"]: r["links"] or ([r["ref"]] if r["ref"] else []) for r in live}
        denied = proactive.denied_subjects(cur, tid, {v for group in refs.values() for v in group})
        allowed.update(k for k, values in refs.items() if not denied.intersection(values))
    ids = [r["id"] for r in rows if not r["trial_id"]]
    if ids:
        cur.execute(
            f"""SELECT f.id FROM feedback_cases f WHERE f.owner_email=%s AND f.id=ANY(%s)
          AND (f.kind IN ('missed_task','missed_work','missed_event') OR EXISTS(SELECT FROM {graph_projects.PROPOSALS} p WHERE p.user_email=f.owner_email
                AND p.proposal_id=f.proposal_id OFFSET 0)
          OR EXISTS(SELECT FROM proposed_events pe WHERE pe.user_email=f.owner_email
                AND pe.proposal_id=f.visit_id {proposed_events.DRAFT_VISIBLE} OFFSET 0))""",
            (owner, ids),
        )
        allowed.update(r["id"] for r in cur.fetchall())
    return allowed


View = Literal["all", "notes", "selected", "incomplete"]
Source = Literal["all", "proactive", "task", "event"]


def filters(view, source):
    where = {
        "all": "true",
        "notes": (
            "(reason<>'' OR note<>'' OR expected<>'' OR action IN ('edit','correct','redirect') "
            "OR coalesce(review->>'note','')<>'' OR coalesce(review->>'expected','')<>'')"
        ),
        "selected": "review->>'selected'='true'",
        "incomplete": "EXISTS(SELECT FROM feedback_calls c WHERE c.case_id=f.id AND c.state IN ('partial','unavailable'))",
    }[view]
    group = {
        "all": "true",
        "proactive": "(trial_id IS NOT NULL OR kind='missed_work')",
        "task": "kind IN ('task','task_change','missed_task')",
        "event": "kind IN ('visit','event','missed_event')",
    }[source]
    return f"({where}) AND ({group})"


@router.get("")
def inbox(
    before: int | None = Query(None, gt=0),
    view: View = "all",
    source: Source = "all",
    user=Depends(get_current_user),
):
    owner = user["email"]
    with proactive.session(owner) as cur:
        cur.execute(
            f"""SELECT f.id,trial_id,kind,title,action,reason,created_at,revision,
            review->'selected' AS selected,coalesce(review->>'expected',nullif(expected,''),note) AS comment,
            (SELECT jsonb_agg(state ORDER BY position) FROM feedback_calls WHERE case_id=f.id) states
            FROM feedback_cases f WHERE owner_email=%s AND (%s::bigint IS NULL OR id<%s)
            AND {filters(view, source)} ORDER BY id DESC LIMIT 26""",
            (owner, before, before),
        )
        rows = cur.fetchall()
        allowed = readable(cur, owner, rows[:25])
        return {
            "items": [r for r in rows[:25] if r["id"] in allowed],
            "next": rows[24]["id"] if len(rows) > 25 else None,
        }


class Download(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: View = "all"
    source: Source = "all"
    before: int | None = Field(default=None, gt=0)
    exchanges: bool = Field(default=False, strict=True)


@router.post("/export")
def export_feedback(cmd: Download, user=Depends(get_current_user)):
    """One bounded page of the filtered inbox, including unrated and missed examples."""
    owner = user["email"]
    size = 10 if cmd.exchanges else 100
    with proactive.session(owner) as cur:
        cur.execute(
            f"""SELECT id,trial_id,kind,title,action,reason,note,expected,created_at,
                       revision,original,changes,review
            FROM feedback_cases f WHERE owner_email=%s AND (%s::bigint IS NULL OR id<%s)
            AND {filters(cmd.view, cmd.source)} ORDER BY id DESC LIMIT %s""",
            (owner, cmd.before, cmd.before, size + 1),
        )
        rows = cur.fetchall()
        allowed = readable(cur, owner, rows[:size])
        cases = {r["id"]: feedback.analysis_case(r) for r in rows[:size] if r["id"] in allowed}
        if cases:
            extra = ", CASE WHEN c.state='captured' THEN c.exchange END exchange" if cmd.exchanges else ""
            cur.execute(
                f"""SELECT c.case_id,c.position,c.state,c.failure,c.reference{extra}
                FROM feedback_calls c JOIN feedback_cases f ON f.id=c.case_id
                WHERE f.owner_email=%s AND c.case_id=ANY(%s) ORDER BY c.case_id,c.position""",
                (owner, list(cases)),
            )
            for call in cur.fetchall():
                info = feedback.fields(call, "position state failure")
                info.update(feedback.fields(call["reference"], "stage endpoint model schema"))
                if cmd.exchanges and call["state"] == "captured" and call.get("exchange"):
                    info.update(feedback.fields(call["exchange"], "request response"))
                cases[call["case_id"]]["calls"].append(info)
        feedback.logger.info(
            "[feedback] download_page cases=%d exchanges=%s more=%s",
            len(cases), cmd.exchanges, len(rows) > size,
        )
        return {
            "items": list(cases.values()),
            "next": rows[size - 1]["id"] if len(rows) > size else None,
        }


def checked(cur, owner, ident):
    cur.execute("SELECT * FROM feedback_cases WHERE id=%s AND owner_email=%s", (ident, owner))
    item = cur.fetchone()
    if not item or ident not in readable(cur, owner, [item]):
        raise HTTPException(404, "Feedback unavailable.")
    item.pop("owner_email")
    return item


@router.get("/{ident}")
def detail(ident: int, user=Depends(get_current_user)):
    owner = user["email"]
    with proactive.session(owner) as cur:
        item = checked(cur, owner, ident)
        cur.execute(
            """SELECT position,reference,state,failure,attempts FROM feedback_calls
          WHERE case_id=%s ORDER BY position""",
            (ident,),
        )
        return {**item, "calls": cur.fetchall()}


@router.get("/{ident}/calls/{position}")
def exchange(ident: int, position: int, user=Depends(get_current_user)):
    with proactive.session(user["email"]) as cur:
        checked(cur, user["email"], ident)
        cur.execute(
            "SELECT exchange FROM feedback_calls WHERE case_id=%s AND position=%s",
            (ident, position),
        )
        row = cur.fetchone()
        if not row or not row["exchange"]:
            raise HTTPException(404, "This exchange is unavailable.")
        return row["exchange"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(gt=0)
    selected: bool
    expected: str = Field(default="", max_length=12000)
    note: str = Field(default="", max_length=4000)
    position: int | None = Field(default=None, ge=1)
    verdict: Literal["unrated", "good", "needs_changes", "bad", "missed"] = "unrated"


@router.post("/{ident}/review")
def review(ident: int, cmd: Review, user=Depends(get_current_user)):
    owner = user["email"]
    with proactive.session(owner) as cur:
        checked(cur, owner, ident)
        if cmd.selected and not cmd.expected:
            raise HTTPException(422, "Describe what should have happened first.")
        if cmd.position is not None:
            cur.execute(
                "SELECT 1 FROM feedback_calls WHERE case_id=%s AND position=%s AND state='captured'",
                (ident, cmd.position),
            )
            if not cur.fetchone():
                raise HTTPException(422, "Choose an available exchange.")
        cur.execute(
            """UPDATE feedback_cases SET review=%s,revision=revision+1
          WHERE owner_email=%s AND id=%s AND revision=%s RETURNING revision""",
            (Jsonb(cmd.model_dump(exclude={"revision"})), owner, ident, cmd.revision),
        )
        row = cur.fetchone()
        if not row:
            feedback.changed()
        feedback.logger.info(
            "[feedback] review scope=%s verdict=%s selected=%s",
            "model" if cmd.position else "outcome",
            cmd.verdict,
            cmd.selected,
        )
        return row


@router.post("/{ident}/retry")
def retry(ident: int, user=Depends(get_current_user)):
    with proactive.session(user["email"]) as cur:
        checked(cur, user["email"], ident)
        cur.execute(
            """UPDATE feedback_calls SET attempts=0,state='pending',due=now(),failure=NULL
          WHERE case_id=%s AND state IN ('unavailable','partial')""",
            (ident,),
        )
        return {"queued": cur.rowcount}


@router.delete("/{ident}")
def delete(ident: int, user=Depends(get_current_user)):
    with proactive.session(user["email"]) as cur:
        cur.execute(
            "DELETE FROM feedback_cases WHERE owner_email=%s AND id=%s", (user["email"], ident)
        )
        return {"deleted": bool(cur.rowcount)}


@router.post("/{ident}/export")
def export_case(ident: int, user=Depends(get_current_user)):
    """Explicit local download. Never mix the answer or reviewer notes into replay inputs."""
    with proactive.session(user["email"]) as cur:
        item = checked(cur, user["email"], ident)
        review = item["review"]
        if not review or not review["selected"]:
            raise HTTPException(409, "Save this as an evaluation case first.")
        result = {
            "format": "brain.private-case.v1",
            "source": item["kind"],
            "observed": item["original"],
            "feedback": feedback.fields(item, "action changes reason note expected created_at"),
            "review": review,
            "scope": "outcome",
        }
        if review["position"] is not None:
            cur.execute(
                """SELECT reference,exchange FROM feedback_calls
              WHERE case_id=%s AND position=%s AND state='captured'""",
                (ident, review["position"]),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(409, "This exchange is no longer available.")
            result.update(
                scope="model",
                request=row["exchange"]["request"],
                response=row["exchange"]["response"],
                gateway=row["exchange"]["gateway"],
                operation=feedback.fields(row["reference"], "stage schema endpoint sent hash"),
            )
        feedback.logger.info("[feedback] private_download scope=%s", result["scope"])
        return result
