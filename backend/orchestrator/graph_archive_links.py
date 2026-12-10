"""Archive owner boundaries and current graph identity projections."""

from graph_task_link_reads import GRAPH as ENABLED

IDENTITIES = "graph_identity_records" if ENABLED else "messaging_identities"
HISTORY = "graph_identity_history" if ENABLED else "messaging_identity_links"
READ_LOCK = "" if ENABLED else " FOR SHARE"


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
