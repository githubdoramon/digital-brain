-- A cached summary belongs to one owner's graph subject and is derived from
-- exact versions. Existing prose has no proof manifest and must be regenerated.
ALTER TABLE knowledge_summaries ADD COLUMN IF NOT EXISTS subject_node bigint REFERENCES graph_nodes;
UPDATE knowledge_summaries q SET subject_node=r.cutover_target_id FROM graph_identity_rehearsal.cutover_reference_map r
 WHERE r.relation='knowledge_summaries' AND r.path='subject_ref'
   AND r.row_key=jsonb_build_array(q.user_email,q.subject_ref) AND q.subject_node IS NULL;
ALTER TABLE knowledge_summaries ALTER COLUMN subject_node SET NOT NULL;
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid='knowledge_summaries'::regclass AND conname='graph_summary_pk') THEN
   ALTER TABLE knowledge_summaries DROP CONSTRAINT knowledge_summaries_pkey;
   ALTER TABLE knowledge_summaries ADD CONSTRAINT graph_summary_pk PRIMARY KEY(user_email,subject_node);
   ALTER TABLE knowledge_summaries ADD UNIQUE(user_email,subject_ref);
   UPDATE knowledge_summaries SET version=version+1,summary=NULL,next_attempt_at=now() WHERE summary IS NOT NULL;
 END IF;
END $$;
CREATE OR REPLACE FUNCTION graph_summary_subject() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
 IF NEW.user_email IS DISTINCT FROM nullif(current_setting('brain.graph_viewer',true),'') THEN
   RAISE EXCEPTION 'Unavailable summary subject' USING ERRCODE='42501'; END IF;
 NEW.subject_node:=graph_resolve_subject(NEW.subject_ref);
 IF NEW.subject_node IS NULL THEN RAISE EXCEPTION 'Unavailable summary subject' USING ERRCODE='42501'; END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_summary_subject BEFORE INSERT OR UPDATE OF subject_ref,user_email ON knowledge_summaries
 FOR EACH ROW EXECUTE FUNCTION graph_summary_subject();
CREATE TABLE IF NOT EXISTS graph_summary_pins(
 user_email text,subject_node bigint, summary_version bigint,assertion_id bigint, version integer,
 PRIMARY KEY(user_email,subject_node,summary_version,assertion_id),
 FOREIGN KEY(user_email,subject_node) REFERENCES knowledge_summaries(user_email,subject_node) ON DELETE CASCADE,
 FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions
);
CREATE INDEX IF NOT EXISTS graph_summary_pin_reverse ON graph_summary_pins(assertion_id,version);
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
   UNION SELECT 'contact:'||c.contact_id FROM contacts c,unnest(c.emails) e WHERE lower(e)=lower(actor)
      AND EXISTS(SELECT FROM inputs JOIN graph_nodes USING(node_id) WHERE kind='principal')
 )
 SELECT actor,ref FROM refs WHERE graph_resolve_subject(ref) IS NOT NULL
 ON CONFLICT(user_email,subject_ref) DO UPDATE SET summary=NULL,version=knowledge_summaries.version+1,next_attempt_at=now()+interval '2 seconds';
END $$;
CREATE OR REPLACE VIEW graph_visible_summaries WITH (security_barrier=true) AS
 SELECT q.user_email,q.subject_ref,q.version,q.rendered_version,
 CASE WHEN q.version=q.rendered_version AND
   (coalesce(q.summary,'')='' OR EXISTS(SELECT FROM graph_summary_pins p WHERE
      (p.user_email,p.subject_node,p.summary_version)=(q.user_email,q.subject_node,q.version)))
   AND NOT EXISTS(SELECT FROM graph_summary_pins p WHERE (p.user_email,p.subject_node,p.summary_version)=(q.user_email,q.subject_node,q.version)
     AND NOT EXISTS(SELECT FROM graph_knowledge_items k WHERE k.assertion_id=p.assertion_id AND k.graph_version=p.version
       AND k.deleted_at IS NULL AND (k.valid_until IS NULL OR k.valid_until>now())))
 THEN q.summary END AS summary
 FROM knowledge_summaries q WHERE q.user_email=current_setting('brain.graph_viewer',true) AND graph_can_read_nodes(ARRAY[q.subject_node]);
REVOKE ALL ON FUNCTION graph_summary_subject(),graph_dirty_claim_subjects(bigint,integer,integer) FROM PUBLIC;
