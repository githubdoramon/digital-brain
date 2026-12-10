-- A project's creation decision is immutable. Store its ordered source pins
-- once. Reading an ordinary project does not grant access to its source text.
CREATE OR REPLACE FUNCTION graph_project_creation_evidence(pid text) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT CASE WHEN graph_can_read_nodes(ARRAY[o.node_id]) THEN
  (SELECT CASE WHEN coalesce(bool_and(graph_can_read_nodes(ARRAY[c.source_id])),true)
     THEN coalesce(jsonb_agg(c.passage ORDER BY c.ordinal),'[]'::jsonb) END
   FROM graph_record_citations c WHERE c.record_id=o.node_id AND c.path='evidence.source_id') END
 FROM graph_node_origins o WHERE o.relation='intelligence_projects' AND o.row_key=jsonb_build_array(pid)
$$;
CREATE OR REPLACE FUNCTION graph_cite_project_creation(pid text,proof jsonb) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); rec bigint; cite jsonb; src bigint; position bigint:=0;
BEGIN
 SELECT o.node_id INTO STRICT rec FROM intelligence_projects p JOIN graph_node_origins o ON o.relation='intelligence_projects'
   AND o.row_key=jsonb_build_array(p.project_id) WHERE p.project_id=pid AND p.user_email=current_setting('brain.graph_viewer') FOR UPDATE OF p;
 IF jsonb_typeof(proof) IS DISTINCT FROM 'array' OR NOT graph_can_read_nodes(ARRAY[rec]) THEN
   RAISE EXCEPTION 'Invalid creation evidence' USING ERRCODE='42501'; END IF;
 IF EXISTS(SELECT FROM graph_record_citations WHERE record_id=rec AND path='evidence.source_id') THEN
   IF graph_project_creation_evidence(pid)=proof THEN RETURN; END IF;
   RAISE EXCEPTION 'Creation evidence changed' USING ERRCODE='40001';
 END IF;
 FOR cite IN SELECT value FROM jsonb_array_elements(proof) LOOP
   SELECT o.node_id INTO src FROM graph_node_origins o WHERE o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(cite->>'source_id');
   IF src IS NULL OR NOT graph_can_read_nodes(ARRAY[src]) THEN RAISE EXCEPTION 'Unavailable evidence' USING ERRCODE='42501'; END IF;
   position:=position+1;
   INSERT INTO graph_record_citations VALUES(rec,'evidence.source_id',position,src,'source_revision',cite);
 END LOOP;
END $$;
REVOKE ALL ON FUNCTION graph_project_creation_evidence(text),graph_cite_project_creation(text,jsonb) FROM PUBLIC;
