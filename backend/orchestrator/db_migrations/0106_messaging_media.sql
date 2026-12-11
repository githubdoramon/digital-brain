-- Media bytes live in a private, durable volume. This table contains only
-- processing state and derived text; provider credentials never enter it.
CREATE TABLE messaging_media_jobs (
    job_id BIGSERIAL PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES messaging_accounts(account_id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES messaging_messages(message_id) ON DELETE CASCADE,
    attachment_index INTEGER NOT NULL CHECK (attachment_index >= -1 AND attachment_index < 1000),
    source_fingerprint TEXT NOT NULL,
    declared_kind TEXT NOT NULL,
    hosted_key TEXT,
    detected_kind TEXT CHECK (detected_kind IN ('audio','image')),
    historical BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
        ('pending','downloading','downloaded','processing','complete','discovered','unavailable','unsupported','failed','superseded')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_token TEXT,
    lease_until TIMESTAMPTZ,
    result_kind TEXT CHECK (result_kind IN ('transcript','image_description')),
    result_text TEXT,
    result_tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple',coalesce(result_text,''))) STORED,
    model TEXT,
    inspection_status TEXT NOT NULL DEFAULT 'not_checked',
    error_code TEXT,
    downloaded_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    cleaned_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (message_id, attachment_index, source_fingerprint),
    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
    CHECK (status <> 'complete' OR (result_kind IS NOT NULL AND result_text IS NOT NULL AND model IS NOT NULL))
);
CREATE INDEX messaging_media_due ON messaging_media_jobs(status,next_attempt_at,job_id)
    WHERE status IN ('pending','downloading','downloaded','processing');
CREATE INDEX messaging_media_result_search ON messaging_media_jobs USING GIN(result_tsv) WHERE status='complete';

-- Content erased by the user must not be reprocessed when an old provider
-- message is replayed. Keep only its message/attachment address, never text.
CREATE TABLE messaging_media_erased (
    message_id TEXT NOT NULL REFERENCES messaging_messages(message_id) ON DELETE CASCADE,
    attachment_index INTEGER NOT NULL,
    hosted_key TEXT,
    PRIMARY KEY (message_id,attachment_index)
);

-- Keep only an opaque local filename until the worker has removed bytes.
CREATE TABLE messaging_media_cleanup (
    job_id BIGINT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE FUNCTION messaging_media_schedule_cleanup() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO messaging_media_cleanup(job_id) VALUES(OLD.job_id) ON CONFLICT DO NOTHING;
    RETURN OLD;
END $$;
CREATE TRIGGER messaging_media_job_deleted BEFORE DELETE ON messaging_media_jobs
FOR EACH ROW EXECUTE FUNCTION messaging_media_schedule_cleanup();

-- Explicit Brain erasure removes derived text as well as native message data.
-- A provider-side deletion alone keeps archived content under the archive policy.
CREATE FUNCTION messaging_media_erase_explicit() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE chat TEXT;
BEGIN
    IF NOT NEW.deleted OR to_regclass('brain_graph.graph_erased_archive_slots') IS NULL THEN RETURN NEW; END IF;
    SELECT external_id INTO chat FROM messaging_conversations WHERE conversation_id=NEW.conversation_id;
    IF EXISTS (SELECT 1 FROM brain_graph.graph_erased_archive_slots WHERE address_hash=
        brain_graph.graph_archive_slot(NEW.account_id,chat,NEW.external_id,coalesce(NEW.thread_parent,''))) THEN
        DELETE FROM messaging_media_jobs WHERE message_id=NEW.message_id;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER messaging_media_explicit_erasure AFTER UPDATE OF deleted,body,attachments ON messaging_messages
FOR EACH ROW EXECUTE FUNCTION messaging_media_erase_explicit();

-- Bind derived content to the exact visible message revision. A timestamp is
-- part of the fingerprint so replacement with identical-looking metadata does
-- not accidentally reuse an earlier attachment.
CREATE FUNCTION messaging_media_fingerprint(m messaging_messages) RETURNS TEXT
LANGUAGE SQL IMMUTABLE AS $$
    SELECT encode(sha256(convert_to(extract(epoch FROM m.effective_at)::text || ':' ||
        m.attachments::text || ':' || m.deleted::text,'UTF8')),'hex');
$$;

CREATE FUNCTION messaging_enqueue_media() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.deleted OR jsonb_typeof(NEW.attachments) <> 'array' THEN RETURN NEW; END IF;
    INSERT INTO messaging_media_jobs(account_id,message_id,attachment_index,source_fingerprint,declared_kind)
    SELECT NEW.account_id,NEW.message_id,(a.ordinality-1)::integer,messaging_media_fingerprint(NEW),a.item->>'type'
    FROM jsonb_array_elements(NEW.attachments) WITH ORDINALITY AS a(item,ordinality)
    WHERE a.ordinality <= 5 AND a.item->>'type' IN ('audio','image','attachment','document','sticker')
      AND NOT EXISTS (SELECT 1 FROM messaging_media_erased e
                      WHERE e.message_id=NEW.message_id AND e.attachment_index=a.ordinality-1)
    ON CONFLICT(message_id,attachment_index,source_fingerprint) DO NOTHING;
    -- Hosted Teams images are not represented in the Graph attachments list.
    -- A discovery job re-fetches the message's hosted-content listing.
    INSERT INTO messaging_media_jobs(account_id,message_id,attachment_index,source_fingerprint,declared_kind)
    SELECT NEW.account_id,NEW.message_id,-1,messaging_media_fingerprint(NEW),'discover'
    WHERE EXISTS (SELECT 1 FROM messaging_accounts WHERE account_id=NEW.account_id AND provider='teams')
    ON CONFLICT(message_id,attachment_index,source_fingerprint) DO NOTHING;
    RETURN NEW;
END $$;

CREATE TRIGGER messaging_media_enqueue AFTER INSERT OR UPDATE OF attachments,effective_at,deleted
ON messaging_messages FOR EACH ROW EXECUTE FUNCTION messaging_enqueue_media();
