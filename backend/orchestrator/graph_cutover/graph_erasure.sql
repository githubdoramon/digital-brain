-- Erasure and ordinary domain retirement have different retention rules.
-- Scope and timestamps are sufficient for audit and retries. Hold records
-- point to the existing protected row and never duplicate its prose.
CREATE TABLE graph_erasure_receipts (
 node_id bigint PRIMARY KEY REFERENCES graph_nodes,
 scope_id bigint NOT NULL REFERENCES graph_scopes,
 erased_at timestamptz NOT NULL
);
CREATE TABLE graph_output_holds (
 output_id bigint REFERENCES graph_nodes,
 erasure_id bigint REFERENCES graph_erasure_receipts,
 PRIMARY KEY(output_id,erasure_id)
);
CREATE TABLE graph_erased_archive_slots (
 address_hash bytea PRIMARY KEY
);
CREATE FUNCTION graph_archive_slot(account text, chat text, external_key text, parent_key text)
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT sha256(convert_to(jsonb_build_array(account,chat,external_key,parent_key)::text,'UTF8'))
$$;
CREATE FUNCTION graph_archive_slot_erased(account text, chat text, external_key text, parent_key text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE address bytea:=graph_archive_slot(account,chat,external_key,coalesce(parent_key,''));
BEGIN
 IF address IS NULL THEN RETURN false; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(encode(address,'hex'),0));
 RETURN EXISTS(SELECT FROM graph_erased_archive_slots WHERE address_hash=address);
END $$;

CREATE TABLE graph_erased_source_snapshots (address_hash bytea PRIMARY KEY);
CREATE FUNCTION graph_source_snapshot(kind text, entity_key text, owner text, fingerprint text)
RETURNS bytea LANGUAGE sql IMMUTABLE AS $$
 SELECT sha256(convert_to(jsonb_build_array(kind,entity_key,owner,fingerprint)::text,'UTF8'))
$$;
CREATE FUNCTION graph_reject_erased_snapshot() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE address bytea:=graph_source_snapshot(NEW.kind,NEW.entity_id,NEW.owner_email,NEW.fingerprint);
BEGIN
 PERFORM pg_advisory_xact_lock(hashtextextended(encode(address,'hex'),0));
 IF EXISTS(SELECT FROM graph_erased_source_snapshots WHERE address_hash=address) THEN RETURN NULL; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_reject_erased_snapshot BEFORE INSERT ON intelligence_sources
 FOR EACH ROW EXECUTE FUNCTION graph_reject_erased_snapshot();
CREATE FUNCTION graph_reject_erased_archive_inbox() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF graph_archive_slot_erased(NEW.account_id,NEW.payload->>'chat',NEW.payload->>'id',NEW.payload->>'thread_parent') THEN RETURN NULL; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_reject_erased_archive_inbox BEFORE INSERT ON messaging_inbox
 FOR EACH ROW EXECUTE FUNCTION graph_reject_erased_archive_inbox();

CREATE VIEW graph_conversation_messages WITH (security_barrier=true) AS
 SELECT m.* FROM conversation_messages m JOIN graph_node_origins o
 ON o.relation='conversation_messages' AND o.row_key=jsonb_build_array(m.message_id::text)
 JOIN graph_nodes n USING(node_id) WHERE n.erased_at IS NULL
 AND NOT EXISTS(SELECT FROM graph_output_holds h WHERE h.output_id=n.node_id);

CREATE OR REPLACE FUNCTION graph_hold_denies(target bigint) RETURNS boolean
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT EXISTS(SELECT FROM graph_output_holds WHERE output_id=target)
$$;

CREATE TABLE graph_erased_contact_addresses (address_hash bytea PRIMARY KEY);

CREATE FUNCTION graph_contact_erasure_addresses(native_id text, provider_id text)
RETURNS TABLE(address bytea) LANGUAGE sql IMMUTABLE AS $$
 SELECT sha256(convert_to(jsonb_build_array(namespace,key)::text,'UTF8'))
 FROM (VALUES ('contact',native_id),('provider',provider_id)) k(namespace,key)
 WHERE key IS NOT NULL ORDER BY 1
$$;

CREATE FUNCTION graph_reject_erased_contact() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE key_hash bytea;
BEGIN
 FOR key_hash IN SELECT address FROM graph_contact_erasure_addresses(NEW.contact_id,NEW.external_id) LOOP
   PERFORM pg_advisory_xact_lock(hashtextextended(encode(key_hash,'hex'),0));
   IF EXISTS(SELECT FROM graph_erased_contact_addresses WHERE address_hash=key_hash) THEN
     RAISE EXCEPTION 'Erased contact address' USING ERRCODE='55000';
   END IF;
 END LOOP;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_reject_erased_contact BEFORE INSERT OR UPDATE OF contact_id,external_id ON contacts
 FOR EACH ROW EXECUTE FUNCTION graph_reject_erased_contact();

CREATE FUNCTION graph_erase_node(target bigint, contact_owner text) RETURNS jsonb
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE own bigint; actor text; shared_contact boolean:=contact_owner IS NOT NULL;
 item graph_nodes; erased bigint[]; payload_nodes bigint[]; invalid bigint[]; source_keys bigint[];
 messages text[]; chat_id bigint; local_thread text; observed timestamptz; stamp timestamptz:=clock_timestamp();
 held integer; rec record; contact_key text; provider_contact_key text; key_hash bytea;
BEGIN
 IF shared_contact THEN
   actor:=contact_owner;
   IF NOT EXISTS(SELECT FROM graph_scopes WHERE owner_email=actor) OR EXISTS(
      SELECT FROM messaging_accounts WHERE user_email<>actor
      UNION ALL SELECT FROM conversation_threads WHERE user_email<>actor
      UNION ALL SELECT FROM graph_claim_keys k JOIN graph_nodes n ON n.node_id=k.assertion_id
        JOIN graph_scopes s USING(scope_id) WHERE s.owner_email<>actor AND n.erased_at IS NULL
   ) THEN RAISE EXCEPTION 'Contact erasure requires the single Brain owner' USING ERRCODE='42501'; END IF;
   SELECT scope_id INTO STRICT own FROM graph_scopes WHERE owner_email IS NULL;
   PERFORM pg_advisory_xact_lock(hashtextextended('knowledge:'||actor,0));
 ELSE
   actor:=current_setting('brain.graph_viewer',true);
   own:=graph_task_actor();
   PERFORM pg_advisory_xact_lock(hashtextextended('knowledge:'||actor,0));
 END IF;
 SELECT * INTO item FROM graph_nodes n WHERE n.node_id=target AND n.scope_id=own;
 IF NOT FOUND OR (shared_contact AND item.kind<>'contact')
    OR (NOT shared_contact AND item.kind NOT IN ('assertion','chat_message','message','source_revision')) THEN
   RAISE EXCEPTION 'Unavailable erasure target' USING ERRCODE='42501';
 END IF;
 IF EXISTS(SELECT FROM graph_erasure_receipts WHERE node_id=target) THEN
   RETURN jsonb_build_object('status','already_erased');
 END IF;
 IF item.kind='assertion' AND NOT EXISTS(SELECT FROM graph_claim_keys WHERE assertion_id=target) THEN
   RAISE EXCEPTION 'Unavailable erasure target' USING ERRCODE='42501';
 END IF;
 IF item.erased_at IS NOT NULL THEN RETURN jsonb_build_object('status','already_erased'); END IF;

 IF shared_contact THEN
   IF EXISTS(SELECT FROM graph_binary_heads WHERE predicate='ASSIGNED_TO' AND object_id=target) THEN
     RAISE EXCEPTION 'Contact is assigned to a task. Reassign the task before erasure' USING ERRCODE='55000';
   END IF;
   SELECT CASE WHEN o.relation='contacts' THEN o.row_key->>0 ELSE o.row_key->0->>0 END
   INTO STRICT contact_key FROM graph_node_origins o WHERE o.node_id=target
    AND o.relation IN ('contacts','retired:contacts');
   -- The same opaque ID can name a different contact after retirement.
   -- Only erase native content when the active origin still belongs to this node.
   SELECT c.external_id INTO provider_contact_key FROM contacts c JOIN graph_node_origins o
      ON o.relation='contacts' AND o.row_key=jsonb_build_array(c.contact_id)
   WHERE c.contact_id=contact_key AND o.node_id=target FOR UPDATE OF c;
   IF NOT FOUND AND EXISTS(SELECT FROM contacts WHERE contact_id=contact_key) THEN
     RAISE EXCEPTION 'Contact origin has been reused' USING ERRCODE='55000';
   END IF;
   FOR key_hash IN SELECT address FROM graph_contact_erasure_addresses(contact_key,provider_contact_key) LOOP
     PERFORM pg_advisory_xact_lock(hashtextextended(encode(key_hash,'hex'),0));
     INSERT INTO graph_erased_contact_addresses VALUES(key_hash) ON CONFLICT DO NOTHING;
   END LOOP;
 ELSIF item.kind='chat_message' THEN
   SELECT m.message_id,m.thread_id,m.created_at INTO chat_id,local_thread,observed
   FROM graph_node_origins o JOIN conversation_messages m ON o.row_key=jsonb_build_array(m.message_id::text)
   WHERE o.node_id=target AND o.relation='conversation_messages' FOR UPDATE OF m;
 ELSIF item.kind='message' THEN
   SELECT array_agg(m.message_id),min(m.sent_at) INTO messages,observed
   FROM graph_node_origins o JOIN messaging_messages m ON o.row_key=jsonb_build_array(m.message_id)
   WHERE o.relation='messaging_messages' AND o.node_id=target;
   SELECT array_agg(DISTINCT id) INTO messages FROM (
     SELECT unnest(messages) id
     UNION SELECT current_id FROM messaging_message_redirects WHERE old_id=ANY(messages)
     UNION SELECT old_id FROM messaging_message_redirects WHERE current_id IN (
         SELECT unnest(messages) UNION SELECT current_id FROM messaging_message_redirects WHERE old_id=ANY(messages))
   ) keys;
   -- Ingestion locks the provider slot before touching the archive graph.
   -- Take the same locks before acquiring any graph-node write locks.
   FOR rec IN SELECT DISTINCT m.account_id,c.external_id chat,m.external_id,m.thread_parent
     FROM messaging_messages m JOIN messaging_conversations c USING(conversation_id)
     WHERE m.message_id=ANY(messages)
     ORDER BY m.account_id,c.external_id,m.external_id,m.thread_parent LOOP
     PERFORM graph_archive_slot_erased(rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
     INSERT INTO graph_erased_archive_slots VALUES(graph_archive_slot(rec.account_id,rec.chat,rec.external_id,rec.thread_parent))
       ON CONFLICT DO NOTHING;
     DELETE FROM messaging_pending_mutations p WHERE (p.account_id,p.chat,p.external_id,p.thread_parent)=
       (rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
     DELETE FROM messaging_inbox q WHERE q.account_id=rec.account_id
       AND graph_archive_slot(q.account_id,q.payload->>'chat',q.payload->>'id',coalesce(q.payload->>'thread_parent',''))=
          graph_archive_slot(rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
   END LOOP;
   SELECT array_agg(node_id) INTO payload_nodes FROM graph_node_origins WHERE
     relation IN ('messaging_messages','messaging_revisions','messaging_source_root') AND row_key->>0=ANY(messages);
 END IF;

 -- Capture observations before modifying the archive. Native message
 -- tombstoning may emit a fresh, content-free source after this set is built.
 SELECT array_agg(s.source_id),coalesce(observed,min(s.observed_at)) INTO source_keys,observed
 FROM intelligence_sources s WHERE (s.owner_email=actor OR shared_contact) AND (
   (s.kind='contact_note' AND s.entity_id=contact_key) OR
   (s.kind='chat' AND s.entity_id=chat_id::text) OR (s.kind='message' AND s.entity_id=ANY(messages))
   OR (item.kind='source_revision' AND EXISTS(SELECT FROM graph_node_origins o WHERE o.node_id=target
     AND o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(s.source_id::text))));
 FOR rec IN SELECT graph_source_snapshot(kind,entity_id,owner_email,fingerprint) AS address
    FROM intelligence_sources WHERE source_id=ANY(source_keys) ORDER BY 1 LOOP
    PERFORM pg_advisory_xact_lock(hashtextextended(encode(rec.address,'hex'),0));
    INSERT INTO graph_erased_source_snapshots VALUES(rec.address) ON CONFLICT DO NOTHING;
 END LOOP;
 SELECT array_agg(DISTINCT id) INTO erased FROM (
   SELECT target id UNION SELECT unnest(payload_nodes)
   UNION SELECT node_id FROM graph_node_origins WHERE relation='intelligence_sources'
     AND row_key IN(SELECT jsonb_build_array(n::text) FROM unnest(source_keys) n)
 ) initial;
 SELECT coalesce(observed,min(recorded_at),stamp) INTO observed FROM graph_assertion_versions WHERE assertion_id=target;

 -- Follow exact historical versions as well as today's support. Retain the
 -- typed pins as missing-basis boundaries so removing material cannot make an
 -- outdated conclusion pass validation.
 WITH RECURSIVE affected(id) AS (
   SELECT unnest(erased)
   UNION SELECT next.id FROM affected CROSS JOIN LATERAL (
     SELECT assertion_id id FROM graph_citations WHERE source_id=affected.id
     UNION SELECT assertion_id FROM graph_version_inputs WHERE input_id=affected.id
     UNION SELECT assertion_id FROM graph_participants WHERE node_id=affected.id
     UNION SELECT dependent_id FROM graph_required_inputs WHERE input_id=affected.id
     UNION SELECT record_id FROM graph_record_citations WHERE source_id=affected.id
     UNION SELECT r.holder_id FROM graph_embedded_references r JOIN graph_nodes n ON n.node_id=r.holder_id
       WHERE r.target_id=affected.id AND n.kind IN ('intelligence_proposal','event_proposal')
     UNION SELECT proposal_id FROM graph_proposal_birthday_snapshot WHERE contact_id=affected.id
     UNION SELECT assertion_id FROM graph_assertion_versions WHERE subject_id=affected.id OR object_id=affected.id
   ) next
 ) SELECT array_agg(id ORDER BY id) INTO invalid FROM affected;
 PERFORM 1 FROM graph_nodes WHERE node_id=ANY(invalid) ORDER BY node_id FOR UPDATE;
 INSERT INTO graph_erasure_receipts VALUES(target,own,stamp);
 IF shared_contact AND EXISTS(SELECT FROM graph_nodes n JOIN graph_scopes s USING(scope_id)
    WHERE n.node_id=ANY(invalid) AND s.owner_email IS NOT NULL AND s.owner_email<>actor) THEN
   RAISE EXCEPTION 'Contact depends on another owner' USING ERRCODE='42501';
 END IF;

 -- Older output without provenance cannot safely be edited passage by
 -- passage. Hold plausible briefs and workspaces for operator review. A chat
 -- erasure can only affect the same thread's generated replies directly.
 INSERT INTO graph_output_holds
 SELECT DISTINCT candidates.node_id,target FROM (
   SELECT o.node_id FROM daily_briefings b JOIN graph_node_origins o ON o.relation='daily_briefings'
       AND o.row_key=jsonb_build_array(b.briefing_id)
   WHERE b.user_email=actor AND (b.updated_at>=observed OR EXISTS(
     SELECT FROM graph_briefing_wait_pins p WHERE p.briefing_id=b.briefing_id AND p.assertion_id=ANY(invalid)))
   UNION ALL SELECT o.node_id FROM conversation_threads t JOIN graph_node_origins o ON o.relation='conversation_threads'
      AND o.row_key=jsonb_build_array(t.id)
   WHERE t.user_email=actor AND t.active_workspace<>'{}' AND
      (t.updated_at>=observed OR t.id=local_thread OR EXISTS(
        SELECT FROM graph_embedded_references r WHERE r.holder_id=o.node_id AND r.target_id=ANY(invalid)))
   UNION ALL SELECT o.node_id FROM conversation_messages m JOIN graph_node_origins o ON o.relation='conversation_messages'
       AND o.row_key=jsonb_build_array(m.message_id::text)
    WHERE m.thread_id=local_thread AND m.created_at>=observed AND m.role='assistant'
 ) candidates ON CONFLICT DO NOTHING;
 GET DIAGNOSTICS held=ROW_COUNT;

 UPDATE knowledge_summaries q SET summary=NULL,version=version+1,next_attempt_at=clock_timestamp()
 WHERE q.summary IS NOT NULL AND (q.subject_node=ANY(invalid) OR EXISTS(SELECT FROM graph_summary_pins p
   WHERE (p.user_email,p.subject_node)=(q.user_email,q.subject_node) AND p.assertion_id=ANY(invalid)));
 UPDATE graph_claim_keys SET embedding=NULL,embedding_version=NULL WHERE assertion_id=ANY(invalid);
 UPDATE graph_assertion_versions SET qualifiers='{}' WHERE assertion_id=ANY(invalid);
 UPDATE graph_citations SET passage='{}' WHERE assertion_id=ANY(invalid) OR source_id=ANY(erased);
 UPDATE graph_record_citations SET passage='{}' WHERE record_id=ANY(invalid) OR source_id=ANY(erased);
 UPDATE graph_proposal_decisions SET details=NULL WHERE decision_node=ANY(invalid);
 UPDATE intelligence_proposals p SET payload='{}',reason='' FROM graph_node_origins o
 WHERE o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
   AND (o.node_id=ANY(invalid) OR EXISTS(SELECT FROM graph_proposal_decisions d WHERE d.proposal_node=o.node_id AND d.decision_node=ANY(invalid)));
 UPDATE proposed_events p SET evidence='{}',reason=NULL,suggested_title=NULL,suggested_summary=NULL
 FROM graph_node_origins o WHERE o.relation='proposed_events' AND o.row_key=jsonb_build_array(p.proposal_id)
   AND o.node_id=ANY(invalid);
 DELETE FROM graph_proposal_birthday_snapshot WHERE proposal_id=ANY(invalid) OR contact_id=ANY(erased);
 DELETE FROM graph_subject_aliases WHERE node_id=ANY(erased);
 UPDATE graph_nodes SET erased_at=coalesce(erased_at,stamp),current_eligible=false WHERE node_id=ANY(invalid);
 DELETE FROM conversation_messages WHERE message_id=chat_id;
 DELETE FROM contacts WHERE contact_id=contact_key;
 DELETE FROM messaging_revisions WHERE message_id=ANY(messages);
 UPDATE messaging_messages SET body='',attachments='[]',deleted=true WHERE message_id=ANY(messages);
 DELETE FROM intelligence_sources WHERE source_id=ANY(source_keys);
 RETURN jsonb_build_object('status',CASE WHEN held>0 THEN 'held_for_review' ELSE 'erased' END,'held_outputs',held);
END $$;

CREATE FUNCTION graph_guard_held_briefing() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF EXISTS(SELECT FROM graph_node_origins o WHERE o.relation='daily_briefings'
   AND o.row_key=jsonb_build_array(OLD.briefing_id) AND graph_hold_denies(o.node_id)) THEN
     RAISE EXCEPTION 'Briefing held for erasure review' USING ERRCODE='55000';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_guard_held_briefing BEFORE UPDATE ON daily_briefings
 FOR EACH ROW EXECUTE FUNCTION graph_guard_held_briefing();

CREATE FUNCTION graph_visible_briefing_id(id text) RETURNS boolean LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT EXISTS(SELECT FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
 WHERE o.relation='daily_briefings' AND o.row_key=jsonb_build_array(id)
   AND n.erased_at IS NULL AND NOT graph_hold_denies(n.node_id))
$$;
CREATE OR REPLACE VIEW graph_visible_briefings WITH (security_barrier=true) AS
 SELECT b.* FROM daily_briefings b WHERE b.user_email=current_setting('brain.graph_viewer',true)
  AND graph_visible_briefing_id(b.briefing_id)
  AND NOT EXISTS(SELECT FROM graph_briefing_wait_pins p WHERE p.briefing_id=b.briefing_id AND
    NOT graph_can_read_version(p.assertion_id,p.version));

-- Only the trusted maintenance operator can record a decision on an exact
-- hold. Keeping an output still requires the regular permission and pin check.
CREATE TABLE graph_output_hold_reviews (
 output_id bigint,
 erasure_id bigint,
 disposition text NOT NULL CHECK(disposition IN ('keep','discard')),
 reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(output_id,erasure_id)
);
CREATE FUNCTION graph_review_output_hold(output bigint, erasure bigint, disposition text) RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE origin graph_node_origins;
BEGIN
 IF disposition IS NULL OR disposition NOT IN ('keep','discard') THEN
   RAISE EXCEPTION 'Invalid review disposition' USING ERRCODE='22023';
 END IF;
 PERFORM 1 FROM graph_output_holds WHERE output_id=output AND erasure_id=erasure FOR UPDATE;
 IF NOT FOUND THEN RETURN false; END IF;
 IF disposition='discard' THEN
   SELECT * INTO STRICT origin FROM graph_node_origins WHERE node_id=output
      AND relation IN ('conversation_threads','conversation_messages','daily_briefings');
   CASE origin.relation
     WHEN 'conversation_threads' THEN
       UPDATE conversation_threads SET active_workspace='{}' WHERE id=origin.row_key->>0;
       DELETE FROM graph_embedded_references WHERE holder_id=output;
     WHEN 'conversation_messages' THEN
       DELETE FROM conversation_messages WHERE message_id=(origin.row_key->>0)::bigint;
     WHEN 'daily_briefings' THEN
       DELETE FROM daily_briefings WHERE briefing_id=origin.row_key->>0;
   END CASE;
 END IF;
 DELETE FROM graph_output_holds WHERE output_id=output AND erasure_id=erasure;
 INSERT INTO graph_output_hold_reviews(output_id,erasure_id,disposition) VALUES(output,erasure,disposition);
 RETURN true;
END $$;

CREATE FUNCTION graph_explicit_erase(target bigint) RETURNS jsonb
LANGUAGE sql VOLATILE SET search_path FROM CURRENT AS $$
 SELECT graph_erase_node(target,NULL)
$$;
CREATE FUNCTION graph_operator_erase_shared_contact(target bigint, brain_owner text) RETURNS jsonb
LANGUAGE sql VOLATILE STRICT SET search_path FROM CURRENT AS $$
 SELECT graph_erase_node(target,brain_owner)
$$;
REVOKE ALL ON FUNCTION graph_erase_node(bigint,text),graph_operator_erase_shared_contact(bigint,text) FROM PUBLIC;
