SET LOCAL search_path=brain_graph,brain,public,pg_catalog;
SET LOCAL jit=off;

-- Support the owner-local preference lookup without expanding every graph
-- claim into a typed record, its citations and embedding.
CREATE INDEX graph_naming_preferences ON graph_assertion_versions(scope_id,assertion_id)
 WHERE replaced_at IS NULL AND NOT archived_snapshot
   AND qualifiers->>'subject_ref'='self' AND qualifiers->>'category'='preference'
   AND qualifiers->>'status'='current' AND qualifiers->>'deleted_at' IS NULL;

-- Only the worker decides when to admit a question. Keep unrelated receipts,
-- user answers, active leases, deadlines, signals and retry budgets intact.
UPDATE knowledge_waits w SET recheck_identity=true
FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
  AND w.user_email=s.owner_email AND j.status='deferred'
  AND (j.lease_until IS NULL OR j.lease_until<=now())
  AND NOT w.recheck_identity AND w.wake IS NULL AND w.answer_contact IS NULL AND w.review_until>now()
  AND w.claim->>'reason' IN ('ambiguous_person','pending_contact','missing_identity')
  AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload);

CREATE INDEX knowledge_identity_refill ON knowledge_waits(user_email,checked_at,source_id,part,claim_key)
 WHERE recheck_identity AND wake IS NULL AND answer_contact IS NULL;

-- Traverse each distinct root once per leased batch. A visible writer cannot
-- suppress a different writer for the same root. Attribute each actual dirty
-- transition to its earliest applicable delivery and acknowledge every lease.
CREATE FUNCTION graph_apply_summary_batch(deliveries bigint[],token uuid)
RETURNS TABLE(delivery bigint, affected integer)
LANGUAGE plpgsql SET jit=off SET search_path FROM CURRENT AS $$
DECLARE leased bigint[];
BEGIN
 IF cardinality(deliveries) NOT BETWEEN 1 AND 10 OR deliveries IS NULL OR token IS NULL THEN
   RAISE EXCEPTION 'Invalid summary batch' USING ERRCODE='22023';
 END IF;
 SELECT array_agg(l.change_id) INTO leased FROM (
   SELECT d.change_id FROM graph_change_deliveries d
   WHERE d.consumer='summary_invalidation' AND d.change_id=ANY(deliveries)
     AND d.lease_token=token AND d.lease_until>clock_timestamp() AND d.acknowledged_at IS NULL
   ORDER BY d.change_id FOR UPDATE OF d
 ) l;
 RETURN QUERY
 WITH RECURSIVE changes AS MATERIALIZED (
   SELECT x.change_id,x.transaction_id AS writer,
     CASE WHEN x.change_kind='claim_changed' THEN x.assertion_id ELSE x.subject_id END AS root
   FROM graph_changes x WHERE x.change_id=ANY(leased)
 ), dependent(root,id) AS (
   SELECT c.root,c.root FROM changes c
   UNION
   SELECT d.root,i.dependent_id FROM dependent d CROSS JOIN LATERAL graph_dependents_for(d.id) i
 ), hit AS MATERIALIZED (
   SELECT p.user_email,p.subject_node,p.summary_version,d.root
   FROM dependent d CROSS JOIN LATERAL (
     SELECT user_email,subject_node,summary_version FROM graph_summary_pins
     WHERE assertion_id=d.id OFFSET 0
   ) p
 ), dirty AS (
   SELECT h.user_email,h.subject_node,h.summary_version,min(c.change_id) AS cause
   FROM hit h JOIN changes c USING(root)
   JOIN knowledge_summaries q ON (q.user_email,q.subject_node,q.version)=
       (h.user_email,h.subject_node,h.summary_version)
   WHERE q.version=q.rendered_version AND
     (q.basis_snapshot IS NULL OR NOT pg_visible_in_snapshot(c.writer,q.basis_snapshot))
   GROUP BY h.user_email,h.subject_node,h.summary_version
 ), applied AS (
   UPDATE knowledge_summaries q SET version=q.version+1,summary=NULL,next_attempt_at=clock_timestamp()
   FROM dirty h WHERE q.version=q.rendered_version AND
      (q.user_email,q.subject_node,q.version)=(h.user_email,h.subject_node,h.summary_version)
   RETURNING h.cause
 )
 SELECT c.change_id,count(a.cause)::integer FROM changes c LEFT JOIN applied a ON a.cause=c.change_id
 GROUP BY c.change_id;
 FOREACH delivery IN ARRAY coalesce(leased,'{}'::bigint[]) LOOP
   IF NOT graph_finish_delivery('summary_invalidation',delivery,token,true) THEN
     RAISE EXCEPTION 'Delivery lease expired' USING ERRCODE='40001';
   END IF;
 END LOOP;
END $$;
REVOKE ALL ON FUNCTION graph_apply_summary_batch(bigint[],uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph_apply_summary_batch(bigint[],uuid) TO brain_personal;
