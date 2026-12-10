"""Read project context using the authenticated owner from the controller."""

from fastapi import HTTPException

import graph_knowledge
import graph_projects
import projects
from db import CHAT_MESSAGES, get_conn
from todos import _status_sql_expression, _status_sql_params


def handle_get_project(args, state=None, *, user_email=None, **kwargs):
    if not user_email:
        return {"project": None}
    project_id = args["project_id"]
    section = args.get("section", "overview")
    offset = args.get("offset", 0)
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, user_email)
        try:
            project = projects.get_project(cur, user_email, project_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                return {"project": None}
            raise
        if state is not None:
            state.remember_information_candidate(
                kind="project",
                candidate_id=project_id,
                label=project["title"],
                inspected=True,
                source_tool="get_project",
                metadata={"goal": project["goal"]},
                role_hints=["subject_entity"],
            )
        result = {"project": project, "section": section, "offset": offset}
        if section == "connections" and graph_projects.enabled():
            from graph_traversal import walk

            cur.execute(
                "SELECT graph_read_origin('project','intelligence_projects',jsonb_build_array(%s::text)) AS node_id",
                (project_id,),
            )
            origin = cur.fetchone()
            return {
                **result,
                **(
                    walk(
                        user_email,
                        "project",
                        origin["node_id"],
                        ("IN_PROJECT", "WORKS_ON", "ASSIGNED_TO"),
                    )
                    if origin
                    else {"paths": [], "truncated": False}
                ),
            }
        if section == "overview":
            cur.execute(
                f"""SELECT m.kind,count(*) AS count FROM {graph_projects.MEMBERS} m
                JOIN {graph_projects.RECORDS} r USING(kind,record_id) WHERE m.project_id=%s
                AND (r.owner_email IS NULL OR r.owner_email=%s) GROUP BY m.kind""",
                (project_id, user_email),
            )
            result["member_counts"] = {r["kind"]: r["count"] for r in cur.fetchall()}
            cur.execute(
                f"""SELECT k.statement,k.status,k.inferred,k.evidence->0 AS citation
                FROM {graph_knowledge.SUBJECTS} s JOIN {graph_knowledge.ITEMS} k USING(knowledge_id)
                WHERE s.subject_ref=%s AND k.user_email=%s AND k.deleted_at IS NULL
                  AND k.status='current' AND (k.valid_until IS NULL OR k.valid_until>=now())
                ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 5""",
                ("project:" + project_id, user_email),
            )
            result["recent_knowledge"] = cur.fetchall()
            return result
        if section in {"tasks", "open_tasks"}:
            cur.execute(
                f"""WITH linked AS (
                SELECT todo_id,description,due_date,{_status_sql_expression("status")} AS status
                FROM todos WHERE todo_id IN (SELECT record_id FROM {graph_projects.MEMBERS} WHERE kind='task' AND project_id=%s) AND (analysis_owner IS NULL OR analysis_owner=%s))
                SELECT * FROM linked WHERE (%s OR status='pending')
                ORDER BY due_date NULLS LAST,todo_id LIMIT 11 OFFSET %s""",
                (*_status_sql_params(), project_id, user_email, section == "tasks", offset),
            )
        elif section in {"decisions", "knowledge"}:
            cur.execute(
                f"""SELECT k.knowledge_id,k.statement,k.category,
                CASE WHEN k.status='current' AND k.valid_until < NOW() THEN 'historical' ELSE k.status END AS status,k.inferred,
                k.applicable_at,k.valid_from,k.valid_until,k.evidence->0 AS citation
                FROM {graph_knowledge.ITEMS} k JOIN {graph_knowledge.SUBJECTS} s USING(knowledge_id)
                WHERE k.user_email=%s AND s.subject_ref=%s AND k.deleted_at IS NULL
                AND (%s OR k.category='decision') ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 11 OFFSET %s""",
                (user_email, "project:" + project_id, section == "knowledge", offset),
            )
        elif section == "messages":
            # Message hits provide anchors for the original evidence inspectors.
            query = (args.get("query") or "").strip()
            cur.execute(
                f"""SELECT * FROM (
                SELECT 'thread' AS kind,t.id AS thread_id,NULL::text AS conversation_id,m.message_id::text AS message_id,
                    m.created_at AS source_time,left(m.content,400) AS excerpt
                FROM {graph_projects.LINKS} l JOIN conversation_threads t ON l.thread_id=t.id
                JOIN {CHAT_MESSAGES} m ON m.thread_id=t.id
                WHERE l.project_id=%s AND t.user_email=%s AND m.role='user'
                AND t.id IS DISTINCT FROM %s AND (%s='' OR strpos(lower(m.content),lower(%s))>0)
                UNION ALL SELECT 'conversation',NULL,m.conversation_id,m.message_id,m.sent_at,left(m.body,400)
                FROM {graph_projects.LINKS} l JOIN {graph_projects.MESSAGES} m ON m.conversation_id=l.conversation_id
                JOIN messaging_accounts a ON a.account_id=m.account_id
                WHERE l.project_id=%s AND a.user_email=%s AND NOT m.deleted
                AND (%s='' OR strpos(lower(m.body),lower(%s))>0)
                ) hits ORDER BY source_time DESC,kind,message_id LIMIT 11 OFFSET %s""",
                (
                    project_id,
                    user_email,
                    getattr(state, "current_thread_id", None),
                    query,
                    query,
                    project_id,
                    user_email,
                    query,
                    query,
                    offset,
                ),
            )
        else:
            page = projects.records(
                cur, user_email, project_id, kind=section, offset=offset, limit=10
            )
            return {**result, "rows": page["records"], "has_more": page["has_more"]}
        rows = cur.fetchall()
        return {**result, "rows": rows[:10], "has_more": len(rows) > 10}
