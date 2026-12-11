-- Derived media text is part of the current evidence snapshot, while original
-- message text and revisions remain intact. Inspection metadata is internal.
CREATE OR REPLACE FUNCTION messaging_media_text(m messaging_messages) RETURNS TEXT LANGUAGE SQL STABLE AS $$
    SELECT COALESCE(string_agg(E'\n\n[' || CASE j.result_kind WHEN 'transcript'
        THEN 'Audio transcript' ELSE 'Image description' END || E']\n' || j.result_text,
        '' ORDER BY j.attachment_index),'')
    FROM messaging_media_jobs j WHERE j.message_id=m.message_id AND j.status='complete'
      AND NOT m.deleted AND j.source_fingerprint=messaging_media_fingerprint(m);
$$;

CREATE OR REPLACE FUNCTION intelligence_message_payload(m messaging_messages) RETURNS JSONB
LANGUAGE SQL STABLE AS $$
    SELECT jsonb_build_object(
        'text', m.body || messaging_media_text(m), 'sent_at', m.sent_at, 'effective_at', m.effective_at,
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

-- Erasing an individual evidence revision containing media must not leave the
-- same derived text in the media table or expose it via a newer source head.
CREATE OR REPLACE FUNCTION messaging_media_erase_source() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE removed INTEGER;
BEGIN
    IF OLD.kind <> 'message' OR to_regclass('brain_graph.graph_erased_source_snapshots') IS NULL THEN
        RETURN OLD;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM brain_graph.graph_erased_source_snapshots WHERE address_hash=
        brain_graph.graph_source_snapshot(OLD.kind,OLD.entity_id,OLD.owner_email,OLD.fingerprint)) THEN
        RETURN OLD;
    END IF;
    INSERT INTO messaging_media_erased(message_id,attachment_index,hosted_key)
    SELECT j.message_id,j.attachment_index,j.hosted_key FROM messaging_media_jobs j
    WHERE j.message_id=OLD.entity_id AND j.status='complete'
      AND j.result_text<>'' AND strpos(coalesce(OLD.payload->>'text',''),j.result_text)>0
    ON CONFLICT(message_id,attachment_index) DO NOTHING;
    DELETE FROM messaging_media_jobs j WHERE j.message_id=OLD.entity_id AND j.status='complete'
      AND j.result_text<>'' AND strpos(coalesce(OLD.payload->>'text',''),j.result_text)>0;
    GET DIAGNOSTICS removed=ROW_COUNT;
    IF removed>0 AND EXISTS (SELECT 1 FROM messaging_messages m WHERE m.message_id=OLD.entity_id AND NOT m.deleted) THEN
        PERFORM intelligence_store_source('message',m.message_id,OLD.owner_email,intelligence_message_payload(m))
            FROM messaging_messages m WHERE m.message_id=OLD.entity_id;
        PERFORM brain_graph.graph_sync_message(OLD.entity_id);
    END IF;
    RETURN OLD;
END $$;
CREATE OR REPLACE TRIGGER messaging_media_source_erasure AFTER DELETE ON intelligence_sources
FOR EACH ROW EXECUTE FUNCTION messaging_media_erase_source();
