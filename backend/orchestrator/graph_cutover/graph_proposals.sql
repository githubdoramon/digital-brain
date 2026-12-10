-- A proposal can change its supporting, review, or resolution evidence independently.
-- Keep earlier sets addressable and preserve structured contact decisions separately.
INSERT INTO graph_node_kinds VALUES('workflow_decision') ON CONFLICT DO NOTHING;
INSERT INTO graph_endpoint_types VALUES('CITES','workflow_decision','source_revision') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS graph_proposal_decisions (
  decision_node bigint PRIMARY KEY REFERENCES graph_nodes,proposal_node bigint NOT NULL REFERENCES graph_nodes,
  role text NOT NULL CHECK(role IN ('evidence','review','resolution')),version integer NOT NULL CHECK(version>0),
  recorded_at timestamptz NOT NULL,replaced_at timestamptz,details jsonb,UNIQUE(proposal_node,role,version),
  CHECK(details IS NULL OR jsonb_typeof(details)='object')
);
CREATE UNIQUE INDEX IF NOT EXISTS graph_decision_head ON graph_proposal_decisions(proposal_node,role) WHERE replaced_at IS NULL;
-- A workflow decision always inherits the proposal's current audience. Its
-- citations belong to workflow review and are never ordinary accepted facts.
CREATE OR REPLACE FUNCTION graph_bind_proposal_decision() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 INSERT INTO graph_required_inputs VALUES(NEW.decision_node,NEW.proposal_node) ON CONFLICT DO NOTHING;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_decision_scope AFTER INSERT ON graph_proposal_decisions
 FOR EACH ROW EXECUTE FUNCTION graph_bind_proposal_decision();
-- A proposal's accepted object has one typed identity. An unresolved legacy
-- address survives only in the restricted conversion receipt.
CREATE TABLE IF NOT EXISTS graph_proposal_targets(
 proposal_node bigint PRIMARY KEY REFERENCES graph_nodes, target_node bigint NOT NULL REFERENCES graph_nodes
);
CREATE OR REPLACE FUNCTION graph_proposal_target_table(k text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT CASE k WHEN 'task' THEN 'todos' WHEN 'task_change' THEN 'todos' WHEN 'project' THEN 'intelligence_projects'
   WHEN 'project_link' THEN 'intelligence_projects' WHEN 'contact_change' THEN 'contacts' WHEN 'event' THEN 'events' END
$$;
INSERT INTO graph_proposal_targets
 SELECT o.node_id,r.cutover_target_id FROM graph_identity_rehearsal.cutover_reference_map r JOIN graph_node_origins o USING(relation,row_key)
 WHERE r.relation='intelligence_proposals' AND r.path='accepted_id' AND r.cutover_target_id IS NOT NULL ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS graph_decision_contacts(
 decision_node bigint REFERENCES graph_proposal_decisions,role text,contact_node bigint NOT NULL,
 contact_kind text NOT NULL DEFAULT 'contact' CHECK(contact_kind='contact'),
 PRIMARY KEY(decision_node,role),FOREIGN KEY(contact_node,contact_kind) REFERENCES graph_nodes(node_id,kind)
);
CREATE OR REPLACE FUNCTION graph_decision_contact_scope() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN INSERT INTO graph_required_inputs VALUES(NEW.decision_node,NEW.contact_node) ON CONFLICT DO NOTHING; RETURN NEW; END $$;
CREATE OR REPLACE TRIGGER graph_decision_contact_scope AFTER INSERT ON graph_decision_contacts
 FOR EACH ROW EXECUTE FUNCTION graph_decision_contact_scope();
CREATE OR REPLACE FUNCTION graph_decision_contacts_write(d bigint,refs jsonb,backfill boolean) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE ent record; target bigint;
BEGIN
 IF jsonb_typeof(refs) IS DISTINCT FROM 'object' THEN RETURN; END IF;
 FOR ent IN SELECT * FROM jsonb_each_text(refs) LOOP
   SELECT node_id INTO target FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(ent.value);
   IF target IS NULL AND backfill THEN
     UPDATE graph_nodes SET current_eligible=false WHERE node_id=d;
   ELSIF target IS NULL OR (NOT backfill AND NOT graph_can_read_nodes(ARRAY[target])) THEN
     RAISE EXCEPTION 'Unavailable contact decision' USING ERRCODE='42501';
   ELSE
     INSERT INTO graph_decision_contacts(decision_node,role,contact_node) VALUES(d,ent.key,target);
   END IF;
 END LOOP;
END $$;
CREATE OR REPLACE FUNCTION graph_proposal_decision_value(d bigint) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT coalesce(CASE WHEN jsonb_typeof(p.details->'contacts')='object' THEN
   p.details||jsonb_build_object('contacts',(SELECT coalesce(jsonb_object_agg(c.role,o.row_key->>0),'{}'::jsonb)
   FROM graph_decision_contacts c JOIN graph_node_origins o ON o.node_id=c.contact_node AND o.relation='contacts' WHERE c.decision_node=d))
   ELSE p.details END,(SELECT coalesce(jsonb_agg(c.passage ORDER BY c.ordinal),'[]'::jsonb) FROM graph_record_citations c
    WHERE c.record_id=p.decision_node)) FROM graph_proposal_decisions p WHERE p.decision_node=d
$$;
DO $$ DECLARE r record; d bigint; BEGIN
 FOR r IN SELECT n.node_id,n.scope_id,p.created_at,p.resolved_at,v.* FROM intelligence_proposals p
   JOIN graph_node_origins o ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
   JOIN graph_nodes n USING(node_id)
   CROSS JOIN LATERAL (VALUES ('evidence','evidence.source_id',p.evidence),
    ('review','payload.review_evidence.source_id',p.payload->'review_evidence'),
    ('resolution','resolution_evidence.source_id',p.resolution_evidence)) v(role,path,proof)
   WHERE v.proof IS NOT NULL AND v.proof<>'null'::jsonb AND NOT EXISTS(SELECT FROM graph_proposal_decisions prev WHERE (prev.proposal_node,prev.role)=(n.node_id,v.role))
 LOOP
   d:=graph_new_node('workflow_decision',r.scope_id);
   INSERT INTO graph_proposal_decisions VALUES(d,r.node_id,r.role,1,coalesce(CASE WHEN r.role='resolution' THEN r.resolved_at END,r.created_at),NULL,
     CASE WHEN jsonb_typeof(r.proof)='object' THEN CASE WHEN jsonb_typeof(r.proof->'contacts')='object' THEN jsonb_set(r.proof,'{contacts}','{}') ELSE r.proof END END);
   PERFORM graph_decision_contacts_write(d,r.proof->'contacts',true);
   UPDATE graph_record_citations SET record_id=d WHERE record_id=r.node_id AND path=r.path;
   IF (SELECT current_eligible FROM graph_nodes WHERE node_id=d) AND graph_proposal_decision_value(d) IS DISTINCT FROM r.proof THEN RAISE EXCEPTION 'Proposal citation parity failed'; END IF;
 END LOOP;
END $$;
CREATE OR REPLACE FUNCTION graph_set_proposal_decision(rec bigint,which text,proof jsonb) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE authority bigint:=graph_task_actor(); old graph_proposal_decisions; d bigint; cite jsonb; sid bigint; position bigint:=0; stamp timestamptz;
BEGIN
 PERFORM 1 FROM graph_nodes WHERE node_id=rec AND scope_id=authority AND kind='intelligence_proposal' AND retired_at IS NULL FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unavailable proposal' USING ERRCODE='42501'; END IF;
 SELECT * INTO old FROM graph_proposal_decisions WHERE proposal_node=rec AND role=which AND replaced_at IS NULL;
 IF graph_proposal_decision_value(old.decision_node) IS NOT DISTINCT FROM proof THEN RETURN; END IF;
 stamp:=clock_timestamp();
 UPDATE graph_proposal_decisions SET replaced_at=stamp WHERE decision_node=old.decision_node;
 IF proof IS NULL OR proof='null'::jsonb THEN RETURN; END IF;
 IF jsonb_typeof(proof)<>'array' AND NOT (which='resolution' AND jsonb_typeof(proof)='object') THEN
    RAISE EXCEPTION 'Invalid proposal evidence' USING ERRCODE='23514'; END IF;
 d:=graph_new_node('workflow_decision',authority);
 INSERT INTO graph_proposal_decisions VALUES(d,rec,which,
   (SELECT coalesce(max(version),0)+1 FROM graph_proposal_decisions WHERE (proposal_node,role)=(rec,which)),stamp,NULL,
   CASE WHEN jsonb_typeof(proof)='object' THEN CASE WHEN jsonb_typeof(proof->'contacts')='object' THEN jsonb_set(proof,'{contacts}','{}') ELSE proof END END);
 PERFORM graph_decision_contacts_write(d,proof->'contacts',false);
 IF jsonb_typeof(proof)='array' THEN
   FOR cite IN SELECT value FROM jsonb_array_elements(proof) LOOP
     SELECT node_id INTO sid FROM graph_node_origins WHERE relation='intelligence_sources' AND row_key=jsonb_build_array(cite->>'source_id');
     IF sid IS NULL OR NOT graph_can_read_nodes(ARRAY[sid]) THEN RAISE EXCEPTION 'Unavailable proposal evidence' USING ERRCODE='42501'; END IF;
     position:=position+1;
     INSERT INTO graph_record_citations VALUES(d,which||'.source_id',position,sid,'source_revision',cite);
   END LOOP;
 END IF;
END $$;
CREATE OR REPLACE FUNCTION graph_read_proposal_decision(rec bigint,which text) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT graph_proposal_decision_value(d.decision_node) FROM graph_proposal_decisions d
 WHERE (d.proposal_node,d.role)=(rec,which) AND d.replaced_at IS NULL AND graph_can_read_nodes(ARRAY[rec,d.decision_node])
  AND NOT EXISTS(SELECT FROM graph_record_citations c WHERE c.record_id=d.decision_node AND NOT graph_can_read_nodes(ARRAY[c.source_id]))
$$;
CREATE OR REPLACE VIEW graph_proposals WITH (security_barrier=true) AS
 SELECT p.proposal_id,p.user_email,p.kind,p.status,p.dedupe_key,graph_decode_embedded(o.node_id,p.payload)||
    CASE WHEN review.proof IS NOT NULL THEN jsonb_build_object('review_evidence',review.proof) ELSE '{}'::jsonb END AS payload,
    graph_read_proposal_decision(o.node_id,'evidence') AS evidence,p.reason,target.row_key->>0 AS accepted_id,
    graph_read_proposal_decision(o.node_id,'resolution') AS resolution_evidence,p.created_at,p.resolved_at,p.work_reviewed_at,p.work_review_key
 FROM intelligence_proposals p JOIN graph_node_origins o ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
 LEFT JOIN graph_proposal_targets link ON link.proposal_node=o.node_id
 LEFT JOIN graph_node_origins target ON target.node_id=link.target_node AND target.relation=graph_proposal_target_table(p.kind)
 CROSS JOIN LATERAL (SELECT graph_read_proposal_decision(o.node_id,'review') AS proof) review
 WHERE p.user_email=current_setting('brain.graph_viewer',true) AND graph_can_read_nodes(ARRAY[o.node_id])
 AND (link.target_node IS NULL OR graph_can_read_nodes(ARRAY[link.target_node]))
 AND NOT EXISTS(SELECT FROM graph_proposal_decisions d WHERE d.proposal_node=o.node_id AND d.replaced_at IS NULL
    AND NOT graph_can_read_nodes(ARRAY[d.decision_node]))
 AND NOT EXISTS(SELECT FROM graph_proposal_decisions d JOIN graph_record_citations c ON c.record_id=d.decision_node
    WHERE d.proposal_node=o.node_id AND d.replaced_at IS NULL AND NOT graph_can_read_nodes(ARRAY[c.source_id]));
CREATE OR REPLACE FUNCTION graph_proposal_write() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE rec bigint; target bigint;
BEGIN
 IF NEW.user_email IS DISTINCT FROM current_setting('brain.graph_viewer',true) THEN RAISE EXCEPTION 'Unavailable proposal' USING ERRCODE='42501'; END IF;
 IF TG_OP='INSERT' THEN
   INSERT INTO intelligence_proposals(proposal_id,user_email,kind,status,dedupe_key,payload,reason,created_at,resolved_at,work_reviewed_at,work_review_key)
      VALUES(NEW.proposal_id,NEW.user_email,NEW.kind,coalesce(NEW.status,'pending'),NEW.dedupe_key,NEW.payload-'review_evidence',NEW.reason,
        coalesce(NEW.created_at,now()),NEW.resolved_at,NEW.work_reviewed_at,NEW.work_review_key) ON CONFLICT DO NOTHING;
   IF NOT FOUND THEN RETURN NULL; END IF;
 ELSE
   IF (OLD.proposal_id,OLD.user_email,OLD.kind,OLD.dedupe_key,OLD.created_at) IS DISTINCT FROM
      (NEW.proposal_id,NEW.user_email,NEW.kind,NEW.dedupe_key,NEW.created_at) THEN RAISE EXCEPTION 'Immutable proposal identity' USING ERRCODE='23514'; END IF;
   UPDATE intelligence_proposals SET status=NEW.status,payload=NEW.payload-'review_evidence',reason=NEW.reason,
     resolved_at=NEW.resolved_at,work_reviewed_at=NEW.work_reviewed_at,work_review_key=NEW.work_review_key
     WHERE proposal_id=OLD.proposal_id AND user_email=NEW.user_email AND (status,resolved_at,work_review_key) IS NOT DISTINCT FROM (OLD.status,OLD.resolved_at,OLD.work_review_key);
   IF NOT FOUND THEN RAISE EXCEPTION 'Proposal changed' USING ERRCODE='40001'; END IF;
 END IF;
 SELECT node_id INTO STRICT rec FROM graph_node_origins WHERE relation='intelligence_proposals' AND row_key=jsonb_build_array(NEW.proposal_id);
 UPDATE intelligence_proposals SET payload=graph_encode_embedded(rec,NEW.proposal_id,'proposal',NEW.payload-'review_evidence',false)
 WHERE proposal_id=NEW.proposal_id;
 IF NEW.accepted_id IS NOT NULL THEN
   SELECT node_id INTO target FROM graph_node_origins WHERE relation=graph_proposal_target_table(NEW.kind)
     AND row_key=jsonb_build_array(NEW.accepted_id);
   IF target IS NULL OR NOT graph_can_read_nodes(ARRAY[target]) THEN RAISE EXCEPTION 'Unavailable accepted target' USING ERRCODE='42501'; END IF;
   INSERT INTO graph_proposal_targets VALUES(rec,target) ON CONFLICT(proposal_node) DO NOTHING;
   IF NOT EXISTS(SELECT FROM graph_proposal_targets WHERE (proposal_node,target_node)=(rec,target)) THEN
     RAISE EXCEPTION 'Accepted target changed' USING ERRCODE='40001'; END IF;
 ELSIF TG_OP='UPDATE' AND OLD.accepted_id IS NOT NULL THEN RAISE EXCEPTION 'Accepted target changed' USING ERRCODE='40001';
 END IF;
 PERFORM graph_set_proposal_decision(rec,'evidence',NEW.evidence);
 PERFORM graph_set_proposal_decision(rec,'review',NEW.payload->'review_evidence');
 PERFORM graph_set_proposal_decision(rec,'resolution',NEW.resolution_evidence);
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_write_projection INSTEAD OF INSERT OR UPDATE ON graph_proposals FOR EACH ROW EXECUTE FUNCTION graph_proposal_write();
REVOKE ALL ON FUNCTION graph_proposal_write(),graph_read_proposal_decision(bigint,text),graph_proposal_decision_value(bigint),graph_set_proposal_decision(bigint,text,jsonb) FROM PUBLIC;
