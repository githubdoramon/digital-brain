"""Exercise the actual arrival trigger and snapshot boundary with PostgreSQL."""

from contextlib import contextmanager
from os import getenv
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import project_brief_trials as trials

OWNER = "brief-test@example.invalid"


def apply_migration(conn, name):
    migration = Path(__file__).resolve().parents[1] / "db_migrations" / name
    # Keep the migration in the disposable test schema.
    conn.execute(migration.read_text().split("\n", 1)[1])


@pytest.fixture
def database(monkeypatch):
    dsn = getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("MESSAGING_TEST_DSN must point to a disposable PostgreSQL instance")
    schema = f"brief_start_test_{uuid4().hex}"

    @contextmanager
    def connect():
        conn = psycopg.connect(dsn, row_factory=dict_row)
        try:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            conn.execute("SET statement_timeout='2s'")
            conn.commit()
            yield conn
        finally:
            conn.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        with connect() as conn:
            conn.execute("""
                CREATE TABLE intelligence_sources (
                    source_id BIGSERIAL PRIMARY KEY, kind TEXT, owner_email TEXT, payload JSONB
                );
                CREATE TABLE intelligence_projects (
                    project_id TEXT PRIMARY KEY, user_email TEXT, title TEXT,
                    description TEXT DEFAULT '', goal TEXT DEFAULT '',
                    status TEXT DEFAULT 'ongoing', archived BOOLEAN DEFAULT false
                );
                CREATE FUNCTION graph_read_origin(text,text,jsonb) RETURNS bigint
                LANGUAGE sql AS $$ SELECT 1::bigint $$;
            """)
            for name in ("0108_project_brief_trials.sql", "0109_project_brief_startup.sql"):
                apply_migration(conn, name)
            conn.execute(
                "INSERT INTO intelligence_projects(project_id,user_email,title) VALUES ('map',%s,'Map')",
                (OWNER,),
            )
            conn.commit()
        monkeypatch.setattr(trials.db, "get_conn", connect)
        monkeypatch.setattr(trials, "DEV_BYPASS_AUTH", False)
        monkeypatch.setattr(trials, "ALLOWED_USERS", {OWNER})
        monkeypatch.setattr(trials.evidence, "inputs_readable", lambda *_: True)
        yield connect
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def insert_source(conn, owner=OWNER):
    return conn.execute(
        """INSERT INTO intelligence_sources(kind,owner_email,payload) VALUES ('event',%s,'{}')
        RETURNING source_id""",
        (owner,),
    ).fetchone()["source_id"]


def test_start_and_baseline_do_not_wait_for_ingestion(database, monkeypatch):
    with database() as conn:
        original = insert_source(conn)
        conn.commit()
    assert trials.dispatch_arrivals() == 1

    with database() as slow_writer:
        late = insert_source(slow_writer)
        # Registration has to complete while the source insert remains uncommitted.
        trial_id = trials.start(OWNER, ["map"])
        with database() as conn:
            early = insert_source(conn)
            conn.commit()
        assert trials.dispatch_arrivals() == 1
        captured = []
        during_snapshot = []

        def initial_evidence(cur, project):
            def visible_sources():
                cur.execute("SELECT source_id FROM intelligence_sources ORDER BY source_id")
                return [p["source_id"] for p in cur.fetchall()]

            captured.extend(visible_sources())
            with database() as conn:
                during_snapshot.append(insert_source(conn))
                insert_source(conn, "another-owner@example.invalid")
                conn.commit()
            # New arrivals can dispatch before an earlier insert commits and
            # while the original snapshot is still open.
            assert trials.dispatch_arrivals() == 2
            slow_writer.commit()
            assert trials.dispatch_arrivals() == 1
            assert visible_sources() == captured
            return {"id": project["project_id"], "baseline": [], "generated": False}

        monkeypatch.setattr(trials.evidence, "baseline", initial_evidence)
        monkeypatch.setattr(
            trials.model, "generate", lambda project: {**project, "generated": True}
        )
        monkeypatch.setattr(
            trials.evidence,
            "arrival_context",
            lambda _cur, source, *_: ({"source_id": source, "node_id": source}, []),
        )
        monkeypatch.setattr(trials.evidence, "candidates", lambda *_: {})

        assert trials.process_once()  # Capture the starting snapshot.
        assert captured == [original, early]
        assert trials.process_once()  # Generate the brief.
        for _ in range(2):
            assert trials.process_once()
        assert not trials.process_once()

    with database() as conn:
        rows = conn.execute(
            """SELECT source_id,outcome FROM project_brief_arrivals
            WHERE trial_id=%s ORDER BY arrival_id""",
            (trial_id,),
        ).fetchall()
    assert [(r["source_id"], r["outcome"]) for r in rows] == [
        (early, "baseline"),
        (during_snapshot[0], "quiet"),
        (late, "quiet"),
    ]


def test_baseline_failure_logs_stage_and_retries_without_stopping(database, monkeypatch, caplog):
    trial_id = trials.start(OWNER, ["map"])

    def timeout(*_args):
        raise psycopg.errors.QueryCanceled("private source content")

    monkeypatch.setattr(trials.evidence, "baseline", timeout)
    assert trials.process_once()
    with database() as conn:
        row = conn.execute(
            "SELECT failures,stopped_at,state FROM project_brief_trials WHERE trial_id=%s",
            (trial_id,),
        ).fetchone()
    assert row["failures"] == 1
    assert row["stopped_at"] is None
    assert row["state"]["baseline_pending"]
    assert "stage=baseline reason=QueryCanceled sqlstate=57014" in caplog.text
    assert "private source content" not in caplog.text


def test_slow_evidence_lookup_preserves_transaction_and_reports_coverage(database, caplog):
    with database() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SET LOCAL statement_timeout='100ms'")
        missing = []
        rows = trials.evidence.baseline_rows(
            cur, "archive search", missing, "SELECT pg_sleep(1)", ()
        )
        assert rows == []
        assert missing == ["archive search"]
        assert cur.execute("SELECT title FROM intelligence_projects").fetchone()["title"] == "Map"
    assert "phase=archive search reason=QueryCanceled sqlstate=57014" in caplog.text


def test_recovery_retries_failed_baselines_and_clears_pre_snapshot_backlog(database, monkeypatch):
    trial_id = trials.start(OWNER, ["map"])
    with database() as conn:
        conn.execute(
            "UPDATE project_brief_trials SET failures=3,retry_at=now()+interval '1 hour' WHERE trial_id=%s",
            (trial_id,),
        )
        conn.execute(
            """INSERT INTO intelligence_sources(kind,owner_email,payload)
            SELECT 'event',%s,'{}' FROM generate_series(1,673)""",
            (OWNER,),
        )
        conn.commit()

    while trials.dispatch_arrivals():
        pass
    assert not trials.process_once()
    with database() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS pending FROM project_brief_arrivals WHERE outcome IS NULL"
            ).fetchone()["pending"]
            == 673
        )
        apply_migration(conn, "0110_retry_project_brief_baselines.sql")
        conn.commit()

    monkeypatch.setattr(
        trials.evidence,
        "baseline",
        lambda _cur, project: {"id": project["project_id"], "baseline": [], "generated": False},
    )
    assert trials.process_once()
    with database() as conn:
        assert conn.execute(
            "SELECT outcome,count(*) AS arrivals FROM project_brief_arrivals GROUP BY outcome"
        ).fetchall() == [{"outcome": "baseline", "arrivals": 673}]
        trial = conn.execute(
            "SELECT failures,state FROM project_brief_trials WHERE trial_id=%s", (trial_id,)
        ).fetchone()
    assert trial["failures"] == 0
    assert "baseline_pending" not in trial["state"]
