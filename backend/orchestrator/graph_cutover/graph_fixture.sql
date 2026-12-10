\echo stage traversal
SAVEPOINT graph_fixture;
CREATE TEMP TABLE fixture_ids AS SELECT coalesce(min(node_id),0)-100 AS base FROM graph_nodes;
INSERT INTO graph_scopes(owner_email) VALUES ('graph-fixture-a@example.invalid'),('graph-fixture-b@example.invalid');
INSERT INTO graph_nodes(node_id,kind,scope_id)
 SELECT f.base+x.pos,x.kind,s.scope_id FROM fixture_ids f CROSS JOIN (VALUES
 (0,'contact',NULL::text),(1,'contact',NULL),(2,'assertion',NULL),(3,'source_revision','graph-fixture-a@example.invalid'),
 (4,'task',NULL),(5,'principal','graph-fixture-a@example.invalid'),(6,'assertion','graph-fixture-a@example.invalid'),
 (7,'source_root','graph-fixture-a@example.invalid')) x(pos,kind,owner_key)
 JOIN graph_scopes s ON s.owner_email IS NOT DISTINCT FROM x.owner_key;
INSERT INTO graph_read_grants SELECT n.node_id,n.scope_id FROM graph_nodes n,fixture_ids f WHERE n.node_id BETWEEN f.base AND f.base+7;
INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape)
 SELECT node_id,scope_id,CASE WHEN node_id=f.base+2 THEN 'PARENT_OF' ELSE 'ASSIGNED_TO' END,'binary'
 FROM graph_nodes n,fixture_ids f WHERE node_id IN (f.base+2,f.base+6);
INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
 SELECT f.base+x.basis,(SELECT scope_id FROM graph_nodes WHERE node_id=f.base+x.basis),1,x.pred,'binary',f.base+x.sub,x.sk,f.base+x.obj,x.ok,'accepted',transaction_timestamp(),
 tstzrange(transaction_timestamp(),NULL,'[)'),x.meta FROM fixture_ids f CROSS JOIN (VALUES
 (2,'PARENT_OF',0,'contact',1,'contact','{"subject_role":"mother","object_role":"child"}'::jsonb),
 (6,'ASSIGNED_TO',4,'task',5,'principal','{}'::jsonb)) x(basis,pred,sub,sk,obj,ok,meta);
INSERT INTO graph_required_inputs SELECT base+x.d,base+x.i FROM fixture_ids CROSS JOIN (VALUES(2,0),(2,1),(2,3),(3,7),(6,4),(6,5)) x(d,i);
SET CONSTRAINTS ALL IMMEDIATE;
SET LOCAL brain.graph_viewer='graph-fixture-a@example.invalid';
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids;
 IF (SELECT count(*) FROM graph_edges e WHERE e.basis_id IN (b+2,b+6))<>2
 OR NOT EXISTS (SELECT FROM graph_edges e WHERE e.object_id=b+1 AND inverse_name='CHILD_OF' AND subject_role='mother') THEN
 RAISE EXCEPTION 'Authorized traversal or inverse lookup failed'; END IF;
END $$;
SAVEPOINT withdraw_episode;
SET CONSTRAINTS ALL DEFERRED;
UPDATE graph_assertion_versions SET replaced_at=transaction_timestamp() WHERE assertion_id=(SELECT base+2 FROM fixture_ids);
INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
 SELECT assertion_id,scope_id,2,predicate,shape,subject_id,subject_kind,object_id,object_kind,'withdrawn',transaction_timestamp(),valid_during,qualifiers
 FROM graph_assertion_versions WHERE assertion_id=(SELECT base+2 FROM fixture_ids) AND version=1;
SET CONSTRAINTS ALL IMMEDIATE;
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids;
 IF EXISTS(SELECT FROM graph_edges WHERE basis_id=b+2)
 OR (SELECT count(*) FROM graph_assertion_versions WHERE assertion_id=b+2)<>2 THEN RAISE EXCEPTION 'Withdrawal lost history or remained visible'; END IF; END $$;
ROLLBACK TO withdraw_episode;
RELEASE withdraw_episode;
SET LOCAL brain.graph_viewer='graph-fixture-b@example.invalid';
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids; IF EXISTS(SELECT FROM graph_edges e WHERE e.basis_id IN (b+2,b+6))
 THEN RAISE EXCEPTION 'Private assignment or derived basis exposed'; END IF; END $$;
DELETE FROM graph_read_grants WHERE node_id=(SELECT base+7 FROM fixture_ids);
SET LOCAL brain.graph_viewer='graph-fixture-a@example.invalid';
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids; IF EXISTS(SELECT FROM graph_edges e WHERE e.basis_id=b+2)
 THEN RAISE EXCEPTION 'Transitive revocation failed'; END IF; END $$;
-- Invalid endpoint kinds and overlapping active assignees must both fail.
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids;
 BEGIN
  UPDATE graph_assertion_versions SET object_id=b+3,object_kind='source_revision'
   WHERE assertion_id=b+2 AND version=1;
  RAISE EXCEPTION 'Invalid endpoint accepted';
 EXCEPTION WHEN foreign_key_violation THEN NULL; END;
 BEGIN
  SET CONSTRAINTS graph_assertion_head DEFERRED;
  INSERT INTO graph_nodes SELECT b+8,'assertion',scope_id,NULL,true FROM graph_nodes WHERE node_id=b+6;
  INSERT INTO graph_assertions SELECT b+8,node_kind,scope_id,predicate,shape FROM graph_assertions WHERE assertion_id=b+6;
  INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
   SELECT b+8,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers FROM graph_assertion_versions WHERE assertion_id=b+6;
  RAISE EXCEPTION 'Overlapping assignment accepted';
 EXCEPTION WHEN exclusion_violation THEN NULL; END;
END $$;
-- A shared task receipt with private evidence must honor the evidence grant.
SET LOCAL brain.graph_viewer='graph-fixture-a@example.invalid';
INSERT INTO graph_read_grants SELECT n.node_id,n.scope_id FROM graph_nodes n,fixture_ids f WHERE n.node_id=f.base+7;
INSERT INTO graph_nodes(node_id,kind,scope_id)
 SELECT f.base+9,'task_action',s.scope_id FROM fixture_ids f,graph_scopes s WHERE s.owner_email IS NULL;
INSERT INTO graph_read_grants SELECT n.node_id,n.scope_id FROM graph_nodes n,fixture_ids f WHERE n.node_id=f.base+9;
INSERT INTO graph_record_citations SELECT base+9,'evidence.source_id',1,base+3,'source_revision','{}' FROM fixture_ids;
INSERT INTO graph_structure SELECT base+9,'ACTION_ON',base+9,'task_action',base+4,'task' FROM fixture_ids;
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids; IF (SELECT count(*) FROM graph_edges e WHERE e.basis_id=b+9)<>2
 THEN RAISE EXCEPTION 'Missing receipt steps'; END IF; END $$;
SET LOCAL brain.graph_viewer='graph-fixture-b@example.invalid';
DO $$ DECLARE b bigint; BEGIN SELECT base INTO b FROM fixture_ids; IF EXISTS(SELECT FROM graph_edges e WHERE e.basis_id=b+9)
 THEN RAISE EXCEPTION 'Private receipt evidence exposed'; END IF; END $$;
ROLLBACK TO graph_fixture;
RELEASE graph_fixture;
