SET LOCAL search_path=brain,brain_graph,public;

-- Keep the source erasure receipt even when access to a revision changes.
ALTER TABLE project_brief_inputs ADD COLUMN withheld_reason text,
    ADD COLUMN withheld_dependency bigint, ADD COLUMN withheld_at timestamptz;
ALTER TABLE proactive_jobs ADD COLUMN withheld boolean NOT NULL DEFAULT false,
    ADD COLUMN input_refs text[];
ALTER TABLE proactive_work ADD COLUMN withheld boolean NOT NULL DEFAULT false,
    ADD COLUMN input_refs text[];
ALTER TABLE proactive_subjects ADD COLUMN note_refs text[];

-- The old trial-wide guard exhausted retries even for unrelated jobs. Retry
-- only that failure, once, under the new guard. Leave stopped trials alone.
UPDATE proactive_jobs j SET finished_at=NULL,attempts=0,due=now(),result=NULL
FROM project_brief_trials t
WHERE j.trial_id=t.trial_id AND t.state?'proactive' AND t.stopped_at IS NULL
  AND j.result->>'error' LIKE 'HTTPException in readable line %'
  AND NOT j.result?'retried';
