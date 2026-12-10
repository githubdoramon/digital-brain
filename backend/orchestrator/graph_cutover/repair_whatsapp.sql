-- Run after the graph foundation. Keep old archive addresses and exact revisions.
-- Require one original and one independently observed mutation, including tombstones.
CREATE TEMP TABLE repair_pairs ON COMMIT DROP AS
WITH keyed AS (
 SELECT m.*,EXISTS(SELECT FROM messaging_revisions r WHERE r.message_id=m.message_id AND r.kind='message') AS has_base
 FROM messaging_messages m JOIN messaging_accounts a USING(account_id) WHERE a.provider='whatsapp'
 AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id)
), pairs AS (
 SELECT account_id,conversation_id,external_id,min(message_id) FILTER(WHERE has_base) AS original_id,
 min(message_id) FILTER(WHERE NOT has_base) AS edited_id
 FROM keyed GROUP BY account_id,conversation_id,external_id HAVING count(*)=2 AND count(*) FILTER(WHERE has_base)=1
)
SELECT p.*,CASE WHEN e.deleted THEN 'revoke' ELSE 'edit' END AS mutation_kind,
(o.outgoing=e.outgoing AND o.sent_at<=e.effective_at AND EXISTS(SELECT FROM messaging_identity_mappings v WHERE v.account_id=p.account_id
 AND NOT v.conflicted AND ((v.lid,v.phone)=(oi.external_id,ei.external_id) OR (v.phone,v.lid)=(oi.external_id,ei.external_id)))) AS verified
FROM pairs p JOIN messaging_messages o ON o.message_id=p.original_id JOIN messaging_messages e ON e.message_id=p.edited_id
JOIN messaging_identities oi ON oi.identity_id=o.sender_identity_id JOIN messaging_identities ei ON ei.identity_id=e.sender_identity_id
WHERE e.revision_priority>0 AND EXISTS(SELECT FROM messaging_revisions r WHERE r.message_id=e.message_id AND r.kind IN ('edit','revoke'));
UPDATE messaging_messages m SET revision_conflict=true FROM repair_pairs p
WHERE NOT p.verified AND NOT m.revision_conflict AND m.message_id IN (p.original_id,p.edited_id);
DO $$ DECLARE p record; BEGIN FOR p IN SELECT original_id,edited_id FROM repair_pairs WHERE verified LOOP
    IF NOT graph_reconcile_whatsapp(p.original_id,p.edited_id) THEN RAISE EXCEPTION 'Split repair proof changed'; END IF;
END LOOP; END $$;
