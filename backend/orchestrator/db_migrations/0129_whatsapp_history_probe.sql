-- One diagnostic request per address type and failure mode, only where
-- five real later messages can serve as a positive control.
ALTER TABLE whatsapp_history_cursors ADD COLUMN protocol_probe boolean NOT NULL DEFAULT false;
WITH candidates AS (
 SELECT h.account_id,h.external_chat_id,row_number() OVER (
    PARTITION BY h.account_id,h.reason,split_part(h.external_chat_id,'@',2)
    ORDER BY h.oldest_timestamp_ms DESC,h.external_chat_id) AS rank
 FROM whatsapp_history_cursors h
 WHERE state='stalled' AND reason IN ('empty_response','repeated_page','response_timeout')
 AND EXISTS (SELECT FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
    WHERE c.account_id=h.account_id AND c.external_id=h.external_chat_id
      AND NOT m.deleted AND m.revision_priority=0 AND m.sent_at>to_timestamp(h.oldest_timestamp_ms/1000.0)
    LIMIT 1 OFFSET 4)
)
UPDATE whatsapp_history_cursors h SET protocol_probe=true
FROM candidates c WHERE h.account_id=c.account_id AND h.external_chat_id=c.external_chat_id AND c.rank=1;

-- An oldest-message cursor cannot reveal missing interior weeks. Sample one
-- busy conversation per address type spanning the longest account-wide gap.
CREATE TABLE whatsapp_history_gap_checks (
    account_id text NOT NULL, external_chat_id text NOT NULL,
    gap_start timestamptz NOT NULL, gap_end timestamptz NOT NULL,
    state text NOT NULL DEFAULT 'ready',
    request_token text,request_id text,deadline timestamptz,
    PRIMARY KEY (account_id,external_chat_id),
    FOREIGN KEY (account_id,external_chat_id)
        REFERENCES whatsapp_history_cursors(account_id,external_chat_id) ON DELETE CASCADE
);

WITH ordered AS (
    SELECT account_id,sent_at,lag(sent_at) OVER (PARTITION BY account_id ORDER BY sent_at) AS prior
    FROM messaging_messages JOIN messaging_accounts USING(account_id)
    WHERE provider='whatsapp' AND NOT deleted AND sent_at>=now()-interval '6 months' AND sent_at<=now()
), gaps AS (
    SELECT DISTINCT ON (account_id) account_id,prior,sent_at
    FROM ordered WHERE sent_at-prior>=interval '2 days'
    ORDER BY account_id,sent_at-prior DESC,sent_at DESC
), spanning AS (
    SELECT c.account_id,c.external_id,g.prior,g.sent_at,
           count(*) FILTER(WHERE m.sent_at<=g.prior) AS before_count,
           count(*) FILTER(WHERE m.sent_at>=g.sent_at) AS after_count
    FROM gaps g JOIN messaging_conversations c USING(account_id)
    JOIN messaging_messages m USING(account_id,conversation_id)
    JOIN whatsapp_history_cursors h ON h.account_id=c.account_id AND h.external_chat_id=c.external_id
    WHERE h.state='complete' AND NOT m.deleted AND m.revision_priority=0
      AND m.sent_at BETWEEN g.prior-interval '2 days' AND g.sent_at+interval '2 days'
    GROUP BY c.account_id,c.external_id,g.prior,g.sent_at
), samples AS (
    SELECT *,row_number() OVER (PARTITION BY account_id,split_part(external_id,'@',2)
        ORDER BY least(before_count,after_count) DESC,external_id) AS rank
    FROM spanning WHERE before_count>=2 AND after_count>=2
)
INSERT INTO whatsapp_history_gap_checks(account_id,external_chat_id,gap_start,gap_end)
SELECT account_id,external_id,prior,sent_at FROM samples WHERE rank=1;
