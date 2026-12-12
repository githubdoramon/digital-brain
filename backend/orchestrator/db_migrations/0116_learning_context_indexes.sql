-- Plain columns allow indexed equality and text search under the owner's RLS
-- policy. JSON extraction in a WHERE clause can otherwise become a per-row filter.
ALTER TABLE brain.intelligence_sources ADD COLUMN learning_context_id text
    GENERATED ALWAYS AS (CASE kind WHEN 'message' THEN payload->>'conversation_id'
                                   WHEN 'chat' THEN payload->>'thread_id' END) STORED;
CREATE INDEX intelligence_sources_learning_context ON brain.intelligence_sources
    (owner_email, kind, learning_context_id, observed_at, source_id)
    WHERE duplicate_of_source_id IS NULL AND learning_context_id IS NOT NULL;

ALTER TABLE brain.intelligence_proposals ADD COLUMN payload_words tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', payload::text)) STORED;
CREATE INDEX intelligence_proposals_payload_words ON brain.intelligence_proposals USING gin (payload_words);
CREATE INDEX knowledge_learning_deferred_source ON brain.knowledge_learning (source_id, part)
    WHERE status='deferred';
CREATE INDEX graph_identity_transitions_time ON brain_graph.graph_identity_transitions (changed_at);

ANALYZE brain.intelligence_sources (owner_email, kind, learning_context_id, observed_at, source_id);
ANALYZE brain.intelligence_proposals (payload_words);
