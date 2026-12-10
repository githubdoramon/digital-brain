-- Private offline rehearsal. No application role gets access to the underlying tables.
CREATE TABLE IF NOT EXISTS graph_scopes (
 scope_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 owner_email text UNIQUE NULLS NOT DISTINCT
);
CREATE TABLE IF NOT EXISTS graph_baseline (
 singleton boolean PRIMARY KEY CHECK(singleton), observed_at timestamptz NOT NULL
);
-- Existing map targets are positive. Negative IDs reserve a disjoint space for
-- episodes extracted from scalar fields, with stable identity across rehearsals.
CREATE TABLE IF NOT EXISTS graph_generated_ids (
 address jsonb PRIMARY KEY,
 id bigint GENERATED ALWAYS AS IDENTITY (INCREMENT BY -1 START WITH -1 MAXVALUE -1) UNIQUE
);
CREATE TABLE graph_node_kinds(kind text PRIMARY KEY);
-- @node_kinds
CREATE TABLE IF NOT EXISTS graph_nodes (
 node_id bigint PRIMARY KEY, kind text NOT NULL REFERENCES graph_node_kinds, scope_id bigint NOT NULL REFERENCES graph_scopes,
 retired_at timestamptz, current_eligible boolean NOT NULL DEFAULT true,
 UNIQUE(node_id,kind), UNIQUE(node_id,scope_id)
);
CREATE TABLE IF NOT EXISTS graph_read_grants (
 node_id bigint REFERENCES graph_nodes, audience_scope bigint REFERENCES graph_scopes,
 PRIMARY KEY(node_id,audience_scope)
);
CREATE TABLE IF NOT EXISTS graph_predicates (
 predicate text PRIMARY KEY, shape text NOT NULL CHECK(shape IN ('binary','value','claim','structural')),
 inverse_name text NOT NULL, is_symmetric boolean NOT NULL DEFAULT false,
 UNIQUE(predicate,shape)
);
CREATE TABLE IF NOT EXISTS graph_endpoint_types (
 predicate text REFERENCES graph_predicates, subject_kind text, object_kind text,
 PRIMARY KEY(predicate,subject_kind,object_kind)
);
CREATE TABLE IF NOT EXISTS graph_assertions (
 assertion_id bigint PRIMARY KEY, node_kind text NOT NULL DEFAULT 'assertion' CHECK(node_kind='assertion'),
 scope_id bigint NOT NULL, predicate text NOT NULL, shape text NOT NULL CHECK(shape IN ('binary','value','claim')),
 FOREIGN KEY(assertion_id,node_kind) REFERENCES graph_nodes(node_id,kind),
 FOREIGN KEY(assertion_id,scope_id) REFERENCES graph_nodes(node_id,scope_id),
 FOREIGN KEY(predicate,shape) REFERENCES graph_predicates(predicate,shape),
 UNIQUE(assertion_id,predicate,shape), UNIQUE(assertion_id,scope_id)
);
CREATE TABLE graph_value_types (
 predicate text REFERENCES graph_predicates,subject_kind text,json_type text CHECK(json_type IN ('string','number','boolean','array','object')),
 PRIMARY KEY(predicate,subject_kind,json_type)
);
CREATE TABLE IF NOT EXISTS graph_assertion_versions (
 assertion_id bigint, scope_id bigint NOT NULL, version integer CHECK(version>0), predicate text NOT NULL, shape text NOT NULL,
 subject_id bigint, subject_kind text, object_id bigint, object_kind text,
 status text NOT NULL CHECK(status IN ('accepted','uncertain','conflicted','withdrawn','historical')),
 recorded_at timestamptz NOT NULL, replaced_at timestamptz, archived_snapshot boolean NOT NULL DEFAULT false,
 literal jsonb, literal_type text GENERATED ALWAYS AS (jsonb_typeof(literal)) STORED,
 valid_during tstzrange, occurrence_at timestamptz, qualifiers jsonb NOT NULL,
 PRIMARY KEY(assertion_id,version),
 FOREIGN KEY(assertion_id,scope_id) REFERENCES graph_assertions(assertion_id,scope_id),
 FOREIGN KEY(assertion_id,predicate,shape) REFERENCES graph_assertions(assertion_id,predicate,shape),
 FOREIGN KEY(subject_id,subject_kind) REFERENCES graph_nodes(node_id,kind) MATCH FULL,
 FOREIGN KEY(object_id,object_kind) REFERENCES graph_nodes(node_id,kind) MATCH FULL,
 FOREIGN KEY(predicate,subject_kind,object_kind) REFERENCES graph_endpoint_types,
 FOREIGN KEY(predicate,subject_kind,literal_type) REFERENCES graph_value_types,
 CHECK ((shape='binary' AND literal IS NULL AND subject_id IS NOT NULL AND object_id IS NOT NULL AND valid_during IS NOT NULL)
     OR (shape='claim' AND object_id IS NULL AND literal IS NULL)
     OR (shape='value' AND subject_id IS NOT NULL AND object_id IS NULL AND literal IS NOT NULL)),
 CHECK(valid_during IS NULL OR (NOT isempty(valid_during) AND NOT upper_inc(valid_during))),
 CHECK(replaced_at IS NULL OR replaced_at>=recorded_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS graph_one_head ON graph_assertion_versions(assertion_id)
 WHERE replaced_at IS NULL AND NOT archived_snapshot;
CREATE INDEX IF NOT EXISTS graph_from_node ON graph_assertion_versions(subject_id,predicate);
CREATE INDEX IF NOT EXISTS graph_to_node ON graph_assertion_versions(object_id,predicate);
CREATE TABLE IF NOT EXISTS graph_participants (
 assertion_id bigint, version integer, role text CHECK(role IN ('primary','about')), node_id bigint REFERENCES graph_nodes,
 PRIMARY KEY(assertion_id,version,role,node_id),
 FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions
);
CREATE TABLE IF NOT EXISTS graph_citations (
 assertion_id bigint, version integer, ordinal bigint, source_id bigint NOT NULL,
 source_kind text NOT NULL DEFAULT 'source_revision' CHECK(source_kind='source_revision'), passage jsonb NOT NULL,
 PRIMARY KEY(assertion_id,version,ordinal), FOREIGN KEY(assertion_id,version) REFERENCES graph_assertion_versions,
 FOREIGN KEY(source_id,source_kind) REFERENCES graph_nodes(node_id,kind)
);
CREATE INDEX IF NOT EXISTS graph_citation_source ON graph_citations(source_id);
-- Immutable/observed structure uses its owning record as basis. A projection of
-- an existing structural FK never creates another assertion.
CREATE TABLE IF NOT EXISTS graph_structure (
 basis_id bigint REFERENCES graph_nodes, predicate text, subject_id bigint, subject_kind text NOT NULL,
 object_id bigint, object_kind text NOT NULL,
 PRIMARY KEY(basis_id,predicate,subject_id,object_id),
 FOREIGN KEY(predicate,subject_kind,object_kind) REFERENCES graph_endpoint_types,
 FOREIGN KEY(subject_id,subject_kind) REFERENCES graph_nodes(node_id,kind),
 FOREIGN KEY(object_id,object_kind) REFERENCES graph_nodes(node_id,kind)
);
CREATE INDEX IF NOT EXISTS graph_structure_reverse ON graph_structure(object_id,predicate);
CREATE TABLE IF NOT EXISTS graph_required_inputs (
 dependent_id bigint REFERENCES graph_nodes, input_id bigint REFERENCES graph_nodes,
 PRIMARY KEY(dependent_id,input_id)
);
CREATE INDEX IF NOT EXISTS graph_inputs_reverse ON graph_required_inputs(input_id,dependent_id);

CREATE INDEX ON graph_structure(subject_id,predicate);
CREATE INDEX ON graph_participants(node_id,role);
