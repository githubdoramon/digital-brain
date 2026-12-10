-- Entrypoints for a controller-verified principal. A graph reader needs
-- execute on these routines and usage on their schema, with no base-table access.
CREATE OR REPLACE FUNCTION graph_read_node(expected_kind text, requested bigint) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,graph_core_rehearsal,brain,pg_temp AS $$
 SELECT node_id FROM graph_nodes WHERE node_id=requested AND kind=expected_kind AND graph_can_read_nodes(ARRAY[node_id])
$$;
CREATE OR REPLACE FUNCTION graph_read_origin(expected_kind text,namespace text,address jsonb) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,graph_core_rehearsal,brain,pg_temp AS $$
 SELECT o.node_id FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE n.kind=expected_kind
 AND (o.relation,o.row_key)=(namespace,address) AND graph_can_read_nodes(ARRAY[n.node_id])
$$;
CREATE OR REPLACE FUNCTION graph_neighbors(start_id bigint, visited bigint[], terms text[], page_size integer)
RETURNS TABLE(subject_id bigint,predicate text,object_id bigint,basis_id bigint,basis_version integer,inverse_name text,
 is_symmetric boolean,subject_role text,object_role text,next_id bigint,direction text,next_kind text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,graph_core_rehearsal,brain,pg_temp AS $$
 SELECT s.*,n.kind FROM (
   SELECT e.*,e.object_id AS next_id,'forward' AS direction FROM graph_edges e WHERE e.subject_id=start_id
   UNION ALL SELECT e.*,e.subject_id,'reverse' FROM graph_edges e WHERE e.object_id=start_id
 ) s JOIN graph_nodes n ON n.node_id=s.next_id
 WHERE cardinality(visited) BETWEEN 1 AND 4 AND cardinality(terms)<=32 AND page_size BETWEEN 1 AND 21
 AND NOT s.next_id=ANY(visited) AND (cardinality(terms)=0 OR s.predicate=ANY(terms))
 ORDER BY s.predicate,s.direction,s.next_id,s.basis_id,s.basis_version,s.subject_role,s.object_role
 LIMIT least(coalesce(page_size,0),21)
$$;
ALTER FUNCTION graph_explain(bigint,integer) SECURITY DEFINER;
ALTER FUNCTION graph_explain(bigint,integer) SET search_path=pg_catalog,graph_core_rehearsal,brain,pg_temp;
ALTER FUNCTION graph_edges_at(bigint,timestamptz,timestamptz) SECURITY DEFINER;
ALTER FUNCTION graph_edges_at(bigint,timestamptz,timestamptz) SET search_path=pg_catalog,graph_core_rehearsal,brain,pg_temp;
REVOKE ALL ON FUNCTION graph_read_node(text,bigint),graph_read_origin(text,text,jsonb),graph_neighbors(bigint,bigint[],text[],integer) FROM PUBLIC;

-- Read permissions are granted to an internal controller role by the operator.
-- Owning the schema or granting raw table or arbitrary function access defeats
-- the read boundary. In particular no graph writer may have PUBLIC execute.
