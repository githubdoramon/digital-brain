-- A checkpoint belongs to its thread. User-authored goals and notes reference original messages.
ALTER TABLE conversation_threads ADD COLUMN IF NOT EXISTS active_workspace JSONB NOT NULL DEFAULT '{}'::JSONB;
