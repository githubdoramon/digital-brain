"""Measure visibility work using the production graph views on a disposable DB."""

import os
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import graph_knowledge
import knowledge


@pytest.fixture
def graph_rows(monkeypatch):
    dsn = os.getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL instance")
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        try:
            schema = sql.Identifier("embedding_" + uuid4().hex)
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            cur.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(schema))
            cur.execute("""
                CREATE TABLE graph_scopes(scope_id bigint PRIMARY KEY,owner_email text);
                CREATE TABLE graph_claim_keys(knowledge_id text PRIMARY KEY,assertion_id bigint UNIQUE,
                    embedding double precision[],embedding_version int);
                CREATE TABLE graph_assertion_versions(assertion_id bigint,version int,scope_id bigint,
                    qualifiers jsonb, replaced_at timestamptz, archived_snapshot boolean DEFAULT false,
                    PRIMARY KEY(assertion_id,version));
                CREATE TABLE graph_citations(assertion_id bigint,version int,passage jsonb,ordinal int);
                CREATE SEQUENCE probes;
                CREATE FUNCTION graph_can_read_nodes(ids bigint[]) RETURNS boolean LANGUAGE plpgsql AS $$
                BEGIN PERFORM nextval('probes'); RETURN ids[1]<>9999; END $$;
                CREATE FUNCTION graph_premises_current(id bigint,v int) RETURNS boolean LANGUAGE sql AS
                    'SELECT id<>9998';
                INSERT INTO graph_scopes VALUES(1,'owner'),(2,'other');
                INSERT INTO graph_claim_keys SELECT i::text,i,ARRAY[1.0],1 FROM generate_series(1,10000)i;
                INSERT INTO graph_assertion_versions(assertion_id,version,scope_id,qualifiers)
                    SELECT i,1,1,jsonb_build_object('statement','fixture','updated_at',now()+i*interval '1 second')
                    FROM generate_series(1,10000)i;
                ANALYZE graph_claim_keys; ANALYZE graph_assertion_versions;
            """)
            migration = (
                Path(__file__).parents[1] / "db_migrations/0102_graph_authority.sql"
            ).read_text()
            cur.execute(
                migration[
                    migration.index("CREATE OR REPLACE VIEW graph_claim_rows AS") : migration.index(
                        "CREATE OR REPLACE FUNCTION graph_store_claim("
                    )
                ]
            )

            def bind(cursor, owner):
                cursor.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))

            monkeypatch.setattr(graph_knowledge, "bind", bind)

            monkeypatch.setattr(knowledge, "get_conn", lambda: nullcontext(conn))
            monkeypatch.setattr(graph_knowledge.db, "GRAPH_TASK_SCHEMA", schema)
            yield cur
        finally:
            conn.rollback()


def test_embedding_queue_probes_only_missing_versions(graph_rows):
    cur = graph_rows

    def probes():
        return cur.execute(
            "SELECT CASE WHEN is_called THEN last_value ELSE 0 END n FROM probes"
        ).fetchone()["n"]

    assert graph_knowledge.index_candidate(cur, ["owner"]) is None
    assert probes() == 0
    cur.execute("""
        UPDATE graph_claim_keys SET embedding=NULL WHERE assertion_id>=5000;
        UPDATE graph_assertion_versions SET scope_id=2 WHERE assertion_id=10000;
        UPDATE graph_assertion_versions SET qualifiers=qualifiers||jsonb_build_object('deleted_at',now())
            WHERE assertion_id=9997;
        UPDATE graph_claim_keys SET embedding=ARRAY[0.5]::float8[],embedding_version=NULL WHERE assertion_id=9996;
    """)
    selected = graph_knowledge.index_candidate(cur, ["owner"])
    assert selected["knowledge_id"] == "9996"
    assert probes() <= 3
    assert graph_knowledge.index_candidate(cur, ["other"])["knowledge_id"] == "10000"
    before = probes()
    assert graph_knowledge.index_result(cur, selected, [0.25])
    assert probes() - before <= 1
    assert graph_knowledge.index_candidate(cur, ["owner"])["knowledge_id"] == "9995"
    cur.execute("UPDATE graph_assertion_versions SET version=2 WHERE assertion_id=9996")
    assert not graph_knowledge.index_result(cur, selected, [0.75])
    assert graph_knowledge.index_candidate(cur, ["owner"])["graph_version"] == 2
    assert cur.execute("SELECT embedding FROM graph_claim_keys WHERE assertion_id=9996").fetchone()[
        "embedding"
    ] == [0.25]


def test_summary_inputs_keep_authorized_version_pins_without_citations(graph_rows, monkeypatch):
    monkeypatch.setattr(knowledge.graph_archive, "IDENTITIES", "messaging_identities")
    graph_rows.execute("""
        CREATE TABLE graph_subject_aliases(scope_id bigint,entity_ref text,node_id bigint,label text);
        CREATE TABLE graph_claim_subject_rows(knowledge_id text,subject_ref text);
        CREATE TABLE messaging_identities(account_id text,identity_id text,contact_id text);
        CREATE TABLE messaging_accounts(account_id text,user_email text);
        CREATE TABLE contacts(contact_id text,emails text[]);
        CREATE FUNCTION knowledge_cosine(float8[],float8[]) RETURNS float8 LANGUAGE sql AS 'SELECT 0';
        CREATE FUNCTION graph_packet_manifest(bigint[]) RETURNS jsonb LANGUAGE sql AS 'SELECT to_jsonb($1)';
        INSERT INTO graph_claim_subject_rows VALUES ('9999','self'),('9998','self'),('9997','self');
    """)
    rows = knowledge.list_items(
        "owner", subject="self", include_manifest=True, include_evidence=False
    )
    assert len(rows) == 1
    (row,) = rows
    assert (row["assertion_id"], row["graph_version"], row["graph_manifest"]) == (9997, 1, [9997])
    assert "evidence" not in row and "embedding" not in row
