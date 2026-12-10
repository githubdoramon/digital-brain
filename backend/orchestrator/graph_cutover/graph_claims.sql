-- Released knowledge IDs and derived embeddings live outside immutable versions.
-- A claim's statement, validity, participants and ordered sources belong to its version.
CREATE TABLE IF NOT EXISTS graph_claim_keys (
 knowledge_id text PRIMARY KEY,assertion_id bigint NOT NULL UNIQUE REFERENCES graph_assertions,
 embedding double precision[],embedding_version integer,
 FOREIGN KEY(assertion_id,embedding_version) REFERENCES graph_assertion_versions
);
INSERT INTO graph_claim_keys(knowledge_id,assertion_id,embedding,embedding_version)
 SELECT k.knowledge_id,o.node_id,k.embedding,CASE WHEN k.embedding IS NOT NULL THEN v.version END
 FROM intelligence_knowledge k JOIN graph_node_origins o ON o.relation='intelligence_knowledge' AND o.row_key=jsonb_build_array(k.knowledge_id)
 JOIN graph_assertion_versions v ON v.assertion_id=o.node_id AND NOT v.archived_snapshot AND v.replaced_at IS NULL
 ON CONFLICT DO NOTHING;
INSERT INTO graph_claim_keys(knowledge_id,assertion_id)
 SELECT f.fact_id,o.node_id FROM user_facts f JOIN graph_node_origins o ON o.relation='user_facts' AND o.row_key=jsonb_build_array(f.fact_id)
 WHERE f.fact_mode='soft' AND NOT EXISTS(SELECT FROM graph_claim_keys c WHERE c.assertion_id=o.node_id) ON CONFLICT DO NOTHING;
SET CONSTRAINTS ALL IMMEDIATE;
SET CONSTRAINTS ALL DEFERRED;
CREATE INDEX IF NOT EXISTS graph_claim_search ON graph_assertion_versions USING gin(to_tsvector('simple',qualifiers->>'statement'))
 WHERE shape='claim' AND NOT archived_snapshot AND replaced_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS graph_claim_predicate_key ON graph_assertion_versions(scope_id,(qualifiers->>'subject_ref'),(qualifiers->>'predicate'))
 WHERE predicate='LEGACY_CLAIM' AND NOT archived_snapshot AND replaced_at IS NULL;

CREATE OR REPLACE VIEW graph_claim_rows AS
 SELECT k.knowledge_id,s.owner_email AS user_email,q.subject_ref,q.predicate,q.statement,q.status,q.applicable_at,q.valid_from,q.valid_until,
  coalesce(q.context,'unclassified') AS context,coalesce((SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_citations c
    WHERE (c.assertion_id,c.version)=(v.assertion_id,v.version)),'[]'::jsonb) AS evidence,
  coalesce(q.manual,false) AS manual,q.created_at,q.updated_at,coalesce(q.category,'general') AS category,coalesce(q.inferred,false) AS inferred,
  q.inference_reason,coalesce(q.importance,5) AS importance,q.deleted_at,coalesce(q.revision,1) AS revision,q.legacy_fact_id,q.source_thread_id,
  CASE WHEN k.embedding_version=v.version THEN k.embedding END AS embedding,to_tsvector('simple',q.statement) AS search_text,
  k.assertion_id,v.version AS graph_version
 FROM graph_claim_keys k JOIN graph_assertion_versions v USING(assertion_id) JOIN graph_scopes s USING(scope_id)
 CROSS JOIN LATERAL jsonb_to_record(v.qualifiers) q(subject_ref text,predicate text,statement text,status text,applicable_at text,
  valid_from timestamptz,valid_until timestamptz,context text,manual boolean,created_at timestamptz,updated_at timestamptz,category text,
  inferred boolean,inference_reason text,importance smallint,deleted_at timestamptz,revision bigint,legacy_fact_id text,source_thread_id text)
 WHERE v.replaced_at IS NULL AND NOT v.archived_snapshot;
CREATE OR REPLACE VIEW graph_knowledge_items WITH (security_barrier=true) AS
 SELECT k.* FROM graph_claim_rows k WHERE k.user_email=current_setting('brain.graph_viewer',true)
  AND graph_can_read_nodes(ARRAY[k.assertion_id]) AND graph_premises_current(k.assertion_id,k.graph_version);

CREATE OR REPLACE FUNCTION graph_store_claim(ident text,expected integer,fields jsonb,related text[],proof jsonb,archive_only boolean DEFAULT false)
RETURNS integer LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE scope bigint:=graph_task_actor(); actor text:=current_setting('brain.graph_viewer'); aid bigint; old graph_assertion_versions;
 sub graph_nodes; target bigint; ver integer; stamp timestamptz; ref text; cite jsonb; position bigint:=0; lower_bound timestamptz; upper_bound timestamptz; state text;
BEGIN
 IF jsonb_typeof(fields) IS DISTINCT FROM 'object' OR nullif(fields->>'statement','') IS NULL OR nullif(fields->>'predicate','') IS NULL
   OR ident IS NULL OR jsonb_typeof(proof) IS DISTINCT FROM 'array' OR jsonb_array_length(proof)=0 OR related IS NULL
   OR (fields ? 'user_email' AND fields->>'user_email' IS DISTINCT FROM actor) THEN
   RAISE EXCEPTION 'Invalid claim' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('knowledge:'||actor,0));
 SELECT k.assertion_id INTO aid FROM graph_claim_keys k JOIN graph_assertions a USING(assertion_id)
   WHERE k.knowledge_id=ident AND a.scope_id=scope FOR UPDATE OF k;
 IF aid IS NULL THEN
   IF expected IS NOT NULL OR archive_only THEN RAISE EXCEPTION 'Claim changed' USING ERRCODE='40001'; END IF;
   aid:=graph_new_node('assertion',scope);
   INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,scope,'LEGACY_CLAIM','claim');
   INSERT INTO graph_claim_keys(knowledge_id,assertion_id) VALUES(ident,aid);
   INSERT INTO graph_node_origins VALUES('intelligence_knowledge',jsonb_build_array(ident),aid);
 ELSE
   IF EXISTS(SELECT FROM graph_nodes WHERE node_id=aid AND erased_at IS NOT NULL) THEN
     RAISE EXCEPTION 'Erased claim' USING ERRCODE='55000';
   END IF;
   SELECT * INTO STRICT old FROM graph_assertion_versions WHERE assertion_id=aid AND replaced_at IS NULL AND NOT archived_snapshot FOR UPDATE;
   IF old.version IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Claim changed' USING ERRCODE='40001'; END IF;
 END IF;
 target:=graph_resolve_subject(fields->>'subject_ref');
 SELECT * INTO sub FROM graph_nodes WHERE node_id=target;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unavailable claim subject' USING ERRCODE='42501'; END IF;
 lower_bound:=(fields->>'valid_from')::timestamptz; upper_bound:=(fields->>'valid_until')::timestamptz;
 state:=CASE WHEN fields->>'deleted_at' IS NOT NULL THEN 'withdrawn' WHEN fields->>'status'='current' THEN 'accepted' ELSE fields->>'status' END;
 IF state IS NULL OR state NOT IN ('accepted','historical','uncertain','conflicted','withdrawn') THEN RAISE EXCEPTION 'Invalid claim status' USING ERRCODE='23514'; END IF;
 stamp:=clock_timestamp(); SELECT coalesce(max(version),0)+1 INTO ver FROM graph_assertion_versions WHERE assertion_id=aid;
 IF old.assertion_id IS NOT NULL AND NOT archive_only THEN
   UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=aid AND version=old.version;
 END IF;
 INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,status,recorded_at,archived_snapshot,valid_during,qualifiers)
 VALUES(aid,scope,ver,'LEGACY_CLAIM','claim',sub.node_id,sub.kind,state,stamp,archive_only,
   CASE WHEN lower_bound IS NOT NULL OR upper_bound IS NOT NULL THEN tstzrange(lower_bound,upper_bound,'[)') END,
   fields-ARRAY['evidence','embedding','search_text','assertion_id','graph_version','subjects','related_subjects']);
 INSERT INTO graph_participants VALUES(aid,ver,'primary',sub.node_id);
 FOREACH ref IN ARRAY related LOOP
   target:=graph_resolve_subject(ref);
   IF target IS NULL THEN RAISE EXCEPTION 'Unavailable claim participant' USING ERRCODE='42501'; END IF;
   IF target<>sub.node_id THEN INSERT INTO graph_participants VALUES(aid,ver,'about',target) ON CONFLICT DO NOTHING; END IF;
 END LOOP;
 FOR cite IN SELECT value FROM jsonb_array_elements(proof) LOOP
   SELECT node_id INTO target FROM graph_node_origins WHERE relation='intelligence_sources' AND row_key=jsonb_build_array(cite->>'source_id');
   IF target IS NULL OR NOT graph_can_read_nodes(ARRAY[target]) THEN RAISE EXCEPTION 'Unavailable claim evidence' USING ERRCODE='42501'; END IF;
   position:=position+1;
   INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage) VALUES(aid,ver,position,target,cite);
 END LOOP;
 IF NOT archive_only THEN
   UPDATE graph_claim_keys SET embedding=NULL,embedding_version=NULL WHERE assertion_id=aid;
   UPDATE graph_nodes SET current_eligible=true WHERE node_id=aid AND NOT current_eligible;
   INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
     VALUES(scope,sub.node_id,'claim_changed',aid,ver,sub.node_id,stamp);
 END IF;
 IF NOT archive_only THEN
   PERFORM graph_dirty_claim_subjects(aid,old.version,ver);
   PERFORM graph_claim_wait_changed(ident,old.qualifiers,coalesce((SELECT jsonb_agg(passage ORDER BY ordinal)
     FROM graph_citations WHERE assertion_id=aid AND version=old.version),'[]'::jsonb));
 END IF;
 RETURN ver;
END $$;
REVOKE ALL ON FUNCTION graph_store_claim(text,integer,jsonb,text[],jsonb,boolean) FROM PUBLIC;

CREATE OR REPLACE VIEW graph_claim_subject_rows AS
 SELECT k.knowledge_id,v.version,p.node_id,p.role,CASE WHEN p.role='primary' THEN v.qualifiers->>'subject_ref'
   WHEN n.kind='principal' THEN 'self' WHEN n.kind='general' THEN 'general'
   WHEN n.kind IN ('contact','identity','event','document','place','project') THEN n.kind||':'||(o.row_key->>0)
   ELSE a.entity_ref END AS subject_ref
 FROM graph_claim_keys k JOIN graph_assertion_versions v USING(assertion_id) JOIN graph_participants p USING(assertion_id,version)
 JOIN graph_nodes n ON n.node_id=p.node_id LEFT JOIN graph_node_origins o ON o.node_id=n.node_id AND
   o.relation=CASE n.kind WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' WHEN 'event' THEN 'events'
    WHEN 'document' THEN 'documents' WHEN 'place' THEN 'places' WHEN 'project' THEN 'intelligence_projects' END
 LEFT JOIN LATERAL (SELECT entity_ref FROM graph_subject_aliases WHERE node_id=n.node_id AND scope_id=v.scope_id ORDER BY entity_ref LIMIT 1) a ON true
 WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL;
CREATE OR REPLACE VIEW graph_knowledge_subjects WITH (security_barrier=true) AS
 SELECT s.knowledge_id,s.subject_ref FROM graph_claim_subject_rows s JOIN graph_knowledge_items k USING(knowledge_id)
 WHERE s.subject_ref IS NOT NULL AND graph_can_read_nodes(ARRAY[s.node_id]);
