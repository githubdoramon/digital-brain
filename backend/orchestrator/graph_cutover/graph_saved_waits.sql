-- Install after graph_messenger.sql with the graph and native schemas on search_path.
INSERT INTO graph_predicates VALUES ('SAVED_WAIT','claim','SAVED_WAIT',false) ON CONFLICT DO NOTHING;

-- One epoch per conversation also covers an answer that arrives before the wait is saved.
CREATE TABLE IF NOT EXISTS graph_wait_epochs (
    conversation_id text PRIMARY KEY REFERENCES messaging_conversations ON DELETE CASCADE,
    generation bigint NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS graph_saved_waits (
    knowledge_id text PRIMARY KEY REFERENCES graph_claim_keys(knowledge_id) ON DELETE CASCADE,
    assertion_id bigint UNIQUE REFERENCES graph_assertions,
    question_node bigint REFERENCES graph_nodes,
    question_source bigint REFERENCES graph_nodes,
    conversation_id text REFERENCES graph_wait_epochs ON DELETE CASCADE,
    checked_generation bigint, retry_after timestamptz NOT NULL DEFAULT '-infinity'
);
CREATE TABLE IF NOT EXISTS graph_wait_origins (
    assertion_id bigint PRIMARY KEY REFERENCES graph_assertions,
    knowledge_id text NOT NULL REFERENCES graph_claim_keys(knowledge_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS graph_waits_history ON graph_wait_origins(knowledge_id);
CREATE INDEX IF NOT EXISTS graph_waits_conversation ON graph_saved_waits(conversation_id);
-- A binding without a unique archive citation is held for repair. Never serve its legacy prose.
CREATE OR REPLACE FUNCTION graph_bind_saved_wait(k graph_claim_rows) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE prior bigint; q record; scope bigint; aid bigint; stamp timestamptz:=clock_timestamp();
BEGIN
    SELECT assertion_id INTO prior FROM graph_saved_waits WHERE knowledge_id=k.knowledge_id;
    IF prior IS NOT NULL THEN
        UPDATE graph_nodes SET retired_at=stamp WHERE node_id=prior;
    END IF;
    DELETE FROM graph_saved_waits WHERE knowledge_id=k.knowledge_id;
    IF k.predicate !~ '(^|[_.-])(waiting_for|open_question)([_.-]|$)' OR NOT EXISTS (
        SELECT FROM jsonb_array_elements(k.evidence) e JOIN intelligence_sources s
        ON s.source_id=CASE WHEN pg_input_is_valid(e->>'source_id','bigint') THEN (e->>'source_id')::bigint END WHERE s.kind='message') THEN RETURN; END IF;
    INSERT INTO graph_saved_waits(knowledge_id) VALUES(k.knowledge_id);
    IF k.deleted_at IS NOT NULL OR k.status<>'current' THEN RETURN; END IF;
    -- The archive handoff can identify the question automatically only for one distinct pin.
    IF (SELECT count(DISTINCT e->>'source_id') FROM jsonb_array_elements(k.evidence) e)<>1 THEN RETURN; END IF;
    SELECT m.conversation_id,s.payload->>'text' AS original_text,m.sent_at,o.node_id AS message_node,src.node_id AS source_node,n.scope_id INTO q
      FROM intelligence_sources s JOIN graph_node_origins src ON src.relation='intelligence_sources'
      AND src.row_key=jsonb_build_array(s.source_id::text)
      JOIN graph_structure g ON g.basis_id=src.node_id AND g.predicate='SOURCE_RECORD'
      JOIN graph_node_origins o ON o.node_id=g.object_id AND o.relation='messaging_messages'
      JOIN messaging_messages m ON m.message_id=o.row_key->>0 JOIN graph_nodes n ON n.node_id=o.node_id
      JOIN graph_scopes sc ON sc.scope_id=n.scope_id
      WHERE s.source_id=CASE WHEN pg_input_is_valid(k.evidence->0->>'source_id','bigint') THEN (k.evidence->0->>'source_id')::bigint END AND s.kind='message'
        AND s.owner_email=k.user_email AND sc.owner_email=k.user_email;
    IF NOT FOUND THEN RETURN; END IF;
    scope:=q.scope_id;
    INSERT INTO graph_wait_epochs(conversation_id) VALUES(q.conversation_id) ON CONFLICT DO NOTHING;
    aid:=graph_new_node('assertion',scope);
    INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,scope,'SAVED_WAIT','claim');
    INSERT INTO graph_wait_origins VALUES(aid,k.knowledge_id);
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,status,recorded_at,qualifiers)
      VALUES(aid,scope,1,'SAVED_WAIT','claim','uncertain',stamp,jsonb_build_object('outcome','pending'));
    INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage)
      VALUES(aid,1,1,q.source_node,jsonb_build_object('sent_at',q.sent_at,'quote',
        CASE WHEN strpos(q.original_text,k.evidence->0->>'quote')>0 THEN k.evidence->0->>'quote' ELSE q.original_text END));
    UPDATE graph_saved_waits SET assertion_id=aid,question_node=q.message_node,question_source=q.source_node,
      conversation_id=q.conversation_id WHERE knowledge_id=k.knowledge_id;
END $$;
-- Only completed claim versions reach this hook, after all sources and participants exist.
CREATE OR REPLACE FUNCTION graph_claim_wait_changed(ident text,prior_data jsonb,prior_evidence jsonb) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE k graph_claim_rows;
BEGIN
 SELECT * INTO STRICT k FROM graph_claim_rows WHERE knowledge_id=ident;
 IF k.predicate !~ '(^|[_.-])(waiting_for|open_question)([_.-]|$)'
  AND NOT EXISTS(SELECT FROM graph_saved_waits WHERE knowledge_id=ident) THEN RETURN; END IF;
 IF prior_data IS NOT NULL AND
   (prior_data->>'statement',prior_data->>'predicate',prior_data->>'status',prior_data->>'deleted_at',prior_data->>'subject_ref')
     IS NOT DISTINCT FROM (k.statement,k.predicate,k.status,k.deleted_at::text,k.subject_ref)
   AND EXISTS(SELECT FROM graph_saved_waits WHERE knowledge_id=ident AND assertion_id IS NOT NULL)
   AND (SELECT array_agg(DISTINCT value ORDER BY value) FROM jsonb_array_elements(prior_evidence)) =
       (SELECT array_agg(DISTINCT value ORDER BY value) FROM jsonb_array_elements(k.evidence)) THEN RETURN; END IF;
 PERFORM graph_bind_saved_wait(k);
END $$;
SELECT graph_bind_saved_wait(k) FROM graph_claim_rows k WHERE k.predicate ~ '(^|[_.-])(waiting_for|open_question)([_.-]|$)'
AND NOT EXISTS (SELECT FROM graph_saved_waits w WHERE w.knowledge_id=k.knowledge_id);

-- Short local effects and their acknowledgments use the same transaction. Each
-- consumer has an independent receipt per committed change. Sequence numbers
-- order ready work only; a lower number can commit after a higher number.
CREATE TABLE IF NOT EXISTS graph_change_consumers (
    consumer text PRIMARY KEY, kinds text[] NOT NULL CHECK(cardinality(kinds)>0)
);
CREATE TABLE IF NOT EXISTS graph_change_deliveries (
    consumer text REFERENCES graph_change_consumers, change_id bigint REFERENCES graph_changes,
    acknowledged_at timestamptz, PRIMARY KEY(consumer,change_id)
);
CREATE INDEX IF NOT EXISTS graph_deliveries_pending ON graph_change_deliveries(consumer,change_id)
    WHERE acknowledged_at IS NULL;
CREATE OR REPLACE FUNCTION graph_enqueue_change() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO graph_change_deliveries(consumer,change_id)
    SELECT consumer,NEW.change_id FROM graph_change_consumers WHERE NEW.change_kind=ANY(kinds);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_enqueue_change AFTER INSERT ON graph_changes
FOR EACH ROW EXECUTE FUNCTION graph_enqueue_change();
-- Hold the writer lock through registration and backfill so no commit falls
-- between the historical scan and the live subscription.
LOCK TABLE graph_changes IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO graph_change_consumers VALUES('saved_wait_review',
    ARRAY['message_revision','message_withheld','message_access','reply_added','reply_removed',
          'thread_parent_added','thread_parent_removed']) ON CONFLICT DO NOTHING;
INSERT INTO graph_change_deliveries(consumer,change_id)
SELECT c.consumer,x.change_id FROM graph_change_consumers c JOIN graph_changes x ON x.change_kind=ANY(c.kinds)
ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS graph_wait_change_conversations (
    change_id bigint REFERENCES graph_changes ON DELETE CASCADE,
    conversation_id text REFERENCES graph_wait_epochs ON DELETE CASCADE,
    generation bigint NOT NULL, PRIMARY KEY(change_id,conversation_id)
);
CREATE OR REPLACE FUNCTION graph_dispatch_wait_changes(batch_size integer) RETURNS integer
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE delivery record; done integer:=0;
BEGIN
    IF batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100 THEN RAISE EXCEPTION 'Invalid batch size'; END IF;
    FOR delivery IN SELECT d.change_id FROM graph_change_deliveries d JOIN graph_changes x USING(change_id)
        JOIN graph_scopes s ON s.scope_id=x.actor_scope
        WHERE d.consumer='saved_wait_review' AND d.acknowledged_at IS NULL
          AND s.owner_email=nullif(current_setting('brain.graph_viewer',true),'')
        ORDER BY d.change_id LIMIT batch_size FOR UPDATE OF d SKIP LOCKED
    LOOP
        -- A new generation can supersede an earlier review's retry delay.
        -- Existing work is processed independently by the fenced reviewer.
        UPDATE graph_saved_waits w SET retry_after='-infinity'
        FROM graph_wait_change_conversations affected JOIN graph_wait_epochs epoch USING(conversation_id)
        WHERE affected.change_id=delivery.change_id AND w.conversation_id=affected.conversation_id
          AND affected.generation=epoch.generation AND w.checked_generation IS DISTINCT FROM epoch.generation;
        UPDATE graph_change_deliveries SET acknowledged_at=clock_timestamp()
            WHERE consumer='saved_wait_review' AND change_id=delivery.change_id;
        done:=done+1;
    END LOOP;
    RETURN done;
END $$;
REVOKE ALL ON FUNCTION graph_enqueue_change(),graph_dispatch_wait_changes(integer) FROM PUBLIC;

CREATE OR REPLACE FUNCTION graph_dirty_saved_waits() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    -- Include the target conversation of an explicit cross-peer reply, including a removed edge.
    WITH changed AS (INSERT INTO graph_wait_epochs(conversation_id,generation)
    SELECT DISTINCT conv,1 FROM (
        SELECT o.row_key->>0 AS conv FROM graph_node_origins o WHERE o.node_id=NEW.subject_id AND o.relation='messaging_conversations'
        UNION ALL
        SELECT target.conversation_id FROM graph_node_origins conv JOIN messaging_messages r ON r.conversation_id=conv.row_key->>0
          JOIN graph_node_origins ro ON ro.relation='messaging_messages' AND ro.row_key=jsonb_build_array(r.message_id)
          JOIN graph_structure edge ON edge.subject_id=ro.node_id AND edge.predicate='REPLY_TO'
          JOIN graph_node_origins dest ON dest.node_id=edge.object_id AND dest.relation='messaging_messages'
          JOIN messaging_messages target ON target.message_id=dest.row_key->>0
          WHERE NEW.change_kind='message_access' AND conv.node_id=NEW.subject_id AND conv.relation='messaging_conversations'
          AND target.conversation_id<>r.conversation_id
        UNION ALL
        SELECT m.conversation_id FROM messaging_messages m JOIN graph_node_origins o ON o.relation='messaging_messages'
          AND o.row_key=jsonb_build_array(m.message_id)
        WHERE o.node_id IN (SELECT NEW.subject_id UNION ALL SELECT object_id FROM graph_structure
            WHERE subject_id=NEW.subject_id AND predicate='REPLY_TO'
            UNION ALL SELECT NEW.old_object_id WHERE NEW.change_kind='reply_removed'
            UNION ALL SELECT NEW.new_object_id WHERE NEW.change_kind='reply_added')
    ) affected ORDER BY conv
    ON CONFLICT(conversation_id) DO UPDATE SET generation=graph_wait_epochs.generation+1 RETURNING conversation_id,generation)
    INSERT INTO graph_wait_change_conversations SELECT NEW.change_id,conversation_id,generation FROM changed;
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_wait_archive_change AFTER INSERT ON graph_changes FOR EACH ROW
WHEN (NEW.change_kind IN ('message_revision','message_withheld','message_access','reply_added','reply_removed','thread_parent_added','thread_parent_removed'))
EXECUTE FUNCTION graph_dirty_saved_waits();

CREATE OR REPLACE VIEW graph_wait_denials AS
SELECT w.assertion_id AS node_id FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
JOIN graph_claim_rows k USING(knowledge_id)
WHERE w.assertion_id IS NOT NULL AND (w.checked_generation IS DISTINCT FROM e.generation
  OR k.status<>'current' OR k.deleted_at IS NOT NULL OR k.valid_until<=now() OR k.valid_from>now());
CREATE OR REPLACE VIEW graph_open_saved_waits AS
SELECT w.knowledge_id,m.body AS title,k.user_email,v.recorded_at,v.version,m.sent_at AS evidence_at
FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
JOIN graph_claim_rows k USING(knowledge_id) JOIN graph_assertion_versions v ON v.assertion_id=w.assertion_id
JOIN graph_node_origins o ON o.node_id=w.question_node AND o.relation='messaging_messages'
JOIN messaging_messages m ON m.message_id=o.row_key->>0
WHERE w.checked_generation=e.generation AND v.replaced_at IS NULL AND v.qualifiers->>'outcome' IN ('open','withdrawn')
AND k.user_email=current_setting('brain.graph_viewer',true) AND k.status='current' AND k.deleted_at IS NULL
AND (k.valid_until IS NULL OR k.valid_until>now()) AND (k.valid_from IS NULL OR k.valid_from<=now())
AND graph_can_read_nodes(ARRAY[w.assertion_id]);
REVOKE ALL ON FUNCTION graph_bind_saved_wait(graph_claim_rows),graph_claim_wait_changed(text,jsonb,jsonb),graph_dirty_saved_waits() FROM PUBLIC;

-- A superseded snapshot can explain an earlier decision while its underlying
-- message, grant and other dependencies remain accessible to this viewer.
CREATE OR REPLACE FUNCTION graph_wait_read_pin(pin bigint) RETURNS boolean
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
    SELECT EXISTS(SELECT FROM graph_nodes n JOIN graph_read_grants g USING(node_id)
      JOIN graph_scopes s ON s.scope_id=g.audience_scope WHERE n.node_id=pin AND n.kind='source_revision'
      AND n.retired_at IS NULL AND n.erased_at IS NULL AND s.owner_email=current_setting('brain.graph_viewer',true))
      AND EXISTS(SELECT FROM graph_structure WHERE basis_id=pin AND predicate='SOURCE_RECORD')
      AND NOT EXISTS(SELECT FROM graph_direct_inputs d WHERE d.dependent_id=pin
        AND NOT graph_can_read_nodes(ARRAY[d.input_id]))
$$;

-- Evaluate the open questions inside the INSERT that stores the rendered briefing.
CREATE OR REPLACE VIEW graph_wait_briefing_inputs AS
 SELECT w.assertion_id,v.version,v.title,v.evidence_at,v.knowledge_id FROM graph_open_saved_waits v
 JOIN graph_saved_waits w USING(knowledge_id) ORDER BY v.evidence_at DESC,v.knowledge_id LIMIT 5;
CREATE OR REPLACE FUNCTION graph_wait_briefing_section() RETURNS text
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT coalesce(E'\n\n## Open questions\n'||string_agg('- '||regexp_replace(title,'[[:space:]]+',' ','g'),
        E'\n' ORDER BY evidence_at DESC,knowledge_id),'') FROM graph_wait_briefing_inputs
$$;
CREATE TABLE IF NOT EXISTS graph_briefing_wait_pins(
 briefing_id text REFERENCES daily_briefings ON DELETE CASCADE,
 assertion_id bigint,version integer,PRIMARY KEY(briefing_id,assertion_id),
 FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions
);
CREATE INDEX IF NOT EXISTS graph_briefing_wait_reverse ON graph_briefing_wait_pins(assertion_id,version);
CREATE OR REPLACE FUNCTION graph_pin_wait_briefing(bid text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE roots bigint[]; proof jsonb;
BEGIN
 IF NOT EXISTS(SELECT FROM daily_briefings WHERE briefing_id=bid AND user_email=current_setting('brain.graph_viewer',true) FOR UPDATE) THEN
    RAISE EXCEPTION 'Unavailable briefing' USING ERRCODE='42501'; END IF;
 DELETE FROM graph_briefing_wait_pins WHERE briefing_id=bid;
 INSERT INTO graph_briefing_wait_pins SELECT bid,assertion_id,version FROM graph_wait_briefing_inputs;
 SELECT array_agg(assertion_id ORDER BY assertion_id) INTO roots FROM graph_briefing_wait_pins WHERE briefing_id=bid;
 IF roots IS NOT NULL THEN
   proof:=graph_packet_manifest(roots);
   IF NOT graph_validate_packet(roots,proof) THEN RAISE EXCEPTION 'Briefing evidence changed' USING ERRCODE='40001'; END IF;
 END IF;
END $$;
CREATE OR REPLACE VIEW graph_visible_briefings WITH (security_barrier=true) AS
 SELECT b.* FROM daily_briefings b WHERE b.user_email=current_setting('brain.graph_viewer',true)
  AND NOT EXISTS(SELECT FROM graph_briefing_wait_pins p WHERE p.briefing_id=b.briefing_id AND
    NOT graph_can_read_version(p.assertion_id,p.version));
