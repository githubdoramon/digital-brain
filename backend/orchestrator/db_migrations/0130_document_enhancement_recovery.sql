SET LOCAL search_path=brain,brain_graph,public;

-- Before enhancement renewed its lease, an expired claim could be recorded
-- as a successful no-op while the upload was still marked processing.
UPDATE async_jobs j
SET status='pending', revision=j.revision+1, status_message='Queued after interruption',
    started_at=NULL, finished_at=NULL, result=NULL, error=NULL, next_run_at=NOW(), updated_at=NOW()
FROM documents d
WHERE j.job_type='document_enhancement' AND j.status='succeeded' AND j.status_message='No changes'
  AND d.enhancement_status='processing' AND d.owner_email=j.user_email
  AND d.document_id=j.dedupe_key AND d.document_id=j.payload->>'document_id';
