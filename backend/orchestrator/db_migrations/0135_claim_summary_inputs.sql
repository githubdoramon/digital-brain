SET LOCAL search_path=brain_graph,brain,pg_catalog;

-- Resolve only the old and new participants. Without a materialization
-- boundary PostgreSQL can run graph_resolve_subject across unrelated contacts
-- before the email/participant predicates filter the UNION branches.
CREATE OR REPLACE FUNCTION graph_dirty_claim_subjects(aid bigint,prior integer,current_ver integer) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor text:=current_setting('brain.graph_viewer');
BEGIN
 INSERT INTO knowledge_summaries(user_email,subject_ref)
 WITH inputs AS MATERIALIZED (
    SELECT DISTINCT p.node_id FROM graph_participants p WHERE p.assertion_id=aid AND p.version IN(prior,current_ver)
 ), refs(ref) AS MATERIALIZED (
   SELECT a.entity_ref FROM inputs JOIN graph_subject_aliases a USING(node_id) JOIN graph_scopes s ON s.scope_id=a.scope_id WHERE s.owner_email=actor
   UNION SELECT CASE n.kind WHEN 'principal' THEN 'self' ELSE 'general' END FROM inputs JOIN graph_nodes n USING(node_id)
      WHERE n.kind IN ('principal','general')
   UNION SELECT n.kind||':'||(o.row_key->>0) FROM inputs JOIN graph_nodes n USING(node_id) JOIN graph_node_origins o USING(node_id)
      WHERE o.relation=CASE n.kind WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' WHEN 'project' THEN 'intelligence_projects'
          WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents' WHEN 'place' THEN 'places' END
   UNION SELECT 'contact:'||(c.row_key->>0)
      FROM inputs i JOIN graph_node_origins o ON o.node_id=i.node_id AND o.relation='messaging_identities'
      CROSS JOIN LATERAL (
         SELECT object_id FROM graph_readable_binary
         WHERE subject_id=i.node_id AND predicate='RESOLVES_TO' OFFSET 0
      ) link
      JOIN graph_node_origins c ON c.node_id=link.object_id AND c.relation='contacts'
      WHERE graph_can_read_nodes(ARRAY[i.node_id])
   UNION SELECT 'contact:'||c.contact_id FROM contacts c,unnest(c.emails) e WHERE lower(e)=lower(actor)
      AND EXISTS(SELECT FROM inputs JOIN graph_nodes USING(node_id) WHERE kind='principal')
 )
 SELECT actor,ref FROM refs WHERE graph_resolve_subject(ref) IS NOT NULL
 ON CONFLICT(user_email,subject_ref) DO UPDATE SET summary=NULL,version=knowledge_summaries.version+1,next_attempt_at=now()+interval '2 seconds';
END $$;
