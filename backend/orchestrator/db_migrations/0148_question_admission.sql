SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- No mass learning replay. Existing active uncertainties enter a separate,
-- bounded visibility review. Keep archived questions and confirmations accessible.
ALTER TABLE knowledge_waits
    ADD COLUMN question_state text NOT NULL DEFAULT 'pending'
      CHECK (question_state IN ('pending','quiet','ignored','optional','action','restored')),
    ADD COLUMN question_reason text,
    ADD COLUMN question_name text,
    ADD COLUMN question_task text,
    ADD COLUMN question_refs text[] NOT NULL DEFAULT '{}',
    ADD COLUMN question_context text[] NOT NULL DEFAULT '{}',
    ADD COLUMN admission_after timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN admission_attempts integer NOT NULL DEFAULT 0;
UPDATE knowledge_waits SET question_state='restored'
    WHERE review_until<=now() OR answer_contact IS NOT NULL;
CREATE INDEX knowledge_admission_ready ON knowledge_waits(user_email,admission_after,source_id,part,claim_key)
    WHERE question_state='pending' AND wake IS NULL AND answer_contact IS NULL AND NOT evidence_only;
CREATE INDEX knowledge_admission_context ON knowledge_waits USING gin(question_refs)
    WHERE question_state='quiet';
