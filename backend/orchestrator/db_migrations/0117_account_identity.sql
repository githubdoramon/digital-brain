SET LOCAL search_path=brain,brain_graph,pg_catalog;
CREATE TABLE personal_accounts (
    account_id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    -- Immutable namespace for existing provider hashes, erasure receipts and files.
    storage_namespace text NOT NULL UNIQUE,
    issuer text,
    subject text,
    profile_email text,
    self_contact_id text REFERENCES brain.contacts(contact_id) ON DELETE SET NULL,
    profile_iat bigint NOT NULL DEFAULT 0,
    UNIQUE (issuer, subject),
    CHECK ((issuer IS NULL) = (subject IS NULL)),
    CHECK (issuer IS NULL OR issuer IN ('https://accounts.google.com','urn:brain:development')),
    CHECK (subject IS NULL OR length(subject) BETWEEN 1 AND 255)
);
CREATE FUNCTION brain.guard_personal_identity() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF (NEW.account_id,NEW.storage_namespace) IS DISTINCT FROM (OLD.account_id,OLD.storage_namespace)
    OR (OLD.issuer IS NOT NULL AND (NEW.issuer,NEW.subject) IS DISTINCT FROM (OLD.issuer,OLD.subject)) THEN
   RAISE EXCEPTION 'A bound personal identity cannot be reassigned' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER immutable_personal_identity BEFORE UPDATE OF account_id,storage_namespace,issuer,subject
 ON personal_accounts FOR EACH ROW EXECUTE FUNCTION brain.guard_personal_identity();

-- The old file formats case-folded names. An ambiguous legacy namespace needs
-- operator review before any of its files can be attributed.
CREATE UNIQUE INDEX personal_namespace_folded ON personal_accounts(lower(storage_namespace));
CREATE UNIQUE INDEX personal_current_email ON personal_accounts(lower(profile_email))
 WHERE profile_email IS NOT NULL;
REVOKE ALL ON personal_accounts FROM PUBLIC,brain_personal;
GRANT SELECT(account_id,storage_namespace,profile_email,self_contact_id) ON personal_accounts TO brain_personal;
ALTER TABLE personal_accounts ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_profile ON personal_accounts FOR SELECT TO brain_personal
 USING(account_id=brain_graph.graph_session_owner());

-- Preserve installation services as distinct non-login principals.
INSERT INTO personal_accounts(account_id,storage_namespace)
 SELECT key,key FROM unnest(ARRAY['system','default_user','urn:brain:service:external-event']) key;

CREATE TEMP TABLE personal_columns ON COMMIT DROP AS
 SELECT n.nspname AS namespace,c.relname AS relation,a.attname AS col
 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND NOT a.attisdropped
 WHERE n.nspname IN ('brain','brain_graph') AND c.relkind='r'
   AND a.attname IN ('user_email','owner_email','analysis_owner');

-- Record the existing compound references that contain an owner. Revalidate
-- them across both schemas after the coordinated update.
CREATE TEMP TABLE personal_references ON COMMIT DROP AS
 SELECT DISTINCT k.conrelid::regclass AS relation,k.conname,pg_get_constraintdef(k.oid) AS definition
 FROM pg_constraint k JOIN pg_attribute a ON
   (a.attrelid=k.conrelid AND a.attnum=ANY(k.conkey)) OR
   (a.attrelid=k.confrelid AND a.attnum=ANY(k.confkey))
 JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 JOIN personal_columns p ON (p.namespace,p.relation,p.col)=(n.nspname,c.relname,a.attname)
 WHERE k.contype='f';

-- All writers are stopped. Suppress projection, immutability and queue triggers
-- during this bijective rewrite. Both sides of composite FKs move together.
SET LOCAL session_replication_role=replica;
DO $$
DECLARE item record;
BEGIN
 FOR item IN TABLE personal_columns LOOP
   EXECUTE format('INSERT INTO personal_accounts(storage_namespace)
      SELECT DISTINCT %1$I FROM %2$I.%3$I WHERE %1$I IS NOT NULL
      ON CONFLICT(storage_namespace) DO NOTHING',item.col,item.namespace,item.relation);
 END LOOP;
 FOR item IN TABLE personal_columns LOOP
   EXECUTE format('UPDATE %I.%I r SET %I=a.account_id FROM personal_accounts a
     WHERE r.%I=a.storage_namespace AND r.%I<>a.account_id',
     item.namespace,item.relation,item.col,item.col,item.col);
 END LOOP;
END $$;
UPDATE brain_graph.graph_node_origins o SET row_key=jsonb_set(row_key,'{0}',to_jsonb(a.account_id))
 FROM personal_accounts a WHERE o.relation IN ('native_source_root','knowledge_entities','knowledge_summaries')
 AND row_key->>0=a.storage_namespace;
UPDATE brain_graph.graph_node_origins o SET row_key=jsonb_set(row_key,'{1}',to_jsonb(a.account_id))
 FROM personal_accounts a WHERE o.relation='intelligence_task_evidence' AND row_key->>1=a.storage_namespace;
UPDATE async_jobs j SET payload=jsonb_set(payload,'{user_email}',to_jsonb(a.account_id))
 FROM personal_accounts a WHERE j.payload->>'user_email'=a.storage_namespace;
SET LOCAL session_replication_role=origin;
DO $$
DECLARE item record;
BEGIN
 FOR item IN TABLE personal_references LOOP
   EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',item.relation,item.conname);
   EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s',item.relation,item.conname,item.definition);
 END LOOP;
END $$;
DO $$
DECLARE item record;
BEGIN
 FOR item IN TABLE personal_columns LOOP
   EXECUTE format('ALTER TABLE %I.%I ADD FOREIGN KEY (%I) REFERENCES brain.personal_accounts(account_id)',
     item.namespace,item.relation,item.col);
 END LOOP;
END $$;

-- A reused allowlisted address must not gain access to installation-wide logs.
CREATE FUNCTION brain.single_personal_installation() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
 SELECT EXISTS(SELECT FROM brain_graph.graph_installation_owner WHERE owner_email=brain_graph.graph_session_owner())
 AND NOT EXISTS(SELECT FROM brain.personal_accounts WHERE account_id<>brain_graph.graph_session_owner()
                AND account_id NOT IN ('system','default_user','urn:brain:service:external-event'))
$$;
REVOKE ALL ON FUNCTION brain.single_personal_installation() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION brain.single_personal_installation() TO brain_personal;

-- Pin the existing self-contact on profile rename. Account membership continues
-- to be checked even if a contact is deleted and its textual ID is reused.
CREATE FUNCTION brain.account_self_contact(owner_id text) RETURNS text
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
 SELECT CASE WHEN count(*) FILTER (WHERE c.contact_id=a.self_contact_id)=1 THEN max(a.self_contact_id)
             WHEN count(*)=1 THEN min(c.contact_id) END
 FROM brain.personal_accounts a JOIN brain.contacts c ON c.owner_email=a.account_id
 WHERE a.account_id=owner_id AND (c.contact_id=a.self_contact_id OR
   EXISTS(SELECT FROM unnest(c.emails) addr WHERE lower(addr) IN (lower(a.storage_namespace),lower(a.profile_email))))
$$;

-- Older traversal functions live in brain_graph and use the group-owner contact.
-- The later native messenger and saved-wait checks live in brain.
CREATE OR REPLACE VIEW brain_graph.graph_group_denials AS
 SELECT o.node_id FROM brain_graph.graph_node_origins o JOIN brain.contact_groups g
 ON o.relation='contact_groups' AND o.row_key=jsonb_build_array(g.group_id)
 WHERE g.owner_email IS DISTINCT FROM brain_graph.graph_session_owner()
    OR g.owner_contact_id IS DISTINCT FROM brain.account_self_contact(g.owner_email);
CREATE OR REPLACE FUNCTION brain_graph.graph_native_denies(target bigint) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=pg_catalog AS $$
 SELECT brain.graph_native_denies(target)
   OR EXISTS(SELECT FROM brain_graph.graph_group_denials WHERE node_id=target)
$$;

CREATE OR REPLACE FUNCTION brain_graph.graph_source_snapshot(kind text, entity_key text, owner text, fingerprint text)
RETURNS bytea LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
 SELECT sha256(convert_to(jsonb_build_array(kind,entity_key,
    (SELECT storage_namespace FROM brain.personal_accounts WHERE account_id=owner),fingerprint)::text,'UTF8'))
$$;
CREATE OR REPLACE FUNCTION brain_graph.graph_personal_record_key(relation text, key text) RETURNS text
LANGUAGE plpgsql STABLE STRICT SET search_path=brain_graph,pg_catalog AS $$
DECLARE actor text:=graph_personal_owner(); suffix text;
BEGIN
 suffix:=':account-'||substr(md5((SELECT storage_namespace FROM brain.personal_accounts WHERE account_id=actor)),1,16);
 IF right(key,length(suffix))=suffix OR EXISTS(SELECT FROM graph_installation_owner WHERE owner_email=actor)
    OR EXISTS(SELECT FROM graph_node_origins o JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
      WHERE (o.relation,o.row_key)=(graph_personal_record_key.relation,jsonb_build_array(key))
      AND s.owner_email=actor AND n.retired_at IS NULL) THEN
   RETURN key;
 END IF;
 RETURN key||suffix;
END $$;

SET LOCAL search_path=brain_graph,brain,pg_catalog;
CREATE OR REPLACE FUNCTION graph_dirty_claim_subjects(aid bigint,prior integer,current_ver integer) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor text:=current_setting('brain.graph_viewer');
BEGIN
 INSERT INTO knowledge_summaries(user_email,subject_ref)
 WITH inputs AS (
    SELECT DISTINCT p.node_id FROM graph_participants p WHERE p.assertion_id=aid AND p.version IN(prior,current_ver)
 ), refs(ref) AS (
   SELECT a.entity_ref FROM inputs JOIN graph_subject_aliases a USING(node_id) JOIN graph_scopes s ON s.scope_id=a.scope_id WHERE s.owner_email=actor
   UNION SELECT CASE n.kind WHEN 'principal' THEN 'self' ELSE 'general' END FROM inputs JOIN graph_nodes n USING(node_id)
      WHERE n.kind IN ('principal','general')
   UNION SELECT n.kind||':'||(o.row_key->>0) FROM inputs JOIN graph_nodes n USING(node_id) JOIN graph_node_origins o USING(node_id)
      WHERE o.relation=CASE n.kind WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' WHEN 'project' THEN 'intelligence_projects'
          WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents' WHEN 'place' THEN 'places' END
   UNION SELECT 'contact:'||i.contact_id FROM inputs JOIN graph_node_origins o USING(node_id)
      JOIN graph_identity_records i ON i.identity_id=o.row_key->>0 WHERE o.relation='messaging_identities' AND i.contact_id IS NOT NULL
   UNION SELECT 'contact:'||c.contact_id FROM contacts c WHERE c.contact_id=brain.account_self_contact(actor)
      AND EXISTS(SELECT FROM inputs JOIN graph_nodes USING(node_id) WHERE kind='principal')
 )
 SELECT actor,ref FROM refs WHERE graph_resolve_subject(ref) IS NOT NULL
 ON CONFLICT(user_email,subject_ref) DO UPDATE SET summary=NULL,version=knowledge_summaries.version+1,next_attempt_at=now()+interval '2 seconds';
END $$;

SET LOCAL search_path=brain,pg_catalog;
