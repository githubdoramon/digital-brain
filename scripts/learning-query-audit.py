"""Stream into the orchestrator with docker exec -i -w /app mem-orchestrator python -.

Run a bounded read-only sample in a separate process. No results, SQL, filter
expressions, error messages or parameters belong in the shareable report.
"""
import contextlib
import json
import logging
import os
import sys
import time
from unittest.mock import patch

OUTPUT = sys.stdout


def emit(operation, **fields):
    print(json.dumps(dict(operation=operation, **fields)), file=OUTPUT, flush=True)


def scans(conn):
    # Per-transaction counters include SQL hidden inside PL/pgSQL functions.
    return {r["relname"]: (r["seq_scan"], r["seq_tup_read"]) for r in conn.execute(
        """SELECT relname,seq_scan,seq_tup_read FROM pg_stat_xact_user_tables
           WHERE schemaname IN ('brain','brain_graph') AND seq_scan>0"""
    ).fetchall()}


def plan_summary(node):
    if node["Node Type"] in ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
        yield {k: node[k] for k in ("Node Type", "Relation Name", "Index Name", "Actual Loops",
                                    "Rows Removed by Filter", "Actual Rows", "Shared Read Blocks") if k in node}
    for child in node.get("Plans", []):
        yield from plan_summary(child)


def measure(cur, name, statement, params=None):
    conn = cur.connection
    before = scans(conn)
    start = time.monotonic()
    try:
        cur.execute(statement, params)
    except Exception as exc:
        emit(name, error=type(exc).__name__, sqlstate=getattr(exc, "sqlstate", None))
        raise
    elapsed = round(1000 * (time.monotonic() - start), 2)
    delta = {}
    for table, (count, rows) in scans(conn).items():
        n, r = before.get(table, (0, 0))
        if count > n:
            delta[table] = [count-n, rows-r]
    emit(name, ms=elapsed, scans_and_rows=delta)
    # Repeat only costly reads, with no plan expressions exported.
    if elapsed >= 200 or any(n >= 100 or r >= 100000 for n, r in delta.values()):
        try:
            with conn.transaction():
                p = conn.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + statement,
                                 params).fetchone()["QUERY PLAN"][0]
                emit(name, repeat_ms=p["Execution Time"], scans=list(plan_summary(p["Plan"])))
        except Exception as exc:
            emit(name, plan_error=type(exc).__name__)
    return cur


def run():
    import db
    import graph_saved_waits
    import intelligence
    import intelligence_reanalysis
    import knowledge
    import messenger_reads
    from observability import learning_activity

    with db.get_conn(connect_timeout=5) as conn, conn.cursor() as cur:
        if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "on":
            raise RuntimeError("read-only connection required")
        owner = os.getenv("REPORT_OWNER")
        if not owner:
            owners = conn.execute("SELECT user_email FROM intelligence_state LIMIT 2").fetchall()
            if len(owners) != 1:
                emit("owner_required")
                return
            owner = owners[0]["user_email"]
        db.bind_graph_owner(cur, owner)
        conn.execute("SELECT set_config('brain.request_owner',%s,true)", (owner,))
        emit("audit", track_counts=conn.execute("SHOW track_counts").fetchone()["track_counts"])

        @contextlib.contextmanager
        def probe(name):
            try:
                with conn.transaction():
                    yield
            except Exception as exc:
                emit(name, error=type(exc).__name__, sqlstate=getattr(exc, "sqlstate", None))

        class NamedCursor:
            def __init__(self, label):
                self.label = label
                self.i = 0

            def execute(self, sql, args=None):
                if "set_config(" in sql:
                    return cur.execute(sql, args)
                self.i += 1
                return measure(cur, f"{self.label}_{self.i}", sql, args)

            def __getattr__(self, key):
                return getattr(cur, key)

        with probe("saved_wait"):
            row = conn.execute("""SELECT w.knowledge_id FROM graph_saved_waits w
                JOIN graph_claim_rows k USING(knowledge_id) WHERE k.user_email=%s
                AND w.question_node IS NOT NULL AND k.deleted_at IS NULL LIMIT 1""", (owner,)).fetchone()
            if row:
                graph_saved_waits.packet(NamedCursor("saved_wait"), owner, row["knowledge_id"])
            else:
                emit("saved_wait", skipped=True)
        with probe("proposal_reanalysis"):
            row = conn.execute("""SELECT proposal_id FROM intelligence_proposals WHERE user_email=%s
                ORDER BY (status='pending') DESC,created_at DESC LIMIT 1""", (owner,)).fetchone()
            if row:
                intelligence_reanalysis._current_sources(NamedCursor("proposal_reanalysis"), owner, row["proposal_id"])
            else:
                emit("proposal_reanalysis", skipped=True)
        with probe("contact_scope"):
            ids = conn.execute("""SELECT DISTINCT o.row_key->>0 AS id FROM graph_node_origins o
                JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
                WHERE s.owner_email=%s AND o.relation='contacts' LIMIT 5""", (owner,)).fetchall()
            if ids:
                messenger_reads.contact_scope(NamedCursor("contact_scope"), owner, [i["id"] for i in ids])
            else:
                emit("contact_scope", skipped=True)

        # Borrow the same scoped transaction for all context sections. Skip
        # validation locks as this rehearsal never applies a model decision.
        def borrow():
            return contextlib.nullcontext(conn)

        current = intelligence._current
        with probe("context"), patch.object(intelligence, "get_conn", borrow), \
                patch.object(knowledge, "get_conn", borrow), patch.object(learning_activity, "execute", measure), \
                patch.object(intelligence, "_current", lambda c, r, o: current(c, r, o, lock=False)):
            batch = conn.execute("""SELECT s.*,0 AS part,s.source_id::text||':0' AS ref,
                left(s.payload->>'text',1200) AS text FROM intelligence_sources s
                WHERE s.owner_email=%s AND s.kind='message' AND s.duplicate_of_source_id IS NULL
                AND knowledge_source_learnable(s.payload) AND s.payload->>'text' IS NOT NULL
                ORDER BY source_id DESC LIMIT 6""", (owner,)).fetchall()
            if batch:
                intelligence.context_for(owner, batch, work_graph=True)
            else:
                emit("context", skipped=True)
        conn.rollback()
        emit("finished")


if __name__ == "__main__":
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=6000 -c lock_timeout=1000 -c jit=off"
    logging.disable(logging.CRITICAL)
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            run()
        except Exception as exc:
            emit("failed", error=type(exc).__name__, sqlstate=getattr(exc, "sqlstate", None))
            sys.exit(1)
