"""Current authorized message heads and scoped links for native consumers."""

import db


def query(cur, owner, template):
    if not db.GRAPH_TASK_SCHEMA:
        return template.replace("@messages", "messaging_messages")
    cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))
    return template.replace("@messages", "graph_reader_messages")


def canonical_id(cur, mid):
    if db.GRAPH_TASK_SCHEMA and mid:
        cur.execute("SELECT current_id FROM messaging_message_redirects WHERE old_id=%s", (mid,))
        row = cur.fetchone()
        if row:
            return row["current_id"]
    return mid
