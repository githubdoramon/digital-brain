"""Look up evidence for a specific piece of work. Only the owning controller can close it."""

from datetime import datetime, timezone
from time import monotonic

from psycopg.types.json import Jsonb

import db
import graph_associations as graph_assoc
import graph_projects
from intelligence_conversation import actor_matches
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def later(stamp, anchors, *, now=None):
    """Use event time, never arrival order. Incomplete chronology cannot prove resolution."""

    def parsed(value):
        return value if isinstance(value, datetime) else datetime.fromisoformat(value)

    try:
        return bool(
            anchors
            and max(map(parsed, anchors))
            < parsed(stamp)
            <= parsed(now or datetime.now(timezone.utc))
        )
    except (ValueError, TypeError):
        return False


def related_sources(cur, owner, source_ids):
    """Reverse indexed graph citations. Return original revisions, never the derived verdict as proof."""
    ids = list(dict.fromkeys(source_ids))[:12]
    if not ids or not db.GRAPH_TASK_SCHEMA:
        return []
    started = monotonic()
    graph_projects.bind(cur, owner)
    cur.execute(
        """WITH anchors AS MATERIALIZED (
        SELECT o.node_id FROM unnest(%s::bigint[]) AS a(id)
        JOIN intelligence_sources s ON s.source_id=a.id AND s.owner_email=graph_session_owner()
        JOIN graph_node_origins o ON o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(a.id::text)
        WHERE graph_can_read_nodes(ARRAY[o.node_id])
    ), cited AS MATERIALIZED (
        SELECT DISTINCT c.record_id FROM anchors a JOIN graph_record_citations c ON c.source_id=a.node_id
        WHERE c.path='evidence.source_id'
    ), follow AS (
        SELECT 'wait' AS reason, w.assertion_id AS root,c.source_id
        FROM anchors a JOIN graph_saved_waits w ON w.question_source=a.node_id
        JOIN graph_assertion_versions v ON v.assertion_id=w.assertion_id AND v.replaced_at IS NULL
        JOIN graph_citations c ON c.assertion_id=v.assertion_id AND c.version=v.version AND c.ordinal=2
        UNION ALL
        SELECT 'proposal',h.decision_node,c.source_id
        FROM cited a JOIN graph_proposal_decisions d ON d.decision_node=a.record_id
        JOIN graph_proposal_decisions h ON h.proposal_node=d.proposal_node
        JOIN graph_record_citations c ON c.record_id=h.decision_node
        WHERE d.role='evidence' AND d.replaced_at IS NULL AND h.role='resolution' AND h.replaced_at IS NULL
          AND graph_can_read_nodes(ARRAY[a.record_id])
        UNION ALL
        SELECT 'task',b.basis_id,c.source_id FROM cited a
        JOIN graph_structure t ON t.basis_id=a.record_id AND t.predicate='ACTION_ON'
        JOIN graph_structure b ON b.object_id=t.object_id AND b.predicate='ACTION_ON'
        JOIN graph_task_actions h ON h.action_id=b.basis_id AND h.action='completed'
        JOIN graph_record_citations c ON c.record_id=b.basis_id
        JOIN graph_node_origins o ON o.node_id=t.object_id AND o.relation='todos'
        JOIN todos live ON live.todo_id=o.row_key->>0 AND live.status='completed'
        WHERE graph_can_read_nodes(ARRAY[a.record_id,t.object_id])
        UNION ALL
        SELECT 'reply',h.revision_node,h.evidence_node FROM anchors a
        JOIN graph_structure rec ON rec.basis_id=a.node_id AND rec.predicate='SOURCE_RECORD'
        JOIN graph_structure reply ON reply.object_id=rec.object_id AND reply.predicate='REPLY_TO'
        JOIN graph_message_heads h ON h.message_node=reply.subject_id
        WHERE NOT h.withheld
    )
    SELECT DISTINCT s.kind,s.entity_id AS id,s.source_id AS expected_source,f.reason
    FROM follow f JOIN graph_node_origins o ON o.node_id=f.source_id AND o.relation='intelligence_sources'
    JOIN intelligence_sources s ON s.source_id=(o.row_key->>0)::bigint AND s.owner_email=graph_session_owner()
    WHERE f.root IS NOT NULL AND graph_can_read_nodes(ARRAY[f.root,f.source_id])
    ORDER BY expected_source DESC LIMIT 12""",
        (ids,),
    )
    rows = cur.fetchall()
    logger.info(
        "[work_resolution] stage=lookup anchors=%d wait=%d task=%d proposal=%d reply=%d elapsed_ms=%d",
        len(ids),
        *(
            sum(r["reason"] == reason for r in rows)
            for reason in ("wait", "task", "proposal", "reply")
        ),
        round((monotonic() - started) * 1000),
    )
    return rows


def proposal_proof(cur, owner, finding, rows, requests):
    """Same publication guard for new proposals and pending work. No inference from topic overlap."""
    from intelligence_conversation import resolution_is_current

    if finding.get("work_basis") in {"resolved", "cancelled"}:
        ok = resolution_supported(cur, owner, finding, rows, requests)
        if ok and finding.get("verified_resolution"):
            ok = resolution_is_current(cur, owner, finding, requests)
        return finding["review_evidence"] if ok else []
    if confirmed_document_resolution(cur, owner, finding, rows):
        return [finding["document_resolution"]]
    return []


def confirmed_document_resolution(cur, owner, finding, rows):
    import intelligence

    proof = finding.get("document_resolution")
    if not proof:
        return False
    doc = next((r for r in rows if r["source_id"] == proof["source_id"]), None)
    if not doc or not intelligence._current(cur, doc, owner):
        return False
    request_ids = {e["source_id"] for e in finding["evidence"]}
    requests = [r for r in rows if r["source_id"] in request_ids]
    resolved = {**finding, "work_basis": "resolved", "review_evidence": [proof]}
    return resolution_supported(cur, owner, resolved, [doc], requests)


def resolution_supported(cur, owner, finding, proof_rows, request_rows):
    """Recheck what the cited later source can establish, independently of model wording."""
    if not finding.get("review_evidence"):
        return False
    proof = finding["review_evidence"][0]
    row = next((r for r in proof_rows if r["source_id"] == proof["source_id"]), None)
    if not row or not request_rows:
        return False
    p = row["payload"]
    request_rows = [r for r in request_rows if r["source_id"] != proof["source_id"]]
    stamps = [r["payload"].get("sent_at") for r in request_rows]
    if not later(p.get("sent_at"), stamps):
        return False
    if row["kind"] == "document":
        if finding["work_basis"] != "resolved":
            return False
        # A document retrieved on title similarity can belong to a different engagement.
        # Require a current relationship to the original request or its assigned project.
        anchors = []
        contacts = set()
        for request in request_rows:
            data = request["payload"]
            kind, ident = request["kind"], request["entity_id"]
            if kind == "message":
                kind, ident = "conversation", data.get("conversation_id")
            elif kind == "chat":
                kind, ident = "thread", data.get("thread_id")
            anchors.append({"kind": kind, "record_id": ident})
            contacts.update(data.get("confirmed_contact_ids", []))
            if data.get("contact_id"):
                contacts.add(data["contact_id"])
        if finding.get("assignee_kind") == "contact":
            contacts.add(finding["assignee_ref"])
        cur.execute(
            f"""SELECT 1 FROM {graph_projects.LINKS} doc JOIN intelligence_projects p USING(project_id)
                WHERE p.user_email=%s AND doc.document_id=%s AND (p.project_id=%s OR EXISTS (
                    SELECT 1 FROM {graph_projects.LINKS} src JOIN jsonb_to_recordset(%s)
                    AS a(kind text,record_id text) USING(kind,record_id)
                    WHERE src.project_id=p.project_id)) FOR SHARE OF p""",
            (owner, row["entity_id"], finding.get("project_id"), Jsonb(anchors)),
        )
        if cur.fetchone():
            return True
        cur.execute(
            f"SELECT 1 FROM {graph_assoc.DOCUMENT_CONTACTS} WHERE document_id=%s AND contact_id=ANY(%s) FOR SHARE",
            (row["entity_id"], sorted(contacts)),
        )
        return cur.fetchone() is not None
    if row["kind"] != "message" or p.get("forwarded", True):
        return False
    same_thread = [
        r
        for r in request_rows
        if p.get("conversation_id") and p["conversation_id"] == r["payload"].get("conversation_id")
    ]
    if not same_thread:
        parent = reply_parent(cur, owner, row["source_id"])
        same_thread = [r for r in request_rows if parent and r["source_id"] == parent["source_id"]]
        if not same_thread:
            return False
    if finding["work_basis"] == "cancelled" and any(
        p.get("identity_id") and p["identity_id"] == r["payload"].get("identity_id")
        for r in same_thread
    ):
        return True
    return actor_matches(
        cur, finding, {"outgoing": p.get("outgoing"), "sender_identity_id": p.get("identity_id")}
    )


def direct_reply(question, reply):
    """Only the other speaker, with a direct exchange or explicit reply link."""
    return bool(
        reply
        and len(reply["body"]) <= 1200
        and len(question["body"]) <= 1200
        and not reply["forwarded"]
        and not question["forwarded"]
        and later(reply["sent_at"], [question["sent_at"]])
        and question["outgoing"] != reply["outgoing"]
        and reply["sender_identity_id"] != question["sender_identity_id"]
        and (
            reply["resolved_reply"] == question["message_id"]
            or (
                not reply["quoted"]
                and reply["conversation_id"] == question["conversation_id"]
                and question["kind"] == "direct"
            )
        )
    )


def trial_proof(request, proof, now):
    """Trial state changes require two distinct original, dated sources, never summaries."""
    if any(
        not str(item.get("ref", "")).startswith("source:")
        or item.get("context_only")
        or item.get("forwarded")
        for item in (request, proof)
    ):
        return False
    if proof.get("kind") not in {"message", "chat", "document", "event"}:
        return False
    if proof["kind"] == "message" and (
        proof.get("forwarded") is not False or not proof.get("speaker")
    ):
        return False
    if proof["ref"] == request["ref"] or (
        request.get("entity_id")
        and (request.get("kind"), request["entity_id"]) == (proof["kind"], proof.get("entity_id"))
    ):
        return False
    return later(proof.get("occurred_at"), [request.get("occurred_at")], now=now)


def current_pair(cur, owner, source_ids):
    """Recheck both originals at publication, including evidence carried over from prior notes."""
    import intelligence

    if len(set(source_ids)) != 2:
        return False
    cur.execute(
        """SELECT s.* FROM intelligence_sources s
        WHERE owner_email=%s AND source_id=ANY(%s) AND kind IN ('message','chat','document','event')
        AND NOT EXISTS (SELECT FROM intelligence_sources n WHERE n.owner_email=s.owner_email AND n.kind=s.kind
            AND n.entity_id=s.entity_id AND n.source_id>s.source_id) ORDER BY s.source_id""",
        (owner, source_ids),
    )
    rows = cur.fetchall()
    return len(rows) == 2 and all(intelligence._current(cur, row, owner) for row in rows)


def reply_parent(cur, owner, source_id):
    """The current original parent of an explicit reply, even across conversations."""
    if not db.GRAPH_TASK_SCHEMA:
        return None
    graph_projects.bind(cur, owner)
    cur.execute(
        """SELECT p.source_id,p.entity_id FROM graph_node_origins o
        JOIN graph_structure rec ON rec.basis_id=o.node_id AND rec.predicate='SOURCE_RECORD'
        JOIN graph_message_heads child ON child.message_node=rec.object_id AND child.evidence_node=o.node_id
        JOIN graph_structure reply ON reply.subject_id=rec.object_id AND reply.predicate='REPLY_TO'
        JOIN graph_message_heads parent ON parent.message_node=reply.object_id
        JOIN graph_node_origins orig ON orig.node_id=parent.evidence_node AND orig.relation='intelligence_sources'
        JOIN intelligence_sources p ON p.source_id=(orig.row_key->>0)::bigint AND p.owner_email=graph_session_owner()
        WHERE o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(%s::text)
        AND NOT child.withheld AND NOT parent.withheld
        AND graph_can_read_nodes(ARRAY[child.evidence_node,parent.evidence_node])
        LIMIT 1""",
        (source_id,),
    )
    return cur.fetchone()
