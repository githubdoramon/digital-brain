SET LOCAL search_path=brain,brain_graph,pg_catalog;

ALTER TABLE intelligence_state ADD COLUMN recovery_turn smallint NOT NULL DEFAULT 0
    CHECK (recovery_turn BETWEEN 0 AND 5);

-- Request an overlapping page for exhausted retries on verified aliases.
-- Do not infer completion from an identity link or reset explicit no-access.
UPDATE whatsapp_history_cursors h SET state='ready', attempts=1, next_attempt_at=now(),
    request_token=NULL, request_id=NULL
WHERE (h.state='stalled' OR (h.state='waiting' AND h.attempts>=3 AND h.next_attempt_at<=now()))
  AND (h.reason IN ('empty_response','repeated_page','response_timeout')
       OR (h.state='waiting' AND h.reason IS NULL AND h.request_id IS NOT NULL))
  AND EXISTS (SELECT FROM messaging_identity_mappings m WHERE m.account_id=h.account_id
              AND NOT m.conflicted AND h.external_chat_id IN (m.lid,m.phone));

-- One isolated pass after constraining citations to the supplied evidence.
UPDATE knowledge_learning j SET status='pending', attempts=2, batch_limit=1,
    next_attempt_at=now(), lease_token=NULL, lease_until=NULL
FROM intelligence_sources s WHERE j.source_id=s.source_id AND j.user_email=s.owner_email
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
  AND j.status='failed' AND j.attempts>=3 AND j.error_code='invalid_evidence'
  AND (j.lease_until IS NULL OR j.lease_until<=now());

UPDATE intelligence_failures f SET attempts=2, batch_limit=1, next_attempt_at=now()
FROM intelligence_sources s WHERE f.source_id=s.source_id AND f.user_email=s.owner_email
  AND NOT f.knowledge_only AND f.error_code='invalid_evidence'
  AND f.attempts>=3 AND f.next_attempt_at IS NULL
  AND NOT EXISTS (SELECT FROM intelligence_processed p
      WHERE (p.user_email,p.source_id,p.part)=(f.user_email,f.source_id,f.part)
        AND (NOT f.review OR p.skip_reason IS NOT NULL));
