ALTER TABLE intelligence_projects
    ADD COLUMN archived BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
CREATE INDEX intelligence_projects_owner ON intelligence_projects(user_email, archived, created_at DESC);

-- Each edge has a real target. Deleting either end removes only its links.
CREATE TABLE project_record_links (
    project_id TEXT NOT NULL REFERENCES intelligence_projects ON DELETE CASCADE,
    event_id TEXT REFERENCES events ON DELETE CASCADE,
    document_id TEXT REFERENCES documents ON DELETE CASCADE,
    thread_id TEXT REFERENCES conversation_threads ON DELETE CASCADE,
    conversation_id TEXT REFERENCES messaging_conversations ON DELETE CASCADE,
    kind TEXT GENERATED ALWAYS AS (CASE WHEN event_id IS NOT NULL THEN 'event'
        WHEN document_id IS NOT NULL THEN 'document' WHEN thread_id IS NOT NULL THEN 'thread'
        ELSE 'conversation' END) STORED,
    record_id TEXT GENERATED ALWAYS AS (COALESCE(event_id, document_id, thread_id, conversation_id)) STORED,
    CHECK (num_nonnulls(event_id, document_id, thread_id, conversation_id) = 1),
    PRIMARY KEY (project_id, kind, record_id)
);
CREATE INDEX project_record_links_record ON project_record_links(kind, record_id);
CREATE INDEX todos_primary_project ON todos(project_id) WHERE project_id IS NOT NULL;

CREATE VIEW project_members AS
    SELECT project_id, kind, record_id FROM project_record_links
    UNION ALL
    SELECT project_id, 'task', todo_id FROM todos WHERE project_id IS NOT NULL;

-- Shared records follow the installation's existing visibility. Private records
-- carry their owner through discovery as well as through membership reads.
CREATE VIEW project_record_catalog AS
    SELECT 'event'::text AS kind, id AS record_id, COALESCE(NULLIF(title,''), 'Untitled event') AS title,
        NULL::text AS owner_email, start_date AS record_date, NULL::text AS provider FROM events
    UNION ALL SELECT 'document', document_id, title, NULL, COALESCE(document_date, created_at), NULL FROM documents
    UNION ALL SELECT 'thread', id, COALESCE(NULLIF(title,''), 'Untitled chat'), user_email, updated_at, NULL
        FROM conversation_threads
    UNION ALL SELECT 'conversation', c.conversation_id, COALESCE(NULLIF(c.title,''), c.external_id),
        a.user_email, NULL, a.provider FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
    UNION ALL SELECT 'task', t.todo_id, t.description, COALESCE(p.user_email,t.analysis_owner),
        t.created_at, NULL FROM todos t LEFT JOIN intelligence_projects p ON p.project_id=t.project_id;

-- Upgrade previously accepted projects using only surviving, visible cited records.
INSERT INTO project_record_links(project_id, event_id, document_id, conversation_id)
SELECT DISTINCT p.project_id, ev.id, d.document_id, m.conversation_id
FROM intelligence_projects p CROSS JOIN LATERAL jsonb_array_elements(p.evidence) citation
JOIN intelligence_sources s ON s.source_id=(citation->>'source_id')::bigint
LEFT JOIN events ev ON s.kind='event' AND ev.id=s.entity_id
LEFT JOIN documents d ON s.kind='document' AND d.document_id=s.entity_id
LEFT JOIN messaging_messages m ON s.kind='message' AND m.message_id=s.entity_id AND NOT m.deleted
LEFT JOIN messaging_accounts a ON a.account_id=m.account_id
WHERE (s.owner_email IS NULL OR s.owner_email=p.user_email)
    AND (ev.id IS NOT NULL OR d.document_id IS NOT NULL OR a.user_email=p.user_email)
ON CONFLICT DO NOTHING;
