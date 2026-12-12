SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

-- A traversal already has a node key. Read its native access state by that
-- key before joining provider data or checking a saved wait.
CREATE FUNCTION graph_native_denies(target bigint) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
 WITH origins AS MATERIALIZED (
   SELECT relation,row_key->>0 AS key FROM graph_node_origins WHERE node_id=target
     AND relation IN ('contact_groups','messaging_conversations','messaging_messages')
 )
 SELECT EXISTS(
   SELECT FROM origins o CROSS JOIN LATERAL (
     SELECT FROM contact_groups g WHERE o.relation='contact_groups' AND g.group_id=o.key
       AND NOT EXISTS(SELECT FROM contacts c WHERE c.contact_id=g.owner_contact_id
         AND lower(current_setting('brain.graph_viewer',true))=ANY(c.emails)
         AND NOT EXISTS(SELECT FROM contacts other WHERE other.contact_id<>c.contact_id
           AND lower(current_setting('brain.graph_viewer',true))=ANY(other.emails)))
     UNION ALL SELECT FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
       WHERE o.relation='messaging_conversations' AND c.conversation_id=o.key
         AND (c.analysis_excluded OR (c.kind='channel' AND a.provider<>'teams')
           OR (a.provider='teams' AND NOT EXISTS(SELECT FROM messaging_sources s
             WHERE s.account_id=c.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available)))
     UNION ALL SELECT FROM messaging_messages m WHERE o.relation='messaging_messages' AND m.message_id=o.key
       AND (m.deleted OR m.provisional_sender OR m.revision_conflict OR m.head_conflict
         OR EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id))
   ) denied
 ) OR EXISTS(
   SELECT FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
   CROSS JOIN LATERAL (
     SELECT status,deleted_at,valid_until,valid_from FROM graph_claim_rows k
     WHERE k.knowledge_id=w.knowledge_id OFFSET 0
   ) k
   WHERE w.assertion_id=target AND (w.checked_generation IS DISTINCT FROM e.generation
     OR k.status<>'current' OR k.deleted_at IS NOT NULL OR k.valid_until<=now() OR k.valid_from>now())
 )
$$;
REVOKE ALL ON FUNCTION graph_native_denies(bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION graph_can_read_nodes(roots bigint[]) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,pg_catalog AS $$
 WITH RECURSIVE viewer AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=nullif(current_setting('brain.graph_viewer',true),'')
 ), required(id) AS (
   SELECT DISTINCT unnest(roots)
   UNION SELECT d.input_id FROM required r CROSS JOIN LATERAL graph_inputs_for(r.id) d
 )
 SELECT EXISTS(SELECT FROM viewer) AND NOT EXISTS (
   SELECT FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
   WHERE n.node_id IS NULL OR n.erased_at IS NOT NULL OR n.retired_at IS NOT NULL OR NOT n.current_eligible
      OR NOT EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes s ON s.scope_id=g.audience_scope
          WHERE g.node_id=r.id AND (s.owner_email IS NULL OR s.scope_id IN (SELECT scope_id FROM viewer)))
      OR graph_hold_denies(r.id) OR graph_native_denies(r.id))
$$;

CREATE OR REPLACE FUNCTION graph_wait_read_pin(pin bigint) RETURNS boolean
LANGUAGE sql STABLE SET jit=off SET search_path FROM CURRENT AS $$
 SELECT EXISTS(SELECT FROM graph_nodes n JOIN graph_read_grants g USING(node_id)
   JOIN graph_scopes s ON s.scope_id=g.audience_scope WHERE n.node_id=pin AND n.kind='source_revision'
   AND n.retired_at IS NULL AND n.erased_at IS NULL AND s.owner_email=current_setting('brain.graph_viewer',true)
   AND EXISTS(SELECT FROM graph_structure WHERE basis_id=pin AND predicate='SOURCE_RECORD')
   AND NOT EXISTS(SELECT FROM graph_inputs_for(pin) d WHERE NOT graph_can_read_nodes(ARRAY[d.input_id])))
$$;

-- Walk version pins backward from an affected endpoint, including historical
-- versions still referenced by a current head. Keep native reverse edges
-- indexed and independent of the total archive size.
CREATE FUNCTION graph_dependents_for(target bigint) RETURNS TABLE(dependent_id bigint)
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,pg_catalog AS $$
 WITH RECURSIVE attached(id,v) AS (
   (
     SELECT assertion_id,version FROM graph_assertion_versions WHERE subject_id=target
     UNION SELECT assertion_id,version FROM graph_assertion_versions WHERE object_id=target
     UNION SELECT assertion_id,version FROM graph_participants WHERE node_id=target
     UNION SELECT assertion_id,version FROM graph_citations WHERE source_id=target
     UNION SELECT assertion_id,version FROM graph_version_inputs WHERE input_id=target
   )
   UNION SELECT p.assertion_id,p.version FROM attached a CROSS JOIN LATERAL (
     SELECT assertion_id,version FROM graph_version_inputs
     WHERE (input_id,input_version)=(a.id,a.v) OFFSET 0
   ) p
 )
 SELECT a.id FROM attached a CROSS JOIN LATERAL (
   SELECT 1 FROM graph_assertion_versions v WHERE (v.assertion_id,v.version)=(a.id,a.v)
   AND v.replaced_at IS NULL AND NOT v.archived_snapshot OFFSET 0
 ) head
 UNION ALL SELECT i.dependent_id FROM graph_required_inputs i WHERE i.input_id=target
 UNION ALL SELECT c.record_id FROM graph_record_citations c
   JOIN graph_nodes n ON n.node_id=c.record_id WHERE c.source_id=target
     AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
 UNION ALL SELECT s.basis_id FROM graph_structure s WHERE s.object_id=target AND s.predicate IN
   ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD','REVISION_OF','DELIVERED_IN','ACTION_ON');
$$;
REVOKE ALL ON FUNCTION graph_dependents_for(bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION graph_invalidate_summaries(delivery bigint,token uuid) RETURNS boolean
LANGUAGE plpgsql SET jit=off SET search_path FROM CURRENT AS $$
DECLARE changed bigint;
BEGIN
 SELECT x.subject_id INTO changed FROM graph_changes x JOIN graph_change_deliveries d USING(change_id)
  WHERE x.change_id=delivery AND d.consumer='summary_invalidation' AND d.lease_token=token AND d.lease_until>clock_timestamp() AND d.acknowledged_at IS NULL FOR UPDATE OF d;
 IF NOT FOUND THEN RETURN false; END IF;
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
 WHERE q.version=q.rendered_version AND EXISTS(SELECT FROM hit WHERE (hit.user_email,hit.subject_node,hit.summary_version)=(q.user_email,q.subject_node,q.version));
 IF NOT graph_finish_delivery('summary_invalidation',delivery,token,true) THEN RAISE EXCEPTION 'Delivery lease expired' USING ERRCODE='40001'; END IF;
 RETURN true;
END $$;

SET LOCAL search_path=brain,brain_graph,public;
