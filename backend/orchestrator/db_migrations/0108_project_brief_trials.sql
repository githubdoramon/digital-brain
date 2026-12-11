SET LOCAL search_path=brain,brain_graph,public;

CREATE TABLE project_brief_trials (
    trial_id UUID PRIMARY KEY,
    owner_email TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    stopped_at TIMESTAMPTZ,
    state JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    lease_token UUID,
    lease_until TIMESTAMPTZ,
    retry_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX project_brief_one_active_trial
    ON project_brief_trials(owner_email) WHERE stopped_at IS NULL;
CREATE INDEX project_brief_trial_history ON project_brief_trials(owner_email, started_at DESC);

CREATE TABLE project_brief_arrivals (
    arrival_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id UUID NOT NULL REFERENCES project_brief_trials ON DELETE CASCADE,
    source_id BIGINT NOT NULL REFERENCES intelligence_sources ON DELETE CASCADE,
    arrived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    outcome TEXT,
    review JSONB,
    UNIQUE (trial_id, source_id)
);
CREATE INDEX project_brief_pending_arrivals ON project_brief_arrivals(trial_id, arrival_id)
    WHERE outcome IS NULL;
CREATE INDEX project_brief_arrival_source ON project_brief_arrivals(source_id);

CREATE TABLE project_brief_inputs (
    trial_id UUID NOT NULL REFERENCES project_brief_trials ON DELETE CASCADE,
    node_id BIGINT NOT NULL,
    source_id BIGINT REFERENCES intelligence_sources ON DELETE CASCADE,
    context_only BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (trial_id, node_id)
);
CREATE INDEX project_brief_input_source ON project_brief_inputs(source_id);

-- Subscribe in the source transaction, including during initial brief generation.
-- A serial cursor could miss an earlier source ID committed by a slower writer.
CREATE FUNCTION project_brief_capture_arrival() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF NEW.kind IN ('message', 'event', 'document', 'chat')
       AND NEW.payload->>'excluded' IS DISTINCT FROM 'true'
       AND coalesce(NEW.payload->>'learning_owner', '') = ''
       AND coalesce(NEW.payload->>'evidence_origin', '') <> 'app_generated'
    THEN
        INSERT INTO project_brief_arrivals(trial_id, source_id)
        SELECT trial_id, NEW.source_id FROM project_brief_trials
        WHERE stopped_at IS NULL AND (NEW.owner_email IS NULL OR owner_email=NEW.owner_email)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER project_brief_source_arrival AFTER INSERT ON intelligence_sources
    FOR EACH ROW EXECUTE FUNCTION project_brief_capture_arrival();

-- Inference and its saved derivatives share the source's erasure boundary.
CREATE FUNCTION project_brief_erase_input() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    DELETE FROM project_brief_trials t USING project_brief_inputs i
    WHERE t.trial_id=i.trial_id AND i.source_id=OLD.source_id;
    RETURN OLD;
END $$;
CREATE TRIGGER project_brief_source_erasure BEFORE DELETE ON intelligence_sources
    FOR EACH ROW EXECUTE FUNCTION project_brief_erase_input();
