-- Action identity and time survive removal of the evidence bag. ACTION_ON
-- identifies the task and graph_record_citations pins its ordered evidence.
CREATE TABLE IF NOT EXISTS graph_task_actions (
    action_id bigint PRIMARY KEY, kind text NOT NULL DEFAULT 'task_action' CHECK(kind='task_action'),
    action text NOT NULL CHECK(action IN ('created','changed','completed')), recorded_at timestamptz NOT NULL,
    FOREIGN KEY(action_id,kind) REFERENCES graph_nodes(node_id,kind)
);
INSERT INTO graph_task_actions(action_id,action,recorded_at)
SELECT o.node_id,o.row_key->>2,(o.row_key->>3)::timestamptz FROM graph_node_origins o
WHERE o.relation='intelligence_task_evidence' ON CONFLICT(action_id) DO NOTHING;
CREATE OR REPLACE VIEW graph_task_evidence WITH (security_barrier=true) AS
SELECT a.action_id,o.row_key->>0 AS todo_id,s.owner_email AS user_email,a.action,a.recorded_at,
       coalesce((SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
           WHERE c.record_id=a.action_id AND c.path='evidence.source_id'),'[]'::jsonb) AS evidence
FROM graph_task_actions a JOIN graph_nodes n ON n.node_id=a.action_id JOIN graph_scopes s USING(scope_id)
JOIN graph_structure e ON e.basis_id=a.action_id AND e.predicate='ACTION_ON'
JOIN graph_node_origins o ON o.node_id=e.object_id AND o.relation='todos'
WHERE s.owner_email=current_setting('brain.graph_viewer',true) AND graph_can_read_nodes(ARRAY[a.action_id]);
CREATE OR REPLACE FUNCTION graph_add_task_action(tid text,action_kind text,proof jsonb) RETURNS bigint
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE authority bigint:=graph_task_actor(); actor text:=current_setting('brain.graph_viewer');
        task_node bigint; aid bigint; source_node bigint; cite jsonb; position bigint:=0;
BEGIN
    SELECT o.node_id INTO STRICT task_node FROM todos t JOIN graph_node_origins o
      ON o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
      WHERE t.todo_id=tid AND (t.analysis_owner IS NULL OR t.analysis_owner=actor) FOR UPDATE OF t;
    IF NOT graph_can_read_nodes(ARRAY[task_node]) OR jsonb_typeof(proof) IS DISTINCT FROM 'array' OR jsonb_array_length(proof)=0 THEN
      RAISE EXCEPTION 'Unavailable action basis' USING ERRCODE='42501'; END IF;
    aid:=graph_new_node('task_action',authority);
    INSERT INTO graph_task_actions(action_id,action,recorded_at) VALUES(aid,action_kind,clock_timestamp());
    INSERT INTO graph_structure VALUES(aid,'ACTION_ON',aid,'task_action',task_node,'task');
    FOR cite IN SELECT value FROM jsonb_array_elements(proof) LOOP
        SELECT o.node_id INTO source_node FROM graph_node_origins o JOIN intelligence_sources s
          ON o.row_key=jsonb_build_array(s.source_id::text) AND o.relation='intelligence_sources'
          WHERE s.source_id::text=cite->>'source_id' AND (s.owner_email IS NULL OR s.owner_email=actor);
        IF source_node IS NULL OR NOT graph_can_read_nodes(ARRAY[source_node]) THEN
            RAISE EXCEPTION 'Unavailable action evidence' USING ERRCODE='42501'; END IF;
        position:=position+1;
        INSERT INTO graph_record_citations(record_id,path,ordinal,source_id,passage)
        VALUES(aid,'evidence.source_id',position,source_node,cite);
    END LOOP;
    RETURN aid;
END $$;
REVOKE ALL ON FUNCTION graph_add_task_action(text,text,jsonb) FROM PUBLIC;
