SET LOCAL search_path=brain,brain_graph,public;

-- Existing drafts remain intact, with no fabricated summaries or actions.
ALTER TABLE proactive_work ADD COLUMN presentation jsonb NOT NULL DEFAULT '{}';
CREATE INDEX proactive_work_links ON proactive_work USING gin(links);
CREATE INDEX proactive_work_ref ON proactive_work(trial_id,ref);
CREATE INDEX proactive_checklists ON proactive_jobs(trial_id,(payload->>'checklist'),id DESC)
    WHERE payload?'checklist';

-- Match direct revisions to the same revisions cited by extracted claims.
-- Index existing drafts too, including dismissed and pinned items.
CREATE FUNCTION proactive_source_refs(pins jsonb) RETURNS text[] LANGUAGE sql IMMUTABLE
SET search_path=pg_catalog AS $$
    SELECT ARRAY(
        SELECT p->>'ref' FROM jsonb_array_elements(pins) p WHERE p->>'ref' LIKE 'source:%'
        UNION
        SELECT 'source:' || (c->>'source_id') FROM jsonb_array_elements(pins) p,
            jsonb_array_elements(p->'citations') c WHERE c->>'source_id' IS NOT NULL
    )
$$;
CREATE INDEX proactive_work_sources ON proactive_work USING gin(proactive_source_refs(basis));
CREATE INDEX proactive_subject_roots ON proactive_subjects(trial_id,(record->>'root'));

CREATE INDEX graph_wait_source_lookup ON brain_graph.graph_saved_waits(question_source);
CREATE INDEX proactive_subject_citations ON proactive_subjects USING gin((record->'citations') jsonb_path_ops);
CREATE INDEX proactive_subject_basis ON proactive_subjects USING gin(proactive_source_refs(note->'basis'));
