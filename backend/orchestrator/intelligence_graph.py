"""Follow visible project memberships and recover original, citable source revisions."""

from psycopg.types.json import Jsonb

import db
import graph_associations as graph_assoc
import graph_knowledge
import graph_projects
import graph_tasks
import messenger_reads
from db import CHAT_MESSAGES
from evidence_provenance import is_app_generated
from observability import learning_activity

TASK_FIELDS = """t.todo_id,t.description,t.status,t.due_date,t.created_at,
    t.updated_at,t.analysis_owner,t.intelligence_manual_at"""


def task_assignments(cur, owner, rows):
    visible = graph_tasks.assignment_reads(cur, owner, [row["todo_id"] for row in rows])
    return [
        {**row, "assignee_kind": visible[row["todo_id"]]["assignee_kind"],
         "assignee_ref": visible[row["todo_id"]]["assignee_ref"]}
        for row in rows if row["todo_id"] in visible
    ]


def project_context(cur, owner, projects, query):
    graph_projects.bind(cur, owner)
    ids = [p["project_id"] for p in projects[:4]]
    if not ids:
        return [], [], []
    if graph_projects.enabled():
        members = graph_projects.SCOPED_MEMBERS
        tasks_from = f"""
            (SELECT DISTINCT m.record_id FROM ({members}) m WHERE m.kind='task') linked
            JOIN todos t ON t.todo_id=linked.record_id
        """
        task_fields = TASK_FIELDS
        facts_from = f"""
            (SELECT DISTINCT knowledge_id FROM ({graph_projects.SCOPED_CLAIMS}) claims) linked
            CROSS JOIN LATERAL (
                SELECT * FROM {graph_knowledge.ITEMS} WHERE knowledge_id=linked.knowledge_id OFFSET 0
            ) k
        """
        facts_filter = ""
        facts_args = (ids, owner)
        records_from = f"""
            ({members}) m CROSS JOIN LATERAL (
                SELECT title,record_date FROM {graph_projects.RECORDS}
                WHERE kind=m.kind AND record_id=m.record_id AND (owner_email IS NULL OR owner_email=%s)
                OFFSET 0
            ) r
        """
    else:
        members = f"SELECT * FROM {graph_projects.MEMBERS} WHERE project_id=ANY(%s)"
        tasks_from = f"""
            {graph_projects.TASKS} t JOIN (
                SELECT DISTINCT m.record_id FROM ({members}) m WHERE m.kind='task'
            ) linked ON linked.record_id=t.todo_id
        """
        task_fields = "t.*"
        facts_from = f"{graph_knowledge.ITEMS} k"
        facts_filter = f"""AND EXISTS (SELECT FROM {graph_knowledge.SUBJECTS} s
            WHERE s.knowledge_id=k.knowledge_id AND s.subject_ref=ANY(%s))"""
        facts_args = (owner, ["project:" + p for p in ids])
        records_from = f"""({members}) m JOIN {graph_projects.RECORDS} r USING(kind,record_id)
            WHERE (r.owner_email IS NULL OR r.owner_email=%s)"""
    learning_activity.execute(
        cur, "context_linked_project_tasks",
        f"""SELECT {task_fields}, TRUE AS graph_link FROM {tasks_from}
        WHERE (analysis_owner IS NULL OR analysis_owner=%s)
        ORDER BY (status='pending') DESC,updated_at DESC,todo_id LIMIT 20""",
        (ids, owner),
    )
    tasks = cur.fetchall()
    if graph_projects.enabled():
        tasks = task_assignments(cur, owner, tasks)
    learning_activity.execute(
        cur, "context_linked_project_claims",
        f"""SELECT k.*,TRUE AS graph_link FROM {facts_from}
        WHERE k.user_email=%s AND k.deleted_at IS NULL {facts_filter}
        ORDER BY updated_at DESC,knowledge_id LIMIT 12""",
        facts_args,
    )
    facts = cur.fetchall()
    learning_activity.execute(
        cur, "context_linked_project_records",
        messenger_reads.query(cur,owner,f"""WITH members AS (
            SELECT m.kind,m.record_id,m.project_id,r.record_date
            FROM {records_from}
            {"WHERE" if graph_projects.enabled() else "AND"} m.kind<>'task'
            ORDER BY (to_tsvector('simple',r.title) @@ to_tsquery('simple',%s)) DESC,
                r.record_date DESC NULLS LAST,m.record_id LIMIT 24
        ), records AS (
            SELECT kind,record_id AS id,project_id FROM members WHERE kind IN ('event','document')
            UNION ALL SELECT 'message',msg.message_id,m.project_id FROM members m
            CROSS JOIN LATERAL (SELECT message_id FROM @messages
                WHERE conversation_id=m.record_id AND NOT deleted AND sent_at<=now()
                ORDER BY sent_at DESC,message_id LIMIT 3) msg WHERE m.kind='conversation'
            UNION ALL SELECT 'chat',msg.message_id::text,m.project_id FROM members m
            CROSS JOIN LATERAL (SELECT message_id FROM {CHAT_MESSAGES}
                WHERE thread_id=m.record_id AND role='user' AND created_at<=now()
                ORDER BY created_at DESC,message_id LIMIT 3) msg WHERE m.kind='thread'
        ) SELECT * FROM records"""),
        (ids, owner, query),
    )
    return tasks, facts, cur.fetchall()


def document_excerpt_offset(body, query):
    start = 0
    if len(body) > 1200:
        tokens = [word for word in query.split(" | ") if len(word) >= 4]
        # Bound scanning for long documents. Always include the closing pages.
        offsets = list(range(0, min(len(body), 64000), 1000))
        if len(body) > 64000:
            offsets.extend(range(max(64000, (len(body) // 1000 - 63) * 1000), len(body), 1000))

        def score(offset):
            excerpt = body[offset : offset + 1200].casefold()
            return sum(word in excerpt for word in tokens)

        start = max(offsets, key=score)
    return start


def original_sources(cur, owner, records, current, *, query, chunk_size, limit=20):
    if not records:
        return []
    learning_activity.execute(
        cur, "context_original_sources",
        """SELECT s.*,r.project_id FROM ROWS FROM (
            jsonb_to_recordset(%s) AS (kind text,id text,project_id text)
        ) WITH ORDINALITY AS r(kind,id,project_id,rank)
        CROSS JOIN LATERAL (SELECT * FROM intelligence_sources
            WHERE kind=r.kind AND entity_id=r.id AND (owner_email IS NULL OR owner_email=%s)
            ORDER BY source_id DESC LIMIT 1) s
        ORDER BY r.rank""",
        (Jsonb(records), owner),
    )
    result = []
    seen = set()
    for row in cur.fetchall():
        p = row["payload"]
        if (
            row["source_id"] in seen
            or p.get("deleted")
            or p.get("excluded")
            or is_app_generated(row)
        ):
            continue
        if not current(cur, row, owner) or not (body := p.get("text", "").strip()):
            continue
        seen.add(row["source_id"])
        # Find the best matching source part, retaining the real archive part number.
        # Slice the original text so quotes remain inspectable at their saved offset.
        body = p["text"]
        start = document_excerpt_offset(body, query) if row["kind"] == "document" else 0
        part = start // chunk_size
        result.append(
            {
                **row,
                "ref": f"{row['source_id']}:{part}",
                "part": part,
                "text": body[start : start + 1200],
                "actionable": False,
                "supporting": True,
            }
        )
        if len(result) >= limit:
            break
    return result


def expand(
    cur,
    owner,
    batch,
    query,
    projects,
    tasks,
    knowledge,
    people,
    lookback,
    related,
    current,
    chunk_size,
):
    identities = {r["payload"].get("identity_id") for r in batch}
    conversations = [
        r["payload"]["conversation_id"] for r in batch if r["payload"].get("conversation_id")
    ]
    project_tasks, facts, records = project_context(cur, owner, projects, query)
    tasks = list({t["todo_id"]: t for t in tasks + project_tasks}.values())
    knowledge = list({k["knowledge_id"]: k for k in knowledge + facts}.values())
    # Recover accepted tasks via their original conversation, including terse replies.
    if conversations:
        if db.GRAPH_TASK_SCHEMA:
            learning_activity.execute(
                cur, "context_graph_accepted_tasks",
                f"""WITH picked AS MATERIALIZED (
                    SELECT DISTINCT ON (t.todo_id) {TASK_FIELDS},a.action_id,TRUE AS graph_link
                    FROM graph_task_actions a JOIN graph_nodes action ON action.node_id=a.action_id
                    JOIN graph_scopes author ON author.scope_id=action.scope_id
                    JOIN graph_structure e ON e.basis_id=a.action_id AND e.predicate='ACTION_ON'
                    JOIN graph_node_origins o ON o.node_id=e.object_id AND o.relation='todos'
                    JOIN todos t ON t.todo_id=o.row_key->>0
                    JOIN graph_nodes task ON task.node_id=o.node_id
                    JOIN graph_scopes audience ON audience.scope_id=task.scope_id
                    WHERE author.owner_email=%s AND t.status='pending'
                      AND (t.analysis_owner IS NULL OR t.analysis_owner=%s)
                      AND (audience.owner_email IS NULL OR audience.owner_email=%s)
                      AND EXISTS (
                          SELECT FROM graph_record_citations c
                          JOIN intelligence_sources s ON s.source_id=(c.passage->>'source_id')::bigint
                          WHERE c.record_id=a.action_id AND c.path='evidence.source_id'
                            AND s.owner_email=%s AND s.payload->>'conversation_id'=ANY(%s)
                      )
                      AND graph_can_read_nodes(ARRAY[a.action_id])
                    ORDER BY t.todo_id,a.recorded_at ASC LIMIT 16
                )
                SELECT p.todo_id,p.description,p.status,p.due_date,p.created_at,p.updated_at,p.analysis_owner,
                    p.intelligence_manual_at,p.graph_link,
                    (SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
                     WHERE c.record_id=p.action_id AND c.path='evidence.source_id') AS request_evidence
                FROM picked p ORDER BY p.todo_id""",
                (owner, owner, owner, owner, conversations),
            )
            accepted = task_assignments(cur, owner, cur.fetchall())
        else:
            learning_activity.execute(
                cur, "context_accepted_tasks",
                f"""SELECT DISTINCT ON (t.todo_id) t.*, TRUE AS graph_link, e.evidence AS request_evidence
                FROM {graph_projects.TASK_EVIDENCE} e JOIN {graph_projects.TASKS} t USING(todo_id)
                WHERE e.user_email=%s AND t.status='pending' AND (t.analysis_owner IS NULL OR t.analysis_owner=%s)
                AND EXISTS (SELECT FROM {graph_projects.RECORDS} r
                    WHERE r.kind='task' AND r.record_id=t.todo_id AND (r.owner_email IS NULL OR r.owner_email=%s))
                AND EXISTS (SELECT FROM jsonb_array_elements(e.evidence) x
                    JOIN intelligence_sources s ON s.source_id=(x->>'source_id')::bigint
                    WHERE s.owner_email=%s AND s.payload->>'conversation_id'=ANY(%s))
                ORDER BY t.todo_id,e.recorded_at ASC LIMIT 16""",
                (owner, owner, owner, owner, conversations),
            )
            accepted = cur.fetchall()
        tasks = list({t["todo_id"]: t for t in tasks + accepted}.values())
    if db.GRAPH_TASK_SCHEMA:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)",(owner,))
        links_query = """SELECT message_id,message_id AS external_id,resolved_reply AS reply_id,
            resolved_parent AS thread_parent_id,conversation_id FROM graph_context_messages """
    else:
        links_query = "SELECT message_id,external_id,reply_id,conversation_id FROM messaging_messages "
    learning_activity.execute(cur, "context_message_links", links_query + "WHERE message_id=ANY(%s) AND account_id IN (SELECT account_id FROM messaging_accounts WHERE user_email=%s)",
        ([r["entity_id"] for r in batch if r["kind"] == "message"], owner))
    message_links = cur.fetchall()
    # Follow confirmed people from the actual source, never every member of a group.
    anchors = {r["payload"].get("contact_id") for r in batch}
    anchors.update(cid for r in batch for cid in r["payload"].get("confirmed_contact_ids", []))
    anchors.update(
        p["contact_id"] for p in people if p["identity_id"] in identities or p.get("mention_tokens")
    )
    anchors.discard(None)
    if anchors:
        learning_activity.execute(
            cur, "context_contact_records",
            f"""SELECT kind,id FROM (
            SELECT 'document' AS kind,d.document_id AS id,d.document_date AS stamp
            FROM {graph_assoc.DOCUMENT_CONTACTS} dc JOIN documents d USING(document_id) WHERE dc.contact_id=ANY(%s)
            UNION SELECT 'event',e.id,e.start_date FROM {graph_assoc.EVENT_CONTACTS} ec JOIN events e ON e.id=ec.event_id
            WHERE ec.contact_id=ANY(%s) AND NOT e.is_cancelled) matched
            ORDER BY stamp DESC NULLS LAST,id LIMIT 8""",
            (list(anchors), list(anchors)),
        )
        records.extend(cur.fetchall())
        records.extend({"kind": "contact_note", "id": cid} for cid in sorted(anchors))
    # A learned assertion can point back to original evidence, including manual contact notes.
    records.extend(
        {"kind": e["kind"], "id": e["entity_id"]}
        for k in knowledge[:6]
        if not k.get("deleted_at")
        for e in k.get("evidence", [])[:2]
        if e.get("kind") and e.get("entity_id")
    )
    priority = [{"kind": "message", "id": m["message_id"]} for m in lookback[:6]]
    records = priority + records + [{"kind": r["kind"], "id": r["id"]} for r in related]
    records += [{"kind": "message", "id": m["message_id"]} for m in lookback[6:18]]
    graph_sources = original_sources(
        cur, owner, records, current, query=query, chunk_size=chunk_size
    )
    # Present document excerpts from eligible sources only (including the legacy origin check).
    visible_records = {
        (r["kind"], r["entity_id"]): {
            "id": r["entity_id"],
            "kind": r["kind"],
            "title": r["payload"].get("title"),
            "record_date": r["payload"].get("sent_at"),
            "text": r["text"],
            "graph_link": bool(r.get("project_id")),
        }
        for r in graph_sources
        if r["kind"] in {"event", "document"}
    }
    for row in related:
        if row["kind"] == "event":
            visible_records.setdefault(("event", row["id"]), row)
    related = list(visible_records.values())
    return tasks, knowledge, related, graph_sources, message_links
