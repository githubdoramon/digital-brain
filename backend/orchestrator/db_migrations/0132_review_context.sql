SET LOCAL search_path=brain_graph,brain,pg_catalog;

-- Reuse the decision lookup plan for the whole page. A missing decision has no value.
CREATE OR REPLACE FUNCTION graph_proposal_decision_value(d bigint) RETURNS jsonb
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path FROM CURRENT AS $$
BEGIN
 RETURN (
 SELECT coalesce(CASE WHEN jsonb_typeof(p.details->'contacts')='object' THEN
   p.details||jsonb_build_object('contacts',(SELECT coalesce(jsonb_object_agg(c.role,o.row_key->>0),'{}'::jsonb)
   FROM graph_decision_contacts c JOIN graph_node_origins o ON o.node_id=c.contact_node AND o.relation='contacts' WHERE c.decision_node=d))
   ELSE p.details END,(SELECT coalesce(jsonb_agg(c.passage ORDER BY c.ordinal),'[]'::jsonb) FROM graph_record_citations c
    WHERE c.record_id=p.decision_node)) FROM graph_proposal_decisions p WHERE p.decision_node=d
);
END $$;

-- The guard below still checks every holder, target, decision and source.
-- Only payloads with references or a birthday projection require decoding.
CREATE OR REPLACE VIEW graph_proposals WITH (security_barrier=true) AS
 SELECT p.proposal_id,p.user_email,p.kind,p.status,p.dedupe_key,
    CASE WHEN jsonb_typeof(p.payload#>'{contact_plan,snapshot,birthdays}')='object'
           OR EXISTS (SELECT FROM graph_embedded_references r WHERE r.holder_id=o.node_id)
         THEN graph_decode_embedded(o.node_id,p.payload) ELSE p.payload END ||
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

CREATE OR REPLACE FUNCTION graph_premises_current(aid bigint,ver integer) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 -- No outgoing premise and no incoming challenge implies an empty recursive closure.
 IF NOT EXISTS (SELECT FROM graph_version_inputs WHERE assertion_id=aid AND version=ver
                  AND role IN ('premise','supports'))
    AND NOT EXISTS (SELECT FROM graph_version_inputs WHERE input_id=aid AND input_version=ver
                  AND role='contradicts') THEN
   RETURN true;
 END IF;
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
