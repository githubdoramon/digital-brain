-- A recheck changes checked_at. Keep the review deadline independent of activity.
ALTER TABLE brain.knowledge_waits
    ADD COLUMN review_until timestamptz NOT NULL DEFAULT (now() + interval '90 days'),
    ADD COLUMN answer_contact text,
    ADD COLUMN recheck_identity boolean NOT NULL DEFAULT false;

-- Existing questions have no creation time. Use their last check conservatively.
UPDATE brain.knowledge_waits w SET
    review_until=w.checked_at + interval '90 days',
    recheck_identity=(w.claim->>'reason' IS NOT DISTINCT FROM 'ambiguous_person'
        AND cardinality(w.contacts)>0 AND s.kind IN ('message','event'))
FROM brain.intelligence_sources s
WHERE s.source_id=w.source_id AND s.owner_email=w.user_email AND s.duplicate_of_source_id IS NULL;
