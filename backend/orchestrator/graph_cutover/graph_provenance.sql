CREATE TABLE graph_node_origins (
 relation text,row_key jsonb,node_id bigint NOT NULL REFERENCES graph_nodes,PRIMARY KEY(relation,row_key)
);
CREATE INDEX ON graph_node_origins(node_id);
INSERT INTO graph_node_origins SELECT k.relation,k.row_key,k.target_id FROM km k JOIN graph_nodes n ON n.node_id=k.target_id;
CREATE TABLE graph_legacy_version_pins (
 revision_node bigint PRIMARY KEY REFERENCES graph_nodes,assertion_id bigint,version integer,
 FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions
);
INSERT INTO graph_legacy_version_pins
 SELECT k.target_id,c.id,c.version FROM claims c JOIN km k USING(relation,row_key) WHERE c.archive;
CREATE TABLE graph_record_citations (
 record_id bigint REFERENCES graph_nodes,path text,ordinal bigint,source_id bigint NOT NULL,
 source_kind text NOT NULL DEFAULT 'source_revision' CHECK(source_kind='source_revision'),passage jsonb NOT NULL,
 PRIMARY KEY(record_id,path,ordinal),FOREIGN KEY(source_id,source_kind) REFERENCES graph_nodes(node_id,kind)
);
CREATE INDEX ON graph_record_citations(source_id);
-- Includes distinct occurrences in a decision, retaining the exact passage and role.
WITH bags AS (
 SELECT pg_temp.scalar_id('intelligence_projects',project_id) record_id,'evidence.source_id' path,evidence bag FROM brain.intelligence_projects
 UNION ALL SELECT pg_temp.scalar_id('intelligence_proposals',p.proposal_id),v.path,v.bag FROM brain.intelligence_proposals p
 CROSS JOIN LATERAL (VALUES ('evidence.source_id',p.evidence),('resolution_evidence.source_id',p.resolution_evidence),
 ('payload.review_evidence.source_id',p.payload->'review_evidence')) v(path,bag)
), action_rows AS (
 SELECT t.*,jsonb_build_array(t.todo_id,t.user_email,t.action,t.recorded_at,
       encode(sha256(convert_to(t.evidence::text,'UTF8')),'hex'),
       row_number() OVER(PARTITION BY t.todo_id,t.user_email,t.action,t.recorded_at,t.evidence ORDER BY t.ctid)) row_key
 FROM brain.intelligence_task_evidence t
), all_bags AS (
 SELECT * FROM bags UNION ALL SELECT k.target_id,'evidence.source_id',a.evidence FROM action_rows a JOIN km k USING(row_key) WHERE k.relation='intelligence_task_evidence'
)
INSERT INTO graph_record_citations(record_id,path,ordinal,source_id,passage)
 SELECT b.record_id,b.path,r.occurrence::bigint,r.dst,b.bag->(r.occurrence::int-1)
 FROM all_bags b JOIN refs r ON (r.src,r.path)=(b.record_id,b.path) AND r.dst IS NOT NULL;
