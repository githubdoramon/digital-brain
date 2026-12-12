SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- The one-time replay isolated every review. Group due provider failures
-- again, retaining their remaining attempt and durable split-on-failure.
UPDATE intelligence_failures f SET batch_limit=4
WHERE f.review AND NOT f.knowledge_only AND f.attempts=2 AND f.batch_limit=1
  AND f.error_code IN ('invalid_request','output_exhausted')
  AND f.next_attempt_at<=now()
  AND EXISTS (SELECT FROM intelligence_sources s WHERE s.source_id=f.source_id
              AND s.owner_email=f.user_email);

-- Give stalled pairs with a finished counterpart a coverage check and at
-- most one more overlapping request. Never reopen an explicit access refusal.
UPDATE whatsapp_history_cursors h SET state='ready', attempts=2, next_attempt_at=now(),
    request_token=NULL, request_id=NULL
WHERE h.state='stalled' AND h.reason IN ('empty_response','repeated_page','response_timeout')
  AND EXISTS (
      SELECT FROM messaging_identity_mappings m JOIN whatsapp_history_cursors other
        ON other.account_id=m.account_id
        AND other.external_chat_id=CASE WHEN h.external_chat_id=m.lid THEN m.phone ELSE m.lid END
      WHERE m.account_id=h.account_id AND NOT m.conflicted AND h.external_chat_id IN (m.lid,m.phone)
        AND other.state='complete' AND other.reason='cutoff_reached');
