-- Run after conversion in the stopped-writer cutover transaction.
-- Compare typed addresses in both directions before dropping legacy storage.
SET LOCAL TIME ZONE 'UTC';
LOCK TABLE project_record_links,todos,intelligence_projects IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS (
 WITH canonical AS (
  SELECT p.row_key->>0 AS project_id,v.subject_kind AS kind,r.row_key->>0 AS record_id
  FROM graph_assertion_versions v
  JOIN graph_node_origins p ON p.node_id=v.object_id AND p.relation='intelligence_projects'
  JOIN graph_node_origins r ON r.node_id=v.subject_id AND r.relation=CASE v.subject_kind
   WHEN 'task' THEN 'todos' WHEN 'event' THEN 'events' WHEN 'document' THEN 'documents'
   WHEN 'thread' THEN 'conversation_threads' WHEN 'conversation' THEN 'messaging_conversations' END
  WHERE v.predicate='IN_PROJECT' AND v.status='accepted' AND NOT v.archived_snapshot
  AND v.replaced_at IS NULL AND v.valid_during @> statement_timestamp()
 )
 (SELECT * FROM project_members EXCEPT ALL SELECT * FROM canonical)
 UNION ALL (SELECT * FROM canonical EXCEPT ALL SELECT * FROM project_members)
 ) THEN RAISE EXCEPTION 'Project membership parity failed'; END IF;
END $$;
-- Every legacy task association must have exactly one converted episode.
DO $$ DECLARE pair record; matches boolean; BEGIN
    FOR pair IN SELECT * FROM (VALUES('todo_contacts','contact_id','contacts','TASK_CONTACT'),
        ('todo_places','place_id','places','TASK_PLACE'),('todo_events','event_id','events','TASK_EVENT')) a(tab,col,origin,pred)
    LOOP
        EXECUTE format('LOCK TABLE %I IN ACCESS EXCLUSIVE MODE',pair.tab);
        EXECUTE format('WITH canonical AS (
          SELECT t.row_key->>0 AS todo_id,r.row_key->>0 AS id FROM graph_assertion_versions v
          JOIN graph_node_origins t ON t.node_id=v.subject_id AND t.relation=''todos''
          JOIN graph_node_origins r ON r.node_id=v.object_id AND r.relation=$1
          WHERE v.predicate=$2 AND v.status=''accepted'' AND v.replaced_at IS NULL AND NOT v.archived_snapshot AND v.valid_during @> statement_timestamp()
        ) SELECT NOT EXISTS((SELECT todo_id,%1$I FROM %2$I EXCEPT ALL TABLE canonical)
            UNION ALL (TABLE canonical EXCEPT ALL SELECT todo_id,%1$I FROM %2$I))',pair.col,pair.tab)
        INTO matches USING pair.origin,pair.pred;
        IF NOT matches THEN RAISE EXCEPTION 'Task association parity failed'; END IF;
        EXECUTE format('DROP TABLE %I RESTRICT',pair.tab);
    END LOOP;
END $$;
LOCK TABLE intelligence_task_evidence IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(WITH rows AS (
  SELECT o.row_key->>0 AS todo_id,s.owner_email AS user_email,a.action,a.recorded_at,
    coalesce((SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
        WHERE c.record_id=a.action_id AND c.path='evidence.source_id'),'[]'::jsonb) AS evidence
  FROM graph_task_actions a JOIN graph_nodes n ON n.node_id=a.action_id JOIN graph_scopes s USING(scope_id)
  JOIN graph_structure e ON e.basis_id=a.action_id AND e.predicate='ACTION_ON'
  JOIN graph_node_origins o ON o.node_id=e.object_id AND o.relation='todos'
 )
 (SELECT todo_id,user_email,action,recorded_at,evidence FROM intelligence_task_evidence EXCEPT ALL TABLE rows)
 UNION ALL (TABLE rows EXCEPT ALL SELECT todo_id,user_email,action,recorded_at,evidence FROM intelligence_task_evidence)
 ) THEN RAISE EXCEPTION 'Task action or citation parity failed'; END IF;
END $$;
DROP TABLE intelligence_task_evidence RESTRICT;
LOCK TABLE contact_relationships IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(WITH rows AS (
  SELECT v.qualifiers->>'relationship_id' AS relationship_id,
    v.qualifiers->>'from_contact_id' AS from_contact_id,v.qualifiers->>'to_contact_id' AS to_contact_id,
    v.qualifiers->>'relationship_type' AS relationship_type,v.qualifiers->>'reciprocal_type' AS reciprocal_type
  FROM graph_assertion_versions v WHERE v.subject_kind='contact' AND v.object_kind='contact'
  AND v.qualifiers ? 'relationship_id' AND v.status='accepted' AND v.replaced_at IS NULL AND NOT v.archived_snapshot AND v.valid_during @> statement_timestamp()
 )
 (SELECT relationship_id,from_contact_id,to_contact_id,relationship_type,reciprocal_type FROM contact_relationships EXCEPT ALL TABLE rows)
 UNION ALL (TABLE rows EXCEPT ALL SELECT relationship_id,from_contact_id,to_contact_id,relationship_type,reciprocal_type FROM contact_relationships)
 ) THEN RAISE EXCEPTION 'Contact relationship parity failed'; END IF;
END $$;
DROP TABLE contact_relationships RESTRICT;
-- Compare each retained attribute, including labels, confidence and timestamps.
DO $$ DECLARE pair record; matches boolean; BEGIN
    FOR pair IN SELECT * FROM (VALUES
      ('messaging_memberships','OBSERVED_PARTICIPATION'),('event_photo_contacts','PICTURES'),('event_photos','ATTACHED_ASSET'),
      ('event_contacts','EVENT_CONTACT'),('document_contacts','DOCUMENT_CONTACT'),
      ('contact_places','ASSOCIATED_PLACE'),('contact_group_members','MEMBER_OF_GROUP')) list(tab,pred)
    LOOP
        EXECUTE format('LOCK TABLE %I IN ACCESS EXCLUSIVE MODE',pair.tab);
        EXECUTE format('WITH canonical AS (
          SELECT v.qualifiers AS data FROM graph_assertion_versions v WHERE predicate=$1 AND status=''accepted''
             AND NOT archived_snapshot AND replaced_at IS NULL AND valid_during @> statement_timestamp()
        ) SELECT NOT EXISTS((SELECT to_jsonb(t) FROM %1$I t EXCEPT ALL TABLE canonical)
            UNION ALL (TABLE canonical EXCEPT ALL SELECT to_jsonb(t) FROM %1$I t))',pair.tab)
        INTO matches USING pair.pred;
        IF NOT matches THEN RAISE EXCEPTION 'Association projection parity failed'; END IF;
        EXECUTE format('DROP TABLE %I RESTRICT',pair.tab);
    END LOOP;
END $$;
LOCK TABLE events IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(WITH projected AS (
    SELECT o.row_key->>0 AS id,r.row_key->>0 AS place_id FROM graph_assertion_versions v
    JOIN graph_node_origins o ON o.node_id=v.subject_id AND o.relation='events'
    JOIN graph_node_origins r ON r.node_id=v.object_id AND r.relation='places'
    WHERE v.predicate='AT_PLACE' AND v.status='accepted' AND v.replaced_at IS NULL AND NOT v.archived_snapshot AND v.valid_during @> v.occurrence_at
 ) (SELECT id,place_id FROM events WHERE place_id IS NOT NULL EXCEPT ALL TABLE projected)
 UNION ALL (TABLE projected EXCEPT ALL SELECT id,place_id FROM events WHERE place_id IS NOT NULL))
 THEN RAISE EXCEPTION 'Venue parity failed'; END IF;
END $$;
LOCK TABLE messaging_identity_links,messaging_identities IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(WITH projected AS (
    SELECT i.row_key->>0 AS identity_id,c.row_key->>0 AS contact_id,v.qualifiers->>'link_origin' AS link_origin
    FROM graph_binary_heads v JOIN graph_node_origins i ON i.node_id=v.subject_id AND i.relation='messaging_identities'
    JOIN graph_node_origins c ON c.node_id=v.object_id AND c.relation='contacts' WHERE v.predicate='RESOLVES_TO'
 )
 (SELECT identity_id,contact_id,link_origin FROM messaging_identities WHERE contact_id IS NOT NULL EXCEPT ALL TABLE projected)
 UNION ALL (TABLE projected EXCEPT ALL SELECT identity_id,contact_id,link_origin FROM messaging_identities WHERE contact_id IS NOT NULL))
 OR (SELECT count(*) FROM messaging_identity_links)<>(SELECT count(*) FROM graph_identity_transitions)
 THEN RAISE EXCEPTION 'Messenger identity conversion parity failed'; END IF;
END $$;
DROP TRIGGER knowledge_identity_relink ON messaging_identities;
DROP FUNCTION knowledge_identity_change() RESTRICT;
ALTER TABLE messaging_identities DROP COLUMN contact_id RESTRICT,DROP COLUMN link_origin RESTRICT;
DROP TABLE messaging_identity_links RESTRICT;
DROP VIEW events_with_places RESTRICT;
ALTER TABLE events DROP COLUMN place_id RESTRICT;
DROP VIEW project_members RESTRICT;
DROP VIEW project_record_catalog RESTRICT;
DROP TABLE project_record_links RESTRICT;
LOCK TABLE intelligence_projects IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(SELECT FROM intelligence_projects p JOIN graph_node_origins o ON o.relation='intelligence_projects'
   AND o.row_key=jsonb_build_array(p.project_id) WHERE p.evidence IS DISTINCT FROM coalesce(
     (SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
      WHERE c.record_id=o.node_id AND c.path='evidence.source_id'),'[]'::jsonb)) THEN
     RAISE EXCEPTION 'Project evidence parity failed'; END IF;
END $$;
ALTER TABLE intelligence_projects DROP COLUMN evidence RESTRICT;

-- Freeze the reviewed conversion ledger before removing the legacy columns it inspected.
CREATE TABLE graph_identity_rehearsal.cutover_reference_receipts AS
    TABLE graph_identity_rehearsal.cutover_reference_map;
REVOKE ALL ON graph_identity_rehearsal.cutover_reference_receipts FROM PUBLIC;
DROP VIEW graph_identity_rehearsal.cutover_reference_map RESTRICT;
CREATE OR REPLACE TRIGGER intelligence_manual_task BEFORE UPDATE OF description,status,due_date ON todos FOR EACH ROW EXECUTE FUNCTION intelligence_protect_manual_task();
ALTER TABLE todos DROP COLUMN project_id RESTRICT, DROP COLUMN assignee_kind RESTRICT, DROP COLUMN assignee_ref RESTRICT;

LOCK TABLE knowledge_entities IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF EXISTS(WITH projected AS (
   SELECT s.owner_email AS user_email,a.entity_ref,a.kind,a.label FROM graph_subject_aliases a JOIN graph_scopes s USING(scope_id)
 ) (TABLE knowledge_entities EXCEPT ALL TABLE projected) UNION ALL (TABLE projected EXCEPT ALL TABLE knowledge_entities)) THEN
     RAISE EXCEPTION 'Subject alias parity failed'; END IF;
END $$;
DROP TABLE knowledge_entities RESTRICT;
