-- Install after the assignment writer. Freeze task audiences at their converted
-- graph grants. Joining or leaving a project never changes a record's grants.
CREATE OR REPLACE FUNCTION graph_project_endpoint() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE data jsonb; addr jsonb; owner_key text; scope bigint; n bigint;
BEGIN
    IF TG_OP='DELETE' THEN
        UPDATE graph_nodes SET retired_at=coalesce(retired_at,clock_timestamp()),current_eligible=false WHERE node_id=(
          SELECT node_id FROM graph_node_origins WHERE relation=TG_TABLE_NAME AND row_key=jsonb_build_array(to_jsonb(OLD)->>TG_ARGV[0]));
        RETURN OLD;
    END IF;
    data:=to_jsonb(NEW);
    addr:=jsonb_build_array(data->>TG_ARGV[0]);
    IF TG_ARGV[2]='account' THEN
        SELECT user_email INTO STRICT owner_key FROM messaging_accounts WHERE account_id=data->>'account_id';
    ELSIF TG_ARGV[2]='thread' THEN
        SELECT user_email INTO STRICT owner_key FROM conversation_threads WHERE id=data->>'thread_id';
    ELSIF TG_ARGV[2]<>'' THEN owner_key:=data->>TG_ARGV[2]; END IF;
    SELECT scope_id INTO scope FROM graph_scopes WHERE owner_email IS NOT DISTINCT FROM owner_key;
    IF scope IS NULL THEN
        INSERT INTO graph_scopes(owner_email) VALUES(owner_key)
        ON CONFLICT(owner_email) DO UPDATE SET owner_email=EXCLUDED.owner_email RETURNING scope_id INTO scope;
    END IF;
    -- A reused external address receives a fresh identity. Retained assertions
    -- keep pointing to the retired node, including if the replacement has another owner.
    SELECT node_id INTO n FROM graph_node_origins WHERE relation=TG_TABLE_NAME AND row_key=addr;
    IF n IS NOT NULL AND EXISTS(SELECT FROM graph_nodes WHERE node_id=n AND retired_at IS NOT NULL) THEN
        UPDATE graph_node_origins SET relation='retired:'||TG_TABLE_NAME,row_key=jsonb_build_array(addr,n)
          WHERE relation=TG_TABLE_NAME AND row_key=addr;
        n:=NULL;
    END IF;
    IF n IS NULL THEN
        n:=graph_new_node(TG_ARGV[1],scope);
        INSERT INTO graph_node_origins VALUES(TG_TABLE_NAME,addr,n);
    END IF;
    RETURN NEW;
END $$;
DO $$ DECLARE r record; BEGIN
    FOR r IN SELECT * FROM (VALUES
        ('intelligence_projects','project_id','project','user_email'),('todos','todo_id','task','analysis_owner'),
        ('conversation_threads','id','thread','user_email'),('messaging_conversations','conversation_id','conversation','account'),
        ('events','id','event',''),('documents','document_id','document',''),('contacts','contact_id','contact',''),
        ('conversation_messages','message_id','chat_message','thread'),
        ('news_topics','topic_id','feed',''),('news_story_clusters','cluster_id','story',''),
        ('news_story_mentions','mention_id','publisher_item',''),('daily_briefings','briefing_id','briefing','user_email'),
        ('daily_briefing_news_items','briefing_item_id','delivered_item','user_email'),
        ('messaging_accounts','account_id','provider_account','user_email'),
        ('intelligence_proposals','proposal_id','intelligence_proposal','user_email'),
        ('contact_enrichment_proposals','proposal_id','contact_proposal','user_email'),
        ('proposed_events','proposal_id','event_proposal','user_email'),
        ('messaging_identities','identity_id','identity','account'),('places','place_id','place',''),('contact_groups','group_id','contact_group','')) AS endpoints(tab,id,kind,owner_key)
    LOOP
        EXECUTE format('CREATE OR REPLACE TRIGGER graph_endpoint_lifecycle AFTER INSERT OR DELETE ON %I
          FOR EACH ROW EXECUTE FUNCTION graph_project_endpoint(%L,%L,%L)',r.tab,r.id,r.kind,r.owner_key);
    END LOOP;
END $$;

CREATE OR REPLACE VIEW graph_project_records WITH (security_barrier=true) AS
SELECT r.*,scope.owner_email,o.node_id FROM (
    SELECT 'event'::text kind,'events'::text relation,id record_id,coalesce(nullif(title,''),'Untitled event') title,
        start_date record_date,NULL::text provider FROM events
    UNION ALL SELECT 'document','documents',document_id,title,coalesce(document_date,created_at),NULL FROM documents
    UNION ALL SELECT 'thread','conversation_threads',id,coalesce(nullif(title,''),'Untitled chat'),updated_at,NULL FROM conversation_threads
    UNION ALL SELECT 'conversation','messaging_conversations',c.conversation_id,coalesce(nullif(c.title,''),c.external_id),
        NULL,a.provider FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
    UNION ALL SELECT 'task','todos',todo_id,description,created_at,NULL FROM todos
    UNION ALL SELECT 'contact','contacts',contact_id,display_name,NULL,NULL FROM contacts
) r JOIN graph_node_origins o ON o.relation=r.relation AND o.row_key=jsonb_build_array(r.record_id)
JOIN graph_nodes n USING(node_id) JOIN graph_scopes scope USING(scope_id)
WHERE graph_can_read_nodes(ARRAY[o.node_id]);

CREATE OR REPLACE VIEW graph_project_memberships WITH (security_barrier=true) AS
SELECT p.row_key->>0 AS project_id,n.kind,r.row_key->>0 AS record_id,
       e.predicate,e.basis_id AS membership_id,e.basis_version AS membership_version,
       CASE WHEN n.kind='event' THEN r.row_key->>0 END AS event_id,
       CASE WHEN n.kind='document' THEN r.row_key->>0 END AS document_id,
       CASE WHEN n.kind='thread' THEN r.row_key->>0 END AS thread_id,
       CASE WHEN n.kind='conversation' THEN r.row_key->>0 END AS conversation_id
FROM graph_readable_binary e JOIN graph_nodes n ON n.node_id=e.subject_id
JOIN graph_node_origins p ON p.node_id=e.object_id AND p.relation='intelligence_projects'
JOIN graph_node_origins r ON r.node_id=e.subject_id AND r.relation=CASE n.kind
 WHEN 'task' THEN 'todos' WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents' WHEN 'contact' THEN 'contacts'
 WHEN 'thread' THEN 'conversation_threads' WHEN 'conversation' THEN 'messaging_conversations' WHEN 'identity' THEN 'messaging_identities' END
WHERE e.predicate IN ('IN_PROJECT','WORKS_ON');

CREATE OR REPLACE VIEW graph_visible_tasks WITH (security_barrier=true) AS
SELECT t.todo_id,t.description,t.status,t.due_date,t.created_at,t.updated_at,t.analysis_owner,t.intelligence_manual_at,
    CASE n.kind WHEN 'principal' THEN 'user' ELSE n.kind END AS assignee_kind,
    origin.row_key->>0 AS assignee_ref
FROM todos t JOIN graph_node_origins o ON o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
LEFT JOIN graph_readable_binary e ON e.subject_id=o.node_id AND e.predicate='ASSIGNED_TO'
LEFT JOIN graph_nodes n ON n.node_id=e.object_id
LEFT JOIN graph_node_origins origin ON origin.node_id=n.node_id AND origin.relation=CASE n.kind
    WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' END
WHERE graph_can_read_nodes(ARRAY[o.node_id]);

CREATE OR REPLACE FUNCTION graph_project_link(pid text,record_kind text,rid text,adding boolean,
    expected_id bigint,expected_version integer,request_key text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE scope bigint:=graph_task_actor(); actor text:=current_setting('brain.graph_viewer');
    receipt graph_write_receipts%ROWTYPE; request_digest text; proj bigint; member bigint; pred text; prior graph_assertion_versions%ROWTYPE; basis bigint; stamp timestamptz;
BEGIN
    PERFORM 1 FROM intelligence_projects WHERE project_id=pid AND user_email=actor AND NOT archived FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unavailable project' USING ERRCODE='42501'; END IF;
    SELECT o.node_id INTO proj FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
      WHERE o.relation='intelligence_projects' AND o.row_key=jsonb_build_array(pid) AND n.scope_id=scope;
    SELECT r.node_id INTO member FROM graph_project_records r WHERE r.kind=record_kind AND r.record_id=rid;
    IF proj IS NULL OR member IS NULL OR NOT graph_can_read_nodes(ARRAY[proj,member]) OR
       (record_kind='task' AND NOT EXISTS(SELECT FROM todos WHERE todo_id=rid AND (analysis_owner IS NULL OR analysis_owner=actor))) THEN
        RAISE EXCEPTION 'Unavailable record' USING ERRCODE='42501';
    END IF;
    PERFORM 1 FROM graph_nodes WHERE node_id=member FOR SHARE;
    pred:=CASE record_kind WHEN 'contact' THEN 'WORKS_ON' ELSE 'IN_PROJECT' END;
    request_digest:=jsonb_build_array(pid,record_kind,rid,adding,expected_id,expected_version)::text;
    IF request_key IS NOT NULL THEN
        IF length(request_key) NOT BETWEEN 1 AND 160 THEN RAISE EXCEPTION 'Invalid operation key' USING ERRCODE='P4001'; END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended(jsonb_build_array(scope,'project_link',request_key)::text,0));
        SELECT * INTO receipt FROM graph_write_receipts r WHERE r.actor_scope=scope AND r.operation='project_link' AND r.request_key=graph_project_link.request_key;
        IF FOUND THEN
            IF receipt.digest<>request_digest THEN RAISE EXCEPTION 'Operation key reused' USING ERRCODE='P4001'; END IF;
            IF NOT graph_can_read_nodes(ARRAY[receipt.subject_id,proj]) OR NOT graph_can_read_version(receipt.assertion_id,receipt.assertion_version) THEN RAISE EXCEPTION 'Unavailable receipt' USING ERRCODE='42501'; END IF;
            RETURN;
        END IF;
    END IF;
    stamp:=clock_timestamp();
    SELECT * INTO prior FROM graph_assertion_versions v WHERE predicate=pred AND subject_id=member AND object_id=proj
       AND replaced_at IS NULL AND NOT archived_snapshot AND status='accepted' AND valid_during @> stamp FOR UPDATE;
    IF prior.assertion_id IS NOT NULL AND (prior.scope_id<>scope OR NOT graph_can_read_nodes(ARRAY[prior.assertion_id])) THEN
        RAISE EXCEPTION 'Unavailable membership' USING ERRCODE='42501'; END IF;
    IF adding THEN
        IF prior.assertion_id IS NOT NULL THEN basis:=prior.assertion_id; ELSE
        basis:=graph_new_node('assertion',scope);
        INSERT INTO graph_assertions(assertion_id,scope_id,predicate,shape) VALUES(basis,scope,pred,'binary');
        INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
            object_kind,status,recorded_at,valid_during,qualifiers)
          VALUES(basis,scope,1,pred,'binary',member,record_kind,proj,'project','accepted',stamp,tstzrange(stamp,NULL,'[)'),'{}');
        INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
          VALUES(scope,member,'project_linked',basis,1,proj,stamp);
        END IF;
    ELSE
        IF expected_id IS NULL OR expected_version IS NULL THEN RAISE EXCEPTION 'Membership version required' USING ERRCODE='P4001'; END IF;
        IF prior.assertion_id IS NULL THEN
            IF EXISTS(SELECT FROM graph_assertion_versions v WHERE v.assertion_id=expected_id AND v.version=expected_version+1
                AND v.replaced_at IS NULL AND v.scope_id=scope AND v.subject_id=member AND v.object_id=proj
                AND v.predicate=pred AND NOT upper_inf(v.valid_during) AND graph_can_read_nodes(ARRAY[v.assertion_id])) THEN RETURN; END IF;
            RAISE EXCEPTION 'Membership changed' USING ERRCODE='P4001';
        END IF;
        IF (expected_id,expected_version)<>(prior.assertion_id,prior.version) THEN RAISE EXCEPTION 'Membership changed' USING ERRCODE='P4001'; END IF;
        UPDATE graph_assertion_versions SET replaced_at=stamp WHERE assertion_id=expected_id AND version=expected_version;
        INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,subject_id,subject_kind,object_id,
          object_kind,status,recorded_at,valid_during,qualifiers)
        VALUES(expected_id,scope,expected_version+1,pred,'binary',member,record_kind,proj,'project','accepted',stamp,
          tstzrange(lower(prior.valid_during),stamp,'[)'),prior.qualifiers);
        INSERT INTO graph_citations SELECT assertion_id,expected_version+1,ordinal,source_id,source_kind,passage FROM graph_citations
          WHERE assertion_id=expected_id AND version=expected_version;
        INSERT INTO graph_changes(actor_scope,subject_id,change_kind,previous_assertion_id,previous_version,closed_version,
          assertion_id,assertion_version,old_object_id,new_object_id,changed_at)
          VALUES(scope,member,'project_unlinked',expected_id,expected_version,expected_version+1,expected_id,expected_version+1,proj,proj,stamp);
        basis:=expected_id;
    END IF;
    IF record_kind='task' AND (NOT adding OR prior.assertion_id IS NULL) THEN
        UPDATE todos SET updated_at=stamp, intelligence_manual_at=CASE
          WHEN current_setting('brain.intelligence_write',true)='on' THEN intelligence_manual_at ELSE stamp END
          WHERE todo_id=rid;
    END IF;
    IF request_key IS NOT NULL THEN
        INSERT INTO graph_write_receipts(actor_scope,operation,request_key,digest,subject_id,assertion_id,assertion_version)
        SELECT scope,'project_link',request_key,request_digest,member,basis,version FROM graph_assertion_versions
        WHERE assertion_id=basis AND replaced_at IS NULL AND NOT archived_snapshot;
    END IF;
END $$;
REVOKE ALL ON FUNCTION graph_project_link(text,text,text,boolean,bigint,integer,text),graph_project_endpoint() FROM PUBLIC;
