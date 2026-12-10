-- A personal label may name a shared native entity or a concept with no
-- native record. Reusing the same spelling in another account grants nothing.
CREATE TABLE IF NOT EXISTS graph_subject_aliases (
 scope_id bigint REFERENCES graph_scopes, entity_ref text, node_id bigint NOT NULL REFERENCES graph_nodes,
 kind text NOT NULL,label text NOT NULL, PRIMARY KEY(scope_id,entity_ref)
);
CREATE INDEX IF NOT EXISTS graph_subject_names ON graph_subject_aliases(node_id);
INSERT INTO graph_subject_aliases
 SELECT s.scope_id,k.entity_ref,o.node_id,k.kind,k.label FROM knowledge_entities k
 JOIN graph_scopes s ON s.owner_email=k.user_email JOIN graph_node_origins o ON o.relation='knowledge_entities'
 AND o.row_key=jsonb_build_array(k.user_email,k.entity_ref)
 ON CONFLICT DO NOTHING;
CREATE OR REPLACE VIEW graph_knowledge_entities WITH (security_barrier=true) AS
 SELECT s.owner_email AS user_email,a.entity_ref,a.kind,a.label FROM graph_subject_aliases a JOIN graph_scopes s USING(scope_id)
 WHERE s.owner_email=current_setting('brain.graph_viewer',true) AND graph_can_read_nodes(ARRAY[a.node_id]);
CREATE OR REPLACE FUNCTION graph_resolve_subject(ref text) RETURNS bigint LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE scope bigint:=graph_task_actor(); result bigint; tab text; key_text text;
BEGIN
 SELECT node_id INTO result FROM graph_subject_aliases WHERE scope_id=scope AND entity_ref=ref;
 IF result IS NULL THEN
  IF ref IN ('self','general') THEN
   PERFORM 1 FROM graph_scopes WHERE scope_id=scope FOR UPDATE;
   SELECT node_id INTO result FROM graph_nodes WHERE scope_id=scope AND kind=CASE ref WHEN 'self' THEN 'principal' ELSE 'general' END AND retired_at IS NULL;
   IF result IS NULL AND ref='general' THEN result:=graph_new_node('general',scope); END IF;
  ELSE
   tab:=CASE split_part(ref,':',1) WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities'
    WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents' WHEN 'place' THEN 'places' WHEN 'project' THEN 'intelligence_projects' END;
   IF strpos(ref,':')>0 THEN
    key_text:=substr(ref,strpos(ref,':')+1);
    SELECT node_id INTO result FROM graph_node_origins WHERE relation=tab AND row_key=jsonb_build_array(key_text);
   END IF;
  END IF;
 END IF;
 IF result IS NULL OR NOT graph_can_read_nodes(ARRAY[result]) THEN RETURN NULL; END IF;
 RETURN result;
END $$;
CREATE OR REPLACE FUNCTION graph_subject_label(ref text,entity_kind text,display_label text,rename boolean DEFAULT false) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE scope bigint:=graph_task_actor(); target bigint;
BEGIN
 PERFORM 1 FROM graph_scopes WHERE scope_id=scope FOR UPDATE;
 target:=graph_resolve_subject(ref);
 IF target IS NULL AND ref LIKE 'entity:%' AND length(ref)>7 AND NOT rename
   AND NOT EXISTS(SELECT FROM graph_subject_aliases WHERE scope_id=scope AND entity_ref=ref) THEN
   target:=graph_new_node('concept',scope);
 END IF;
 IF target IS NULL THEN RAISE EXCEPTION 'Unavailable subject' USING ERRCODE='42501'; END IF;
 IF rename THEN
   UPDATE graph_subject_aliases SET label=display_label WHERE scope_id=scope AND entity_ref=ref AND node_id=target;
 ELSE
   INSERT INTO graph_subject_aliases VALUES(scope,ref,target,entity_kind,display_label) ON CONFLICT DO NOTHING;
 END IF;
END $$;
REVOKE ALL ON FUNCTION graph_resolve_subject(text),graph_subject_label(text,text,text,boolean) FROM PUBLIC;
