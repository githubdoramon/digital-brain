SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- The label identifies a person in ONE question, never a global alias or fact.
-- Keep it separate from knowledge, prompts and contact discovery.
CREATE TABLE knowledge_review_answers (
    user_email text NOT NULL,
    source_id bigint NOT NULL,
    part integer NOT NULL,
    claim_key text NOT NULL,
    fingerprint text NOT NULL,
    question jsonb NOT NULL,
    contact_id text NOT NULL REFERENCES contacts(contact_id) ON DELETE CASCADE,
    answered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_email, source_id, part, claim_key),
    FOREIGN KEY (user_email, source_id, part) REFERENCES knowledge_learning ON DELETE CASCADE
);
CREATE INDEX knowledge_review_answer_contact ON knowledge_review_answers(contact_id);
CREATE INDEX knowledge_review_answer_recent ON knowledge_review_answers(user_email,answered_at DESC);
ALTER TABLE knowledge_review_answers ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON knowledge_review_answers TO brain_personal
    USING (user_email=brain_graph.graph_session_owner())
    WITH CHECK (user_email=brain_graph.graph_session_owner()
        AND EXISTS (SELECT FROM contacts c WHERE c.contact_id=knowledge_review_answers.contact_id
                    AND c.owner_email=knowledge_review_answers.user_email)
        AND EXISTS (SELECT FROM intelligence_sources s WHERE s.source_id=knowledge_review_answers.source_id
                    AND s.owner_email=knowledge_review_answers.user_email));
GRANT SELECT,INSERT,UPDATE,DELETE ON knowledge_review_answers TO brain_personal;

-- A factual gap can wait for evidence without requesting the same identity.
-- Never use answer_contact for an automated reference.
ALTER TABLE knowledge_waits ADD COLUMN evidence_only boolean NOT NULL DEFAULT false;
