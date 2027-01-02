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
                CREATE TABLE graph_instructions(knowledge_id text PRIMARY KEY);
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
        CREATE TABLE graph_nodes(node_id bigint, scope_id bigint,kind text);
        CREATE TABLE graph_participants(assertion_id bigint,version int,node_id bigint);
        INSERT INTO graph_nodes VALUES(1,1,'principal');
        INSERT INTO graph_participants VALUES(9999,1,1),(9998,1,1),(9997,1,1);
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
    graph_rows.execute("INSERT INTO graph_instructions VALUES ('9997')")
    assert not knowledge.list_items(
        "owner", subject="self", include_manifest=True, include_evidence=False
    )


def test_summary_union_locks_shared_inputs_and_pins_exact_versions(graph_rows):
    cur = graph_rows
    graph_knowledge.bind(cur, "owner")
    cur.execute("""
        CREATE TABLE graph_summary_pins(user_email text, subject_node bigint, summary_version bigint,
            assertion_id bigint, version integer);
        CREATE TABLE graph_nodes(node_id bigint PRIMARY KEY,access_generation bigint);
        INSERT INTO graph_nodes VALUES(8,1),(9,2),(12,4);
        CREATE FUNCTION graph_inputs_for(bigint) RETURNS TABLE(input_id bigint)
            LANGUAGE SQL AS 'SELECT 12::bigint WHERE $1 IN (8,9)';
    """)
    migrations = Path(__file__).parents[1] / "db_migrations"
    manifest = (migrations / "0105_graph_packet_manifest_reads.sql").read_text()
    cur.execute(
        manifest[manifest.index("CREATE OR REPLACE FUNCTION") : manifest.rindex("SET LOCAL")]
    )
    validate = (migrations / "0102_graph_authority.sql").read_text()
    start = validate.index("CREATE OR REPLACE FUNCTION graph_validate_packet")
    cur.execute(validate[start : validate.index("END $$;", start) + len("END $$;")])
    row = {"user_email": "owner", "subject_node": 22, "version": 4}
    pins = [("9", 9, 1, [[9, 2], [12, 4]]), ("8", 8, 1, [[8, 1], [12, 4]])]
    graph_knowledge.validate_summary_basis(cur, pins)
    graph_knowledge.pin_summary(cur, row, pins)
    assert cur.execute("SELECT count(*) n FROM graph_summary_pins").fetchone()["n"] == 2
    for invalid in [("8", 8, 2), ("8", 9, 1), ("9999", 9999, 1), ("9998", 9998, 1)]:
        with pytest.raises(graph_knowledge.SummaryBasisChanged):
            graph_knowledge.pin_summary(cur, row, [(*invalid, [])])
    cur.execute("UPDATE graph_nodes SET access_generation=5 WHERE node_id=12")
    with pytest.raises(graph_knowledge.SummaryBasisChanged):
        graph_knowledge.validate_summary_basis(cur, pins)
    pins[0][3][1][1] = 5
    with pytest.raises(graph_knowledge.SummaryBasisChanged):
        graph_knowledge.validate_summary_basis(cur, pins)


def test_summary_delivery_counts_real_invalidations_by_kind(graph_rows, monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    cur = graph_rows
    cur.execute("""
        CREATE TABLE graph_changes(change_id bigint, change_kind text, changed_at timestamptz,
            assertion_id bigint,subject_id bigint,transaction_id xid8);
        INSERT INTO graph_changes VALUES
            (1,'claim_changed',now()-interval '2 minutes',101,123,pg_current_xact_id()),
            (2,'access_changed',now(),NULL,123,pg_current_xact_id());
        CREATE TABLE graph_change_deliveries(change_id bigint,consumer text,lease_token uuid,
            lease_until timestamptz, acknowledged_at timestamptz);
        INSERT INTO graph_change_deliveries(change_id,consumer)
            SELECT change_id,'summary_invalidation' FROM graph_changes;
        CREATE FUNCTION graph_claim_deliveries(text,int,uuid,int) RETURNS TABLE(change_id bigint)
            LANGUAGE SQL AS 'UPDATE graph_change_deliveries SET lease_token=$3,lease_until=now()+interval ''2 minutes''
            WHERE consumer=$1 RETURNING change_id';
        CREATE FUNCTION graph_finish_delivery(text,bigint,uuid,boolean) RETURNS boolean
            LANGUAGE SQL AS 'UPDATE graph_change_deliveries SET acknowledged_at=now() WHERE change_id=$2 RETURNING true';
        CREATE FUNCTION graph_dependents_for(bigint) RETURNS TABLE(dependent_id bigint)
            LANGUAGE SQL AS 'SELECT 102::bigint WHERE $1=123';
        CREATE TABLE knowledge_summaries(user_email text,subject_node bigint,version int,
            rendered_version int,basis_snapshot pg_snapshot,summary text,next_attempt_at timestamptz);
        CREATE TABLE graph_summary_pins(user_email text,subject_node bigint,summary_version int,assertion_id bigint);
        INSERT INTO knowledge_summaries VALUES
            ('owner',1,1,1,NULL,'first',now()), ('owner',2,1,1,NULL,'second',now()),
            ('owner',3,2,1,NULL,NULL,now()), ('owner',4,1,1,NULL,'unrelated',now());
        INSERT INTO graph_summary_pins VALUES ('owner',1,1,101),('owner',2,1,102),('owner',3,2,102),('owner',4,1,103);
    """)
    migration = (Path(__file__).parents[1] / "db_migrations/0124_learning_recovery.sql").read_text()
    start = migration.index("CREATE FUNCTION graph_apply_summary_change")
    cur.execute(migration[start : migration.index("END $$;", start) + len("END $$;")])
    batch = (Path(__file__).parents[1] / "db_migrations/0146_identity_context.sql").read_text()
    cur.execute(
        batch[
            batch.index("CREATE FUNCTION graph_apply_summary_batch") : batch.index("END $$;")
            + len("END $$;")
        ]
    )
    # A second access delivery hits the same subject. A stale token must
    # never acknowledge or alter its summary. Roll back this independent probe.
    cur.execute("SAVEPOINT batch_probe")
    cur.execute("""
        INSERT INTO graph_changes VALUES (3,'access_changed',now(),NULL,123,pg_current_xact_id());
        INSERT INTO graph_change_deliveries(change_id,consumer) VALUES(3,'summary_invalidation');
        UPDATE graph_change_deliveries SET lease_token='11111111-1111-1111-1111-111111111111',
            lease_until=now()+interval '1 minute' WHERE change_id IN (2,3);
        UPDATE graph_change_deliveries SET lease_token='11111111-1111-1111-1111-111111111111',
            lease_until=now()-interval '1 minute' WHERE change_id=1;
    """)
    results = cur.execute("""SELECT * FROM graph_apply_summary_batch(ARRAY[3,2,1]::bigint[],
        '11111111-1111-1111-1111-111111111111') ORDER BY delivery""").fetchall()
    assert results == [{"delivery": 2, "affected": 1}, {"delivery": 3, "affected": 0}]
    assert (
        cur.execute("SELECT summary FROM knowledge_summaries WHERE subject_node=1").fetchone()[
            "summary"
        ]
        == "first"
    )
    assert (
        cur.execute(
            "SELECT count(*) n FROM graph_change_deliveries WHERE acknowledged_at IS NULL"
        ).fetchone()["n"]
        == 1
    )
    cur.execute("ROLLBACK TO SAVEPOINT batch_probe")
    # Keep the synthetic schema entirely inside the fixture transaction.
    conn = SimpleNamespace(cursor=cur.connection.cursor, commit=lambda: None)
    monkeypatch.setattr(graph_knowledge.db, "get_conn", lambda: nullcontext(conn))
    caplog.set_level(logging.INFO)
    assert graph_knowledge.dispatch_invalidation()
    assert "kind=claim_changed deliveries=1 dirtied=1 dirtied_after_60s=1" in caplog.text
    assert "kind=access_changed deliveries=1 dirtied=1 dirtied_after_60s=0" in caplog.text
    assert [
        r["version"]
        for r in cur.execute("SELECT version FROM knowledge_summaries ORDER BY subject_node")
    ] == [2, 2, 2, 1]


def test_event_name_option_requires_visible_graph_link_and_owner(graph_rows, monkeypatch):
    import graph_associations
    import knowledge_naming

    monkeypatch.setattr(graph_associations, "ENABLED", True)
    import user_rules

    monkeypatch.setattr(user_rules, "RULES", "fixture_rules")
    cur = graph_rows
    cur.execute("""
        CREATE TABLE events(id text,owner_email text,is_cancelled boolean,raw jsonb);
        INSERT INTO events VALUES ('trip','owner',false,'{"source":"proposed_events"}');
        CREATE TABLE contacts(contact_id text,display_name text,owner_email text DEFAULT 'owner',aliases text[]);
        INSERT INTO contacts(contact_id,display_name) VALUES ('one','Alex Carter'),('two','Alex Smith');
        CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql AS 'SELECT $1';
        CREATE TABLE fixture_rules(user_email text,rule_payload jsonb,fact_mode text,rule_type text,rule_scope text[]);
        CREATE TABLE graph_node_origins(relation text,node_id bigint,row_key jsonb);
        INSERT INTO graph_node_origins VALUES
            ('events',4,'["trip"]'),('contacts',5,'["one"]'),('contacts',6,'["two"]');
        CREATE TABLE graph_binary_heads(assertion_id bigint,version integer,subject_id bigint,
            object_id bigint,predicate text);
        INSERT INTO graph_binary_heads VALUES
            (7,1,4,5,'EVENT_CONTACT'),(8,1,4,6,'EVENT_CONTACT');
        CREATE FUNCTION graph_readable_roots(bigint[]) RETURNS TABLE(node_id bigint)
            LANGUAGE SQL AS 'SELECT id FROM unnest($1) id WHERE id<>8';
    """)
    row = {"kind": "event", "entity_id": "trip", "text": "Alex joined our hike."}
    contacts = cur.execute("SELECT * FROM contacts").fetchall()
    assert knowledge_naming.choices(cur, "owner", row, contacts) == [
        {"name": "alex", "contact_ref": "contact:one", "origin": "event_participant"}
    ]
    assert not knowledge_naming.choices(cur, "other", row, contacts)
    cur.execute("""INSERT INTO fixture_rules VALUES
        ('owner','{"alias_text":"Alex","target_text":"Alex Carter"}','hard_rule','entity_alias','{}')""")
    assert knowledge_naming.choices(cur, "owner", row, contacts) == [
        {
            "name": "alex",
            "contact_ref": "contact:one",
            "origin": "explicit_alias",
            "event_participant": True,
        }
    ]
    cur.execute("UPDATE graph_binary_heads SET assertion_id=9998 WHERE assertion_id=7")
    assert not knowledge_naming.choices(cur, "owner", row, contacts)


def test_naming_preferences_filter_before_authorization_and_recheck_visibility(
    graph_rows, monkeypatch
):
    import knowledge_naming
    import user_rules

    cur = graph_rows
    monkeypatch.setattr(user_rules, "RULES", "fixture_rules")
    cur.execute("""
        SELECT set_config('brain.graph_viewer','owner',true);
        CREATE TABLE contacts(contact_id text,display_name text,owner_email text DEFAULT 'owner',aliases text[]);
        INSERT INTO contacts(contact_id,display_name) VALUES ('one','Alex Carter'),('two','Alex Smith');
        CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql AS 'SELECT $1';
        CREATE TABLE fixture_rules(user_email text,rule_payload jsonb,fact_mode text,rule_type text,rule_scope text[]);
        UPDATE graph_assertion_versions SET qualifiers=qualifiers || jsonb_build_object(
            'subject_ref','self','category','preference','status','current',
            'statement',CASE WHEN assertion_id=1 THEN 'By Alex I mean Alex Carter.' ELSE 'By Alex I mean Alex Smith.' END)
        WHERE assertion_id IN(1,2,3,4,5,6,9998,9999);
        UPDATE graph_assertion_versions SET scope_id=2 WHERE assertion_id=2;
        UPDATE graph_assertion_versions SET qualifiers=qualifiers || '{"inferred":true}' WHERE assertion_id=3;
        UPDATE graph_assertion_versions SET qualifiers=qualifiers || '{"valid_until":"2000-01-01"}' WHERE assertion_id=4;
        UPDATE graph_assertion_versions SET replaced_at=now() WHERE assertion_id=5;
        INSERT INTO graph_instructions VALUES('6');
    """)
    migration = (Path(__file__).parents[1] / "db_migrations/0146_identity_context.sql").read_text()
    cur.execute(
        migration[migration.index("CREATE INDEX graph_naming_preferences") :].split(";", 1)[0]
    )
    contacts = cur.execute("SELECT * FROM contacts").fetchall()
    [option] = knowledge_naming._defaults(cur, "owner", {"alex"}, contacts)
    assert option["contact_ref"] == "contact:one"
    assert cur.execute("SELECT last_value FROM probes").fetchone()["last_value"] <= 3
    cur.execute("UPDATE graph_assertion_versions SET archived_snapshot=true WHERE assertion_id=1")
    assert not knowledge_naming._defaults(cur, "owner", {"alex"}, contacts)


def test_summary_yields_immediately_to_graph_writer():
    dsn = os.getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL instance")
    table = sql.Identifier("busy_" + uuid4().hex)
    with psycopg.connect(dsn, autocommit=True) as setup:
        setup.execute(sql.SQL("CREATE SCHEMA {}").format(table))
        try:
            setup.execute(sql.SQL("CREATE TABLE {}.graph_nodes(node_id bigint PRIMARY KEY)").format(table))
            setup.execute(sql.SQL("INSERT INTO {}.graph_nodes VALUES(1),(2)").format(table))
            with psycopg.connect(dsn) as writer, psycopg.connect(dsn, row_factory=dict_row) as pub:
                writer.execute(sql.SQL("SELECT FROM {}.graph_nodes WHERE node_id=2 FOR UPDATE").format(table))
                pub.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(table))
                pub.execute("SET LOCAL statement_timeout = '2s'")
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    graph_knowledge.validate_summary_basis(pub.cursor(), [("a", 1, 1, [[1, 1], [2, 1]])])
                # SKIP LOCKED returns normally. A timeout would have aborted the transaction.
                assert pub.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
        finally:
            setup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(table))
