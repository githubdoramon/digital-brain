"""Archive owner boundaries and current graph identity projections."""

from graph_task_link_reads import GRAPH as ENABLED

IDENTITIES = "graph_identity_records" if ENABLED else "messaging_identities"
HISTORY = "graph_identity_history" if ENABLED else "messaging_identity_links"
READ_LOCK = "" if ENABLED else " FOR SHARE"

# Exact identity lookups can start at the native key before resolving graph links.
IDENTITY_LOOKUP = """
    SELECT i.*,c.row_key->>0 AS contact_id,link.qualifiers->>'link_origin' AS link_origin
    FROM messaging_identities i
    JOIN LATERAL (
        SELECT o.node_id FROM graph_node_origins o
        WHERE o.relation='messaging_identities' AND o.row_key=jsonb_build_array(i.identity_id)
          AND graph_can_read_nodes(ARRAY[o.node_id]) OFFSET 0
    ) source ON true
    LEFT JOIN LATERAL (
        SELECT object_id,qualifiers FROM graph_readable_binary
        WHERE subject_id=source.node_id AND predicate='RESOLVES_TO' OFFSET 0
    ) link ON true
    LEFT JOIN graph_node_origins c ON c.node_id=link.object_id AND c.relation='contacts'
"""

def bind_owner(cur, owner):
    if ENABLED:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))


def bind_account(cur, account):
    if ENABLED:
        cur.execute(
            "SELECT set_config('brain.graph_viewer',user_email,true) FROM messaging_accounts WHERE account_id=%s",
            (account,),
        )
        if cur.rowcount != 1:
            raise ValueError("archive account unavailable")
