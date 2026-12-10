LOCK TABLE intelligence_proposals IN ACCESS EXCLUSIVE MODE;
UPDATE intelligence_proposals SET payload=payload-'review_evidence' WHERE payload ? 'review_evidence';
ALTER TABLE intelligence_proposals DROP COLUMN evidence RESTRICT, DROP COLUMN resolution_evidence RESTRICT;
ALTER TABLE intelligence_proposals ADD CONSTRAINT graph_review_evidence_normalized CHECK(NOT payload ? 'review_evidence');

DO $$ BEGIN
 IF EXISTS(SELECT FROM intelligence_proposals p JOIN graph_node_origins o ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
 JOIN graph_identity_rehearsal.cutover_reference_receipts r ON r.relation=o.relation AND r.row_key=o.row_key AND r.path='accepted_id'
 LEFT JOIN graph_proposal_targets t ON t.proposal_node=o.node_id
 WHERE t.target_node IS DISTINCT FROM r.cutover_target_id) THEN RAISE EXCEPTION 'Proposal target mismatch'; END IF;
END $$;
ALTER TABLE intelligence_proposals DROP COLUMN accepted_id RESTRICT;
