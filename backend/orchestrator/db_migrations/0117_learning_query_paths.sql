SET LOCAL search_path=brain,brain_graph,pg_catalog;

CREATE INDEX messaging_recent_context ON messaging_messages(conversation_id,sent_at DESC,message_id)
    WHERE NOT deleted;
CREATE INDEX graph_message_reply_edges ON brain_graph.graph_structure(basis_id,object_id)
    WHERE predicate='REPLY_TO';
CREATE INDEX intelligence_sources_context_recent ON intelligence_sources
    (owner_email,kind,learning_context_id,source_id DESC) WHERE learning_context_id IS NOT NULL;
ALTER TABLE todos ADD COLUMN learning_words tsvector GENERATED ALWAYS AS
    (to_tsvector('simple',description)) STORED;
CREATE INDEX todos_learning_words ON todos USING gin(learning_words);
CREATE INDEX todos_learning_due ON todos(owner_email,due_date) WHERE status='pending';
ALTER TABLE documents ADD COLUMN learning_words tsvector GENERATED ALWAYS AS
    (to_tsvector('simple',title || ' ' || coalesce(content,''))) STORED;
CREATE INDEX documents_learning_words ON documents USING gin(learning_words);
ALTER TABLE events ADD COLUMN learning_words tsvector GENERATED ALWAYS AS
    (to_tsvector('simple',coalesce(title,'') || ' ' || coalesce(summary,''))) STORED;
CREATE INDEX events_learning_words ON events USING gin(learning_words) WHERE NOT is_cancelled;

-- Keep the hot queue and coverage reads independent of the size of source text.
-- The source and receipt remain authoritative. Fence both writers during backfill.
LOCK TABLE intelligence_sources,intelligence_processed,knowledge_learning IN SHARE ROW EXCLUSIVE MODE;
CREATE TABLE intelligence_source_parts (
    source_id bigint NOT NULL REFERENCES intelligence_sources ON DELETE CASCADE,
    part integer NOT NULL,
    owner_email text NOT NULL,
    kind text NOT NULL,
    historical boolean NOT NULL,
    observed_at timestamptz NOT NULL,
    sent_at text,
    learnable boolean NOT NULL,
    processed_at timestamptz,
    knowledge_enqueued boolean NOT NULL,
    PRIMARY KEY (source_id,part)
);
CREATE FUNCTION intelligence_last_part(payload jsonb) RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT greatest(0,(length(coalesce(payload->>'text',''))-1)/5000)
$$;
CREATE VIEW intelligence_part_projection WITH (security_invoker=true) AS
    SELECT s.source_id,p.part,s.owner_email,s.kind,s.historical,s.observed_at,
           s.payload->>'sent_at' AS sent_at,
           (s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)) AS learnable,
           r.processed_at, j.source_id IS NOT NULL AS knowledge_enqueued
    FROM intelligence_sources s
    CROSS JOIN LATERAL generate_series(0,intelligence_last_part(s.payload)) p(part)
    LEFT JOIN intelligence_processed r ON (r.user_email,r.source_id,r.part)=(s.owner_email,s.source_id,p.part)
    LEFT JOIN knowledge_learning j ON (j.user_email,j.source_id,j.part)=(s.owner_email,s.source_id,p.part);
INSERT INTO intelligence_source_parts SELECT * FROM intelligence_part_projection;
CREATE INDEX intelligence_parts_pending ON intelligence_source_parts(owner_email,historical,source_id,part)
    WHERE processed_at IS NULL AND kind IN ('message','event','document');
CREATE INDEX intelligence_parts_review ON intelligence_source_parts(owner_email,observed_at,source_id)
    WHERE NOT historical AND part=0 AND kind IN ('message','event','document');
CREATE INDEX intelligence_parts_unqueued ON intelligence_source_parts(owner_email,source_id,part)
    WHERE learnable AND NOT knowledge_enqueued;
ALTER TABLE intelligence_source_parts ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON intelligence_source_parts TO brain_personal
    USING (owner_email=brain_graph.graph_session_owner());
GRANT SELECT ON intelligence_source_parts TO brain_personal;

CREATE FUNCTION intelligence_sync_source_parts() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,brain,pg_temp AS $$
BEGIN
    IF TG_OP='UPDATE' THEN
        DELETE FROM intelligence_source_parts WHERE source_id=NEW.source_id AND
            part>intelligence_last_part(NEW.payload);
    END IF;
    -- A live insert knows the owner and source ID already. Probe each
    -- receipt by its primary key even when archive statistics are stale.
    INSERT INTO intelligence_source_parts
    SELECT NEW.source_id,p.part,NEW.owner_email,NEW.kind,NEW.historical,NEW.observed_at,
           NEW.payload->>'sent_at',NEW.duplicate_of_source_id IS NULL AND knowledge_source_learnable(NEW.payload),
           (SELECT r.processed_at FROM intelligence_processed r WHERE
                (r.user_email,r.source_id,r.part)=(NEW.owner_email,NEW.source_id,p.part)),
           EXISTS(SELECT FROM knowledge_learning j WHERE
                (j.user_email,j.source_id,j.part)=(NEW.owner_email,NEW.source_id,p.part))
    FROM generate_series(0,intelligence_last_part(NEW.payload)) p(part)
    ON CONFLICT (source_id,part) DO UPDATE SET
        owner_email=excluded.owner_email,kind=excluded.kind,historical=excluded.historical,
        observed_at=excluded.observed_at,sent_at=excluded.sent_at,learnable=excluded.learnable,
        processed_at=excluded.processed_at,knowledge_enqueued=excluded.knowledge_enqueued;
    RETURN NULL;
END $$;
CREATE TRIGGER intelligence_refresh_parts AFTER INSERT OR UPDATE OF
    owner_email,kind,historical,observed_at,payload,duplicate_of_source_id ON intelligence_sources
    FOR EACH ROW EXECUTE FUNCTION intelligence_sync_source_parts();

CREATE FUNCTION intelligence_sync_processed_part() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,brain,pg_temp AS $$
BEGIN
    IF TG_OP<>'INSERT' THEN
        PERFORM FROM intelligence_sources WHERE source_id=OLD.source_id FOR NO KEY UPDATE;
        IF TG_TABLE_NAME='intelligence_processed' THEN
            UPDATE intelligence_source_parts SET processed_at=NULL
            WHERE (source_id,part,owner_email)=(OLD.source_id,OLD.part,OLD.user_email);
        ELSE
            UPDATE intelligence_source_parts SET knowledge_enqueued=false
            WHERE (source_id,part,owner_email)=(OLD.source_id,OLD.part,OLD.user_email);
        END IF;
    END IF;
    IF TG_OP<>'DELETE' THEN
        PERFORM FROM intelligence_sources WHERE source_id=NEW.source_id FOR NO KEY UPDATE;
        IF TG_TABLE_NAME='intelligence_processed' THEN
            UPDATE intelligence_source_parts SET processed_at=NEW.processed_at
            WHERE (source_id,part,owner_email)=(NEW.source_id,NEW.part,NEW.user_email);
        ELSE
            UPDATE intelligence_source_parts SET knowledge_enqueued=true
            WHERE (source_id,part,owner_email)=(NEW.source_id,NEW.part,NEW.user_email);
        END IF;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER intelligence_refresh_receipt AFTER INSERT OR UPDATE OR DELETE ON intelligence_processed
    FOR EACH ROW EXECUTE FUNCTION intelligence_sync_processed_part();
CREATE TRIGGER intelligence_refresh_knowledge AFTER INSERT OR UPDATE OF source_id,part,user_email OR DELETE ON knowledge_learning
    FOR EACH ROW EXECUTE FUNCTION intelligence_sync_processed_part();
REVOKE ALL ON FUNCTION intelligence_sync_source_parts(),intelligence_sync_processed_part() FROM PUBLIC;
ANALYZE intelligence_source_parts;
ANALYZE todos (owner_email,status,due_date,learning_words);
ANALYZE documents (learning_words);
ANALYZE events (is_cancelled,learning_words);

-- Bulk counterpart of graph_can_read_nodes for ranked search. Carry each root
-- through the dependency closure so a hidden input excludes only its consumers.
CREATE FUNCTION brain_graph.graph_readable_roots(roots bigint[]) RETURNS TABLE(node_id bigint)
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
    WITH RECURSIVE required(root,id) AS (
        SELECT r,r FROM unnest(roots) r
        UNION
        SELECT r.root,i.input_id FROM required r CROSS JOIN LATERAL (
            SELECT input_id FROM graph_required_inputs WHERE dependent_id=r.id
            UNION ALL SELECT object_id FROM graph_structure WHERE basis_id=r.id AND predicate IN
                ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD',
                 'REVISION_OF','DELIVERED_IN','ACTION_ON')
            UNION ALL SELECT c.source_id FROM graph_record_citations c JOIN graph_nodes n ON n.node_id=c.record_id
                WHERE c.record_id=r.id AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
            -- Only assertion heads have participants, citations and transitive version pins.
            UNION ALL SELECT d.input_id FROM graph_assertion_versions v
                CROSS JOIN LATERAL graph_inputs_for(v.assertion_id) d
                WHERE v.assertion_id=r.id AND v.replaced_at IS NULL AND NOT v.archived_snapshot
        ) i
    ), checked AS MATERIALIZED (
        SELECT ids.id FROM (SELECT DISTINCT id FROM required) ids
        JOIN graph_nodes n ON n.node_id=ids.id AND n.current_eligible
            AND n.erased_at IS NULL AND n.retired_at IS NULL
        JOIN graph_scopes s ON s.scope_id=n.scope_id AND s.owner_email=graph_session_owner()
        JOIN graph_read_grants g ON g.node_id=n.node_id AND g.audience_scope=s.scope_id
        WHERE NOT EXISTS (SELECT FROM graph_output_holds h WHERE h.output_id=ids.id)
            AND CASE WHEN EXISTS (SELECT FROM graph_node_origins o WHERE o.node_id=ids.id
                          AND o.relation IN ('messaging_conversations','messaging_messages'))
                      OR EXISTS (SELECT FROM graph_saved_waits w WHERE w.assertion_id=ids.id)
                THEN NOT graph_native_denies(ids.id) ELSE true END
    )
    SELECT r.root FROM required r LEFT JOIN checked c USING(id)
    GROUP BY r.root HAVING count(*)=count(c.id)
$$;
REVOKE ALL ON FUNCTION brain_graph.graph_readable_roots(bigint[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION brain_graph.graph_readable_roots(bigint[]) TO brain_personal;

-- Resolve the unique native origin before checking its dependencies. Applying
-- visibility to a scan of all same-kind nodes is particularly costly on imports.
CREATE OR REPLACE FUNCTION brain_graph.graph_read_origin(expected_kind text,namespace text,address jsonb)
RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,brain_graph,brain,pg_temp AS $$
    WITH candidate AS MATERIALIZED (
        SELECT o.node_id FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
        WHERE (o.relation,o.row_key)=(namespace,address) AND n.kind=expected_kind
    )
    SELECT node_id FROM candidate WHERE graph_can_read_nodes(ARRAY[node_id])
$$;
