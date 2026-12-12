SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- One additional isolated attempt with the revised repair path. Retain the
-- previous rejection details. Do not disturb live leases or clarification waits.
UPDATE knowledge_learning j
SET status='pending', attempts=2, batch_limit=1, next_attempt_at=now(),
    lease_token=NULL, lease_until=NULL
FROM intelligence_sources s
WHERE s.source_id=j.source_id AND s.owner_email=j.user_email
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
  AND j.status='failed' AND j.attempts>=3 AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND j.error_code IN ('invalid_request','invalid_evidence','invalid_schema','invalid_subject',
                       'output_exhausted','output_degenerate','invalid_contact_change');

-- The scheduler wakes the latest covering run. A review has its own receipt
-- and can be outstanding after successful initial processing.
UPDATE intelligence_failures f
SET attempts=2, batch_limit=1, next_attempt_at=now()
FROM intelligence_sources s
WHERE s.source_id=f.source_id AND s.owner_email=f.user_email
  AND NOT f.knowledge_only AND f.attempts>=3 AND f.next_attempt_at IS NULL
  AND f.error_code IN ('invalid_request','invalid_evidence','invalid_schema','invalid_subject',
                       'output_exhausted','output_degenerate','invalid_contact_change')
  AND NOT EXISTS (
      SELECT FROM intelligence_processed p
      WHERE (p.user_email,p.source_id,p.part)=(f.user_email,f.source_id,f.part)
        AND (NOT f.review OR p.skip_reason IS NOT NULL));

-- Allow the two overlap retries for chats that exhausted the previous strategy.
-- Keep the anchor, successful completions and explicit no-access responses.
UPDATE whatsapp_history_cursors h
SET state='ready', attempts=1, request_token=NULL, request_id=NULL, next_attempt_at=now()
FROM messaging_accounts a
WHERE a.account_id=h.account_id AND a.provider='whatsapp' AND h.state='stalled'
  AND h.reason IN ('empty_response','repeated_page','response_timeout');
