SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

-- Follow only the requested evidence and look up its generation by primary key.
CREATE OR REPLACE FUNCTION graph_packet_manifest(roots bigint[]) RETURNS jsonb
LANGUAGE sql STABLE SET jit=off SET search_path FROM CURRENT AS $$
 WITH RECURSIVE inputs(id) AS (
   SELECT unnest(roots)
   UNION SELECT d.input_id FROM inputs i CROSS JOIN LATERAL graph_inputs_for(i.id) d
 )
 SELECT CASE WHEN cardinality(roots) BETWEEN 1 AND 100 AND graph_can_read_nodes(roots)
   AND NOT EXISTS(
     SELECT FROM inputs i CROSS JOIN LATERAL (
       SELECT v.assertion_id,v.version FROM graph_assertion_versions v
       WHERE v.assertion_id=i.id AND NOT v.archived_snapshot AND v.replaced_at IS NULL
       OFFSET 0
     ) active WHERE NOT graph_premises_current(active.assertion_id,active.version)
   )
 THEN (
   SELECT jsonb_agg(jsonb_build_array(n.node_id,n.access_generation) ORDER BY n.node_id)
   FROM inputs i CROSS JOIN LATERAL (
     SELECT node_id,access_generation FROM graph_nodes WHERE node_id=i.id OFFSET 0
   ) n
 ) END
$$;

SET LOCAL search_path=brain,brain_graph,public;
