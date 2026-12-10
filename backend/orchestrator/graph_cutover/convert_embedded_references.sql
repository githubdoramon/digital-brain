CREATE INDEX ON graph_identity_rehearsal.cutover_reference_receipts(relation,row_key,path,occurrence);
DO $$ DECLARE item record; BEGIN
 FOR item IN SELECT t.id,t.active_workspace,o.node_id FROM conversation_threads t JOIN graph_node_origins o
   ON o.relation='conversation_threads' AND o.row_key=jsonb_build_array(t.id) WHERE t.active_workspace<>'{}' LOOP
   UPDATE conversation_threads SET active_workspace=graph_encode_embedded(item.node_id,item.id,'workspace',item.active_workspace,true)
     WHERE id=item.id;
 END LOOP;
 FOR item IN SELECT p.proposal_id,p.payload,o.node_id FROM intelligence_proposals p JOIN graph_node_origins o
   ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id) LOOP
   UPDATE intelligence_proposals SET payload=graph_encode_embedded(item.node_id,item.proposal_id,'proposal',item.payload,true)
     WHERE proposal_id=item.proposal_id;
 END LOOP;
 FOR item IN SELECT proposal_id FROM proposed_events LOOP
   PERFORM graph_normalize_event_draft(item.proposal_id,true);
 END LOOP;
END $$;
