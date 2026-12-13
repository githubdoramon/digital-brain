SET LOCAL search_path=brain_graph,brain,pg_catalog;

-- The context search combines subject and full-text matches with OR. Without
-- both indexes PostgreSQL tokenizes every current claim on every batch.
CREATE INDEX graph_claim_subject_search ON graph_assertion_versions ((qualifiers->>'subject_ref'))
 WHERE shape='claim' AND NOT archived_snapshot AND replaced_at IS NULL;

-- Gathering senders should not require fetching each message body. The
-- account key is also needed by the personal row visibility policy.
CREATE INDEX messaging_conversation_senders ON brain.messaging_messages
 (conversation_id,sender_identity_id,account_id);

-- Resolve only the native records attached to this node. Keep the saved-wait
-- projection behind its assertion key, including for non-messaging nodes.
CREATE OR REPLACE FUNCTION graph_native_denies(target bigint) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
DECLARE origin record;
BEGIN
 FOR origin IN SELECT relation,row_key->>0 AS key FROM graph_node_origins
     WHERE node_id=target AND relation IN ('messaging_conversations','messaging_messages')
 LOOP
   IF origin.relation='messaging_messages' THEN
     IF EXISTS (SELECT FROM messaging_messages m WHERE m.message_id=origin.key
         AND (m.deleted OR m.provisional_sender OR m.revision_conflict OR m.head_conflict
           OR EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id)))
     THEN RETURN true; END IF;
   ELSIF EXISTS (
     SELECT FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
     WHERE c.conversation_id=origin.key
       AND (c.analysis_excluded OR (c.kind='channel' AND a.provider<>'teams')
         OR (a.provider='teams' AND NOT EXISTS(SELECT FROM messaging_sources s
           WHERE s.account_id=c.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available)))
   ) THEN RETURN true; END IF;
 END LOOP;
 IF NOT EXISTS (SELECT FROM graph_saved_waits WHERE assertion_id=target) THEN RETURN false; END IF;
 RETURN EXISTS(
   SELECT FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
   CROSS JOIN LATERAL (
     SELECT status,deleted_at,valid_until,valid_from FROM graph_claim_rows k
     WHERE k.knowledge_id=w.knowledge_id OFFSET 0
   ) k
   WHERE w.assertion_id=target AND (w.checked_generation IS DISTINCT FROM e.generation
     OR k.status<>'current' OR k.deleted_at IS NOT NULL OR k.valid_until<=now() OR k.valid_from>now())
 );
END $$;
