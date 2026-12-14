SET LOCAL search_path=brain,pg_catalog;

ALTER TABLE messaging_accounts DROP CONSTRAINT messaging_accounts_provider_check;
ALTER TABLE messaging_accounts ADD CONSTRAINT messaging_accounts_provider_check
    CHECK (provider IN ('whatsapp', 'telegram', 'teams', 'slack'));

CREATE TABLE slack_connections (
    account_id text PRIMARY KEY REFERENCES messaging_accounts(account_id) ON DELETE CASCADE,
    workspace_id text NOT NULL,
    workspace_name text NOT NULL,
    workspace_host text NOT NULL,
    slack_user_id text NOT NULL,
    token_encrypted text,
    connected_at timestamptz NOT NULL DEFAULT now(),
    discovery_cursor text NOT NULL DEFAULT '',
    discovery_started_at timestamptz,
    discovery_due_at timestamptz NOT NULL DEFAULT now(),
    discovery_complete boolean NOT NULL DEFAULT false,
    last_error text
);
CREATE INDEX slack_connections_installation ON slack_connections(workspace_id, slack_user_id);

CREATE TABLE slack_source_sync (
    account_id text NOT NULL,
    source_key text NOT NULL,
    selection_version bigint NOT NULL,
    generation bigint NOT NULL,
    due_at timestamptz NOT NULL DEFAULT now(),
    last_sync_at timestamptz,
    backfill_complete boolean NOT NULL DEFAULT false,
    older_threads_partial boolean NOT NULL DEFAULT false,
    state jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, source_key),
    FOREIGN KEY (account_id, source_key) REFERENCES messaging_sources(account_id, source_key) ON DELETE CASCADE
);

CREATE TABLE slack_thread_sync (
    account_id text NOT NULL,
    source_key text NOT NULL,
    parent_ts text NOT NULL,
    due_at timestamptz NOT NULL DEFAULT now(),
    latest_seen timestamptz,
    cursor text NOT NULL DEFAULT '',
    after_ts text NOT NULL DEFAULT '',
    until_at timestamptz,
    PRIMARY KEY (account_id, source_key, parent_ts),
    FOREIGN KEY (account_id, source_key) REFERENCES slack_source_sync(account_id, source_key) ON DELETE CASCADE
);
CREATE INDEX slack_thread_due ON slack_thread_sync(due_at);

CREATE TABLE slack_event_inbox (
    account_id text NOT NULL REFERENCES messaging_accounts(account_id) ON DELETE CASCADE,
    event_id text NOT NULL,
    generation bigint NOT NULL,
    selection_version bigint NOT NULL,
    record jsonb,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, event_id)
);
CREATE INDEX slack_event_inbox_pending ON slack_event_inbox(received_at) WHERE record IS NOT NULL;

CREATE TABLE slack_api_cooldowns (
    workspace_id text NOT NULL,
    method text NOT NULL,
    retry_at timestamptz NOT NULL,
    PRIMARY KEY (workspace_id, method)
);

-- Authenticated web requests run as brain_personal. Only the worker and the
-- signed ingress use the unscoped service role.
DO $$
DECLARE relation text;
BEGIN
  FOREACH relation IN ARRAY ARRAY['slack_connections','slack_source_sync','slack_thread_sync','slack_event_inbox'] LOOP
    EXECUTE format('ALTER TABLE brain.%I ENABLE ROW LEVEL SECURITY',relation);
    EXECUTE format('CREATE POLICY slack_owner ON brain.%I TO brain_personal
      USING (EXISTS(SELECT FROM brain.messaging_accounts a WHERE a.account_id=%I.account_id))
      WITH CHECK (EXISTS(SELECT FROM brain.messaging_accounts a WHERE a.account_id=%I.account_id))',
      relation,relation,relation);
  END LOOP;
END $$;
GRANT SELECT,INSERT,UPDATE ON slack_connections TO brain_personal;
GRANT SELECT ON slack_source_sync,slack_thread_sync TO brain_personal;
GRANT SELECT (account_id,record),UPDATE (record) ON slack_event_inbox TO brain_personal;

CREATE OR REPLACE FUNCTION intelligence_message_payload(m messaging_messages) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT jsonb_build_object(
        'text', m.body || messaging_media_text(m), 'sent_at', m.sent_at, 'effective_at', m.effective_at,
        'deleted', m.deleted, 'outgoing', m.outgoing, 'forwarded', m.forwarded,
        'original_known', m.revision_priority = 0 OR EXISTS (
            SELECT 1 FROM messaging_revisions r WHERE r.message_id=m.message_id AND r.kind='message'),
        'identity_id', m.sender_identity_id, 'conversation_id', m.conversation_id,
        'context', COALESCE(c.context, a.context), 'title', c.title,
        'excluded', c.analysis_excluded OR (c.kind = 'channel' AND a.provider NOT IN ('teams','slack')),
        'attachments', m.attachments)
    FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
    WHERE c.conversation_id = m.conversation_id;
$$;

CREATE OR REPLACE FUNCTION intelligence_capture_message() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE owner TEXT;
BEGIN
    SELECT user_email INTO owner FROM messaging_accounts WHERE account_id = NEW.account_id;
    PERFORM intelligence_store_source('message', NEW.message_id, owner,
        intelligence_message_payload(NEW));
    UPDATE intelligence_sources SET historical = TRUE
      WHERE kind='message' AND entity_id=NEW.message_id AND owner_email=owner
        AND source_id=(SELECT max(source_id) FROM intelligence_sources
                       WHERE kind='message' AND entity_id=NEW.message_id AND owner_email=owner)
        AND EXISTS (SELECT 1 FROM messaging_conversations c
                    JOIN messaging_sources s ON s.account_id=c.account_id AND s.archive_chat=c.external_id
                    JOIN messaging_accounts a ON a.account_id=c.account_id
                    WHERE c.conversation_id=NEW.conversation_id AND a.provider IN ('teams','slack')
                      AND s.selected_since IS NOT NULL AND NEW.sent_at < s.selected_since);
    RETURN NEW;
END;
$$;

SET LOCAL search_path=brain_graph,brain,pg_catalog;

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
   ELSIF origin.relation='messaging_conversations' AND EXISTS (
     SELECT FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
     WHERE c.conversation_id=origin.key
       AND (c.analysis_excluded OR (c.kind='channel' AND a.provider NOT IN ('teams','slack'))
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

-- A Slack message is unique within its conversation regardless of whether an
-- incoming edit or deletion includes thread metadata.
CREATE OR REPLACE FUNCTION graph_archive_slot(account text, chat text, external_key text, parent_key text)
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT sha256(convert_to(jsonb_build_array(account,chat,external_key,
               CASE WHEN right(chat,19)='@slack.conversation' THEN '' ELSE parent_key END)::text,'UTF8'))
$$;
