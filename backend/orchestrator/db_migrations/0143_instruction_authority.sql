-- A claim is soft unless its owner explicitly grants it standing authority.
SET LOCAL search_path=brain_graph,brain,public,pg_catalog;
CREATE TABLE graph_instructions (
    knowledge_id text PRIMARY KEY REFERENCES graph_claim_keys ON DELETE CASCADE,
    user_email text NOT NULL,
    rule_id text NOT NULL UNIQUE,
    rule_type text NOT NULL,
    rule_scope text[] NOT NULL,
    rule_payload jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX graph_instructions_owner ON graph_instructions(user_email);
ALTER TABLE graph_instructions ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_instructions ON graph_instructions TO brain_personal
    USING (user_email=current_setting('brain.graph_viewer',true));
GRANT SELECT,INSERT,UPDATE,DELETE ON graph_instructions TO brain_personal;

-- The authoritative text and its history live on the claim, never in the grant.
CREATE VIEW graph_active_rules WITH (security_barrier=true) AS
 SELECT i.user_email,i.rule_id AS fact_id,k.statement AS content,k.importance,
        'hard_rule'::text AS fact_mode,i.rule_type,i.rule_scope,i.rule_payload,
        k.source_thread_id,k.created_at,i.updated_at,k.knowledge_id
 FROM graph_instructions i CROSS JOIN LATERAL (
     SELECT * FROM graph_knowledge_items WHERE knowledge_id=i.knowledge_id OFFSET 0
 ) k WHERE i.user_email=current_setting('brain.graph_viewer',true) AND k.user_email=i.user_email
   AND k.deleted_at IS NULL AND k.status='current'
   AND (k.valid_until IS NULL OR k.valid_until>now()) AND (k.valid_from IS NULL OR k.valid_from<=now());
GRANT SELECT ON graph_active_rules TO brain_personal;

CREATE FUNCTION graph_create_instruction_claim(ident text,body text,weight integer,thread text,
    created timestamptz,modified timestamptz) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor text:=current_setting('brain.graph_viewer'); sid bigint;
BEGIN
 PERFORM intelligence_store_source('manual_fact',ident,actor,
     jsonb_build_object('text',body,'sent_at',modified,'instruction',true));
 SELECT source_id INTO STRICT sid FROM intelligence_sources
   WHERE owner_email=actor AND kind='manual_fact' AND entity_id=ident ORDER BY source_id DESC LIMIT 1;
 PERFORM graph_store_claim(ident,NULL,jsonb_build_object('subject_ref','self','predicate','instruction.'||ident,
     'statement',body,'status','current','category','preference','manual',true,'importance',weight,
     'source_thread_id',thread,'created_at',created,'updated_at',modified),ARRAY[]::text[],
     jsonb_build_array(jsonb_build_object('source_id',sid,'part',0,'quote',body,'kind','manual_fact',
         'entity_id',ident,'sent_at',modified)));
END $$;
REVOKE ALL ON FUNCTION graph_create_instruction_claim FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph_create_instruction_claim TO brain_personal;

LOCK TABLE brain.user_facts IN ACCESS EXCLUSIVE MODE;
DO $$
DECLARE r record; ident text;
BEGIN
 FOR r IN SELECT * FROM brain.user_facts WHERE fact_mode='hard_rule' LOOP
    PERFORM set_config('brain.graph_viewer',r.user_email,true);
    ident:='instruction_'||gen_random_uuid()::text;
    PERFORM graph_create_instruction_claim(ident,r.content,r.importance,r.source_thread_id,r.created_at,r.updated_at);
    INSERT INTO graph_instructions VALUES(ident,r.user_email,r.fact_id,coalesce(r.rule_type,'instruction'),
       coalesce(r.rule_scope,'{}'),coalesce(r.rule_payload,'{}'),r.updated_at);
    IF NOT EXISTS(SELECT FROM graph_active_rules WHERE fact_id=r.fact_id AND content=r.content
       AND user_email=r.user_email) THEN RAISE EXCEPTION 'Instruction migration mismatch'; END IF;
 END LOOP;
END $$;
-- Retain a rollback snapshot. Old processes cannot silently write stale rules.
CREATE FUNCTION reject_legacy_rule_write() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Instructions moved to graph claims'; END $$;
CREATE TRIGGER retired_rules BEFORE INSERT OR UPDATE OR DELETE ON brain.user_facts
    FOR EACH ROW EXECUTE FUNCTION reject_legacy_rule_write();
