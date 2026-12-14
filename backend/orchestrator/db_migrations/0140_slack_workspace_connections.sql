SET LOCAL search_path=brain,pg_catalog;

-- Keep the existing account IDs and their inbox, archive, and graph references.
ALTER TABLE messaging_accounts ADD COLUMN slack_workspace_id text;
UPDATE messaging_accounts a SET slack_workspace_id=c.workspace_id
FROM slack_connections c WHERE c.account_id=a.account_id AND a.provider='slack';

ALTER TABLE messaging_accounts DROP CONSTRAINT messaging_accounts_user_email_provider_key;

CREATE UNIQUE INDEX messaging_single_provider_account
    ON messaging_accounts(user_email,provider) WHERE provider<>'slack';
CREATE UNIQUE INDEX messaging_slack_workspace_account
    ON messaging_accounts(user_email,slack_workspace_id) WHERE provider='slack';
ALTER TABLE messaging_accounts ADD CONSTRAINT messaging_slack_workspace_presence
    CHECK ((provider='slack') = (slack_workspace_id IS NOT NULL));
ALTER TABLE messaging_accounts ADD UNIQUE (account_id,slack_workspace_id);
ALTER TABLE slack_connections ADD FOREIGN KEY (account_id,workspace_id)
    REFERENCES messaging_accounts(account_id,slack_workspace_id) ON DELETE CASCADE;

-- Single-workspace installations did not persist their app ID. The configured
-- registration adopts those rows on upgrade. New grants record it at exchange.
ALTER TABLE slack_connections ADD COLUMN app_id text;
