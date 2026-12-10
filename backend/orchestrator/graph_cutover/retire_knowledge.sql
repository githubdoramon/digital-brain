-- Verify all live claim fields and every stored historical snapshot before dropping its authority.
LOCK TABLE intelligence_knowledge,intelligence_knowledge_revisions,knowledge_subjects,user_facts IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(SELECT FROM intelligence_knowledge old LEFT JOIN graph_claim_rows g USING(knowledge_id)
    WHERE g.knowledge_id IS NULL OR to_jsonb(old) IS DISTINCT FROM (to_jsonb(g)-'assertion_id'-'graph_version')) THEN
    RAISE EXCEPTION 'Claim head projection mismatch'; END IF;
 IF EXISTS(SELECT FROM intelligence_knowledge_revisions r
   LEFT JOIN graph_node_origins o ON o.relation='intelligence_knowledge_revisions' AND o.row_key=jsonb_build_array(r.revision_id::text)
   LEFT JOIN graph_legacy_version_pins pin ON pin.revision_node=o.node_id
   LEFT JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(pin.assertion_id,pin.version)
   WHERE v.assertion_id IS NULL OR NOT v.archived_snapshot OR v.recorded_at<>r.learned_at
    OR v.qualifiers IS DISTINCT FROM (r.snapshot-'evidence'-'search_text'-'embedding')
    OR (jsonb_typeof(r.snapshot->'evidence')='array' AND r.snapshot->'evidence' IS DISTINCT FROM
      coalesce((SELECT jsonb_agg(passage ORDER BY ordinal) FROM graph_citations c
        WHERE (c.assertion_id,c.version)=(pin.assertion_id,pin.version)),'[]'::jsonb))) THEN
    RAISE EXCEPTION 'Archived claim snapshot mismatch'; END IF;
 IF EXISTS(SELECT FROM knowledge_subjects s
    JOIN graph_identity_rehearsal.cutover_reference_receipts r ON r.relation='knowledge_subjects'
     AND r.row_key=jsonb_build_array(s.knowledge_id,s.subject_ref) AND r.path='subject_ref'
    JOIN graph_claim_keys k USING(knowledge_id)
    WHERE r.cutover_target_id IS NOT NULL AND NOT EXISTS(SELECT FROM graph_claim_subject_rows v
      WHERE v.knowledge_id=s.knowledge_id AND v.node_id=r.cutover_target_id)) THEN
     RAISE EXCEPTION 'Claim participant mismatch'; END IF;
 IF EXISTS(SELECT FROM user_facts f WHERE f.fact_mode='soft' AND NOT EXISTS(
   SELECT FROM graph_node_origins o JOIN graph_claim_keys k ON k.assertion_id=o.node_id
   WHERE o.relation='user_facts' AND o.row_key=jsonb_build_array(f.fact_id))) THEN
   RAISE EXCEPTION 'Unmigrated soft fact'; END IF;
END $$;
DROP TABLE knowledge_subjects RESTRICT;
DROP TABLE intelligence_knowledge_revisions RESTRICT;
DROP TABLE intelligence_knowledge RESTRICT;
DROP FUNCTION brain.knowledge_invalidate(),brain.knowledge_link_invalidate() RESTRICT;
DELETE FROM user_facts WHERE fact_mode='soft';
ALTER TABLE user_facts ADD CONSTRAINT graph_native_rules_only CHECK(fact_mode='hard_rule');
