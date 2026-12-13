SET LOCAL search_path=brain,brain_graph,public;

-- Retry only active trials rejected for copied text under the old evidence contract.
UPDATE project_brief_arrivals a
SET outcome=NULL,review_attempts=0,replay=true,failure_reason=NULL
FROM project_brief_trials t
WHERE a.trial_id=t.trial_id AND t.stopped_at IS NULL AND a.outcome='failed'
  AND a.failure_reason='Invalid brief evidence: quote does not match the cited passage';
