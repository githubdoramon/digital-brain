"""Bounded current-evidence paths. Callers provide an authenticated viewer and a typed start."""

from collections import deque

import db
from graph_projects import bind


def walk(owner, kind, node, predicates=(), *, depth=2, fanout=8, limit=40):
    """Expand permitted paths in one snapshot, keeping each step's evidence basis."""
    if not owner or not db.GRAPH_TASK_SCHEMA:
        return {"paths": [], "truncated": False}
    if not 1 <= depth <= 3 or not 1 <= fanout <= 20 or not 1 <= limit <= 100:
        raise ValueError("invalid graph traversal budget")
    if len(predicates) > 32:
        raise ValueError("too many predicates")
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        bind(cur, owner)
        cur.execute("SELECT graph_read_node(%s,%s) AS node_id", (kind, node))
        if cur.fetchone()["node_id"] is None:
            return {"paths": [], "truncated": False}
        frontier = deque([(node, (node,), [])])
        paths = []
        truncated = False
        while frontier:
            current, visited, path = frontier.popleft()
            cur.execute(
                "SELECT * FROM graph_neighbors(%s,%s,%s,%s)",
                (current, list(visited), list(predicates), fanout + 1),
            )
            steps = cur.fetchall()
            if len(steps) > fanout:
                truncated = True
            for step in steps[:fanout]:
                if len(paths) == limit:
                    return {"paths": paths, "truncated": True}
                extended = [*path, step]
                paths.append(extended)
                if len(extended) < depth:
                    frontier.append((step["next_id"], (*visited, step["next_id"]), extended))
        return {"paths": paths, "truncated": truncated}
