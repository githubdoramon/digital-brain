\echo stage prepare
INSERT INTO graph_baseline VALUES(true,transaction_timestamp()) ON CONFLICT DO NOTHING;
CREATE TEMP TABLE km ON COMMIT DROP AS
 SELECT l.relation,l.row_key,l.target_id,l.owner_email,t.address->>0 AS mapped_kind
 FROM graph_identity_rehearsal.legacy_map l JOIN graph_identity_rehearsal.targets t ON t.id=l.target_id
 WHERE l.relation IN (-- @manifest
 );
CREATE UNIQUE INDEX ON km(relation,row_key);
CREATE INDEX ON km(target_id);
ANALYZE km;
CREATE TEMP TABLE refs ON COMMIT DROP AS
 SELECT r.relation,r.row_key,r.path,r.occurrence,r.lookup_key,r.requested_kind,r.cutover_outcome outcome,r.cutover_target_id dst,k.target_id src
 FROM graph_identity_rehearsal.cutover_reference_map r JOIN km k USING(relation,row_key);
CREATE INDEX ON refs(relation,path);
CREATE INDEX ON refs(relation,row_key,requested_kind);
ANALYZE refs;
-- Check the reviewed copy before overwriting a previous successful projection.
DO $$ BEGIN
 IF (SELECT count(*) FROM refs WHERE outcome='assigned_by_owner')<>(SELECT count(*) FROM graph_identity_rehearsal.reviewed_task_assignees)
 OR (SELECT count(*) FROM refs WHERE outcome='omit_missing_link')<>(SELECT count(*) FROM graph_identity_rehearsal.reviewed_missing_links)
 THEN RAISE EXCEPTION 'Stale reviewed inputs'; END IF;
END $$;
CREATE FUNCTION pg_temp.key_id(tab text,key jsonb) RETURNS bigint LANGUAGE sql STABLE AS $$
 SELECT target_id FROM pg_temp.km WHERE relation=tab AND row_key=key
$$;
CREATE FUNCTION pg_temp.scalar_id(tab text,id text) RETURNS bigint LANGUAGE sql STABLE AS $$
 SELECT pg_temp.key_id(tab,jsonb_build_array(id))
$$;
-- Materialize active graph addresses, never all retained native/worker handles.
CREATE TEMP TABLE active_targets ON COMMIT DROP AS SELECT target_id AS id FROM km UNION SELECT dst FROM refs WHERE dst IS NOT NULL;
INSERT INTO graph_scopes(owner_email) VALUES(NULL) ON CONFLICT DO NOTHING;
INSERT INTO graph_scopes(owner_email)
 SELECT DISTINCT t.address->>1 FROM active_targets a JOIN graph_identity_rehearsal.targets t USING(id)
 ON CONFLICT DO NOTHING;
INSERT INTO graph_nodes(node_id,kind,scope_id)
 SELECT t.id,CASE WHEN t.address->>0 IN ('claim','attachment','relationship_episode') THEN 'assertion' ELSE t.address->>0 END,s.scope_id
 FROM active_targets a JOIN graph_identity_rehearsal.targets t USING(id)
 JOIN graph_scopes s ON s.owner_email IS NOT DISTINCT FROM (t.address->>1)
 WHERE t.address->>0 NOT IN ('native_record','claim_participant');
CREATE TEMP TABLE domain_rows(relation text, row_key jsonb, qualifiers jsonb,PRIMARY KEY(relation,row_key));
-- Build the same full primary-key tuples as the identity pass. Preserve role, origin,
-- timestamps, confidence and attachment metadata exactly inside the database.
DO $$ DECLARE tab text; key_cols text; BEGIN
 FOREACH tab IN ARRAY ARRAY['contact_relationships','contact_group_members','contact_places','event_contacts',
   'document_contacts','todo_contacts','todo_events','todo_places','project_record_links','event_photos',
   'event_photo_contacts','messaging_memberships','messaging_identity_links'] LOOP
  SELECT string_agg(format('r.%I::text',a.attname),',' ORDER BY u.ord) INTO STRICT key_cols
  FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY u(num,ord)
  JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=u.num
  WHERE c.contype='p' AND c.conrelid=to_regclass(format('brain.%I',tab));
  EXECUTE format('INSERT INTO domain_rows SELECT %L,jsonb_build_array(%s),to_jsonb(r) FROM brain.%I r',tab,key_cols,tab);
 END LOOP;
END $$;
ANALYZE domain_rows;
CREATE TEMP TABLE binary_rows (
 id bigint UNIQUE, generated_key jsonb UNIQUE, predicate text NOT NULL, sub bigint NOT NULL, obj bigint NOT NULL,
 authority bigint, qualifiers jsonb NOT NULL, start_at timestamptz NOT NULL, end_at timestamptz,
 occurrence_at timestamptz, status text NOT NULL DEFAULT 'accepted'
);
-- The scoped review of an assignment changes only the assertion's authority.
-- The task's node keeps its catalog audience.
INSERT INTO binary_rows(generated_key,predicate,sub,obj,authority,qualifiers,start_at,occurrence_at)
 SELECT jsonb_build_array(r.relation,r.row_key,r.path,r.dst),v.predicate,r.src,r.dst,
 CASE WHEN v.predicate IN ('ASSIGNED_TO','IN_PROJECT') THEN coalesce(private.scope_id,src.scope_id) ELSE src.scope_id END,
 jsonb_build_object('origin',CASE WHEN r.outcome='assigned_by_owner' THEN 'owner_review' ELSE 'legacy_current' END,
                    'earlier_coverage','unknown'),coalesce(e.start_date,b.observed_at),e.start_date
 FROM refs r JOIN (VALUES ('todos','principal','ASSIGNED_TO'),('todos','identity','ASSIGNED_TO'),('todos','contact','ASSIGNED_TO'),
 ('todos','intelligence_projects','IN_PROJECT'),('events','places','AT_PLACE'),('messaging_identities','contacts','RESOLVES_TO'))
 v(tab,target,predicate) ON r.relation=v.tab AND r.requested_kind=v.target
 JOIN graph_nodes src ON src.node_id=r.src JOIN graph_nodes dst ON dst.node_id=r.dst
 LEFT JOIN graph_scopes private ON private.scope_id=dst.scope_id AND private.owner_email IS NOT NULL
 CROSS JOIN graph_baseline b LEFT JOIN brain.events e ON v.predicate='AT_PLACE' AND jsonb_build_array(e.id)=r.row_key
 WHERE (r.path='assignee' OR r.path LIKE 'fk.%');
-- One authoritative identity per record link, including the composite attachment behind a photo tag.
INSERT INTO binary_rows(id,predicate,sub,obj,qualifiers,start_at)
 SELECT k.target_id,v.pred,l.dst,r.dst,d.qualifiers,b.observed_at
 FROM domain_rows d JOIN km k USING(relation,row_key)
 JOIN (VALUES ('contact_group_members','contacts','contact_groups','MEMBER_OF_GROUP'),
 ('contact_places','contacts','places','ASSOCIATED_PLACE'),('event_contacts','events','contacts','EVENT_CONTACT'),
 ('document_contacts','documents','contacts','DOCUMENT_CONTACT'),('todo_contacts','todos','contacts','TASK_CONTACT'),
 ('todo_events','todos','events','TASK_EVENT'),('todo_places','todos','places','TASK_PLACE'),
 ('project_record_links','events','intelligence_projects','IN_PROJECT'),
 ('project_record_links','documents','intelligence_projects','IN_PROJECT'),
 ('project_record_links','conversation_threads','intelligence_projects','IN_PROJECT'),
 ('project_record_links','messaging_conversations','intelligence_projects','IN_PROJECT'),
 ('event_photos','events','immich_asset','ATTACHED_ASSET'),('event_photo_contacts','event_photos','contacts','PICTURES'),
 ('messaging_memberships','messaging_identities','messaging_conversations','OBSERVED_PARTICIPATION'))
 v(tab,ltype,rtype,pred) ON v.tab=d.relation
 JOIN refs l ON (l.relation,l.row_key,l.requested_kind)=(d.relation,d.row_key,v.ltype) AND l.path LIKE 'fk.%'
 JOIN refs r ON (r.relation,r.row_key,r.requested_kind)=(d.relation,d.row_key,v.rtype) AND (r.path LIKE 'fk.%' OR r.path='immich_asset_id')
 CROSS JOIN graph_baseline b;
INSERT INTO binary_rows(id,predicate,sub,obj,qualifiers,start_at)
 SELECT pg_temp.scalar_id('contact_relationships',c.relationship_id),r.predicate,r.subject_id,r.object_id,
 d.qualifiers||jsonb_build_object('subject_role',r.subject_role,'object_role',r.object_role),b.observed_at
 FROM brain.contact_relationships c CROSS JOIN LATERAL graph_contact_orientation(
    pg_temp.scalar_id('contacts',c.from_contact_id),pg_temp.scalar_id('contacts',c.to_contact_id),
    c.relationship_type,c.reciprocal_type) r
 JOIN domain_rows d ON d.relation='contact_relationships' AND d.row_key=jsonb_build_array(c.relationship_id)
 CROSS JOIN graph_baseline b;
-- Replay positive relink records only until the next known change or baseline.
-- The old contact field is evidence about the transition, never a guessed start.
WITH changes AS (
 SELECT l.*,lead(changed_at,1,b.observed_at) OVER(PARTITION BY identity_id ORDER BY changed_at,link_id) until_at
 FROM brain.messaging_identity_links l CROSS JOIN graph_baseline b
)
INSERT INTO binary_rows(id,predicate,sub,obj,qualifiers,start_at,end_at)
 SELECT pg_temp.scalar_id('messaging_identity_links',l.link_id::text),'RESOLVES_TO',pg_temp.scalar_id('messaging_identities',l.identity_id),
 r.dst,to_jsonb(l)-'until_at',l.changed_at,l.until_at
 FROM changes l JOIN refs r ON r.relation='messaging_identity_links' AND r.row_key=jsonb_build_array(l.link_id::text)
 AND r.path='new_contact_id' AND r.dst IS NOT NULL WHERE l.changed_at<l.until_at;
INSERT INTO graph_generated_ids(address) SELECT generated_key FROM binary_rows b
 WHERE generated_key IS NOT NULL AND NOT EXISTS(SELECT FROM graph_generated_ids i WHERE i.address=b.generated_key);
UPDATE binary_rows b SET id=i.id FROM graph_generated_ids i WHERE i.address=b.generated_key;
INSERT INTO graph_nodes(node_id,kind,scope_id) SELECT id,'assertion',authority FROM binary_rows WHERE generated_key IS NOT NULL;
-- An unresolvable relink is retained by the local ledger; its handle cannot appear as a live assertion.
UPDATE graph_nodes n SET kind='archival_transition',current_eligible=false FROM km k WHERE k.target_id=n.node_id AND k.relation='messaging_identity_links'
 AND NOT EXISTS (SELECT FROM binary_rows b WHERE b.id=n.node_id);
\echo stage assertions
CREATE TEMP TABLE predicate_spec(predicate text,shape text,inverse_name text,is_symmetric boolean,subjects text[],objects text[]);
INSERT INTO predicate_spec VALUES
 ('ASSIGNED_TO','binary','ASSIGNEE_OF',false,'{task}','{principal,contact,identity}'),
 ('AT_PLACE','binary','VENUE_FOR',false,'{event}','{place}'),
 ('IN_PROJECT','binary','HAS_MEMBER',false,'{task,event,document,thread,conversation}','{project}'),
 ('WORKS_ON','binary','HAS_CONTRIBUTOR',false,'{contact,principal,identity}','{project}'),
 ('USES','binary','USED_BY',false,'{project}','{concept}'),
 ('MEMBER_OF_GROUP','binary','HAS_MEMBER',false,'{contact}','{contact_group}'),
 ('ASSOCIATED_PLACE','binary','ASSOCIATED_CONTACT',false,'{contact}','{place}'),
 ('EVENT_CONTACT','binary','CONTACT_FOR_EVENT',false,'{event}','{contact}'),
 ('DOCUMENT_CONTACT','binary','CONTACT_FOR_DOCUMENT',false,'{document}','{contact}'),
 ('TASK_CONTACT','binary','CONTACT_FOR_TASK',false,'{task}','{contact}'),
 ('TASK_EVENT','binary','RELATED_TASK',false,'{task}','{event}'),
 ('TASK_PLACE','binary','RELATED_TASK',false,'{task}','{place}'),
 ('RESOLVES_TO','binary','IDENTIFIED_AS',false,'{identity}','{contact}'),
 ('ATTACHED_ASSET','binary','ATTACHED_TO',false,'{event}','{asset}'),
 ('PICTURES','binary','PICTURED_IN',false,'{assertion}','{contact}'),
 ('OBSERVED_PARTICIPATION','binary','OBSERVED_PARTICIPANT',false,'{identity}','{conversation}'),
 ('LEGACY_CLAIM','claim','',false,'{}','{}'),
 ('AUTHORED_BY','structural','AUTHORED',false,'{message}','{identity}'),
 ('IN_CONVERSATION','structural','HAS_MESSAGE',false,'{message}','{conversation}'),
 ('IN_THREAD','structural','HAS_CHAT_MESSAGE',false,'{chat_message}','{thread}'),
 ('REPLY_TO','structural','HAS_REPLY',false,'{message}','{message}'),
 ('REVISION_OF','structural','HAS_REVISION',false,'{message_revision}','{message}'),
 ('SOURCE_ROOT','structural','HAS_SNAPSHOT',false,'{source_revision}','{source_root}'),
 ('SOURCE_RECORD','structural','HAS_SOURCE',false,'{source_revision}','{message,event,document,contact,chat_message,assertion,contact_proposal,hard_rule}'),
 ('GROUP_OWNER','structural','OWNS_GROUP',false,'{contact_group}','{contact}'),
 ('ACTION_ON','structural','HAS_ACTION',false,'{task_action}','{task}'),
 ('STORY_MENTION','structural','HAS_MENTION',false,'{publisher_item}','{story}'),
 ('DELIVERED_IN','structural','DELIVERED_ITEM',false,'{delivered_item}','{briefing}'),
 ('DELIVERED_STORY','structural','STORY_DELIVERY',false,'{delivered_item}','{story}'),
 ('ABOUT_SUBJECT','structural','SUBJECT_OF',false,'{assertion}','{principal,general,concept,archival_subject,project,event,place,document,identity,contact}'),
 ('CITES','structural','CITED_BY',false,'{assertion,project,intelligence_proposal,task_action}','{source_revision}');
INSERT INTO predicate_spec SELECT p,'binary',i,s,'{contact}','{contact}' FROM (VALUES
 ('PARENT_OF','CHILD_OF',false),('GRANDPARENT_OF','GRANDCHILD_OF',false),('SPOUSE_OF','SPOUSE_OF',true),
 ('COUSIN_OF','COUSIN_OF',true),('SIBLING_OF','SIBLING_OF',true),('COWORKER_OF','COWORKER_OF',true),
 ('AUNT_OR_UNCLE_OF','NIECE_OR_NEPHEW_OF',false),('PARENT_IN_LAW_OF','CHILD_IN_LAW_OF',false),
 ('STEPPARENT_OF','STEPCHILD_OF',false),('SIBLING_IN_LAW_OF','SIBLING_IN_LAW_OF',true),('PARTNER_OF','PARTNER_OF',true),
 ('CONTACT_RELATION','INVERSE_CONTACT_RELATION',false)) c(p,i,s);
INSERT INTO graph_predicates SELECT predicate,shape,inverse_name,is_symmetric FROM predicate_spec;
INSERT INTO graph_endpoint_types SELECT predicate,s,o FROM predicate_spec CROSS JOIN LATERAL unnest(subjects) s CROSS JOIN LATERAL unnest(objects) o;
INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape)
 SELECT b.id,n.scope_id,b.predicate,'binary' FROM binary_rows b JOIN graph_nodes n ON n.node_id=b.id;
INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,
 status,recorded_at,valid_during,occurrence_at,qualifiers)
 SELECT b.id,a.scope_id,1,b.predicate,'binary',b.sub,s.kind,b.obj,o.kind,b.status,base.observed_at,
 tstzrange(b.start_at,b.end_at,'[)'),b.occurrence_at,b.qualifiers
 FROM binary_rows b JOIN graph_assertions a ON a.assertion_id=b.id JOIN graph_nodes s ON s.node_id=b.sub JOIN graph_nodes o ON o.node_id=b.obj CROSS JOIN graph_baseline base;
-- Legacy snapshots include both previous heads and newly learned historical statements.
-- Preserve their original capture time without claiming a continuous known-at interval.
CREATE TEMP TABLE claim_data ON COMMIT DROP AS
 SELECT k.target_id id,r.revision_id::text source_key,true archive,r.learned_at captured,r.snapshot data,
        'intelligence_knowledge_revisions'::text relation,jsonb_build_array(r.revision_id::text) row_key
 FROM brain.intelligence_knowledge_revisions r JOIN km k ON k.relation='intelligence_knowledge' AND k.row_key=jsonb_build_array(r.knowledge_id)
 UNION ALL SELECT m.target_id,k.knowledge_id,false,b.observed_at,to_jsonb(k)-'embedding'-'search_text','intelligence_knowledge',m.row_key
 FROM brain.intelligence_knowledge k JOIN km m ON m.relation='intelligence_knowledge' AND m.row_key=jsonb_build_array(k.knowledge_id) CROSS JOIN graph_baseline b
 UNION ALL SELECT m.target_id,f.fact_id,false,b.observed_at,to_jsonb(f)||jsonb_build_object('statement',f.content,'status','current'),'user_facts',m.row_key
 FROM brain.user_facts f JOIN km m ON m.relation='user_facts' AND m.row_key=jsonb_build_array(f.fact_id)
 CROSS JOIN graph_baseline b WHERE f.fact_mode='soft' AND NOT EXISTS(SELECT FROM km k WHERE k.relation='intelligence_knowledge' AND k.target_id=m.target_id);
CREATE TEMP TABLE claims ON COMMIT DROP AS SELECT c.*,row_number() OVER(PARTITION BY id ORDER BY archive DESC,captured,row_key)::integer version FROM claim_data c;
CREATE UNIQUE INDEX ON claims(relation,row_key);
INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) SELECT c.id,n.scope_id,'LEGACY_CLAIM','claim'
 FROM claims c JOIN graph_nodes n ON n.node_id=c.id WHERE NOT c.archive;
INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,status,recorded_at,archived_snapshot,valid_during,qualifiers)
 SELECT c.id,a.scope_id,c.version,'LEGACY_CLAIM','claim',r.dst,n.kind,CASE WHEN c.data->>'deleted_at' IS NOT NULL THEN 'withdrawn'
 WHEN (c.data->>'valid_from' IS NOT NULL AND bounds.lo IS NULL)
 OR (c.data->>'valid_until' IS NOT NULL AND bounds.hi IS NULL) OR bounds.hi<=bounds.lo THEN 'uncertain'
 WHEN c.data->>'status'='current' THEN 'accepted' WHEN c.data->>'status' IN ('conflicted','historical') THEN c.data->>'status' ELSE 'uncertain' END,
 c.captured,c.archive,CASE WHEN (bounds.lo IS NOT NULL OR bounds.hi IS NOT NULL) AND
 (bounds.lo IS NULL OR bounds.hi IS NULL OR bounds.lo<bounds.hi) THEN tstzrange(bounds.lo,bounds.hi,'[)') END,
 c.data-'embedding'-'search_text'-'evidence'
 FROM claims c JOIN graph_assertions a ON a.assertion_id=c.id LEFT JOIN refs r ON (r.relation,r.row_key)=(c.relation,c.row_key) AND r.path=CASE WHEN c.archive THEN 'snapshot.subject_ref' ELSE 'subject_ref' END
 LEFT JOIN graph_nodes n ON n.node_id=r.dst CROSS JOIN LATERAL (SELECT
 CASE WHEN pg_input_is_valid(c.data->>'valid_from','timestamptz') THEN (c.data->>'valid_from')::timestamptz END lo,
 CASE WHEN pg_input_is_valid(c.data->>'valid_until','timestamptz') THEN (c.data->>'valid_until')::timestamptz END hi) bounds;
INSERT INTO graph_participants SELECT assertion_id,version,'primary',subject_id FROM graph_assertion_versions WHERE shape='claim' AND subject_id IS NOT NULL;
INSERT INTO graph_participants
 SELECT c.id,c.version,'about',r.dst FROM claims c JOIN brain.knowledge_subjects s ON c.relation='intelligence_knowledge' AND c.row_key=jsonb_build_array(s.knowledge_id)
 JOIN refs r ON r.relation='knowledge_subjects' AND r.row_key=jsonb_build_array(s.knowledge_id,s.subject_ref) AND r.path='subject_ref'
 WHERE s.subject_ref IS DISTINCT FROM c.data->>'subject_ref' AND r.dst IS NOT NULL
 UNION SELECT c.id,c.version,'about',r.dst FROM claims c JOIN refs r USING(relation,row_key)
 WHERE c.archive AND r.path IN ('snapshot.related_subjects','snapshot.subjects') AND r.dst IS NOT NULL AND r.lookup_key IS DISTINCT FROM jsonb_build_array(c.data->>'subject_ref');
INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage)
 SELECT c.id,c.version,r.occurrence::bigint,r.dst,c.data->'evidence'->(r.occurrence::int-1)
 FROM claims c JOIN refs r USING(relation,row_key) WHERE r.path IN ('evidence.source_id','snapshot.evidence.source_id') AND r.dst IS NOT NULL;
\echo stage structure
CREATE TEMP TABLE structural_rules(tab text,target text,pred text,field text);
INSERT INTO structural_rules VALUES
 ('messaging_messages','messaging_identities','AUTHORED_BY',NULL),('messaging_messages','messaging_conversations','IN_CONVERSATION',NULL),
 ('messaging_messages','provider_message','REPLY_TO','reply_id'),('conversation_messages','conversation_threads','IN_THREAD',NULL),
 ('messaging_revisions','messaging_messages','REVISION_OF',NULL),('intelligence_sources','source_root','SOURCE_ROOT','original_root'),
 ('contact_groups','contacts','GROUP_OWNER',NULL),('intelligence_task_evidence','todos','ACTION_ON',NULL),
 ('news_story_mentions','news_story_clusters','STORY_MENTION',NULL),('daily_briefing_news_items','briefing','DELIVERED_IN','briefing_id'),
 ('daily_briefing_news_items','story','DELIVERED_STORY','cluster_id');
INSERT INTO graph_structure
 SELECT r.src,rules.pred,r.src,s.kind,r.dst,o.kind FROM structural_rules rules JOIN refs r ON (r.relation,r.requested_kind)=(rules.tab,rules.target)
 AND (r.path=rules.field OR (rules.field IS NULL AND r.path LIKE 'fk.%')) JOIN graph_nodes s ON s.node_id=r.src JOIN graph_nodes o ON o.node_id=r.dst;
INSERT INTO graph_structure
 SELECT r.src,'SOURCE_RECORD',r.src,s.kind,r.dst,o.kind FROM refs r JOIN graph_nodes s ON s.node_id=r.src JOIN graph_nodes o ON o.node_id=r.dst
 WHERE r.relation='intelligence_sources' AND r.path='native_backing';
\echo stage grants
INSERT INTO graph_read_grants SELECT node_id,scope_id FROM graph_nodes;
-- Eligibility is a snapshot for this offline rehearsal. No live reader is switched.
UPDATE graph_nodes n SET current_eligible=false WHERE n.node_id IN (
 SELECT k.target_id FROM km k JOIN brain.messaging_conversations c ON k.relation='messaging_conversations' AND k.row_key=jsonb_build_array(c.conversation_id)
 JOIN brain.messaging_accounts a USING(account_id) LEFT JOIN brain.messaging_sources ms ON ms.account_id=c.account_id AND ms.archive_chat=c.external_id
 WHERE c.analysis_excluded OR (c.kind='channel' AND a.provider<>'teams')
 OR (a.provider='teams' AND (ms.selected IS DISTINCT FROM true OR ms.available IS DISTINCT FROM true))
 UNION SELECT k.target_id FROM km k JOIN brain.messaging_messages m ON k.relation='messaging_messages' AND k.row_key=jsonb_build_array(m.message_id) WHERE m.deleted
 UNION SELECT k.target_id FROM km k JOIN brain.conversation_messages m ON k.relation='conversation_messages' AND k.row_key=jsonb_build_array(m.message_id::text) WHERE m.role<>'user'
 UNION SELECT k.target_id FROM km k JOIN brain.documents d ON k.relation='documents' AND k.row_key=jsonb_build_array(d.document_id) WHERE d.raw_metadata->>'evidence_origin'='app_generated'
 UNION SELECT r.src FROM refs r WHERE r.relation='intelligence_sources' AND r.path='native_backing' AND r.outcome IN ('missing','omit_missing_link')
 UNION SELECT src FROM refs WHERE relation='intelligence_sources' AND path LIKE 'payload.%' AND outcome IN ('missing','omit_missing_link')
 UNION SELECT src FROM refs WHERE relation IN ('intelligence_task_evidence','intelligence_proposals')
 AND path LIKE '%.source_id' AND dst IS NULL
 UNION SELECT c.id FROM claims c JOIN refs r USING(relation,row_key) WHERE NOT c.archive AND r.outcome IN ('missing','omit_missing_link','ambiguous','deferred')
 UNION SELECT c.id FROM claims c WHERE NOT c.archive AND NOT EXISTS (SELECT FROM graph_citations t WHERE t.assertion_id=c.id AND t.version=c.version)
 UNION SELECT k.target_id FROM km k JOIN brain.intelligence_sources s ON k.relation='intelligence_sources' AND k.row_key=jsonb_build_array(s.source_id::text)
 WHERE s.payload->>'deleted'='true' OR s.payload->>'excluded'='true' OR s.payload->>'evidence_origin'='app_generated'
 UNION SELECT k.target_id FROM km k JOIN (
  SELECT source_id,row_number() OVER(PARTITION BY owner_email,kind,entity_id ORDER BY source_id DESC) pos FROM brain.intelligence_sources
 ) ranks ON k.relation='intelligence_sources' AND k.row_key=jsonb_build_array(ranks.source_id::text) WHERE pos>1
 UNION SELECT pg_temp.scalar_id('messaging_messages',candidate) FROM graph_identity_rehearsal.whatsapp_edit_candidates p
 CROSS JOIN LATERAL (VALUES(p.original_id),(p.edited_id)) u(candidate)
);
