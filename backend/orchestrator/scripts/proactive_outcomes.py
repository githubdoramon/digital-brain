"""Owner-only, aggregate audit of recorded outcomes for scheduled intelligence.

Run inside the orchestrator with python -m scripts.proactive_outcomes. No models,
source text, person identifiers or proposal payloads are exported.
"""

import contextlib
import json
import logging
import sys

import db
import graph_projects

# Match graph_proposals visibility (0132), batching the proposal, target,
# current decisions and citation roots. Never decode payloads to count them.
_VISIBLE = """
    WITH candidates AS MATERIALIZED (
        SELECT p.kind,p.created_at,p.status,p.payload->>'work_basis' AS basis,
               p.payload->>'assignee_kind' AS actor,o.node_id AS proposal_node,
               target.row_key->>0 AS accepted_id,
               array_remove(ARRAY[o.node_id,link.target_node],NULL)||d.required AS roots
        FROM intelligence_proposals p
        JOIN graph_node_origins o ON o.relation='intelligence_proposals'
           AND o.row_key=jsonb_build_array(p.proposal_id)
        LEFT JOIN graph_proposal_targets link ON link.proposal_node=o.node_id
        LEFT JOIN graph_node_origins target ON target.node_id=link.target_node AND target.relation='todos'
        CROSS JOIN LATERAL (
            SELECT array_agg(h.decision_node)||array_agg(c.source_id)
                   FILTER (WHERE c.source_id IS NOT NULL) AS required
            FROM graph_proposal_decisions h LEFT JOIN graph_record_citations c ON c.record_id=h.decision_node
            WHERE h.proposal_node=o.node_id AND h.replaced_at IS NULL
        ) d
        WHERE p.user_email=%s AND p.user_email=graph_session_owner()
          AND (p.created_at>=now()-interval '30 days' OR p.status='pending')
    ), visible AS MATERIALIZED (
        SELECT node_id FROM graph_readable_roots(ARRAY(SELECT DISTINCT unnest(roots) FROM candidates))
    )
    SELECT * FROM candidates c WHERE NOT EXISTS (
        SELECT FROM unnest(c.roots) root(id) WHERE NOT EXISTS (SELECT FROM visible WHERE node_id=root.id)
    )
"""


def outcomes(cur, owner):
    visible = (
        _VISIBLE
        if db.GRAPH_TASK_SCHEMA
        else """
        SELECT kind,created_at,status,payload->>'work_basis' AS basis,payload->>'assignee_kind' AS actor,accepted_id
        FROM intelligence_proposals WHERE user_email=%s
          AND (created_at>=now()-interval '30 days' OR status='pending')
    """
    )
    cur.execute(
        f"""WITH cohort AS MATERIALIZED ({visible})
        SELECT c.kind,c.status,c.basis,c.actor,count(*) FILTER (WHERE c.created_at>=now()-interval '30 days') AS recent,
          count(*) FILTER (WHERE c.status='pending' AND c.created_at<now()-interval '7 days') AS aging,
          count(*) FILTER (WHERE t.status='completed' AND c.created_at>=now()-interval '30 days') AS done
        FROM cohort c LEFT JOIN todos t ON c.kind='task' AND c.status='accepted'
          AND t.todo_id=c.accepted_id AND t.analysis_owner=%s
        GROUP BY c.kind,c.status,c.basis,c.actor ORDER BY c.kind,c.status""",
        (owner, owner),
    )
    report = {
        "created_last_30_days": {},
        "pending_over_7_days": {},
        "accepted_tasks_now_completed": 0,
        "tasks_by_review": {},
        "tasks_by_assignee": {},
    }
    for row in cur.fetchall():
        kind, status = row["kind"], row["status"]
        if kind not in (
            "task",
            "project",
            "task_change",
            "contact_change",
            "project_link",
            "event",
        ):
            kind = "other"
        if status not in ("accepted", "dismissed", "expired", "pending"):
            status = "other"
        if row["recent"]:
            counts = report["created_last_30_days"].setdefault(kind, {})
            counts[status] = counts.get(status, 0) + row["recent"]
            if kind == "task":
                basis = (
                    row["basis"]
                    if row["basis"] in ("owner_task", "tracked_dependency")
                    else "unclassified"
                )
                tasks = report["tasks_by_review"].setdefault(basis, {})
                tasks[status] = tasks.get(status, 0) + row["recent"]
                actor = {"user": "owner", "contact": "other", "identity": "other"}.get(
                    row["actor"], "unknown"
                )
                actors = report["tasks_by_assignee"].setdefault(actor, {})
                actors[status] = actors.get(status, 0) + row["recent"]
        if row["aging"]:
            aging = report["pending_over_7_days"]
            aging[kind] = aging.get(kind, 0) + row["aging"]
        report["accepted_tasks_now_completed"] += row["done"]
    cur.execute(
        f"""SELECT count(DISTINCT todo_id) AS n FROM {graph_projects.TASK_EVIDENCE}
            WHERE user_email=%s AND action='completed' AND recorded_at>=now()-interval '30 days'""",
        (owner,),
    )
    report["tasks_with_completion_evidence_last_30_days"] = cur.fetchone()["n"]
    return report


def opportunities(cur, owner):
    """Audit the available evidence at proposal time. A later turn is not proof of completion."""
    cur.execute(
        f"""
WITH cohort AS MATERIALIZED ({_VISIBLE}), task AS MATERIALIZED (
      select proposal_node,status,actor,created_at from cohort where kind='task' and created_at>=now()-interval '30 days'
    ), citations AS MATERIALIZED (
      select t.*,s.source_id,s.kind,s.observed_at,s.payload->>'conversation_id' as conversation,
         (s.payload->>'sent_at')::timestamptz as sent_at,(s.payload->>'outgoing')::boolean as outgoing
      from task t join graph_proposal_decisions d on d.proposal_node=t.proposal_node and d.replaced_at is null and d.role='evidence'
      join graph_record_citations c on c.record_id=d.decision_node
      join intelligence_sources s on s.source_id=(c.passage->>'source_id')::bigint and s.owner_email=%s
      where s.observed_at<=t.created_at
    ), possible AS MATERIALIZED (
      select s.source_id,s.observed_at,p.processed_at,s.payload->>'conversation_id' as conversation,
       (s.payload->>'sent_at')::timestamptz as sent_at,(s.payload->>'outgoing')::boolean as outgoing
      from intelligence_sources s join intelligence_processed p on p.source_id=s.source_id and p.part=0 and p.user_email=s.owner_email
      where s.owner_email=%s and s.kind='message' and not s.historical and s.observed_at>=now()-interval '30 days'
      and p.skip_reason is null and s.payload->>'text' <> ''
      and not (s.payload @> '{{"deleted":true}}' or s.payload @> '{{"excluded":true}}') and s.payload @> '{{"original_known":true,"forwarded":false}}'
      and (s.payload->>'conversation_id') in (select conversation from citations)
    ), relevant AS MATERIALIZED (
      select p.* from possible p where exists (
        select from citations c where c.conversation=p.conversation and p.observed_at<=c.created_at
          and p.sent_at<=c.created_at and ((p.outgoing and p.sent_at>c.sent_at)
              or (p.outgoing=c.outgoing and p.sent_at>=c.created_at-interval '2 days'))
      )
    ), candidates AS MATERIALIZED (
      select p.*,o.node_id from relevant p join graph_node_origins o on o.relation='intelligence_sources'
        and o.row_key=jsonb_build_array(p.source_id::text)
    ), turns AS MATERIALIZED (
      select c.* from candidates c join graph_readable_roots(array(select node_id from candidates)) v using(node_id)
    ), controls AS MATERIALIZED (
      -- Match on original conversation, direction and decision cutoff. These
      -- are ungraded alternatives, never automatically labelled negatives.
      select distinct on (c.proposal_node) c.proposal_node,v.source_id
      from citations c join turns v using(conversation,outgoing)
      where v.processed_at<=c.created_at and v.observed_at<=c.created_at and v.sent_at<=c.created_at
        and v.sent_at>=c.created_at-interval '2 days'
        and not exists(select from citations x where x.source_id=v.source_id)
      order by c.proposal_node,v.sent_at desc,v.source_id desc
    ), by_proposal AS (
      select t.proposal_node,t.status,t.actor,t.created_at,min(c.observed_at) first_seen,
      bool_or(c.outgoing) spoken,bool_or(c.kind='message') message,
      bool_or(exists(select from turns v where v.conversation=c.conversation and v.outgoing
        and v.sent_at>c.sent_at and v.observed_at<=t.created_at and v.sent_at<=t.created_at
        and not exists(select from citations cc where cc.proposal_node=t.proposal_node and cc.source_id=v.source_id))) later
      from task t left join citations c using(proposal_node) group by 1,2,3,4
    ) select status,case when actor='user' then 'owner' when actor in ('identity','contact') then 'other' else 'unknown' end actor,
       count(*) proposals,count(*) filter(where message) with_messages,
       count(*) filter(where later) later_owner_turn_available,
       count(distinct controls.source_id) matched_uncited_turns,
       count(*) filter(where message and not spoken) no_owner_turn_cited,
       count(*) filter(where first_seen<created_at-interval '2 days') aged
       from by_proposal left join controls using(proposal_node) group by 1,2 order by 1,2
        """,
        (owner, owner, owner),
    )
    return cur.fetchall()


def followups(cur, owner):
    cur.execute(
        """SELECT count(*) FILTER (WHERE ready_at IS NOT NULL) queued,
           count(*) FILTER (WHERE lease_until>now()) running,
           count(*) FILTER (WHERE attempts>=3 AND outcome='failed') paused,
           count(*) FILTER (WHERE reviewed_at>=now()-interval '24 hours') reviewed_targets_24h,
           count(*) FILTER (WHERE reviewed_at>=now()-interval '24 hours'
               AND outcome='tasks_completed') tasks_completed_24h,
           (SELECT count(*) FROM intelligence_work_arrivals WHERE user_email=%s) arrivals
        FROM intelligence_work_watch WHERE user_email=%s""",
        (owner, owner),
    )
    return cur.fetchone()


def main():
    logging.disable(logging.CRITICAL)
    with (
        contextlib.redirect_stdout(sys.stderr),
        db.get_conn(
            options="-c default_transaction_read_only=on -c statement_timeout=8000 -c lock_timeout=1000 -c jit=off",
            connect_timeout=6,
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT owner_email FROM graph_installation_owner")
        owner = cur.fetchone()["owner_email"]
        db.bind_graph_owner(cur, owner)
        report = outcomes(cur, owner)
        if db.GRAPH_TASK_SCHEMA:
            report["opportunity_evidence"] = opportunities(cur, owner)
            if cur.execute("SELECT to_regclass('intelligence_work_watch') AS relation").fetchone()[
                "relation"
            ]:
                report["followup"] = followups(cur, owner)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
