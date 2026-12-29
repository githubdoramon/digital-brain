SET LOCAL search_path=brain_graph,brain,public,pg_catalog;
SET LOCAL jit=off;

-- Validate the exact pinned versions as one dependency closure. Probing the
-- security-barrier claim view per pin can rescan every current graph claim.
CREATE FUNCTION graph_summary_inputs_visible(subject bigint, revision bigint, nonempty boolean)
RETURNS boolean LANGUAGE sql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
 WITH pins AS MATERIALIZED (
   SELECT p.assertion_id,p.version FROM graph_summary_pins p
   WHERE p.user_email=current_setting('brain.graph_viewer',true)
     AND p.subject_node=subject AND p.summary_version=revision
 )
 SELECT (NOT nonempty OR EXISTS(SELECT FROM pins))
   AND NOT EXISTS (
     SELECT FROM pins p WHERE NOT EXISTS (
       SELECT FROM graph_assertion_versions v
       JOIN graph_claim_keys k USING(assertion_id)
       JOIN graph_scopes s ON s.scope_id=v.scope_id
       WHERE v.assertion_id=p.assertion_id AND v.version=p.version
         AND s.owner_email=current_setting('brain.graph_viewer',true)
         AND NOT v.archived_snapshot AND v.replaced_at IS NULL
         AND v.qualifiers->>'deleted_at' IS NULL
         AND coalesce((v.qualifiers->>'valid_until')::timestamptz>now(),true)
         AND graph_premises_current(v.assertion_id,v.version)
         AND NOT EXISTS(SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)
     )
   ) AND graph_can_read_nodes(ARRAY(SELECT assertion_id FROM pins))
$$;
REVOKE ALL ON FUNCTION graph_summary_inputs_visible FROM PUBLIC;
GRANT EXECUTE ON FUNCTION graph_summary_inputs_visible TO brain_personal;

CREATE OR REPLACE VIEW graph_visible_summaries WITH (security_barrier=true) AS
 SELECT q.user_email,q.subject_ref,q.version,q.rendered_version,
 CASE WHEN q.version=q.rendered_version AND q.summary IS NOT NULL AND
    graph_summary_inputs_visible(q.subject_node,q.version,q.summary<>'') THEN q.summary END AS summary
 FROM knowledge_summaries q WHERE q.user_email=current_setting('brain.graph_viewer',true)
 AND graph_can_read_nodes(ARRAY[q.subject_node]);

-- Rank narrow, owner-local search records. Text is hydrated from authorized
-- current heads only. Keep the existing embedding queue as the sole writer.
CREATE TABLE graph_profile_search(
 assertion_id bigint PRIMARY KEY REFERENCES graph_claim_keys(assertion_id) ON DELETE CASCADE,
 version integer NOT NULL, user_email text NOT NULL, importance integer,
 words tsvector NOT NULL, embedding vector, valid_from timestamptz, valid_until timestamptz,
 FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions ON DELETE CASCADE
);
CREATE INDEX graph_profile_owner ON graph_profile_search(user_email,assertion_id);
ALTER TABLE graph_profile_search ENABLE ROW LEVEL SECURITY;
CREATE POLICY profile_owner ON graph_profile_search TO brain_personal
 USING (user_email=current_setting('brain.graph_viewer',true));
GRANT SELECT,INSERT,UPDATE,DELETE ON graph_profile_search TO brain_personal;

CREATE FUNCTION graph_profile_vector(data float8[]) RETURNS vector
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog,brain,public AS $$
BEGIN
 IF array_ndims(data)=1 AND cardinality(data) BETWEEN 1 AND 16000
    AND array_position(data,NULL) IS NULL THEN RETURN data::vector; END IF;
 RETURN NULL;
EXCEPTION WHEN data_exception THEN RETURN NULL;
END $$;

CREATE VIEW graph_profile_inputs WITH (security_invoker=true) AS
 SELECT k.assertion_id,v.version,s.owner_email,(v.qualifiers->>'importance')::integer AS importance,
        to_tsvector('english',coalesce(v.qualifiers->>'statement','')) AS words,
        CASE WHEN k.embedding_version=v.version THEN graph_profile_vector(k.embedding) END AS embedding,
        (v.qualifiers->>'valid_from')::timestamptz AS valid_from,
        (v.qualifiers->>'valid_until')::timestamptz AS valid_until
 FROM graph_claim_keys k JOIN graph_assertion_versions v USING(assertion_id)
 JOIN graph_scopes s ON s.scope_id=v.scope_id
 WHERE v.replaced_at IS NULL AND NOT v.archived_snapshot
   AND v.qualifiers->>'subject_ref'='self' AND v.qualifiers->>'status'='current'
   AND v.qualifiers->>'deleted_at' IS NULL AND s.owner_email IS NOT NULL
   AND (current_user<>'brain_personal' OR s.owner_email=current_setting('brain.graph_viewer',true));
GRANT SELECT ON graph_profile_inputs TO brain_personal;

-- graph_store_claim invalidates the key after every new head, even when
-- its previous embedding was NULL. Indexing and erasure also update that key.
CREATE FUNCTION graph_sync_profile_search() RETURNS trigger
LANGUAGE plpgsql SET jit=off SET search_path=brain_graph,brain,public,pg_catalog AS $$
BEGIN
 DELETE FROM graph_profile_search WHERE assertion_id=NEW.assertion_id;
 INSERT INTO graph_profile_search SELECT * FROM graph_profile_inputs WHERE assertion_id=NEW.assertion_id;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_profile_changed AFTER UPDATE OF embedding,embedding_version ON graph_claim_keys
 FOR EACH ROW EXECUTE FUNCTION graph_sync_profile_search();
-- Erasure clears the embedding before scrubbing the assertion. Remove the
-- remaining lexical terms in the same transaction as the scrub.
CREATE FUNCTION graph_forget_profile_terms() RETURNS trigger
LANGUAGE plpgsql SET search_path=brain_graph,pg_catalog AS $$
BEGIN
 DELETE FROM graph_profile_search WHERE assertion_id=NEW.assertion_id AND version=NEW.version;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_profile_scrub AFTER UPDATE OF qualifiers ON graph_assertion_versions
 FOR EACH ROW WHEN (OLD.predicate='LEGACY_CLAIM' AND NEW.qualifiers='{}'::jsonb)
 EXECUTE FUNCTION graph_forget_profile_terms();

INSERT INTO graph_profile_search SELECT * FROM graph_profile_inputs;
ANALYZE graph_profile_search;

-- Retry once on upgrade for a repaired extractor decision. Only live,
-- unanswered questions that still have their original wake can be replayed.
UPDATE brain.knowledge_learning j SET status='pending',attempts=0,next_attempt_at=now(),
    batch_limit=1,lease_token=NULL,lease_until=NULL
 WHERE j.status='failed' AND j.attempts>=3 AND j.error_code='invalid_evidence'
   AND j.error_details#>>'{details,reason}'='missing_wait_decision'
   AND (j.lease_until IS NULL OR j.lease_until<=now())
   AND EXISTS(SELECT FROM brain.knowledge_waits w JOIN brain.intelligence_sources s USING(source_id)
     WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
       AND w.user_email=s.owner_email AND w.wake IS NOT NULL AND w.answer_contact IS NULL
       AND w.review_until>now() AND w.claim->>'reason'='ambiguous_person'
       AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
       AND coalesce(s.payload->>'excluded','false')<>'true'
       AND coalesce(s.payload->>'deleted','false')<>'true');
