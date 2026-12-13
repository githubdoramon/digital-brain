SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- The receipt still owns fairness, leases and retry limits. A wait is one
-- unresolved assertion, never an accepted fact or an instruction.
CREATE TABLE knowledge_waits (
    user_email text NOT NULL,
    source_id bigint NOT NULL,
    part integer NOT NULL,
    claim_key text NOT NULL,
    claim jsonb NOT NULL,
    contacts text[] NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT now(),
    wake jsonb,
    seen text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY(user_email,source_id,part,claim_key),
    FOREIGN KEY(user_email,source_id,part) REFERENCES knowledge_learning ON DELETE CASCADE
);
CREATE INDEX knowledge_wait_contacts ON knowledge_waits USING gin(contacts);
CREATE INDEX knowledge_wait_ready ON knowledge_waits(user_email,source_id,part) WHERE wake IS NOT NULL;
ALTER TABLE knowledge_waits ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON knowledge_waits TO brain_personal
    USING (user_email=brain_graph.graph_session_owner());
GRANT SELECT,INSERT,UPDATE,DELETE ON knowledge_waits TO brain_personal;

-- Index actual instants, including offsets. Never sort a whole conversation
-- or rely on import order. Keep the source projection narrow.
ALTER TABLE intelligence_sources ADD COLUMN learning_at timestamptz;
CREATE FUNCTION knowledge_set_time() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    NEW.learning_at:=coalesce(nullif(NEW.payload->>'sent_at','')::timestamptz,NEW.observed_at);
    RETURN NEW;
END $$;
CREATE TRIGGER knowledge_time BEFORE INSERT OR UPDATE OF payload,observed_at ON intelligence_sources
    FOR EACH ROW EXECUTE FUNCTION knowledge_set_time();
UPDATE intelligence_sources SET learning_at=coalesce(nullif(payload->>'sent_at','')::timestamptz,observed_at)
    WHERE kind IN ('message','chat');
CREATE INDEX knowledge_neighbors ON intelligence_sources(owner_email,kind,learning_context_id,learning_at,source_id)
    WHERE duplicate_of_source_id IS NULL AND learning_context_id IS NOT NULL;

-- Only previously deferred receipts need classification. Leave on-demand
-- boundaries, running leases, failures, historical flags and completed work alone.
UPDATE knowledge_learning j SET status='pending',attempts=0,next_attempt_at=now()
FROM intelligence_sources s WHERE j.source_id=s.source_id AND j.user_email=s.owner_email
    AND j.status='deferred' AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload);

-- Chat capture: the periodic, bounded dependency check now owns wakeups.
CREATE OR REPLACE FUNCTION knowledge_capture_chat() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE owner TEXT; src BIGINT; command_owner TEXT;
BEGIN
    SELECT user_email INTO owner FROM conversation_threads WHERE id=NEW.thread_id;
    IF NEW.role='user' AND owner IS NOT NULL THEN
        command_owner := NEW.metadata->>'learning_owner';
        IF COALESCE(command_owner,'')='' AND NEW.content ~* '^/(contact|event)(\s|$)' THEN
            command_owner := lower(substring(NEW.content from '^/([[:alpha:]]+)'));
        END IF;
        PERFORM intelligence_store_source('chat',NEW.message_id::text,owner,
            jsonb_build_object('text',NEW.content,'thread_id',NEW.thread_id,
                'sent_at',COALESCE(NEW.metadata->'request_time'->>'sent_at',NEW.created_at::text),
                'timezone',NEW.metadata->'request_time'->>'timezone',
                'learning_owner',command_owner,'outgoing',TRUE));
        SELECT source_id INTO src FROM intelligence_sources
            WHERE kind='chat' AND entity_id=NEW.message_id::text ORDER BY source_id DESC LIMIT 1;
        IF COALESCE(command_owner,'')='' THEN
            INSERT INTO knowledge_learning(user_email,source_id,historical)
                VALUES(owner,src,FALSE) ON CONFLICT DO NOTHING;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
