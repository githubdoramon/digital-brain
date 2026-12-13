SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- Lower bound only. Keep the exact owner activation, backfill and age tests
-- in the seeder. New arrivals can carry arbitrarily old source timestamps.
ALTER TABLE intelligence_source_parts ADD COLUMN seed_at timestamptz;

CREATE FUNCTION intelligence_seed_bound() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    NEW.seed_at := CASE WHEN NEW.historical OR NEW.kind IN ('chat','contact_note')
        THEN '-infinity'::timestamptz
        ELSE least(NEW.observed_at,nullif(NEW.sent_at,'')::timestamptz) END;
    RETURN NEW;
END $$;
CREATE TRIGGER intelligence_set_seed_bound BEFORE INSERT OR UPDATE OF
    historical,kind,observed_at,sent_at ON intelligence_source_parts
    FOR EACH ROW EXECUTE FUNCTION intelligence_seed_bound();

UPDATE intelligence_source_parts SET observed_at=observed_at;
ALTER TABLE intelligence_source_parts ALTER COLUMN seed_at SET NOT NULL;
CREATE INDEX intelligence_unqueued_seed_time ON intelligence_source_parts(owner_email,seed_at)
    WHERE learnable AND NOT knowledge_enqueued;
ANALYZE intelligence_source_parts;

CREATE OR REPLACE VIEW intelligence_part_projection WITH (security_invoker=true) AS
    SELECT s.source_id,p.part,s.owner_email,s.kind,s.historical,s.observed_at,
           s.payload->>'sent_at' AS sent_at,
           (s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)) AS learnable,
           r.processed_at, j.source_id IS NOT NULL AS knowledge_enqueued,
           CASE WHEN s.historical OR s.kind IN ('chat','contact_note') THEN '-infinity'::timestamptz
                ELSE least(s.observed_at,nullif(s.payload->>'sent_at','')::timestamptz) END AS seed_at
    FROM intelligence_sources s
    CROSS JOIN LATERAL generate_series(0,intelligence_last_part(s.payload)) p(part)
    LEFT JOIN intelligence_processed r ON (r.user_email,r.source_id,r.part)=(s.owner_email,s.source_id,p.part)
    LEFT JOIN knowledge_learning j ON (j.user_email,j.source_id,j.part)=(s.owner_email,s.source_id,p.part);

-- Reviews never create extraction receipts. Store only positive coverage
-- from successful first-pass commits, without rerunning the extraction trigger.
ALTER TABLE intelligence_processed ADD COLUMN reviewed_through timestamptz;
CREATE INDEX intelligence_review_coverage ON intelligence_processed(user_email,reviewed_through,source_id)
    WHERE part=0 AND reviewed_through IS NOT NULL;
DROP TRIGGER intelligence_refresh_receipt ON intelligence_processed;
CREATE TRIGGER intelligence_refresh_receipt AFTER INSERT OR DELETE OR UPDATE OF
    user_email,source_id,part,processed_at ON intelligence_processed
    FOR EACH ROW EXECUTE FUNCTION intelligence_sync_processed_part();

-- Search only the small current relationship population before checking access.
CREATE INDEX graph_contact_relation_candidates ON brain_graph.graph_assertion_versions
    ((qualifiers->>'relationship_id'))
    WHERE NOT archived_snapshot AND replaced_at IS NULL AND status='accepted' AND shape='binary'
      AND subject_kind='contact' AND object_kind='contact' AND qualifiers ? 'relationship_id';

-- Bulk counterpart to graph_proposals (0132). Resolve one bounded candidate
-- page together. Every holder, linked target, active decision and citation
-- must be visible. The decoder still redacts embedded references independently.
CREATE FUNCTION brain_graph.graph_review_proposals(page_ids text[]) RETURNS SETOF brain_graph.graph_proposals
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
 RETURN QUERY
WITH heads AS MATERIALIZED (
    SELECT p.proposal_id, o.node_id,link.target_node,d.evidence,d.review,d.resolution,
        array_remove(ARRAY[o.node_id,link.target_node],NULL)||d.decisions||d.sources AS roots
    FROM unnest(page_ids) id(proposal_id)
    JOIN intelligence_proposals p USING(proposal_id)
    JOIN graph_node_origins o ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
    LEFT JOIN graph_proposal_targets link ON link.proposal_node=o.node_id
    CROSS JOIN LATERAL (
        SELECT max(h.decision_node) FILTER (WHERE h.role='evidence') AS evidence,
               max(h.decision_node) FILTER (WHERE h.role='review') AS review,
               max(h.decision_node) FILTER (WHERE h.role='resolution') AS resolution,
               array_agg(h.decision_node) AS decisions,
               array_agg(c.source_id) FILTER (WHERE c.source_id IS NOT NULL) AS sources
        FROM graph_proposal_decisions h LEFT JOIN graph_record_citations c ON c.record_id=h.decision_node
        WHERE h.proposal_node=o.node_id AND h.replaced_at IS NULL
    ) d
    WHERE p.user_email=current_setting('brain.graph_viewer',true)
), readable AS MATERIALIZED (
    SELECT node_id FROM graph_readable_roots(ARRAY(SELECT DISTINCT unnest(roots) FROM heads))
), admitted AS MATERIALIZED (
    SELECT h.* FROM heads h WHERE NOT EXISTS (
        SELECT FROM unnest(h.roots) root(id) WHERE NOT EXISTS (SELECT FROM readable r WHERE r.node_id=root.id)
    )
)
SELECT p.proposal_id,p.user_email,p.kind,p.status,p.dedupe_key,
    CASE WHEN jsonb_typeof(p.payload#>'{contact_plan,snapshot,birthdays}')='object'
           OR EXISTS (SELECT FROM graph_embedded_references r WHERE r.holder_id=d.node_id)
         THEN graph_decode_embedded(d.node_id,p.payload) ELSE p.payload END ||
    CASE WHEN d.review IS NOT NULL THEN jsonb_build_object('review_evidence',graph_proposal_decision_value(d.review))
         ELSE '{}'::jsonb END AS payload,
    graph_proposal_decision_value(d.evidence) AS evidence,p.reason,target.row_key->>0 AS accepted_id,
    graph_proposal_decision_value(d.resolution) AS resolution_evidence,p.created_at,p.resolved_at,p.work_reviewed_at,p.work_review_key
FROM admitted d JOIN intelligence_proposals p USING(proposal_id)
LEFT JOIN graph_node_origins target ON target.node_id=d.target_node AND target.relation=graph_proposal_target_table(p.kind);
END $$;
REVOKE ALL ON FUNCTION brain_graph.graph_review_proposals(text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION brain_graph.graph_review_proposals(text[]) TO brain_personal;
