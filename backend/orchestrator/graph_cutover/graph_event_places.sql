CREATE OR REPLACE FUNCTION graph_set_venue(eid text,pid text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); event_node graph_nodes%ROWTYPE; place_node bigint; old graph_assertion_versions%ROWTYPE;
    aid bigint; ver integer; stamp timestamptz; occurrence timestamptz; new_status text;
BEGIN
    SELECT start_date INTO STRICT occurrence FROM events WHERE id=eid FOR UPDATE;
    SELECT n.* INTO STRICT event_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
      WHERE o.relation='events' AND o.row_key=jsonb_build_array(eid) FOR UPDATE OF n;
    IF NOT graph_can_read_nodes(ARRAY[event_node.node_id]) OR NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=event_node.scope_id AND (owner_email IS NULL OR scope_id=actor))
    THEN RAISE EXCEPTION 'Unavailable event' USING ERRCODE='42501'; END IF;
    IF pid IS NOT NULL THEN
        SELECT n.node_id INTO place_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
          WHERE o.relation='places' AND o.row_key=jsonb_build_array(pid) AND n.scope_id=event_node.scope_id FOR SHARE OF n;
        IF place_node IS NULL OR NOT graph_can_read_nodes(ARRAY[place_node]) THEN RAISE EXCEPTION 'Unavailable place' USING ERRCODE='42501'; END IF;
    END IF;
    SELECT * INTO old FROM graph_assertion_versions WHERE predicate='AT_PLACE' AND subject_id=event_node.node_id AND
        replaced_at IS NULL AND NOT archived_snapshot AND status='accepted' AND valid_during @> occurrence_at FOR UPDATE;
    IF old.assertion_id IS NOT NULL AND NOT graph_can_read_nodes(ARRAY[old.assertion_id]) THEN RAISE EXCEPTION 'Unavailable venue' USING ERRCODE='42501'; END IF;
    IF (old.assertion_id IS NULL AND place_node IS NULL) OR (old.object_id=place_node AND old.occurrence_at=occurrence) THEN RETURN; END IF;
    stamp:=clock_timestamp();
    IF old.assertion_id IS NULL THEN
        aid:=graph_new_node('assertion',event_node.scope_id);
        INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,event_node.scope_id,'AT_PLACE','binary');
        ver:=1;
    ELSE
        aid:=old.assertion_id; ver:=old.version+1;
        UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=aid AND version=old.version;
    END IF;
    new_status:=CASE WHEN pid IS NULL THEN 'withdrawn' ELSE 'accepted' END;
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
        object_kind,status,recorded_at,valid_during,occurrence_at,qualifiers)
      VALUES(aid,event_node.scope_id,ver,'AT_PLACE','binary',event_node.node_id,'event',coalesce(place_node,old.object_id),'place',
        new_status,stamp,tstzrange(occurrence,NULL,'[)'),occurrence,'{}');
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,previous_assertion_id,previous_version,closed_version,old_object_id,new_object_id,changed_at)
      VALUES(actor,event_node.node_id,'venue_changed',aid,ver,old.assertion_id,old.version,CASE WHEN old.assertion_id IS NOT NULL THEN ver END,old.object_id,coalesce(place_node,old.object_id),stamp);
END $$;
CREATE OR REPLACE VIEW graph_event_places WITH (security_barrier=true) AS
SELECT src.row_key->>0 AS event_id,dest.row_key->>0 AS place_id,e.basis_id,e.basis_version
FROM graph_readable_binary e JOIN graph_node_origins src ON src.node_id=e.subject_id AND src.relation='events'
JOIN graph_node_origins dest ON dest.node_id=e.object_id AND dest.relation='places'
WHERE e.predicate='AT_PLACE';
-- Keep provider/native event fields addressable after the legacy location FK is removed.
DO $$ DECLARE cols text; BEGIN
 SELECT string_agg(format('e.%I',attname),',' ORDER BY attnum) INTO cols FROM pg_attribute WHERE attrelid='events'::regclass
   AND attnum>0 AND NOT attisdropped AND attname<>'place_id';
 EXECUTE format('CREATE OR REPLACE VIEW graph_event_records AS SELECT %s,v.place_id
     FROM events e LEFT JOIN graph_event_places v ON v.event_id=e.id',cols);
END $$;
REVOKE ALL ON FUNCTION graph_set_venue(text,text) FROM PUBLIC;
