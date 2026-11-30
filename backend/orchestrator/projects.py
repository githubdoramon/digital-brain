"""Owner-scoped project membership. Tasks retain their single primary project."""

from typing import Literal

from fastapi import HTTPException
from psycopg.errors import ForeignKeyViolation

from messaging_links import source_link

ProjectStatus = Literal["planned", "ongoing", "done", "cancelled"]
RecordKind = Literal["event", "document", "thread", "conversation", "task"]
LINK_COLUMNS = {
    "event": "event_id",
    "document": "document_id",
    "thread": "thread_id",
    "conversation": "conversation_id",
}


# Parameters for these entity-filter subqueries are the signed-in owner and selected project IDs.
_SELECTED_MEMBERS = """
    SELECT m.kind, m.record_id FROM project_members m
    JOIN intelligence_projects p USING (project_id)
    WHERE p.user_email = %s AND p.project_id = ANY(%s)
"""
PROJECT_EVENT_IDS = f"SELECT record_id FROM ({_SELECTED_MEMBERS}) m WHERE kind = 'event'"
PROJECT_DOCUMENT_IDS = f"SELECT record_id FROM ({_SELECTED_MEMBERS}) m WHERE kind = 'document'"
PROJECT_CONTACT_IDS = f"""
    WITH members AS ({_SELECTED_MEMBERS})
    SELECT contact_id FROM event_contacts WHERE event_id IN (SELECT record_id FROM members WHERE kind='event')
    UNION ALL SELECT contact_id FROM document_contacts WHERE document_id IN (SELECT record_id FROM members WHERE kind='document')
    UNION ALL SELECT contact_id FROM todo_contacts WHERE todo_id IN (SELECT record_id FROM members WHERE kind='task')
    UNION ALL SELECT assignee_ref FROM todos WHERE assignee_kind='contact'
        AND todo_id IN (SELECT record_id FROM members WHERE kind='task')
"""
PROJECT_PLACE_IDS = f"""
    WITH members AS ({_SELECTED_MEMBERS})
    SELECT place_id FROM events WHERE id IN (SELECT record_id FROM members WHERE kind='event')
    UNION ALL SELECT place_id FROM todo_places WHERE todo_id IN (SELECT record_id FROM members WHERE kind='task')
"""


def matching_title(cur, owner, title):
    # Serialize synchronous creation and proposal acceptance for this owner's title.
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s || ':' || lower(btrim(%s)), 0))",
        (owner, title),
    )
    cur.execute(
        """SELECT project_id,archived FROM intelligence_projects
        WHERE user_email=%s AND lower(btrim(title))=lower(btrim(%s))
        ORDER BY archived,created_at,project_id LIMIT 1""",
        (owner, title),
    )
    return cur.fetchone()


def get_project(cur, owner, project_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    cur.execute(
        """SELECT project_id,title,description,goal,status,archived,version,created_at FROM intelligence_projects
        WHERE user_email=%s AND project_id=%s"""
        + lock_clause,
        (owner, project_id),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Project not found")
    return row


def records(cur, owner, project_id, *, candidates=False, kind=None, query="", offset=0, limit=50):
    filters = ["(r.owner_email IS NULL OR r.owner_email=%s)"]
    params = [project_id, owner]
    if candidates:
        filters.append("m.project_id IS NULL")
        # Moving a task requires explicitly unlinking its existing primary project.
        filters.append("""(r.kind <> 'task' OR NOT EXISTS (SELECT 1 FROM todos t
            WHERE t.todo_id=r.record_id AND t.project_id IS NOT NULL))""")
    else:
        filters.append("m.project_id IS NOT NULL")
    if kind:
        filters.append("r.kind=%s")
        params.append(kind)
    if query:
        filters.append("strpos(lower(r.title), lower(%s)) > 0")
        params.append(query)
    cur.execute(
        """SELECT r.kind,r.record_id,r.title,r.record_date,r.provider FROM project_record_catalog r
        LEFT JOIN project_members m ON m.kind=r.kind AND m.record_id=r.record_id AND m.project_id=%s
        WHERE """
        + " AND ".join(filters)
        + " ORDER BY r.record_date DESC NULLS LAST,lower(r.title),r.kind,r.record_id LIMIT %s OFFSET %s",
        (*params, limit + 1, offset),
    )
    rows = cur.fetchall()
    visible = rows[:limit]
    conversations = [r for r in visible if r["kind"] == "conversation"]
    if conversations and not candidates:
        cur.execute(
            """SELECT c.conversation_id,c.external_id,c.source_username,c.source_phone
            FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
            WHERE a.user_email=%s AND c.conversation_id=ANY(%s)""",
            (owner, [r["record_id"] for r in conversations]),
        )
        details = {r["conversation_id"]: r for r in cur.fetchall()}
        for record in conversations:
            if chat := details.get(record["record_id"]):
                record["source_link"] = source_link(
                    record["provider"],
                    chat["external_id"],
                    source_username=chat["source_username"],
                    source_phone=chat["source_phone"],
                )
    return {"records": visible, "has_more": len(rows) > limit}


def set_link(cur, owner, project_id, kind, record_id, *, add):
    project = get_project(cur, owner, project_id, lock=True)
    if project["archived"]:
        raise HTTPException(409, "Restore this project to change its links")
    cur.execute(
        """SELECT 1 FROM project_record_catalog WHERE kind=%s AND record_id=%s
        AND (owner_email IS NULL OR owner_email=%s)""",
        (kind, record_id, owner),
    )
    if not cur.fetchone():
        raise HTTPException(404, "Record not found")
    if kind == "task":
        cur.execute(
            """SELECT project_id FROM todos WHERE todo_id=%s
            AND (analysis_owner IS NULL OR analysis_owner=%s) FOR UPDATE""",
            (record_id, owner),
        )
        task = cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        if add and task["project_id"] not in (None, project_id):
            raise HTTPException(409, "Task already belongs to a project")
        if (add and task["project_id"] is None) or (not add and task["project_id"] == project_id):
            cur.execute(
                "UPDATE todos SET project_id=%s,updated_at=NOW() WHERE todo_id=%s",
                (project_id if add else None, record_id),
            )
    elif add:
        column = LINK_COLUMNS[kind]
        try:
            cur.execute(
                f"""INSERT INTO project_record_links(project_id,{column})
                VALUES (%s,%s) ON CONFLICT DO NOTHING""",
                (project_id, record_id),
            )
        except ForeignKeyViolation:
            raise HTTPException(404, "Record no longer exists")
    else:
        cur.execute(
            """DELETE FROM project_record_links
            WHERE project_id=%s AND kind=%s AND record_id=%s""",
            (project_id, kind, record_id),
        )


def link_cited_sources(cur, owner, project_id, sources):
    for source in sources:
        kind = source["kind"]
        if kind == "message":
            cur.execute(
                """INSERT INTO project_record_links(project_id,conversation_id)
                SELECT %s,m.conversation_id FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
                WHERE a.user_email=%s AND m.message_id=%s AND NOT m.deleted ON CONFLICT DO NOTHING""",
                (project_id, owner, source["entity_id"]),
            )
        elif kind in {"event", "document"}:
            set_link(cur, owner, project_id, kind, source["entity_id"], add=True)


def cited_target(sources):
    """One visible event, document or messenger conversation per reviewed link."""
    targets = set()
    for source in sources:
        kind = source["kind"]
        if kind == "message":
            target = source["payload"].get("conversation_id")
            kind = "conversation"
        elif kind in {"document", "event"}:
            target = source["entity_id"]
        else:
            return None
        if not target:
            return None
        targets.add((kind, target))
    return next(iter(targets)) if len(targets) == 1 else None
