DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_attribute WHERE attrelid='graph_nodes'::regclass AND attname='created_at' AND NOT attisdropped) THEN
   EXECUTE format('ALTER TABLE graph_nodes ADD COLUMN created_at timestamptz NOT NULL DEFAULT %L',(SELECT observed_at FROM graph_baseline));
 END IF;
END $$;
ALTER TABLE graph_nodes ADD COLUMN IF NOT EXISTS merged_into bigint REFERENCES graph_nodes,
 ADD COLUMN IF NOT EXISTS erased_at timestamptz;
ALTER TABLE graph_nodes ALTER COLUMN created_at SET DEFAULT transaction_timestamp(), ALTER COLUMN created_at SET NOT NULL;
-- A receipt or explanation authorizes the exact historical version and all its
-- evidence using current grants. Versions of other assertions can be pinned
-- without consulting their current conclusions.
CREATE TABLE IF NOT EXISTS graph_version_inputs (
    assertion_id bigint, version integer, input_id bigint, input_version integer,
    role text NOT NULL CHECK(role IN ('premise','supports','contradicts','supersedes')),
    PRIMARY KEY(assertion_id,version,input_id,input_version,role),
    FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions,
    FOREIGN KEY(input_id,input_version) REFERENCES graph_assertion_versions,
    CHECK(assertion_id<>input_id)
);
CREATE INDEX IF NOT EXISTS graph_version_input_reverse ON graph_version_inputs(input_id,input_version);
-- A dependency cycle is invalid even if inserted by two concurrent transactions.
-- Updating a common row also creates a serialization conflict under repeatable read.
CREATE TABLE IF NOT EXISTS graph_premise_serial (
    singleton boolean PRIMARY KEY CHECK(singleton), generation bigint NOT NULL
);
INSERT INTO graph_premise_serial VALUES(true,0) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION graph_check_premise_cycle() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF NEW.role NOT IN ('premise','supports') THEN RETURN NEW; END IF;
 UPDATE graph_premise_serial SET generation=generation+1 WHERE singleton;
 IF EXISTS(WITH RECURSIVE reachable(id,v) AS (
   SELECT NEW.input_id,NEW.input_version
   UNION SELECT p.input_id,p.input_version FROM reachable r JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(r.id,r.v) AND p.role IN ('premise','supports')
 ) SELECT FROM reachable WHERE (id,v)=(NEW.assertion_id,NEW.version)) THEN
     RAISE EXCEPTION 'Cyclic premise' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_premise_cycle BEFORE INSERT OR UPDATE ON graph_version_inputs
 FOR EACH ROW EXECUTE FUNCTION graph_check_premise_cycle();

-- Trusted service context only. A missing or unrecognized viewer sees no edges.
-- Follow the indexed basis of the requested edge, including private
-- sources behind an otherwise shared record and the basis of an attachment tag.
-- Explicit premise pins may augment the authoritative endpoints and citations.
CREATE OR REPLACE VIEW graph_direct_inputs AS
 WITH RECURSIVE pins(root_id,id,v) AS (
   SELECT p.assertion_id,p.input_id,p.input_version FROM graph_version_inputs p
   JOIN graph_assertion_versions head USING(assertion_id,version) WHERE head.replaced_at IS NULL AND NOT head.archived_snapshot
   UNION SELECT base.root_id,p.input_id,p.input_version FROM pins base JOIN graph_version_inputs p
   ON (p.assertion_id,p.version)=(base.id,base.v)
 )
 SELECT root_id AS dependent_id,id AS input_id FROM pins
 UNION ALL SELECT p.root_id,refs.id FROM pins p JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(p.id,p.v)
 CROSS JOIN LATERAL (VALUES (v.subject_id),(v.object_id)) refs(id) WHERE refs.id IS NOT NULL
 UNION ALL SELECT p.root_id,c.source_id FROM pins p JOIN graph_citations c ON (c.assertion_id,c.version)=(p.id,p.v)
 UNION ALL SELECT p.root_id,c.node_id FROM pins p JOIN graph_participants c ON (c.assertion_id,c.version)=(p.id,p.v)
 UNION ALL SELECT dependent_id,input_id FROM graph_required_inputs
 UNION ALL SELECT assertion_id,subject_id FROM graph_assertion_versions WHERE NOT archived_snapshot AND replaced_at IS NULL AND subject_id IS NOT NULL
 UNION ALL SELECT assertion_id,object_id FROM graph_assertion_versions WHERE NOT archived_snapshot AND replaced_at IS NULL AND object_id IS NOT NULL
 UNION ALL SELECT p.assertion_id,p.node_id FROM graph_participants p JOIN graph_assertion_versions v USING(assertion_id,version)
 WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL
 UNION ALL SELECT c.assertion_id,c.source_id FROM graph_citations c JOIN graph_assertion_versions v USING(assertion_id,version)
 WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL
 UNION ALL SELECT c.record_id,c.source_id FROM graph_record_citations c
 JOIN graph_nodes n ON n.node_id=c.record_id WHERE n.kind IN ('task_action','intelligence_proposal','workflow_decision')
 UNION ALL SELECT basis_id,object_id FROM graph_structure WHERE predicate IN
 ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD','REVISION_OF','DELIVERED_IN','ACTION_ON');
-- The offline foundation has no live messenger projection until its cutover step.
DO $$ BEGIN
 IF to_regclass('graph_messenger_denials') IS NULL THEN
    CREATE VIEW graph_messenger_denials AS SELECT NULL::bigint AS node_id WHERE false;
 END IF;
 IF to_regclass('graph_wait_denials') IS NULL THEN
    CREATE VIEW graph_wait_denials AS SELECT NULL::bigint AS node_id WHERE false;
 END IF;
END $$;
-- Group management resolves the owner's self-contact by email. Ambiguous
-- self identities cannot establish authority to see a group or its members.
CREATE OR REPLACE VIEW graph_group_denials AS
 SELECT o.node_id FROM graph_node_origins o JOIN brain.contact_groups g ON o.relation='contact_groups' AND o.row_key=jsonb_build_array(g.group_id)
 WHERE NOT EXISTS(SELECT FROM brain.contacts c WHERE c.contact_id=g.owner_contact_id
    AND lower(current_setting('brain.graph_viewer',true))=ANY(c.emails)
    AND NOT EXISTS(SELECT FROM brain.contacts other WHERE other.contact_id<>c.contact_id AND lower(current_setting('brain.graph_viewer',true))=ANY(other.emails)));
CREATE OR REPLACE FUNCTION graph_hold_denies(target bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT false $$;
CREATE OR REPLACE FUNCTION graph_can_read_nodes(roots bigint[]) RETURNS boolean
LANGUAGE sql STABLE STRICT SET jit=off SET search_path=graph_core_rehearsal,pg_catalog AS $$
 WITH RECURSIVE viewer AS (
  SELECT scope_id FROM graph_scopes WHERE owner_email=nullif(current_setting('brain.graph_viewer',true),'')
 ), required(id) AS (
  SELECT DISTINCT unnest(roots)
  UNION SELECT d.input_id FROM required r CROSS JOIN LATERAL (
    -- Read only this node's dependencies at each hop.
    SELECT i.input_id FROM graph_direct_inputs i WHERE i.dependent_id=r.id OFFSET 0
  ) d
 )
 SELECT EXISTS(SELECT FROM viewer) AND NOT EXISTS (
   SELECT FROM required r LEFT JOIN graph_nodes n ON n.node_id=r.id
   WHERE graph_hold_denies(r.id) OR EXISTS(SELECT FROM graph_group_denials d WHERE d.node_id=r.id OFFSET 0) OR EXISTS(SELECT FROM graph_messenger_denials d WHERE d.node_id=r.id OFFSET 0) OR EXISTS(SELECT FROM graph_wait_denials d WHERE d.node_id=r.id OFFSET 0) OR n.node_id IS NULL OR n.erased_at IS NOT NULL OR n.retired_at IS NOT NULL OR NOT n.current_eligible
      OR NOT EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes s ON s.scope_id=g.audience_scope
          WHERE g.node_id=r.id AND (s.owner_email IS NULL OR s.scope_id IN (SELECT scope_id FROM viewer))))
$$;
CREATE OR REPLACE FUNCTION graph_premises_current(aid bigint,ver integer) RETURNS boolean
LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 WITH RECURSIVE inputs(id,v) AS (
   SELECT p.input_id,p.input_version FROM graph_version_inputs p
    WHERE (p.assertion_id,p.version)=(aid,ver) AND p.role IN ('premise','supports')
   UNION SELECT p.input_id,p.input_version FROM inputs i JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(i.id,i.v) AND p.role IN ('premise','supports')
 )
 SELECT NOT EXISTS(SELECT FROM inputs i JOIN graph_assertion_versions x ON (x.assertion_id,x.version)=(i.id,i.v)
   WHERE x.archived_snapshot OR x.replaced_at IS NOT NULL OR x.status<>'accepted'
     OR (x.valid_during IS NOT NULL AND NOT x.valid_during @> coalesce(x.occurrence_at,statement_timestamp())))
 AND NOT EXISTS(
   SELECT FROM (SELECT aid AS id,ver AS v UNION SELECT id,v FROM inputs) basis
   JOIN graph_version_inputs challenge ON (challenge.input_id,challenge.input_version)=(basis.id,basis.v)
   JOIN graph_assertion_versions active ON (active.assertion_id,active.version)=(challenge.assertion_id,challenge.version)
   WHERE challenge.role='contradicts' AND NOT active.archived_snapshot AND active.replaced_at IS NULL
     AND active.status='accepted' AND active.recorded_at<=statement_timestamp()
     AND (active.valid_during IS NULL OR active.valid_during @> coalesce(active.occurrence_at,statement_timestamp()))
     AND graph_can_read_nodes(ARRAY[active.assertion_id])
 )
$$;
-- Domain projections can constrain the indexed assertion head before following its evidence.
CREATE OR REPLACE VIEW graph_binary_heads AS SELECT v.* FROM graph_assertion_versions v WHERE NOT v.archived_snapshot AND v.replaced_at IS NULL
    AND v.recorded_at<=statement_timestamp() AND v.status='accepted' AND v.shape='binary'
    AND v.valid_during @> coalesce(v.occurrence_at,statement_timestamp());
CREATE OR REPLACE VIEW graph_readable_binary WITH (security_barrier=true) AS
 SELECT v.*,v.assertion_id AS basis_id,v.version AS basis_version FROM graph_binary_heads v
 WHERE graph_premises_current(v.assertion_id,v.version) AND graph_can_read_nodes(ARRAY[v.assertion_id,v.subject_id,v.object_id]);
CREATE OR REPLACE VIEW graph_edges WITH (security_barrier=true) AS
 WITH steps AS (
  SELECT v.subject_id,v.predicate,v.object_id,v.assertion_id AS basis_id,v.version AS basis_version,NULL::text AS participant_role
  FROM graph_binary_heads v
  UNION ALL
  SELECT s.subject_id,s.predicate,s.object_id,s.basis_id,NULL::integer,NULL::text FROM graph_structure s
  UNION ALL
  SELECT p.assertion_id,'ABOUT_SUBJECT',p.node_id,p.assertion_id,p.version,p.role FROM graph_participants p
  JOIN graph_assertion_versions v USING(assertion_id,version)
  WHERE v.status='accepted' AND NOT v.archived_snapshot AND v.replaced_at IS NULL
    AND v.recorded_at<=statement_timestamp() AND (v.valid_during IS NULL OR v.valid_during @> statement_timestamp())
  UNION ALL
  SELECT c.assertion_id,'CITES',c.source_id,c.assertion_id,c.version,NULL::text FROM graph_citations c
  JOIN graph_assertion_versions v USING(assertion_id,version)
  WHERE v.status='accepted' AND NOT v.archived_snapshot AND v.replaced_at IS NULL
    AND v.recorded_at<=statement_timestamp() AND (v.valid_during IS NULL OR v.valid_during @> statement_timestamp())
  UNION ALL
  SELECT DISTINCT c.record_id,'CITES',c.source_id,c.record_id,NULL::integer,NULL::text FROM graph_record_citations c
  JOIN graph_nodes n ON n.node_id=c.record_id WHERE n.kind<>'workflow_decision'
 )
 SELECT steps.subject_id,steps.predicate,steps.object_id,steps.basis_id,steps.basis_version,catalog.inverse_name,catalog.is_symmetric,
        CASE WHEN v.shape='binary' THEN v.qualifiers->>'subject_role' END AS subject_role,
        CASE WHEN steps.predicate='ABOUT_SUBJECT' THEN steps.participant_role
             WHEN v.shape='binary' THEN v.qualifiers->>'object_role' END AS object_role
 FROM steps JOIN graph_predicates catalog ON catalog.predicate=steps.predicate
 LEFT JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(steps.basis_id,steps.basis_version)
 WHERE EXISTS (SELECT FROM graph_scopes WHERE owner_email=nullif(current_setting('brain.graph_viewer',true),''))
 AND (steps.basis_version IS NULL OR graph_premises_current(steps.basis_id,steps.basis_version))
 AND graph_can_read_nodes(ARRAY[steps.basis_id,steps.subject_id,steps.object_id]);

-- Retained identity can explain an earlier relationship even after the
-- native contact or place is gone. Check today's grants at both ends.
CREATE OR REPLACE FUNCTION graph_retained_identity(id bigint) RETURNS boolean LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 SELECT EXISTS(SELECT FROM graph_nodes n JOIN graph_read_grants g USING(node_id) JOIN graph_scopes s ON s.scope_id=g.audience_scope
   WHERE n.node_id=id AND n.erased_at IS NULL AND (s.owner_email IS NULL OR s.owner_email=current_setting('brain.graph_viewer',true))
     AND EXISTS(SELECT FROM graph_scopes actor WHERE actor.owner_email=current_setting('brain.graph_viewer',true))
     AND n.kind IN ('contact','place') AND n.retired_at IS NOT NULL)
$$;
CREATE OR REPLACE FUNCTION graph_resolve_node(id bigint,known_at timestamptz)
RETURNS bigint LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 WITH RECURSIVE chain(n,path) AS (
    SELECT node_id,ARRAY[node_id] FROM graph_nodes WHERE node_id=id AND erased_at IS NULL
      AND (graph_can_read_nodes(ARRAY[node_id]) OR graph_retained_identity(node_id))
    UNION ALL SELECT next.node_id,path||next.node_id FROM chain JOIN graph_nodes prev ON prev.node_id=chain.n
       JOIN graph_nodes next ON next.node_id=prev.merged_into WHERE prev.retired_at<=known_at AND NOT next.node_id=ANY(path)
       AND next.erased_at IS NULL AND (graph_can_read_nodes(ARRAY[next.node_id]) OR graph_retained_identity(next.node_id))
 ) SELECT n FROM chain JOIN graph_nodes last ON last.node_id=n
   WHERE last.retired_at IS NULL OR last.retired_at>known_at ORDER BY cardinality(path) DESC LIMIT 1
$$;
CREATE OR REPLACE FUNCTION graph_can_read_version(aid bigint, ver integer) RETURNS boolean
LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 WITH RECURSIVE needed(id,v) AS (
   SELECT aid,ver
   UNION SELECT p.input_id,p.input_version FROM needed n JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(n.id,n.v)
 ), versions AS (
   SELECT a.* FROM needed n JOIN graph_assertion_versions a ON (a.assertion_id,a.version)=(n.id,n.v)
 ), authorities AS (
   SELECT scope_id FROM graph_scopes WHERE owner_email=nullif(current_setting('brain.graph_viewer',true),'')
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
     AND (s.owner_email IS NULL OR g.audience_scope IN(SELECT scope_id FROM authorities))))
 AND NOT EXISTS(SELECT FROM roots WHERE NOT (graph_can_read_nodes(ARRAY[id]) OR graph_retained_identity(id)))
$$;
CREATE OR REPLACE FUNCTION graph_edges_at(start_node bigint, world_at timestamptz, known_at timestamptz)
RETURNS TABLE(subject_id bigint,predicate text,object_id bigint,basis_id bigint,basis_version integer,valid_during tstzrange)
LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 WITH RECURSIVE endpoint(id) AS (
   SELECT graph_resolve_node(start_node,known_at)
   UNION
   SELECT old.node_id FROM endpoint e JOIN graph_nodes old ON old.merged_into=e.id
    WHERE old.retired_at<=known_at AND graph_retained_identity(old.node_id)
 ), incident AS (
   SELECT v.assertion_id,v.version FROM endpoint e JOIN graph_assertion_versions v ON v.subject_id=e.id
   UNION SELECT v.assertion_id,v.version FROM endpoint e JOIN graph_assertion_versions v ON v.object_id=e.id
 )
 SELECT v.subject_id,v.predicate,v.object_id,v.assertion_id,v.version,v.valid_during
 FROM incident JOIN graph_assertion_versions v USING(assertion_id,version)
 WHERE v.shape='binary' AND NOT v.archived_snapshot AND v.status='accepted'
   AND v.recorded_at<=known_at AND (v.replaced_at IS NULL OR v.replaced_at>known_at)
   AND NOT EXISTS(SELECT FROM graph_nodes n WHERE n.node_id IN (v.subject_id,v.object_id)
       AND n.retired_at<=known_at AND n.retired_at<=world_at AND graph_resolve_node(n.node_id,known_at) IS NULL)
   AND v.valid_during @> world_at AND graph_can_read_version(v.assertion_id,v.version)
$$;
CREATE OR REPLACE FUNCTION graph_explain(aid bigint,ver integer)
RETURNS TABLE(predicate text,subject_id bigint,object_id bigint,status text,recorded_at timestamptz,
 world_interval tstzrange,qualifiers jsonb,citations jsonb,premises jsonb)
LANGUAGE sql STABLE STRICT SET search_path FROM CURRENT AS $$
 SELECT v.predicate,v.subject_id,v.object_id,v.status,v.recorded_at,v.valid_during,
   (SELECT coalesce(jsonb_object_agg(k,val),'{}'::jsonb) FROM jsonb_each(v.qualifiers) e(k,val)
      WHERE k IN ('subject_role','object_role','origin','confidence','outcome','predicate','statement','inferred','inference_reason','applicable_at')),
   coalesce((SELECT jsonb_agg(jsonb_build_object('source',c.source_id,'passage',jsonb_strip_nulls(jsonb_build_object('quote',c.passage->'quote','sent_at',c.passage->'sent_at','effective_at',c.passage->'effective_at'))) ORDER BY ordinal)
      FROM graph_citations c WHERE (c.assertion_id,c.version)=(aid,ver)),'[]'::jsonb),
   coalesce((SELECT jsonb_agg(jsonb_build_object('id',p.input_id,'version',p.input_version,'role',p.role)
      ORDER BY p.input_id,p.input_version,p.role) FROM graph_version_inputs p
      WHERE (p.assertion_id,p.version)=(aid,ver)),'[]'::jsonb)
 FROM graph_assertion_versions v WHERE (v.assertion_id,v.version)=(aid,ver)
 AND graph_can_read_version(aid,ver)
$$;
REVOKE ALL ON FUNCTION graph_can_read_version(bigint,integer),graph_edges_at(bigint,timestamptz,timestamptz),
 graph_explain(bigint,integer) FROM PUBLIC;
