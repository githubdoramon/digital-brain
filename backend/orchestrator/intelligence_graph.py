"""Follow visible project memberships and recover original, citable source revisions."""

from psycopg.types.json import Jsonb

import db
import graph_associations as graph_assoc
import graph_knowledge
import graph_projects
import graph_tasks
import work_resolution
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


def related_proposals(cur, owner, query, conversations):
    # Search native text and the parts that the graph adds to the visible payload.
    # Candidate keys are internal. Only the authenticated projection can supply
    # a result, and its visible payload must still match before applying LIMIT.
    learning_activity.execute(
        cur, "context_proposals",
        """WITH owned AS (
               SELECT p.proposal_id,p.kind,p.status,o.node_id
               FROM intelligence_proposals p JOIN graph_node_origins o
                 ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
               WHERE p.user_email=%(owner)s
           ), refs AS MATERIALIZED (
               SELECT p.proposal_id,r.target_id,r.requested_kind FROM owned p CROSS JOIN LATERAL (
                   SELECT target_id,requested_kind FROM graph_embedded_references WHERE holder_id=p.node_id OFFSET 0
               ) r
           ), targets AS MATERIALIZED (
               SELECT DISTINCT target_id,requested_kind FROM refs
           ), matching_targets AS MATERIALIZED (
               SELECT t.* FROM targets t WHERE EXISTS (
                   SELECT FROM graph_node_origins o WHERE o.node_id=t.target_id
                   AND to_tsvector('simple',o.row_key::text) @@ to_tsquery('simple',%(query)s))
                  OR (t.requested_kind='subject' AND (EXISTS (
                      SELECT FROM graph_nodes n WHERE n.node_id=t.target_id AND
                          to_tsvector('simple',CASE n.kind WHEN 'principal' THEN 'self' ELSE n.kind END)
                              @@ to_tsquery('simple',%(query)s))
                      OR EXISTS (SELECT FROM graph_subject_aliases a JOIN graph_scopes s USING(scope_id)
                          WHERE a.node_id=t.target_id AND s.owner_email=%(owner)s
                          AND to_tsvector('simple',a.entity_ref) @@ to_tsquery('simple',%(query)s))))
           ), pending_sources AS MATERIALIZED (
               -- Resolve the small pending set to exact source keys before
               -- reading any message JSON. Many proposals share a citation.
               SELECT DISTINCT p.proposal_id,(c.passage->>'source_id')::bigint AS source_id
               FROM owned p CROSS JOIN LATERAL (
                  SELECT decision_node FROM graph_proposal_decisions
                  WHERE proposal_node=p.node_id AND role='evidence' AND replaced_at IS NULL OFFSET 0
               ) d JOIN graph_record_citations c ON c.record_id=d.decision_node
               WHERE p.kind IN ('task','project') AND p.status='pending'
           ), linked_sources AS MATERIALIZED (
               SELECT k.source_id FROM (SELECT DISTINCT source_id FROM pending_sources) k
               CROSS JOIN LATERAL (
                   SELECT owner_email,payload FROM intelligence_sources WHERE source_id=k.source_id OFFSET 0
               ) s WHERE s.owner_email=%(owner)s AND s.payload->>'conversation_id'=ANY(%(conversations)s)
           ), matches AS (
               SELECT proposal_id,false AS linked FROM intelligence_proposals
               WHERE user_email=%(owner)s AND payload_words @@ to_tsquery('simple',%(query)s)
               UNION ALL
               SELECT r.proposal_id,false FROM refs r JOIN matching_targets t USING(target_id,requested_kind)
               UNION ALL
               SELECT p.proposal_id,false FROM owned p JOIN graph_proposal_birthday_snapshot b ON b.proposal_id=p.node_id
               JOIN graph_node_origins contact ON contact.node_id=b.contact_id AND contact.relation='contacts'
               WHERE to_tsvector('simple',jsonb_build_object(contact.row_key->>0,b.birthday)::text)
                   @@ to_tsquery('simple',%(query)s)
               UNION ALL
               -- Anchor the decision before testing its citations. Otherwise
               -- PostgreSQL can run the passage search once per proposal pair.
               SELECT p.proposal_id,false FROM owned p CROSS JOIN LATERAL (
                   SELECT decision_node FROM graph_proposal_decisions
                   WHERE proposal_node=p.node_id AND role='review' AND replaced_at IS NULL OFFSET 0
               ) d
               WHERE (
                   to_tsvector('simple','review_evidence') @@ to_tsquery('simple',%(query)s)
                   OR EXISTS (SELECT FROM graph_record_citations c WHERE c.record_id=d.decision_node
                       AND to_tsvector('simple',c.passage::text) @@ to_tsquery('simple',%(query)s)))
               UNION ALL
               SELECT p.proposal_id,true FROM pending_sources p JOIN linked_sources USING(source_id)
           ), candidates AS MATERIALIZED (
               SELECT p.proposal_id,p.created_at,bool_or(m.linked) AS linked FROM matches m
               JOIN intelligence_proposals p USING(proposal_id)
               GROUP BY p.proposal_id ORDER BY p.created_at DESC,p.proposal_id OFFSET 0
           ), first_page AS MATERIALIZED (
               SELECT * FROM candidates ORDER BY created_at DESC,proposal_id LIMIT 60
           ), projected AS MATERIALIZED (
               SELECT * FROM graph_review_proposals(ARRAY(SELECT proposal_id FROM first_page))
           ), visible AS MATERIALIZED (
               SELECT p.* FROM projected p JOIN first_page k USING(proposal_id)
               WHERE k.linked OR to_tsvector('simple',p.payload::text) @@ to_tsquery('simple',%(query)s)
           )
           SELECT * FROM visible
           UNION ALL (
               SELECT p.* FROM (
                   SELECT * FROM candidates ORDER BY created_at DESC,proposal_id OFFSET 60
               ) k CROSS JOIN LATERAL (
                   SELECT * FROM graph_proposals p WHERE p.proposal_id=k.proposal_id AND
                       (k.linked OR to_tsvector('simple',p.payload::text) @@ to_tsquery('simple',%(query)s))
                   OFFSET 0
               ) p ORDER BY k.created_at DESC,k.proposal_id LIMIT (SELECT 60-count(*) FROM visible)
           ) ORDER BY created_at DESC,proposal_id""",
        {"owner": owner, "query": query, "conversations": conversations},
    )
    return [dict(row) for row in cur.fetchall()]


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
        # Sort cheap keys first, then consume the first twelve readable
        # projections. Hidden or superseded claims never use a result slot.
        facts_from = f"""
            (SELECT r.knowledge_id,r.updated_at
             FROM (SELECT DISTINCT knowledge_id FROM ({graph_projects.SCOPED_CLAIMS}) claims) linked
             JOIN graph_claim_rows r USING(knowledge_id)
             WHERE r.user_email=%s AND r.deleted_at IS NULL
             ORDER BY r.updated_at DESC,r.knowledge_id OFFSET 0) ranked
            CROSS JOIN LATERAL (
                SELECT * FROM {graph_knowledge.ITEMS} WHERE knowledge_id=ranked.knowledge_id OFFSET 0
            ) k
        """
        facts_filter = ""
        facts_order = "ranked.updated_at DESC,ranked.knowledge_id"
        facts_args = (ids, owner, owner)
        # Memberships resolve the readable graph endpoints first. Look up
        # metadata by those native keys before ranking the project records.
        record_scope = f"""WITH scoped_members AS MATERIALIZED (
            SELECT kind,record_id,project_id FROM ({members}) m
            WHERE (m.owner_email IS NULL OR m.owner_email=%s) AND m.kind<>'task'
        )"""
        records_from = """
            scoped_members m CROSS JOIN LATERAL (
                SELECT coalesce(nullif(title,''),'Untitled event') AS title, start_date AS record_date
                FROM events WHERE m.kind='event' AND id=m.record_id
                UNION ALL
                SELECT title,coalesce(document_date,created_at)
                FROM documents WHERE m.kind='document' AND document_id=m.record_id
                UNION ALL
                SELECT coalesce(nullif(title,''),'Untitled chat'),updated_at
                FROM conversation_threads WHERE m.kind='thread' AND id=m.record_id
                UNION ALL
                SELECT coalesce(nullif(title,''),external_id),NULL
                FROM messaging_conversations WHERE m.kind='conversation' AND conversation_id=m.record_id
                UNION ALL
                SELECT display_name,NULL
                FROM contacts WHERE m.kind='contact' AND contact_id=m.record_id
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
        facts_order = "k.updated_at DESC,k.knowledge_id"
        facts_args = (owner, ["project:" + p for p in ids])
        record_scope = ""
        records_from = f"""({members}) m JOIN {graph_projects.RECORDS} r USING(kind,record_id)
            WHERE (r.owner_email IS NULL OR r.owner_email=%s) AND m.kind<>'task'"""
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
        ORDER BY {facts_order} LIMIT 12""",
        facts_args,
    )
    facts = cur.fetchall()
    learning_activity.execute(
        cur, "context_linked_project_records",
        f"""{record_scope} SELECT m.kind,m.record_id,m.project_id
        FROM {records_from}
        ORDER BY (to_tsvector('simple',r.title) @@ to_tsquery('simple',%s)) DESC,
            r.record_date DESC NULLS LAST,m.record_id LIMIT 24""",
        (ids, owner, query),
    )
    members = cur.fetchall()
    records = [
        {"kind": m["kind"], "id": m["record_id"], "project_id": m["project_id"]}
        for m in members if m["kind"] in {"event", "document"}
    ]
    conversations = [m for m in members if m["kind"] == "conversation"]
    if conversations:
        ordered = """SELECT message_id,sent_at FROM messaging_messages
            WHERE conversation_id=member.record_id AND NOT deleted AND sent_at<=now()
            ORDER BY sent_at DESC,message_id"""
        page = f"{ordered} LIMIT 3"
        if graph_projects.enabled():
            page = f"""SELECT c.message_id FROM ({ordered} OFFSET 0) c
                CROSS JOIN LATERAL (
                    SELECT FROM messaging_current_messages m WHERE m.message_id=c.message_id
                    AND NOT m.provisional_sender AND graph_read_origin(
                        'message','messaging_messages',jsonb_build_array(m.message_id)) IS NOT NULL OFFSET 0
                ) visible ORDER BY c.sent_at DESC,c.message_id LIMIT 3"""
        learning_activity.execute(
            cur, "context_linked_project_messages",
            f"""SELECT 'message' AS kind,msg.message_id AS id,member.project_id
                FROM jsonb_to_recordset(%s) AS member(record_id text,project_id text)
                CROSS JOIN LATERAL ({page}) msg""",
            (Jsonb(conversations),),
        )
        records.extend(cur.fetchall())
    threads = [m for m in members if m["kind"] == "thread"]
    if threads:
        learning_activity.execute(
            cur, "context_linked_project_chat",
            f"""SELECT 'chat' AS kind,msg.message_id::text AS id,member.project_id
            FROM jsonb_to_recordset(%s) AS member(record_id text,project_id text)
            CROSS JOIN LATERAL (
                SELECT m.message_id FROM {CHAT_MESSAGES} m
                WHERE m.thread_id=member.record_id AND m.role='user' AND m.created_at<=now()
                ORDER BY m.created_at DESC,m.message_id LIMIT 3
            ) msg""",
            (Jsonb(threads),),
        )
        records.extend(cur.fetchall())
    return tasks, facts, records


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
        """SELECT s.*,r.project_id,r.expected_source FROM ROWS FROM (
            jsonb_to_recordset(%s) AS (kind text,id text,project_id text,expected_source bigint)
        ) WITH ORDINALITY AS r(kind,id,project_id,expected_source,rank)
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
            (row.get("expected_source") and row["expected_source"] != row["source_id"])
            or row["source_id"] in seen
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
                f"""WITH cited AS MATERIALIZED (
                    SELECT DISTINCT a.action_id,(c.passage->>'source_id')::bigint AS source_id
                    FROM graph_task_actions a JOIN graph_nodes n ON n.node_id=a.action_id
                    JOIN graph_scopes scope ON scope.scope_id=n.scope_id
                    JOIN graph_record_citations c ON c.record_id=a.action_id AND c.path='evidence.source_id'
                    WHERE scope.owner_email=%s
                ), related AS MATERIALIZED (
                    SELECT DISTINCT c.action_id FROM cited c CROSS JOIN LATERAL (
                        SELECT payload FROM intelligence_sources
                        WHERE source_id=c.source_id AND owner_email=%s OFFSET 0
                    ) s WHERE s.payload->>'conversation_id'=ANY(%s)
                ), picked AS MATERIALIZED (
                    SELECT DISTINCT ON (t.todo_id) {TASK_FIELDS},a.action_id,TRUE AS graph_link
                    FROM related JOIN graph_task_actions a USING(action_id)
                    JOIN graph_structure e ON e.basis_id=a.action_id AND e.predicate='ACTION_ON'
                    JOIN graph_node_origins o ON o.node_id=e.object_id AND o.relation='todos'
                    JOIN todos t ON t.todo_id=o.row_key->>0
                    JOIN graph_nodes task ON task.node_id=o.node_id
                    JOIN graph_scopes audience ON audience.scope_id=task.scope_id
                    WHERE t.status='pending'
                      AND (t.analysis_owner IS NULL OR t.analysis_owner=%s)
                      AND (audience.owner_email IS NULL OR audience.owner_email=%s)
                      AND graph_can_read_nodes(ARRAY[a.action_id])
                    ORDER BY t.todo_id,a.recorded_at ASC LIMIT 16
                )
                SELECT p.todo_id,p.description,p.status,p.due_date,p.created_at,p.updated_at,p.analysis_owner,
                    p.intelligence_manual_at,p.graph_link,
                    (SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
                     WHERE c.record_id=p.action_id AND c.path='evidence.source_id') AS request_evidence
                FROM picked p ORDER BY p.todo_id""",
                (owner, owner, conversations, owner, owner),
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
        if db.GRAPH_TASK_SCHEMA:
            contact_records = """
                WITH linked AS MATERIALIZED (
                    SELECT e.subject_id,e.predicate,array_agg(e.assertion_id) AS links
                    FROM unnest(%s::text[]) contact(id)
                    JOIN graph_node_origins o ON o.relation='contacts' AND o.row_key=jsonb_build_array(contact.id)
                    CROSS JOIN LATERAL (
                        SELECT assertion_id,subject_id,predicate FROM graph_binary_heads
                        WHERE object_id=o.node_id AND predicate IN ('DOCUMENT_CONTACT','EVENT_CONTACT') OFFSET 0
                    ) e GROUP BY e.subject_id,e.predicate
                ), candidates AS (
                    SELECT 'document' AS kind,d.document_id AS id,d.document_date AS stamp,l.links
                    FROM linked l JOIN graph_node_origins o ON o.node_id=l.subject_id AND o.relation='documents'
                    JOIN documents d ON d.document_id=o.row_key->>0 WHERE l.predicate='DOCUMENT_CONTACT'
                    UNION ALL SELECT 'event',e.id,e.start_date,l.links
                    FROM linked l JOIN graph_node_origins o ON o.node_id=l.subject_id AND o.relation='events'
                    JOIN events e ON e.id=o.row_key->>0 WHERE l.predicate='EVENT_CONTACT' AND NOT e.is_cancelled
                )
                SELECT ranked.kind,ranked.id,ranked.stamp FROM (
                    SELECT * FROM candidates ORDER BY stamp DESC NULLS LAST,id OFFSET 0
                ) ranked CROSS JOIN LATERAL (
                    SELECT 1 FROM unnest(ranked.links) link(aid)
                    CROSS JOIN LATERAL (
                        SELECT assertion_id FROM graph_readable_binary
                        WHERE assertion_id=link.aid OFFSET 0
                    ) b LIMIT 1
                ) visible
                ORDER BY ranked.stamp DESC NULLS LAST,ranked.id LIMIT 8
            """
            params = (list(anchors),)
        else:
            contact_records = f"""
                SELECT 'document' AS kind,d.document_id AS id,d.document_date AS stamp
                FROM {graph_assoc.DOCUMENT_CONTACTS} dc JOIN documents d USING(document_id) WHERE dc.contact_id=ANY(%s)
                UNION SELECT 'event',e.id,e.start_date FROM {graph_assoc.EVENT_CONTACTS} ec JOIN events e ON e.id=ec.event_id
                WHERE ec.contact_id=ANY(%s) AND NOT e.is_cancelled
            """
            params = (list(anchors), list(anchors))
        learning_activity.execute(
            cur, "context_contact_records",
            f"""SELECT kind,id FROM ({contact_records}) matched ORDER BY stamp DESC NULLS LAST,id LIMIT 8""",
            params,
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
    resolutions = work_resolution.related_sources(cur, owner, [r["source_id"] for r in batch])
    records = resolutions + priority + records + [{"kind": r["kind"], "id": r["id"]} for r in related]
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
