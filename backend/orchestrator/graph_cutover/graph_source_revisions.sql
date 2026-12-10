-- Messenger mutations carry provider-specific ordering in graph_sync_message.
-- Other evidence streams are immutable intelligence_sources observations.
CREATE OR REPLACE FUNCTION graph_sync_native_source() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE audience bigint; revision bigint; root bigint; origin_key jsonb; target graph_nodes; tab text; newest bigint;
BEGIN
 IF TG_OP='DELETE' THEN
   UPDATE graph_nodes n SET retired_at=clock_timestamp(),current_eligible=false FROM graph_node_origins o
    WHERE n.node_id=o.node_id AND o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(OLD.source_id::text);
   RETURN OLD;
 END IF;
 IF NEW.kind='message' THEN RETURN NEW; END IF;
 INSERT INTO graph_scopes(owner_email) VALUES(NEW.owner_email) ON CONFLICT DO NOTHING;
 SELECT scope_id INTO STRICT audience FROM graph_scopes WHERE owner_email IS NOT DISTINCT FROM NEW.owner_email;
 origin_key:=jsonb_build_array(NEW.owner_email,NEW.kind,NEW.entity_id);
 PERFORM pg_advisory_xact_lock(hashtextextended('source-root:'||origin_key::text,0));
 SELECT node_id INTO root FROM graph_node_origins WHERE relation='native_source_root' AND row_key=origin_key;
 IF root IS NULL THEN
   SELECT g.object_id INTO root FROM intelligence_sources s JOIN graph_node_origins o ON o.relation='intelligence_sources'
    AND o.row_key=jsonb_build_array(s.source_id::text) JOIN graph_structure g ON g.basis_id=o.node_id AND g.predicate='SOURCE_ROOT'
    WHERE s.owner_email IS NOT DISTINCT FROM NEW.owner_email AND (s.kind,s.entity_id)=(NEW.kind,NEW.entity_id) LIMIT 1;
   IF root IS NULL THEN root:=graph_new_node('source_root',audience); END IF;
   INSERT INTO graph_node_origins VALUES('native_source_root',origin_key,root);
 END IF;
 revision:=graph_archive_node('intelligence_sources',jsonb_build_array(NEW.source_id::text),'source_revision',audience);
 tab:=CASE NEW.kind WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents' WHEN 'chat' THEN 'conversation_messages'
   WHEN 'contact_note' THEN 'contacts' WHEN 'legacy_fact' THEN 'user_facts'
   WHEN 'manual_fact' THEN CASE WHEN NEW.payload ? 'contact_id' AND NOT NEW.payload ? 'origin' THEN 'contact_enrichment_proposals' END END;
 SELECT n.* INTO target FROM graph_node_origins o JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
  WHERE o.relation=tab AND o.row_key=jsonb_build_array(NEW.entity_id) AND n.retired_at IS NULL
   AND (n.scope_id=audience OR s.owner_email IS NULL);
 INSERT INTO graph_structure VALUES(revision,'SOURCE_ROOT',revision,'source_revision',root,'source_root') ON CONFLICT DO NOTHING;
 IF target.node_id IS NOT NULL THEN
   INSERT INTO graph_structure VALUES(revision,'SOURCE_RECORD',revision,'source_revision',target.node_id,target.kind) ON CONFLICT DO NOTHING;
   INSERT INTO graph_required_inputs VALUES(root,target.node_id) ON CONFLICT DO NOTHING;
 END IF;
 SELECT max(source_id) INTO newest FROM intelligence_sources WHERE kind=NEW.kind AND entity_id=NEW.entity_id
    AND owner_email IS NOT DISTINCT FROM NEW.owner_email;
 UPDATE graph_nodes n SET current_eligible=false FROM graph_structure g
 WHERE g.predicate='SOURCE_ROOT' AND g.object_id=root AND n.node_id=g.basis_id AND n.node_id<>revision AND n.current_eligible
  AND NEW.source_id=newest;
 UPDATE graph_nodes SET current_eligible=(NEW.source_id=newest AND (target.node_id IS NOT NULL OR (tab IS NULL AND NEW.kind='manual_fact'))
   AND NOT (coalesce(NEW.payload->>'deleted','')='true' OR coalesce(NEW.payload->>'excluded','')='true'
     OR coalesce(NEW.payload->>'evidence_origin','')='app_generated')) WHERE node_id=revision;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_native_source AFTER INSERT OR DELETE ON intelligence_sources FOR EACH ROW EXECUTE FUNCTION graph_sync_native_source();
REVOKE ALL ON FUNCTION graph_sync_native_source() FROM PUBLIC;
