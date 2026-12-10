-- Pair assertions backing contact membership, event/document people and associated places.
CREATE OR REPLACE VIEW graph_associations WITH (security_barrier=true) AS
SELECT e.predicate,l.row_key->>0 AS left_key,r.row_key->>0 AS right_key,e.basis_id,e.basis_version,
       e.qualifiers,coalesce((e.qualifiers->>'created_at')::timestamptz,e.recorded_at) AS created_at,
       coalesce((e.qualifiers->>'updated_at')::timestamptz,e.recorded_at) AS updated_at
FROM graph_readable_binary e
JOIN graph_node_origins l ON l.node_id=e.subject_id AND l.relation=CASE e.predicate
 WHEN 'DOCUMENT_CONTACT' THEN 'documents' WHEN 'EVENT_CONTACT' THEN 'events'
 WHEN 'MEMBER_OF_GROUP' THEN 'contacts' WHEN 'ASSOCIATED_PLACE' THEN 'contacts' END
JOIN graph_node_origins r ON r.node_id=e.object_id AND r.relation=CASE e.predicate
 WHEN 'DOCUMENT_CONTACT' THEN 'contacts' WHEN 'EVENT_CONTACT' THEN 'contacts'
 WHEN 'MEMBER_OF_GROUP' THEN 'contact_groups' WHEN 'ASSOCIATED_PLACE' THEN 'places' END
WHERE e.predicate IN ('EVENT_CONTACT','DOCUMENT_CONTACT','MEMBER_OF_GROUP','ASSOCIATED_PLACE');
CREATE OR REPLACE VIEW graph_contact_places AS SELECT left_key AS contact_id,right_key AS place_id,
 qualifiers->>'role' AS role,qualifiers->>'source' AS source,qualifiers->>'confidence' AS confidence,created_at,updated_at
 FROM graph_associations WHERE predicate='ASSOCIATED_PLACE';
CREATE OR REPLACE VIEW graph_contact_group_members AS SELECT right_key AS group_id,left_key AS contact_id,
 qualifiers->>'added_via' AS added_via,(qualifiers->>'confidence')::double precision AS confidence,created_at,updated_at
 FROM graph_associations WHERE predicate='MEMBER_OF_GROUP';
CREATE OR REPLACE VIEW graph_event_contacts AS SELECT left_key AS event_id,right_key AS contact_id FROM graph_associations WHERE predicate='EVENT_CONTACT';
CREATE OR REPLACE VIEW graph_document_contacts AS SELECT left_key AS document_id,right_key AS contact_id,
 qualifiers->>'role' AS role,qualifiers->>'source' AS source,qualifiers->>'confidence' AS confidence,created_at,updated_at
 FROM graph_associations WHERE predicate='DOCUMENT_CONTACT';

CREATE OR REPLACE FUNCTION graph_change_association(pred text,lkey text,rkey text,adding boolean,attributes jsonb)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); sr text; dr text; left_node graph_nodes%ROWTYPE; right_node graph_nodes%ROWTYPE;
    scope bigint; prior graph_assertion_versions%ROWTYPE; aid bigint; stamp timestamptz; meta jsonb; ver integer;
BEGIN
    SELECT left_tab,right_tab INTO STRICT sr,dr FROM (VALUES
      ('EVENT_CONTACT','events','contacts'),('DOCUMENT_CONTACT','documents','contacts'),
      ('ASSOCIATED_PLACE','contacts','places'),('MEMBER_OF_GROUP','contacts','contact_groups')) spec(p,left_tab,right_tab) WHERE p=pred;
    IF jsonb_typeof(attributes) IS DISTINCT FROM 'object' OR EXISTS(SELECT FROM jsonb_object_keys(attributes) k
        WHERE k NOT IN ('role','source','confidence','added_via')) THEN RAISE EXCEPTION 'Invalid association metadata'; END IF;
    SELECT n.* INTO left_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE o.relation=sr AND o.row_key=jsonb_build_array(lkey);
    SELECT n.* INTO right_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE o.relation=dr AND o.row_key=jsonb_build_array(rkey);
    IF left_node.node_id IS NULL OR right_node.node_id IS NULL OR NOT graph_can_read_nodes(ARRAY[left_node.node_id,right_node.node_id]) THEN
      RAISE EXCEPTION 'Unavailable association' USING ERRCODE='42501'; END IF;
    PERFORM 1 FROM graph_nodes WHERE node_id IN(left_node.node_id,right_node.node_id) ORDER BY node_id FOR UPDATE;
    scope:=CASE WHEN pred='MEMBER_OF_GROUP' THEN right_node.scope_id ELSE left_node.scope_id END;
    IF NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=scope AND (owner_email IS NULL OR scope_id=actor))
        OR EXISTS(SELECT FROM graph_scopes WHERE scope_id IN(left_node.scope_id,right_node.scope_id) AND owner_email IS NOT NULL AND scope_id<>scope)
        OR NOT graph_can_read_nodes(ARRAY[left_node.node_id,right_node.node_id]) THEN RAISE EXCEPTION 'Unavailable association' USING ERRCODE='42501'; END IF;
    stamp:=clock_timestamp();
    SELECT * INTO prior FROM graph_assertion_versions WHERE predicate=pred AND subject_id=left_node.node_id AND object_id=right_node.node_id
      AND scope_id=scope AND NOT archived_snapshot AND replaced_at IS NULL AND status='accepted' AND valid_during @> stamp FOR UPDATE;
    IF prior.assertion_id IS NOT NULL AND NOT graph_can_read_nodes(ARRAY[prior.assertion_id]) THEN RAISE EXCEPTION 'Unavailable association' USING ERRCODE='42501'; END IF;
    IF NOT adding THEN
        IF prior.assertion_id IS NULL THEN RETURN false; END IF;
        PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,actor);
        RETURN true;
    END IF;
    IF prior.assertion_id IS NULL THEN
        aid:=graph_new_node('assertion',scope);
        INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,scope,pred,'binary');
        ver:=1;
        meta:=attributes||jsonb_build_object('created_at',stamp,'updated_at',stamp);
    ELSE
        IF prior.qualifiers @> attributes THEN RETURN false; END IF;
        aid:=prior.assertion_id;
        ver:=prior.version+1;
        UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=aid AND version=prior.version;
        meta:=prior.qualifiers||attributes||jsonb_build_object('updated_at',stamp);
    END IF;
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
      VALUES(aid,scope,ver,pred,'binary',left_node.node_id,left_node.kind,right_node.node_id,right_node.kind,'accepted',stamp,
      coalesce(prior.valid_during,tstzrange(stamp,NULL,'[)')),meta);
    IF ver>1 THEN
        INSERT INTO graph_citations SELECT assertion_id,ver,ordinal,source_id,source_kind,passage FROM graph_citations WHERE assertion_id=aid AND version=ver-1;
        INSERT INTO graph_version_inputs SELECT assertion_id,ver,input_id,input_version,role FROM graph_version_inputs WHERE assertion_id=aid AND version=ver-1;
    END IF;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
      VALUES(actor,left_node.node_id,'association_changed',aid,ver,right_node.node_id,stamp);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION graph_change_association(text,text,text,boolean,jsonb) FROM PUBLIC;
