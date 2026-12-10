-- Private operator inputs travel with the reviewed copy. An empty table authorizes nothing.
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.reviewed_task_assignees (
 todo_id text PRIMARY KEY, created_at timestamptz NOT NULL, assignee_owner text NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_identity_rehearsal.reviewed_missing_links (
 relation text NOT NULL, row_key jsonb NOT NULL, path text NOT NULL, occurrence jsonb NOT NULL,
 requested_kind text NOT NULL, lookup_key jsonb NOT NULL, source_owner text,
 PRIMARY KEY (relation,row_key,path,occurrence)
);
-- The observed source outcome remains auditable. Only the assignment lookup can
-- use a different principal namespace, even though its task stays shared.
CREATE OR REPLACE VIEW graph_identity_rehearsal.cutover_reference_map AS
 SELECT r.*, CASE WHEN assignee.id IS NOT NULL THEN 'assigned_by_owner'
                  WHEN omission.relation IS NOT NULL THEN 'omit_missing_link'
                  ELSE r.outcome END AS cutover_outcome,
        coalesce(assignee.id,r.target_id) AS cutover_target_id
 FROM graph_identity_rehearsal.reference_map r
 LEFT JOIN graph_identity_rehearsal.legacy_map source USING (relation,row_key)
 LEFT JOIN graph_identity_rehearsal.reviewed_task_assignees decision
   ON r.relation='todos' AND r.path='assignee' AND r.requested_kind='principal'
   AND r.outcome='missing' AND r.lookup_key='[]' AND source.owner_email IS NULL
   AND r.row_key=jsonb_build_array(decision.todo_id)
 LEFT JOIN brain.todos task ON task.todo_id=decision.todo_id AND task.created_at=decision.created_at
   AND task.assignee_kind='user' AND task.assignee_ref IS NULL AND task.analysis_owner IS NULL
   AND NOT EXISTS (SELECT FROM brain.intelligence_projects p WHERE p.project_id=task.project_id AND p.user_email IS NOT NULL)
 LEFT JOIN graph_identity_rehearsal.targets assignee
   ON task.todo_id IS NOT NULL AND assignee.address=jsonb_build_array('principal',decision.assignee_owner,'[]'::jsonb,'[]'::jsonb)
 LEFT JOIN graph_identity_rehearsal.reviewed_missing_links omission
   ON r.outcome='missing' AND r.relation IN ('intelligence_sources','intelligence_proposals',
      'messaging_identity_links','proposed_events','intelligence_knowledge_revisions','news_user_interactions')
   AND (r.relation,r.row_key,r.path,r.occurrence,r.requested_kind,r.lookup_key)=
       (omission.relation,omission.row_key,omission.path,omission.occurrence,omission.requested_kind,omission.lookup_key)
   AND source.owner_email IS NOT DISTINCT FROM omission.source_owner;

-- Evaluate split identities even if nobody replied to the message. An edit event
-- is positive evidence of a mutation. Matching the original author is a separate check.
CREATE OR REPLACE VIEW graph_identity_rehearsal.whatsapp_edit_candidates AS
 WITH pairs AS (
   SELECT m.account_id,m.conversation_id,m.external_id,
          min(m.message_id) FILTER (WHERE m.revision_priority=0) AS original_id,
          min(m.message_id) FILTER (WHERE m.revision_priority=1) AS edited_id
   FROM brain.messaging_messages m JOIN brain.messaging_accounts a USING(account_id)
   WHERE a.provider='whatsapp'
   GROUP BY m.account_id,m.conversation_id,m.external_id
   HAVING count(*)=2 AND count(*) FILTER (WHERE m.revision_priority=0)=1
                     AND count(*) FILTER (WHERE m.revision_priority=1)=1
 )
 SELECT p.*, EXISTS (
   SELECT FROM brain.messaging_identity_mappings v WHERE v.account_id=p.account_id AND NOT v.conflicted
   AND ((v.lid,v.phone)=(oi.external_id,ei.external_id) OR (v.phone,v.lid)=(oi.external_id,ei.external_id))
 ) AS verified_author_pair, o.outgoing=e.outgoing AS direction_agrees
 FROM pairs p JOIN brain.messaging_messages o ON o.message_id=p.original_id
 JOIN brain.messaging_messages e ON e.message_id=p.edited_id
 JOIN brain.messaging_identities oi ON oi.identity_id=o.sender_identity_id AND oi.account_id=p.account_id
 JOIN brain.messaging_identities ei ON ei.identity_id=e.sender_identity_id AND ei.account_id=p.account_id
 WHERE NOT o.deleted AND NOT e.deleted AND o.sent_at<=e.effective_at
 AND EXISTS (SELECT FROM brain.messaging_revisions r WHERE r.message_id=o.message_id AND r.kind='message')
 AND EXISTS (SELECT FROM brain.messaging_revisions r WHERE r.message_id=e.message_id AND r.kind='edit')
 AND NOT EXISTS (SELECT FROM brain.messaging_revisions r WHERE r.message_id=e.message_id AND r.kind='message');
