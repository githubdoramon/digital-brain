SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

CREATE TABLE graph_installation_owner (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    owner_email text NOT NULL CHECK (owner_email <> '')
);
INSERT INTO graph_installation_owner(owner_email)
VALUES (nullif(current_setting('brain.legacy_record_owner',true),''));

CREATE FUNCTION graph_personal_owner() RETURNS text
LANGUAGE sql STABLE SET search_path=brain_graph,pg_catalog AS $$
 SELECT coalesce(nullif(current_setting('brain.request_owner',true),''),
                 nullif(current_setting('brain.graph_viewer',true),''),
                 (SELECT owner_email FROM graph_installation_owner))
$$;
CREATE FUNCTION graph_session_owner() RETURNS text
LANGUAGE sql STABLE AS $$
 SELECT coalesce(nullif(current_setting('brain.request_owner',true),''),
                 nullif(current_setting('brain.graph_viewer',true),''))
$$;

-- Preserve native IDs and graph references. Where the graph already records an
-- explicit owner, use it for the native payload as well.
DO $$
DECLARE item record;
BEGIN
 FOR item IN SELECT * FROM (VALUES
   ('contacts','contact_id'),('contact_groups','group_id'),('places','place_id'),
   ('events','id'),('documents','document_id'),('todos','todo_id'),('news_topics','topic_id'),
   ('news_story_clusters','cluster_id'),('news_story_mentions','mention_id')
 ) AS t(relation,key) LOOP
   EXECUTE format('ALTER TABLE brain.%I ADD COLUMN owner_email text',item.relation);
   EXECUTE format('UPDATE brain.%I r SET owner_email=s.owner_email
     FROM graph_node_origins o JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
     WHERE o.relation=%L AND o.row_key=jsonb_build_array(r.%I::text) AND s.owner_email IS NOT NULL',
     item.relation,item.relation,item.key);
 END LOOP;
 UPDATE todos SET owner_email=analysis_owner WHERE owner_email IS NULL AND analysis_owner IS NOT NULL;
 UPDATE contact_groups g SET owner_email=c.owner_email FROM contacts c
   WHERE g.owner_email IS NULL AND c.contact_id=g.owner_contact_id AND c.owner_email IS NOT NULL;
 UPDATE news_story_mentions m SET owner_email=c.owner_email FROM news_story_clusters c
   WHERE m.owner_email IS NULL AND c.cluster_id=m.cluster_id AND c.owner_email IS NOT NULL;
 FOR item IN SELECT unnest(ARRAY['contacts','contact_groups','places','events','documents','todos',
   'news_topics','news_story_clusters','news_story_mentions']) AS relation LOOP
   EXECUTE format('UPDATE brain.%I SET owner_email=(SELECT owner_email FROM graph_installation_owner)
     WHERE owner_email IS NULL',item.relation);
   EXECUTE format('ALTER TABLE brain.%I ALTER COLUMN owner_email SET NOT NULL,
     ALTER COLUMN owner_email SET DEFAULT brain_graph.graph_personal_owner()',item.relation);
 END LOOP;
END $$;

ALTER TABLE action_logs ADD COLUMN owner_email text;
UPDATE action_logs SET owner_email=graph_personal_owner();
ALTER TABLE action_logs ALTER COLUMN owner_email SET NOT NULL,
 ALTER COLUMN owner_email SET DEFAULT brain_graph.graph_personal_owner();

ALTER TABLE google_place_lookup_cache ADD COLUMN owner_email text NOT NULL DEFAULT brain_graph.graph_personal_owner(),
 DROP CONSTRAINT google_place_lookup_cache_pkey, ADD PRIMARY KEY(owner_email,provider_place_id);
ALTER TABLE google_place_search_cache ADD COLUMN owner_email text NOT NULL DEFAULT brain_graph.graph_personal_owner();
ALTER TABLE google_place_canonical_links ADD COLUMN owner_email text;
UPDATE google_place_canonical_links l SET owner_email=p.owner_email FROM places p WHERE p.place_id=l.place_id;
ALTER TABLE google_place_canonical_links ALTER COLUMN owner_email SET NOT NULL,
 ALTER COLUMN owner_email SET DEFAULT brain_graph.graph_personal_owner(),
 DROP CONSTRAINT google_place_canonical_links_pkey, ADD PRIMARY KEY(owner_email,provider,provider_place_id);
ALTER TABLE places ADD UNIQUE(owner_email,place_id);
ALTER TABLE google_place_canonical_links ADD FOREIGN KEY(owner_email,place_id)
 REFERENCES places(owner_email,place_id) ON DELETE CASCADE;

UPDATE intelligence_sources s SET owner_email=e.owner_email
FROM events e WHERE s.owner_email IS NULL AND s.kind='event' AND s.entity_id=e.id;
UPDATE intelligence_sources s SET owner_email=d.owner_email
FROM documents d WHERE s.owner_email IS NULL AND s.kind='document' AND s.entity_id=d.document_id;
UPDATE intelligence_sources s SET owner_email=c.owner_email
FROM contacts c WHERE s.owner_email IS NULL AND s.kind='contact_note' AND s.entity_id=c.contact_id;
UPDATE intelligence_sources SET owner_email=(SELECT owner_email FROM graph_installation_owner)
WHERE owner_email IS NULL;
ALTER TABLE intelligence_sources ALTER COLUMN owner_email SET NOT NULL;

UPDATE async_jobs j SET user_email=r.owner_email FROM events r
 WHERE j.user_email='system' AND j.job_type='event_tag_enrichment' AND j.dedupe_key=r.id;
UPDATE async_jobs j SET user_email=r.owner_email FROM contacts r
 WHERE j.user_email='system' AND j.job_type='contact_tag_enrichment' AND j.dedupe_key=r.contact_id;
UPDATE async_jobs j SET user_email=r.owner_email FROM documents r
 WHERE j.user_email='system' AND j.job_type IN ('document_tag_enrichment','document_enhancement')
   AND j.dedupe_key=r.document_id;

-- External identifiers identify records within an account. Stored record IDs
-- remain globally unique so canonical links and existing foreign keys survive.
ALTER TABLE contacts DROP CONSTRAINT contacts_external_id_key, ADD UNIQUE(owner_email,external_id);
ALTER TABLE events DROP CONSTRAINT events_external_id_key, ADD UNIQUE(owner_email,external_id);
ALTER TABLE news_story_clusters DROP CONSTRAINT news_story_clusters_story_fingerprint_key,
    ADD UNIQUE(owner_email,story_fingerprint);
CREATE INDEX ON events(owner_email,start_date);
CREATE INDEX ON documents(owner_email,created_at);
CREATE INDEX ON todos(owner_email,status);
CREATE INDEX ON places(owner_email);
CREATE INDEX ON contact_groups(owner_email);
CREATE INDEX ON news_topics(owner_email);
CREATE INDEX ON news_story_mentions(owner_email,cluster_id);

-- The converted scope lives in the node and in both assertion tables. Defer
-- these two references only while moving all three rows together.
SET LOCAL brain.graph_backfill='on';
ALTER TABLE graph_assertions ALTER CONSTRAINT graph_assertions_assertion_id_scope_id_fkey DEFERRABLE;
ALTER TABLE graph_assertion_versions ALTER CONSTRAINT graph_assertion_versions_assertion_id_scope_id_fkey DEFERRABLE;
SET CONSTRAINTS graph_assertions_assertion_id_scope_id_fkey,
    graph_assertion_versions_assertion_id_scope_id_fkey DEFERRED;
DO $$
DECLARE prior bigint; target bigint;
BEGIN
 INSERT INTO graph_scopes(owner_email) SELECT owner_email FROM graph_installation_owner ON CONFLICT DO NOTHING;
 SELECT s.scope_id INTO STRICT target FROM graph_scopes s JOIN graph_installation_owner i USING(owner_email);
 SELECT scope_id INTO prior FROM graph_scopes WHERE owner_email IS NULL;
 IF prior IS NULL THEN RETURN; END IF;
 UPDATE graph_nodes SET scope_id=target WHERE scope_id=prior;
 UPDATE graph_assertions SET scope_id=target WHERE scope_id=prior;
 UPDATE graph_assertion_versions SET scope_id=target WHERE scope_id=prior;
 INSERT INTO graph_read_grants(node_id,audience_scope)
   SELECT n.node_id,target FROM graph_nodes n JOIN graph_read_grants g USING(node_id)
   WHERE n.scope_id=target AND g.audience_scope=prior ON CONFLICT DO NOTHING;
 DELETE FROM graph_read_grants g USING graph_nodes n WHERE g.node_id=n.node_id AND g.audience_scope<>n.scope_id;
 UPDATE graph_changes SET actor_scope=target WHERE actor_scope=prior;
 UPDATE graph_write_receipts SET actor_scope=target WHERE actor_scope=prior;
 UPDATE graph_subject_aliases SET scope_id=target WHERE scope_id=prior;
 UPDATE graph_erasure_receipts SET scope_id=target WHERE scope_id=prior;
 DELETE FROM graph_scopes WHERE scope_id=prior;
END $$;
SET CONSTRAINTS ALL IMMEDIATE;
ALTER TABLE graph_assertions ALTER CONSTRAINT graph_assertions_assertion_id_scope_id_fkey NOT DEFERRABLE;
ALTER TABLE graph_assertion_versions ALTER CONSTRAINT graph_assertion_versions_assertion_id_scope_id_fkey NOT DEFERRABLE;
ALTER TABLE graph_scopes ALTER COLUMN owner_email SET NOT NULL;
SET LOCAL brain.graph_backfill='off';

-- Existing roots are still the canonical streams after their owner changes.
UPDATE graph_node_origins o SET row_key=jsonb_build_array(i.owner_email,o.row_key->>1,o.row_key->>2)
FROM graph_installation_owner i WHERE o.relation='native_source_root' AND o.row_key->0='null'::jsonb
  AND NOT EXISTS(SELECT FROM graph_node_origins other WHERE other.relation=o.relation
    AND other.row_key=jsonb_build_array(i.owner_email,o.row_key->>1,o.row_key->>2));

CREATE OR REPLACE FUNCTION graph_can_read_nodes(roots bigint[]) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,pg_catalog AS $$
 WITH RECURSIVE viewer AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=graph_session_owner()
 ), required(id) AS (
   SELECT DISTINCT unnest(roots)
   UNION SELECT d.input_id FROM required r CROSS JOIN LATERAL graph_inputs_for(r.id) d
 )
 SELECT EXISTS(SELECT FROM viewer) AND NOT EXISTS (
   SELECT FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
   WHERE n.node_id IS NULL OR n.erased_at IS NOT NULL OR n.retired_at IS NOT NULL OR NOT n.current_eligible
      OR NOT EXISTS(SELECT FROM viewer a JOIN graph_read_grants g ON g.audience_scope=a.scope_id
          WHERE g.node_id=r.id AND n.scope_id=a.scope_id)
      OR graph_hold_denies(r.id) OR graph_native_denies(r.id))
$$;

-- A grant can be suspended for revocation without changing ownership. It can
-- only be restored to the node's owner.
ALTER TABLE graph_read_grants ADD CONSTRAINT graph_read_grant_owner
 FOREIGN KEY(node_id,audience_scope) REFERENCES graph_nodes(node_id,scope_id);

CREATE OR REPLACE FUNCTION brain.intelligence_capture_shared() RETURNS trigger
LANGUAGE plpgsql SET search_path=brain,brain_graph,pg_catalog AS $$
BEGIN
 IF TG_TABLE_NAME='events' THEN
   PERFORM intelligence_store_source('event',NEW.id,NEW.owner_email,intelligence_event_payload(NEW));
 ELSE
   PERFORM intelligence_store_source('document',NEW.document_id,NEW.owner_email,intelligence_document_payload(NEW));
 END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION brain.intelligence_store_source(k text,ident text,owner text,data jsonb)
RETURNS void LANGUAGE sql SET search_path=brain,pg_catalog AS $$
 INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
 SELECT k,ident,owner,md5(data::text),data
 WHERE md5(data::text) IS DISTINCT FROM (SELECT fingerprint FROM intelligence_sources
   WHERE kind=k AND entity_id=ident AND owner_email=owner ORDER BY source_id DESC LIMIT 1)
$$;

CREATE OR REPLACE FUNCTION brain.knowledge_capture_note() RETURNS trigger
LANGUAGE plpgsql SET search_path=brain,brain_graph,pg_catalog AS $$
DECLARE data jsonb; previous jsonb;
BEGIN
 data:=jsonb_build_object('text',coalesce(NEW.comments,''),'contact_id',NEW.contact_id,
   'title',NEW.display_name,'sent_at',now());
 SELECT payload INTO previous FROM intelligence_sources
   WHERE kind='contact_note' AND entity_id=NEW.contact_id AND owner_email=NEW.owner_email
   ORDER BY source_id DESC LIMIT 1;
 IF previous-'sent_at' IS DISTINCT FROM data-'sent_at' THEN
   PERFORM intelligence_store_source('contact_note',NEW.contact_id,NEW.owner_email,data);
 END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION graph_project_endpoint() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE data jsonb; addr jsonb; owner_key text; scope bigint; n bigint;
BEGIN
    IF TG_OP='DELETE' THEN
        UPDATE graph_nodes SET retired_at=coalesce(retired_at,clock_timestamp()),current_eligible=false WHERE node_id=(
          SELECT node_id FROM graph_node_origins WHERE relation=TG_TABLE_NAME AND row_key=jsonb_build_array(to_jsonb(OLD)->>TG_ARGV[0]));
        RETURN OLD;
    END IF;
    data:=to_jsonb(NEW);
    addr:=jsonb_build_array(data->>TG_ARGV[0]);
    IF TG_ARGV[2]='account' THEN
        SELECT user_email INTO STRICT owner_key FROM messaging_accounts WHERE account_id=data->>'account_id';
    ELSIF TG_ARGV[2]='thread' THEN
        SELECT user_email INTO STRICT owner_key FROM conversation_threads WHERE id=data->>'thread_id';
    ELSE owner_key:=data->>coalesce(nullif(TG_ARGV[2],''),'owner_email'); END IF;
    IF TG_TABLE_NAME='todos' THEN owner_key:=data->>'owner_email'; END IF;
    IF owner_key IS NULL THEN RAISE EXCEPTION 'Missing record owner' USING ERRCODE='23502'; END IF;
    SELECT scope_id INTO scope FROM graph_scopes WHERE owner_email=owner_key;
    IF scope IS NULL THEN
        INSERT INTO graph_scopes(owner_email) VALUES(owner_key)
        ON CONFLICT(owner_email) DO UPDATE SET owner_email=EXCLUDED.owner_email RETURNING scope_id INTO scope;
    END IF;
    -- A reused external address receives a fresh identity. Retained assertions
    -- keep pointing to the retired node, including if the replacement has another owner.
    SELECT node_id INTO n FROM graph_node_origins WHERE relation=TG_TABLE_NAME AND row_key=addr;
    IF n IS NOT NULL AND EXISTS(SELECT FROM graph_nodes WHERE node_id=n AND retired_at IS NOT NULL) THEN
        UPDATE graph_node_origins SET relation='retired:'||TG_TABLE_NAME,row_key=jsonb_build_array(addr,n)
          WHERE relation=TG_TABLE_NAME AND row_key=addr;
        n:=NULL;
    END IF;
    IF n IS NOT NULL AND NOT EXISTS(SELECT FROM graph_nodes WHERE node_id=n AND scope_id=scope) THEN
        RAISE EXCEPTION 'Unavailable record' USING ERRCODE='42501';
    END IF;
    IF n IS NULL THEN
        n:=graph_new_node(TG_ARGV[1],scope);
        INSERT INTO graph_node_origins VALUES(TG_TABLE_NAME,addr,n);
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION graph_can_read_version(aid bigint, ver integer) RETURNS boolean
LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 WITH RECURSIVE needed(id,v) AS (
   SELECT aid,ver
   UNION SELECT p.input_id,p.input_version FROM needed n JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(n.id,n.v)
 ), versions AS (
   SELECT a.* FROM needed n JOIN graph_assertion_versions a ON (a.assertion_id,a.version)=(n.id,n.v)
 ), authorities AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=graph_session_owner()
 ), roots(id) AS (
   SELECT subject_id FROM versions WHERE subject_id IS NOT NULL
   UNION SELECT object_id FROM versions WHERE object_id IS NOT NULL
   UNION SELECT c.source_id FROM graph_citations c JOIN needed n ON (c.assertion_id,c.version)=(n.id,n.v)
   UNION SELECT p.node_id FROM graph_participants p JOIN needed n ON (p.assertion_id,p.version)=(n.id,n.v)
   UNION SELECT p.input_id FROM graph_required_inputs p JOIN needed n ON p.dependent_id=n.id
 )
 SELECT EXISTS(SELECT FROM authorities)
 AND (SELECT count(*) FROM needed)=(SELECT count(*) FROM versions)
 AND NOT EXISTS(SELECT FROM needed n WHERE NOT EXISTS(
   SELECT FROM graph_nodes obj JOIN graph_read_grants g USING(node_id) JOIN graph_scopes s ON s.scope_id=g.audience_scope
   WHERE obj.node_id=n.id AND obj.erased_at IS NULL AND obj.retired_at IS NULL AND obj.current_eligible
     AND obj.scope_id=g.audience_scope AND g.audience_scope IN(SELECT scope_id FROM authorities)))
 AND NOT EXISTS(SELECT FROM roots WHERE NOT (graph_can_read_nodes(ARRAY[id]) OR graph_retained_identity(id)))
$$;

CREATE OR REPLACE FUNCTION graph_retained_identity(id bigint) RETURNS boolean LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 SELECT EXISTS(SELECT FROM graph_nodes n JOIN graph_read_grants g USING(node_id) JOIN graph_scopes s ON s.scope_id=g.audience_scope
   WHERE n.node_id=id AND n.erased_at IS NULL AND (s.owner_email=graph_session_owner())
     AND n.scope_id=g.audience_scope
     AND n.kind IN ('contact','place') AND n.retired_at IS NOT NULL)
$$;

CREATE OR REPLACE FUNCTION graph_event_photo(eid text,asset_key text,attributes jsonb,contacts_to_tag text[],adding boolean)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); ev bigint; asset bigint; authority bigint; attachment bigint; version_no integer;
    stamp timestamptz; tag record; contact_key text; contact_node bigint;
BEGIN
    SELECT n.node_id,n.scope_id INTO ev,authority FROM events e JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(e.id)
      JOIN graph_nodes n USING(node_id) WHERE e.id=eid FOR UPDATE OF e,n;
    IF ev IS NULL OR NOT graph_can_read_nodes(ARRAY[ev]) OR authority<>actor
        OR asset_key IS NULL OR btrim(asset_key)='' THEN RAISE EXCEPTION 'Unavailable attachment' USING ERRCODE='42501'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('asset:'||asset_key,0));
    stamp:=clock_timestamp();
    SELECT o.node_id INTO asset FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
    WHERE o.relation='immich_asset' AND o.row_key->>0=asset_key AND n.scope_id=authority
      AND o.row_key IN (jsonb_build_array(asset_key,authority),jsonb_build_array(asset_key));
    IF asset IS NULL AND adding THEN
        asset:=graph_new_node('asset',authority);
        INSERT INTO graph_node_origins VALUES('immich_asset',jsonb_build_array(asset_key,authority),asset);
    END IF;
    IF asset IS NULL THEN RETURN false; END IF;
    IF NOT graph_can_read_nodes(ARRAY[asset]) THEN RAISE EXCEPTION 'Unavailable asset' USING ERRCODE='42501'; END IF;
    IF adding THEN
        attachment:=graph_store_pair('ATTACHED_ASSET',ev,asset,attributes||jsonb_build_object('event_id',eid,'immich_asset_id',asset_key),authority,actor,stamp);
    ELSE
        SELECT basis_id,basis_version INTO attachment,version_no FROM graph_event_photos WHERE event_id=eid AND immich_asset_id=asset_key;
        IF attachment IS NULL THEN RETURN false; END IF;
    END IF;
    FOR tag IN SELECT v.assertion_id,v.version,o.row_key->>0 AS key FROM graph_assertion_versions v
      JOIN graph_node_origins o ON o.node_id=v.object_id AND o.relation='contacts'
      WHERE v.predicate='PICTURES' AND v.subject_id=attachment AND v.replaced_at IS NULL AND v.status='accepted' AND v.valid_during @> stamp
      AND NOT v.archived_snapshot AND (NOT adding OR NOT (o.row_key->>0=ANY(contacts_to_tag))) FOR UPDATE OF v
    LOOP
        IF NOT graph_can_read_nodes(ARRAY[tag.assertion_id]) THEN RAISE EXCEPTION 'Unavailable tag' USING ERRCODE='42501'; END IF;
        PERFORM graph_close_pair(tag.assertion_id,tag.version,stamp,actor);
    END LOOP;
    IF NOT adding THEN PERFORM graph_close_pair(attachment,version_no,stamp,actor); RETURN true; END IF;
    FOREACH contact_key IN ARRAY contacts_to_tag LOOP
        SELECT n.node_id INTO contact_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE o.relation='contacts'
          AND o.row_key=jsonb_build_array(contact_key) AND n.scope_id=authority FOR SHARE OF n;
        IF contact_node IS NULL OR NOT graph_can_read_nodes(ARRAY[contact_node]) THEN RAISE EXCEPTION 'Unavailable tag' USING ERRCODE='42501'; END IF;
        PERFORM graph_store_pair('PICTURES',attachment,contact_node,jsonb_build_object('event_id',eid,'immich_asset_id',asset_key,'contact_id',contact_key,'source','immich_tag'),authority,actor,stamp);
    END LOOP;
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION graph_contact_relationship(rid text,from_id text,to_id text,label text,reciprocal text,
    adding boolean,proof jsonb DEFAULT '[]') RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); scope bigint; left_id bigint; right_id bigint; src bigint;
    prior graph_assertion_versions%ROWTYPE; oriented record; aid bigint; stamp timestamptz; meta jsonb; part record;
BEGIN
    IF rid IS NULL OR btrim(rid)='' OR from_id IS NULL OR (adding AND
       (to_id IS NULL OR to_id=from_id OR label IS NULL OR btrim(label)='')) OR jsonb_typeof(proof) IS DISTINCT FROM 'array'
    THEN RAISE EXCEPTION 'Invalid contact relationship' USING ERRCODE='22023'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('contact-relationship:'||rid,0));
    -- Lock native endpoints in stable order, shared with the contact learner.
    PERFORM 1 FROM contacts WHERE contact_id IN(from_id,to_id) ORDER BY contact_id FOR UPDATE;
    stamp:=clock_timestamp();
    SELECT v.* INTO prior FROM graph_node_origins o JOIN graph_assertion_versions v ON v.assertion_id=o.node_id
      WHERE o.relation='contact_relationships' AND o.row_key=jsonb_build_array(rid)
      AND v.replaced_at IS NULL AND NOT v.archived_snapshot AND v.status='accepted' AND v.valid_during @> stamp FOR UPDATE OF v;
    IF prior.assertion_id IS NOT NULL AND (NOT graph_can_read_version(prior.assertion_id,prior.version) OR
       prior.scope_id<>actor) THEN
        RAISE EXCEPTION 'Unavailable contact relationship' USING ERRCODE='42501'; END IF;
    IF NOT adding THEN
        IF prior.assertion_id IS NULL OR from_id NOT IN (prior.qualifiers->>'from_contact_id',prior.qualifiers->>'to_contact_id') THEN RETURN false; END IF;
        PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,actor);
        RETURN true;
    END IF;
    SELECT node_id INTO left_id FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(from_id);
    SELECT node_id INTO right_id FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(to_id);
    IF left_id IS NULL OR right_id IS NULL OR NOT graph_can_read_nodes(ARRAY[left_id,right_id]) THEN
      RAISE EXCEPTION 'Unavailable contact' USING ERRCODE='42501'; END IF;
    scope:=actor;
    IF prior.assertion_id IS NOT NULL THEN
        IF (prior.qualifiers->>'from_contact_id',prior.qualifiers->>'to_contact_id',prior.qualifiers->>'relationship_type',prior.qualifiers->>'reciprocal_type')
         IS NOT DISTINCT FROM (from_id,to_id,label,reciprocal) AND (proof='[]' OR NOT EXISTS(
           SELECT value FROM jsonb_array_elements(proof) EXCEPT SELECT passage FROM graph_citations WHERE assertion_id=prior.assertion_id AND version=prior.version))
         THEN RETURN false; END IF;
        IF prior.scope_id<>scope THEN RAISE EXCEPTION 'Incompatible relationship authority' USING ERRCODE='42501'; END IF;
        PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,actor);
    END IF;
    SELECT * INTO STRICT oriented FROM graph_contact_orientation(left_id,right_id,label,reciprocal);
    aid:=graph_new_node('assertion',scope);
    UPDATE graph_node_origins SET relation='retired:contact_relationships',row_key=jsonb_build_array(rid,node_id)
      WHERE relation='contact_relationships' AND row_key=jsonb_build_array(rid);
    INSERT INTO graph_node_origins VALUES('contact_relationships',jsonb_build_array(rid),aid);
    meta:=jsonb_build_object('relationship_id',rid,'from_contact_id',from_id,'to_contact_id',to_id,
      'relationship_type',label,'reciprocal_type',reciprocal,'subject_role',oriented.subject_role,'object_role',oriented.object_role,
      'created_at',coalesce((prior.qualifiers->>'created_at')::timestamptz,stamp),'updated_at',stamp);
    INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,scope,oriented.predicate,'binary');
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
      VALUES(aid,scope,1,oriented.predicate,'binary',oriented.subject_id,'contact',oriented.object_id,'contact','accepted',stamp,tstzrange(stamp,NULL,'[)'),meta);
    FOR part IN SELECT value,ordinality FROM jsonb_array_elements(proof) WITH ORDINALITY LOOP
      SELECT node_id INTO src FROM graph_node_origins WHERE relation='intelligence_sources' AND row_key=jsonb_build_array(part.value->>'source_id');
      IF src IS NULL OR NOT graph_can_read_nodes(ARRAY[src]) THEN RAISE EXCEPTION 'Unavailable contact evidence' USING ERRCODE='42501'; END IF;
      INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage) VALUES(aid,1,part.ordinality,src,part.value);
    END LOOP;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
    VALUES(actor,oriented.subject_id,'relationship_added',aid,1,oriented.object_id,stamp);
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION graph_erase_node(target bigint, contact_owner text) RETURNS jsonb
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE own bigint; actor text; contact_erasure boolean:=contact_owner IS NOT NULL;
 item graph_nodes; erased bigint[]; payload_nodes bigint[]; invalid bigint[]; source_keys bigint[];
 messages text[]; chat_id bigint; local_thread text; observed timestamptz; stamp timestamptz:=clock_timestamp();
 held integer; rec record; contact_key text; provider_contact_key text; key_hash bytea;
BEGIN
 IF contact_erasure THEN
   actor:=contact_owner;
   SELECT scope_id INTO STRICT own FROM graph_scopes WHERE owner_email=actor;
   PERFORM pg_advisory_xact_lock(hashtextextended('knowledge:'||actor,0));
 ELSE
   actor:=current_setting('brain.graph_viewer',true);
   own:=graph_task_actor();
   PERFORM pg_advisory_xact_lock(hashtextextended('knowledge:'||actor,0));
 END IF;
 SELECT * INTO item FROM graph_nodes n WHERE n.node_id=target AND n.scope_id=own;
 IF NOT FOUND OR (contact_erasure AND item.kind<>'contact')
    OR (NOT contact_erasure AND item.kind NOT IN ('assertion','chat_message','message','source_revision')) THEN
   RAISE EXCEPTION 'Unavailable erasure target' USING ERRCODE='42501';
 END IF;
 IF EXISTS(SELECT FROM graph_erasure_receipts WHERE node_id=target) THEN
   RETURN jsonb_build_object('status','already_erased');
 END IF;
 IF item.kind='assertion' AND NOT EXISTS(SELECT FROM graph_claim_keys WHERE assertion_id=target) THEN
   RAISE EXCEPTION 'Unavailable erasure target' USING ERRCODE='42501';
 END IF;
 IF item.erased_at IS NOT NULL THEN RETURN jsonb_build_object('status','already_erased'); END IF;

 IF contact_erasure THEN
   IF EXISTS(SELECT FROM graph_binary_heads WHERE predicate='ASSIGNED_TO' AND object_id=target) THEN
     RAISE EXCEPTION 'Contact is assigned to a task. Reassign the task before erasure' USING ERRCODE='55000';
   END IF;
   SELECT CASE WHEN o.relation='contacts' THEN o.row_key->>0 ELSE o.row_key->0->>0 END
   INTO STRICT contact_key FROM graph_node_origins o WHERE o.node_id=target
    AND o.relation IN ('contacts','retired:contacts');
   -- The same opaque ID can name a different contact after retirement.
   -- Only erase native content when the active origin still belongs to this node.
   SELECT c.external_id INTO provider_contact_key FROM contacts c JOIN graph_node_origins o
      ON o.relation='contacts' AND o.row_key=jsonb_build_array(c.contact_id)
   WHERE c.contact_id=contact_key AND o.node_id=target FOR UPDATE OF c;
   IF NOT FOUND AND EXISTS(SELECT FROM contacts WHERE contact_id=contact_key) THEN
     RAISE EXCEPTION 'Contact origin has been reused' USING ERRCODE='55000';
   END IF;
   FOR key_hash IN SELECT address FROM graph_contact_erasure_addresses(contact_key,provider_contact_key) LOOP
     PERFORM pg_advisory_xact_lock(hashtextextended(encode(key_hash,'hex'),0));
     INSERT INTO graph_erased_contact_addresses(address_hash,owner_email) VALUES(key_hash,actor) ON CONFLICT DO NOTHING;
   END LOOP;
 ELSIF item.kind='chat_message' THEN
   SELECT m.message_id,m.thread_id,m.created_at INTO chat_id,local_thread,observed
   FROM graph_node_origins o JOIN conversation_messages m ON o.row_key=jsonb_build_array(m.message_id::text)
   WHERE o.node_id=target AND o.relation='conversation_messages' FOR UPDATE OF m;
 ELSIF item.kind='message' THEN
   SELECT array_agg(m.message_id),min(m.sent_at) INTO messages,observed
   FROM graph_node_origins o JOIN messaging_messages m ON o.row_key=jsonb_build_array(m.message_id)
   WHERE o.relation='messaging_messages' AND o.node_id=target;
   SELECT array_agg(DISTINCT id) INTO messages FROM (
     SELECT unnest(messages) id
     UNION SELECT current_id FROM messaging_message_redirects WHERE old_id=ANY(messages)
     UNION SELECT old_id FROM messaging_message_redirects WHERE current_id IN (
         SELECT unnest(messages) UNION SELECT current_id FROM messaging_message_redirects WHERE old_id=ANY(messages))
   ) keys;
   -- Ingestion locks the provider slot before touching the archive graph.
   -- Take the same locks before acquiring any graph-node write locks.
   FOR rec IN SELECT DISTINCT m.account_id,c.external_id chat,m.external_id,m.thread_parent
     FROM messaging_messages m JOIN messaging_conversations c USING(conversation_id)
     WHERE m.message_id=ANY(messages)
     ORDER BY m.account_id,c.external_id,m.external_id,m.thread_parent LOOP
     PERFORM graph_archive_slot_erased(rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
     INSERT INTO graph_erased_archive_slots VALUES(graph_archive_slot(rec.account_id,rec.chat,rec.external_id,rec.thread_parent))
       ON CONFLICT DO NOTHING;
     DELETE FROM messaging_pending_mutations p WHERE (p.account_id,p.chat,p.external_id,p.thread_parent)=
       (rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
     DELETE FROM messaging_inbox q WHERE q.account_id=rec.account_id
       AND graph_archive_slot(q.account_id,q.payload->>'chat',q.payload->>'id',coalesce(q.payload->>'thread_parent',''))=
          graph_archive_slot(rec.account_id,rec.chat,rec.external_id,rec.thread_parent);
   END LOOP;
   SELECT array_agg(node_id) INTO payload_nodes FROM graph_node_origins WHERE
     relation IN ('messaging_messages','messaging_revisions','messaging_source_root') AND row_key->>0=ANY(messages);
 END IF;

 -- Capture observations before modifying the archive. Native message
 -- tombstoning may emit a fresh, content-free source after this set is built.
 SELECT array_agg(s.source_id),coalesce(observed,min(s.observed_at)) INTO source_keys,observed
 FROM intelligence_sources s WHERE (s.owner_email=actor OR contact_erasure) AND (
   (s.kind='contact_note' AND s.entity_id=contact_key) OR
   (s.kind='chat' AND s.entity_id=chat_id::text) OR (s.kind='message' AND s.entity_id=ANY(messages))
   OR (item.kind='source_revision' AND EXISTS(SELECT FROM graph_node_origins o WHERE o.node_id=target
     AND o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(s.source_id::text))));
 FOR rec IN SELECT graph_source_snapshot(kind,entity_id,owner_email,fingerprint) AS address
    FROM intelligence_sources WHERE source_id=ANY(source_keys) ORDER BY 1 LOOP
    PERFORM pg_advisory_xact_lock(hashtextextended(encode(rec.address,'hex'),0));
    INSERT INTO graph_erased_source_snapshots VALUES(rec.address) ON CONFLICT DO NOTHING;
 END LOOP;
 SELECT array_agg(DISTINCT id) INTO erased FROM (
   SELECT target id UNION SELECT unnest(payload_nodes)
   UNION SELECT node_id FROM graph_node_origins WHERE relation='intelligence_sources'
     AND row_key IN(SELECT jsonb_build_array(n::text) FROM unnest(source_keys) n)
 ) initial;
 SELECT coalesce(observed,min(recorded_at),stamp) INTO observed FROM graph_assertion_versions WHERE assertion_id=target;

 -- Follow exact historical versions as well as today's support. Retain the
 -- typed pins as missing-basis boundaries so removing material cannot make an
 -- outdated conclusion pass validation.
 WITH RECURSIVE affected(id) AS (
   SELECT unnest(erased)
   UNION SELECT next.id FROM affected CROSS JOIN LATERAL (
     SELECT assertion_id id FROM graph_citations WHERE source_id=affected.id
     UNION SELECT assertion_id FROM graph_version_inputs WHERE input_id=affected.id
     UNION SELECT assertion_id FROM graph_participants WHERE node_id=affected.id
     UNION SELECT dependent_id FROM graph_required_inputs WHERE input_id=affected.id
     UNION SELECT record_id FROM graph_record_citations WHERE source_id=affected.id
     UNION SELECT r.holder_id FROM graph_embedded_references r JOIN graph_nodes n ON n.node_id=r.holder_id
       WHERE r.target_id=affected.id AND n.kind IN ('intelligence_proposal','event_proposal')
     UNION SELECT proposal_id FROM graph_proposal_birthday_snapshot WHERE contact_id=affected.id
     UNION SELECT assertion_id FROM graph_assertion_versions WHERE subject_id=affected.id OR object_id=affected.id
   ) next
 ) SELECT array_agg(id ORDER BY id) INTO invalid FROM affected;
 PERFORM 1 FROM graph_nodes WHERE node_id=ANY(invalid) ORDER BY node_id FOR UPDATE;
 INSERT INTO graph_erasure_receipts VALUES(target,own,stamp);
 IF contact_erasure AND EXISTS(SELECT FROM graph_nodes n JOIN graph_scopes s USING(scope_id)
    WHERE n.node_id=ANY(invalid) AND s.owner_email IS NOT NULL AND s.owner_email<>actor) THEN
   RAISE EXCEPTION 'Contact depends on another owner' USING ERRCODE='42501';
 END IF;

 -- Older output without provenance cannot safely be edited passage by
 -- passage. Hold plausible briefs and workspaces for operator review. A chat
 -- erasure can only affect the same thread's generated replies directly.
 INSERT INTO graph_output_holds
 SELECT DISTINCT candidates.node_id,target FROM (
   SELECT o.node_id FROM daily_briefings b JOIN graph_node_origins o ON o.relation='daily_briefings'
       AND o.row_key=jsonb_build_array(b.briefing_id)
   WHERE b.user_email=actor AND (b.updated_at>=observed OR EXISTS(
     SELECT FROM graph_briefing_wait_pins p WHERE p.briefing_id=b.briefing_id AND p.assertion_id=ANY(invalid)))
   UNION ALL SELECT o.node_id FROM conversation_threads t JOIN graph_node_origins o ON o.relation='conversation_threads'
      AND o.row_key=jsonb_build_array(t.id)
   WHERE t.user_email=actor AND t.active_workspace<>'{}' AND
      (t.updated_at>=observed OR t.id=local_thread OR EXISTS(
        SELECT FROM graph_embedded_references r WHERE r.holder_id=o.node_id AND r.target_id=ANY(invalid)))
   UNION ALL SELECT o.node_id FROM conversation_messages m JOIN graph_node_origins o ON o.relation='conversation_messages'
       AND o.row_key=jsonb_build_array(m.message_id::text)
    WHERE m.thread_id=local_thread AND m.created_at>=observed AND m.role='assistant'
 ) candidates ON CONFLICT DO NOTHING;
 GET DIAGNOSTICS held=ROW_COUNT;

 UPDATE knowledge_summaries q SET summary=NULL,version=version+1,next_attempt_at=clock_timestamp()
 WHERE q.summary IS NOT NULL AND (q.subject_node=ANY(invalid) OR EXISTS(SELECT FROM graph_summary_pins p
   WHERE (p.user_email,p.subject_node)=(q.user_email,q.subject_node) AND p.assertion_id=ANY(invalid)));
 UPDATE graph_claim_keys SET embedding=NULL,embedding_version=NULL WHERE assertion_id=ANY(invalid);
 UPDATE graph_assertion_versions SET qualifiers='{}' WHERE assertion_id=ANY(invalid);
 UPDATE graph_citations SET passage='{}' WHERE assertion_id=ANY(invalid) OR source_id=ANY(erased);
 UPDATE graph_record_citations SET passage='{}' WHERE record_id=ANY(invalid) OR source_id=ANY(erased);
 UPDATE graph_proposal_decisions SET details=NULL WHERE decision_node=ANY(invalid);
 UPDATE intelligence_proposals p SET payload='{}',reason='' FROM graph_node_origins o
 WHERE o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
   AND (o.node_id=ANY(invalid) OR EXISTS(SELECT FROM graph_proposal_decisions d WHERE d.proposal_node=o.node_id AND d.decision_node=ANY(invalid)));
 UPDATE proposed_events p SET evidence='{}',reason=NULL,suggested_title=NULL,suggested_summary=NULL
 FROM graph_node_origins o WHERE o.relation='proposed_events' AND o.row_key=jsonb_build_array(p.proposal_id)
   AND o.node_id=ANY(invalid);
 DELETE FROM graph_proposal_birthday_snapshot WHERE proposal_id=ANY(invalid) OR contact_id=ANY(erased);
 DELETE FROM graph_subject_aliases WHERE node_id=ANY(erased);
 UPDATE graph_nodes SET erased_at=coalesce(erased_at,stamp),current_eligible=false WHERE node_id=ANY(invalid);
 DELETE FROM conversation_messages WHERE message_id=chat_id;
 DELETE FROM contacts WHERE contact_id=contact_key;
 DELETE FROM messaging_revisions WHERE message_id=ANY(messages);
 UPDATE messaging_messages SET body='',attachments='[]',deleted=true WHERE message_id=ANY(messages);
 DELETE FROM intelligence_sources WHERE source_id=ANY(source_keys);
 RETURN jsonb_build_object('status',CASE WHEN held>0 THEN 'held_for_review' ELSE 'erased' END,'held_outputs',held);
END $$;

CREATE OR REPLACE FUNCTION graph_reject_erased_contact() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE key_hash bytea;
BEGIN
 FOR key_hash IN SELECT address FROM graph_contact_erasure_addresses(NEW.contact_id,NEW.external_id) LOOP
   PERFORM pg_advisory_xact_lock(hashtextextended(encode(key_hash,'hex'),0));
   IF EXISTS(SELECT FROM graph_erased_contact_addresses WHERE address_hash=key_hash AND owner_email=NEW.owner_email) THEN
     RAISE EXCEPTION 'Erased contact address' USING ERRCODE='55000';
   END IF;
 END LOOP;
 RETURN NEW;
END $$;

ALTER TABLE graph_erased_contact_addresses ADD COLUMN owner_email text;
UPDATE graph_erased_contact_addresses SET owner_email=graph_personal_owner();
ALTER TABLE graph_erased_contact_addresses ALTER COLUMN owner_email SET NOT NULL,
    DROP CONSTRAINT graph_erased_contact_addresses_pkey, ADD PRIMARY KEY(owner_email,address_hash);

-- Account-bound connections use a non-owner role. Native reads such as lists
-- and document downloads then share the same boundary as graph traversals.
DO $$
BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='brain_personal') THEN
   BEGIN
     CREATE ROLE brain_personal NOLOGIN NOINHERIT NOBYPASSRLS;
   EXCEPTION WHEN duplicate_object THEN NULL;
   END;
 END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='brain_personal' AND (rolcanlogin OR rolsuper OR rolbypassrls)) THEN
   RAISE EXCEPTION 'Invalid account runtime role';
 END IF;
 EXECUTE format('GRANT brain_personal TO %I',current_user);
END $$;
GRANT USAGE ON SCHEMA brain,brain_graph TO brain_personal;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA brain,brain_graph TO brain_personal;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA brain,brain_graph TO brain_personal;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA brain,brain_graph TO brain_personal;
REVOKE INSERT,UPDATE,DELETE ON graph_installation_owner FROM brain_personal;

DO $$
DECLARE item record;
BEGIN
 FOR item IN SELECT c.table_name,c.column_name FROM information_schema.columns c
   JOIN information_schema.tables t USING(table_catalog,table_schema,table_name)
   WHERE c.table_schema='brain' AND t.table_type='BASE TABLE' AND c.column_name IN ('owner_email','user_email')
   AND NOT EXISTS(SELECT FROM information_schema.columns prior
     WHERE (prior.table_schema,prior.table_name,prior.column_name)=(c.table_schema,c.table_name,'owner_email')
       AND c.column_name='user_email')
 LOOP
   EXECUTE format('ALTER TABLE brain.%I ENABLE ROW LEVEL SECURITY',item.table_name);
   EXECUTE format('CREATE POLICY personal_owner ON brain.%I TO brain_personal
     USING (%I=brain_graph.graph_session_owner()) WITH CHECK (%I=brain_graph.graph_session_owner())',
     item.table_name,item.column_name,item.column_name);
 END LOOP;
END $$;

CREATE POLICY personal_document_chunks ON document_chunks TO brain_personal
 USING (EXISTS(SELECT FROM documents d WHERE d.document_id=document_chunks.document_id))
 WITH CHECK (EXISTS(SELECT FROM documents d WHERE d.document_id=document_chunks.document_id));
ALTER TABLE document_chunks ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_group_aliases ON group_aliases TO brain_personal
 USING (EXISTS(SELECT FROM contact_groups g WHERE g.group_id=group_aliases.group_id))
 WITH CHECK (EXISTS(SELECT FROM contact_groups g WHERE g.group_id=group_aliases.group_id));
ALTER TABLE group_aliases ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_chat_messages ON conversation_messages TO brain_personal
 USING (EXISTS(SELECT FROM conversation_threads t WHERE t.id=conversation_messages.thread_id))
 WITH CHECK (EXISTS(SELECT FROM conversation_threads t WHERE t.id=conversation_messages.thread_id));
ALTER TABLE conversation_messages ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_chat_index ON conversation_message_index TO brain_personal
 USING (EXISTS(SELECT FROM conversation_messages m WHERE m.message_id=conversation_message_index.message_id))
 WITH CHECK (EXISTS(SELECT FROM conversation_messages m WHERE m.message_id=conversation_message_index.message_id));
ALTER TABLE conversation_message_index ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_chat_chunks ON conversation_chunks TO brain_personal
 USING (EXISTS(SELECT FROM conversation_messages m WHERE m.message_id=conversation_chunks.message_id))
 WITH CHECK (EXISTS(SELECT FROM conversation_messages m WHERE m.message_id=conversation_chunks.message_id));
ALTER TABLE conversation_chunks ENABLE ROW LEVEL SECURITY;
ALTER VIEW graph_event_records SET (security_invoker=true);
ALTER VIEW graph_conversation_messages SET (security_invoker=true);

-- Scope dependent payloads through their owning record.
DO $$
DECLARE item record;
BEGIN
 FOR item IN SELECT * FROM (VALUES
   ('messaging_conversations','account_id','messaging_accounts','account_id'),
   ('messaging_identities','account_id','messaging_accounts','account_id'),
   ('messaging_messages','account_id','messaging_accounts','account_id'),
   ('messaging_inbox','account_id','messaging_accounts','account_id'),
   ('messaging_sources','account_id','messaging_accounts','account_id'),
   ('messaging_revisions','message_id','messaging_messages','message_id'),
   ('messaging_media_jobs','message_id','messaging_messages','message_id')
 ) AS t(relation,key,parent,parent_key) LOOP
   EXECUTE format('ALTER TABLE brain.%I ENABLE ROW LEVEL SECURITY',item.relation);
   EXECUTE format('CREATE POLICY personal_parent ON brain.%I TO brain_personal
     USING (EXISTS(SELECT FROM brain.%I p WHERE p.%I=%I.%I))
     WITH CHECK (EXISTS(SELECT FROM brain.%I p WHERE p.%I=%I.%I))',
     item.relation,item.parent,item.parent_key,item.relation,item.key,
     item.parent,item.parent_key,item.relation,item.key);
 END LOOP;
END $$;

CREATE FUNCTION graph_keep_record_owner() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.owner_email IS DISTINCT FROM NEW.owner_email THEN
   RAISE EXCEPTION 'Cannot change a record owner' USING ERRCODE='42501';
 END IF;
 RETURN NEW;
END $$;

DO $$
DECLARE relation text;
BEGIN
 FOREACH relation IN ARRAY ARRAY['contacts','contact_groups','places','events','documents','todos',
   'news_topics','news_story_clusters','news_story_mentions','intelligence_sources'] LOOP
   EXECUTE format('CREATE TRIGGER personal_owner_immutable BEFORE UPDATE OF owner_email ON brain.%I
     FOR EACH ROW EXECUTE FUNCTION graph_keep_record_owner()',relation);
 END LOOP;
END $$;

REVOKE EXECUTE ON FUNCTION graph_operator_erase_shared_contact(bigint,text) FROM brain_personal;
ALTER FUNCTION graph_operator_erase_shared_contact(bigint,text) RENAME TO graph_operator_erase_contact;
ALTER FUNCTION graph_explicit_erase(bigint) SECURITY DEFINER;
REVOKE EXECUTE ON FUNCTION graph_erase_node(bigint,text) FROM brain_personal;

CREATE FUNCTION graph_personal_record_key(relation text, key text) RETURNS text
LANGUAGE plpgsql STABLE STRICT SET search_path=brain_graph,pg_catalog AS $$
DECLARE actor text:=graph_personal_owner(); suffix text;
BEGIN
 suffix:=':account-'||substr(md5(actor),1,16);
 IF right(key,length(suffix))=suffix OR EXISTS(SELECT FROM graph_installation_owner WHERE owner_email=actor)
    OR EXISTS(SELECT FROM graph_node_origins o JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
      WHERE (o.relation,o.row_key)=(graph_personal_record_key.relation,jsonb_build_array(key))
      AND s.owner_email=actor AND n.retired_at IS NULL) THEN
   RETURN key;
 END IF;
 RETURN key||suffix;
END $$;

SET LOCAL search_path=brain,brain_graph,public;

CREATE OR REPLACE FUNCTION graph_native_denies(target bigint) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
 WITH origins AS MATERIALIZED (
   SELECT relation,row_key->>0 AS key FROM graph_node_origins WHERE node_id=target
     AND relation IN ('messaging_conversations','messaging_messages')
 )
 SELECT EXISTS(
   SELECT FROM origins o CROSS JOIN LATERAL (
     SELECT FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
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

-- Any new dependency must stay inside the record's owner boundary.
CREATE FUNCTION brain_graph.graph_require_same_owner() RETURNS trigger
LANGUAGE plpgsql SET search_path=brain_graph,pg_catalog AS $$
DECLARE item text; node bigint; found_scope bigint; expected bigint;
BEGIN
 FOREACH item IN ARRAY TG_ARGV LOOP
   node:=(to_jsonb(NEW)->>item)::bigint;
   IF node IS NULL THEN CONTINUE; END IF;
   SELECT scope_id INTO STRICT found_scope FROM graph_nodes WHERE node_id=node;
   IF expected IS NULL THEN expected:=found_scope;
   ELSIF expected<>found_scope THEN
     RAISE EXCEPTION 'Graph records must have the same owner' USING ERRCODE='42501';
   END IF;
 END LOOP;
 RETURN NEW;
END $$;
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF basis_id,subject_id,object_id ON graph_structure
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('basis_id','subject_id','object_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF dependent_id,input_id ON graph_required_inputs
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('dependent_id','input_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF assertion_id,subject_id,object_id ON graph_assertion_versions
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('assertion_id','subject_id','object_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF assertion_id,node_id ON graph_participants
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('assertion_id','node_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF assertion_id,source_id ON graph_citations
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('assertion_id','source_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF record_id,source_id ON graph_record_citations
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('record_id','source_id');
CREATE TRIGGER personal_dependencies BEFORE INSERT OR UPDATE OF assertion_id,input_id ON graph_version_inputs
 FOR EACH ROW EXECUTE FUNCTION graph_require_same_owner('assertion_id','input_id');
