SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- Counts start at this release. Absence of a wait alone does not prove a write.
ALTER TABLE knowledge_review_answers
    ADD COLUMN review_count integer NOT NULL DEFAULT 0,
    ADD COLUMN last_review_cause text,
    ADD COLUMN last_review_outcome text,
    ADD COLUMN last_review_stage text;

-- Revisit a confirmed identity exactly once on upgrade. Reuse the normal
-- owner-scoped worker and citation checks. Never replace an active wake.
UPDATE knowledge_waits w SET wake='{"contact":"answer_recovery"}',
    question_state='quiet', question_reason='answered', recheck_identity=false,
    evidence_only=true, contacts=ARRAY['contact:'||w.answer_contact], question_refs='{}'
FROM knowledge_review_answers a
JOIN knowledge_learning j USING(user_email,source_id,part)
JOIN intelligence_sources s ON s.source_id=a.source_id AND s.owner_email=a.user_email
JOIN contacts c ON c.owner_email=a.user_email AND c.contact_id=a.contact_id
WHERE (w.user_email,w.source_id,w.part,w.claim_key)=(a.user_email,a.source_id,a.part,a.claim_key)
  AND w.answer_contact=a.contact_id AND w.wake IS NULL AND w.review_until>now()
  AND w.question_state IN ('action','optional','restored') AND NOT w.evidence_only
  AND a.fingerprint=s.fingerprint AND a.question->>'statement'=w.claim->>'statement'
  AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload);
