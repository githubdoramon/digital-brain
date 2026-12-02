-- Source selection is opt-in per connection. Existing messenger capture does not
-- consult this table, so its established automatic collection is unaffected.
CREATE TABLE messaging_sources (
    account_id TEXT NOT NULL REFERENCES messaging_accounts(account_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    parent_key TEXT,
    parent_title TEXT,
    selected BOOLEAN NOT NULL DEFAULT FALSE,
    available BOOLEAN NOT NULL DEFAULT TRUE,
    last_discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    selection_version BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, source_key)
);
CREATE INDEX messaging_sources_selected ON messaging_sources (account_id, source_key)
    WHERE selected;

ALTER TABLE messaging_accounts DROP CONSTRAINT messaging_accounts_provider_check;
ALTER TABLE messaging_accounts ADD CONSTRAINT messaging_accounts_provider_check
    CHECK (provider IN ('whatsapp', 'telegram', 'teams'));
ALTER TABLE messaging_sources ADD COLUMN archive_chat TEXT;
ALTER TABLE messaging_sources ADD COLUMN source_metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
CREATE UNIQUE INDEX messaging_sources_archive_chat ON messaging_sources (account_id, archive_chat)
    WHERE archive_chat IS NOT NULL;
CREATE TABLE teams_connections (
    account_id TEXT PRIMARY KEY REFERENCES messaging_accounts(account_id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    microsoft_user_id TEXT NOT NULL,
    connected_email TEXT NOT NULL,
    refresh_token_encrypted TEXT,
    last_sync_at TIMESTAMPTZ,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE messaging_sources ADD COLUMN selected_since TIMESTAMPTZ;

-- Teams channels are user-selected sources; Telegram broadcast channels retain
-- their existing exclusion from scheduled analysis.
CREATE OR REPLACE FUNCTION intelligence_message_payload(m messaging_messages) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT jsonb_build_object(
        'text', m.body, 'sent_at', m.sent_at, 'effective_at', m.effective_at,
        'deleted', m.deleted, 'outgoing', m.outgoing, 'forwarded', m.forwarded,
        'original_known', m.revision_priority = 0 OR EXISTS (
            SELECT 1 FROM messaging_revisions r WHERE r.message_id=m.message_id AND r.kind='message'),
        'identity_id', m.sender_identity_id, 'conversation_id', m.conversation_id,
        'context', COALESCE(c.context, a.context), 'title', c.title,
        'excluded', c.analysis_excluded OR (c.kind = 'channel' AND a.provider <> 'teams'),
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
                    WHERE c.conversation_id=NEW.conversation_id AND a.provider='teams'
                      AND s.selected_since IS NOT NULL AND NEW.sent_at < s.selected_since);
    RETURN NEW;
END;
$$;
ALTER TABLE messaging_sources ADD COLUMN scan_next_url TEXT;
