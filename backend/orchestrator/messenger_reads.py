"""Current authorized message heads and scoped links for native consumers."""

import db


def query(cur, owner, template):
    if not db.GRAPH_TASK_SCHEMA:
        return template.replace("@messages", "messaging_messages")
    cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))
    return template.replace("@messages", "graph_reader_messages")


def contact_scope(cur, owner, contact_ids):
    """Resolve the requested contacts to linked senders and their direct chats."""
    statement = query(cur, owner, """WITH identities AS MATERIALIZED (
        SELECT DISTINCT i.identity_id,i.account_id,i.external_id
        FROM unnest(%s::text[]) requested(contact_id)
        JOIN graph_node_origins contact
          ON contact.relation='contacts' AND contact.row_key=jsonb_build_array(requested.contact_id)
        CROSS JOIN LATERAL (
            SELECT subject_id FROM graph_readable_binary
            WHERE object_id=contact.node_id AND predicate='RESOLVES_TO' OFFSET 0
        ) link
        JOIN graph_node_origins origin ON origin.node_id=link.subject_id AND origin.relation='messaging_identities'
        JOIN messaging_identities i ON i.identity_id=origin.row_key->>0
        JOIN messaging_accounts a USING(account_id) WHERE a.user_email=%s
    )
    SELECT ARRAY(SELECT identity_id FROM identities) AS senders,
           ARRAY(SELECT c.conversation_id FROM identities i JOIN messaging_conversations c
                 ON c.account_id=i.account_id AND c.kind='direct' AND
                 (c.external_id=i.external_id OR (
                    right(i.external_id,11)='@slack.user' AND EXISTS (
                      SELECT FROM messaging_sources s WHERE s.account_id=c.account_id AND s.archive_chat=c.external_id
                        AND i.external_id=split_part(s.source_key,'/',1)||'/'||(s.source_metadata->>'peer')||'@slack.user'
                    )
                 ))) AS chats""")
    cur.execute(statement, (contact_ids, owner))
    result = cur.fetchone()
    return result["senders"], result["chats"]


def message_counts(cur, owner, provider, conversation_ids=None):
    """Count readable heads using the same access check as the message reader."""
    statement = query(cur, owner, """WITH candidates AS (
        SELECT m.conversation_id,o.node_id,
               row_number() OVER (PARTITION BY m.conversation_id ORDER BY o.node_id) AS position
        FROM messaging_current_messages m
        JOIN messaging_accounts a USING(account_id)
        JOIN graph_node_origins o ON o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
        WHERE a.user_email=%s AND a.provider=%s AND NOT m.provisional_sender
          AND (%s::text[] IS NULL OR m.conversation_id=ANY(%s))
    ), batches AS (
        SELECT conversation_id,count(*) AS total,array_agg(node_id) AS roots
        FROM candidates GROUP BY conversation_id,(position-1)/512
    )
    SELECT conversation_id,sum(
        CASE WHEN graph_can_read_nodes(roots) THEN total
        ELSE (SELECT count(*) FROM graph_readable_roots(roots))
        END
    )::bigint AS visible
    FROM batches GROUP BY conversation_id""")
    # A fully readable batch shares the dependency walk across messages. If any
    # dependency denies access, count the readable subset in one traversal.
    cur.execute(statement, (owner, provider, conversation_ids, conversation_ids))
    return {row["conversation_id"]: row["visible"] for row in cur.fetchall()}


def canonical_id(cur, mid):
    if db.GRAPH_TASK_SCHEMA and mid:
        cur.execute("SELECT current_id FROM messaging_message_redirects WHERE old_id=%s", (mid,))
        row = cur.fetchone()
        if row:
            return row["current_id"]
    return mid
