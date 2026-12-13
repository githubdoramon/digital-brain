-- One alternate delivery address per stalled history boundary.
ALTER TABLE whatsapp_history_cursors ADD COLUMN alternate_attempted boolean NOT NULL DEFAULT false;
