SET LOCAL search_path=brain_graph,brain,pg_catalog;

CREATE OR REPLACE FUNCTION graph_inputs_for(target bigint) RETURNS TABLE(input_id bigint)
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 -- Leaf records have no assertion pins. Avoid executing the recursive
 -- version/participant/citation plan for every message, identity and origin.
 RETURN QUERY
 SELECT i.input_id FROM graph_required_inputs i WHERE i.dependent_id=target
 UNION ALL SELECT c.source_id FROM graph_record_citations c JOIN graph_nodes n ON n.node_id=c.record_id
   WHERE c.record_id=target AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
 UNION ALL SELECT s.object_id FROM graph_structure s WHERE s.basis_id=target AND s.predicate IN
   ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD','REVISION_OF','DELIVERED_IN','ACTION_ON');
 IF NOT EXISTS (SELECT FROM graph_assertion_versions v
     WHERE v.assertion_id=target AND v.replaced_at IS NULL AND NOT v.archived_snapshot) THEN
   RETURN;
 END IF;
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
 UNION ALL SELECT h.subject_id FROM head h WHERE h.subject_id IS NOT NULL
 UNION ALL SELECT h.object_id FROM head h WHERE h.object_id IS NOT NULL
 UNION ALL SELECT p.node_id FROM head h JOIN graph_participants p USING(assertion_id,version)
 UNION ALL SELECT c.source_id FROM head h JOIN graph_citations c USING(assertion_id,version);
END $$;

-- Authorize the complete set of active decisions, citations and optional
-- target in one traversal per proposal. Decode only after that guard. The
-- embedded field decoder retains its independent per-reference redactions.
CREATE OR REPLACE VIEW graph_proposals WITH (security_barrier=true) AS
 SELECT p.proposal_id,p.user_email,p.kind,p.status,p.dedupe_key,graph_decode_embedded(o.node_id,p.payload)||
    CASE WHEN d.review IS NOT NULL THEN jsonb_build_object('review_evidence',graph_proposal_decision_value(d.review))
         ELSE '{}'::jsonb END AS payload,
    graph_proposal_decision_value(d.evidence) AS evidence,p.reason,target.row_key->>0 AS accepted_id,
    graph_proposal_decision_value(d.resolution) AS resolution_evidence,p.created_at,p.resolved_at,p.work_reviewed_at,p.work_review_key
 FROM intelligence_proposals p JOIN graph_node_origins o ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
 LEFT JOIN graph_proposal_targets link ON link.proposal_node=o.node_id
 LEFT JOIN graph_node_origins target ON target.node_id=link.target_node AND target.relation=graph_proposal_target_table(p.kind)
 CROSS JOIN LATERAL (
    SELECT max(h.decision_node) FILTER (WHERE h.role='evidence') AS evidence,
           max(h.decision_node) FILTER (WHERE h.role='review') AS review,
           max(h.decision_node) FILTER (WHERE h.role='resolution') AS resolution,
           array_agg(h.decision_node) AS decisions, array_agg(c.source_id) FILTER (WHERE c.source_id IS NOT NULL) AS sources
    FROM graph_proposal_decisions h LEFT JOIN graph_record_citations c ON c.record_id=h.decision_node
    WHERE h.proposal_node=o.node_id AND h.replaced_at IS NULL
 ) d
 WHERE p.user_email=current_setting('brain.graph_viewer',true)
   AND graph_can_read_nodes(array_remove(ARRAY[o.node_id,link.target_node],NULL)||d.decisions||d.sources);

-- The candidate order is cheap. Only walk dependencies until the requested
-- number of *visible* rows survives. A denied page cannot hide older records.
CREATE FUNCTION graph_readable_page(ordered_ids bigint[], wanted int)
RETURNS TABLE(node_id bigint)
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path FROM CURRENT AS $$
DECLARE first_idx int := 1; still_needed int := wanted; returned int;
BEGIN
 WHILE still_needed > 0 AND first_idx <= cardinality(ordered_ids) LOOP
   RETURN QUERY
     SELECT v.node_id FROM unnest(ordered_ids[first_idx:first_idx+wanted-1]) WITH ORDINALITY AS k(id,position)
     JOIN graph_readable_roots(ordered_ids[first_idx:first_idx+wanted-1]) v ON v.node_id=k.id
     ORDER BY k.position LIMIT still_needed;
   GET DIAGNOSTICS returned = ROW_COUNT;
   still_needed := still_needed - returned;
   first_idx := first_idx + wanted;
 END LOOP;
END $$;
REVOKE ALL ON FUNCTION graph_readable_page(bigint[],int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph_readable_page(bigint[],int) TO brain_personal;
