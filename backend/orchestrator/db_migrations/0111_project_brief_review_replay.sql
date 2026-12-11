SET LOCAL search_path=brain,brain_graph,public;

ALTER TABLE project_brief_arrivals
    ADD COLUMN review_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN failure_reason text,
    ADD COLUMN replay boolean NOT NULL DEFAULT false;

-- Revisit the terminal arrivals from earlier workers once, in the same trial.
UPDATE project_brief_arrivals a SET outcome=NULL, replay=true
FROM project_brief_trials t
WHERE a.trial_id=t.trial_id AND t.stopped_at IS NULL AND a.outcome='failed';
