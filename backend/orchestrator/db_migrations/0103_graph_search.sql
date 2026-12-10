-- The source record owns its prose. The search projection is replaced in the
-- same transaction as each edit and the old vector becomes unusable at once.
SET LOCAL search_path=brain_graph,brain,public,pg_catalog;

CREATE FUNCTION graph_search_tokens(value text) RETURNS tsvector
LANGUAGE sql STABLE SET search_path=pg_catalog,brain,public,pg_temp AS $$
 SELECT to_tsvector('english',unaccent(coalesce(value,'')))
$$;

CREATE TABLE graph_search_documents (
    node_id bigint PRIMARY KEY,
    kind text NOT NULL CHECK(kind IN ('task','project')),
    record_id text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    terms tsvector NOT NULL,
    lexemes text[] GENERATED ALWAYS AS (tsvector_to_array(terms)) STORED,
    token_count integer NOT NULL CHECK(token_count>=0),
    revision bigint NOT NULL DEFAULT 1,
    embedding vector(768),
    indexed_model text,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT '-infinity',
    lease_token uuid,
    lease_until timestamptz,
    FOREIGN KEY(node_id,kind) REFERENCES graph_nodes(node_id,kind),
    UNIQUE(kind,record_id),
    CHECK((embedding IS NULL)=(indexed_model IS NULL))
);
CREATE INDEX graph_search_lexemes ON graph_search_documents USING gin(lexemes);
CREATE INDEX graph_search_due ON graph_search_documents(next_attempt_at,node_id);

CREATE FUNCTION graph_search_put(doc_node bigint, doc_kind text, doc_id text, doc_title text, doc_body text)
RETURNS void LANGUAGE sql SET search_path=pg_catalog,brain_graph,brain,public,pg_temp AS $$
 WITH normalized AS (SELECT graph_search_tokens(concat_ws(' ',doc_title,doc_body)) AS words)
 INSERT INTO graph_search_documents(node_id,kind,record_id,title,body,terms,token_count)
 SELECT doc_node,doc_kind,doc_id,doc_title,doc_body,words,
        coalesce((SELECT sum(cardinality(t.positions)) FROM unnest(words) t),0)
 FROM normalized
 ON CONFLICT(node_id) DO UPDATE SET title=EXCLUDED.title,body=EXCLUDED.body,terms=EXCLUDED.terms,
    token_count=EXCLUDED.token_count,revision=graph_search_documents.revision+1,
    embedding=NULL,indexed_model=NULL,attempts=0,next_attempt_at='-infinity',lease_token=NULL,lease_until=NULL
 WHERE (graph_search_documents.title,graph_search_documents.body) IS DISTINCT FROM (EXCLUDED.title,EXCLUDED.body)
$$;

CREATE FUNCTION graph_sync_search_document() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,brain_graph,brain,public,pg_temp AS $$
DECLARE item jsonb; node bigint; key text;
BEGIN
 IF TG_OP='DELETE' THEN
   DELETE FROM graph_search_documents WHERE kind=TG_ARGV[1] AND record_id=to_jsonb(OLD)->>TG_ARGV[0];
   RETURN OLD;
 END IF;
 item:=to_jsonb(NEW);
 key:=item->>TG_ARGV[0];
 SELECT o.node_id INTO node FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
    WHERE o.relation=TG_TABLE_NAME AND o.row_key=jsonb_build_array(key)
      AND n.erased_at IS NULL AND n.retired_at IS NULL;
 IF node IS NULL THEN RETURN NEW; END IF;
 IF TG_ARGV[1]='project' THEN
   PERFORM graph_search_put(node,'project',key,item->>'title',
      concat_ws(E'
',nullif(item->>'goal',''),nullif(item->>'description','')));
 ELSE
   PERFORM graph_search_put(node,'task',key,item->>'description','');
 END IF;
 RETURN NEW;
END $$;

-- Runs after graph_endpoint_lifecycle creates the typed identity.
CREATE TRIGGER graph_search_document AFTER INSERT OR UPDATE OF description OR DELETE ON todos
 FOR EACH ROW EXECUTE FUNCTION graph_sync_search_document('todo_id','task');
CREATE TRIGGER graph_search_document AFTER INSERT OR UPDATE OF title,description,goal OR DELETE ON intelligence_projects
 FOR EACH ROW EXECUTE FUNCTION graph_sync_search_document('project_id','project');

-- Erasure and retirement remove stored content and vectors synchronously.
CREATE FUNCTION graph_drop_hidden_search_document() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,brain_graph,brain,public,pg_temp AS $$
BEGIN
 IF NEW.retired_at IS NOT NULL OR NEW.erased_at IS NOT NULL THEN
   DELETE FROM graph_search_documents WHERE node_id=NEW.node_id;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER graph_drop_hidden_search_document AFTER UPDATE OF retired_at,erased_at ON graph_nodes
 FOR EACH ROW WHEN(NEW.kind IN ('task','project')) EXECUTE FUNCTION graph_drop_hidden_search_document();

SELECT graph_search_put(o.node_id,'task',t.todo_id,t.description,'')
FROM todos t JOIN graph_node_origins o ON o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id);
SELECT graph_search_put(o.node_id,'project',p.project_id,p.title,
       concat_ws(E'
',nullif(p.goal,''),nullif(p.description,'')))
FROM intelligence_projects p JOIN graph_node_origins o ON o.relation='intelligence_projects' AND o.row_key=jsonb_build_array(p.project_id);

CREATE TRIGGER graph_writer_contract BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON graph_search_documents
 FOR EACH STATEMENT EXECUTE FUNCTION graph_require_writer();
REVOKE ALL ON graph_search_documents FROM PUBLIC;
REVOKE ALL ON FUNCTION graph_search_tokens(text),graph_search_put(bigint,text,text,text,text),
 graph_sync_search_document(),graph_drop_hidden_search_document() FROM PUBLIC;

SET LOCAL search_path=brain,brain_graph,public;
