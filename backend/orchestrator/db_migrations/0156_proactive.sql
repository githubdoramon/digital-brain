SET LOCAL search_path=brain,brain_graph,public;

-- Reuse the trial lease, revision inbox, erasure receipts and one-active-trial invariant.
CREATE TABLE proactive_subjects (
 trial_id uuid REFERENCES project_brief_trials ON DELETE CASCADE,
 ref text NOT NULL,
 record jsonb NOT NULL,
 active boolean NOT NULL DEFAULT true,
 review_at timestamptz,
 note jsonb NOT NULL DEFAULT '{}',
 correction text NOT NULL DEFAULT '',
 version bigint NOT NULL DEFAULT 1,
 PRIMARY KEY(trial_id,ref)
);
CREATE INDEX proactive_due ON proactive_subjects(trial_id,review_at) WHERE active;

CREATE TABLE proactive_jobs (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 trial_id uuid NOT NULL REFERENCES project_brief_trials ON DELETE CASCADE,
 ref text,
 trigger_kind text NOT NULL,
 payload jsonb NOT NULL DEFAULT '{}',
 due timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(),
 attempts integer NOT NULL DEFAULT 0,
 finished_at timestamptz,
 result jsonb,
 FOREIGN KEY(trial_id,ref) REFERENCES proactive_subjects ON DELETE CASCADE
);
CREATE INDEX proactive_pending ON proactive_jobs(trial_id,due,id) WHERE finished_at IS NULL;
CREATE INDEX proactive_history ON proactive_jobs(trial_id,id DESC);
CREATE INDEX proactive_subject_history ON proactive_jobs(trial_id,ref,id DESC);

CREATE TABLE proactive_work (
 trial_id uuid NOT NULL,
 id uuid NOT NULL,
 ref text NOT NULL,
 kind text NOT NULL,
 title text NOT NULL,
 body text NOT NULL,
 links text[] NOT NULL,
 basis jsonb NOT NULL,
 pinned boolean NOT NULL DEFAULT false,
 status text NOT NULL DEFAULT 'ready',
 version bigint NOT NULL DEFAULT 1,
 updated_at timestamptz NOT NULL DEFAULT now(),
 search_at timestamptz,
 seen text[] NOT NULL DEFAULT '{}',
 PRIMARY KEY(trial_id,id),
 FOREIGN KEY(trial_id,ref) REFERENCES proactive_subjects ON DELETE CASCADE
);
CREATE INDEX proactive_search ON proactive_work(trial_id,search_at) WHERE search_at IS NOT NULL;

DO $$
DECLARE tab text;
BEGIN
 FOREACH tab IN ARRAY ARRAY['proactive_jobs','proactive_subjects','proactive_work'] LOOP
   EXECUTE format('ALTER TABLE brain.%I ENABLE ROW LEVEL SECURITY',tab);
   EXECUTE format('CREATE POLICY trial_owner ON brain.%I TO brain_personal USING
     (EXISTS (SELECT FROM brain.project_brief_trials t WHERE t.trial_id=%I.trial_id
       AND t.owner_email=graph_session_owner()))',tab,tab);
   EXECUTE format('GRANT SELECT,INSERT,UPDATE,DELETE ON brain.%I TO brain_personal',tab);
 END LOOP;
END $$;
GRANT USAGE,SELECT ON SEQUENCE proactive_jobs_id_seq TO brain_personal;

-- Match incoming text against persisted subjects without scanning every private record.
ALTER TABLE proactive_subjects ADD COLUMN terms text[] NOT NULL DEFAULT '{}';
CREATE INDEX proactive_terms ON proactive_subjects USING gin(terms) WHERE active;
CREATE INDEX proactive_links ON proactive_subjects USING gin((note->'links')) WHERE active;
CREATE INDEX proactive_basis ON proactive_subjects USING gin((note->'basis')) WHERE active;
CREATE INDEX proactive_inbox_failed ON project_brief_arrivals(trial_id) WHERE outcome='failed';
