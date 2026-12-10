-- Installed last by the offline release. The operator opens writes once the
-- recovery checkpoint exists. Each admitted writer retains its lock to commit.
CREATE TABLE graph_release_state (
 singleton boolean PRIMARY KEY CHECK(singleton),contract text NOT NULL,
 admission text NOT NULL CHECK(admission IN ('fenced','open')),
 opened_at timestamptz,converted_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO graph_release_state(singleton,contract,admission) VALUES(true,'brain-graph-v1','fenced');
CREATE FUNCTION graph_require_writer() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,brain_graph,pg_temp AS $$
BEGIN
 IF current_setting('brain.writer_contract',true) IS DISTINCT FROM 'brain-graph-v1'
 OR NOT EXISTS(SELECT FROM graph_release_state WHERE singleton AND contract='brain-graph-v1' AND admission='open' FOR SHARE) THEN
   RAISE EXCEPTION 'Database writes are fenced for graph conversion' USING ERRCODE='55000';
 END IF;
 RETURN NULL;
END $$;
DO $$ DECLARE tab record; BEGIN
 FOR tab IN SELECT schemaname,tablename FROM pg_tables WHERE schemaname IN ('brain','brain_graph')
   AND tablename NOT IN ('graph_release_state','schema_migrations') ORDER BY schemaname,tablename
 LOOP
   EXECUTE format('CREATE TRIGGER graph_writer_contract BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I.%I
        FOR EACH STATEMENT EXECUTE FUNCTION brain_graph.graph_require_writer()',tab.schemaname,tab.tablename);
 END LOOP;
END $$;
REVOKE ALL ON graph_release_state FROM PUBLIC;
REVOKE ALL ON FUNCTION graph_require_writer() FROM PUBLIC;

-- Functions created by PostgreSQL default to PUBLIC EXECUTE. Grant the small
-- read API explicitly to a trusted controller login during provisioning.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA brain_graph FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA brain_graph FROM PUBLIC;
