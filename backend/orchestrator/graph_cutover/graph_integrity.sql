-- Enforce non-overlap even when writers race. Use only the private schema
-- for a new extension install on the copy; preinstalled operator classes work too.
CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA graph_core_rehearsal;
ALTER TABLE graph_assertion_versions ADD CONSTRAINT graph_single_slot
 EXCLUDE USING gist(predicate WITH =,subject_id WITH =,valid_during WITH &&)
 WHERE (predicate IN ('ASSIGNED_TO','AT_PLACE','RESOLVES_TO') AND status='accepted' AND replaced_at IS NULL AND NOT archived_snapshot)
 DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE graph_assertion_versions ADD CONSTRAINT graph_membership_slot
 EXCLUDE USING gist(scope_id WITH =,predicate WITH =,subject_id WITH =,object_id WITH =,valid_during WITH &&)
 WHERE (predicate IN ('IN_PROJECT','WORKS_ON','USES') AND status='accepted' AND replaced_at IS NULL AND NOT archived_snapshot)
 DEFERRABLE INITIALLY DEFERRED;
CREATE OR REPLACE FUNCTION graph_validate_assertion() RETURNS trigger LANGUAGE plpgsql SET search_path=graph_core_rehearsal,pg_catalog AS $$
DECLARE aid bigint;
BEGIN
 aid:=CASE WHEN TG_OP='DELETE' THEN OLD.assertion_id ELSE NEW.assertion_id END;
 IF EXISTS(SELECT FROM graph_assertions WHERE assertion_id=aid) AND
  (SELECT count(*) FROM graph_assertion_versions WHERE assertion_id=aid AND replaced_at IS NULL AND NOT archived_snapshot)<>1 THEN
   RAISE EXCEPTION 'Assertion needs one head' USING ERRCODE='23514';
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER graph_assertion_head AFTER INSERT OR UPDATE ON graph_assertions
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION graph_validate_assertion();
CREATE CONSTRAINT TRIGGER graph_version_head AFTER INSERT OR UPDATE OR DELETE ON graph_assertion_versions
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION graph_validate_assertion();

CREATE OR REPLACE FUNCTION graph_check_domain_endpoints() RETURNS trigger LANGUAGE plpgsql SET search_path=graph_core_rehearsal,pg_catalog AS $$
BEGIN
 IF NEW.predicate IN ('ASSIGNED_TO','IN_PROJECT','WORKS_ON','USES') AND EXISTS (
  SELECT FROM graph_assertion_versions v WHERE v.assertion_id=NEW.assertion_id AND v.version<>NEW.version
  AND (v.subject_id,v.object_id) IS DISTINCT FROM (NEW.subject_id,NEW.object_id)) THEN
  RAISE EXCEPTION 'Episode endpoints must stay fixed' USING ERRCODE='23514';
 END IF;
 IF NEW.predicate IN ('IN_PROJECT','AT_PLACE') AND NOT EXISTS (
   SELECT FROM graph_nodes n WHERE n.scope_id=NEW.scope_id AND n.node_id=CASE NEW.predicate WHEN 'IN_PROJECT' THEN NEW.object_id ELSE NEW.subject_id END)
 OR (NEW.predicate='PICTURES' AND NOT EXISTS(SELECT FROM graph_assertions a WHERE a.assertion_id=NEW.subject_id AND a.predicate='ATTACHED_ASSET')) THEN
  RAISE EXCEPTION 'Invalid domain authority or attachment' USING ERRCODE='23514';
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER graph_domain_endpoints AFTER INSERT OR UPDATE ON graph_assertion_versions
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION graph_check_domain_endpoints();
