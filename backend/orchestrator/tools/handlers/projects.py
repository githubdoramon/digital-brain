"""Read project context using the authenticated owner from the controller."""

from fastapi import HTTPException

import projects
from db import get_conn
from todos import _status_sql_expression, _status_sql_params


def handle_search_projects(args, state=None, *, user_email=None, **kwargs):
    thread_only = args.get("current_thread_only", False)
    thread_id = getattr(state, "current_thread_id", None)
    if not user_email or (thread_only and not thread_id):
        return {"results": []}
    query = (args.get("query") or "").strip()
    offset = args.get("offset", 0)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """WITH search AS (SELECT plainto_tsquery('simple',%s) AS words)
            SELECT project_id,title,left(goal,500) AS goal,left(description,300) AS description,status,archived
            FROM intelligence_projects p,search WHERE user_email=%s AND (%s OR NOT archived)
            AND (%s::text IS NULL OR p.status=%s)
            AND (NOT %s OR EXISTS (SELECT 1 FROM project_record_links l
                JOIN conversation_threads t ON t.id=l.thread_id
                WHERE l.project_id=p.project_id AND t.user_email=p.user_email AND t.id=%s))
            AND (%s='' OR strpos(lower(title),lower(%s))>0 OR search_text @@ words)
            ORDER BY (lower(title)=lower(%s)) DESC,ts_rank(search_text,words) DESC,
                archived,created_at DESC,project_id LIMIT 11 OFFSET %s""",
            (
                query,
                user_email,
                args.get("include_archived", False),
                args.get("status"),
                args.get("status"),
                thread_only,
                thread_id,
                query,
                query,
                query,
                offset,
            ),
        )
        rows = cur.fetchall()
    return {"results": rows[:10], "has_more": len(rows) > 10}


def handle_get_project(args, state=None, *, user_email=None, **kwargs):
    if not user_email:
        return {"project": None}
    project_id = args["project_id"]
    section = args.get("section", "overview")
    offset = args.get("offset", 0)
    with get_conn() as conn, conn.cursor() as cur:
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
        if section == "overview":
            cur.execute(
                """SELECT m.kind,count(*) AS count FROM project_members m
                JOIN project_record_catalog r USING(kind,record_id) WHERE m.project_id=%s
                AND (r.owner_email IS NULL OR r.owner_email=%s) GROUP BY m.kind""",
                (project_id, user_email),
            )
            result["member_counts"] = {r["kind"]: r["count"] for r in cur.fetchall()}
            cur.execute(
                """SELECT k.statement,k.status,k.inferred,k.evidence->0 AS citation
                FROM knowledge_subjects s JOIN intelligence_knowledge k USING(knowledge_id)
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
                FROM todos WHERE project_id=%s AND (analysis_owner IS NULL OR analysis_owner=%s))
                SELECT * FROM linked WHERE (%s OR status='pending')
                ORDER BY due_date NULLS LAST,todo_id LIMIT 11 OFFSET %s""",
                (*_status_sql_params(), project_id, user_email, section == "tasks", offset),
            )
        elif section in {"decisions", "knowledge"}:
            cur.execute(
                """SELECT k.knowledge_id,k.statement,k.category,
                CASE WHEN k.status='current' AND k.valid_until < NOW() THEN 'historical' ELSE k.status END AS status,k.inferred,
                k.applicable_at,k.valid_from,k.valid_until,k.evidence->0 AS citation
                FROM intelligence_knowledge k JOIN knowledge_subjects s USING(knowledge_id)
                WHERE k.user_email=%s AND s.subject_ref=%s AND k.deleted_at IS NULL
                AND (%s OR k.category='decision') ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 11 OFFSET %s""",
                (user_email, "project:" + project_id, section == "knowledge", offset),
            )
        elif section == "messages":
            # Message hits provide anchors for the original evidence inspectors.
            query = (args.get("query") or "").strip()
            cur.execute(
                """SELECT * FROM (
                SELECT 'thread' AS kind,t.id AS thread_id,NULL::text AS conversation_id,m.message_id::text AS message_id,
                    m.created_at AS source_time,left(m.content,400) AS excerpt
                FROM project_record_links l JOIN conversation_threads t ON l.thread_id=t.id
                JOIN conversation_messages m ON m.thread_id=t.id
                WHERE l.project_id=%s AND t.user_email=%s AND m.role='user'
                AND t.id IS DISTINCT FROM %s AND (%s='' OR strpos(lower(m.content),lower(%s))>0)
                UNION ALL SELECT 'conversation',NULL,m.conversation_id,m.message_id,m.sent_at,left(m.body,400)
                FROM project_record_links l JOIN messaging_messages m ON m.conversation_id=l.conversation_id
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
