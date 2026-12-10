-- Fixed provider categories distinguish a clean sample from a copy with no coverage.
CREATE TEMP TABLE messenger_coverage ON COMMIT DROP AS
WITH provider_keys AS (
 SELECT a.provider,m.account_id,m.conversation_id,m.external_id,count(*) AS records,
        bool_or(m.revision_priority=0) AS has_original_head,bool_or(m.revision_priority=1) AS has_edit_head
 FROM brain.messaging_messages m JOIN brain.messaging_accounts a USING(account_id)
 GROUP BY a.provider,m.account_id,m.conversation_id,m.external_id
)
SELECT p.provider,coalesce(sum(k.records),0)::bigint AS messages,
 count(*) FILTER(WHERE k.records>1) AS colliding_keys,
 count(*) FILTER(WHERE k.records>1 AND k.has_original_head AND k.has_edit_head) AS possible_split_keys
FROM (VALUES ('whatsapp'),('telegram'),('teams')) p(provider) LEFT JOIN provider_keys k USING(provider)
GROUP BY p.provider;
