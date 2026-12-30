"""Bounded owner-scoped conversation context and controller completion checks."""

from datetime import datetime

from psycopg.types.json import Jsonb

import db
import graph_archive_links as graph_archive
import messenger_reads
from evidence_quotes import source_quote
from observability import learning_activity


def _chronological_ids(stream, *, refill=False):
    """Probe one extra ID to distinguish exhaustion from a visibility gap."""
    before = stream == "before"
    op, order, bound, limit = ("<", "DESC", "-interval '2 days'", 6) if before else (
        ">", "ASC", "+interval '7 days'", 12)
    # A reply to another message sorts ahead of a message without a reply.
    reply_edges = """JOIN graph_node_origins o ON o.relation='messaging_messages'
            AND o.row_key=jsonb_build_array(m.message_id)
        WHERE EXISTS (SELECT FROM graph_structure e WHERE e.basis_id=o.node_id AND e.predicate='REPLY_TO')
        AND""" if stream == "replies" else "WHERE"
    candidates = f"""FROM messaging_messages m {reply_edges}
        m.conversation_id=a.conversation_id AND m.account_id=a.account_id AND NOT m.deleted
        AND (m.sent_at,m.message_id){op}(a.sent_at,a.message_id)
        AND m.sent_at {">=" if before else "<="} a.sent_at{bound} AND m.sent_at<=%(now)s
        ORDER BY m.sent_at {order},m.message_id"""
    if not refill:
        return f"(SELECT m.message_id,'{stream}' AS stream {candidates} LIMIT {limit+1})"
    visible_reply = "WHERE v.resolved_reply IS NOT NULL" if stream == "replies" else ""
    return f"""(SELECT c.message_id,'{stream}' AS stream FROM (
            SELECT m.message_id,m.sent_at {candidates} OFFSET 0
        ) c CROSS JOIN LATERAL (
            SELECT resolved_reply FROM graph_context_messages WHERE message_id=c.message_id OFFSET 0
        ) v {visible_reply} ORDER BY c.sent_at {order},c.message_id LIMIT {limit})"""


def surrounding_messages(cur, owner, batch, now):
    anchors = [
        {"message_id": r["entity_id"], "ref": r["ref"]}
        for r in batch
        if r["kind"] == "message" and not r.get("skip")
    ]
    if not anchors:
        return []
    # Separate quotas keep earlier discussion from displacing all later replies.
    # Explicit replies are preferred even when the conversation is busy.
    if db.GRAPH_TASK_SCHEMA:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)",(owner,))
        table, key, reply = "graph_context_messages", "message_id", "resolved_reply"
        cross_peer = "OR m.message_id=a.resolved_reply OR m.resolved_reply=a.message_id"
        origin_column = ",o.node_id"
        origin_join = """JOIN graph_node_origins o
            ON o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)"""
        # Several anchors often share a conversation. Resolve each shortlisted
        # message once, then walk farther only where hidden rows left a gap.
        streams = ("before", "after", "replies")
        probes = " UNION ALL ".join(_chronological_ids(stream) for stream in streams)
        refills = " UNION ALL ".join(
            f"SELECT refill.message_id FROM gaps a CROSS JOIN LATERAL {_chronological_ids(stream, refill=True)} refill "
            f"WHERE a.stream='{stream}'" for stream in streams
        )
        candidates = f"""
            probes AS MATERIALIZED (
                SELECT a.ref,c.* FROM anchors a CROSS JOIN LATERAL ({probes}) c
            ), initial_ids AS (
                SELECT message_id FROM probes
                UNION SELECT resolved_reply FROM anchors WHERE resolved_reply IS NOT NULL
                UNION SELECT o.row_key->>0 FROM anchors a JOIN graph_structure e
                    ON e.object_id=a.node_id AND e.predicate='REPLY_TO'
                    JOIN graph_node_origins o ON o.node_id=e.basis_id AND o.relation='messaging_messages'
            ), initial_heads AS MATERIALIZED (
                SELECT m.* FROM initial_ids i CROSS JOIN LATERAL (
                    SELECT * FROM graph_context_messages WHERE message_id=i.message_id OFFSET 0
                ) m
            ), gaps AS MATERIALIZED (
                SELECT a.*,short.stream FROM anchors a JOIN (
                    SELECT p.ref,p.stream FROM probes p LEFT JOIN initial_heads h USING(message_id)
                    GROUP BY p.ref,p.stream
                    HAVING count(*)>CASE WHEN p.stream='before' THEN 6 ELSE 12 END
                    AND count(h.message_id) FILTER (WHERE p.stream<>'replies' OR h.resolved_reply IS NOT NULL)
                        <CASE WHEN p.stream='before' THEN 6 ELSE 12 END
                ) short USING(ref)
            ), additional AS (
                {refills} EXCEPT SELECT message_id FROM initial_heads
            ), nearby AS MATERIALIZED (
                TABLE initial_heads UNION ALL SELECT m.* FROM additional i CROSS JOIN LATERAL (
                    SELECT * FROM graph_context_messages WHERE message_id=i.message_id OFFSET 0
                ) m
            ),
        """
        pool = "nearby"
    else:
        table, key, reply, cross_peer = "messaging_messages", "external_id", "reply_id", ""
        origin_column = origin_join = candidates = ""
        pool = table
    learning_activity.execute(
        cur, "context_surrounding_messages",
        f"""WITH anchors AS MATERIALIZED (
        SELECT m.*,x.ref{origin_column} FROM jsonb_to_recordset(%(anchors)s) x(message_id TEXT,ref TEXT)
        CROSS JOIN LATERAL (SELECT * FROM {table} r WHERE r.message_id=x.message_id OFFSET 0) m
        JOIN messaging_accounts a USING(account_id)
        JOIN messaging_conversations c USING(account_id,conversation_id)
        {origin_join}
        WHERE a.user_email=%(owner)s AND NOT m.deleted AND NOT c.analysis_excluded AND (c.kind<>'channel' OR a.provider IN ('teams','slack'))
    ), {candidates} neighbors AS (
        SELECT a.ref AS anchor_ref,n.* FROM anchors a CROSS JOIN LATERAL (
            (SELECT m.*, 'before' AS direction,
                row_number() OVER (ORDER BY (m.{key}=a.{reply}) DESC NULLS LAST,m.sent_at DESC,m.message_id) AS rank
             FROM {pool} m WHERE m.account_id=a.account_id AND (m.conversation_id=a.conversation_id {cross_peer})
                AND NOT m.deleted AND (m.sent_at,m.message_id)<(a.sent_at,a.message_id)
                AND (m.sent_at>=a.sent_at-INTERVAL '2 days' OR m.{key}=a.{reply})
                AND m.sent_at<=%(now)s ORDER BY (m.{key}=a.{reply}) DESC NULLS LAST,m.sent_at DESC,m.message_id LIMIT 6)
            UNION ALL
            (SELECT m.*, 'after' AS direction,
                row_number() OVER (ORDER BY (m.{reply}=a.{key}) DESC NULLS LAST,m.sent_at,m.message_id) AS rank
             FROM {pool} m WHERE m.account_id=a.account_id AND (m.conversation_id=a.conversation_id {cross_peer})
                AND NOT m.deleted AND (m.sent_at,m.message_id)>(a.sent_at,a.message_id)
                AND (m.sent_at<=a.sent_at+INTERVAL '7 days' OR m.{reply}=a.{key})
                AND m.sent_at<=%(now)s ORDER BY (m.{reply}=a.{key}) DESC NULLS LAST,m.sent_at,m.message_id LIMIT 12)
        ) n
    ) SELECT message_id,left(body,1200) AS body,md5(body) AS body_hash,sent_at,sender_identity_id,outgoing,
        conversation_id,{reply} AS reply_id,forwarded,anchor_ref,direction,{key} AS external_id
    FROM neighbors ORDER BY rank,anchor_ref,direction,message_id LIMIT 60""",
        {"anchors": Jsonb(anchors), "owner": owner, "now": now},
    )
    return [dict(row) for row in cur.fetchall()]


def request_bounds(rows):
    stamps, conversations = [], set()
    for row in rows:
        payload = row.get("payload") or {}
        try:
            stamp = datetime.fromisoformat(payload.get("sent_at", ""))
            if stamp.tzinfo is not None:
                stamps.append(stamp)
        except (ValueError, TypeError):
            pass
        if payload.get("conversation_id"):
            conversations.add(payload["conversation_id"])
    return (max(stamps) if stamps else None), conversations


def proposal_requested_at(cur, owner, proposal, sources=None):
    ids = [e["source_id"] for e in proposal.get("evidence", []) if e.get("source_id")]
    if sources is None:
        cur.execute(
            "SELECT source_id,payload FROM intelligence_sources WHERE source_id=ANY(%s) AND (owner_email IS NULL OR owner_email=%s)",
            (ids, owner),
        )
        sources = cur.fetchall()
    return (
        request_bounds([r for r in sources if r["source_id"] in ids])[0] or proposal["created_at"]
    )


def actor_matches(cur, task, message):
    kind, assignee = task["assignee_kind"], task.get("assignee_ref")
    if kind == "user":
        return bool(message.get("outgoing"))
    if kind == "identity":
        return assignee == message["sender_identity_id"]
    if kind == "contact":
        if graph_archive.ENABLED:
            cur.execute("SELECT identity_id FROM messaging_identities WHERE identity_id=%s FOR SHARE",(message["sender_identity_id"],))
        cur.execute(
            f"SELECT contact_id FROM {graph_archive.IDENTITIES} WHERE identity_id=%s{graph_archive.READ_LOCK}",
            (message["sender_identity_id"],),
        )
        actor = cur.fetchone()
        return bool(actor and actor["contact_id"] == assignee)
    return False


def completion_messages(cur, task, batch, context, *, owner=None):
    ids = {e["source_id"] for e in task["evidence"]}
    requested, conversations = request_bounds([r for r in batch if r["source_id"] in ids])
    if not requested:
        return []
    # Neighborhoods omit anchors and can run out of space in busy conversations.
    # Include other current turns from this batch before applying the review cap.
    messages = []
    others = [r["entity_id"] for r in batch + context.get("graph_sources", [])
              if r["kind"] == "message" and r["source_id"] not in ids
              and r["payload"].get("conversation_id") in conversations]
    if owner and others:
        cur.execute(messenger_reads.query(cur, owner, """
            SELECT m.message_id,left(m.body,1200) AS body,md5(m.body) AS body_hash,
                   m.sent_at,m.sender_identity_id,m.outgoing,m.conversation_id,m.forwarded
            FROM @messages m JOIN messaging_accounts a USING(account_id)
            JOIN messaging_conversations c USING(account_id,conversation_id)
            WHERE a.user_email=%s AND m.message_id=ANY(%s) AND NOT m.deleted
              AND NOT c.analysis_excluded AND (c.kind<>'channel' OR a.provider IN ('teams','slack'))
              AND m.sent_at>%s AND m.sent_at<=now() ORDER BY m.sent_at DESC,m.message_id"""),
            (owner, others, requested))
        messages = cur.fetchall()
    return [
        m
        for m in messages + context.get("lookback", [])
        if m["conversation_id"] in conversations
        and m["sent_at"] > requested
        and m.get("forwarded") is False
        and actor_matches(cur, task, m)
    ]


def resolution_is_current(cur, owner, finding, batch):
    """A model verdict alone never suppresses a task: recheck its exact evidence."""
    resolution = finding.get("verified_resolution")
    if finding["kind"] != "task" or not resolution:
        return False
    if db.GRAPH_TASK_SCHEMA:
        cur.execute(messenger_reads.query(cur,owner,"SELECT FROM @messages WHERE message_id=%s"),(resolution["message_id"],))
        if cur.fetchone() is None:
            return False
    cur.execute(
        """SELECT m.*,md5(m.body) AS body_hash FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
        JOIN messaging_conversations c USING(account_id,conversation_id)
        WHERE m.message_id=%s AND a.user_email=%s AND NOT m.deleted
          AND NOT c.analysis_excluded AND (c.kind<>'channel' OR a.provider IN ('teams','slack')) FOR SHARE OF m,c""",
        (resolution["message_id"], owner),
    )
    message = cur.fetchone()
    if not message:
        return False
    requested, conversations = request_bounds(
        [r for r in batch if r["source_id"] in {e["source_id"] for e in finding["evidence"]}]
    )
    return bool(
        requested
        and message["sent_at"] > requested
        and message["sent_at"] <= datetime.now(message["sent_at"].tzinfo)
        and message["body_hash"] == resolution["body_hash"]
        and message["conversation_id"] in conversations
        and message["forwarded"] is False
        and actor_matches(cur, finding, message)
        and source_quote(resolution["quote"], message["body"])
    )
