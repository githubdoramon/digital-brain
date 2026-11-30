from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

import projects
from auth import get_current_user
from db import get_conn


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
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT project_id,user_email,title,description,goal,status,evidence,archived,version,created_at FROM intelligence_projects WHERE user_email=%s AND archived=%s
                AND (%s='' OR strpos(lower(title),lower(%s))>0 OR search_text @@ plainto_tsquery('simple',%s))
                ORDER BY created_at DESC,project_id LIMIT 101 OFFSET %s""",
                (user["email"], archived, q.strip(), q.strip(), q.strip(), offset),
            )
            rows = cur.fetchall()
        return {"projects": rows[:100], "has_more": len(rows) > 100}

    @router.post("", status_code=201)
    def create_project(body: ProjectFields, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            if projects.matching_title(cur, user["email"], body.title):
                raise HTTPException(409, "A project with this name already exists")
            cur.execute(
                """INSERT INTO intelligence_projects(project_id,user_email,title,description,goal,status,evidence)
                VALUES (%s,%s,%s,%s,%s,%s,'[]') RETURNING project_id""",
                (
                    "project_" + uuid4().hex,
                    user["email"],
                    body.title,
                    body.description,
                    body.goal,
                    body.status,
                ),
            )
            row = cur.fetchone()
            conn.commit()
            return row

    @router.get("/{project_id}")
    def project(project_id: str, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            return projects.get_project(cur, user["email"], project_id)

    @router.put("/{project_id}")
    def update(project_id: str, body: ProjectUpdate, user=Depends(get_current_user)):
        with get_conn() as conn, conn.cursor() as cur:
            match = projects.matching_title(cur, user["email"], body.title)
            current = projects.get_project(cur, user["email"], project_id, lock=True)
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
            cur.execute(
                """UPDATE knowledge_entities SET label=%s WHERE user_email=%s AND entity_ref=%s""",
                (body.title, user["email"], "project:" + project_id),
            )
            row = projects.get_project(cur, user["email"], project_id)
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
        with get_conn() as conn, conn.cursor() as cur:
            projects.get_project(cur, user["email"], project_id)
            return projects.records(
                cur,
                user["email"],
                project_id,
                candidates=candidates,
                kind=kind,
                query=q.strip(),
                offset=offset,
            )

    @router.put("/{project_id}/links")
    @router.delete("/{project_id}/links")
    def change_link(
        project_id: str,
        kind: projects.RecordKind,
        record_id: str,
        request: Request,
        user=Depends(get_current_user),
    ):
        with get_conn() as conn, conn.cursor() as cur:
            projects.set_link(
                cur, user["email"], project_id, kind, record_id, add=request.method == "PUT"
            )
            conn.commit()
        return {"ok": True}

    return router
