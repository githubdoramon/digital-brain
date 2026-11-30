ALTER TABLE intelligence_projects ADD COLUMN goal TEXT NOT NULL DEFAULT '';
ALTER TABLE intelligence_projects ADD COLUMN search_text TSVECTOR GENERATED ALWAYS AS (
    setweight(to_tsvector('simple',title),'A') ||
    setweight(to_tsvector('simple',goal),'B') ||
    setweight(to_tsvector('simple',description),'C')
) STORED;
CREATE INDEX intelligence_project_search ON intelligence_projects USING gin(search_text);

ALTER TABLE intelligence_proposals DROP CONSTRAINT intelligence_proposals_kind_check;
ALTER TABLE intelligence_proposals ADD CONSTRAINT intelligence_proposals_kind_check
    CHECK (kind IN ('task','project','task_change','contact_change','project_link'));

CREATE UNIQUE INDEX intelligence_pending_project_link ON intelligence_proposals
    (user_email,(payload->>'project_id'),(payload->>'record_kind'),(payload->>'record_id'))
    WHERE kind='project_link' AND status='pending';
