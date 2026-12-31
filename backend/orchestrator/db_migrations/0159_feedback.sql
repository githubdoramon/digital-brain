SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- Only opaque call references and request fingerprints live on unreviewed items.
ALTER TABLE proactive_jobs ADD COLUMN model_calls jsonb NOT NULL DEFAULT '[]';
ALTER TABLE proactive_work ADD COLUMN model_calls jsonb NOT NULL DEFAULT '[]';
ALTER TABLE proactive_subjects ADD COLUMN model_calls jsonb NOT NULL DEFAULT '[]';

CREATE TABLE feedback_origins (
    owner_email text NOT NULL,
    proposal_id text UNIQUE REFERENCES intelligence_proposals ON DELETE CASCADE,
    visit_id text UNIQUE REFERENCES proposed_events ON DELETE CASCADE,
    initial_calls jsonb NOT NULL,
    latest_review jsonb NOT NULL DEFAULT '[]',
    CHECK (num_nonnulls(proposal_id,visit_id)=1)
);

CREATE TABLE feedback_cases (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_email text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL,
    trial_id uuid REFERENCES project_brief_trials ON DELETE CASCADE,
    work_id uuid,
    subject_ref text,
    job_id bigint REFERENCES proactive_jobs ON DELETE CASCADE,
    proposal_id text REFERENCES intelligence_proposals ON DELETE CASCADE,
    visit_id text REFERENCES proposed_events ON DELETE CASCADE,
    FOREIGN KEY(trial_id,work_id) REFERENCES proactive_work ON DELETE CASCADE,
    FOREIGN KEY(trial_id,subject_ref) REFERENCES proactive_subjects ON DELETE CASCADE,
    CHECK (CASE WHEN kind IN ('missed_work','missed_task','missed_event')
        THEN num_nonnulls(work_id,subject_ref,job_id,proposal_id,visit_id,trial_id)=0
             AND action='feedback' AND reason='missed'
        ELSE num_nonnulls(work_id,subject_ref,job_id,proposal_id,visit_id)=1
             AND ((trial_id IS NULL) = (proposal_id IS NOT NULL OR visit_id IS NOT NULL)) END),
    title text NOT NULL,
    original jsonb NOT NULL,
    action text NOT NULL,
    changes jsonb NOT NULL,
    reason text NOT NULL DEFAULT '',
    note text NOT NULL DEFAULT '',
    expected text NOT NULL DEFAULT '',
    review jsonb,
    revision integer NOT NULL DEFAULT 1
);
CREATE INDEX feedback_inbox ON feedback_cases(owner_email,id DESC);
CREATE INDEX feedback_trial ON feedback_cases(trial_id);
CREATE INDEX feedback_proposal ON feedback_cases(proposal_id);
CREATE INDEX feedback_visit ON feedback_cases(visit_id);
CREATE INDEX feedback_job ON feedback_cases(job_id);
CREATE TABLE feedback_calls (
    case_id bigint REFERENCES feedback_cases ON DELETE CASCADE,
    position integer NOT NULL,
    reference jsonb NOT NULL,
    state text NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    due timestamptz NOT NULL DEFAULT now(),
    failure text,
    exchange jsonb,
    PRIMARY KEY(case_id,position)
);
CREATE INDEX feedback_pending ON feedback_calls(due,case_id) WHERE state='pending';
ALTER TABLE feedback_cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE feedback_origins ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON feedback_cases TO brain_personal USING(owner_email=graph_session_owner());
CREATE POLICY personal_owner ON feedback_origins TO brain_personal USING(owner_email=graph_session_owner());
CREATE POLICY personal_owner ON feedback_calls TO brain_personal USING(
    EXISTS(SELECT FROM feedback_cases f WHERE f.id=case_id AND f.owner_email=graph_session_owner()));
GRANT SELECT,INSERT,UPDATE,DELETE ON feedback_cases,feedback_origins,feedback_calls TO brain_personal;
GRANT USAGE,SELECT ON SEQUENCE feedback_cases_id_seq TO brain_personal;

-- Withdraw snapshots and captured exchanges with their trial evidence.
CREATE FUNCTION withdraw_feedback() RETURNS trigger LANGUAGE plpgsql SET search_path=brain,pg_catalog AS $$
BEGIN
 IF TG_TABLE_NAME='proactive_jobs' THEN
   DELETE FROM feedback_cases WHERE trial_id=NEW.trial_id AND job_id=NEW.id;
 ELSIF TG_TABLE_NAME='proactive_work' THEN
   DELETE FROM feedback_cases WHERE trial_id=NEW.trial_id AND work_id=NEW.id;
 ELSE
   DELETE FROM feedback_cases WHERE trial_id=NEW.trial_id AND subject_ref=NEW.ref;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER withdraw_job_feedback AFTER UPDATE OF withheld ON proactive_jobs
 FOR EACH ROW WHEN(NEW.withheld) EXECUTE FUNCTION withdraw_feedback();
CREATE TRIGGER withdraw_work_feedback AFTER UPDATE OF withheld ON proactive_work
 FOR EACH ROW WHEN(NEW.withheld) EXECUTE FUNCTION withdraw_feedback();
CREATE TRIGGER withdraw_subject_feedback AFTER UPDATE OF record,note ON proactive_subjects
 FOR EACH ROW WHEN(NEW.record?'unavailable' OR (OLD.note?'basis' AND NOT NEW.note?'basis' AND NEW.note_refs IS NULL))
 EXECUTE FUNCTION withdraw_feedback();
