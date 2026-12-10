-- Internal JSON fields name a typed node through a foreign key. Keep the
-- existing external JSON shape in the authenticated application projection.
CREATE TABLE graph_embedded_references (
 holder_id bigint REFERENCES graph_nodes,
 path text[],
 target_id bigint NOT NULL REFERENCES graph_nodes,
 requested_kind text NOT NULL,
 scalar_type text NOT NULL CHECK(scalar_type IN ('string','number')),
 PRIMARY KEY(holder_id,path)
);
CREATE INDEX ON graph_embedded_references(target_id,holder_id);
CREATE TABLE graph_proposal_birthday_snapshot (
 proposal_id bigint REFERENCES graph_nodes,
 contact_id bigint NOT NULL REFERENCES graph_nodes,
 birthday jsonb NOT NULL,
 PRIMARY KEY(proposal_id,contact_id)
);

CREATE FUNCTION graph_embedded_fields(family text, body jsonb)
RETURNS TABLE(path text[], requested_kind text) LANGUAGE sql IMMUTABLE AS $$
 SELECT ARRAY[key], 'thread_message' FROM unnest(ARRAY['goal_message_id','last_user_message_id']) key WHERE family='workspace'
 UNION ALL SELECT ARRAY[collection,(ordinal-1)::text,'message_id'],'thread_message'
 FROM unnest(ARRAY['notes','references']) collection
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(body->collection)='array' THEN body->collection ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal) WHERE family='workspace'
 UNION ALL SELECT ARRAY['references',(ordinal-1)::text,'entity_id'],value->>'entity_type'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body->'references')='array' THEN body->'references' ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal) WHERE family='workspace'
 UNION ALL SELECT ARRAY[key],kind FROM (VALUES
 ('project_id','project'),('record_id',body->>'record_kind'),('existing_id','task'),
 ('subject_ref','subject'),('assignee_ref',body->>'assignee_kind')) scalar(key,kind)
 WHERE family='proposal'
 UNION ALL SELECT ARRAY[collection,(ordinal-1)::text],'subject'
 FROM unnest(ARRAY['related_subjects','subjects','confirmed_contacts','anchored_contacts']) collection
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(body->collection)='array' THEN body->collection ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal) WHERE family='proposal'
 UNION ALL SELECT ARRAY['contact_changes',collection,(ordinal-1)::text,field],'subject'
 FROM (VALUES ('people','ref'),('relationships','from_ref'),('relationships','to_ref')) nested(collection,field)
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(body#>ARRAY['contact_changes',collection])='array'
 THEN body#>ARRAY['contact_changes',collection] ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal) WHERE family='proposal'
 UNION ALL SELECT ARRAY['contact_plan','resolved',name],'contact'
 FROM jsonb_object_keys(CASE WHEN jsonb_typeof(body#>'{contact_plan,resolved}')='object'
      THEN body#>'{contact_plan,resolved}' ELSE '{}' END) name WHERE family='proposal'
 UNION ALL SELECT ARRAY['contact_plan','choices',(choice_number-1)::text,'candidates',(index-1)::text,'contact_id'],'contact'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body#>'{contact_plan,choices}')='array'
      THEN body#>'{contact_plan,choices}' ELSE '[]' END) WITH ORDINALITY AS choice(entry,choice_number)
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(choice.entry->'candidates')='array'
      THEN choice.entry->'candidates' ELSE '[]' END) WITH ORDINALITY AS candidate(entry,index)
 WHERE family='proposal'
 UNION ALL SELECT ARRAY['contact_plan','snapshot','relationships',(index-1)::text,column_name],'contact'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body#>'{contact_plan,snapshot,relationships}')='array'
      THEN body#>'{contact_plan,snapshot,relationships}' ELSE '[]' END) WITH ORDINALITY AS relationship(entry,index)
 CROSS JOIN unnest(ARRAY['from_contact_id','to_contact_id']) column_name WHERE family='proposal'
 UNION ALL SELECT ARRAY['suggested_contact_ids',(ordinal-1)::text],'contact'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body->'suggested_contact_ids')='array' THEN body->'suggested_contact_ids' ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal) WHERE family='event_draft'
 UNION ALL SELECT ARRAY['evidence','event_update',key],kind FROM (VALUES ('id','event'),('place_id','place')) fields(key,kind)
 WHERE family='event_draft'
 UNION ALL SELECT ARRAY['evidence','llm_enrichment','recent_event_ids',(ordinal-1)::text],'event'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body#>'{evidence,llm_enrichment,recent_event_ids}')='array'
   THEN body#>'{evidence,llm_enrichment,recent_event_ids}' ELSE '[]' END) WITH ORDINALITY AS item(value,ordinal) WHERE family='event_draft'
 UNION ALL SELECT prefix||(ordinal-1)::text||key,kind
 FROM (VALUES (ARRAY['evidence','place_candidates']),(ARRAY['evidence','place_intelligence','candidates'])) collections(prefix)
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(body#>prefix)='array' THEN body#>prefix ELSE '[]' END)
 WITH ORDINALITY AS item(value,ordinal)
 CROSS JOIN (VALUES ('canonical_place_id','place'),('provider_place_id','draft_place')) fields(key,kind) WHERE family='event_draft'
 UNION ALL SELECT ARRAY['evidence','llm_enrichment','selected_place_candidate_id'],'draft_place' WHERE family='event_draft'
 UNION ALL SELECT ARRAY['evidence','llm_enrichment','ranked_place_candidate_ids',(ordinal-1)::text],'draft_place'
 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(body#>'{evidence,llm_enrichment,ranked_place_candidate_ids}')='array'
   THEN body#>'{evidence,llm_enrichment,ranked_place_candidate_ids}' ELSE '[]' END) WITH ORDINALITY AS item(value,ordinal) WHERE family='event_draft'
$$;

CREATE FUNCTION graph_embedded_origin(kind text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT CASE kind
   WHEN 'task' THEN 'todos' WHEN 'todo' THEN 'todos' WHEN 'event' THEN 'events'
   WHEN 'document' THEN 'documents' WHEN 'contact' THEN 'contacts' WHEN 'place' THEN 'places'
   WHEN 'project' THEN 'intelligence_projects' WHEN 'conversation' THEN 'messaging_conversations'
   WHEN 'message' THEN 'messaging_messages' WHEN 'identity' THEN 'messaging_identities'
   WHEN 'knowledge' THEN 'intelligence_knowledge' WHEN 'thread' THEN 'conversation_threads'
   WHEN 'thread_message' THEN 'conversation_messages' WHEN 'draft_place' THEN 'draft_place' END
$$;

CREATE FUNCTION graph_encode_embedded(holder bigint, legacy_id text, family text, body jsonb, from_legacy boolean)
RETURNS jsonb LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE field record; original text; scalar text; target bigint; receipt_path text; slot jsonb; birthday record; namespace text; authority bigint;
BEGIN
 DELETE FROM graph_embedded_references WHERE holder_id=holder;
 IF family='event_draft' THEN
   SELECT scope_id INTO STRICT authority FROM graph_nodes WHERE node_id=holder;
   FOR birthday IN SELECT DISTINCT body#>>path AS provider_key FROM graph_embedded_fields(family,body)
     WHERE requested_kind='draft_place' AND path[cardinality(path)]='provider_place_id' AND nullif(body#>>path,'') IS NOT NULL LOOP
     SELECT node_id INTO target FROM graph_node_origins WHERE relation='draft_place' AND row_key=jsonb_build_array(legacy_id,birthday.provider_key);
     IF target IS NULL AND from_legacy THEN
       SELECT id INTO target FROM graph_identity_rehearsal.targets
       WHERE address=jsonb_build_array('draft_place',(SELECT owner_email FROM graph_scopes WHERE scope_id=authority),
          jsonb_build_array('google_places',legacy_id),jsonb_build_array(birthday.provider_key));
     END IF;
     IF target IS NULL THEN target:=graph_new_node('draft_place',authority); END IF;
     INSERT INTO graph_node_origins VALUES('draft_place',jsonb_build_array(legacy_id,birthday.provider_key),target) ON CONFLICT DO NOTHING;
     INSERT INTO graph_required_inputs VALUES(target,holder) ON CONFLICT DO NOTHING;
   END LOOP;
 END IF;
 IF family='proposal' AND jsonb_typeof(body#>'{contact_plan,snapshot,birthdays}')='object' THEN
   DELETE FROM graph_proposal_birthday_snapshot WHERE proposal_id=holder;
   FOR birthday IN SELECT key,value FROM jsonb_each(body#>'{contact_plan,snapshot,birthdays}') LOOP
     SELECT node_id INTO target FROM graph_node_origins WHERE relation='contacts'
       AND row_key=jsonb_build_array(birthday.key) AND (from_legacy OR graph_can_read_nodes(ARRAY[node_id]));
     IF target IS NOT NULL THEN INSERT INTO graph_proposal_birthday_snapshot VALUES(holder,target,birthday.value); END IF;
   END LOOP;
   body:=jsonb_set(body,'{contact_plan,snapshot,birthdays}','{}',false);
 END IF;
 FOR field IN SELECT * FROM graph_embedded_fields(family,body) LOOP
   scalar:=jsonb_typeof(body#>field.path);
   original:=body#>>field.path;
   IF scalar IS NULL OR scalar NOT IN ('string','number') OR original='' OR field.requested_kind IS NULL
      OR (field.requested_kind='subject' AND original LIKE 'new:%') THEN CONTINUE; END IF;
   IF from_legacy THEN
     SELECT string_agg(element,'.' ORDER BY ord) FILTER(WHERE element!~'^[0-9]+$'),
       coalesce(max(element::integer+1) FILTER(WHERE element~'^[0-9]+$')::text::jsonb,'[]')
     INTO receipt_path,slot FROM unnest(field.path) WITH ORDINALITY AS path(element,ord);
     IF field.path[1]='contact_plan' AND field.path[2]='resolved' THEN
       receipt_path:='contact_plan.resolved'; slot:=to_jsonb(field.path[3]);
     ELSIF field.path[1]='contact_plan' AND field.path[2]='choices' THEN
       receipt_path:='contact_plan.choices.candidates';
       slot:=jsonb_build_array(field.path[3]::int+1,field.path[5]::int+1);
     END IF;
     SELECT cutover_target_id INTO target FROM graph_identity_rehearsal.cutover_reference_receipts
       WHERE relation=CASE family WHEN 'workspace' THEN 'conversation_threads' WHEN 'event_draft' THEN 'proposed_events' ELSE 'intelligence_proposals' END
         AND row_key=jsonb_build_array(legacy_id) AND path=CASE WHEN field.path[1]='contact_plan' THEN receipt_path WHEN family='workspace' THEN 'workspace.'||receipt_path WHEN family='event_draft' THEN receipt_path ELSE 'payload.'||receipt_path END
         AND graph_identity_rehearsal.cutover_reference_receipts.occurrence=slot;
   ELSIF field.requested_kind='draft_place' THEN
     SELECT node_id INTO target FROM graph_node_origins WHERE relation='draft_place' AND row_key=jsonb_build_array(legacy_id,original);
   ELSIF field.requested_kind='subject' THEN
     target:=graph_resolve_subject(original);
   ELSIF field.requested_kind='thread_message' THEN
     SELECT o.node_id INTO target FROM graph_node_origins o JOIN conversation_messages m ON o.row_key=jsonb_build_array(m.message_id::text)
       WHERE o.relation='conversation_messages' AND m.thread_id=legacy_id AND m.message_id::text=original AND m.role='user'
         AND graph_can_read_nodes(ARRAY[o.node_id]);
   ELSE
     SELECT node_id INTO target FROM graph_node_origins WHERE relation=graph_embedded_origin(field.requested_kind)
       AND row_key=jsonb_build_array(original) AND graph_can_read_nodes(ARRAY[node_id]);
   END IF;
   IF target IS NOT NULL AND EXISTS(SELECT FROM graph_nodes WHERE node_id=target) THEN
     INSERT INTO graph_embedded_references VALUES(holder,field.path,target,field.requested_kind,scalar);
   END IF;
   -- Unavailable targets have no replacement. An array slot is kept so that
   -- another occurrence can never take the previous reference's place.
   body:=jsonb_set(body,field.path,'null'::jsonb,false);
 END LOOP;
 RETURN body;
END $$;

CREATE FUNCTION graph_decode_embedded(holder bigint, body jsonb)
RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path FROM CURRENT AS $$
DECLARE ref record; external jsonb; lexical text; dates jsonb;
BEGIN
 IF holder IS NULL OR NOT graph_can_read_nodes(ARRAY[holder]) THEN RETURN '{}'::jsonb; END IF;
 FOR ref IN SELECT * FROM graph_embedded_references WHERE holder_id=holder ORDER BY path LOOP
   external:=NULL;
   IF graph_can_read_nodes(ARRAY[ref.target_id]) THEN
     IF ref.requested_kind='subject' THEN
       SELECT CASE n.kind WHEN 'principal' THEN 'self' WHEN 'general' THEN 'general' ELSE
          coalesce((SELECT a.entity_ref FROM graph_subject_aliases a JOIN graph_scopes s USING(scope_id)
                    WHERE a.node_id=ref.target_id AND s.owner_email=current_setting('brain.graph_viewer',true)
                    ORDER BY a.entity_ref LIMIT 1),
                   (SELECT n.kind||':'||(o.row_key->>0) FROM graph_node_origins o WHERE o.node_id=n.node_id
                    AND o.relation=graph_embedded_origin(n.kind) LIMIT 1)) END
       INTO lexical FROM graph_nodes n WHERE n.node_id=ref.target_id;
     ELSE
       SELECT row_key->>(CASE ref.requested_kind WHEN 'draft_place' THEN 1 ELSE 0 END) INTO lexical FROM graph_node_origins WHERE node_id=ref.target_id
          AND relation=graph_embedded_origin(ref.requested_kind) ORDER BY row_key LIMIT 1;
     END IF;
     IF lexical IS NOT NULL THEN
       external:=CASE ref.scalar_type WHEN 'number' THEN to_jsonb(lexical::bigint) ELSE to_jsonb(lexical) END;
     END IF;
   END IF;
   IF external IS NOT NULL THEN body:=jsonb_set(body,ref.path,external,false); END IF;
 END LOOP;
 IF jsonb_typeof(body#>'{contact_plan,snapshot,birthdays}')='object' THEN
    SELECT coalesce(jsonb_object_agg(o.row_key->>0,d.birthday),'{}') INTO dates
    FROM graph_proposal_birthday_snapshot d JOIN graph_node_origins o ON o.node_id=d.contact_id AND o.relation='contacts'
    WHERE d.proposal_id=holder AND graph_can_read_nodes(ARRAY[d.contact_id]);
    body:=jsonb_set(body,'{contact_plan,snapshot,birthdays}',dates,false);
 END IF;
 RETURN body;
END $$;

CREATE FUNCTION graph_read_workspace(thread_key text, body jsonb) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT coalesce((SELECT graph_decode_embedded(node_id,body) FROM graph_node_origins
     WHERE relation='conversation_threads' AND row_key=jsonb_build_array(thread_key)),'{}')
$$;
CREATE FUNCTION graph_write_workspace(thread_key text, body jsonb) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE holder bigint;
BEGIN
 SELECT o.node_id INTO holder FROM conversation_threads t JOIN graph_node_origins o
   ON o.relation='conversation_threads' AND o.row_key=jsonb_build_array(t.id)
 WHERE t.id=thread_key AND t.user_email=current_setting('brain.graph_viewer',true) FOR UPDATE OF t;
 IF holder IS NULL THEN RAISE EXCEPTION 'Unavailable workspace' USING ERRCODE='42501'; END IF;
 IF graph_hold_denies(holder) THEN RETURN; END IF;
 IF NOT graph_can_read_nodes(ARRAY[holder]) THEN RAISE EXCEPTION 'Unavailable workspace' USING ERRCODE='42501'; END IF;
 UPDATE conversation_threads SET active_workspace=graph_encode_embedded(holder,thread_key,'workspace',body,false)
 WHERE id=thread_key;
END $$;


CREATE FUNCTION graph_normalize_event_draft(key text, legacy boolean) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE holder bigint; draft proposed_events; encoded jsonb;
BEGIN
 SELECT * INTO STRICT draft FROM proposed_events WHERE proposal_id=key FOR UPDATE;
 SELECT node_id INTO STRICT holder FROM graph_node_origins WHERE relation='proposed_events' AND row_key=jsonb_build_array(key);
 IF NOT legacy AND (draft.user_email IS DISTINCT FROM current_setting('brain.graph_viewer',true)
      OR NOT graph_can_read_nodes(ARRAY[holder])) THEN RAISE EXCEPTION 'Unavailable proposal' USING ERRCODE='42501'; END IF;
 encoded:=graph_encode_embedded(holder,key,'event_draft',
   jsonb_build_object('evidence',draft.evidence,'suggested_contact_ids',draft.suggested_contact_ids),legacy);
 UPDATE proposed_events SET evidence=encoded->'evidence',suggested_contact_ids='{}' WHERE proposal_id=key;
END $$;

CREATE FUNCTION graph_read_event_draft(key text, body jsonb) RETURNS jsonb
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT coalesce((SELECT graph_decode_embedded(node_id,body) FROM graph_node_origins
     WHERE relation='proposed_events' AND row_key=jsonb_build_array(key)),'{}')
$$;

-- Contact arrays use their typed slots as keys. Preserve order and omit
-- unresolved contacts before handing the result to the invitation editor.
CREATE FUNCTION graph_event_draft_contacts(key text) RETURNS text[]
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
 SELECT coalesce(array_agg(c.row_key->>0 ORDER BY (r.path[2])::integer),'{}')
 FROM graph_node_origins o JOIN graph_embedded_references r ON r.holder_id=o.node_id
 JOIN graph_node_origins c ON c.node_id=r.target_id AND c.relation='contacts'
 WHERE o.relation='proposed_events' AND o.row_key=jsonb_build_array(key) AND r.path[1]='suggested_contact_ids'
   AND graph_can_read_nodes(ARRAY[o.node_id,r.target_id])
$$;
