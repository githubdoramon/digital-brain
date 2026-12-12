SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- The PDO field has an MS suffix but expects seconds. Keep stored anchors in
-- milliseconds. Give attempts made with the wrong wire unit a fresh budget once.
UPDATE whatsapp_history_cursors h SET state='ready', attempts=0,
    request_token=NULL,request_id=NULL,reason=NULL,next_attempt_at=now()
FROM messaging_accounts a WHERE a.account_id=h.account_id AND a.provider='whatsapp'
    AND (h.state='waiting' OR (h.state='ready' AND h.attempts>0)
         OR (h.state='stalled' AND h.reason IN
            ('empty_response','repeated_page','response_timeout','send_unconfirmed','request_failed')));

-- Cancellation snapshots and obsolete revisions have no extraction work.
-- Preserve the evidence, historical learning, brief arrivals and actual receipts.
ALTER TABLE intelligence_processed ADD COLUMN skip_reason text;
CREATE INDEX intelligence_event_skips ON intelligence_processed(user_email,skip_reason,source_id)
    WHERE skip_reason IS NOT NULL;
CREATE INDEX intelligence_event_history ON intelligence_sources(owner_email,entity_id,source_id DESC)
    WHERE kind='event';

WITH revisions AS MATERIALIZED (
    SELECT source_id,owner_email,
        lead(source_id) OVER (PARTITION BY owner_email,entity_id ORDER BY source_id) AS successor,
        payload->'deleted'='true'::jsonb AS cancelled
    FROM intelligence_sources WHERE kind='event' AND NOT historical
)
INSERT INTO intelligence_processed(user_email,source_id,part,skip_reason)
SELECT r.owner_email,r.source_id,p.part,
       CASE WHEN r.successor IS NOT NULL THEN 'superseded' ELSE 'cancelled' END
FROM revisions r JOIN intelligence_source_parts p USING(owner_email,source_id)
JOIN intelligence_state st ON st.user_email=r.owner_email
WHERE (r.successor IS NOT NULL OR r.cancelled) AND p.processed_at IS NULL
  AND p.observed_at>=st.started_at AND (p.sent_at IS NULL OR p.sent_at::timestamptz>=st.started_at)
ON CONFLICT DO NOTHING;

-- Fires after intelligence_refresh_parts. Only the immediately previous
-- revision and the just-inserted cancellation can newly become ineligible.
CREATE FUNCTION intelligence_skip_event_parts() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,brain,pg_temp AS $$
BEGIN
    INSERT INTO intelligence_processed(user_email,source_id,part,skip_reason)
    SELECT p.owner_email,p.source_id,p.part,
           CASE WHEN p.source_id=NEW.source_id THEN 'cancelled' ELSE 'superseded' END
    FROM (
         SELECT NEW.source_id WHERE NEW.payload->'deleted'='true'::jsonb
         UNION ALL
         (SELECT source_id FROM intelligence_sources WHERE kind='event' AND NOT historical
             AND owner_email=NEW.owner_email AND entity_id=NEW.entity_id AND source_id<NEW.source_id
             ORDER BY source_id DESC LIMIT 1)) candidate(id)
    JOIN intelligence_source_parts p ON p.source_id=candidate.id
    JOIN intelligence_state st ON st.user_email=p.owner_email
    WHERE p.owner_email=NEW.owner_email AND p.kind='event' AND NOT p.historical
      AND p.processed_at IS NULL AND p.observed_at>=st.started_at
      AND (p.sent_at IS NULL OR p.sent_at::timestamptz>=st.started_at)
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;
CREATE TRIGGER intelligence_skip_event_parts AFTER INSERT ON intelligence_sources
    FOR EACH ROW WHEN (NEW.kind='event' AND NOT NEW.historical)
    EXECUTE FUNCTION intelligence_skip_event_parts();
