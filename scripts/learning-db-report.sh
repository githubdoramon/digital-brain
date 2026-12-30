#!/bin/sh
set -eu
# Stream over SSH or run locally on the Compose host.
docker exec -i -w /app -e REPORT_OWNER="${REPORT_OWNER:-}" mem-orchestrator python - <<'PY'
import os, json, logging, sys, contextlib
logging.disable(logging.CRITICAL)
out = sys.stdout
def emit(label, data):
    print(label, json.dumps(data, default=str), file=out, flush=True)

def visit(node, level=0):
    keys = ("Node Type","Relation Name","Index Name","Join Type","Plan Rows","Actual Rows",
            "Actual Loops","Rows Removed by Filter","Rows Removed by Join Filter","Shared Hit Blocks",
            "Shared Read Blocks","Temp Read Blocks","Temp Written Blocks","I/O Read Time","Sort Method")
    emit("  "*level+"node", {k:node[k] for k in keys if k in node and node[k] != 0})
    for child in node.get("Plans", []):
        visit(child, level+1)

class Capture:
    rowcount = 0
    def __init__(self):
        self.calls = []
    def execute(self, sql, args):
        self.calls.append((sql,args))
    def fetchall(self):
        return []

# Only substitute the exact previous reply join. Everything else, including
# the account and graph visibility predicates, stays in the deployed query.
previous_reply = """        JOIN graph_structure edge ON edge.object_id=o.node_id AND edge.predicate='REPLY_TO'
        JOIN graph_node_origins reply ON reply.node_id=edge.basis_id AND reply.relation='messaging_messages'
        JOIN intelligence_sources x ON x.kind='message' AND x.entity_id=reply.row_key->>0
        WHERE s.kind='message' AND o.relation='messaging_messages' AND o.row_key=jsonb_build_array(s.entity_id)
          AND x.owner_email=w.user_email AND x.observed_at>w.checked_at AND x.duplicate_of_source_id IS NULL
          AND knowledge_source_learnable(x.payload) OFFSET 0
"""
indexed_reply = """        JOIN graph_structure edge ON edge.object_id=o.node_id AND edge.predicate='REPLY_TO'
        -- Resolve the JSON key once per edge, then probe intelligence_sources_entity.
        -- Keep both boundaries so the planner cannot move equality to a join
        -- filter and scan all sources for each reply under row security.
        CROSS JOIN LATERAL (
          SELECT r.node_id,r.row_key->>0 AS entity_id FROM graph_node_origins r
          WHERE r.node_id=edge.basis_id AND r.relation='messaging_messages' OFFSET 0
        ) reply
        CROSS JOIN LATERAL (
          SELECT src.source_id FROM intelligence_sources src
          WHERE src.kind='message' AND src.entity_id=reply.entity_id
            AND src.owner_email=w.user_email AND src.observed_at>w.checked_at
            AND src.duplicate_of_source_id IS NULL AND knowledge_source_learnable(src.payload) OFFSET 0
        ) x
        WHERE s.kind='message' AND o.relation='messaging_messages' AND o.row_key=jsonb_build_array(s.entity_id)
        OFFSET 0
"""

def run():
    import db, knowledge_waits, intelligence_graph, knowledge_routing, learning_ownership, intelligence
    emit("identity_review",knowledge_routing.configuration())
    with db.get_conn(options="-c default_transaction_read_only=on -c statement_timeout=15000 -c lock_timeout=1000 -c jit=off",
                     connect_timeout=5) as conn, conn.cursor() as c:
        def rows(label, sql, args=None):
            try:
                with conn.transaction():
                    c.execute(sql,args)
                    emit(label,c.fetchall())
            except Exception as e:
                emit(label, [type(e).__name__,getattr(e,"sqlstate",None)])
        rows("settings","""SELECT name,setting,unit FROM pg_settings WHERE name IN
            ('server_version','shared_buffers','work_mem','effective_cache_size','track_io_timing',
             'random_page_cost','max_parallel_workers_per_gather','transaction_read_only')""")
        rows("database","""SELECT now(),pg_database_size(datname) bytes,stats_reset,blks_read,blks_hit,
            temp_bytes,deadlocks,blk_read_time FROM pg_stat_database WHERE datname=current_database()""")
        rows("sessions","""SELECT state,wait_event_type,wait_event,count(*),max(now()-query_start) FILTER
            (WHERE state='active') oldest_active FROM pg_stat_activity WHERE datname=current_database() GROUP BY 1,2,3""")
        rows("tables","""SELECT t.relname,n_live_tup,n_dead_tup,seq_scan,seq_tup_read,idx_scan,
            last_autoanalyze,last_analyze,last_autovacuum,heap_blks_read,heap_blks_hit,idx_blks_read,
            pg_total_relation_size(t.relid) bytes FROM pg_stat_user_tables t JOIN pg_statio_user_tables i USING(relid)
            WHERE t.schemaname IN ('brain','brain_graph') AND t.relname ~ '^(graph_|intelligence_|knowledge_|messaging_)'
            ORDER BY bytes DESC""")
        rows("indexes","""SELECT relname,indexrelname,idx_scan,idx_tup_read,indisvalid FROM pg_stat_user_indexes
            JOIN pg_index USING(indexrelid) WHERE schemaname IN ('brain','brain_graph') AND relname IN
            ('knowledge_waits','knowledge_learning','intelligence_sources','graph_structure','graph_node_origins',
             'intelligence_proposals','graph_embedded_references','graph_record_citations') ORDER BY 1,2""")
        owner=os.getenv("REPORT_OWNER")
        if not owner:
            c.execute("SELECT user_email FROM intelligence_state LIMIT 2")
            owners=c.fetchall()
            if len(owners)!=1:
                emit("owner_required",True)
                return
            owner=owners[0]["user_email"]
        db.bind_graph_owner(c,owner)
        rows("waits","SELECT count(*) claims,count(wake) signalled FROM knowledge_waits WHERE user_email=%s",(owner,))
        jobs=learning_ownership.recorded_jobs_sql(indexed=bool(db.GRAPH_TASK_SCHEMA))
        rows("jobs",f"SELECT historical,status,count(*) FROM ({jobs}) receipts GROUP BY 1,2",{"owner":owner})
        active="f.user_email=%s AND NOT f.knowledge_only AND "+intelligence.outstanding_failure_sql()
        rows("failures",f"SELECT review,next_attempt_at IS NULL paused,count(*) FROM intelligence_failures f WHERE {active} GROUP BY 1,2",(owner,))
        rows("failure_groups",f"""SELECT review,knowledge_only, next_attempt_at IS NULL paused,
            CASE WHEN error_code IN ('output_exhausted','invalid_subject','invalid_evidence','invalid_schema',
              'analysis_failed','context_length_exceeded','output_degenerate','database_wait','invalid_request',
              'invalid_contact_change') THEN error_code ELSE 'other' END reason, count(*)
            FROM intelligence_failures f WHERE {active} GROUP BY 1,2,3,4""",(owner,))
        def plan(label, sql, args):
            try:
                with conn.transaction():
                    c.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) "+sql,args)
                    p=c.fetchone()["QUERY PLAN"][0]
                    emit(label,{k:p.get(k) for k in ("Planning Time","Execution Time")})
                    visit(p["Plan"])
            except Exception as e:
                emit(label,[type(e).__name__,getattr(e,"sqlstate",None)])
        cap=Capture()
        knowledge_waits.revisit(cap,owner)
        sql,args=cap.calls[0]
        prefix,sep,_=sql.partition("UPDATE knowledge_waits")
        if sep and "grouped AS" in prefix and "graph_structure" in prefix:
            plan("wait_match_read_only",prefix+"SELECT * FROM grouped",args[:1])
            if prefix.count(previous_reply)==1:
                revised=prefix.replace(previous_reply,indexed_reply)
                plan("wait_indexed_reply",revised+"SELECT * FROM grouped",args[:1])
            else:
                emit("indexed_reply_already_present",indexed_reply in prefix)
            # Local SQL generation only. Compare the same revision and neighbor
            # searches with the graph reply branch omitted, keeping owner scope.
            from unittest.mock import patch
            basic=Capture()
            with patch.object(knowledge_waits.archive,"ENABLED",False):
                knowledge_waits.revisit(basic,owner)
            base=basic.calls[0][0].partition("UPDATE knowledge_waits")[0]
            if "graph_structure" not in base and "grouped AS" in base:
                plan("wait_without_reply_branch",base+"SELECT * FROM grouped",args[:1])
        else:
            emit("wait_sql_changed",True)
        cap=Capture()
        intelligence_graph.related_proposals(cap,owner,"meeting | project",["diagnostic"])
        plan("proposal_synthetic_search",*cap.calls[0])
        conn.rollback()
        emit("finished",True)

with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
    try:
        run()
    except Exception as e:
        emit("failed",[type(e).__name__,getattr(e,"sqlstate",None)])
        sys.exit(1)
PY
