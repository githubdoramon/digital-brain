SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- The worker records the first enabled pass, even if routing is enabled later.
ALTER TABLE knowledge_backfills ADD COLUMN IF NOT EXISTS identity_routing_started_at timestamptz;

-- Only an exact completion in the corresponding pipeline supersedes an
-- exhausted extraction. A later work review has its own independent outcome.
DELETE FROM intelligence_failures f
WHERE NOT f.review AND f.next_attempt_at IS NULL AND f.attempts>=3
  AND (
    (NOT f.knowledge_only AND EXISTS (
        SELECT FROM intelligence_processed p
        WHERE (p.user_email,p.source_id,p.part)=(f.user_email,f.source_id,f.part)
          AND p.skip_reason IS NULL
    )) OR
    (f.knowledge_only AND EXISTS (
        SELECT FROM knowledge_learning j
        WHERE (j.user_email,j.source_id,j.part)=(f.user_email,f.source_id,f.part)
          AND j.status='done'
    ))
  );

-- The note deduplication pass predates the queue projection. Retire only
-- unused queue entries for a confirmed same-owner duplicate. Preserve source
-- revisions, completed work, active leases, explicit requests and all answers.
DELETE FROM knowledge_learning j USING intelligence_sources s
WHERE j.user_email=s.owner_email AND j.source_id=s.source_id AND s.kind='contact_note'
  AND s.duplicate_of_source_id IS NOT NULL AND NOT j.on_demand
  AND EXISTS (SELECT FROM intelligence_sources original
              WHERE original.source_id=s.duplicate_of_source_id
                AND original.owner_email=j.user_email AND original.kind=s.kind
                AND original.source_id<>s.source_id)
  AND j.status IN ('pending','running') AND j.last_success_at IS NULL
  AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND NOT EXISTS (SELECT FROM knowledge_waits w
                  WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part))
  AND NOT EXISTS (SELECT FROM knowledge_review_answers a
                  WHERE (a.user_email,a.source_id,a.part)=(j.user_email,j.source_id,j.part));
