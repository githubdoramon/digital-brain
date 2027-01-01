"""Bounded and versioned inputs for the private project brief trial."""

import re
from collections import Counter
from datetime import datetime

from psycopg import errors
from psycopg.types.json import Jsonb

import graph_projects
from db import CHAT_MESSAGES
from evidence_provenance import is_app_generated
from intelligence_graph import document_excerpt_offset
from observability import learning_activity
from observability.logger import get_runtime_logger
from todos import normalize_todo_status

logger = get_runtime_logger(__name__)

SOURCE_NODES = """
    SELECT s.*, o.node_id
    FROM intelligence_sources s JOIN graph_node_origins o
      ON o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(s.source_id::text)
"""
# The revision may be superseded, but its source record, audience, and other
# graph dependencies must still be readable. An erased revision is never usable.
RETAINED_SOURCE = """(
    SELECT n.retired_at IS NULL AND n.erased_at IS NULL
      AND EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes a ON a.scope_id=g.audience_scope
          WHERE g.node_id=n.node_id AND n.scope_id=g.audience_scope AND a.owner_email=graph_session_owner())
      AND EXISTS(SELECT FROM graph_structure WHERE basis_id=n.node_id AND predicate='SOURCE_RECORD')
    FROM graph_nodes n WHERE n.node_id={node}
)"""
READABLE = f"""({RETAINED_SOURCE} AND graph_can_read_nodes(
    ARRAY(SELECT input_id FROM graph_inputs_for({{node}}))))"""
# Assistant turns are visible to the thread owner but are intentionally
# ineligible as graph evidence. Reuse the canonical held-output-aware reader.
ASSISTANT_CONTEXT_READABLE = """EXISTS(
    SELECT FROM graph_node_origins o
    JOIN graph_conversation_messages m ON o.row_key=jsonb_build_array(m.message_id::text)
    JOIN conversation_threads t ON t.id=m.thread_id
    WHERE o.relation='conversation_messages' AND o.node_id={node} AND m.role='assistant'
      AND t.user_email=current_setting('brain.graph_viewer',true)
)"""


def inputs_readable(cur, trial_id):
    learning_activity.execute(
        cur, "brief_validate_inputs",
        f"""WITH pinned AS MATERIALIZED (
            SELECT node_id,source_id,context_only FROM project_brief_inputs WHERE trial_id=%s
        ), dependencies AS MATERIALIZED (
            SELECT p.node_id FROM pinned p WHERE source_id IS NULL AND NOT p.context_only
            UNION
            SELECT d.input_id FROM pinned p CROSS JOIN LATERAL graph_inputs_for(p.node_id) d
            WHERE p.source_id IS NOT NULL OR p.context_only
        )
        SELECT NOT EXISTS(SELECT FROM pinned p WHERE p.source_id IS NOT NULL AND NOT coalesce(
            {RETAINED_SOURCE.format(node="p.node_id")}, false))
        AND NOT EXISTS(SELECT FROM pinned p WHERE p.context_only
            AND NOT {ASSISTANT_CONTEXT_READABLE.format(node="p.node_id")})
        AND EXISTS(SELECT FROM graph_scopes WHERE owner_email=graph_session_owner())
        AND NOT EXISTS (
            SELECT node_id FROM dependencies EXCEPT
            SELECT node_id FROM graph_readable_roots(ARRAY(SELECT node_id FROM dependencies))
        ) AS readable""",
        (trial_id,),
    )
    return cur.fetchone()["readable"]


def remember_inputs(cur, trial_id, packets):
    rows = [
        {"node": p["node_id"], "source": p.get("source_id"), "context": bool(p.get("context_only"))}
        for p in packets
    ]
    if rows:
        cur.execute(
            """INSERT INTO project_brief_inputs(trial_id,node_id,source_id,context_only)
            SELECT %s,r.node,r.source,r.context FROM jsonb_to_recordset(%s) r(node bigint,source bigint,context boolean)
            ON CONFLICT DO NOTHING""",
            (trial_id, Jsonb(rows)),
        )


def words(text):
    return set(re.findall(r"[^\W\d_]{4,}", text.casefold())) - {
        "about",
        "after",
        "also",
        "before",
        "been",
        "could",
        "from",
        "have",
        "just",
        "like",
        "more",
        "need",
        "project",
        "should",
        "some",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "time",
        "want",
        "were",
        "what",
        "when",
        "where",
        "will",
        "with",
        "would",
        "your",
    }


def source_packet(row, query=""):
    p = row["payload"]
    body = (p.get("text") or "").strip()
    if row["kind"] == "document":
        offset = document_excerpt_offset(body, query)
        # Keep the opening and one relevant section as independently citable passages.
        passages = [body[:2000]] if not offset else [body[:650], body[offset : offset + 1500]]
    else:
        passages = [body[:2000]]
    if row["kind"] == "event" and p.get("deleted"):
        passages = [f"Cancelled event: {p.get('title') or 'Untitled event'}", *passages]
    if meeting := p.get("meeting"):
        schedule = [p.get("sent_at"), meeting.get("end_at")]
        passages.append("Meeting time: " + " to ".join(t for t in schedule if t))
        if meeting.get("all_day"):
            passages.append("All day: " + " to ".join(filter(None, (meeting.get("start_day"), meeting.get("end_day")))))
        if meeting.get("location"):
            passages.append("Location: " + meeting["location"])
        if meeting.get("attendees"):
            passages.append(("Attendees: " + ", ".join(meeting["attendees"]))[:2000])
        passages.append("Meeting status: " + meeting["status"])
    return {
        "ref": f"source:{row['source_id']}",
        "source_id": row["source_id"],
        "node_id": row["node_id"],
        "kind": row["kind"],
        "entity_id": row["entity_id"],
        "container": p.get("conversation_id") or p.get("thread_id"),
        "title": (p.get("title") or "")[:200],
        "occurred_at": str(p.get("effective_at") or p.get("sent_at") or ""),
        **({"start_day": meeting["start_day"]} if meeting and meeting.get("all_day") and meeting.get("start_day") else {}),
        "observed_at": row["observed_at"].isoformat(),
        "outgoing": p.get("outgoing"),
        **({"speaker": "owner" if p["outgoing"] else "other participant"}
           if row["kind"] == "message" and isinstance(p.get("outgoing"), bool) else {}),
        "forwarded": p.get("forwarded"),
        "historical_import": row["historical"],
        "passages": [text for text in passages if text],
        "editable": row["kind"] == "document" and row["owner_email"] is not None,
    }


def usable(row):
    p = row["payload"]
    return not (
        p.get("excluded")
        or p.get("learning_owner")
        or is_app_generated(row)
        or (p.get("deleted") and row["kind"] != "event")
    )


def baseline_rows(cur, phase, missing, query, params):
    # A slow evidence lookup can be abandoned without aborting the shared snapshot.
    try:
        with cur.connection.transaction():
            cur.execute(query, params)
            return cur.fetchall()
    except (errors.QueryCanceled, errors.LockNotAvailable) as exc:
        missing.append(phase)
        logger.warning(
            "[project_brief_trial] starting evidence partial phase=%s reason=%s sqlstate=%s",
            phase,
            type(exc).__name__,
            exc.sqlstate,
        )
        return []


def baseline_sources(cur, phase, missing, candidates, params, owner):
    # Rank narrow revision keys before checking graph dependencies. Walk in
    # rank order until 32 authorized hits, continuing past any hidden heads.
    return baseline_rows(
        cur,
        phase,
        missing,
        f"""WITH candidates AS MATERIALIZED ({candidates}), authorized AS MATERIALIZED (
            SELECT hit.source_id,o.node_id FROM (
                SELECT head.source_id,head.observed_at FROM (SELECT DISTINCT kind,id FROM candidates) c
                CROSS JOIN LATERAL (
                    SELECT source_id,observed_at FROM intelligence_sources
                    WHERE kind=c.kind AND entity_id=c.id AND (owner_email IS NULL OR owner_email=%s)
                    ORDER BY source_id DESC LIMIT 1
                ) head
                ORDER BY head.observed_at DESC,head.source_id DESC OFFSET 0
            ) hit CROSS JOIN LATERAL (
                SELECT g.node_id FROM graph_node_origins g WHERE g.relation='intelligence_sources'
                  AND g.row_key=jsonb_build_array(hit.source_id::text)
                  AND {READABLE.format(node="g.node_id")} OFFSET 0
            ) o ORDER BY hit.observed_at DESC,hit.source_id DESC LIMIT 32
        )
        SELECT s.*,a.node_id FROM authorized a JOIN intelligence_sources s USING(source_id)
        ORDER BY s.observed_at DESC,s.source_id DESC""",
        (*params, owner),
    )


def baseline(cur, project):
    project_id = project["project_id"]
    cur.execute(
        """SELECT graph_read_origin('project','intelligence_projects',jsonb_build_array(%s::text)) AS node_id""",
        (project_id,),
    )
    node = cur.fetchone()["node_id"]
    if node is None:
        return None
    description = "\n".join(
        filter(None, (project["title"], project["goal"], project["description"]))
    )
    routing = sorted(words(description))
    project_packet = {
        "ref": f"project:{project_id}",
        "kind": "project",
        "node_id": node,
        "passages": [description],
    }
    missing = []
    task_rows = baseline_rows(
        cur,
        "tasks",
        missing,
        f"""WITH members AS MATERIALIZED (
            SELECT DISTINCT m.record_id,m.record_node_id
            FROM ({graph_projects.SCOPED_MEMBERS}) m WHERE m.kind='task'
        )
        SELECT t.todo_id,t.description,t.status,t.due_date,t.assignee_kind,t.intelligence_manual_at,
               m.record_node_id,t.analysis_owner
        FROM members m CROSS JOIN LATERAL (
            SELECT * FROM graph_visible_tasks WHERE todo_id=m.record_id OFFSET 0
        ) t
        ORDER BY (t.status='pending') DESC,t.updated_at DESC,t.todo_id LIMIT 24""",
        ([project_id],),
    )
    tasks = [
        {
            "ref": f"task:{t['todo_id']}",
            "kind": "task",
            "node_id": t["record_node_id"],
            "title": t["description"][:700],
            "passages": [t["description"][:700]],
            "status": normalize_todo_status(t["status"]),
            "due_date": str(t["due_date"] or ""),
            "editable": t["assignee_kind"] == "user"
            and t["analysis_owner"] in (None, project["user_email"]),
            "manual_edit": bool(t["intelligence_manual_at"]),
        }
        for t in task_rows
    ]
    claim_rows = baseline_rows(
        cur,
        "knowledge",
        missing,
        f"""WITH linked AS MATERIALIZED (
            SELECT DISTINCT knowledge_id FROM ({graph_projects.SCOPED_CLAIMS}) q
        )
        SELECT k.knowledge_id,k.assertion_id,k.statement
        FROM linked q CROSS JOIN LATERAL (
            SELECT knowledge_id,assertion_id,statement,updated_at FROM graph_knowledge_items
            WHERE knowledge_id=q.knowledge_id AND status='current' AND deleted_at IS NULL
              AND (valid_from IS NULL OR valid_from<=now())
              AND (valid_until IS NULL OR valid_until>now())
            OFFSET 0
        ) k
        ORDER BY k.updated_at DESC,k.knowledge_id LIMIT 10""",
        ([project_id],),
    )
    claims = [
        {
            "ref": f"knowledge:{k['knowledge_id']}",
            "kind": "knowledge",
            "node_id": k["assertion_id"],
            "passages": [k["statement"][:700]],
        }
        for k in claim_rows
    ]
    linked_rows = baseline_rows(
        cur,
        "project links",
        missing,
        f"""SELECT DISTINCT kind,record_id FROM ({graph_projects.SCOPED_MEMBERS}) m
        WHERE kind IN ('event','document','thread','conversation')
        ORDER BY kind,record_id LIMIT 120""",
        ([project_id],),
    )
    links = [[r["kind"], r["record_id"]] for r in linked_rows]
    linked_sources = (
        baseline_sources(
            cur,
            "linked sources",
            missing,
            """WITH members AS MATERIALIZED (
            SELECT * FROM jsonb_to_recordset(%s) AS m(kind text, id text)
        )
        SELECT kind,id FROM members WHERE kind IN ('event','document')
        UNION ALL
        SELECT 'message',m.message_id FROM members l
        CROSS JOIN LATERAL (
            SELECT c.message_id FROM (
                SELECT message_id,sent_at FROM messaging_messages
                WHERE conversation_id=l.id AND NOT deleted
                ORDER BY sent_at DESC,message_id DESC OFFSET 0
            ) c CROSS JOIN LATERAL (
                SELECT FROM graph_reader_messages WHERE message_id=c.message_id OFFSET 0
            ) visible ORDER BY c.sent_at DESC,c.message_id DESC LIMIT 16
        ) m WHERE l.kind='conversation'
        UNION ALL
        SELECT 'chat',m.message_id::text FROM members l
        CROSS JOIN LATERAL (
            SELECT message_id FROM graph_conversation_messages WHERE thread_id=l.id AND role='user'
            ORDER BY created_at DESC,message_id DESC LIMIT 12
        ) m WHERE l.kind='thread'""",
            (Jsonb([{"kind": kind, "id": ident} for kind, ident in links]),),
            project["user_email"],
        )
        if links
        else []
    )
    sources = linked_sources
    if len(linked_sources) < 32:
        # Match the existing project title terms in a separate lookup. A slow
        # broad archive search cannot discard evidence from known project links.
        owner = project["user_email"]
        terms = " | ".join(sorted(words(project["title"]))[:8])
        if terms:
            supplemental_sources = baseline_sources(
                cur,
                "archive search",
                missing,
                """WITH query AS (SELECT to_tsquery('simple',%s) AS terms),
                recent_shared AS MATERIALIZED (
                    SELECT kind,entity_id,payload FROM intelligence_sources
                    WHERE kind IN ('event','document') AND (owner_email IS NULL OR owner_email=%s)
                    ORDER BY source_id DESC LIMIT 300
                )
                SELECT d.kind,d.entity_id AS id FROM recent_shared d,query q
                WHERE to_tsvector('simple',left(d.payload->>'text',4000)) @@ q.terms
                UNION ALL
                SELECT 'message',m.message_id FROM (
                    SELECT m.message_id FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
                    CROSS JOIN query q
                    WHERE a.user_email=%s AND NOT m.deleted AND m.body_tsv @@ q.terms
                    ORDER BY m.sent_at DESC,m.message_id LIMIT 20
                ) m""",
                (terms, owner, owner),
                owner,
            )
            sources = [*linked_sources, *supplemental_sources]
    distinct = {row["source_id"]: row for row in sources if usable(row)}
    packets = [source_packet(r, " | ".join(routing)) for r in list(distinct.values())[:32]]
    return {
        "id": project_id,
        "title": project["title"],
        "routing": routing,
        "links": links,
        "baseline": [project_packet, *tasks, *claims, *packets],
        "missing_starting_evidence": missing,
        "items": {},
        "drafts": {},
        "records": {},
        "generated": False,
    }


def meeting_context(cur, row, packet, arrived_at, owner):
    # Inspect the immediately preceding version of this occurrence only.
    # Apply readability after choosing it, so a hidden version is never
    # silently replaced by a different comparison point.
    cur.execute(
        f"""{SOURCE_NODES} WHERE s.source_id=(
            SELECT source_id FROM intelligence_sources
            WHERE kind='event' AND entity_id=%s AND owner_email IS NOT DISTINCT FROM %s::text
              AND source_id<%s AND observed_at<=%s ORDER BY source_id DESC LIMIT 1
        ) AND {READABLE.format(node="o.node_id")}""",
        (row["entity_id"], row["owner_email"], row["source_id"], arrived_at),
    )
    previous = cur.fetchone()
    context = []
    if previous and usable(previous):
        if previous["payload"] == row["payload"]:
            packet["unchanged_meeting"] = True
            return packet, []
        context.append(source_packet(previous))
    # Only the meeting text supplies lexical routing hints. Participant
    # lists, timestamps and venue metadata are evidence for the review.
    packet["routing_text"] = row["payload"].get("text") or packet["title"]
    if context:
        context[0]["routing_text"] = previous["payload"].get("text") or context[0]["title"]
        # Long agendas may share the entire opening excerpt. Include the
        # edited section so the reviewer can cite what actually changed.
        before, after = context[0]["routing_text"], packet["routing_text"]
        if before != after:
            first = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
            if first + 200 > 2000:
                for part, text in ((context[0], before), (packet, after)):
                    excerpt = text[max(0, first - 200):first + 1200].strip()
                    if excerpt and not any(excerpt in passage for passage in part["passages"]):
                        part["passages"].append(excerpt)
    memberships = graph_projects.memberships(
        cur, owner, [row["entity_id"]], relation="events",
    )
    packet["linked_projects"] = [p["project_id"] for p in memberships.get(row["entity_id"], [])]
    return packet, context


def arrival_context(cur, source_id, arrived_at, trial_started_at, owner):
    cur.execute(
        f"""{SOURCE_NODES} WHERE s.source_id=%s
        AND (s.owner_email IS NULL OR s.owner_email=current_setting('brain.graph_viewer',true))
        AND {READABLE.format(node="o.node_id")}""",
        (source_id,),
    )
    row = cur.fetchone()
    if not row or not usable(row):
        return None, []
    packet = source_packet(row)
    if row["kind"] == "event":
        return meeting_context(cur, row, packet, arrived_at, owner)
    if row["kind"] in {"message", "chat"} and packet["occurred_at"]:
        try:
            occurred = datetime.fromisoformat(packet["occurred_at"].replace("Z", "+00:00"))
            if occurred.tzinfo and occurred < trial_started_at:
                packet["historical_import"] = True
        except ValueError:
            pass
    if row["kind"] not in ("message", "chat") or not packet["container"]:
        return packet, []

    cur.execute(
        f"""WITH recent AS MATERIALIZED (
            SELECT source_id,entity_id,observed_at FROM intelligence_sources
            WHERE owner_email=current_setting('brain.graph_viewer',true) AND kind=%s
            AND learning_context_id=%s AND source_id<%s AND observed_at<=%s
            ORDER BY source_id DESC LIMIT 60
        ), heads AS (
            SELECT DISTINCT ON (entity_id) source_id,observed_at FROM recent ORDER BY entity_id,source_id DESC
        )
        {SOURCE_NODES} JOIN heads h USING(source_id)
        WHERE s.entity_id<>%s AND {READABLE.format(node="o.node_id")}
        ORDER BY h.observed_at DESC,s.source_id DESC LIMIT 10""",
        (row["kind"], packet["container"], source_id, arrived_at, row["entity_id"]),
    )
    context = [source_packet(r) for r in reversed(cur.fetchall()) if usable(r)]
    if row["kind"] == "chat":
        cur.execute(
            f"""SELECT m.message_id,m.content,o.node_id
            FROM {CHAT_MESSAGES} current_turn
            JOIN {CHAT_MESSAGES} m ON m.thread_id=current_turn.thread_id
            JOIN graph_node_origins o ON o.relation='conversation_messages'
                 AND o.row_key=jsonb_build_array(m.message_id::text)
            JOIN conversation_threads t ON t.id=m.thread_id
            WHERE current_turn.message_id::text=%s AND m.role='assistant'
              AND (m.created_at,m.message_id)<(current_turn.created_at,current_turn.message_id)
              AND t.user_email=current_setting('brain.graph_viewer',true)
              AND graph_can_read_nodes(ARRAY(SELECT input_id FROM graph_inputs_for(o.node_id)))
            ORDER BY m.created_at DESC,m.message_id DESC LIMIT 1""",
            (packet["entity_id"],),
        )
        prior_reply = cur.fetchone()
        if prior_reply:
            context.append(
                {
                    "ref": f"context:{prior_reply['message_id']}",
                    "kind": "assistant_context",
                    "node_id": prior_reply["node_id"],
                    "context_only": True,
                    "passages": [prior_reply["content"][:1500]],
                }
            )
    return packet, context


def candidates(projects, arrival, context):
    if arrival["kind"] == "event":
        return calendar_candidates(projects, arrival, context)
    incoming = words(" ".join([arrival["title"], *arrival["passages"]]))
    surrounding = words(" ".join(p for s in context for p in s["passages"]))
    result = {}
    membership = {"message": "conversation", "chat": "thread"}.get(arrival["kind"], arrival["kind"])
    target = arrival["container"] or arrival["entity_id"]
    for ident, project in projects.items():
        linked = [membership, target] in project["links"]
        text = " ".join(
            [
                *(item["text"] for item in project["items"].values() if item.get("edited") or item.get("pinned")),
                *(
                    packet.get("title", "")
                    for packet in project["baseline"]
                    if packet["kind"] == "task"
                ),
            ]
        )
        terms = set(project["routing"])
        overlap = terms & (incoming | surrounding)
        repeated = Counter(re.findall(r"[^\W\d_]{4,}", text.casefold()))
        work_overlap = (incoming | surrounding) & words(text)
        known_source = any(
            pin.get("container") == target or pin["entity_id"] == arrival["entity_id"]
            for item in project.get("initial_items", [])
            for pin in item["evidence"]
            if pin.get("source_id")
        )
        # Structured records and direct user turns are sparse enough to review
        # without a lexical hit. Ordinary message traffic uses cheap hints.
        if (
            arrival["kind"] in {"document", "chat"}
            or linked
            or known_source
            or overlap
            or len(work_overlap) >= 2
            or any(repeated[w] > 1 for w in work_overlap)
        ):
            result[ident] = {
                "linked": linked,
                "known_source": known_source,
                "terms": sorted(overlap | work_overlap)[:12],
            }
    return result


def calendar_candidates(projects, arrival, context):
    meeting_terms = words(" ".join(p["routing_text"] for p in [arrival, *context]))
    result = {}
    for ident, project in projects.items():
        linked = ident in arrival["linked_projects"]
        work_items = [
            item for item in project["items"].values()
            if item.get("edited") or item.get("pinned") or any(pin["kind"] != "event" for pin in item["evidence"])
        ]
        known = any(
            pin["kind"] == "event" and pin.get("entity_id") == arrival["entity_id"]
            for item in work_items for pin in item["evidence"]
        )
        work_text = " ".join([
            *(p.get("title", "") for p in project["baseline"] if p["kind"] in {"task", "document"}),
            *(item["text"] for item in work_items if item["state"] == "open"),
        ])
        title_overlap = meeting_terms & words(project["title"])
        project_overlap = meeting_terms.intersection(project["routing"])
        work_overlap = meeting_terms & words(work_text)
        if linked or known or title_overlap or len(project_overlap | work_overlap) >= 2:
            result[ident] = {"linked": linked, "known_source": known, "terms": sorted(project_overlap | work_overlap)[:12]}
    return result
