-- Backfill is a preference on the WhatsApp account, independent of its connection.
ALTER TABLE messaging_accounts
    ADD COLUMN history_backfill_paused boolean NOT NULL DEFAULT false;
