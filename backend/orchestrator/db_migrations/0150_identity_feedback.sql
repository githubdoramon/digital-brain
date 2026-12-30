SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- Private working state per exact revision. Never part of the stored question.
ALTER TABLE knowledge_waits ADD COLUMN review_trace jsonb;
ALTER TABLE knowledge_review_answers ADD COLUMN calibration jsonb;
-- One pass per owner when decision routing is enabled, including installations
-- that already ran the original 0149 pass without recording predictions.
ALTER TABLE knowledge_backfills ADD COLUMN identity_feedback_started_at timestamptz;

-- Only retry admission for live gaps with real alternatives. Does not replay
-- extraction, reset an answer or reopen a dismissed/expired question.
UPDATE knowledge_waits SET question_state='pending',admission_after=now(),admission_attempts=0
 WHERE question_state='quiet' AND question_reason IN ('no_target','unclear_target')
   AND cardinality(contacts)>=2 AND review_until>now() AND wake IS NULL
   AND answer_contact IS NULL AND NOT evidence_only AND NOT recheck_identity;
