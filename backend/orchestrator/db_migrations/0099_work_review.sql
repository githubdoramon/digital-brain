ALTER TABLE intelligence_proposals DROP CONSTRAINT intelligence_proposals_kind_check;
ALTER TABLE intelligence_proposals ADD CHECK
    (kind IN ('task','project','task_change','contact_change','project_link','event'));
ALTER TABLE intelligence_proposals ADD COLUMN work_reviewed_at TIMESTAMPTZ, ADD COLUMN work_review_key TEXT;
CREATE INDEX intelligence_pending_work_review ON intelligence_proposals(user_email,work_reviewed_at NULLS FIRST,created_at,proposal_id)
    WHERE status='pending' AND kind IN ('task','event');
ALTER TABLE intelligence_runs ADD COLUMN review_cursor BIGINT NOT NULL DEFAULT 0;
