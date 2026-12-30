SET LOCAL search_path=brain,brain_graph,pg_catalog;

ALTER TABLE knowledge_review_answers ADD COLUMN mention jsonb;
ALTER TABLE knowledge_waits ADD COLUMN reuse_key text;

-- Preserve only a source locator, never a prediction, on the explicit answer.
UPDATE knowledge_review_answers a SET mention=jsonb_build_object(
    'role',w.review_trace->'role','usage',w.review_trace->'usage',
    'expression',w.review_trace->'expression','span_index',w.review_trace->'span_index')
FROM knowledge_waits w
WHERE (a.user_email,a.source_id,a.part,a.claim_key)=(w.user_email,w.source_id,w.part,w.claim_key)
  AND w.answer_contact=a.contact_id AND w.review_trace IS NOT NULL;

-- Only revisit live answers that stopped at these two gates. A context
-- recovery does not repeat inference unless new evidence is discovered.
UPDATE knowledge_waits w SET wake=jsonb_build_object('contact', CASE a.last_review_stage
    WHEN 'model' THEN 'context_recovery' ELSE 'addition_recovery' END)
FROM knowledge_review_answers a JOIN knowledge_learning j USING(user_email,source_id,part)
JOIN intelligence_sources s ON s.owner_email=a.user_email AND s.source_id=a.source_id
JOIN contacts c ON c.owner_email=a.user_email AND c.contact_id=a.contact_id
WHERE (a.user_email,a.source_id,a.part,a.claim_key)=(w.user_email,w.source_id,w.part,w.claim_key)
  AND a.last_review_outcome='waiting' AND a.last_review_stage IN ('model','reconciliation_identity_changed')
  AND a.fingerprint=s.fingerprint AND a.question->>'statement'=w.claim->>'statement'
  AND w.answer_contact=a.contact_id AND w.wake IS NULL AND w.review_until>now()
  AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload);

-- Check automatically surfaced siblings once. Preserve explicit archives and restores.
UPDATE knowledge_waits w SET question_state='pending',admission_after=now(),admission_attempts=0
FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
  AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND w.question_state IN ('action','optional') AND w.wake IS NULL AND w.review_until>now()
  AND w.answer_contact IS NULL AND NOT w.evidence_only
  AND s.owner_email=w.user_email AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
  AND EXISTS (SELECT FROM knowledge_review_answers a WHERE
      (a.user_email,a.source_id,a.part)=(w.user_email,w.source_id,w.part) AND a.claim_key<>w.claim_key
      AND a.fingerprint=s.fingerprint AND ('contact:'||a.contact_id)=ANY(w.question_refs));
