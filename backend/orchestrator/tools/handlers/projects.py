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
        graph = graph_projects.enabled()
        if section == "connections" and graph:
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
        if graph:
            members = graph_projects.SCOPED_MEMBERS
            member_arg = [project_id]
            claim_source = f"""
                ({graph_projects.SCOPED_CLAIMS}) s
                CROSS JOIN LATERAL (
                    SELECT * FROM {graph_knowledge.ITEMS} WHERE knowledge_id=s.knowledge_id OFFSET 0
                ) k
            """
            claim_arg = [project_id]
            claim_filter = ""
        else:
            members = f"SELECT * FROM {graph_projects.MEMBERS} WHERE project_id=%s"
            member_arg = project_id
            claim_source = f"{graph_knowledge.SUBJECTS} s JOIN {graph_knowledge.ITEMS} k USING(knowledge_id)"
            claim_arg = "project:" + project_id
            claim_filter = "AND s.subject_ref=%s"
        if section == "overview":
            if graph:
                member_source = f"({members}) m"
                record_scope = """m.kind IN ('task','event','document','contact','thread','conversation')
                    AND (m.owner_email IS NULL OR m.owner_email=%s)"""
            else:
                member_source = f"({members}) m JOIN {graph_projects.RECORDS} r USING(kind,record_id)"
                record_scope = "(r.owner_email IS NULL OR r.owner_email=%s)"
            cur.execute(
                f"""SELECT m.kind,count(*) AS count FROM {member_source}
                WHERE {record_scope} GROUP BY m.kind""",
                (member_arg, user_email),
            )
            result["member_counts"] = {r["kind"]: r["count"] for r in cur.fetchall()}
            cur.execute(
                f"""SELECT k.statement,k.status,k.inferred,k.evidence->0 AS citation
                FROM {claim_source}
                WHERE k.user_email=%s AND k.deleted_at IS NULL {claim_filter}
                  AND k.status='current' AND (k.valid_until IS NULL OR k.valid_until>=now())
                ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 5""",
                (claim_arg, user_email) if graph else (user_email, claim_arg),
            )
            result["recent_knowledge"] = cur.fetchall()
            return result
        if section in {"tasks", "open_tasks"}:
            cur.execute(
                f"""WITH linked AS (
                SELECT todo_id,description,due_date,{_status_sql_expression("status")} AS status
                FROM todos WHERE todo_id IN (SELECT record_id FROM ({members}) m WHERE kind='task') AND (analysis_owner IS NULL OR analysis_owner=%s))
                SELECT * FROM linked WHERE (%s OR status='pending')
                ORDER BY due_date NULLS LAST,todo_id LIMIT 11 OFFSET %s""",
                (*_status_sql_params(), member_arg, user_email, section == "tasks", offset),
            )
        elif section in {"decisions", "knowledge"}:
            cur.execute(
                f"""SELECT k.knowledge_id,k.statement,k.category,
                CASE WHEN k.status='current' AND k.valid_until < NOW() THEN 'historical' ELSE k.status END AS status,k.inferred,
                k.applicable_at,k.valid_from,k.valid_until,k.evidence->0 AS citation
                FROM {claim_source}
                WHERE k.user_email=%s AND k.deleted_at IS NULL {claim_filter}
                AND (%s OR k.category='decision') ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 11 OFFSET %s""",
                ((claim_arg, user_email) if graph else (user_email, claim_arg)) + (section == "knowledge", offset),
            )
        elif section == "messages":
            # Message hits provide anchors for the original evidence inspectors.
            query = (args.get("query") or "").strip()
            message_access = (
                f"AND EXISTS (SELECT FROM {graph_projects.MESSAGES} visible WHERE visible.message_id=r.message_id OFFSET 0)"
                if graph else ""
            )
            # A single linked history can contribute at most one page plus the skipped rows.
            cur.execute(
                f"""WITH members AS MATERIALIZED ({members})
                SELECT * FROM (
                SELECT 'thread' AS kind,t.id AS thread_id,NULL::text AS conversation_id,m.message_id,
                    m.created_at AS source_time,m.excerpt
                FROM members l JOIN conversation_threads t ON l.kind='thread' AND l.record_id=t.id
                CROSS JOIN LATERAL (
                    SELECT r.message_id::text,r.created_at,left(r.content,400) AS excerpt FROM {CHAT_MESSAGES} r
                    WHERE r.thread_id=t.id AND r.role='user' AND (%s='' OR strpos(lower(r.content),lower(%s))>0)
                    ORDER BY r.created_at DESC,r.message_id::text LIMIT %s
                ) m
                WHERE t.user_email=%s AND t.id IS DISTINCT FROM %s
                UNION ALL SELECT 'conversation',NULL,l.record_id,m.message_id,m.sent_at,m.excerpt
                FROM members l CROSS JOIN LATERAL (
                    SELECT r.message_id,r.sent_at,left(r.body,400) AS excerpt FROM messaging_messages r
                    JOIN messaging_accounts a USING(account_id)
                    WHERE r.conversation_id=l.record_id AND a.user_email=%s AND NOT r.deleted
                      AND (%s='' OR strpos(lower(r.body),lower(%s))>0)
                      {message_access}
                    ORDER BY r.sent_at DESC,r.message_id LIMIT %s
                ) m WHERE l.kind='conversation'
                ) hits ORDER BY source_time DESC,kind,message_id LIMIT 11 OFFSET %s""",
                (
                    member_arg,
                    query, query, offset + 11,
                    user_email,
                    getattr(state, "current_thread_id", None),
                    user_email,
                    query, query, offset + 11,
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
