"""Authenticated project projections and membership commands for the cutover."""

import psycopg
from fastapi import HTTPException

import db

MEMBERS = "graph_project_memberships" if db.GRAPH_TASK_SCHEMA else "project_members"
RECORDS = "graph_project_records" if db.GRAPH_TASK_SCHEMA else "project_record_catalog"
LINKS = "graph_project_memberships" if db.GRAPH_TASK_SCHEMA else "project_record_links"


CREATION_EVIDENCE = (
    "graph_project_creation_evidence(project_id)" if db.GRAPH_TASK_SCHEMA else "evidence"
)
TASK_EVIDENCE = "graph_task_evidence" if db.GRAPH_TASK_SCHEMA else "intelligence_task_evidence"
TASKS = "graph_visible_tasks" if db.GRAPH_TASK_SCHEMA else "todos"
PROPOSALS = "graph_proposals" if db.GRAPH_TASK_SCHEMA else "intelligence_proposals"
MESSAGES = "graph_reader_messages" if db.GRAPH_TASK_SCHEMA else "messaging_messages"


def enabled():
    return bool(db.GRAPH_TASK_SCHEMA)


def bind(cur, owner):
    if db.GRAPH_TASK_SCHEMA:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner or "",))


def change(
    cur,
    owner,
    project,
    kind,
    record,
    add,
    expected_id=None,
    expected_version=None,
    operation_id=None,
):
    bind(cur, owner)
    try:
        cur.execute(
            "SELECT graph_project_link(%s,%s,%s,%s,%s,%s,%s)",
            (project, kind, record, add, expected_id, expected_version, operation_id),
        )
    except psycopg.errors.InsufficientPrivilege as exc:
        raise HTTPException(404, "Project or record unavailable") from exc
    except psycopg.Error as exc:
        if exc.sqlstate == "P4001":
            raise HTTPException(409, "Project membership changed. Reload the project.") from exc
        raise


def memberships(cur, owner, tasks):
    bind(cur, owner)
    cur.execute(
        """SELECT m.record_id,m.project_id,p.title FROM graph_project_memberships m
        JOIN intelligence_projects p USING(project_id) WHERE m.kind='task' AND m.record_id=ANY(%s)
        ORDER BY lower(p.title),p.project_id""",
        (tasks,),
    )
    result = {}
    for row in cur.fetchall():
        result.setdefault(row["record_id"], []).append(
            {"project_id": row["project_id"], "title": row["title"]}
        )
    return result
