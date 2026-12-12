SET LOCAL search_path=brain_graph,brain,pg_catalog;

-- Resolve the origin by node first. A plan keyed only by relation scans
-- every identity for every participant in the label search.
CREATE OR REPLACE VIEW graph_claim_subject_rows AS
 SELECT k.knowledge_id,v.version,p.node_id,p.role,CASE WHEN p.role='primary' THEN v.qualifiers->>'subject_ref'
   WHEN n.kind='principal' THEN 'self' WHEN n.kind='general' THEN 'general'
   WHEN n.kind IN ('contact','identity','event','document','place','project') THEN n.kind||':'||(o.row_key->>0)
   ELSE a.entity_ref END AS subject_ref
 FROM graph_claim_keys k JOIN graph_assertion_versions v USING(assertion_id) JOIN graph_participants p USING(assertion_id,version)
 JOIN graph_nodes n ON n.node_id=p.node_id LEFT JOIN LATERAL (
    SELECT relation,row_key FROM graph_node_origins WHERE node_id=n.node_id OFFSET 0
 ) o ON
   o.relation=CASE n.kind WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' WHEN 'event' THEN 'events'
    WHEN 'document' THEN 'documents' WHEN 'place' THEN 'places' WHEN 'project' THEN 'intelligence_projects' END
 LEFT JOIN LATERAL (SELECT entity_ref FROM graph_subject_aliases WHERE node_id=n.node_id AND scope_id=v.scope_id ORDER BY entity_ref LIMIT 1) a ON true
 WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL;

-- A summary reads its facts after this snapshot. Earlier committed changes
-- are already reflected in those reads, even if delivery was delayed.
ALTER TABLE knowledge_summaries ADD COLUMN basis_snapshot pg_snapshot;

-- Direct participants are dirtied synchronously by graph_dirty_claim_subjects.
-- Follow the changed claim to its dependents, not every fact about its subject.
-- Access and source changes still propagate from the affected node.
CREATE FUNCTION graph_apply_summary_change(delivery bigint,token uuid) RETURNS integer
LANGUAGE plpgsql SET jit=off SET search_path FROM CURRENT AS $$
DECLARE changed bigint; writer xid8; affected integer;
BEGIN
 SELECT CASE WHEN x.change_kind='claim_changed' THEN x.assertion_id ELSE x.subject_id END,
        x.transaction_id INTO changed,writer
 FROM graph_changes x JOIN graph_change_deliveries d USING(change_id)
 WHERE x.change_id=delivery AND d.consumer='summary_invalidation' AND d.lease_token=token
   AND d.lease_until>clock_timestamp() AND d.acknowledged_at IS NULL FOR UPDATE OF d;
 IF NOT FOUND THEN RETURN NULL; END IF;
 WITH RECURSIVE dependent(id) AS (
   SELECT changed UNION SELECT i.dependent_id FROM dependent d CROSS JOIN LATERAL graph_dependents_for(d.id) i
 ), hit AS MATERIALIZED (
   SELECT p.user_email,p.subject_node,p.summary_version FROM dependent d
   CROSS JOIN LATERAL (
     SELECT user_email,subject_node,summary_version FROM graph_summary_pins
     WHERE assertion_id=d.id OFFSET 0
   ) p
 )
 UPDATE knowledge_summaries q SET version=version+1,summary=NULL,next_attempt_at=clock_timestamp()
 WHERE q.version=q.rendered_version AND (q.basis_snapshot IS NULL OR NOT pg_visible_in_snapshot(writer,q.basis_snapshot))
   AND EXISTS(SELECT FROM hit WHERE (hit.user_email,hit.subject_node,hit.summary_version)=(q.user_email,q.subject_node,q.version));
 GET DIAGNOSTICS affected = ROW_COUNT;
 IF NOT graph_finish_delivery('summary_invalidation',delivery,token,true) THEN
   RAISE EXCEPTION 'Delivery lease expired' USING ERRCODE='40001';
 END IF;
 RETURN affected;
END $$;
REVOKE ALL ON FUNCTION graph_apply_summary_change(bigint,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph_apply_summary_change(bigint,uuid) TO brain_personal;
CREATE OR REPLACE FUNCTION graph_invalidate_summaries(delivery bigint,token uuid) RETURNS boolean
LANGUAGE sql SET search_path FROM CURRENT AS $$
 SELECT graph_apply_summary_change(delivery,token) IS NOT NULL
$$;

-- Recheck exhausted pairs once with the new sequence proof. Never move a
-- boundary or infer completion in the migration. Preserve live requests.
UPDATE whatsapp_history_cursors h SET state='ready', attempts=2, next_attempt_at=now(),
    request_token=NULL, request_id=NULL
WHERE (h.state='stalled' OR (h.state='waiting' AND h.attempts>=3 AND h.next_attempt_at<=now()))
  AND h.reason IN ('empty_response','repeated_page','response_timeout')
  AND EXISTS (
      SELECT FROM messaging_identity_mappings m JOIN whatsapp_history_cursors other
        ON other.account_id=m.account_id
        AND other.external_chat_id=CASE WHEN h.external_chat_id=m.lid THEN m.phone ELSE m.lid END
      WHERE m.account_id=h.account_id AND NOT m.conflicted AND h.external_chat_id IN (m.lid,m.phone)
        AND other.state='complete' AND other.reason='cutoff_reached');

-- Regroup the old isolated provider backlog in both queues. Leave ordinary
-- validation failures, delayed work and paused attempts alone. Subsequent
-- failures retain the normal durable split path and attempt budget.
UPDATE intelligence_failures f SET batch_limit=8
WHERE NOT f.knowledge_only AND f.attempts=2 AND f.batch_limit IN (1,4)
  AND f.error_code IN ('invalid_request','output_exhausted')
  AND f.next_attempt_at<=now()
  AND EXISTS (SELECT FROM intelligence_sources s WHERE s.source_id=f.source_id
              AND s.owner_email=f.user_email);
