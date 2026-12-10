"""Owner-scoped project memberships and their record catalog."""

from typing import Literal

from fastapi import HTTPException
from psycopg.errors import ForeignKeyViolation
from psycopg.types.json import Jsonb

import db
import graph_associations as graph_assoc
import graph_projects
import graph_task_link_reads as task_links
from messaging_links import source_link

ProjectStatus = Literal["planned", "ongoing", "done", "cancelled"]
RecordKind = Literal["event", "document", "thread", "conversation", "task", "contact"]
LINK_COLUMNS = {
    "event": "event_id",
    "document": "document_id",
    "thread": "thread_id",
    "conversation": "conversation_id",
}


# Parameters for these entity-filter subqueries are the signed-in owner and selected project IDs.
_SELECTED_MEMBERS = graph_projects.scoped_members(
    "(SELECT project_id FROM intelligence_projects WHERE user_email=%s AND project_id=ANY(%s))"
) if graph_projects.enabled() else f"""
    SELECT m.kind, m.record_id FROM {graph_projects.MEMBERS} m
    JOIN intelligence_projects p USING (project_id)
    WHERE p.user_email = %s AND p.project_id = ANY(%s)
"""
PROJECT_EVENT_IDS = f"SELECT record_id FROM ({_SELECTED_MEMBERS}) m WHERE kind = 'event'"
PROJECT_DOCUMENT_IDS = f"SELECT record_id FROM ({_SELECTED_MEMBERS}) m WHERE kind = 'document'"
PROJECT_CONTACT_IDS = f"""
    WITH members AS ({_SELECTED_MEMBERS})
    SELECT record_id FROM members WHERE kind='contact'
    UNION ALL SELECT contact_id FROM {graph_assoc.EVENT_CONTACTS} WHERE event_id IN (SELECT record_id FROM members WHERE kind='event')
    UNION ALL SELECT contact_id FROM {graph_assoc.DOCUMENT_CONTACTS} WHERE document_id IN (SELECT record_id FROM members WHERE kind='document')
    UNION ALL SELECT contact_id FROM {task_links.CONTACTS} WHERE todo_id IN (SELECT record_id FROM members WHERE kind='task')
    UNION ALL SELECT assignee_ref FROM {graph_projects.TASKS} WHERE assignee_kind='contact'
        AND todo_id IN (SELECT record_id FROM members WHERE kind='task')
"""
PROJECT_PLACE_IDS = f"""
    WITH members AS ({_SELECTED_MEMBERS})
    SELECT place_id FROM {graph_assoc.EVENTS} WHERE id IN (SELECT record_id FROM members WHERE kind='event')
    UNION ALL SELECT place_id FROM {task_links.PLACES} WHERE todo_id IN (SELECT record_id FROM members WHERE kind='task')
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


def create_project(cur, owner, ident, title, description, goal, status, evidence=()):
    values = (ident, owner, title, description, goal, status)
    if graph_projects.enabled():
        graph_projects.bind(cur, owner)
        cur.execute("""INSERT INTO intelligence_projects(project_id,user_email,title,description,goal,status)
            VALUES(%s,%s,%s,%s,%s,%s)""", values)
        if evidence:
            cur.execute("SELECT graph_cite_project_creation(%s,%s)", (ident, Jsonb(list(evidence))))
    else:
        cur.execute("""INSERT INTO intelligence_projects(project_id,user_email,title,description,goal,status,evidence)
            VALUES(%s,%s,%s,%s,%s,%s,%s)""", (*values, Jsonb(list(evidence))))


def get_project(cur, owner, project_id, *, lock=False):
    graph_projects.bind(cur, owner)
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


def legacy_memory_projects(cur, owner, query, *, thread, status, archived, date_scope, oldest, limit, offset):
    """Read project search results before the graph cutover."""
    cur.execute(
        f"""WITH search AS (SELECT plainto_tsquery('simple', %(query)s) AS words)
        SELECT 'project' AS kind,project_id AS id,project_id,title,left(goal,500) AS goal,
               left(coalesce(nullif(description,''),goal),500) AS snippet,status,archived,created_at
        FROM intelligence_projects p,search
        WHERE p.user_email=%(owner)s AND (%(archived)s::boolean IS NULL OR archived=%(archived)s)
          AND (%(status)s::text IS NULL OR p.status=%(status)s)
          AND (%(start)s::timestamptz IS NULL OR p.created_at >= %(start)s)
          AND (%(end)s::timestamptz IS NULL OR p.created_at <= %(end)s)
          AND (%(thread)s::text IS NULL OR EXISTS (SELECT FROM {graph_projects.LINKS} l
                JOIN conversation_threads t ON t.id=l.thread_id
                WHERE l.project_id=p.project_id AND t.user_email=p.user_email AND t.id=%(thread)s))
          AND (%(query)s='' OR strpos(lower(title),lower(%(query)s))>0 OR search_text @@ words)
        ORDER BY (lower(title)=lower(%(query)s)) DESC,ts_rank(search_text,words) DESC,
                 archived,CASE WHEN %(oldest)s THEN created_at END ASC,created_at DESC,project_id
        LIMIT %(limit)s OFFSET %(offset)s""",
        {"owner": owner, "query": query, "thread": thread, "status": status, "archived": archived,
         "start": date_scope.get("start"), "end": date_scope.get("end"), "oldest": oldest,
         "limit": limit + 1, "offset": offset},
    )
    return [{**row, "created_at": row["created_at"].isoformat()} for row in cur.fetchall()]


def records(cur, owner, project_id, *, candidates=False, kind=None, query="", offset=0, limit=50):
    graph_projects.bind(cur, owner)
    filters = ["(r.owner_email IS NULL OR r.owner_email=%s)"]
    params: list[str | list[str]] = [[project_id] if db.GRAPH_TASK_SCHEMA else project_id, owner]
    members = graph_projects.MEMBERS
    prefix = ""
    if db.GRAPH_TASK_SCHEMA:
        prefix = f"WITH members AS MATERIALIZED ({graph_projects.SCOPED_MEMBERS})"
        members = "members"
        member_filter = ""
    else:
        member_filter = "AND m.project_id=%s"
    if db.GRAPH_TASK_SCHEMA and not candidates:
        # Resolve the selected project's memberships before reading record metadata.
        source = f"""members m CROSS JOIN LATERAL (
            SELECT kind,record_id,title,record_date,provider,owner_email
            FROM {graph_projects.RECORDS}
            WHERE kind=m.kind AND record_id=m.record_id OFFSET 0
        ) r"""
    else:
        source = f"""{graph_projects.RECORDS} r
            LEFT JOIN {members} m ON m.kind=r.kind AND m.record_id=r.record_id {member_filter}"""
    if candidates:
        filters.append("m.project_id IS NULL")
        # Moving a task requires explicitly unlinking its existing primary project.
        if not db.GRAPH_TASK_SCHEMA:
            filters.append("""(r.kind <> 'task' OR NOT EXISTS (SELECT 1 FROM todos t
            WHERE t.todo_id=r.record_id AND t.project_id IS NOT NULL))""")
    elif not db.GRAPH_TASK_SCHEMA:
        filters.append("m.project_id IS NOT NULL")
    if kind:
        filters.append("r.kind=%s")
        params.append(kind)
    if query:
        filters.append("strpos(lower(r.title), lower(%s)) > 0")
        params.append(query)
    tokens = ",m.membership_id,m.membership_version" if db.GRAPH_TASK_SCHEMA else ""
    cur.execute(
        f"""{prefix}
        SELECT r.kind,r.record_id,r.title,r.record_date,r.provider{tokens} FROM {source}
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


def set_link(cur, owner, project_id, kind, record_id, *, add, expected_id=None, expected_version=None, operation_id=None):
    project = get_project(cur, owner, project_id, lock=True)
    if project["archived"]:
        raise HTTPException(409, "Restore this project to change its links")
    if db.GRAPH_TASK_SCHEMA:
        return graph_projects.change(cur,owner,project_id,kind,record_id,add,expected_id,expected_version,operation_id)
    if kind=="contact":
        raise HTTPException(422,"Project contributors require graph membership")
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
            if db.GRAPH_TASK_SCHEMA:
                graph_projects.bind(cur,owner)
                cur.execute("SELECT conversation_id FROM graph_reader_messages WHERE message_id=%s",(source["entity_id"],))
                row=cur.fetchone()
                if row:
                    set_link(cur,owner,project_id,"conversation",row["conversation_id"],add=True)
                continue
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
