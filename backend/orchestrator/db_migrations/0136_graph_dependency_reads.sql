SET LOCAL search_path=brain_graph,brain,pg_catalog;

-- Keep the entire claim path (including saved waits and summary invalidation)
-- on short-query plans even when the caller uses the server's default JIT settings.
ALTER FUNCTION graph_store_claim(text,integer,jsonb,text[],jsonb,boolean) SET jit=off;

-- Most active assertions have no version pins. Read the head once and
-- expand direct dependencies without planning a recursive walk in that case.
CREATE OR REPLACE FUNCTION graph_inputs_for(target bigint) RETURNS TABLE(input_id bigint)
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
DECLARE head_version integer; subj bigint; obj bigint;
BEGIN
 -- Leaf records have no assertion pins. Avoid executing the recursive
 -- version/participant/citation plan for every message, identity and origin.
 RETURN QUERY
 SELECT i.input_id FROM graph_required_inputs i WHERE i.dependent_id=target
 UNION ALL SELECT c.source_id FROM graph_record_citations c JOIN graph_nodes n ON n.node_id=c.record_id
   WHERE c.record_id=target AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
 UNION ALL SELECT s.object_id FROM graph_structure s WHERE s.basis_id=target AND s.predicate IN
   ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD','REVISION_OF','DELIVERED_IN','ACTION_ON');
 SELECT v.version,v.subject_id,v.object_id INTO head_version,subj,obj
 FROM graph_assertion_versions v
 WHERE v.assertion_id=target AND v.replaced_at IS NULL AND NOT v.archived_snapshot;
 IF NOT FOUND THEN RETURN; END IF;
 RETURN QUERY
 SELECT subj WHERE subj IS NOT NULL
 UNION ALL SELECT obj WHERE obj IS NOT NULL
 UNION ALL SELECT p.node_id FROM graph_participants p WHERE p.assertion_id=target AND p.version=head_version
 UNION ALL SELECT c.source_id FROM graph_citations c WHERE c.assertion_id=target AND c.version=head_version;
 IF NOT EXISTS (SELECT FROM graph_version_inputs i WHERE i.assertion_id=target AND i.version=head_version) THEN
   RETURN;
 END IF;
 RETURN QUERY
 WITH RECURSIVE pins(id,v) AS (
   SELECT p.input_id,p.input_version FROM graph_version_inputs p WHERE p.assertion_id=target AND p.version=head_version
   UNION SELECT p.input_id,p.input_version FROM pins b JOIN graph_version_inputs p
     ON (p.assertion_id,p.version)=(b.id,b.v)
 )
 SELECT id FROM pins
 UNION ALL SELECT refs.id FROM pins p JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(p.id,p.v)
   CROSS JOIN LATERAL (VALUES (v.subject_id),(v.object_id)) refs(id) WHERE refs.id IS NOT NULL
 UNION ALL SELECT c.source_id FROM pins p JOIN graph_citations c ON (c.assertion_id,c.version)=(p.id,p.v)
 UNION ALL SELECT c.node_id FROM pins p JOIN graph_participants c ON (c.assertion_id,c.version)=(p.id,p.v);
END $$;

-- Reuse the traversal plan across context pages. The viewer, dependencies
-- and all visibility checks are evaluated against each statement snapshot.
CREATE OR REPLACE FUNCTION brain_graph.graph_readable_roots(roots bigint[]) RETURNS TABLE(node_id bigint)
LANGUAGE plpgsql STABLE STRICT SET jit=off SET search_path=brain_graph,brain,pg_catalog AS $$
BEGIN
    IF cardinality(roots)=0 THEN RETURN; END IF;
    RETURN QUERY
    WITH RECURSIVE required(root,id) AS (
        SELECT r,r FROM unnest(roots) r
        UNION
        SELECT r.root,i.input_id FROM required r CROSS JOIN LATERAL (
            SELECT input_id FROM graph_required_inputs WHERE dependent_id=r.id
            UNION ALL SELECT object_id FROM graph_structure WHERE basis_id=r.id AND predicate IN
                ('SOURCE_ROOT','SOURCE_RECORD','AUTHORED_BY','IN_CONVERSATION','IN_THREAD',
                 'REVISION_OF','DELIVERED_IN','ACTION_ON')
            UNION ALL SELECT c.source_id FROM graph_record_citations c JOIN graph_nodes n ON n.node_id=c.record_id
                WHERE c.record_id=r.id AND n.kind IN ('task_action','intelligence_proposal','workflow_decision')
            -- Only assertion heads have participants, citations and transitive version pins.
            UNION ALL SELECT d.input_id FROM graph_assertion_versions v
                CROSS JOIN LATERAL graph_inputs_for(v.assertion_id) d
                WHERE v.assertion_id=r.id AND v.replaced_at IS NULL AND NOT v.archived_snapshot
        ) i
    ), checked AS MATERIALIZED (
        SELECT ids.id FROM (SELECT DISTINCT id FROM required) ids
        JOIN graph_nodes n ON n.node_id=ids.id AND n.current_eligible
            AND n.erased_at IS NULL AND n.retired_at IS NULL
        JOIN graph_scopes s ON s.scope_id=n.scope_id AND s.owner_email=graph_session_owner()
        JOIN graph_read_grants g ON g.node_id=n.node_id AND g.audience_scope=s.scope_id
        WHERE NOT EXISTS (SELECT FROM graph_output_holds h WHERE h.output_id=ids.id)
            AND CASE WHEN EXISTS (SELECT FROM graph_node_origins o WHERE o.node_id=ids.id
                          AND o.relation IN ('messaging_conversations','messaging_messages'))
                      OR EXISTS (SELECT FROM graph_saved_waits w WHERE w.assertion_id=ids.id)
                THEN NOT graph_native_denies(ids.id) ELSE true END
    )
    SELECT r.root FROM required r LEFT JOIN checked c USING(id)
    GROUP BY r.root HAVING count(*)=count(c.id);
END $$;

-- Entity name searches probe these two kinds on every batch.
CREATE INDEX graph_personal_subjects ON graph_nodes(scope_id,kind,node_id)
 WHERE kind IN ('principal','general');
