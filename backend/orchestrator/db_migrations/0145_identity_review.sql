SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

-- Nominate only open questions that can benefit from the new discovery
-- paths. The ordinary bounded worker owns admission, evidence and retries.
UPDATE knowledge_waits w SET recheck_identity=true
FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
  AND w.user_email=s.owner_email AND j.status='deferred'
  AND w.wake IS NULL AND w.answer_contact IS NULL AND w.review_until>now()
  AND w.claim->>'reason'='ambiguous_person'
  AND (cardinality(w.contacts)=0 OR s.kind IN ('message','event'))
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload);
