-- Install with the trusted graph schema first and native archive schema second.
INSERT INTO graph_predicates VALUES('THREAD_PARENT','structural','HAS_THREAD_REPLY',false) ON CONFLICT DO NOTHING;
INSERT INTO graph_endpoint_types VALUES('THREAD_PARENT','message','message') ON CONFLICT DO NOTHING;
CREATE OR REPLACE VIEW graph_archive_reply_projection AS
SELECT a.node_id AS subject_id,r.predicate,b.node_id AS object_id,a.node_id AS basis_id
FROM graph_node_origins a JOIN messaging_reply_targets r ON r.message_id=a.row_key->>0
JOIN graph_node_origins b ON b.relation='messaging_messages' AND b.row_key=jsonb_build_array(r.target)
WHERE a.relation='messaging_messages';
ANALYZE graph_node_origins;
ANALYZE messaging_messages;
ANALYZE messaging_conversations;
ANALYZE messaging_identities;
ANALYZE messaging_message_redirects;
ANALYZE messaging_identity_mappings;
-- graph release section --
DELETE FROM graph_structure WHERE predicate IN ('REPLY_TO','THREAD_PARENT');
INSERT INTO graph_structure
SELECT basis_id,predicate,subject_id,'message',object_id,'message' FROM graph_archive_reply_projection;
-- graph release section --
-- Native revision and structural changes use the same transaction/outbox as assignments.
ALTER TABLE graph_changes ALTER COLUMN assertion_id DROP NOT NULL, ALTER COLUMN assertion_version DROP NOT NULL,
    ALTER COLUMN new_object_id DROP NOT NULL;
DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid='graph_changes'::regclass AND conname='graph_change_basis') THEN
    ALTER TABLE graph_changes ADD CONSTRAINT graph_change_basis CHECK(
        CASE WHEN change_kind IN ('message_revision','message_withheld','message_access','reply_added','reply_removed',
          'thread_parent_added','thread_parent_removed') THEN assertion_id IS NULL AND assertion_version IS NULL
          ELSE assertion_id IS NOT NULL AND assertion_version IS NOT NULL AND new_object_id IS NOT NULL END);
END IF; END $$;
CREATE TABLE IF NOT EXISTS graph_message_heads (
    message_node bigint PRIMARY KEY REFERENCES graph_nodes,
    revision_node bigint REFERENCES graph_nodes,
    evidence_node bigint REFERENCES graph_nodes,
    withheld boolean NOT NULL
);
-- Baseline current pointers before replaying or repairing old archive records.
-- Re-delivering a previously captured projection must not manufacture a change.
ANALYZE messaging_revisions;
ANALYZE intelligence_sources;
-- graph release section --
WITH latest_message_sources AS (
    SELECT owner_email,entity_id,max(source_id) AS source_id
    FROM intelligence_sources WHERE kind='message' GROUP BY owner_email,entity_id
)
INSERT INTO graph_message_heads(message_node,revision_node,evidence_node,withheld)
SELECT n.node_id,rv.node_id,ev.node_id,(m.deleted OR m.revision_conflict OR m.head_conflict OR m.provisional_sender)
FROM messaging_messages m JOIN graph_node_origins n ON n.relation='messaging_messages' AND n.row_key=jsonb_build_array(m.message_id)
LEFT JOIN LATERAL (
    SELECT r.revision_hash FROM messaging_revisions r WHERE r.message_id=m.message_id AND r.source_time=m.effective_at
    AND r.kind=CASE m.revision_priority WHEN 0 THEN 'message' WHEN 1 THEN 'edit' ELSE 'revoke' END
    AND (m.deleted OR (r.body,r.attachments)=(m.body,m.attachments))
    ORDER BY r.revision_hash LIMIT 1
) head ON true
LEFT JOIN graph_node_origins rv ON rv.relation='messaging_revisions' AND rv.row_key=jsonb_build_array(m.message_id,head.revision_hash)
LEFT JOIN messaging_accounts a ON a.account_id=m.account_id
LEFT JOIN latest_message_sources latest ON latest.owner_email=a.user_email AND latest.entity_id=m.message_id
LEFT JOIN graph_node_origins ev ON ev.relation='intelligence_sources' AND ev.row_key=jsonb_build_array(latest.source_id::text)
ON CONFLICT DO NOTHING;
-- graph release section --
ANALYZE graph_message_heads;
UPDATE graph_nodes n SET current_eligible=false FROM graph_node_origins o
JOIN graph_node_origins m ON m.relation='messaging_messages' AND m.row_key=jsonb_build_array(o.row_key->>0)
JOIN graph_message_heads h ON h.message_node=m.node_id
WHERE o.relation='messaging_revisions' AND n.node_id=o.node_id AND n.current_eligible
AND (h.withheld OR n.node_id IS DISTINCT FROM h.revision_node);

CREATE OR REPLACE FUNCTION graph_record_message_head(msg bigint,revision bigint,evidence bigint,hidden boolean)
RETURNS void LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE old graph_message_heads%ROWTYPE;
BEGIN
    SELECT * INTO old FROM graph_message_heads WHERE message_node=msg FOR UPDATE;
    IF FOUND AND (old.revision_node,old.evidence_node,old.withheld) IS NOT DISTINCT FROM (revision,evidence,hidden) THEN RETURN; END IF;
    INSERT INTO graph_message_heads VALUES(msg,revision,evidence,hidden) ON CONFLICT(message_node) DO UPDATE
        SET revision_node=EXCLUDED.revision_node,evidence_node=EXCLUDED.evidence_node,withheld=EXCLUDED.withheld;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,old_object_id,new_object_id,changed_at)
        SELECT scope_id,msg,CASE WHEN hidden THEN 'message_withheld' ELSE 'message_revision' END,
            old.evidence_node,evidence,clock_timestamp() FROM graph_nodes WHERE node_id=msg;
END $$;
CREATE OR REPLACE FUNCTION graph_message_access_change() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE conv text;
BEGIN
    IF TG_TABLE_NAME='messaging_sources' THEN
        SELECT conversation_id INTO conv FROM messaging_conversations
          WHERE account_id=NEW.account_id AND external_id=NEW.archive_chat;
    ELSE conv:=NEW.conversation_id; END IF;
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,changed_at)
        SELECT n.scope_id,n.node_id,'message_access',clock_timestamp() FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
        WHERE o.relation='messaging_conversations' AND o.row_key=jsonb_build_array(conv);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER graph_source_access AFTER UPDATE OF selected,available ON messaging_sources FOR EACH ROW
WHEN ((NEW.selected,NEW.available) IS DISTINCT FROM (OLD.selected,OLD.available)) EXECUTE FUNCTION graph_message_access_change();
CREATE OR REPLACE TRIGGER graph_chat_access AFTER UPDATE OF analysis_excluded ON messaging_conversations FOR EACH ROW
WHEN (NEW.analysis_excluded IS DISTINCT FROM OLD.analysis_excluded) EXECUTE FUNCTION graph_message_access_change();
REVOKE ALL ON FUNCTION graph_record_message_head(bigint,bigint,bigint,boolean),graph_message_access_change() FROM PUBLIC;

CREATE OR REPLACE FUNCTION graph_refresh_replies(mid text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE affected bigint[];
BEGIN
    SELECT array_agg(o.node_id) INTO affected FROM graph_node_origins o
    JOIN (SELECT mid AS id UNION
          SELECT r.message_id FROM messaging_messages m JOIN messaging_conversations c USING(conversation_id)
          JOIN messaging_messages r ON r.account_id=m.account_id AND (r.reply_id=m.external_id OR r.thread_parent=m.external_id)
          WHERE m.message_id=mid AND (r.reply_chat=c.external_id OR (r.reply_chat IS NULL AND r.conversation_id=m.conversation_id))) candidates
    ON o.row_key=jsonb_build_array(candidates.id) WHERE o.relation='messaging_messages';
    WITH removed AS (
        DELETE FROM graph_structure e WHERE e.subject_id=ANY(affected) AND e.predicate IN ('REPLY_TO','THREAD_PARENT')
        AND NOT EXISTS(SELECT FROM graph_archive_reply_projection r WHERE (r.subject_id,r.predicate,r.object_id)=(e.subject_id,e.predicate,e.object_id))
        RETURNING e.subject_id,e.predicate,e.object_id)
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,old_object_id,changed_at)
    SELECT n.scope_id,r.subject_id,CASE r.predicate WHEN 'REPLY_TO' THEN 'reply_removed' ELSE 'thread_parent_removed' END,r.object_id,clock_timestamp()
      FROM removed r JOIN graph_nodes n ON n.node_id=r.subject_id;
    WITH added AS (
        INSERT INTO graph_structure SELECT basis_id,predicate,subject_id,'message',object_id,'message'
            FROM graph_archive_reply_projection WHERE subject_id=ANY(affected)
            ON CONFLICT DO NOTHING RETURNING subject_id,predicate,object_id)
    INSERT INTO graph_changes(actor_scope,subject_id,change_kind,new_object_id,changed_at)
    SELECT n.scope_id,r.subject_id,CASE r.predicate WHEN 'REPLY_TO' THEN 'reply_added' ELSE 'thread_parent_added' END,r.object_id,clock_timestamp()
      FROM added r JOIN graph_nodes n ON n.node_id=r.subject_id;
END $$;

CREATE OR REPLACE VIEW graph_messenger_denials AS
SELECT o.node_id FROM graph_node_origins o JOIN messaging_conversations c ON c.conversation_id=o.row_key->>0
JOIN messaging_accounts a USING(account_id) WHERE o.relation='messaging_conversations' AND
(c.analysis_excluded OR (c.kind='channel' AND a.provider<>'teams') OR (a.provider='teams' AND NOT EXISTS
    (SELECT FROM messaging_sources s WHERE s.account_id=c.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available)))
UNION ALL SELECT o.node_id FROM graph_node_origins o JOIN messaging_messages m ON m.message_id=o.row_key->>0
WHERE o.relation='messaging_messages' AND (m.deleted OR m.provisional_sender OR m.revision_conflict OR m.head_conflict OR EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id));
-- Conversation selection is now evaluated inside each traversal.
UPDATE graph_nodes n SET current_eligible=true FROM graph_node_origins o WHERE o.node_id=n.node_id AND o.relation='messaging_conversations' AND NOT n.current_eligible;

CREATE OR REPLACE FUNCTION graph_archive_node(tab text, addr jsonb, k text, authority bigint) RETURNS bigint
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE n bigint;
BEGIN
    SELECT node_id INTO n FROM graph_node_origins WHERE relation=tab AND row_key=addr;
    IF n IS NULL THEN
        n:=graph_new_node(k,authority);
        INSERT INTO graph_node_origins VALUES(tab,addr,n);
    END IF;
    RETURN n;
END $$;
CREATE OR REPLACE FUNCTION graph_sync_message(mid text) RETURNS void
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE m messaging_messages%ROWTYPE; scope bigint; msg bigint; conv bigint; author bigint; root bigint;
    rev bigint; head_rev bigint; head_evidence bigint; item record; latest bigint; owner_key text; alias_id text;
BEGIN
    SELECT * INTO STRICT m FROM messaging_messages WHERE message_id=mid;
    SELECT user_email INTO STRICT owner_key FROM messaging_accounts WHERE account_id=m.account_id;
    INSERT INTO graph_scopes(owner_email) VALUES(owner_key) ON CONFLICT DO NOTHING;
    SELECT scope_id INTO STRICT scope FROM graph_scopes WHERE owner_email=owner_key;
    msg:=graph_archive_node('messaging_messages',jsonb_build_array(mid),'message',scope);
    conv:=graph_archive_node('messaging_conversations',jsonb_build_array(m.conversation_id),'conversation',scope);
    author:=graph_archive_node('messaging_identities',jsonb_build_array(m.sender_identity_id),'identity',scope);
    UPDATE graph_nodes SET current_eligible=NOT(m.deleted OR m.revision_conflict OR m.head_conflict) WHERE node_id=msg;
    DELETE FROM graph_structure WHERE basis_id=msg AND predicate='AUTHORED_BY' AND (object_id<>author OR m.provisional_sender);
    INSERT INTO graph_structure VALUES(msg,'IN_CONVERSATION',msg,'message',conv,'conversation') ON CONFLICT DO NOTHING;
    IF NOT m.provisional_sender THEN
        INSERT INTO graph_structure VALUES(msg,'AUTHORED_BY',msg,'message',author,'identity') ON CONFLICT DO NOTHING;
    END IF;
    FOR item IN SELECT r.* FROM messaging_revisions r WHERE r.message_id=mid ORDER BY revision_hash DESC LOOP
        rev:=graph_archive_node('messaging_revisions',jsonb_build_array(mid,item.revision_hash),'message_revision',scope);
        INSERT INTO graph_structure VALUES(rev,'REVISION_OF',rev,'message_revision',msg,'message') ON CONFLICT DO NOTHING;
        IF item.source_time=m.effective_at AND item.kind=(CASE m.revision_priority WHEN 0 THEN 'message' WHEN 1 THEN 'edit' ELSE 'revoke' END)
            AND (m.deleted OR (item.body,item.attachments)=(m.body,m.attachments)) THEN head_rev:=rev; END IF;
        UPDATE graph_nodes SET current_eligible=(item.source_time=m.effective_at AND item.body=m.body AND item.attachments=m.attachments
          AND item.kind=CASE m.revision_priority WHEN 0 THEN 'message' WHEN 1 THEN 'edit' ELSE 'revoke' END)
        WHERE node_id=rev;
    END LOOP;
    -- Reuse the native message's original root, including older pinned snapshots.
    SELECT node_id INTO root FROM graph_node_origins WHERE relation='messaging_source_root' AND row_key=jsonb_build_array(mid);
    IF root IS NULL THEN
        SELECT g.object_id INTO root FROM intelligence_sources s JOIN graph_node_origins o
        ON o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(s.source_id::text)
        JOIN graph_structure g ON g.basis_id=o.node_id AND g.predicate='SOURCE_ROOT'
        WHERE s.entity_id=mid AND s.kind='message' AND s.owner_email=owner_key LIMIT 1;
        IF root IS NULL THEN root:=graph_new_node('source_root',scope); END IF;
        INSERT INTO graph_node_origins VALUES('messaging_source_root',jsonb_build_array(mid),root);
    END IF;
    INSERT INTO graph_required_inputs VALUES(root,msg) ON CONFLICT DO NOTHING;
    SELECT max(source_id) INTO latest FROM intelligence_sources WHERE kind='message' AND entity_id=mid AND owner_email=owner_key;
    FOR item IN SELECT s.source_id,s.entity_id FROM intelligence_sources s WHERE s.kind='message' AND s.owner_email=owner_key AND
        (s.entity_id=mid OR s.entity_id IN(SELECT old_id FROM messaging_message_redirects WHERE current_id=mid)) LOOP
        rev:=graph_archive_node('intelligence_sources',jsonb_build_array(item.source_id::text),'source_revision',scope);
        DELETE FROM graph_structure WHERE basis_id=rev AND predicate IN ('SOURCE_RECORD','SOURCE_ROOT');
        INSERT INTO graph_structure VALUES(rev,'SOURCE_ROOT',rev,'source_revision',root,'source_root'),
            (rev,'SOURCE_RECORD',rev,'source_revision',msg,'message');
        IF item.source_id=latest THEN head_evidence:=rev; END IF;
        UPDATE graph_nodes SET current_eligible=(item.source_id IS NOT DISTINCT FROM latest AND NOT m.provisional_sender) WHERE node_id=rev;
    END LOOP;
    PERFORM graph_record_message_head(msg,head_rev,head_evidence,m.deleted OR m.revision_conflict OR m.head_conflict OR m.provisional_sender);
    PERFORM graph_refresh_replies(mid);
    FOR alias_id IN SELECT old_id FROM messaging_message_redirects WHERE current_id=mid LOOP
        PERFORM graph_record_message_head(h.message_node,h.revision_node,h.evidence_node,true) FROM graph_message_heads h
          JOIN graph_node_origins o ON o.node_id=h.message_node WHERE o.relation='messaging_messages' AND o.row_key=jsonb_build_array(alias_id);
        UPDATE graph_nodes n SET current_eligible=false FROM graph_node_origins o WHERE n.node_id=o.node_id
            AND o.relation IN ('messaging_messages','messaging_revisions') AND o.row_key->>0=alias_id;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION graph_archive_node(text,jsonb,text,bigint),graph_sync_message(text) FROM PUBLIC;

-- The same proof is required for repairs during cutover and for a mapping
-- arriving after both transport records. The mapping attests authorship only.
CREATE OR REPLACE FUNCTION graph_reconcile_whatsapp(original text, mutation text) RETURNS boolean
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE o messaging_messages%ROWTYPE; e messaging_messages%ROWTYPE; head messaging_revisions%ROWTYPE;
    quote jsonb; content messaging_revisions%ROWTYPE;
BEGIN
    SELECT * INTO STRICT o FROM messaging_messages WHERE message_id=original FOR UPDATE;
    SELECT * INTO STRICT e FROM messaging_messages WHERE message_id=mutation FOR UPDATE;
    IF original=mutation OR (o.account_id,o.conversation_id,o.external_id,o.outgoing) IS DISTINCT FROM
        (e.account_id,e.conversation_id,e.external_id,e.outgoing) OR o.sent_at>e.effective_at
        OR NOT EXISTS(SELECT FROM messaging_accounts WHERE account_id=o.account_id AND provider='whatsapp')
        OR NOT EXISTS(SELECT FROM messaging_revisions WHERE message_id=original AND kind='message')
        OR EXISTS(SELECT FROM messaging_revisions WHERE message_id=mutation AND kind='message')
        OR NOT EXISTS(SELECT FROM messaging_revisions WHERE message_id=mutation AND kind IN ('edit','revoke'))
        OR (SELECT count(*) FROM messaging_messages m WHERE m.account_id=o.account_id AND m.conversation_id=o.conversation_id
            AND m.external_id=o.external_id AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id))<>2
        OR NOT EXISTS(SELECT FROM messaging_identities a,messaging_identities b,messaging_identity_mappings v
            WHERE a.identity_id=o.sender_identity_id AND b.identity_id=e.sender_identity_id AND v.account_id=o.account_id AND NOT v.conflicted
            AND ((v.lid,v.phone)=(a.external_id,b.external_id) OR (v.phone,v.lid)=(a.external_id,b.external_id))) THEN RETURN false;
    END IF;
    INSERT INTO messaging_revision_author_proofs
        SELECT original,v.account_id,v.lid,v.phone FROM messaging_identity_mappings v,messaging_identities a,messaging_identities b
        WHERE v.account_id=o.account_id AND NOT v.conflicted AND a.identity_id=o.sender_identity_id AND b.identity_id=e.sender_identity_id
        AND ((v.lid,v.phone)=(a.external_id,b.external_id) OR (v.phone,v.lid)=(a.external_id,b.external_id))
        ON CONFLICT DO NOTHING;
    INSERT INTO messaging_message_redirects VALUES(mutation,original);
    INSERT INTO messaging_revisions(message_id,revision_hash,kind,source_time,body,attachments,origin,observed_at,routing)
      SELECT original,revision_hash,kind,source_time,body,attachments,origin,observed_at,routing
      FROM messaging_revisions WHERE message_id=mutation ON CONFLICT DO NOTHING;
    SELECT * INTO head FROM messaging_revisions WHERE message_id=original
      ORDER BY (kind='revoke') DESC,(kind='edit') DESC,source_time DESC,revision_hash LIMIT 1;
    SELECT * INTO content FROM messaging_revisions WHERE message_id=original AND kind<>'revoke'
      ORDER BY (kind='edit') DESC,source_time DESC,revision_hash LIMIT 1;
    SELECT routing INTO quote FROM messaging_revisions WHERE message_id=original AND kind<>'revoke' AND routing ? 'reply_id'
      ORDER BY (kind='edit') DESC,source_time DESC,revision_hash LIMIT 1;
    UPDATE messaging_messages SET body=content.body,attachments=content.attachments,
      effective_at=head.source_time,revision_priority=CASE head.kind WHEN 'revoke' THEN 2 WHEN 'edit' THEN 1 ELSE 0 END,
      deleted=head.kind='revoke',forwarded=o.forwarded OR e.forwarded OR coalesce((content.routing->>'forwarded')::boolean,false),
      reply_id=quote->>'reply_id',reply_chat=CASE WHEN (quote->>'unresolved_quote_scope')::boolean THEN 'unresolved' ELSE quote->>'reply_chat' END,
      reply_sender=quote->>'reply_sender',revision_conflict=false,
      head_conflict=EXISTS(SELECT FROM messaging_revisions r WHERE r.message_id=original AND r.kind=head.kind AND r.source_time=head.source_time
          AND (r.body,r.attachments) IS DISTINCT FROM (head.body,head.attachments))
      WHERE message_id=original;
    PERFORM graph_sync_message(original);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION graph_reconcile_whatsapp(text,text),graph_refresh_replies(text) FROM PUBLIC;

-- Trusted reader session binds the authenticated owner. Native source selection
-- and all graph grants are checked before exposing a head or its reply target.
CREATE OR REPLACE VIEW graph_reader_messages AS
SELECT m.* FROM messaging_current_messages m JOIN graph_node_origins o
 ON o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
WHERE NOT m.provisional_sender AND graph_can_read_nodes(ARRAY[o.node_id]);
CREATE OR REPLACE VIEW graph_context_messages AS
SELECT m.*,link.target AS resolved_reply,link.parent AS resolved_parent FROM graph_reader_messages m
JOIN graph_node_origins o ON o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
LEFT JOIN LATERAL (
    SELECT max(d.row_key->>0) FILTER(WHERE e.predicate='REPLY_TO') AS target,
           max(d.row_key->>0) FILTER(WHERE e.predicate='THREAD_PARENT') AS parent
    FROM graph_structure e JOIN graph_node_origins d ON d.node_id=e.object_id AND d.relation='messaging_messages'
    WHERE e.basis_id=o.node_id AND e.predicate IN ('REPLY_TO','THREAD_PARENT')
      AND graph_can_read_nodes(ARRAY[e.basis_id,e.subject_id,e.object_id])
) link ON true WHERE NOT m.provisional_sender;
