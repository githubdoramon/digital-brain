-- Install in the native archive schema at the offline cutover.
ALTER TABLE messaging_messages ADD COLUMN IF NOT EXISTS thread_parent text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS reply_chat text,
    ADD COLUMN IF NOT EXISTS reply_sender text,
    ADD COLUMN IF NOT EXISTS provisional_sender boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS revision_conflict boolean NOT NULL DEFAULT false;
-- Two Teams parents can have the same provider reply ID.
DO $$ DECLARE k name; BEGIN
    SELECT conname INTO k FROM pg_constraint WHERE conrelid='messaging_messages'::regclass
      AND contype='u' AND pg_get_constraintdef(oid)='UNIQUE (account_id, conversation_id, sender_identity_id, external_id)';
    IF FOUND THEN EXECUTE format('ALTER TABLE messaging_messages DROP CONSTRAINT %I',k); END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS messaging_authored_slot ON messaging_messages
    (account_id,conversation_id,external_id,thread_parent,sender_identity_id);
CREATE TABLE IF NOT EXISTS messaging_message_redirects (
    old_id text PRIMARY KEY REFERENCES messaging_messages ON DELETE CASCADE,
    current_id text NOT NULL REFERENCES messaging_messages ON DELETE CASCADE,
    CHECK(old_id<>current_id)
);
CREATE INDEX IF NOT EXISTS messaging_redirect_target ON messaging_message_redirects(current_id);
-- Record exactly which message relied on an observed author equivalence.
CREATE TABLE IF NOT EXISTS messaging_revision_author_proofs (
    message_id text REFERENCES messaging_messages ON DELETE CASCADE,
    account_id text NOT NULL, lid text NOT NULL, phone text NOT NULL,
    PRIMARY KEY(message_id,lid,phone),
    FOREIGN KEY(account_id,lid,phone) REFERENCES messaging_identity_mappings(account_id,lid,phone) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS messaging_proof_pair ON messaging_revision_author_proofs(account_id,lid,phone);
CREATE INDEX IF NOT EXISTS messaging_quote_author ON messaging_messages(account_id,reply_sender) WHERE reply_sender IS NOT NULL;
CREATE TABLE IF NOT EXISTS messaging_pending_mutations (
    account_id text REFERENCES messaging_accounts ON DELETE CASCADE, chat text NOT NULL,
    external_id text NOT NULL, thread_parent text NOT NULL, digest text NOT NULL,
    record jsonb NOT NULL, selection_version bigint, reason text NOT NULL, PRIMARY KEY(account_id,chat,external_id,thread_parent,digest)
);
CREATE TABLE IF NOT EXISTS messaging_telegram_deletions (
    account_id text REFERENCES messaging_accounts ON DELETE CASCADE, peer text NOT NULL,
    external_id text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(account_id,peer,external_id)
);
UPDATE messaging_messages m SET thread_parent=m.reply_id FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
WHERE a.provider='teams' AND c.kind='channel' AND m.conversation_id=c.conversation_id
AND m.thread_parent='' AND m.reply_id IS NOT NULL;

ALTER TABLE messaging_messages ADD COLUMN IF NOT EXISTS head_conflict boolean NOT NULL DEFAULT false;
-- A retained group peer in the author slot may have been the adapter's
-- fallback. Later explicit Telegram attribution can hydrate this row.
UPDATE messaging_messages m SET provisional_sender=true FROM messaging_conversations c JOIN messaging_accounts a USING(account_id),
 messaging_identities i WHERE a.provider='telegram' AND c.kind IN ('group','channel') AND c.conversation_id=m.conversation_id
 AND i.identity_id=m.sender_identity_id AND i.external_id=c.external_id AND NOT m.outgoing AND NOT m.provisional_sender;
-- Older non-WhatsApp slots with multiple native heads cannot be served as independent evidence.
UPDATE messaging_messages m SET revision_conflict=true FROM (
 SELECT x.account_id,x.conversation_id,x.external_id,x.thread_parent FROM messaging_messages x JOIN messaging_accounts a USING(account_id)
 WHERE a.provider IN ('telegram','teams') GROUP BY 1,2,3,4 HAVING count(*)>1
) d WHERE (m.account_id,m.conversation_id,m.external_id,m.thread_parent)=(d.account_id,d.conversation_id,d.external_id,d.thread_parent)
AND NOT m.revision_conflict;
CREATE OR REPLACE VIEW messaging_current_messages AS
SELECT m.* FROM messaging_messages m JOIN messaging_conversations c USING(conversation_id,account_id)
JOIN messaging_accounts a USING(account_id)
WHERE NOT m.deleted AND NOT m.revision_conflict AND NOT m.head_conflict AND NOT c.analysis_excluded
AND (a.provider<>'teams' OR EXISTS(SELECT FROM messaging_sources s WHERE s.account_id=m.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available))
AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id);

-- Resolve against *all* scoped candidates before applying eligibility or grants.
-- A hidden candidate can never make an otherwise ambiguous quote become unique.
CREATE OR REPLACE VIEW messaging_reply_targets AS
SELECT m.message_id, resolved.target, CASE WHEN m.thread_parent<>'' THEN 'THREAD_PARENT' ELSE 'REPLY_TO' END AS predicate
FROM messaging_messages m JOIN messaging_conversations c ON c.conversation_id=m.conversation_id
JOIN messaging_conversations dest ON dest.account_id=m.account_id AND dest.external_id=coalesce(m.reply_chat,c.external_id)
CROSS JOIN LATERAL (
    SELECT min(t.message_id) AS target FROM messaging_messages t
    JOIN messaging_identities i ON i.identity_id=t.sender_identity_id
    WHERE t.account_id=m.account_id AND t.conversation_id=dest.conversation_id AND t.external_id=coalesce(nullif(m.thread_parent,''),m.reply_id)
    AND (m.thread_parent='' OR t.thread_parent='')
    AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=t.message_id)
    AND (m.reply_sender IS NULL OR i.external_id=m.reply_sender OR EXISTS(
        SELECT FROM messaging_identity_mappings v WHERE v.account_id=m.account_id AND NOT v.conflicted AND
        ((v.lid,v.phone)=(i.external_id,m.reply_sender) OR (v.phone,v.lid)=(i.external_id,m.reply_sender))))
    HAVING count(*)=1 AND NOT bool_or(t.revision_conflict)
) resolved
WHERE (m.reply_id IS NOT NULL OR m.thread_parent<>'') AND m.message_id<>resolved.target;


ALTER TABLE messaging_revisions ADD COLUMN IF NOT EXISTS routing jsonb NOT NULL DEFAULT '{}';
UPDATE messaging_revisions r SET routing=jsonb_strip_nulls(jsonb_build_object('forwarded',m.forwarded,
    'reply_id',m.reply_id,'reply_sender',m.reply_sender,'reply_chat',m.reply_chat))
FROM messaging_messages m WHERE m.message_id=r.message_id AND r.routing='{}'
AND r.source_time=m.effective_at AND r.kind=CASE m.revision_priority WHEN 0 THEN 'message' WHEN 1 THEN 'edit' ELSE 'revoke' END;

CREATE INDEX IF NOT EXISTS messaging_quote_key ON messaging_messages(account_id,reply_id) WHERE reply_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messaging_parent_key ON messaging_messages(account_id,thread_parent) WHERE thread_parent<>'';
CREATE INDEX IF NOT EXISTS messaging_conflict_key ON messaging_messages(account_id,conversation_id,external_id) WHERE revision_conflict;
