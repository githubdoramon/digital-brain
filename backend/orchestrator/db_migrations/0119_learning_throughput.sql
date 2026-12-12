-- Cache the plans for the graph predicates called per candidate and per
-- dependency. Keep the 0104/0114 dependency and denial semantics. Each
-- execution reads the calling statement's snapshot, never cached results.
SET LOCAL search_path=brain_graph,brain,pg_catalog;

CREATE OR REPLACE FUNCTION graph_inputs_for(target bigint) RETURNS TABLE(input_id bigint)
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 RETURN QUERY
 WITH RECURSIVE head AS (
   SELECT assertion_id,version,subject_id,object_id FROM graph_assertion_versions
   WHERE assertion_id=target AND replaced_at IS NULL AND NOT archived_snapshot
 ), pins(id,v) AS (
   SELECT p.input_id,p.input_version FROM head h JOIN graph_version_inputs p USING(assertion_id,version)
   UNION SELECT p.input_id,p.input_version FROM pins b JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(b.id,b.v)
 )
 SELECT id FROM pins
 UNION ALL SELECT refs.id FROM pins p JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(p.id,p.v)
   CROSS JOIN LATERAL (VALUES (v.subject_id),(v.object_id)) refs(id) WHERE refs.id IS NOT NULL
 UNION ALL SELECT c.source_id FROM pins p JOIN graph_citations c ON (c.assertion_id,c.version)=(p.id,p.v)
 UNION ALL SELECT c.node_id FROM pins p JOIN graph_participants c ON (c.assertion_id,c.version)=(p.id,p.v)
 UNION ALL SELECT i.input_id FROM graph_required_inputs i WHERE i.dependent_id=target
 UNION ALL SELECT h.subject_id FROM head h WHERE h.subject_id IS NOT NULL
 UNION ALL SELECT h.object_id FROM head h WHERE h.object_id IS NOT NULL
 UNION ALL SELECT p.node_id FROM head h JOIN graph_participants p USING(assertion_id,version)
 UNION ALL SELECT c.source_id FROM head h JOIN graph_citations c USING(assertion_id,version)
 UNION ALL SELECT c.source_id FROM graph_record_citations c JOIN graph_nodes n ON n.node_id=c.record_id
   WHERE c.record_id=target AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
 UNION ALL SELECT s.object_id FROM graph_structure s WHERE s.basis_id=target AND s.predicate IN
   ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD','REVISION_OF','DELIVERED_IN','ACTION_ON');
END $$;

CREATE OR REPLACE FUNCTION graph_native_denies(target bigint) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 RETURN (
 WITH origins AS MATERIALIZED (
   SELECT relation,row_key->>0 AS key FROM graph_node_origins WHERE node_id=target
     AND relation IN ('messaging_conversations','messaging_messages')
 )
 SELECT EXISTS(
   SELECT FROM origins o CROSS JOIN LATERAL (
     SELECT FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
       WHERE o.relation='messaging_conversations' AND c.conversation_id=o.key
         AND (c.analysis_excluded OR (c.kind='channel' AND a.provider<>'teams')
           OR (a.provider='teams' AND NOT EXISTS(SELECT FROM messaging_sources s
             WHERE s.account_id=c.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available)))
     UNION ALL SELECT FROM messaging_messages m WHERE o.relation='messaging_messages' AND m.message_id=o.key
       AND (m.deleted OR m.provisional_sender OR m.revision_conflict OR m.head_conflict
         OR EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id))
   ) denied
 ) OR EXISTS(
   SELECT FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
   CROSS JOIN LATERAL (
     SELECT status,deleted_at,valid_until,valid_from FROM graph_claim_rows k
     WHERE k.knowledge_id=w.knowledge_id OFFSET 0
   ) k
   WHERE w.assertion_id=target AND (w.checked_generation IS DISTINCT FROM e.generation
     OR k.status<>'current' OR k.deleted_at IS NOT NULL OR k.valid_until<=now() OR k.valid_from>now())
 )
 );
END $$;

CREATE OR REPLACE FUNCTION graph_can_read_nodes(roots bigint[]) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 RETURN (
 WITH RECURSIVE viewer AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=graph_session_owner()
 ), required(id) AS (
   SELECT DISTINCT unnest(roots)
   UNION SELECT d.input_id FROM required r CROSS JOIN LATERAL graph_inputs_for(r.id) d
 )
 SELECT EXISTS(SELECT FROM viewer) AND NOT EXISTS (
   SELECT FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
   WHERE n.node_id IS NULL OR n.erased_at IS NOT NULL OR n.retired_at IS NOT NULL OR NOT n.current_eligible
      OR NOT EXISTS(SELECT FROM viewer a JOIN graph_read_grants g ON g.audience_scope=a.scope_id
          WHERE g.node_id=r.id AND n.scope_id=a.scope_id)
      OR EXISTS(SELECT FROM graph_output_holds h WHERE h.output_id=r.id) OR graph_native_denies(r.id))
 );
END $$;

CREATE OR REPLACE FUNCTION graph_premises_current(aid bigint,ver integer) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 RETURN (
 WITH RECURSIVE inputs(id,v) AS (
   SELECT p.input_id,p.input_version FROM graph_version_inputs p
    WHERE (p.assertion_id,p.version)=(aid,ver) AND p.role IN ('premise','supports')
   UNION SELECT p.input_id,p.input_version FROM inputs i JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(i.id,i.v) AND p.role IN ('premise','supports')
 ), challenges AS MATERIALIZED (
   -- Filter to actual active contradictions before traversing their evidence.
   -- Otherwise a join plan can authorize the entire active graph per premise.
   SELECT active.assertion_id FROM (SELECT aid AS id,ver AS v UNION SELECT id,v FROM inputs) basis
   JOIN graph_version_inputs challenge ON (challenge.input_id,challenge.input_version)=(basis.id,basis.v)
   JOIN graph_assertion_versions active ON (active.assertion_id,active.version)=(challenge.assertion_id,challenge.version)
   WHERE challenge.role='contradicts' AND NOT active.archived_snapshot AND active.replaced_at IS NULL
     AND active.status='accepted' AND active.recorded_at<=statement_timestamp()
     AND (active.valid_during IS NULL OR active.valid_during @> coalesce(active.occurrence_at,statement_timestamp()))
 )
 SELECT NOT EXISTS(SELECT FROM inputs i JOIN graph_assertion_versions x ON (x.assertion_id,x.version)=(i.id,i.v)
   WHERE x.archived_snapshot OR x.replaced_at IS NOT NULL OR x.status<>'accepted'
     OR (x.valid_during IS NOT NULL AND NOT x.valid_during @> coalesce(x.occurrence_at,statement_timestamp())))
 AND NOT EXISTS(SELECT FROM challenges WHERE graph_can_read_nodes(ARRAY[assertion_id]))
 );
END $$;
