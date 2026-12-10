-- CURRENT contact resolution is one episode per identity. An audit transition
-- records an explicit observed change, including an unlink without a successor.
CREATE TABLE IF NOT EXISTS graph_identity_transitions (
    transition_id bigint PRIMARY KEY REFERENCES graph_nodes, identity_node bigint NOT NULL REFERENCES graph_nodes,
    old_contact bigint REFERENCES graph_nodes,new_contact bigint REFERENCES graph_nodes,changed_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS graph_identity_changed ON graph_identity_transitions(identity_node,changed_at DESC);
INSERT INTO graph_identity_transitions
SELECT x.node_id,i.node_id,old.node_id,new.node_id,l.changed_at FROM messaging_identity_links l
JOIN graph_node_origins x ON x.relation='messaging_identity_links' AND x.row_key=jsonb_build_array(l.link_id::text)
JOIN graph_node_origins i ON i.relation='messaging_identities' AND i.row_key=jsonb_build_array(l.identity_id)
LEFT JOIN graph_node_origins old ON old.relation='contacts' AND old.row_key=jsonb_build_array(l.old_contact_id)
LEFT JOIN graph_node_origins new ON new.relation='contacts' AND new.row_key=jsonb_build_array(l.new_contact_id)
ON CONFLICT DO NOTHING;
-- The native origin field has no counterpart in the older relink log.
UPDATE graph_assertion_versions v SET qualifiers=qualifiers||jsonb_build_object('link_origin',i.link_origin)
FROM messaging_identities i JOIN graph_node_origins o ON o.relation='messaging_identities' AND o.row_key=jsonb_build_array(i.identity_id)
WHERE v.predicate='RESOLVES_TO' AND v.subject_id=o.node_id AND NOT v.archived_snapshot AND v.replaced_at IS NULL
 AND upper_inf(v.valid_during) AND i.contact_id IS NOT NULL AND i.link_origin IS NOT NULL AND NOT v.qualifiers ? 'link_origin';
DO $$ DECLARE cols text; BEGIN
 SELECT string_agg(format('i.%I',attname),',' ORDER BY attnum) INTO cols FROM pg_attribute WHERE attrelid='messaging_identities'::regclass
   AND attnum>0 AND NOT attisdropped AND attname NOT IN ('contact_id','link_origin');
 EXECUTE format('CREATE OR REPLACE VIEW graph_identity_records WITH (security_barrier=true) AS SELECT %s,c.row_key->>0 AS contact_id,
    v.qualifiers->>''link_origin'' AS link_origin FROM messaging_identities i
    JOIN graph_node_origins o ON o.relation=''messaging_identities'' AND o.row_key=jsonb_build_array(i.identity_id)
    LEFT JOIN graph_readable_binary v ON v.subject_id=o.node_id AND v.predicate=''RESOLVES_TO''
    LEFT JOIN graph_node_origins c ON c.node_id=v.object_id AND c.relation=''contacts''
    WHERE graph_can_read_nodes(ARRAY[o.node_id])',cols);
END $$;
CREATE OR REPLACE VIEW graph_identity_history WITH (security_barrier=true) AS
SELECT i.row_key->>0 AS identity_id,t.changed_at FROM graph_identity_transitions t
JOIN graph_node_origins i ON i.node_id=t.identity_node AND i.relation='messaging_identities'
WHERE graph_can_read_nodes(array_remove(ARRAY[t.transition_id,t.identity_node,t.old_contact,t.new_contact],NULL));
CREATE OR REPLACE FUNCTION graph_link_identity(ident text,contact_key text,origin text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE authority bigint:=graph_task_actor(); actor text:=current_setting('brain.graph_viewer'); src bigint; dest bigint;
    prior graph_assertion_versions%ROWTYPE; transition bigint; stamp timestamptz; aid bigint;
BEGIN
   SELECT o.node_id INTO STRICT src FROM messaging_identities i JOIN messaging_accounts a USING(account_id)
     JOIN graph_node_origins o ON o.relation='messaging_identities' AND o.row_key=jsonb_build_array(i.identity_id)
     WHERE i.identity_id=ident AND a.user_email=actor FOR UPDATE OF a,i;
   IF NOT graph_can_read_nodes(ARRAY[src]) OR origin NOT IN ('manual','identifier') OR origin IS NULL THEN RAISE EXCEPTION 'Unavailable identity' USING ERRCODE='42501'; END IF;
   IF contact_key IS NOT NULL THEN
     SELECT n.node_id INTO dest FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
       WHERE o.relation='contacts' AND o.row_key=jsonb_build_array(contact_key) FOR SHARE OF n;
     IF dest IS NULL OR NOT graph_can_read_nodes(ARRAY[dest]) THEN RAISE EXCEPTION 'Unavailable contact' USING ERRCODE='42501'; END IF;
   END IF;
   stamp:=clock_timestamp();
   SELECT * INTO prior FROM graph_assertion_versions WHERE predicate='RESOLVES_TO' AND subject_id=src AND valid_during @> stamp
    AND replaced_at IS NULL AND NOT archived_snapshot AND status='accepted' FOR UPDATE;
   IF prior.assertion_id IS NOT NULL AND (prior.scope_id<>authority OR NOT graph_can_read_nodes(ARRAY[prior.assertion_id])) THEN RAISE EXCEPTION 'Unavailable assignment' USING ERRCODE='42501'; END IF;
   IF prior.object_id IS NOT DISTINCT FROM dest AND (dest IS NULL OR prior.qualifiers->>'link_origin'=origin) THEN RETURN; END IF;
   IF prior.assertion_id IS NOT NULL THEN PERFORM graph_close_pair(prior.assertion_id,prior.version,stamp,authority); END IF;
   IF dest IS NOT NULL THEN
     aid:=graph_store_pair('RESOLVES_TO',src,dest,jsonb_build_object('link_origin',origin),authority,authority,stamp);
   END IF;
   transition:=graph_new_node('archival_transition',authority);
   INSERT INTO graph_identity_transitions VALUES(transition,src,prior.object_id,dest,stamp);
   INSERT INTO graph_required_inputs SELECT transition,x FROM (SELECT DISTINCT unnest(ARRAY[src,prior.object_id,dest]) AS x) inputs WHERE x IS NOT NULL;
   IF prior.object_id IS DISTINCT FROM dest THEN
     INSERT INTO knowledge_summaries(user_email,subject_ref)
       SELECT actor,ref FROM (SELECT 'identity:'||ident AS ref UNION SELECT 'contact:'||(o.row_key->>0)
          FROM graph_node_origins o WHERE o.relation='contacts' AND o.node_id IN(prior.object_id,dest)) refs
       ON CONFLICT(user_email,subject_ref) DO UPDATE SET summary=NULL,version=knowledge_summaries.version+1,next_attempt_at=now();
     UPDATE knowledge_learning j SET status='pending',attempts=0,next_attempt_at=now() FROM intelligence_sources s
       WHERE j.user_email=actor AND j.source_id=s.source_id AND j.status='deferred' AND s.payload->>'identity_id'=ident;
   END IF;
END $$;

CREATE OR REPLACE FUNCTION graph_observe_sender(account_key text,conv_key text,ident text,source_time timestamptz) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE src bigint; conv bigint; scope bigint; owner_key text; first_seen timestamptz; last_seen timestamptz;
BEGIN
   SELECT a.user_email INTO STRICT owner_key FROM messaging_accounts a JOIN messaging_conversations c USING(account_id)
     JOIN messaging_identities i USING(account_id) WHERE a.account_id=account_key AND c.conversation_id=conv_key AND i.identity_id=ident;
   IF owner_key IS DISTINCT FROM nullif(current_setting('brain.graph_viewer',true),'') THEN RAISE EXCEPTION 'Unavailable sender' USING ERRCODE='42501'; END IF;
   scope:=graph_task_actor();
   SELECT node_id INTO STRICT src FROM graph_node_origins WHERE relation='messaging_identities' AND row_key=jsonb_build_array(ident);
   SELECT node_id INTO STRICT conv FROM graph_node_origins WHERE relation='messaging_conversations' AND row_key=jsonb_build_array(conv_key);
   PERFORM 1 FROM graph_nodes WHERE node_id=conv AND scope_id=scope FOR UPDATE;
   IF NOT FOUND OR NOT EXISTS(SELECT FROM graph_nodes WHERE node_id=src AND scope_id=scope AND retired_at IS NULL) THEN RAISE EXCEPTION 'Unavailable sender' USING ERRCODE='42501'; END IF;
   -- Archive capture may continue in an excluded conversation. Traversal
   -- separately checks the current conversation policy on both endpoints.
   SELECT (qualifiers->>'first_observed_at')::timestamptz,(qualifiers->>'last_observed_at')::timestamptz INTO first_seen,last_seen
     FROM graph_binary_heads WHERE predicate='OBSERVED_PARTICIPATION' AND subject_id=src AND object_id=conv;
   IF source_time BETWEEN first_seen AND last_seen THEN RETURN; END IF;
   PERFORM graph_store_pair('OBSERVED_PARTICIPATION',src,conv,jsonb_build_object('account_id',account_key,
     'identity_id',ident,'conversation_id',conv_key,'first_observed_at',least(first_seen,source_time),
     'last_observed_at',greatest(last_seen,source_time),'evidence','sender'),scope,scope,clock_timestamp());
END $$;
REVOKE ALL ON FUNCTION graph_observe_sender(text,text,text,timestamptz),graph_link_identity(text,text,text) FROM PUBLIC;

-- Rebind native learning triggers before retiring the scalar identity mapping.
CREATE OR REPLACE FUNCTION brain.knowledge_invalidate() RETURNS TRIGGER LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE item intelligence_knowledge; ref TEXT;
BEGIN
    item := CASE WHEN TG_OP='DELETE' THEN OLD ELSE NEW END;
    IF TG_OP <> 'DELETE' THEN
        INSERT INTO knowledge_subjects VALUES(item.knowledge_id,item.subject_ref) ON CONFLICT DO NOTHING;
    END IF;
    FOR ref IN SELECT subject_ref FROM knowledge_subjects WHERE knowledge_id=item.knowledge_id
        UNION SELECT 'contact:'||i.contact_id FROM knowledge_subjects s
            JOIN graph_identity_records i ON s.subject_ref='identity:'||i.identity_id
            JOIN messaging_accounts a ON a.account_id=i.account_id
            WHERE s.knowledge_id=item.knowledge_id AND a.user_email=item.user_email AND i.contact_id IS NOT NULL
        UNION SELECT 'contact:'||c.contact_id FROM knowledge_subjects s,contacts c,unnest(c.emails) address
            WHERE s.knowledge_id=item.knowledge_id AND s.subject_ref='self' AND lower(address)=lower(item.user_email)
        LOOP
        INSERT INTO knowledge_summaries(user_email,subject_ref) VALUES(item.user_email,ref)
        ON CONFLICT(user_email,subject_ref) DO UPDATE SET version=knowledge_summaries.version+1,
            summary=NULL,next_attempt_at=NOW() + INTERVAL '2 seconds';
    END LOOP;
    RETURN item;
END;
$$;

CREATE OR REPLACE FUNCTION brain.knowledge_link_invalidate() RETURNS TRIGGER LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE owner TEXT; ref TEXT; ident TEXT; effective TEXT;
BEGIN
    ref := CASE WHEN TG_OP='DELETE' THEN OLD.subject_ref ELSE NEW.subject_ref END;
    ident := CASE WHEN TG_OP='DELETE' THEN OLD.knowledge_id ELSE NEW.knowledge_id END;
    SELECT user_email INTO owner FROM intelligence_knowledge WHERE knowledge_id=ident;
    IF owner IS NOT NULL THEN
        FOR effective IN SELECT ref
            UNION SELECT 'contact:'||i.contact_id FROM graph_identity_records i JOIN messaging_accounts a USING(account_id)
                WHERE 'identity:'||i.identity_id=ref AND a.user_email=owner AND i.contact_id IS NOT NULL
            UNION SELECT 'contact:'||c.contact_id FROM contacts c,unnest(c.emails) address
                WHERE ref='self' AND lower(address)=lower(owner)
        LOOP
            INSERT INTO knowledge_summaries(user_email,subject_ref) VALUES(owner,effective)
            ON CONFLICT(user_email,subject_ref) DO UPDATE SET version=knowledge_summaries.version+1,
                summary=NULL,next_attempt_at=NOW();
        END LOOP;
    END IF;
    RETURN NULL;
END;
$$;
