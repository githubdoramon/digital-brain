SET LOCAL search_path=brain,brain_graph,public;

ALTER TABLE project_brief_trials ADD COLUMN baseline_snapshot pg_snapshot;
ALTER TABLE project_brief_arrivals ADD COLUMN source_transaction xid8;

-- Capture independently of trial visibility. The dispatcher can only see
-- committed source rows, and delivers or acknowledges them in one transaction.
CREATE TABLE project_brief_source_queue (
    source_id BIGINT PRIMARY KEY REFERENCES intelligence_sources ON DELETE CASCADE,
    owner_email TEXT,
    source_transaction xid8 NOT NULL,
    arrived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION project_brief_capture_arrival() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    IF NEW.kind IN ('message', 'event', 'document', 'chat')
       AND NEW.payload->>'excluded' IS DISTINCT FROM 'true'
       AND coalesce(NEW.payload->>'learning_owner', '') = ''
       AND coalesce(NEW.payload->>'evidence_origin', '') <> 'app_generated'
    THEN
        INSERT INTO project_brief_source_queue(source_id, owner_email, source_transaction)
        VALUES (NEW.source_id, NEW.owner_email, pg_current_xact_id());
    END IF;
    RETURN NEW;
END $$;
