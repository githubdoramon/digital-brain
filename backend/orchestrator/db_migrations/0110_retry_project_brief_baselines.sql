SET LOCAL search_path=brain,brain_graph,public;

-- Retry active trials that exhausted their attempts on the old baseline queries.
UPDATE project_brief_trials
SET failures=0,retry_at=now()
WHERE stopped_at IS NULL AND failures>=3 AND state->>'baseline_pending'='true';
