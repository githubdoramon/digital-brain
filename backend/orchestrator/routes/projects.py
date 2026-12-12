from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable, QueryCanceled
from pydantic import BaseModel, ConfigDict, Field

import graph_knowledge
import graph_projects
import graph_search
import projects
from auth import get_current_user
from db import bounded_graph_reads, get_conn


class ProjectFields(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    status: projects.ProjectStatus = "planned"
    title: str = Field(min_length=1, max_length=2000)
    goal: str = Field(default="", max_length=2000)
    description: str = Field(default="", max_length=2000)


class ProjectUpdate(ProjectFields):
    archived: bool
    version: int = Field(ge=1)


def create_projects_router():
    router = APIRouter(prefix="/projects")

    @router.get("")
    def list_projects(
        archived: bool = False,
        q: str = Query("", max_length=200),
        offset: int = Query(0, ge=0),
        user=Depends(get_current_user),
    ):
        if q.strip() and graph_search.enabled():
            if offset >= graph_search.MAX_RANKED:
                return {"projects": [], "has_more": False, "truncated": True}
            owner = user["account_id"]
            try:
                result = graph_search.search(owner, graph_search.SearchRequest(
                    kind="project", query=q, archived=archived, limit=100, offset=offset
                ), owned_projects_only=True)
            except graph_search.SearchUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc
            keys = [row["record_id"] for row in result["results"]]
            with get_conn() as conn, conn.cursor() as cur:
                graph_projects.bind(cur, owner)
                cur.execute(f"""SELECT project_id,user_email,title,description,goal,status,
                  {graph_projects.CREATION_EVIDENCE} AS evidence,archived,version,created_at
                  FROM intelligence_projects p WHERE user_email=%s AND archived=%s
                    AND project_id=ANY(%s) AND graph_read_origin('project','intelligence_projects',jsonb_build_array(project_id)) IS NOT NULL
                  ORDER BY array_position(%s::text[],project_id)""", (owner, archived, keys, keys))
                rows = cur.fetchall()
            return {"projects": rows, "has_more": result["has_more"], "truncated": result["truncated"]}
        with get_conn() as conn, conn.cursor() as cur:
            graph_projects.bind(cur, user["account_id"])
            cur.execute(
                f"""SELECT project_id,user_email,title,description,goal,status,{graph_projects.CREATION_EVIDENCE} AS evidence,archived,version,created_at FROM intelligence_projects WHERE user_email=%s AND archived=%s
                AND (%s='' OR strpos(lower(title),lower(%s))>0 OR search_text @@ plainto_tsquery('simple',%s))
                ORDER BY created_at DESC,project_id LIMIT 101 OFFSET %s""",
                (user["account_id"], archived, q.strip(), q.strip(), q.strip(), offset),
            )
            rows = cur.fetchall()
        return {"projects": rows[:100], "has_more": len(rows) > 100}

    @router.post("", status_code=201)
    def create_project(body: ProjectFields, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            if projects.matching_title(cur, user["account_id"], body.title):
                raise HTTPException(409, "A project with this name already exists")
            ident = "project_" + uuid4().hex
            projects.create_project(cur, user["account_id"], ident, body.title, body.description, body.goal, body.status)
            conn.commit()
            return {"project_id": ident}

    @router.get("/{project_id}")
    def project(project_id: str, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            return projects.get_project(cur, user["account_id"], project_id)

    @router.put("/{project_id}")
    def update(project_id: str, body: ProjectUpdate, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            match = projects.matching_title(cur, user["account_id"], body.title)
            current = projects.get_project(cur, user["account_id"], project_id, lock=True)
            if current["version"] != body.version:
                raise HTTPException(409, "Project has changed. Reload before editing.")
            if body.title != current["title"] and match and match["project_id"] != project_id:
                raise HTTPException(422, "A project with this name already exists")
            cur.execute(
                """UPDATE intelligence_projects SET title=%s,description=%s,goal=%s,status=%s,archived=%s,version=version+1
                WHERE project_id=%s""",
                (
                    body.title,
                    body.description,
                    body.goal if "goal" in body.model_fields_set else current["goal"],
                    body.status if "status" in body.model_fields_set else current["status"],
                    body.archived,
                    project_id,
                ),
            )
            graph_knowledge.label(cur, user["account_id"], "project:" + project_id, "project", body.title, rename=True)
            row = projects.get_project(cur, user["account_id"], project_id)
            conn.commit()
            return row

    @router.get("/{project_id}/records")
    def records(
        project_id: str,
        candidates: bool = False,
        kind: projects.RecordKind | None = None,
        q: str = Query("", max_length=200),
        offset: int = Query(0, ge=0),
        user=Depends(get_current_user),
    ):
        try:
            with bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
                projects.get_project(cur, user["account_id"], project_id)
                return projects.records(
                    cur,
                    user["account_id"],
                    project_id,
                    candidates=candidates,
                    kind=kind,
                    query=q.strip(),
                    offset=offset,
                )
        except (LockNotAvailable, QueryCanceled, OperationalError):
            raise HTTPException(503, "Could not load project records. Please try again.") from None

    @router.put("/{project_id}/links")
    @router.delete("/{project_id}/links")
    def change_link(
        project_id: str,
        kind: projects.RecordKind,
        record_id: str,
        request: Request,
        membership_id: int | None = None,
        membership_version: int | None = None,
        operation_id: str | None = Query(None, min_length=1, max_length=160),
        user=Depends(get_current_user),
    ):
        with get_conn() as conn, conn.cursor() as cur:
            projects.set_link(
                cur, user["account_id"], project_id, kind, record_id, add=request.method == "PUT",
                expected_id=membership_id,expected_version=membership_version,operation_id=operation_id
            )
            conn.commit()
        return {"ok": True}

    return router
