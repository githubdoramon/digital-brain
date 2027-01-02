"""Contain lost access inside one private trial. Never drop source erasure receipts."""

from collections import Counter
from time import monotonic

from fastapi import HTTPException

import project_brief_evidence as evidence
from observability import learning_activity
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def references(pins):
    refs = set()
    for pin in pins:
        for key in ("ref", "subject"):
            if pin.get(key):
                refs.add(pin[key])
        for citation in pin.get("citations", []):
            if citation.get("source_id"):
                refs.add(f"source:{citation['source_id']}")
    return refs


def unavailable(cur, tid, *, nodes=None):
    """Same authority as brief reads. Expand once for the batch, attribute by input."""
    if nodes is not None and not nodes:
        return []
    subset = "AND node_id=ANY(%s::bigint[])" if nodes is not None else ""
    learning_activity.execute(
        cur,
        "proactive_validate_inputs" if nodes is None else "proactive_validate_packets",
        f"""WITH pinned AS MATERIALIZED (
          SELECT node_id,source_id,context_only FROM project_brief_inputs
          WHERE trial_id=%s AND withheld_reason IS NULL {subset}
        ), deps AS MATERIALIZED (
          SELECT p.node_id,p.node_id AS dependency FROM pinned p
            WHERE source_id IS NULL AND NOT context_only
          UNION ALL
          SELECT p.node_id,d.input_id FROM pinned p CROSS JOIN LATERAL graph_inputs_for(p.node_id) d
            WHERE p.source_id IS NOT NULL OR p.context_only
        ), denied AS MATERIALIZED (
          SELECT DISTINCT dependency FROM deps EXCEPT
          SELECT node_id FROM graph_readable_roots(ARRAY(SELECT DISTINCT dependency FROM deps))
        ), problems AS (
          SELECT p.*,CASE
            WHEN p.source_id IS NOT NULL AND NOT coalesce({evidence.RETAINED_SOURCE.format(node="p.node_id")},false)
              THEN CASE WHEN n.node_id IS NULL THEN 'missing_source'
                        WHEN n.erased_at IS NOT NULL THEN 'erased_source'
                        WHEN n.retired_at IS NOT NULL THEN 'retired_source'
                        WHEN NOT EXISTS (SELECT FROM graph_structure WHERE basis_id=p.node_id
                          AND predicate='SOURCE_RECORD') THEN 'missing_source_record'
                        ELSE 'source_access' END
            WHEN p.context_only AND NOT {evidence.ASSISTANT_CONTEXT_READABLE.format(node="p.node_id")}
              THEN 'assistant_context'
            END reason FROM pinned p LEFT JOIN graph_nodes n USING(node_id)
        ), failures AS MATERIALIZED (
          SELECT DISTINCT ON (p.node_id) p.node_id,p.source_id,p.context_only,
             coalesce(p.reason,'dependency') AS reason,
             CASE WHEN p.reason IS NULL THEN d.dependency END AS dependency
          FROM problems p LEFT JOIN (deps d JOIN denied USING(dependency)) ON d.node_id=p.node_id
          WHERE p.reason IS NOT NULL OR d.dependency IS NOT NULL
          ORDER BY p.node_id,d.dependency
        ) SELECT f.*,CASE WHEN f.context_only THEN 'assistant' ELSE coalesce(s.kind,'record') END kind
          FROM failures f LEFT JOIN intelligence_sources s ON s.source_id=f.source_id""",
        (tid,) if nodes is None else (tid, list(nodes)),
    )
    rows = cur.fetchall()
    denied = {r["dependency"] for r in rows if r["dependency"] is not None}
    if denied:
        causes = dependency_causes(cur, denied)
        for row in rows:
            if row["dependency"] is not None:
                row.update(causes.get(row["dependency"], {"reason": "upstream_dependency"}))
    return rows


def dependency_causes(cur, denied):
    """Explain only roots the canonical graph reader has already denied."""
    cur.execute(
        """WITH RECURSIVE required(root,id) AS (
          SELECT id,id FROM unnest(%s::bigint[]) id
          UNION SELECT r.root,d.input_id FROM required r CROSS JOIN LATERAL graph_inputs_for(r.id) d
        ), causes AS MATERIALIZED (
          SELECT r.root,r.id AS dependency,n.kind AS dependency_kind,CASE
            WHEN n.node_id IS NULL THEN 'missing_dependency'
            WHEN n.erased_at IS NOT NULL THEN 'erased_dependency'
            WHEN n.retired_at IS NOT NULL THEN 'retired_dependency'
            WHEN m.deleted THEN 'deleted_message'
            WHEN m.provisional_sender THEN 'provisional_sender'
            WHEN m.revision_conflict THEN 'revision_conflict'
            WHEN m.head_conflict THEN 'head_conflict'
            WHEN EXISTS(SELECT FROM messaging_message_redirects WHERE old_id=m.message_id) THEN 'merged_message'
            WHEN c.analysis_excluded THEN 'excluded_conversation'
            WHEN EXISTS(SELECT FROM graph_output_holds WHERE output_id=r.id) THEN 'held_output'
            WHEN NOT n.current_eligible THEN 'ineligible_dependency'
            WHEN NOT EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes a ON a.scope_id=g.audience_scope
                WHERE g.node_id=r.id AND n.scope_id=g.audience_scope AND a.owner_email=graph_session_owner())
              THEN 'dependency_access'
            WHEN graph_native_denies(r.id) THEN 'native_access' END reason
          FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
          LEFT JOIN graph_node_origins o ON o.node_id=r.id
          LEFT JOIN messaging_messages m ON o.relation='messaging_messages' AND m.message_id=o.row_key->>0
          LEFT JOIN messaging_conversations c ON o.relation='messaging_conversations' AND c.conversation_id=o.row_key->>0
        ) SELECT DISTINCT ON (root) * FROM causes WHERE reason IS NOT NULL
          ORDER BY root,(dependency=root) DESC,dependency""",
        (list(denied),),
    )
    return {row.pop("root"): row for row in cur.fetchall()}


def check_scope(cur, stage):
    cur.execute(
        "SELECT EXISTS(SELECT FROM graph_scopes WHERE owner_email=graph_session_owner()) AS ok"
    )
    if not cur.fetchone()["ok"]:
        logger.warning("[proactive] evidence_denied stage=%s reason=owner_scope", stage)
        raise HTTPException(409, "Couldn’t verify access to this trial. Reload to try again.")


def recover(cur, tid, stage, denied_subjects=(), *, nodes=None):
    """Caller holds the trial row lock. Return True if in-flight inputs must be discarded."""
    start = monotonic()
    check_scope(cur, stage)
    problems = []
    if not denied_subjects:
        problems = unavailable(cur, tid) if nodes is None else unavailable(cur, tid, nodes=nodes)
    if not problems and not denied_subjects:
        return False

    refs = set(denied_subjects)
    nodes = set()
    counts = Counter()
    for p in problems:
        nodes.add(p["node_id"])
        if p["source_id"] is not None:
            refs.add(f"source:{p['source_id']}")
        counts[p["reason"], p["kind"], p.get("dependency_kind") or "none"] += 1
    for (reason, kind, dependency), count in counts.items():
        logger.warning(
            "[proactive] evidence_denied stage=%s reason=%s kind=%s dependency=%s count=%d",
            stage,
            reason,
            kind,
            dependency,
            count,
        )
    if problems:
        cur.execute(
            """UPDATE project_brief_inputs i SET withheld_reason=p.reason,
              withheld_dependency=p.dependency,withheld_at=now()
            FROM unnest(%s::bigint[],%s::text[],%s::bigint[]) p(node_id,reason,dependency)
            WHERE trial_id=%s AND i.node_id=p.node_id""",
            (
                [p["node_id"] for p in problems],
                [p["reason"] for p in problems],
                [p["dependency"] for p in problems],
                tid,
            ),
        )
    quarantine(cur, tid, stage, refs, nodes, len(denied_subjects), start)
    return True


def quarantine(cur, tid, stage, refs, nodes, denied_count, start):
    # Older trials stored context only on arrival jobs. Recover the exact context
    # references by node, even after an origin has disappeared.
    cur.execute(
        """SELECT DISTINCT c->>'ref' AS ref FROM proactive_jobs j,
           jsonb_array_elements(j.payload->'context') c
           WHERE trial_id=%s AND (c->>'node_id')::bigint=ANY(%s::bigint[])""",
        (tid, list(nodes)),
    )
    refs.update(x["ref"] for x in cur.fetchall() if x["ref"])
    cur.execute(
        """UPDATE proactive_subjects SET active=false,review_at=NULL,version=version+1,
           model_calls='[]',record=record||'{"unavailable":true}' WHERE trial_id=%s AND
           (ref=ANY(%s) OR proactive_source_refs(jsonb_build_array(record)) && %s::text[])
           RETURNING ref""",
        (tid, list(refs), list(refs)),
    )
    suspended = {row["ref"] for row in cur.fetchall()}
    refs.update(suspended)
    # Read only reference fields on the exceptional path. Legacy work has
    # citations but no complete input list. Include its saved writer request.
    cur.execute(
        """UPDATE proactive_jobs SET withheld=true,finished_at=coalesce(finished_at,now())
        WHERE trial_id=%(tid)s AND NOT withheld AND (
          ref=ANY(%(refs)s) OR input_refs && %(refs)s::text[]
          OR payload->'incoming'->>'ref'=ANY(%(refs)s)
          OR EXISTS(SELECT FROM jsonb_array_elements(payload->'context') c
              WHERE c->>'ref'=ANY(%(refs)s) OR (c->>'node_id')::bigint=ANY(%(nodes)s::bigint[]))
          OR proactive_source_refs(payload#>'{request,evidence}') && %(refs)s::text[]
          OR proactive_source_refs(result->'basis') && %(refs)s::text[]
          OR EXISTS(SELECT FROM jsonb_array_elements(
              coalesce(payload#>'{request,evidence}','[]')||coalesce(result->'basis','[]')) pin
              WHERE pin->>'subject'=ANY(%(refs)s) OR pin->>'ref'=ANY(%(refs)s))
          OR EXISTS(SELECT FROM jsonb_array_elements(payload#>'{request,work}') w
              WHERE w->'sources' ?| %(refs)s::text[])
          OR EXISTS(SELECT FROM jsonb_array_elements(result->'actions') a
              WHERE proactive_source_refs(a->'basis') && %(refs)s::text[]
                 OR a->'links' ?| %(refs)s::text[]
                 OR EXISTS(SELECT FROM jsonb_array_elements(a->'basis') b WHERE b->>'subject'=ANY(%(refs)s))))
        RETURNING ref,id,result?'note' AS wrote_note,
          CASE WHEN result->>'saved'='true' THEN
            coalesce(payload#>>'{request,opportunity,target}',payload#>>'{request,opportunity,id}') END target""",
        {"tid": tid, "refs": list(refs), "nodes": list(nodes)},
    )
    jobs = cur.fetchall()
    affected = {j["ref"] for j in jobs}
    cur.execute(
        """UPDATE proactive_work SET withheld=true,search_at=NULL,version=version+1
        WHERE trial_id=%(tid)s AND NOT withheld AND (
          ref=ANY(%(refs)s) OR links && %(refs)s::text[] OR input_refs && %(refs)s::text[]
          OR id::text=ANY(%(targets)s) OR proactive_source_refs(basis) && %(refs)s::text[]
          OR EXISTS(SELECT FROM jsonb_array_elements(basis) pin
             WHERE pin->>'subject'=ANY(%(refs)s) OR pin->>'ref'=ANY(%(refs)s)))
        RETURNING ref,id""",
        {"tid": tid, "refs": list(refs), "targets": [j["target"] for j in jobs if j["target"]]},
    )
    work = cur.fetchall()
    affected.update(w["ref"] for w in work)
    # Queued checklists, searches and writer prompts can contain a snapshot
    # of a card even if their own citations don't name the lost input.
    cur.execute(
        """UPDATE proactive_jobs SET withheld=true,finished_at=coalesce(finished_at,now())
         WHERE trial_id=%(tid)s AND NOT withheld AND (payload->>'id'=ANY(%(ids)s)
           OR payload->>'checklist'=ANY(%(ids)s) OR EXISTS(
           SELECT FROM jsonb_array_elements(payload#>'{request,work}') w WHERE w->>'id'=ANY(%(ids)s)))
         RETURNING ref""",
        {"tid": tid, "ids": [str(w["id"]) for w in work]},
    )
    copied = cur.fetchall()
    affected.update(j["ref"] for j in copied)
    cur.execute(
        """UPDATE proactive_subjects SET note=note-'text'-'basis'-'links',note_refs=NULL,model_calls='[]',version=version+1
        WHERE trial_id=%(tid)s AND note ?| ARRAY['text','basis','links']
          AND (ref=ANY(%(refs)s) OR note_refs && %(refs)s::text[]
          OR (note_refs IS NULL AND ref=ANY(%(legacy)s))
          OR proactive_source_refs(note->'basis') && %(refs)s::text[]
          OR EXISTS(SELECT FROM jsonb_array_elements(note->'basis') pin
             WHERE pin->>'subject'=ANY(%(refs)s) OR pin->>'ref'=ANY(%(refs)s)))
        RETURNING ref""",
        {"tid": tid, "refs": list(refs), "legacy": [j["ref"] for j in jobs if j["wrote_note"]]},
    )
    notes = cur.fetchall()
    affected.update(s["ref"] for s in notes)
    cur.execute(
        """UPDATE project_brief_trials SET version=version+1,retry_at=now()
           WHERE trial_id=%s RETURNING stopped_at""",
        (tid,),
    )
    queued = 0
    if not cur.fetchone()["stopped_at"]:
        cur.execute(
            """INSERT INTO proactive_jobs(trial_id,ref,trigger_kind)
            SELECT trial_id,ref,'manual' FROM proactive_subjects s WHERE trial_id=%s AND active
             AND ref=ANY(%s) AND NOT note?'paused' AND record->>'kind'<>'proposal'
             AND NOT EXISTS(SELECT FROM proactive_jobs j WHERE j.trial_id=s.trial_id
                AND j.ref=s.ref AND j.trigger_kind='manual' AND j.finished_at IS NULL)""",
            (tid, list(affected)),
        )
        queued = cur.rowcount
    logger.warning(
        "[proactive] evidence_recovery stage=%s invalid_inputs=%d denied_subjects=%d suspended=%d "
        "hidden_work=%d hidden_jobs=%d cleared_notes=%d queued=%d elapsed_ms=%d",
        stage,
        len(nodes),
        denied_count,
        len(suspended),
        len(work),
        len(jobs) + len(copied),
        len(notes),
        queued,
        round((monotonic() - start) * 1000),
    )


def remember(cur, tid, packets):
    if not packets:
        return
    evidence.remember_inputs(cur, tid, packets)
    # A fresh owner-readable lookup may select a previously unavailable input.
    # Require validation again. Old cards and jobs remain withheld.
    cur.execute(
        """UPDATE project_brief_inputs SET withheld_reason=NULL,withheld_dependency=NULL,withheld_at=NULL WHERE trial_id=%s
           AND node_id=ANY(%s) AND withheld_reason IS NOT NULL""",
        (tid, [p["node_id"] for p in packets]),
    )
