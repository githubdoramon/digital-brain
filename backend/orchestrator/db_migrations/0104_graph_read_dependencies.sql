SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

-- Seed pinned-version recursion with the requested node. Filtering the
-- all-node dependency view after recursion rebuilds unrelated pins per check.
CREATE FUNCTION graph_inputs_for(target bigint) RETURNS TABLE(input_id bigint)
LANGUAGE sql STABLE STRICT SET search_path=brain_graph,pg_catalog AS $$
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
$$;
REVOKE ALL ON FUNCTION graph_inputs_for(bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION graph_can_read_nodes(roots bigint[]) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,pg_catalog AS $$
 WITH RECURSIVE viewer AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=nullif(current_setting('brain.graph_viewer',true),'')
 ), required(id) AS (
   SELECT DISTINCT unnest(roots)
   UNION SELECT d.input_id FROM required r CROSS JOIN LATERAL graph_inputs_for(r.id) d
 )
 SELECT EXISTS(SELECT FROM viewer) AND NOT EXISTS (
   SELECT FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
   WHERE graph_hold_denies(r.id)
      OR EXISTS(SELECT FROM graph_group_denials d WHERE d.node_id=r.id OFFSET 0)
      OR EXISTS(SELECT FROM graph_messenger_denials d WHERE d.node_id=r.id OFFSET 0)
      OR EXISTS(SELECT FROM graph_wait_denials d WHERE d.node_id=r.id OFFSET 0)
      OR n.node_id IS NULL OR n.erased_at IS NOT NULL OR n.retired_at IS NOT NULL OR NOT n.current_eligible
      OR NOT EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes s ON s.scope_id=g.audience_scope
          WHERE g.node_id=r.id AND (s.owner_email IS NULL OR s.scope_id IN (SELECT scope_id FROM viewer))))
$$;

SET LOCAL search_path=brain,brain_graph,public;
