-- Copy-only identity rehearsal. The runner injects the checkout ledger and fixed manifest.
\echo stage target
SELECT pg_advisory_lock(632704181) AS locked \gset
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL search_path = pg_temp, pg_catalog, graph_identity_rehearsal;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL DateStyle TO 'ISO, YMD';
SET LOCAL row_security = off;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '8min';
CREATE TEMP TABLE expected_ledger(version text, filename text, checksum text) ON COMMIT DROP;
-- @ledger
DO $guard$
BEGIN
 IF EXISTS (SELECT FROM expected_ledger e FULL JOIN brain.schema_migrations m USING(version)
            WHERE (e.filename,e.checksum) IS DISTINCT FROM (m.filename,m.checksum)) THEN
    RAISE EXCEPTION 'Unexpected migration ledger';
 END IF;
 IF to_regnamespace('graph_identity_rehearsal') IS NULL THEN
    CREATE SCHEMA graph_identity_rehearsal;
    COMMENT ON SCHEMA graph_identity_rehearsal IS 'Digital Brain private typed identity rehearsal v1';
 ELSIF obj_description(to_regnamespace('graph_identity_rehearsal'),'pg_namespace')
       IS DISTINCT FROM 'Digital Brain private typed identity rehearsal v1' THEN
    RAISE EXCEPTION 'Unrecognized rehearsal schema';
 END IF;
END $guard$;
REVOKE ALL ON SCHEMA graph_identity_rehearsal FROM PUBLIC;
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.targets (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 address jsonb NOT NULL UNIQUE CHECK (jsonb_array_length(address)=4)
);
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.legacy_map (
 relation text NOT NULL, row_key jsonb NOT NULL, owner_email text, instance jsonb NOT NULL,
 policy text NOT NULL, target_id bigint NOT NULL REFERENCES graph_identity_rehearsal.targets,
 PRIMARY KEY(relation,row_key)
);
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.reference_map (
 relation text NOT NULL, row_key jsonb NOT NULL, path text NOT NULL, occurrence jsonb NOT NULL,
 requested_kind text NOT NULL, lookup_key jsonb NOT NULL, outcome text NOT NULL,
 candidate_count bigint NOT NULL, target_id bigint REFERENCES graph_identity_rehearsal.targets,
 PRIMARY KEY(relation,row_key,path,occurrence),
 FOREIGN KEY(relation,row_key) REFERENCES graph_identity_rehearsal.legacy_map,
 CHECK ((outcome IN ('exact','archival') AND candidate_count=1 AND target_id IS NOT NULL)
     OR (outcome='ambiguous' AND candidate_count>1 AND target_id IS NULL)
     OR (outcome IN ('missing','retained','deferred') AND candidate_count=0 AND target_id IS NULL))
);
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.ambiguous_candidates (
 relation text NOT NULL,row_key jsonb NOT NULL,path text NOT NULL,occurrence jsonb NOT NULL,
 target_id bigint NOT NULL REFERENCES graph_identity_rehearsal.targets,
 PRIMARY KEY(relation,row_key,path,occurrence,target_id),
 FOREIGN KEY(relation,row_key,path,occurrence) REFERENCES graph_identity_rehearsal.reference_map
);
-- @review_decisions
-- @snapshot
TRUNCATE graph_identity_rehearsal.ambiguous_candidates, graph_identity_rehearsal.reference_map, graph_identity_rehearsal.legacy_map;
CREATE TEMP TABLE profiles(relation text PRIMARY KEY, kind text NOT NULL, manifest boolean DEFAULT true);
-- @profiles
INSERT INTO profiles VALUES ('intelligence_runs','native_record',false);
-- Include both ends of all actual FKs touching a manifest table, including worker FKs.
WITH involved AS (
 SELECT c.conrelid AS child,c.confrelid AS parent FROM pg_constraint c
 WHERE c.contype='f' AND EXISTS (SELECT FROM profiles p WHERE p.manifest AND to_regclass(format('brain.%I',p.relation)) IN (c.conrelid,c.confrelid))
)
INSERT INTO profiles
 SELECT DISTINCT c.relname,'native_record',false FROM involved i JOIN pg_class c ON c.oid IN (i.child,i.parent)
 WHERE c.relnamespace='brain'::regnamespace ON CONFLICT DO NOTHING;
CREATE FUNCTION pg_temp.addr(kind text, owner_key text, instance jsonb, legacy_key jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
 SELECT jsonb_build_array(kind,owner_key,instance,legacy_key)
$$;
CREATE TEMP TABLE keys (
 relation text, loc tid, row_key jsonb, owner_email text, instance jsonb, address jsonb, policy text,
 PRIMARY KEY(relation,loc), UNIQUE(relation,row_key)
);
\echo stage native_keys
DO $keys$
DECLARE p record; key_sql text; owner_sql text; instance_sql text; policy text; extra text;
BEGIN
 FOR p IN SELECT *,to_regclass(format('brain.%I',relation)) AS oid FROM profiles LOOP
  SELECT 'jsonb_build_array('||string_agg(format('t.%I::text',a.attname),',' ORDER BY u.ord)||')'
   INTO key_sql FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY u(num,ord)
   JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=u.num WHERE c.contype='p' AND c.conrelid=p.oid;
  IF p.relation='intelligence_task_evidence' THEN
   -- Identical rows form a multiset. The rank distinguishes copies; ctid is never persisted.
   key_sql := 'jsonb_build_array(t.todo_id,t.user_email,t.action,t.recorded_at,
       encode(sha256(convert_to(t.evidence::text,''UTF8'')),''hex''),
       row_number() over(partition by t.todo_id,t.user_email,t.action,t.recorded_at,t.evidence order by t.ctid))';
  END IF;
  IF key_sql IS NULL THEN RAISE EXCEPTION 'Missing stable key contract'; END IF;
  extra := '';
  owner_sql := CASE WHEN EXISTS (SELECT FROM pg_attribute WHERE attrelid=p.oid AND attname='user_email')
               THEN 't.user_email' ELSE 'NULL::text' END;
  instance_sql := '''[]''::jsonb';
  CASE
   WHEN p.relation='intelligence_sources' THEN owner_sql := 't.owner_email';
   WHEN p.relation='todos' THEN
    extra := ' LEFT JOIN brain.intelligence_projects s USING(project_id)';
    owner_sql := 'coalesce(s.user_email,t.analysis_owner)';
   WHEN p.relation IN ('intelligence_knowledge_revisions','knowledge_subjects') THEN
    extra := ' JOIN brain.intelligence_knowledge s USING(knowledge_id)'; owner_sql := 's.user_email';
   WHEN p.relation='project_record_links' THEN
    extra := ' JOIN brain.intelligence_projects s USING(project_id)'; owner_sql := 's.user_email';
   WHEN p.relation IN ('todo_contacts','todo_events','todo_places') THEN
    extra := ' JOIN brain.todos task USING(todo_id) LEFT JOIN brain.intelligence_projects s USING(project_id)';
    owner_sql := 'coalesce(s.user_email,task.analysis_owner)';
   WHEN p.relation='conversation_messages' THEN
    extra := ' JOIN brain.conversation_threads s ON s.id=t.thread_id'; owner_sql := 's.user_email';
   WHEN p.relation='proposed_event_media' THEN
    extra := ' JOIN brain.proposed_events s USING(proposal_id)'; owner_sql := 's.user_email';
   WHEN p.relation='messaging_accounts' THEN instance_sql := 'jsonb_build_array(t.provider,t.account_id)';
   WHEN p.relation IN ('messaging_identity_links','messaging_revisions','messaging_identities','messaging_conversations',
                       'messaging_messages','messaging_memberships') THEN
    extra := CASE p.relation WHEN 'messaging_identity_links' THEN ' JOIN brain.messaging_identities i USING(identity_id) JOIN brain.messaging_accounts s USING(account_id)'
              WHEN 'messaging_revisions' THEN ' JOIN brain.messaging_messages m USING(message_id) JOIN brain.messaging_accounts s USING(account_id)'
              ELSE ' JOIN brain.messaging_accounts s USING(account_id)' END;
    owner_sql := 's.user_email'; instance_sql := 'jsonb_build_array(s.provider,s.account_id)';
   ELSE NULL;
  END CASE;
  policy := CASE WHEN p.kind='native_record' THEN 'retained_native'
                 WHEN p.kind IN ('relationship_episode','attachment') THEN 'episode_key'
                 ELSE 'typed_record' END;
  EXECUTE format('INSERT INTO keys SELECT %L,loc,k,o,i,pg_temp.addr(%L,o,i,jsonb_build_array(%L,k)),%L
     FROM (SELECT t.ctid loc,%s k,%s o,%s i FROM brain.%I t %s) q',
     p.relation,p.kind,p.relation,policy,key_sql,owner_sql,instance_sql,p.relation,extra);
  EXECUTE format('SELECT (SELECT count(*) FROM brain.%I) <> (SELECT count(*) FROM keys WHERE relation=%L)',
                 p.relation,p.relation) INTO STRICT extra;
  IF extra::boolean THEN RAISE EXCEPTION 'Incomplete key enumeration'; END IF;
 END LOOP;
END $keys$;
ANALYZE keys;
\echo stage aliases
CREATE TEMP TABLE candidates (kind text, lookup jsonb, owner_email text, address jsonb, policy text DEFAULT 'exact');
-- Native PK lookup is separate from external provider and owner-scoped subject lookup.
INSERT INTO candidates(kind,lookup,owner_email,address)
 SELECT p.kind,k.row_key,k.owner_email,k.address FROM keys k JOIN profiles p USING(relation)
 WHERE p.manifest AND p.kind NOT IN ('native_record','relationship_episode','catalog','rule_or_soft_fact');
CREATE TEMP TABLE owners AS SELECT DISTINCT owner_email FROM keys WHERE owner_email IS NOT NULL;
INSERT INTO candidates(kind,lookup,owner_email,address)
 SELECT v.kind,'[]'::jsonb,o.owner_email,pg_temp.addr(v.kind,o.owner_email,'[]'::jsonb,'[]'::jsonb) FROM owners o
 CROSS JOIN (VALUES ('principal'),('general')) v(kind);
CREATE TEMP TABLE subjects AS
 SELECT 'contact:'|| (lookup->>0) ref, owner_email,address,'exact' policy FROM candidates WHERE kind='contact'
 UNION ALL SELECT kind||':'||(lookup->>0),owner_email,address,'exact' FROM candidates
 WHERE kind IN ('identity','event','document','project','place')
 UNION ALL SELECT CASE kind WHEN 'principal' THEN 'self' ELSE 'general' END,owner_email,address,'exact'
 FROM candidates WHERE kind IN ('principal','general');
UPDATE keys k SET address=coalesce(s.address,pg_temp.addr(CASE WHEN e.entity_ref LIKE 'entity:%' THEN 'concept' ELSE 'archival_subject' END,
                                e.user_email,'[]'::jsonb,jsonb_build_array(e.entity_ref))),
 policy=CASE WHEN s.address IS NOT NULL THEN 'native_alias' WHEN e.entity_ref LIKE 'entity:%' THEN 'scoped_concept' ELSE 'archival' END
 FROM brain.knowledge_entities e LEFT JOIN subjects s ON s.ref=e.entity_ref AND (s.owner_email IS NULL OR s.owner_email=e.user_email)
 WHERE k.relation='knowledge_entities' AND k.loc=e.ctid;
INSERT INTO subjects SELECT e.entity_ref,e.user_email,k.address,CASE k.policy WHEN 'archival' THEN 'archival' ELSE 'exact' END
 FROM brain.knowledge_entities e JOIN keys k ON k.relation='knowledge_entities' AND k.loc=e.ctid WHERE k.policy<>'native_alias';
INSERT INTO candidates SELECT 'subject',jsonb_build_array(ref),owner_email,address,policy FROM subjects;
UPDATE keys k SET address=coalesce(claim.address,pg_temp.addr(CASE WHEN f.fact_mode='soft' THEN 'claim' ELSE 'hard_rule' END,
            f.user_email,'[]'::jsonb,jsonb_build_array('user_facts',k.row_key))),
 policy=CASE WHEN claim.address IS NOT NULL THEN 'import_alias' WHEN f.fact_mode='soft' THEN 'soft_claim' ELSE 'retained_native' END
 FROM brain.user_facts f LEFT JOIN brain.intelligence_knowledge i ON f.fact_mode='soft' AND (i.user_email,i.legacy_fact_id)=(f.user_email,f.fact_id)
 LEFT JOIN keys claim ON claim.relation='intelligence_knowledge' AND claim.loc=i.ctid
 WHERE k.relation='user_facts' AND k.loc=f.ctid;
INSERT INTO candidates SELECT 'legacy_fact',row_key,owner_email,address,'exact' FROM keys WHERE relation='user_facts';
INSERT INTO candidates SELECT DISTINCT 'source_root',jsonb_build_array(s.kind,s.entity_id),s.owner_email,
 pg_temp.addr('source_root',s.owner_email,'[]'::jsonb,jsonb_build_array(s.kind,s.entity_id)),'exact' FROM brain.intelligence_sources s;
INSERT INTO candidates SELECT DISTINCT 'immich_asset',jsonb_build_array(x.id),NULL,
 pg_temp.addr('asset',NULL,'["installation_immich"]',jsonb_build_array(x.id)),'exact'
 FROM (SELECT immich_asset_id id FROM brain.event_photos UNION SELECT immich_asset_id FROM brain.proposed_event_media) x;
INSERT INTO candidates SELECT 'provider_message',jsonb_build_array(m.account_id,m.conversation_id,m.external_id),k.owner_email,k.address,'exact'
 FROM brain.messaging_messages m JOIN keys k ON k.relation='messaging_messages' AND k.loc=m.ctid;
INSERT INTO candidates SELECT 'thread_message',jsonb_build_array(m.thread_id,m.message_id::text),k.owner_email,k.address,'exact'
 FROM brain.conversation_messages m JOIN keys k ON k.relation='conversation_messages' AND k.loc=m.ctid;
CREATE INDEX ON candidates(kind,lookup);
ANALYZE candidates;
CREATE TEMP TABLE requests (
 relation text, loc tid, path text, occurrence jsonb, kind text, lookup jsonb, handling text DEFAULT 'lookup'
);
\echo stage references
INSERT INTO requests SELECT 'intelligence_sources',s.ctid,'original_root','[]'::jsonb,'source_root',
 jsonb_build_array(s.kind,s.entity_id),'same_scope' FROM brain.intelligence_sources s;
INSERT INTO requests SELECT 'intelligence_sources',s.ctid,'native_backing','[]'::jsonb,
 CASE s.kind WHEN 'contact_note' THEN 'contact' WHEN 'chat' THEN 'chat_message' WHEN 'manual_fact' THEN 'contact_proposal' ELSE s.kind END,
 jsonb_build_array(s.entity_id),CASE WHEN s.kind='manual_fact' AND (s.payload->>'contact_id' IS NULL OR s.payload ? 'origin') THEN 'retained' ELSE 'lookup' END FROM brain.intelligence_sources s;
INSERT INTO requests SELECT 'intelligence_sources',s.ctid,'payload.'||v.field,'[]'::jsonb,v.kind,jsonb_build_array(s.payload->>v.field),'lookup'
 FROM brain.intelligence_sources s CROSS JOIN (VALUES ('thread_id','thread'),('identity_id','identity'),
 ('conversation_id','conversation'),('contact_id','contact')) v(field,kind) WHERE s.payload->>v.field IS NOT NULL;
INSERT INTO requests SELECT 'intelligence_knowledge',k.ctid,'subject_ref','[]'::jsonb,'subject',jsonb_build_array(k.subject_ref),'lookup'
 FROM brain.intelligence_knowledge k
 UNION ALL SELECT 'knowledge_subjects',k.ctid,'subject_ref','[]'::jsonb,'subject',jsonb_build_array(k.subject_ref),'lookup' FROM brain.knowledge_subjects k
 UNION ALL SELECT 'knowledge_summaries',k.ctid,'subject_ref','[]'::jsonb,'subject',jsonb_build_array(k.subject_ref),'lookup' FROM brain.knowledge_summaries k
 UNION ALL SELECT 'intelligence_knowledge_revisions',r.ctid,'snapshot.subject_ref','[]'::jsonb,'subject',jsonb_build_array(r.snapshot->>'subject_ref'),'lookup'
 FROM brain.intelligence_knowledge_revisions r WHERE r.snapshot ? 'subject_ref';
INSERT INTO requests SELECT 'intelligence_knowledge',k.ctid,'legacy_fact_id','[]'::jsonb,'legacy_fact',jsonb_build_array(k.legacy_fact_id),'lookup'
 FROM brain.intelligence_knowledge k WHERE k.legacy_fact_id IS NOT NULL
 UNION ALL SELECT 'intelligence_knowledge',k.ctid,'source_thread_id','[]'::jsonb,'thread',jsonb_build_array(k.source_thread_id),'lookup'
 FROM brain.intelligence_knowledge k WHERE k.source_thread_id IS NOT NULL
 UNION ALL SELECT 'user_facts',f.ctid,'source_thread_id','[]'::jsonb,'thread',jsonb_build_array(f.source_thread_id),'lookup'
 FROM brain.user_facts f WHERE f.source_thread_id IS NOT NULL;
INSERT INTO requests SELECT 'messaging_messages',m.ctid,'reply_id','[]'::jsonb,'provider_message',
 jsonb_build_array(m.account_id,m.conversation_id,m.reply_id),'same_scope' FROM brain.messaging_messages m WHERE m.reply_id IS NOT NULL;
INSERT INTO requests SELECT 'messaging_identity_links',l.ctid,v.field,'[]'::jsonb,'contact',jsonb_build_array(v.id),'lookup'
 FROM brain.messaging_identity_links l CROSS JOIN LATERAL (VALUES ('old_contact_id',l.old_contact_id),('new_contact_id',l.new_contact_id)) v(field,id)
 WHERE v.id IS NOT NULL;
INSERT INTO requests SELECT 'proposed_events',p.ctid,'suggested_contact_ids',to_jsonb(e.ord),'contact',jsonb_build_array(e.id),'lookup'
 FROM brain.proposed_events p CROSS JOIN LATERAL unnest(p.suggested_contact_ids) WITH ORDINALITY e(id,ord);
INSERT INTO requests SELECT 'proposed_event_ignores',p.ctid,'value','[]'::jsonb,'place',jsonb_build_array(p.value),'lookup'
 FROM brain.proposed_event_ignores p WHERE ignore_type='place_id';
INSERT INTO requests SELECT 'todos',t.ctid,'assignee','[]'::jsonb,CASE WHEN t.assignee_kind='user' THEN 'principal' ELSE t.assignee_kind END,
 CASE WHEN t.assignee_kind='user' AND (t.assignee_ref IS NULL OR t.assignee_ref='self') THEN '[]'::jsonb ELSE jsonb_build_array(t.assignee_ref) END,
 CASE WHEN t.assignee_kind='unknown' THEN 'retained' ELSE 'lookup' END FROM brain.todos t;
INSERT INTO requests SELECT 'event_photos',p.ctid,'immich_asset_id','[]'::jsonb,'immich_asset',jsonb_build_array(p.immich_asset_id),'lookup' FROM brain.event_photos p
 UNION ALL SELECT 'proposed_event_media',p.ctid,'immich_asset_id','[]'::jsonb,'immich_asset',jsonb_build_array(p.immich_asset_id),'lookup' FROM brain.proposed_event_media p;
CREATE FUNCTION pg_temp.items(value jsonb) RETURNS SETOF jsonb LANGUAGE sql IMMUTABLE AS $$
 SELECT * FROM jsonb_array_elements(CASE WHEN jsonb_typeof(value)='array' THEN value ELSE '[]'::jsonb END)
$$;
CREATE FUNCTION pg_temp.object_value(value jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
 SELECT CASE WHEN jsonb_typeof(value)='object' THEN value ELSE '{}'::jsonb END
$$;
CREATE TEMP VIEW evidence_bags AS
 SELECT 'intelligence_knowledge' relation,k.ctid loc,'evidence' path,k.evidence bag FROM brain.intelligence_knowledge k
 UNION ALL SELECT 'intelligence_projects',p.ctid,'evidence',p.evidence FROM brain.intelligence_projects p
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'evidence',p.evidence FROM brain.intelligence_proposals p
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'resolution_evidence',p.resolution_evidence FROM brain.intelligence_proposals p
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'payload.review_evidence',p.payload->'review_evidence' FROM brain.intelligence_proposals p
 UNION ALL SELECT 'intelligence_task_evidence',t.ctid,'evidence',t.evidence FROM brain.intelligence_task_evidence t
 UNION ALL SELECT 'intelligence_knowledge_revisions',r.ctid,'snapshot.evidence',r.snapshot->'evidence' FROM brain.intelligence_knowledge_revisions r;
INSERT INTO requests SELECT b.relation,b.loc,b.path||'.source_id',to_jsonb(e.ord),'source_revision',jsonb_build_array(e.item->>'source_id'),'lookup'
 FROM evidence_bags b CROSS JOIN LATERAL pg_temp.items(b.bag) WITH ORDINALITY e(item,ord);
INSERT INTO requests SELECT b.relation,b.loc,b.path,'[]'::jsonb,'evidence_collection','[]'::jsonb,
 CASE WHEN b.bag='[]'::jsonb OR (b.path='resolution_evidence' AND jsonb_typeof(b.bag->'contacts') IN ('object','null')) THEN 'retained' ELSE 'deferred' END
 FROM evidence_bags b WHERE b.bag IS NOT NULL AND (b.bag='[]'::jsonb OR jsonb_typeof(b.bag)<>'array');
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,'resolution_evidence.contacts',to_jsonb(e.key),'contact',jsonb_build_array(e.value),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL jsonb_each_text(pg_temp.object_value(p.resolution_evidence->'contacts')) e;
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,'accepted_id','[]'::jsonb,
 CASE p.kind WHEN 'task_change' THEN 'task' WHEN 'project_link' THEN 'project' WHEN 'contact_change' THEN 'contact' ELSE p.kind END,
 jsonb_build_array(p.accepted_id),'lookup' FROM brain.intelligence_proposals p WHERE p.accepted_id IS NOT NULL;
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,'payload.'||v.field,'[]'::jsonb,coalesce(v.kind,'unknown'),jsonb_build_array(p.payload->>v.field),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL (VALUES
 ('project_id','project'),('record_id',p.payload->>'record_kind'),('existing_id',CASE p.kind WHEN 'task_change' THEN 'task' ELSE 'unknown' END),
 ('subject_ref','subject'),('assignee_ref',p.payload->>'assignee_kind')) v(field,kind) WHERE p.payload->>v.field IS NOT NULL;
INSERT INTO requests SELECT 'conversation_threads',t.ctid,'workspace.'||v.field,'[]'::jsonb,'thread_message',jsonb_build_array(t.id,t.active_workspace->>v.field),'same_scope'
 FROM brain.conversation_threads t CROSS JOIN (VALUES ('goal_message_id'),('last_user_message_id')) v(field) WHERE t.active_workspace->>v.field IS NOT NULL;
INSERT INTO requests SELECT 'conversation_threads',t.ctid,'workspace.'||v.field||'.message_id',to_jsonb(e.ord),'thread_message',
 jsonb_build_array(t.id,e.item->>'message_id'),'same_scope' FROM brain.conversation_threads t CROSS JOIN (VALUES ('notes'),('references')) v(field)
 CROSS JOIN LATERAL pg_temp.items(t.active_workspace->v.field) WITH ORDINALITY e(item,ord) WHERE e.item->>'message_id' IS NOT NULL;
INSERT INTO requests SELECT 'conversation_threads',t.ctid,'workspace.references.entity_id',to_jsonb(e.ord),
 CASE e.item->>'entity_type' WHEN 'todo' THEN 'task' WHEN 'knowledge' THEN 'claim' ELSE coalesce(e.item->>'entity_type','unknown') END,
 jsonb_build_array(e.item->>'entity_id'),'lookup'
 FROM brain.conversation_threads t CROSS JOIN LATERAL pg_temp.items(t.active_workspace->'references') WITH ORDINALITY e(item,ord);
INSERT INTO requests SELECT 'daily_briefing_news_items',n.ctid,v.field,'[]'::jsonb,v.kind,jsonb_build_array(v.id),'lookup'
 FROM brain.daily_briefing_news_items n CROSS JOIN LATERAL (VALUES ('cluster_id','story',n.cluster_id),('briefing_id','briefing',n.briefing_id)) v(field,kind,id)
 WHERE v.id IS NOT NULL
 UNION ALL SELECT 'news_user_interactions',n.ctid,v.field,'[]'::jsonb,v.kind,jsonb_build_array(v.id),'lookup'
 FROM brain.news_user_interactions n CROSS JOIN LATERAL (VALUES ('cluster_id','story',n.cluster_id),('briefing_id','briefing',n.briefing_id),
 ('briefing_item_id','delivered_item',n.briefing_item_id)) v(field,kind,id) WHERE v.id IS NOT NULL;
-- A place candidate on a draft has proposal-local identity. A selection does not
-- authorize materializing that place. Preserve both generations of the saved list.
CREATE TEMP VIEW draft_places AS
 SELECT p.proposal_id,p.user_email,p.ctid loc,v.path,c.ord,c.item
 FROM brain.proposed_events p CROSS JOIN LATERAL
 (VALUES ('evidence.place_candidates',p.evidence->'place_candidates'),
         ('evidence.place_intelligence.candidates',p.evidence#>'{place_intelligence,candidates}')) v(path,bag)
 CROSS JOIN LATERAL pg_temp.items(v.bag) WITH ORDINALITY c(item,ord);
INSERT INTO candidates SELECT DISTINCT 'draft_place',jsonb_build_array(proposal_id,item->>'provider_place_id'),user_email,
 pg_temp.addr('draft_place',user_email,jsonb_build_array('google_places',proposal_id),jsonb_build_array(item->>'provider_place_id')),'exact'
 FROM draft_places WHERE item->>'provider_place_id' IS NOT NULL;
INSERT INTO requests SELECT 'proposed_events',loc,path||'.provider_place_id',to_jsonb(ord),'draft_place',
 jsonb_build_array(proposal_id,item->>'provider_place_id'),'same_scope' FROM draft_places WHERE item->>'provider_place_id' IS NOT NULL
 UNION ALL SELECT 'proposed_events',loc,path||'.canonical_place_id',to_jsonb(ord),'place',
 jsonb_build_array(item->>'canonical_place_id'),'lookup' FROM draft_places WHERE item->>'canonical_place_id' IS NOT NULL;
INSERT INTO requests SELECT 'proposed_events',p.ctid,'evidence.event_update.'||v.field,'[]'::jsonb,v.kind,
 jsonb_build_array(p.evidence->'event_update'->>v.field),'lookup' FROM brain.proposed_events p CROSS JOIN (VALUES ('id','event'),('place_id','place')) v(field,kind)
 WHERE p.evidence->'event_update'->>v.field IS NOT NULL
 UNION ALL SELECT 'proposed_events',p.ctid,'evidence.llm_enrichment.recent_event_ids',to_jsonb(e.ord),'event',jsonb_build_array(e.item#>>'{}'),'lookup'
 FROM brain.proposed_events p CROSS JOIN LATERAL pg_temp.items(p.evidence#>'{llm_enrichment,recent_event_ids}') WITH ORDINALITY e(item,ord)
 UNION ALL SELECT 'proposed_events',p.ctid,'evidence.llm_enrichment.selected_place_candidate_id','[]'::jsonb,'draft_place',
 jsonb_build_array(p.proposal_id,p.evidence#>>'{llm_enrichment,selected_place_candidate_id}'),'same_scope' FROM brain.proposed_events p
 WHERE p.evidence#>>'{llm_enrichment,selected_place_candidate_id}' IS NOT NULL
 UNION ALL SELECT 'proposed_events',p.ctid,'evidence.llm_enrichment.ranked_place_candidate_ids',to_jsonb(e.ord),'draft_place',
 jsonb_build_array(p.proposal_id,e.item#>>'{}'),'same_scope' FROM brain.proposed_events p
 CROSS JOIN LATERAL pg_temp.items(p.evidence#>'{llm_enrichment,ranked_place_candidate_ids}') WITH ORDINALITY e(item,ord);

-- Secondary identifiers in the two generations of stored findings.
CREATE TEMP VIEW findings AS
 SELECT 'intelligence_knowledge_revisions' relation,ctid loc,'snapshot.' prefix,snapshot body FROM brain.intelligence_knowledge_revisions
 UNION ALL SELECT 'intelligence_proposals',ctid,'payload.',payload FROM brain.intelligence_proposals;
INSERT INTO requests SELECT f.relation,f.loc,f.prefix||v.field,to_jsonb(a.ord),'subject',jsonb_build_array(a.item#>>'{}'),
 CASE WHEN (a.item#>>'{}') LIKE 'new:%' THEN 'retained' ELSE 'lookup' END
 FROM findings f CROSS JOIN (VALUES ('related_subjects'),('subjects'),('confirmed_contacts'),('anchored_contacts')) v(field)
 CROSS JOIN LATERAL pg_temp.items(f.body->v.field) WITH ORDINALITY a(item,ord);
INSERT INTO requests SELECT f.relation,f.loc,f.prefix||'contact_changes.'||v.collection||'.'||v.field,to_jsonb(a.ord),
 'subject',jsonb_build_array(a.item->>v.field),CASE WHEN a.item->>v.field LIKE 'new:%' THEN 'retained' ELSE 'lookup' END
 FROM findings f CROSS JOIN (VALUES ('people','ref'),('relationships','from_ref'),('relationships','to_ref')) v(collection,field)
 CROSS JOIN LATERAL pg_temp.items(f.body->'contact_changes'->v.collection) WITH ORDINALITY a(item,ord)
 WHERE a.item->>v.field IS NOT NULL;
INSERT INTO requests SELECT 'intelligence_knowledge_revisions',r.ctid,'snapshot.'||v.field,'[]'::jsonb,v.kind,jsonb_build_array(r.snapshot->>v.field),'lookup'
 FROM brain.intelligence_knowledge_revisions r CROSS JOIN (VALUES ('knowledge_id','claim'),('existing_id','claim'),
 ('source_thread_id','thread'),('legacy_fact_id','legacy_fact'),('project_id','project')) v(field,kind)
 WHERE r.snapshot->>v.field IS NOT NULL;
INSERT INTO requests SELECT 'intelligence_sources',s.ctid,'payload.confirmed_contact_ids',to_jsonb(a.ord),'contact',jsonb_build_array(a.item#>>'{}'),'lookup'
 FROM brain.intelligence_sources s CROSS JOIN LATERAL pg_temp.items(s.payload->'confirmed_contact_ids') WITH ORDINALITY a(item,ord);
INSERT INTO requests SELECT 'intelligence_runs',r.ctid,'review_cursor','[]'::jsonb,'source_watermark',jsonb_build_array(r.review_cursor::text),'retained'
 FROM brain.intelligence_runs r;
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,v.field,'[]'::jsonb,'workflow_token',jsonb_build_array(v.token),'retained'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL (VALUES ('work_review_key',p.work_review_key),('payload.project_version',p.payload->>'project_version'),
 ('payload.target_updated_at',p.payload->>'target_updated_at')) v(field,token) WHERE v.token IS NOT NULL;
-- Citation metadata can also name the native entity. Pin its root using the cited revision's
-- owner even when the citing assertion is private and the original source is shared.
INSERT INTO candidates SELECT 'citation_root',jsonb_build_array(s.source_id::text,s.kind,s.entity_id),s.owner_email,
 pg_temp.addr('source_root',s.owner_email,'[]',jsonb_build_array(s.kind,s.entity_id)),'exact' FROM brain.intelligence_sources s;
INSERT INTO requests SELECT b.relation,b.loc,b.path||'.entity_id',to_jsonb(e.ord),'citation_root',
 jsonb_build_array(e.item->>'source_id',e.item->>'kind',e.item->>'entity_id'),'lookup'
 FROM evidence_bags b CROSS JOIN LATERAL pg_temp.items(b.bag) WITH ORDINALITY e(item,ord) WHERE e.item ? 'entity_id';

-- A workflow's hashes and compare-and-set tokens keep their source meaning.
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,'dedupe_key','[]'::jsonb,'workflow_token',jsonb_build_array(p.dedupe_key),'retained'
 FROM brain.intelligence_proposals p
 UNION ALL SELECT 'contact_enrichment_proposals',p.ctid,'dedupe_key','[]'::jsonb,'workflow_token',jsonb_build_array(p.dedupe_key),'retained'
 FROM brain.contact_enrichment_proposals p;
INSERT INTO requests SELECT 'intelligence_proposals',p.ctid,'contact_plan.resolved',to_jsonb(e.key),'contact',jsonb_build_array(e.value),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL jsonb_each_text(pg_temp.object_value(p.payload#>'{contact_plan,resolved}')) e
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'contact_plan.choices.candidates',jsonb_build_array(c.ord,e.ord),'contact',jsonb_build_array(e.item->>'contact_id'),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL pg_temp.items(p.payload#>'{contact_plan,choices}') WITH ORDINALITY c(item,ord)
 CROSS JOIN LATERAL pg_temp.items(c.item->'candidates') WITH ORDINALITY e(item,ord)
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'contact_plan.snapshot.birthdays',to_jsonb(id),'contact',jsonb_build_array(id),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL jsonb_object_keys(pg_temp.object_value(p.payload#>'{contact_plan,snapshot,birthdays}')) id
 UNION ALL SELECT 'intelligence_proposals',p.ctid,'contact_plan.snapshot.relationships.'||field,to_jsonb(e.ord),'contact',jsonb_build_array(e.item->>field),'lookup'
 FROM brain.intelligence_proposals p CROSS JOIN LATERAL pg_temp.items(p.payload#>'{contact_plan,snapshot,relationships}') WITH ORDINALITY e(item,ord)
 CROSS JOIN (VALUES ('from_contact_id'),('to_contact_id')) v(field) WHERE e.item->>field IS NOT NULL;
-- Original provider identities: components are separate even when opaque IDs contain punctuation.
INSERT INTO candidates SELECT 'provider_identity',jsonb_build_array(k.instance,i.external_id),k.owner_email,k.address,'exact'
 FROM brain.messaging_identities i JOIN keys k ON k.relation='messaging_identities' AND k.loc=i.ctid
 UNION ALL SELECT 'provider_conversation',jsonb_build_array(k.instance,c.external_id),k.owner_email,k.address,'exact'
 FROM brain.messaging_conversations c JOIN keys k ON k.relation='messaging_conversations' AND k.loc=c.ctid
 UNION ALL SELECT 'provider_authored_message',jsonb_build_array(k.instance,m.conversation_id,m.sender_identity_id,m.external_id),k.owner_email,k.address,'exact'
 FROM brain.messaging_messages m JOIN keys k ON k.relation='messaging_messages' AND k.loc=m.ctid;
INSERT INTO requests SELECT k.relation,k.loc,'provider_key','[]'::jsonb,c.kind,c.lookup,'same_scope'
 FROM candidates c JOIN keys k ON k.address=c.address AND k.relation IN ('messaging_identities','messaging_conversations','messaging_messages')
 WHERE c.kind IN ('provider_identity','provider_conversation','provider_authored_message');
ANALYZE candidates;
\echo stage register
INSERT INTO graph_identity_rehearsal.targets(address)
 SELECT a.address FROM (SELECT address FROM keys UNION SELECT address FROM candidates) a
 WHERE NOT EXISTS (SELECT FROM targets t WHERE t.address=a.address);
INSERT INTO graph_identity_rehearsal.legacy_map
 SELECT k.relation,k.row_key,k.owner_email,k.instance,k.policy,t.id FROM keys k JOIN targets t ON t.address=k.address;
CREATE INDEX ON keys(address);
ANALYZE graph_identity_rehearsal.targets;
ANALYZE graph_identity_rehearsal.legacy_map;
\echo stage resolve
CREATE TEMP TABLE lookup_groups AS SELECT kind,lookup,owner_email,count(DISTINCT address) n,min(t.id) id,min(policy) policy
 FROM candidates c JOIN targets t USING(address) GROUP BY kind,lookup,owner_email;
CREATE INDEX ON lookup_groups(kind,lookup,owner_email);
ANALYZE lookup_groups;
ANALYZE requests;
-- Separate exact owner and shared namespaces. A root or provider key requires exact scope.
-- Count both eligible namespaces before choosing. Never guess a candidate by sort order.
CREATE TEMP VIEW resolved_requests(relation,row_key,path,occurrence,requested_kind,lookup_key,outcome,candidate_count,target_id) AS
 SELECT k.relation,k.row_key,r.path,r.occurrence,r.kind,r.lookup,
 CASE WHEN r.handling IN ('retained','deferred') THEN r.handling WHEN n.total=0 THEN 'missing'
 WHEN n.total>1 THEN 'ambiguous' ELSE coalesce(private.policy,shared.policy) END,
 n.total,CASE WHEN n.total=1 THEN coalesce(private.id,shared.id) END
 FROM requests r JOIN keys k ON (k.relation,k.loc)=(r.relation,r.loc)
 LEFT JOIN lookup_groups private ON r.handling IN ('lookup','same_scope') AND private.kind=r.kind AND private.lookup=r.lookup AND private.owner_email=k.owner_email
 LEFT JOIN lookup_groups shared ON r.handling IN ('lookup','same_scope') AND shared.kind=r.kind AND shared.lookup=r.lookup AND shared.owner_email IS NULL
 AND (r.handling='lookup' OR k.owner_email IS NULL)
 CROSS JOIN LATERAL (SELECT coalesce(private.n,0)+coalesce(shared.n,0) total) n;
INSERT INTO graph_identity_rehearsal.reference_map SELECT * FROM resolved_requests;
-- @synthetic_checks
\echo stage foreign_keys
DO $fk$
DECLARE f record; inserted bigint; expected bigint;
BEGIN
 FOR f IN SELECT c.conname,p.relation child,q.relation parent,
        string_agg(format('a.%I=b.%I',ca.attname,pa.attname),' AND ' ORDER BY u.ord) eq,
        string_agg(format('a.%I IS NOT NULL',ca.attname),' AND ' ORDER BY u.ord) populated,
        string_agg(format('a.%I::text',ca.attname),',' ORDER BY u.ord) parts
   FROM pg_constraint c JOIN profiles p ON c.conrelid=to_regclass(format('brain.%I',p.relation))
   JOIN profiles q ON c.confrelid=to_regclass(format('brain.%I',q.relation))
   CROSS JOIN LATERAL unnest(c.conkey,c.confkey) WITH ORDINALITY u(child,parent,ord)
   JOIN pg_attribute ca ON ca.attrelid=c.conrelid AND ca.attnum=u.child
   JOIN pg_attribute pa ON pa.attrelid=c.confrelid AND pa.attnum=u.parent
   WHERE c.contype='f' AND (p.manifest OR q.manifest) GROUP BY c.oid,c.conname,p.relation,q.relation
 LOOP
   EXECUTE format('INSERT INTO graph_identity_rehearsal.reference_map
     SELECT k.relation,k.row_key,%L,''[]'',%L,jsonb_build_array(%s),
       CASE WHEN m.target_id IS NULL THEN ''missing'' ELSE ''exact'' END,(m.target_id IS NOT NULL)::int,m.target_id
     FROM brain.%I a JOIN keys k ON k.relation=%L AND k.loc=a.ctid
     LEFT JOIN brain.%I b ON %s LEFT JOIN keys pk ON pk.relation=%L AND pk.loc=b.ctid
     LEFT JOIN legacy_map m ON m.relation=pk.relation AND m.row_key=pk.row_key WHERE %s',
     'fk.'||f.conname,f.parent,f.parts,f.child,f.child,f.parent,f.eq,f.parent,f.populated);
   GET DIAGNOSTICS inserted = ROW_COUNT;
   EXECUTE format('SELECT count(*) FROM brain.%I a WHERE %s',f.child,f.populated) INTO expected;
   IF inserted<>expected THEN RAISE EXCEPTION 'Incomplete foreign key enumeration'; END IF;
 END LOOP;
END $fk$;
\echo stage verify
ANALYZE graph_identity_rehearsal.reference_map;
INSERT INTO graph_identity_rehearsal.ambiguous_candidates
 SELECT DISTINCT r.relation,r.row_key,r.path,r.occurrence,t.id FROM reference_map r
 JOIN legacy_map m USING(relation,row_key) JOIN requests q ON q.relation=r.relation AND q.path=r.path AND q.occurrence=r.occurrence
 JOIN keys k ON k.relation=q.relation AND k.loc=q.loc AND k.row_key=r.row_key
 JOIN candidates c ON c.kind=r.requested_kind AND c.lookup=r.lookup_key
 AND (c.owner_email IS NOT DISTINCT FROM m.owner_email OR (q.handling='lookup' AND c.owner_email IS NULL))
 JOIN targets t ON t.address=c.address WHERE r.outcome='ambiguous';
CREATE TEMP VIEW owner_differences AS
 SELECT relation,owner_email,instance,count(*) FROM keys GROUP BY 1,2,3
 EXCEPT SELECT relation,owner_email,instance,count(*) FROM legacy_map GROUP BY 1,2,3;
DO $verify$
BEGIN
 IF EXISTS (SELECT FROM reference_map r WHERE r.outcome='ambiguous' AND r.candidate_count<>(SELECT count(*) FROM ambiguous_candidates a
             WHERE (a.relation,a.row_key,a.path,a.occurrence)=(r.relation,r.row_key,r.path,r.occurrence)))
 OR EXISTS (SELECT FROM owner_differences) OR (SELECT count(*) FROM keys)<>(SELECT count(*) FROM legacy_map)
 OR (SELECT count(*) FROM requests)<>(SELECT count(*) FROM reference_map WHERE path NOT LIKE 'fk.%')
 OR EXISTS (SELECT FROM reference_map WHERE path LIKE 'fk.%' AND outcome<>'exact')
 OR EXISTS (SELECT FROM reference_map r JOIN legacy_map m USING(relation,row_key)
            WHERE r.path='provider_key' AND (r.target_id IS DISTINCT FROM m.target_id OR r.outcome<>'exact'))
 OR EXISTS (SELECT FROM reference_map r JOIN legacy_map m USING(relation,row_key) JOIN targets t ON t.id=r.target_id
            WHERE r.path NOT LIKE 'fk.%' AND t.address->>1 IS NOT NULL AND t.address->>1 IS DISTINCT FROM m.owner_email)
 THEN RAISE EXCEPTION 'Identity mapping invariant failed'; END IF;
END $verify$;
-- @repeat_check
-- @counts
COMMIT;
