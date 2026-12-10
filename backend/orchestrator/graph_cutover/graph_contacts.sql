CREATE OR REPLACE VIEW graph_contact_relationships WITH (security_barrier=true) AS
SELECT e.qualifiers->>'relationship_id' AS relationship_id,
       e.qualifiers->>'from_contact_id' AS from_contact_id,e.qualifiers->>'to_contact_id' AS to_contact_id,
       e.qualifiers->>'relationship_type' AS relationship_type,e.qualifiers->>'reciprocal_type' AS reciprocal_type,
       coalesce((e.qualifiers->>'created_at')::timestamptz,e.recorded_at) AS created_at,
       coalesce((e.qualifiers->>'updated_at')::timestamptz,e.recorded_at) AS updated_at,
       e.basis_id,e.basis_version
FROM graph_readable_binary e
WHERE e.subject_kind='contact' AND e.object_kind='contact' AND e.qualifiers ? 'relationship_id';

CREATE OR REPLACE FUNCTION graph_close_pair(aid bigint,expected integer,stamp timestamptz,actor bigint) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE v graph_assertion_versions%ROWTYPE;
BEGIN
    SELECT * INTO STRICT v FROM graph_assertion_versions WHERE assertion_id=aid AND version=expected
      AND shape='binary' AND replaced_at IS NULL AND NOT archived_snapshot AND status='accepted' AND upper_inf(valid_during) FOR UPDATE;
    UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=aid AND version=expected;
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
        object_kind,status,recorded_at,valid_during,qualifiers,occurrence_at)
    VALUES(aid,v.scope_id,expected+1,v.predicate,v.shape,v.subject_id,v.subject_kind,v.object_id,v.object_kind,
        'accepted',stamp,tstzrange(lower(v.valid_during),stamp,'[)'),v.qualifiers,v.occurrence_at);
    INSERT INTO graph_citations SELECT assertion_id,expected+1,ordinal,source_id,source_kind,passage FROM graph_citations WHERE assertion_id=aid AND version=expected;
    INSERT INTO graph_participants SELECT assertion_id,expected+1,role,node_id FROM graph_participants WHERE assertion_id=aid AND version=expected;
    INSERT INTO graph_version_inputs SELECT assertion_id,expected+1,input_id,input_version,role FROM graph_version_inputs WHERE assertion_id=aid AND version=expected;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,previous_assertion_id,previous_version,closed_version,old_object_id,new_object_id,changed_at)
      VALUES(actor,v.subject_id,'relationship_ended',aid,expected+1,aid,expected,expected+1,v.object_id,v.object_id,stamp);
END $$;

CREATE OR REPLACE FUNCTION graph_contact_relationship(rid text,from_id text,to_id text,label text,reciprocal text,
    adding boolean,proof jsonb DEFAULT '[]') RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); scope bigint; left_id bigint; right_id bigint; src bigint;
    prior graph_assertion_versions%ROWTYPE; oriented record; aid bigint; stamp timestamptz; meta jsonb; part record;
BEGIN
    IF rid IS NULL OR btrim(rid)='' OR from_id IS NULL OR (adding AND
       (to_id IS NULL OR to_id=from_id OR label IS NULL OR btrim(label)='')) OR jsonb_typeof(proof) IS DISTINCT FROM 'array'
    THEN RAISE EXCEPTION 'Invalid contact relationship' USING ERRCODE='22023'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('contact-relationship:'||rid,0));
    -- Lock native endpoints in stable order, shared with the contact learner.
    PERFORM 1 FROM contacts WHERE contact_id IN(from_id,to_id) ORDER BY contact_id FOR UPDATE;
    stamp:=clock_timestamp();
    SELECT v.* INTO prior FROM graph_node_origins o JOIN graph_assertion_versions v ON v.assertion_id=o.node_id
      WHERE o.relation='contact_relationships' AND o.row_key=jsonb_build_array(rid)
      AND v.replaced_at IS NULL AND NOT v.archived_snapshot AND v.status='accepted' AND v.valid_during @> stamp FOR UPDATE OF v;
    IF prior.assertion_id IS NOT NULL AND (NOT graph_can_read_version(prior.assertion_id,prior.version) OR
       NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=prior.scope_id AND (owner_email IS NULL OR scope_id=actor))) THEN
        RAISE EXCEPTION 'Unavailable contact relationship' USING ERRCODE='42501'; END IF;
    IF NOT adding THEN
        IF prior.assertion_id IS NULL OR from_id NOT IN (prior.qualifiers->>'from_contact_id',prior.qualifiers->>'to_contact_id') THEN RETURN false; END IF;
        PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,actor);
        RETURN true;
    END IF;
    SELECT node_id INTO left_id FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(from_id);
    SELECT node_id INTO right_id FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(to_id);
    IF left_id IS NULL OR right_id IS NULL OR NOT graph_can_read_nodes(ARRAY[left_id,right_id]) THEN
      RAISE EXCEPTION 'Unavailable contact' USING ERRCODE='42501'; END IF;
    IF jsonb_array_length(proof)>0 THEN scope:=actor;
    ELSE SELECT scope_id INTO STRICT scope FROM graph_scopes WHERE owner_email IS NULL; END IF;
    IF prior.assertion_id IS NOT NULL THEN
        IF (prior.qualifiers->>'from_contact_id',prior.qualifiers->>'to_contact_id',prior.qualifiers->>'relationship_type',prior.qualifiers->>'reciprocal_type')
         IS NOT DISTINCT FROM (from_id,to_id,label,reciprocal) AND (proof='[]' OR NOT EXISTS(
           SELECT value FROM jsonb_array_elements(proof) EXCEPT SELECT passage FROM graph_citations WHERE assertion_id=prior.assertion_id AND version=prior.version))
         THEN RETURN false; END IF;
        IF prior.scope_id<>scope THEN RAISE EXCEPTION 'Incompatible relationship authority' USING ERRCODE='42501'; END IF;
        PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,actor);
    END IF;
    SELECT * INTO STRICT oriented FROM graph_contact_orientation(left_id,right_id,label,reciprocal);
    aid:=graph_new_node('assertion',scope);
    UPDATE graph_node_origins SET relation='retired:contact_relationships',row_key=jsonb_build_array(rid,node_id)
      WHERE relation='contact_relationships' AND row_key=jsonb_build_array(rid);
    INSERT INTO graph_node_origins VALUES('contact_relationships',jsonb_build_array(rid),aid);
    meta:=jsonb_build_object('relationship_id',rid,'from_contact_id',from_id,'to_contact_id',to_id,
      'relationship_type',label,'reciprocal_type',reciprocal,'subject_role',oriented.subject_role,'object_role',oriented.object_role,
      'created_at',coalesce((prior.qualifiers->>'created_at')::timestamptz,stamp),'updated_at',stamp);
    INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,scope,oriented.predicate,'binary');
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,object_kind,status,recorded_at,valid_during,qualifiers)
      VALUES(aid,scope,1,oriented.predicate,'binary',oriented.subject_id,'contact',oriented.object_id,'contact','accepted',stamp,tstzrange(stamp,NULL,'[)'),meta);
    FOR part IN SELECT value,ordinality FROM jsonb_array_elements(proof) WITH ORDINALITY LOOP
      SELECT node_id INTO src FROM graph_node_origins WHERE relation='intelligence_sources' AND row_key=jsonb_build_array(part.value->>'source_id');
      IF src IS NULL OR NOT graph_can_read_nodes(ARRAY[src]) THEN RAISE EXCEPTION 'Unavailable contact evidence' USING ERRCODE='42501'; END IF;
      INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage) VALUES(aid,1,part.ordinality,src,part.value);
    END LOOP;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
    VALUES(actor,oriented.subject_id,'relationship_added',aid,1,oriented.object_id,stamp);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION graph_close_pair(bigint,integer,timestamptz,bigint),graph_contact_relationship(text,text,text,text,text,boolean,jsonb) FROM PUBLIC;

-- Private helper called after the actor, event and asset have been checked and locked.
CREATE OR REPLACE FUNCTION graph_store_pair(pred text,l bigint,r bigint,meta jsonb,authority bigint,actor bigint,stamp timestamptz)
RETURNS bigint LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE v graph_assertion_versions%ROWTYPE; aid bigint; ver integer; sk text; dk text;
BEGIN
    SELECT * INTO v FROM graph_assertion_versions WHERE predicate=pred AND subject_id=l AND object_id=r AND replaced_at IS NULL
      AND scope_id=authority AND NOT archived_snapshot AND status='accepted' AND valid_during @> stamp FOR UPDATE;
    IF v.assertion_id IS NOT NULL THEN
        IF pred<>'OBSERVED_PARTICIPATION' AND NOT graph_can_read_nodes(ARRAY[v.assertion_id]) THEN RAISE EXCEPTION 'Unavailable photo basis' USING ERRCODE='42501'; END IF;
        IF v.qualifiers @> meta THEN RETURN v.assertion_id; END IF;
        aid:=v.assertion_id; ver:=v.version+1;
        UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=aid AND version=v.version;
    ELSE
        aid:=graph_new_node('assertion',authority); ver:=1;
        INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(aid,authority,pred,'binary');
    END IF;
    SELECT kind INTO STRICT sk FROM graph_nodes WHERE node_id=l;
    SELECT kind INTO STRICT dk FROM graph_nodes WHERE node_id=r;
    INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
        object_kind,status,recorded_at,valid_during,qualifiers) VALUES(aid,authority,ver,pred,'binary',l,sk,r,dk,
        'accepted',stamp,coalesce(v.valid_during,tstzrange(stamp,NULL,'[)')),meta||jsonb_build_object('created_at',coalesce((v.qualifiers->>'created_at')::timestamptz,stamp),'updated_at',stamp));
    IF ver>1 THEN
        INSERT INTO graph_citations SELECT assertion_id,ver,ordinal,source_id,source_kind,passage FROM graph_citations WHERE assertion_id=aid AND version=ver-1;
    END IF;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
      VALUES(actor,l,'relationship_changed',aid,ver,r,stamp);
    RETURN aid;
END $$;

REVOKE ALL ON FUNCTION graph_store_pair(text,bigint,bigint,jsonb,bigint,bigint,timestamptz) FROM PUBLIC;

-- Both payloads still exist while the contact merge transaction records the
-- redirect. Native deletion retires the losing identity in that transaction.
CREATE OR REPLACE FUNCTION graph_record_contact_merge(duplicate text,survivor text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE losing bigint; winning bigint; actor bigint:=graph_task_actor();
BEGIN
 SELECT o.node_id INTO STRICT losing FROM graph_node_origins o WHERE relation='contacts' AND row_key=jsonb_build_array(duplicate);
 SELECT o.node_id INTO STRICT winning FROM graph_node_origins o WHERE relation='contacts' AND row_key=jsonb_build_array(survivor);
 PERFORM 1 FROM graph_nodes WHERE node_id IN(losing,winning) ORDER BY node_id FOR UPDATE;
 IF losing=winning OR NOT graph_can_read_nodes(ARRAY[losing,winning]) OR NOT EXISTS(
   SELECT FROM graph_nodes n JOIN graph_nodes w USING(kind,scope_id) WHERE n.node_id=losing AND w.node_id=winning AND n.kind='contact'
     AND n.merged_into IS NULL AND w.merged_into IS NULL) THEN RAISE EXCEPTION 'Unavailable merge' USING ERRCODE='42501'; END IF;
 UPDATE graph_nodes SET merged_into=winning,retired_at=clock_timestamp(),current_eligible=false WHERE node_id=losing;
END $$;
REVOKE ALL ON FUNCTION graph_record_contact_merge(text,text) FROM PUBLIC;
