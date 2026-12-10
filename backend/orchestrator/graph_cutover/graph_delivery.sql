-- Generations close the gap between reading a context packet and committing
-- its derived output, including a revoke followed by a re-grant.
ALTER TABLE graph_nodes ADD COLUMN IF NOT EXISTS access_generation bigint NOT NULL DEFAULT 0;
CREATE OR REPLACE FUNCTION graph_bump_node_state() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF (OLD.retired_at,OLD.current_eligible,OLD.erased_at,OLD.merged_into) IS DISTINCT FROM
    (NEW.retired_at,NEW.current_eligible,NEW.erased_at,NEW.merged_into) THEN NEW.access_generation:=OLD.access_generation+1; END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_node_state BEFORE UPDATE OF retired_at,current_eligible,erased_at,merged_into ON graph_nodes
 FOR EACH ROW EXECUTE FUNCTION graph_bump_node_state();
CREATE OR REPLACE FUNCTION graph_bump_grant() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF TG_OP='UPDATE' OR TG_OP='DELETE' THEN UPDATE graph_nodes SET access_generation=access_generation+1 WHERE node_id=OLD.node_id; END IF;
 IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND NEW.node_id<>OLD.node_id) THEN UPDATE graph_nodes SET access_generation=access_generation+1 WHERE node_id=NEW.node_id; END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_grant_generation AFTER INSERT OR UPDATE OR DELETE ON graph_read_grants FOR EACH ROW EXECUTE FUNCTION graph_bump_grant();
CREATE OR REPLACE FUNCTION graph_bump_version_node() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 UPDATE graph_nodes SET access_generation=access_generation+1 WHERE node_id=NEW.assertion_id;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_claim_generation AFTER INSERT OR UPDATE OF replaced_at ON graph_assertion_versions
 FOR EACH ROW EXECUTE FUNCTION graph_bump_version_node();
CREATE OR REPLACE FUNCTION graph_bump_archive_access() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF NEW.change_kind='message_access' THEN UPDATE graph_nodes SET access_generation=access_generation+1 WHERE node_id=NEW.subject_id; END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_access_generation AFTER INSERT ON graph_changes FOR EACH ROW EXECUTE FUNCTION graph_bump_archive_access();
CREATE OR REPLACE FUNCTION graph_packet_manifest(roots bigint[]) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 WITH RECURSIVE inputs(id) AS (
   SELECT unnest(roots) UNION SELECT d.input_id FROM inputs i CROSS JOIN LATERAL
   (SELECT input_id FROM graph_direct_inputs WHERE dependent_id=i.id OFFSET 0) d
 )
 SELECT CASE WHEN cardinality(roots) BETWEEN 1 AND 100 AND graph_can_read_nodes(roots)
   AND NOT EXISTS(SELECT FROM inputs i JOIN graph_assertion_versions v ON v.assertion_id=i.id
      WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL AND NOT graph_premises_current(v.assertion_id,v.version))
 THEN (SELECT jsonb_agg(jsonb_build_array(n.node_id,n.access_generation) ORDER BY n.node_id) FROM inputs JOIN graph_nodes n ON n.node_id=id)
 END
$$;
CREATE OR REPLACE FUNCTION graph_validate_packet(roots bigint[],manifest jsonb) RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE pair jsonb; current_version bigint;
BEGIN
 IF jsonb_typeof(manifest) IS DISTINCT FROM 'array' OR cardinality(roots) NOT BETWEEN 1 AND 100 THEN RETURN false; END IF;
 -- Canonical order prevents two publications from acquiring basis locks in opposite order.
 FOR pair IN SELECT value FROM jsonb_array_elements(manifest) ORDER BY (value->>0)::bigint LOOP
   SELECT access_generation INTO current_version FROM graph_nodes WHERE node_id=(pair->>0)::bigint FOR SHARE;
   IF current_version IS DISTINCT FROM (pair->>1)::bigint THEN RETURN false; END IF;
 END LOOP;
 RETURN graph_packet_manifest(roots) IS NOT DISTINCT FROM manifest;
END $$;
ALTER TABLE graph_change_deliveries ADD COLUMN IF NOT EXISTS lease_token uuid,
 ADD COLUMN IF NOT EXISTS lease_until timestamptz, ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0,
 ADD COLUMN IF NOT EXISTS retry_after timestamptz NOT NULL DEFAULT '-infinity';
CREATE OR REPLACE FUNCTION graph_claim_deliveries(worker text,batch integer,token uuid,seconds integer)
RETURNS TABLE(change_id bigint) LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF worker IS NULL OR batch IS NULL OR seconds IS NULL OR token IS NULL OR batch NOT BETWEEN 1 AND 100 OR seconds NOT BETWEEN 1 AND 300 OR worker='saved_wait_review'
 THEN RAISE EXCEPTION 'Invalid delivery claim' USING ERRCODE='22023'; END IF;
 RETURN QUERY WITH ready AS (SELECT d.change_id FROM graph_change_deliveries d WHERE d.consumer=worker
   AND d.acknowledged_at IS NULL AND d.retry_after<=clock_timestamp() AND (d.lease_until IS NULL OR d.lease_until<=clock_timestamp())
   ORDER BY d.change_id LIMIT batch FOR UPDATE OF d SKIP LOCKED)
 UPDATE graph_change_deliveries d SET lease_token=token,lease_until=clock_timestamp()+make_interval(secs=>seconds),attempts=attempts+1
 FROM ready r WHERE d.consumer=worker AND d.change_id=r.change_id RETURNING d.change_id;
END $$;
CREATE OR REPLACE FUNCTION graph_finish_delivery(worker text,delivery bigint,token uuid,succeeded boolean) RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 UPDATE graph_change_deliveries SET lease_token=NULL,lease_until=NULL,
   acknowledged_at=CASE WHEN succeeded THEN clock_timestamp() END,
   retry_after=CASE WHEN succeeded THEN retry_after ELSE clock_timestamp()+make_interval(secs=>least(attempts*5,300)) END
 WHERE consumer=worker AND change_id=delivery AND lease_token=token AND lease_until>clock_timestamp() AND acknowledged_at IS NULL;
 RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION graph_packet_manifest(bigint[]),graph_validate_packet(bigint[],jsonb),graph_claim_deliveries(text,integer,uuid,integer),
 graph_finish_delivery(text,bigint,uuid,boolean) FROM PUBLIC;

ALTER TABLE graph_changes DROP CONSTRAINT graph_change_basis;
ALTER TABLE graph_changes ADD CONSTRAINT graph_change_basis CHECK(
 CASE WHEN change_kind IN ('message_revision','message_withheld','message_access','reply_added','reply_removed',
  'thread_parent_added','thread_parent_removed','access_changed','source_changed','node_retired','task_action','workflow_decision')
 THEN assertion_id IS NULL AND assertion_version IS NULL
 ELSE assertion_id IS NOT NULL AND assertion_version IS NOT NULL AND new_object_id IS NOT NULL END);
CREATE OR REPLACE FUNCTION graph_publish_access_change() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF current_setting('brain.graph_backfill',true)='on' THEN RETURN NULL; END IF;
 INSERT INTO graph_changes(actor_scope,subject_id,change_kind,changed_at)
 VALUES(NEW.scope_id,NEW.node_id,CASE WHEN OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL THEN 'node_retired'
    WHEN NEW.kind='source_revision' AND NEW.current_eligible IS DISTINCT FROM OLD.current_eligible THEN 'source_changed'
    ELSE 'access_changed' END,clock_timestamp());
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_publish_node_access AFTER UPDATE OF access_generation,retired_at,current_eligible,erased_at,merged_into ON graph_nodes
 FOR EACH ROW WHEN(NEW.access_generation<>OLD.access_generation) EXECUTE FUNCTION graph_publish_access_change();
LOCK TABLE graph_changes IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO graph_change_consumers VALUES('summary_invalidation',ARRAY['access_changed','node_retired','source_changed','message_access','message_withheld','claim_changed'])
 ON CONFLICT(consumer) DO UPDATE SET kinds=EXCLUDED.kinds;
INSERT INTO graph_change_deliveries(consumer,change_id) SELECT c.consumer,g.change_id FROM graph_changes g JOIN graph_change_consumers c
 ON c.consumer='summary_invalidation' AND g.change_kind=ANY(c.kinds) ON CONFLICT DO NOTHING;
-- The small trusted maintenance effect contains no source text. A consumer
-- can invalidate only previously published summaries whose own input closure
-- contains the changed node. Rebuild uses the summary owner's current grants.
CREATE OR REPLACE FUNCTION graph_invalidate_summaries(delivery bigint,token uuid) RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE changed bigint;
BEGIN
 SELECT x.subject_id INTO changed FROM graph_changes x JOIN graph_change_deliveries d USING(change_id)
  WHERE x.change_id=delivery AND d.consumer='summary_invalidation' AND d.lease_token=token AND d.lease_until>clock_timestamp() AND d.acknowledged_at IS NULL FOR UPDATE OF d;
 IF NOT FOUND THEN RETURN false; END IF;
 WITH RECURSIVE dependent(id) AS (
   SELECT changed UNION SELECT i.dependent_id FROM dependent d JOIN graph_direct_inputs i ON i.input_id=d.id
 ), hit AS (SELECT p.user_email,p.subject_node,p.summary_version FROM graph_summary_pins p JOIN dependent d ON d.id=p.assertion_id)
 UPDATE knowledge_summaries q SET version=version+1,summary=NULL,next_attempt_at=clock_timestamp()
 WHERE q.version=q.rendered_version AND EXISTS(SELECT FROM hit WHERE (hit.user_email,hit.subject_node,hit.summary_version)=(q.user_email,q.subject_node,q.version));
 IF NOT graph_finish_delivery('summary_invalidation',delivery,token,true) THEN RAISE EXCEPTION 'Delivery lease expired' USING ERRCODE='40001'; END IF;
 RETURN true;
END $$;
REVOKE ALL ON FUNCTION graph_invalidate_summaries(bigint,uuid),graph_publish_access_change() FROM PUBLIC;

-- Pin-set changes serialize with packet publication, including remove/re-add
-- of the same dependency while a model is reasoning outside PostgreSQL.
CREATE OR REPLACE FUNCTION graph_basis_changed() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE prior bigint; following bigint;
BEGIN
 IF TG_OP<>'INSERT' THEN prior:=(to_jsonb(OLD)->>TG_ARGV[0])::bigint; END IF;
 IF TG_OP<>'DELETE' THEN following:=(to_jsonb(NEW)->>TG_ARGV[0])::bigint; END IF;
 UPDATE graph_nodes SET access_generation=access_generation+1 WHERE node_id IN(prior,following);
 RETURN NULL;
END $$;
DO $$ DECLARE r record; BEGIN
 FOR r IN SELECT * FROM (VALUES ('graph_version_inputs','assertion_id'),('graph_required_inputs','dependent_id'),
   ('graph_participants','assertion_id'),('graph_citations','assertion_id'),('graph_record_citations','record_id'),
   ('graph_structure','basis_id'),('graph_proposal_targets','proposal_node')) f(relation,id) LOOP
   EXECUTE format('CREATE OR REPLACE TRIGGER graph_basis_changed AFTER INSERT OR UPDATE OR DELETE ON %I
     FOR EACH ROW EXECUTE FUNCTION graph_basis_changed(%L)',r.relation,r.id);
 END LOOP;
END $$;
CREATE OR REPLACE FUNCTION graph_record_change() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE source bigint:=(to_jsonb(NEW)->>TG_ARGV[0])::bigint;
BEGIN
 IF current_setting('brain.graph_backfill',true) IS DISTINCT FROM 'on' THEN
  INSERT INTO graph_changes(actor_scope,subject_id,change_kind,changed_at)
    SELECT scope_id,node_id,TG_ARGV[1],clock_timestamp() FROM graph_nodes WHERE node_id=source;
 END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_task_action_changed AFTER INSERT ON graph_task_actions
 FOR EACH ROW EXECUTE FUNCTION graph_record_change('action_id','task_action');
CREATE OR REPLACE TRIGGER graph_workflow_decision_changed AFTER INSERT OR UPDATE OF replaced_at ON graph_proposal_decisions
 FOR EACH ROW EXECUTE FUNCTION graph_record_change('decision_node','workflow_decision');
