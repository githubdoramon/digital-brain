SET LOCAL search_path=brain,brain_graph,pg_catalog;

-- No messages, quotes, model reasoning, contacts or task titles in the scorecard.
CREATE TABLE intelligence_work_predictions (
    prediction_id uuid PRIMARY KEY,
    user_email text NOT NULL REFERENCES intelligence_state ON DELETE CASCADE,
    proposal_id text REFERENCES intelligence_proposals ON DELETE CASCADE,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    phase text NOT NULL CHECK (phase IN ('initial','scheduled','followup','filtered')),
    CHECK ((phase='filtered') = (proposal_id IS NULL)),
    threshold double precision NOT NULL CHECK (threshold BETWEEN 0 AND 1),
    actor text CHECK (actor IN ('owner','other','closed','none')),
    score double precision CHECK (score IS NULL OR (score BETWEEN 0 AND 1 AND actor IS NOT NULL)),
    smart_model text NOT NULL,
    decision_model text,
    primary_decision text NOT NULL CHECK (primary_decision IN
        ('owner_task','tracked_dependency','event','irrelevant','resolved','cancelled','duplicate','uncertain')),
    route text NOT NULL CHECK (route IN ('agreement','conflict','ambiguous','standard')),
    second_actor text CHECK (second_actor IN ('owner','other','closed','none','uncertain','unsupported')),
    final_decision text NOT NULL CHECK (final_decision IN
        ('owner_task','tracked_dependency','event','irrelevant','resolved','cancelled','duplicate','uncertain')),
    skipped_addressee_check boolean NOT NULL
);
CREATE INDEX work_prediction_history ON intelligence_work_predictions(user_email,recorded_at);
CREATE UNIQUE INDEX work_prediction_initial ON intelligence_work_predictions(proposal_id)
    WHERE phase='initial';
CREATE INDEX work_prediction_proposal ON intelligence_work_predictions(proposal_id,recorded_at)
    WHERE proposal_id IS NOT NULL;

CREATE TABLE intelligence_work_answers (
    proposal_id text PRIMARY KEY REFERENCES intelligence_proposals ON DELETE CASCADE,
    user_email text NOT NULL REFERENCES intelligence_state ON DELETE CASCADE,
    answered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    answer text NOT NULL CHECK (answer IN
        ('accepted_owner','accepted_other','dismissed','not_mine','already_done','not_task'))
);
CREATE INDEX work_answer_history ON intelligence_work_answers(user_email,answered_at);

ALTER TABLE intelligence_work_predictions ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON intelligence_work_predictions TO brain_personal
    USING (user_email=brain_graph.graph_session_owner())
    WITH CHECK (user_email=brain_graph.graph_session_owner() AND (proposal_id IS NULL OR EXISTS (
        SELECT FROM intelligence_proposals p WHERE p.proposal_id=intelligence_work_predictions.proposal_id
        AND p.user_email=intelligence_work_predictions.user_email AND p.kind='task' AND p.status='pending')));
ALTER TABLE intelligence_work_answers ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_owner ON intelligence_work_answers TO brain_personal
    USING (user_email=brain_graph.graph_session_owner())
    WITH CHECK (user_email=brain_graph.graph_session_owner() AND EXISTS (
        SELECT FROM intelligence_proposals p WHERE p.proposal_id=intelligence_work_answers.proposal_id
        AND p.user_email=intelligence_work_answers.user_email AND p.kind='task'
        AND p.status=CASE WHEN answer IN ('accepted_owner','accepted_other') THEN 'accepted' ELSE 'dismissed' END));
GRANT SELECT,INSERT ON intelligence_work_predictions,intelligence_work_answers TO brain_personal;
