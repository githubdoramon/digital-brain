SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- Re-run admission once on open event questions with a saved participant.
-- Graph heads are a scheduling hint only. The worker must check readability,
-- the current source, exact name and competing links under the owner's role.
UPDATE knowledge_waits w SET question_state='pending',admission_after=now(),admission_attempts=0
FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
JOIN events e ON e.id=s.entity_id AND e.owner_email=s.owner_email AND NOT e.is_cancelled
WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
  AND s.kind='event' AND s.owner_email=j.user_email AND s.duplicate_of_source_id IS NULL
  AND knowledge_source_learnable(s.payload)
  AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND w.question_state IN ('action','optional') AND w.review_until>now()
  AND w.answer_contact IS NULL AND w.reuse_key IS NULL AND NOT w.evidence_only AND w.wake IS NULL
  AND w.claim->>'reason' IN ('ambiguous_person','missing_identity','pending_contact')
  AND EXISTS (
      SELECT FROM graph_node_origins o JOIN graph_binary_heads h ON h.subject_id=o.node_id
      WHERE o.relation='events' AND o.row_key=jsonb_build_array(e.id::text)
        AND h.predicate='EVENT_CONTACT'
  );
