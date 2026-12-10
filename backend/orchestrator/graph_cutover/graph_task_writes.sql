-- Install with the trusted graph schema first in search_path, after the foundation.
CREATE TABLE IF NOT EXISTS graph_write_receipts (
    actor_scope bigint NOT NULL REFERENCES graph_scopes,
    operation text NOT NULL,
    request_key text NOT NULL,
    digest text NOT NULL,
    subject_id bigint NOT NULL REFERENCES graph_nodes,
    assertion_id bigint REFERENCES graph_assertions,
    assertion_version integer,
    PRIMARY KEY (actor_scope,operation,request_key),
    FOREIGN KEY (assertion_id,assertion_version) REFERENCES graph_assertion_versions MATCH FULL
);
CREATE TABLE IF NOT EXISTS graph_changes (
    change_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
    actor_scope bigint NOT NULL REFERENCES graph_scopes,
    subject_id bigint NOT NULL REFERENCES graph_nodes,
    change_kind text NOT NULL,
    previous_assertion_id bigint,
    previous_version integer,
    closed_version integer,
    assertion_id bigint NOT NULL,
    assertion_version integer NOT NULL,
    old_object_id bigint REFERENCES graph_nodes,
    new_object_id bigint NOT NULL REFERENCES graph_nodes,
    changed_at timestamptz NOT NULL,
    FOREIGN KEY (previous_assertion_id,previous_version) REFERENCES graph_assertion_versions MATCH FULL,
    FOREIGN KEY (previous_assertion_id,closed_version) REFERENCES graph_assertion_versions MATCH FULL,
    FOREIGN KEY (assertion_id,assertion_version) REFERENCES graph_assertion_versions
);
CREATE UNIQUE INDEX IF NOT EXISTS graph_one_principal ON graph_nodes(scope_id) WHERE kind='principal';

CREATE OR REPLACE FUNCTION graph_new_node(k text, authority bigint) RETURNS bigint
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE n bigint;
BEGIN
    n := nextval(pg_get_serial_sequence('graph_generated_ids','id'));
    INSERT INTO graph_nodes(node_id,kind,scope_id) VALUES(n,k,authority);
    INSERT INTO graph_read_grants VALUES(n,authority);
    RETURN n;
END $$;

-- The server supplies the verified identity. Never accept scope IDs from clients.
CREATE OR REPLACE FUNCTION graph_task_actor() RETURNS bigint
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor text := nullif(current_setting('brain.graph_viewer',true),''); s bigint;
BEGIN
    IF actor IS NULL THEN RAISE EXCEPTION 'Missing authenticated actor' USING ERRCODE='42501'; END IF;
    SELECT scope_id INTO s FROM graph_scopes WHERE owner_email=actor;
    IF s IS NULL OR NOT EXISTS(SELECT FROM graph_nodes WHERE scope_id=s AND kind='principal') THEN
        INSERT INTO graph_scopes(owner_email) VALUES(actor)
          ON CONFLICT(owner_email) DO UPDATE SET owner_email=EXCLUDED.owner_email RETURNING scope_id INTO s;
        IF NOT EXISTS(SELECT FROM graph_nodes WHERE scope_id=s AND kind='principal') THEN
            PERFORM graph_new_node('principal',s);
        END IF;
    END IF;
    IF NOT EXISTS(SELECT FROM graph_nodes n WHERE n.kind='principal' AND n.scope_id=s
        AND graph_can_read_nodes(ARRAY[n.node_id])) THEN
        RAISE EXCEPTION 'Unavailable principal' USING ERRCODE='42501';
    END IF;
    RETURN s;
END $$;

-- Caller locks the native task before changing its assignment. The graph node
-- lock also serializes graph writers and protects the expected episode/version.
CREATE OR REPLACE FUNCTION graph_assign_task(task bigint, target bigint, expected_id bigint,
    expected_v integer, is_creation boolean, origin text, proof jsonb)
RETURNS TABLE(assignment_id bigint,assignment_version integer)
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
    scope bigint := graph_task_actor();
    previous graph_assertion_versions%ROWTYPE;
    destination graph_nodes%ROWTYPE;
    episode bigint;
    stamp timestamptz;
    until_version integer;
    citation jsonb;
    ordinal integer := 0;
    source_node bigint;
BEGIN
    PERFORM 1 FROM graph_nodes t JOIN graph_scopes s USING(scope_id)
      WHERE t.node_id=task AND t.kind='task' AND (s.owner_email IS NULL OR s.scope_id=scope) FOR UPDATE OF t;
    IF NOT FOUND OR NOT graph_can_read_nodes(ARRAY[task,target]) THEN
        RAISE EXCEPTION 'Unavailable task or target' USING ERRCODE='42501';
    END IF;
    SELECT * INTO STRICT destination FROM graph_nodes WHERE node_id=target;
    IF destination.kind NOT IN ('contact','identity','principal')
       OR (destination.kind IN ('principal','identity') AND destination.scope_id<>scope) THEN
        RAISE EXCEPTION 'Unavailable assignee' USING ERRCODE='42501';
    END IF;
    stamp := clock_timestamp();
    SELECT * INTO previous FROM graph_assertion_versions
      WHERE subject_id=task AND predicate='ASSIGNED_TO' AND replaced_at IS NULL
      AND NOT archived_snapshot AND status='accepted' AND valid_during @> stamp FOR UPDATE;
    IF previous.assertion_id IS NOT NULL AND (
        NOT graph_can_read_nodes(ARRAY[previous.assertion_id]) OR NOT EXISTS(
          SELECT FROM graph_scopes WHERE scope_id=previous.scope_id AND (scope_id=scope OR owner_email IS NULL))) THEN
        RAISE EXCEPTION 'Unavailable assignment' USING ERRCODE='42501';
    END IF;
    IF (is_creation AND (previous.assertion_id IS NOT NULL OR expected_id IS NOT NULL OR expected_v IS NOT NULL))
       OR (NOT is_creation AND (expected_id IS NULL OR expected_v IS NULL OR
            (previous.assertion_id,previous.version) IS DISTINCT FROM (expected_id,expected_v))) THEN
        RAISE EXCEPTION 'Stale assignment' USING ERRCODE='P4001';
    END IF;
    IF previous.object_id=target THEN RETURN QUERY SELECT previous.assertion_id,previous.version; RETURN; END IF;
    IF previous.assertion_id IS NOT NULL THEN
        UPDATE graph_assertion_versions SET replaced_at=stamp
         WHERE assertion_id=previous.assertion_id AND version=previous.version;
        until_version := previous.version+1;
        INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,
            subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
          VALUES(previous.assertion_id,previous.scope_id,until_version,'ASSIGNED_TO','binary',
            task,'task',previous.object_id,previous.object_kind,'accepted',stamp,
            tstzrange(lower(previous.valid_during),stamp,'[)'),previous.qualifiers);
        INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage)
          SELECT previous.assertion_id,until_version,c.ordinal,c.source_id,c.passage FROM graph_citations c
          WHERE c.assertion_id=previous.assertion_id AND c.version=previous.version;
    END IF;
    episode := graph_new_node('assertion',scope);
    INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(episode,scope,'ASSIGNED_TO','binary');
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,
        subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
      VALUES(episode,scope,1,'ASSIGNED_TO','binary',task,'task',target,destination.kind,'accepted',
        stamp,tstzrange(stamp,NULL,'[)'),jsonb_build_object('origin',origin));
    FOR citation IN SELECT value FROM jsonb_array_elements(proof) LOOP
        SELECT o.node_id INTO source_node FROM graph_node_origins o
         WHERE o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(citation->>'source_id');
        IF source_node IS NULL OR NOT graph_can_read_nodes(ARRAY[source_node]) THEN
            RAISE EXCEPTION 'Unavailable evidence' USING ERRCODE='42501';
        END IF;
        ordinal := ordinal+1;
        INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage)
          VALUES(episode,1,ordinal,source_node,citation);
    END LOOP;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,previous_assertion_id,previous_version,closed_version,assertion_id,
        assertion_version,old_object_id,new_object_id,changed_at)
      VALUES(scope,task,CASE WHEN is_creation THEN 'assignment_created' ELSE 'assignment_reassigned' END,
        previous.assertion_id,previous.version,until_version,episode,1,previous.object_id,target,stamp);
    RETURN QUERY SELECT episode,1;
END $$;
REVOKE ALL ON FUNCTION graph_new_node(text,bigint),graph_task_actor(),graph_assign_task(bigint,bigint,bigint,integer,boolean,text,jsonb) FROM PUBLIC;
