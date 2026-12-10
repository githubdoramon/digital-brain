-- The native task is locked by command writers. The graph projection carries
-- the authorized pair ID and version for exact end/rejoin semantics.
CREATE OR REPLACE VIEW graph_task_links WITH (security_barrier=true) AS
SELECT t.row_key->>0 AS todo_id,e.predicate,r.row_key->>0 AS record_id,
       e.subject_id,e.object_id,e.basis_id,e.basis_version
FROM graph_readable_binary e JOIN graph_node_origins t ON t.node_id=e.subject_id AND t.relation='todos'
JOIN graph_node_origins r ON r.node_id=e.object_id AND r.relation=CASE e.predicate
  WHEN 'TASK_CONTACT' THEN 'contacts' WHEN 'TASK_EVENT' THEN 'events' WHEN 'TASK_PLACE' THEN 'places' END
WHERE e.predicate IN ('TASK_CONTACT','TASK_EVENT','TASK_PLACE');
CREATE OR REPLACE VIEW graph_todo_contacts AS SELECT todo_id,record_id AS contact_id FROM graph_task_links WHERE predicate='TASK_CONTACT';
CREATE OR REPLACE VIEW graph_todo_places AS SELECT todo_id,record_id AS place_id FROM graph_task_links WHERE predicate='TASK_PLACE';
CREATE OR REPLACE VIEW graph_todo_events AS SELECT todo_id,record_id AS event_id FROM graph_task_links WHERE predicate='TASK_EVENT';

CREATE OR REPLACE FUNCTION graph_task_link(tid text,pred text,rid text,adding boolean)
RETURNS void LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor_scope_id bigint:=graph_task_actor(); actor text:=current_setting('brain.graph_viewer');
    task_node graph_nodes%ROWTYPE; target graph_nodes%ROWTYPE; prior graph_assertion_versions%ROWTYPE;
    aid bigint; stamp timestamptz;
BEGIN
    IF pred IS NULL OR pred NOT IN ('TASK_CONTACT','TASK_PLACE','TASK_EVENT') THEN RAISE EXCEPTION 'Invalid task association'; END IF;
    PERFORM 1 FROM todos WHERE todo_id=tid AND (analysis_owner IS NULL OR analysis_owner=actor) FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unavailable task' USING ERRCODE='42501'; END IF;
    SELECT n.* INTO task_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
      WHERE o.relation='todos' AND o.row_key=jsonb_build_array(tid);
    SELECT n.* INTO target FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
      WHERE o.relation=CASE pred WHEN 'TASK_CONTACT' THEN 'contacts' WHEN 'TASK_EVENT' THEN 'events' ELSE 'places' END
      AND o.row_key=jsonb_build_array(rid) FOR SHARE OF n;
    IF target.node_id IS NULL OR task_node.node_id IS NULL OR NOT graph_can_read_nodes(ARRAY[task_node.node_id,target.node_id])
      OR NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=task_node.scope_id AND (owner_email IS NULL OR scope_id=actor_scope_id))
      OR NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=target.scope_id AND (owner_email IS NULL OR scope_id=task_node.scope_id))
    THEN RAISE EXCEPTION 'Unavailable association' USING ERRCODE='42501'; END IF;
    stamp:=clock_timestamp();
    SELECT * INTO prior FROM graph_assertion_versions WHERE predicate=pred AND subject_id=task_node.node_id AND object_id=target.node_id
      AND NOT archived_snapshot AND replaced_at IS NULL AND status='accepted' AND valid_during @> stamp FOR UPDATE;
    IF prior.assertion_id IS NOT NULL AND NOT graph_can_read_nodes(ARRAY[prior.assertion_id]) THEN
      RAISE EXCEPTION 'Unavailable association' USING ERRCODE='42501'; END IF;
    IF adding=(prior.assertion_id IS NOT NULL) THEN RETURN; END IF;
    IF adding THEN
      aid:=graph_new_node('assertion',task_node.scope_id);
      INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,task_node.scope_id,pred,'binary');
      INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
        object_kind,status,recorded_at,valid_during,qualifiers)
        VALUES(aid,task_node.scope_id,1,pred,'binary',task_node.node_id,'task',target.node_id,target.kind,
        'accepted',stamp,tstzrange(stamp,NULL,'[)'),'{}');
      INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
        VALUES(actor_scope_id,task_node.node_id,'task_linked',aid,1,target.node_id,stamp);
    ELSE
      UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=prior.assertion_id AND version=prior.version;
      INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
        object_kind,status,recorded_at,valid_during,qualifiers)
        VALUES(prior.assertion_id,prior.scope_id,prior.version+1,pred,'binary',task_node.node_id,'task',target.node_id,target.kind,
        'accepted',stamp,tstzrange(lower(prior.valid_during),stamp,'[)'),prior.qualifiers);
      INSERT INTO graph_citations SELECT assertion_id,prior.version+1,ordinal,source_id,source_kind,passage FROM graph_citations
        WHERE assertion_id=prior.assertion_id AND version=prior.version;
      INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,previous_assertion_id,previous_version,closed_version,old_object_id,new_object_id,changed_at)
        VALUES(actor_scope_id,task_node.node_id,'task_unlinked',prior.assertion_id,prior.version+1,prior.assertion_id,prior.version,prior.version+1,target.node_id,target.node_id,stamp);
    END IF;
END $$;
REVOKE ALL ON FUNCTION graph_task_link(text,text,text,boolean) FROM PUBLIC;
