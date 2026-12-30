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


def show_work(alias):
    """Keep delegated work available as context even when its review is paused."""
    return f"""({alias}.kind<>'task' OR
        ({alias}.payload->>'assignee_kind'='user' AND
         {alias}.payload->>'work_basis' IS DISTINCT FROM 'tracked_dependency') OR
        NOT EXISTS (SELECT FROM intelligence_state config
                    WHERE config.user_email={alias}.user_email AND config.owner_tasks_only))"""

# Lock only the base row. The visible projection includes optional targets
# (Postgres rejects row locks on their nullable side). Match current status
# on the locked row too, in case another reviewer acted during the wait.
PENDING_PROPOSALS = f"""{PROPOSALS} v JOIN intelligence_proposals locked
    ON locked.proposal_id=v.proposal_id AND locked.user_email=v.user_email
    AND locked.status=v.status AND locked.status='pending'"""


# Resolve exact project endpoints before reading memberships or claim participants.
def scoped_members(project_keys):
    return f"""
    WITH project_links AS MATERIALIZED (
        SELECT p.project_id,member.subject_id,member.basis_id,member.basis_version
        FROM {project_keys} p(project_id)
        JOIN graph_node_origins project_origin
          ON project_origin.relation='intelligence_projects' AND project_origin.row_key=jsonb_build_array(p.project_id)
        CROSS JOIN LATERAL (
            SELECT e.subject_id,e.basis_id,e.basis_version FROM graph_readable_binary e
            WHERE e.object_id=project_origin.node_id AND e.predicate IN ('IN_PROJECT','WORKS_ON')
            OFFSET 0
        ) member
    )
    SELECT member.project_id,n.kind,r.row_key->>0 AS record_id,s.owner_email,n.node_id AS record_node_id,
        member.basis_id AS membership_id,member.basis_version AS membership_version
    FROM project_links member
    JOIN graph_nodes n ON n.node_id=member.subject_id JOIN graph_scopes s USING(scope_id)
    JOIN graph_node_origins r ON r.node_id=n.node_id AND r.relation=CASE n.kind
        WHEN 'task' THEN 'todos' WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents'
        WHEN 'contact' THEN 'contacts' WHEN 'thread' THEN 'conversation_threads'
        WHEN 'conversation' THEN 'messaging_conversations' WHEN 'identity' THEN 'messaging_identities' END
"""


SCOPED_MEMBERS = scoped_members("unnest(%s::text[])")

SCOPED_SOURCE_LINKS = """
    SELECT p.row_key->>0 AS project_id,s.ref
    FROM jsonb_to_recordset(%s) AS s(kind text,record_id text,ref text)
    JOIN graph_node_origins o ON o.row_key=jsonb_build_array(s.record_id)
      AND o.relation=CASE s.kind WHEN 'task' THEN 'todos' WHEN 'event' THEN 'events'
        WHEN 'document' THEN 'documents' WHEN 'contact' THEN 'contacts' WHEN 'thread' THEN 'conversation_threads'
        WHEN 'conversation' THEN 'messaging_conversations' WHEN 'identity' THEN 'messaging_identities' END
    CROSS JOIN LATERAL (
        SELECT object_id FROM graph_readable_binary
        WHERE subject_id=o.node_id AND predicate IN ('IN_PROJECT','WORKS_ON') OFFSET 0
    ) member
    JOIN graph_node_origins p ON p.node_id=member.object_id AND p.relation='intelligence_projects'
"""

SCOPED_CLAIMS = """
    SELECT c.knowledge_id
    FROM unnest(%s::text[]) p(project_id)
    JOIN graph_node_origins project_origin
      ON project_origin.relation='intelligence_projects' AND project_origin.row_key=jsonb_build_array(p.project_id)
    CROSS JOIN LATERAL (
        SELECT v.assertion_id FROM graph_participants a
        JOIN graph_assertion_versions v USING(assertion_id,version)
        WHERE a.node_id=project_origin.node_id AND NOT v.archived_snapshot AND v.replaced_at IS NULL
          AND (a.role<>'primary' OR v.qualifiers->>'subject_ref'='project:'||p.project_id)
        OFFSET 0
    ) v
    JOIN graph_claim_keys c USING(assertion_id)
"""


def enabled():
    return bool(db.GRAPH_TASK_SCHEMA)


def bind(cur, owner):
    if db.GRAPH_TASK_SCHEMA:
        db.bind_graph_owner(cur, owner or "")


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
        if add and kind in ("event", "document"):
            # The source can predate the link. Queue only its current revision.
            cur.execute(
                """INSERT INTO intelligence_work_arrivals(source_id,user_email)
                   SELECT source_id,owner_email FROM intelligence_sources
                   WHERE owner_email=%s AND kind=%s AND entity_id=%s AND NOT historical
                     AND EXISTS (SELECT FROM intelligence_work_watch
                                 WHERE user_email=%s AND subjects && ARRAY[%s::text])
                   ORDER BY source_id DESC LIMIT 1 ON CONFLICT DO NOTHING""",
                (owner, kind, record, owner, "project:" + project),
            )
    except psycopg.errors.InsufficientPrivilege as exc:
        raise HTTPException(404, "Project or record unavailable") from exc
    except psycopg.Error as exc:
        if exc.sqlstate == "P4001":
            raise HTTPException(409, "Project membership changed. Reload the project.") from exc
        raise


def memberships(cur, owner, record_ids, *, relation="todos"):
    bind(cur, owner)
    cur.execute(
        """SELECT requested.record_id,p.project_id,p.title
        FROM (SELECT DISTINCT unnest(%s::text[]) AS record_id) requested
        JOIN graph_node_origins record
          ON record.relation=%s AND record.row_key=jsonb_build_array(requested.record_id)
        CROSS JOIN LATERAL (
            SELECT e.object_id FROM graph_readable_binary e
            WHERE e.subject_id=record.node_id AND e.predicate='IN_PROJECT'
            OFFSET 0
        ) member
        JOIN graph_node_origins project
          ON project.node_id=member.object_id AND project.relation='intelligence_projects'
        JOIN intelligence_projects p ON p.project_id=project.row_key->>0
        ORDER BY lower(p.title),p.project_id""",
        (record_ids, relation),
    )
    result = {}
    for row in cur.fetchall():
        result.setdefault(row["record_id"], []).append(
            {"project_id": row["project_id"], "title": row["title"]}
        )
    return result
