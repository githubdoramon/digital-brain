SET LOCAL search_path=brain,brain_graph,pg_catalog;

ALTER TABLE intelligence_state ADD COLUMN owner_tasks_only boolean NOT NULL DEFAULT false;

-- Hints for routing only. Read the actual proposal, evidence and links again at review time.
CREATE TABLE intelligence_work_watch (
    proposal_id text PRIMARY KEY REFERENCES intelligence_proposals ON DELETE CASCADE,
    user_email text NOT NULL REFERENCES intelligence_state ON DELETE CASCADE,
    subjects text[] NOT NULL,
    arrivals bigint[] NOT NULL DEFAULT '{}',
    knowledge_ids text[] NOT NULL DEFAULT '{}',
    generation bigint NOT NULL DEFAULT 0,
    ready_at timestamptz,
    lease_until timestamptz,
    lease_token text,
    attempts integer NOT NULL DEFAULT 0,
    reviewed_at timestamptz,
    outcome text
);
CREATE INDEX work_watch_subjects ON intelligence_work_watch USING gin(subjects);
CREATE INDEX work_watch_ready ON intelligence_work_watch(user_email,ready_at) WHERE ready_at IS NOT NULL;
CREATE INDEX work_watch_active ON intelligence_work_watch(user_email,lease_until) WHERE lease_until IS NOT NULL;

CREATE FUNCTION intelligence_stop_watching() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    UPDATE intelligence_work_watch SET subjects='{}',arrivals='{}',knowledge_ids='{}',
        ready_at=NULL,lease_until=NULL,lease_token=NULL,outcome=NEW.status
        WHERE user_email=NEW.user_email AND proposal_id=NEW.proposal_id;
    RETURN NEW;
END $$;
CREATE TRIGGER closed_work AFTER UPDATE OF status ON intelligence_proposals
    FOR EACH ROW WHEN (OLD.status='pending' AND
        (NEW.status IN ('dismissed','expired') OR (NEW.status='accepted' AND NEW.kind='event')))
    EXECUTE FUNCTION intelligence_stop_watching();

-- A source insert must not wait on a model review or update a task. Queue only an ID.
CREATE TABLE intelligence_work_arrivals (
    source_id bigint PRIMARY KEY REFERENCES intelligence_sources ON DELETE CASCADE,
    user_email text NOT NULL
);
CREATE INDEX work_arrivals_owner ON intelligence_work_arrivals(user_email,source_id);
CREATE FUNCTION intelligence_work_arrival() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE refs text[];
BEGIN
    IF NEW.historical OR NEW.owner_email IS NULL OR NEW.kind NOT IN ('message','event','document')
       OR NEW.payload @> '{"deleted":true}' OR NEW.payload @> '{"forwarded":true}'
       OR NEW.payload @> '{"excluded":true}' THEN RETURN NEW; END IF;
    IF NEW.kind='message' THEN
        refs:=ARRAY['conversation:'||(NEW.payload->>'conversation_id')];
    ELSE
        refs:=ARRAY[NEW.kind||':'||NEW.entity_id,'project:'||(NEW.payload->>'project_id'),
                    'contact:'||(NEW.payload->>'contact_id')] ||
              ARRAY(SELECT 'contact:'||value FROM jsonb_array_elements_text(
                   CASE WHEN jsonb_typeof(NEW.payload->'confirmed_contact_ids')='array'
                        THEN NEW.payload->'confirmed_contact_ids' ELSE '[]' END) LIMIT 64);
    END IF;
    IF EXISTS (SELECT FROM intelligence_work_watch WHERE user_email=NEW.owner_email
               AND (subjects && refs OR (NEW.kind IN ('event','document') AND cardinality(subjects)>0))) THEN
        INSERT INTO intelligence_work_arrivals VALUES (NEW.source_id,NEW.owner_email) ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER work_arrival AFTER INSERT ON intelligence_sources
    FOR EACH ROW EXECUTE FUNCTION intelligence_work_arrival();

-- This preference belongs to the original owner. Leave other accounts unchanged.
UPDATE intelligence_state SET owner_tasks_only=true
WHERE user_email=(SELECT owner_email FROM graph_installation_owner);

ALTER TABLE intelligence_work_watch ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON intelligence_work_watch TO brain_personal
    USING (user_email=brain_graph.graph_session_owner())
    WITH CHECK (user_email=brain_graph.graph_session_owner() AND EXISTS (
        SELECT FROM intelligence_proposals p WHERE p.proposal_id=intelligence_work_watch.proposal_id
        AND p.user_email=intelligence_work_watch.user_email));
GRANT SELECT,INSERT,UPDATE,DELETE ON intelligence_work_watch TO brain_personal;
ALTER TABLE intelligence_work_arrivals ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON intelligence_work_arrivals TO brain_personal
    USING (user_email=brain_graph.graph_session_owner())
    WITH CHECK (user_email=brain_graph.graph_session_owner() AND EXISTS (
        SELECT FROM intelligence_sources s WHERE s.source_id=intelligence_work_arrivals.source_id
        AND s.owner_email=intelligence_work_arrivals.user_email));
GRANT SELECT,INSERT,DELETE ON intelligence_work_arrivals TO brain_personal;
