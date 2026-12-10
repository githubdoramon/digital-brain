\echo stage reconcile
DO $$ BEGIN
 IF (SELECT count(*) FROM graph_assertions)<>(SELECT count(*) FROM graph_assertion_versions WHERE replaced_at IS NULL AND NOT archived_snapshot)
 OR EXISTS(SELECT FROM graph_nodes n WHERE n.kind='assertion' AND NOT EXISTS(SELECT FROM graph_assertions a WHERE a.assertion_id=n.node_id))
 OR (SELECT count(*) FROM graph_assertions WHERE predicate='ASSIGNED_TO')<>(SELECT count(*) FROM refs WHERE relation='todos' AND path='assignee' AND dst IS NOT NULL)
 OR (SELECT count(*) FROM graph_assertions WHERE predicate='AT_PLACE')<>(SELECT count(*) FROM brain.events WHERE place_id IS NOT NULL)
 OR (SELECT count(*) FROM graph_assertions WHERE predicate='IN_PROJECT')<>(SELECT count(*) FROM brain.project_members)
 OR (SELECT count(*) FROM graph_assertion_versions WHERE archived_snapshot)<>(SELECT count(*) FROM brain.intelligence_knowledge_revisions)
 OR (SELECT count(*) FROM graph_citations)<>(SELECT count(*) FROM refs WHERE relation IN ('intelligence_knowledge','intelligence_knowledge_revisions') AND path IN ('evidence.source_id','snapshot.evidence.source_id') AND dst IS NOT NULL)
 OR (SELECT count(*) FROM binary_rows WHERE qualifiers->>'origin'='owner_review')<>(SELECT count(*) FROM graph_identity_rehearsal.reviewed_task_assignees)
 OR EXISTS(SELECT FROM refs r JOIN graph_structure s ON (s.subject_id,s.predicate)=(r.src,'REPLY_TO') WHERE r.path='reply_id' AND r.dst IS NULL)
 OR (SELECT count(*) FROM graph_record_citations)<>(SELECT count(*) FROM refs WHERE relation IN ('intelligence_projects','intelligence_proposals','intelligence_task_evidence') AND path LIKE '%.source_id' AND dst IS NOT NULL)
 OR (SELECT count(*) FROM graph_legacy_version_pins)<>(SELECT count(*) FROM claims WHERE archive)
 OR (SELECT count(*) FROM graph_assertions a JOIN km k ON k.target_id=a.assertion_id WHERE k.relation='contact_relationships')<>(SELECT count(*) FROM brain.contact_relationships)
 OR EXISTS(SELECT FROM graph_edges)
 THEN RAISE EXCEPTION 'Core parity failed'; END IF;
END $$;

-- Inspect actual visible assignments through the same view that a reader uses.
-- Bulk creation and verification share one transaction, before autovacuum sees the load.
ANALYZE graph_assertion_versions;
ANALYZE graph_nodes;
ANALYZE graph_structure;
ANALYZE graph_participants;
ANALYZE graph_citations;
ANALYZE graph_read_grants;
ANALYZE binary_rows;
CREATE TEMP TABLE assignment_visibility (visible_count bigint, wrong_audience bigint);
DO $$ DECLARE actor text; BEGIN
 FOR actor IN SELECT owner_email FROM graph_scopes WHERE owner_email IS NOT NULL LOOP
  PERFORM set_config('brain.graph_viewer',actor,true);
  INSERT INTO assignment_visibility
   SELECT count(*) FILTER(WHERE s.owner_email=actor), count(*) FILTER(WHERE s.owner_email IS DISTINCT FROM actor)
   FROM graph_edges e JOIN binary_rows b ON b.id=e.basis_id AND b.sub=e.subject_id AND b.obj=e.object_id
   JOIN graph_nodes n ON n.node_id=e.object_id JOIN graph_scopes s ON s.scope_id=n.scope_id
   WHERE e.predicate='ASSIGNED_TO' AND b.qualifiers->>'origin'='owner_review';
 END LOOP;
 PERFORM set_config('brain.graph_viewer','',true);
 IF (SELECT sum(visible_count) FROM assignment_visibility)<>(SELECT count(*) FROM graph_identity_rehearsal.reviewed_task_assignees)
 OR (SELECT sum(wrong_audience) FROM assignment_visibility)<>0 THEN RAISE EXCEPTION 'Assignment read parity failed'; END IF;
END $$;
