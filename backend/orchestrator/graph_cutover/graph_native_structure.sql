-- A native FK or provider record owns these structural edges. Apply its
-- projection in the same transaction, including links whose target arrives later.
CREATE OR REPLACE FUNCTION graph_native_link(own_table text, own_id text, pred text,
 target_table text, target_key text) RETURNS void LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE src graph_nodes; dest graph_nodes;
BEGIN
 SELECT n.* INTO STRICT src FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
 WHERE o.relation=own_table AND o.row_key=jsonb_build_array(own_id);
 SELECT n.* INTO dest FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
 WHERE o.relation=target_table AND o.row_key=jsonb_build_array(target_key) AND n.retired_at IS NULL
 AND (n.scope_id=src.scope_id OR EXISTS(SELECT FROM graph_scopes WHERE scope_id=n.scope_id AND owner_email IS NULL));
 DELETE FROM graph_structure WHERE basis_id=src.node_id AND predicate=pred
   AND object_id IS DISTINCT FROM dest.node_id;
 IF dest.node_id IS NOT NULL THEN
   INSERT INTO graph_structure VALUES(src.node_id,pred,src.node_id,src.kind,dest.node_id,dest.kind) ON CONFLICT DO NOTHING;
 END IF;
END $$;
CREATE OR REPLACE FUNCTION graph_native_structure_changed() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE child record;
BEGIN
 CASE TG_TABLE_NAME
 WHEN 'conversation_messages' THEN
   UPDATE graph_nodes n SET current_eligible=(NEW.role='user') FROM graph_node_origins o WHERE n.node_id=o.node_id
     AND o.relation=TG_TABLE_NAME AND o.row_key=jsonb_build_array(NEW.message_id::text);
   PERFORM graph_native_link(TG_TABLE_NAME,NEW.message_id::text,'IN_THREAD','conversation_threads',NEW.thread_id);
 WHEN 'contact_groups' THEN
   PERFORM graph_native_link(TG_TABLE_NAME,NEW.group_id,'GROUP_OWNER','contacts',NEW.owner_contact_id);
 WHEN 'news_story_mentions' THEN
   PERFORM graph_native_link(TG_TABLE_NAME,NEW.mention_id,'STORY_MENTION','news_story_clusters',NEW.cluster_id);
 WHEN 'daily_briefing_news_items' THEN
   PERFORM graph_native_link(TG_TABLE_NAME,NEW.briefing_item_id,'DELIVERED_IN','daily_briefings',NEW.briefing_id);
   PERFORM graph_native_link(TG_TABLE_NAME,NEW.briefing_item_id,'DELIVERED_STORY','news_story_clusters',NEW.cluster_id);
 WHEN 'daily_briefings' THEN
   FOR child IN SELECT briefing_item_id FROM daily_briefing_news_items WHERE briefing_id=NEW.briefing_id AND user_email=NEW.user_email LOOP
     PERFORM graph_native_link('daily_briefing_news_items',child.briefing_item_id,'DELIVERED_IN',TG_TABLE_NAME,NEW.briefing_id);
   END LOOP;
 WHEN 'news_story_clusters' THEN
   FOR child IN SELECT briefing_item_id FROM daily_briefing_news_items WHERE cluster_id=NEW.cluster_id LOOP
     PERFORM graph_native_link('daily_briefing_news_items',child.briefing_item_id,'DELIVERED_STORY',TG_TABLE_NAME,NEW.cluster_id);
   END LOOP;
 END CASE;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT OR UPDATE OF role,thread_id ON conversation_messages
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT OR UPDATE OF owner_contact_id ON contact_groups
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT OR UPDATE OF cluster_id ON news_story_mentions
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT OR UPDATE OF cluster_id,briefing_id ON daily_briefing_news_items
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT ON daily_briefings
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
CREATE OR REPLACE TRIGGER graph_native_structure AFTER INSERT ON news_story_clusters
 FOR EACH ROW EXECUTE FUNCTION graph_native_structure_changed();
REVOKE ALL ON FUNCTION graph_native_link(text,text,text,text,text),graph_native_structure_changed() FROM PUBLIC;
