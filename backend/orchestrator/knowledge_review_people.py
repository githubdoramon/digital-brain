"""Small, owner-visible contact neighborhoods for a saved identity question."""

from collections import defaultdict

import graph_archive_links
from observability import learning_activity
from search_normalization import normalize_search_text as normalize


def message_people(cur, owner, row):
    """Follow current message, reply and nearby sender links, never a whole group."""
    if not graph_archive_links.ENABLED:
        return []
    # Resolve exact graph endpoints. Keep both sides of the time index bounded
    # before doing any visibility checks or following identity links.
    neighbors = " UNION ALL ".join(
        f"""SELECT nearby.entity_id FROM original o CROSS JOIN LATERAL (
          SELECT s.entity_id FROM intelligence_sources s
          WHERE s.owner_email=o.owner_email AND s.kind='message'
            AND s.learning_context_id=o.learning_context_id
            AND (s.learning_at,s.source_id) {op} (o.learning_at,o.source_id)
            AND s.learning_at BETWEEN o.learning_at-interval '2 days' AND o.learning_at+interval '2 days'
            AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
          ORDER BY s.learning_at {order},s.source_id {order} LIMIT 3
        ) nearby"""
        for op, order in (("<", "DESC"), (">", "ASC"))
    )
    learning_activity.execute(
        cur,
        "review_message_people",
        f"""
        WITH original AS MATERIALIZED (
          SELECT s.source_id,s.owner_email,s.learning_context_id,s.learning_at,
                 m.account_id,m.conversation_id,m.message_id,m.resolved_reply,m.resolved_parent
          FROM intelligence_sources s CROSS JOIN LATERAL (
            SELECT account_id,conversation_id,message_id,resolved_reply,resolved_parent
            FROM graph_context_messages WHERE message_id=s.entity_id OFFSET 0
          ) m
          JOIN messaging_accounts a ON a.account_id=m.account_id AND a.user_email=s.owner_email
          WHERE s.owner_email=%s AND s.source_id=%s AND s.kind='message'
            AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
        ), neighbors AS MATERIALIZED ({neighbors}), endpoints AS (
          SELECT message_id,'sender' AS role FROM original
          UNION ALL SELECT resolved_reply,'reply_author' FROM original
          UNION ALL SELECT resolved_parent,'thread_author' FROM original
          UNION ALL SELECT entity_id,'nearby_speaker' FROM neighbors
        ), senders AS MATERIALIZED (
          SELECT DISTINCT m.sender_identity_id,m.account_id,e.role
          FROM original o CROSS JOIN endpoints e CROSS JOIN LATERAL (
            SELECT sender_identity_id,account_id FROM graph_reader_messages
            WHERE message_id=e.message_id AND account_id=o.account_id AND conversation_id=o.conversation_id
              AND outgoing IS FALSE AND forwarded IS FALSE OFFSET 0
          ) m WHERE e.message_id IS NOT NULL
        )
        SELECT DISTINCT c.contact_id,c.display_name,c.aliases,s.role
        FROM senders s CROSS JOIN LATERAL (
          SELECT contact_id FROM ({graph_archive_links.IDENTITY_LOOKUP}) i
          WHERE i.identity_id=s.sender_identity_id AND i.account_id=s.account_id AND NOT i.is_self OFFSET 0
        ) link JOIN contacts c ON c.contact_id=link.contact_id AND c.owner_email=%s
        ORDER BY c.contact_id,s.role
    """,
        (owner, row["source_id"], owner),
    )
    return cur.fetchall()


def ranked(links, names, source_words, claim_words):
    """Rank suggestions only. A link or claim is never evidence for a new fact."""
    reasons = defaultdict(set)
    people = {}
    for c in [*links, *names]:
        ident = c["contact_id"]
        people[ident] = c
        if c.get("role"):
            reasons[ident].add(c["role"])
        first = {
            parts[0]
            for n in [c.get("display_name"), *(c.get("aliases") or [])]
            if (parts := normalize(n).split())
        }
        if first & source_words:
            reasons[ident].add("source_name")
        if first & claim_words:
            reasons[ident].add("claim_name")

    def priority(ident):
        why = reasons[ident]
        return (
            "sender" not in why,
            not ("source_name" in why and "claim_name" in why),
            not ("event_participant" in why and why & {"claim_name", "source_name"}),
            "reply_author" not in why,
            "thread_author" not in why,
            "claim_name" not in why,
            "source_name" not in why,
            "event_participant" not in why,
            ident,
        )

    return [
        {**people[i], "reasons": sorted(reasons[i])} for i in sorted(reasons, key=priority)[:20]
    ]
