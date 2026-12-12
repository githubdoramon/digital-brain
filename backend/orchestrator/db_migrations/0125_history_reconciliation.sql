-- One local archive check per stalled boundary. Do not reset attempts or
-- release in-flight requests. Refusals remain excluded by the worker.
ALTER TABLE whatsapp_history_cursors ADD COLUMN recovery_proof text
 CHECK (recovery_proof IN (
    'unmapped','conflicted','peer_not_covered','boundary_conflict','ambiguous_content','sender_mismatch',
    'archive_overlap','content_overlap','sequence_overlap','archive_sequence','missing_archive',
    'disjoint_archives','insufficient_overlap','inconsistent_timing','ambiguous_sequence'
 ));
CREATE INDEX whatsapp_history_recovery ON whatsapp_history_cursors(account_id,external_chat_id)
 WHERE state='stalled' AND recovery_proof IS NULL;
