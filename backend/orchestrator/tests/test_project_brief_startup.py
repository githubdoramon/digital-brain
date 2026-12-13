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
def database(monkeypatch, request):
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
                    source_id BIGSERIAL PRIMARY KEY, kind TEXT, entity_id TEXT, owner_email TEXT, payload JSONB, learning_context_id TEXT
                );
                CREATE TABLE intelligence_projects (
                    project_id TEXT PRIMARY KEY, user_email TEXT, title TEXT,
                    description TEXT DEFAULT '', goal TEXT DEFAULT '',
                    status TEXT DEFAULT 'ongoing', archived BOOLEAN DEFAULT false
                );
                CREATE FUNCTION graph_read_origin(text,text,jsonb) RETURNS bigint
                LANGUAGE sql AS $$ SELECT 1::bigint $$;
            """)
            for name in (
                "0108_project_brief_trials.sql",
                "0109_project_brief_startup.sql",
                "0111_project_brief_review_replay.sql",
            ):
                if name.startswith("0111") and getattr(request, "param", None) == "before_replay":
                    continue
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


def test_baseline_timeout_logs_stage_and_retries_without_spending_attempts(database, monkeypatch, caplog):
    trial_id = trials.start(OWNER, ["map"])

    def timeout(*_args):
        raise psycopg.errors.QueryCanceled("private source content")

    monkeypatch.setattr(trials.evidence, "baseline", timeout)
    assert trials.process_once()
    with database() as conn:
        row = conn.execute(
            "SELECT failures,stopped_at,state,retry_at>now() AS delayed FROM project_brief_trials WHERE trial_id=%s",
            (trial_id,),
        ).fetchone()
    assert row["failures"] == 0 and row["delayed"]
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


@pytest.mark.parametrize("database", ["before_replay"], indirect=True)
def test_replay_existing_51_failures_and_skip_a_superseded_revision(database, monkeypatch):
    from fastapi import HTTPException

    trial_id = trials.start(OWNER, ["map"])
    with database() as conn:
        conn.execute(
            """UPDATE project_brief_trials SET state='{"projects": {"map": {"generated": true}}}'"""
        )
        conn.execute(
            """INSERT INTO intelligence_sources(kind,entity_id,owner_email,payload)
            SELECT 'event',i::text,%s,'{}' FROM generate_series(1,51) i""",
            (OWNER,),
        )
        # Another revision of the first calendar event has already been assessed.
        conn.execute(
            """INSERT INTO intelligence_sources(kind,entity_id,owner_email,payload)
            VALUES ('event','1',%s,'{}')""",
            (OWNER,),
        )
        conn.commit()
    assert trials.dispatch_arrivals() == 52
    with database() as conn:
        conn.execute(
            """UPDATE project_brief_arrivals SET outcome=CASE WHEN source_id=52 THEN 'reviewed' ELSE 'failed' END"""
        )
        conn.commit()
    with database() as conn:
        apply_migration(conn, "0111_project_brief_review_replay.sql")
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM project_brief_arrivals WHERE replay AND outcome IS NULL"
            ).fetchone()["n"]
            == 51
        )
        conn.commit()
    with pytest.raises(HTTPException) as denied:
        trials.control("another@example.invalid", trial_id, "replay")
    assert denied.value.status_code == 404
    trials.control(OWNER, trial_id, "replay")
    trials.control(OWNER, trial_id, "replay")
    monkeypatch.setattr(
        trials,
        "arrival_inputs",
        lambda _, a: ({"source_id": a["source_id"], "node_id": a["source_id"]}, []),
    )
    monkeypatch.setattr(trials.evidence, "candidates", lambda *_: {})
    for _ in range(51):
        assert trials.process_once()
    assert not trials.process_once()
    with database() as conn:
        assert {
            r["outcome"]: r["n"]
            for r in conn.execute(
                "SELECT outcome,count(*) AS n FROM project_brief_arrivals GROUP BY outcome"
            )
        } == {"quiet": 50, "superseded": 1, "reviewed": 1}


def test_deferral_preserves_rejection_and_retry_receives_it(database, monkeypatch, caplog):
    trial_id = trials.start(OWNER, ["map"])
    with database() as conn:
        conn.execute(
            """UPDATE project_brief_trials SET state='{"projects": {"map": {"generated": true}}}'"""
        )
        insert_source(conn)
        conn.commit()
    trials.dispatch_arrivals()
    monkeypatch.setattr(
        trials, "arrival_inputs", lambda *_: ({"kind": "event", "source_id": 1, "node_id": 1}, [])
    )
    monkeypatch.setattr(trials.evidence, "candidates", lambda *_: {"map": {}})
    seen = []

    def review(*args, previous_failure, replay):
        assert trials.llm_admission.is_background()
        seen.append(previous_failure)
        if len(seen) == 2:
            raise trials.llm_admission.BackgroundDeferred("background_turn")
        if len(seen) == 3:
            raise psycopg.errors.QueryCanceled("private source content")
        raise trials.model.BriefRejection("Brief item is too long")

    monkeypatch.setattr(trials.model, "review", review)
    for expected in [1, 1, 1, 2, 3]:
        with database() as conn:
            conn.execute("UPDATE project_brief_trials SET retry_at=now()")
            conn.commit()
        assert trials.process_once()
        with database() as conn:
            row = conn.execute(
                "SELECT review_attempts,failure_reason,outcome FROM project_brief_arrivals"
            ).fetchone()
            assert row["review_attempts"] == expected
            assert row["outcome"] == ("failed" if expected == 3 else None)
            assert row["failure_reason"] == "Brief item is too long"
    assert seen == [None] + ["Brief item is too long"] * 4
    assert "detail=Brief item is too long" in caplog.text
    trials.control(OWNER, trial_id, "replay")
    assert trials.process_once()
    assert seen[-1] == "Brief item is too long"


def test_calendar_arrivals_review_only_changed_relevant_occurrences(database, monkeypatch):
    # This fixture substitutes graph projections without installing the production database roles.
    monkeypatch.setattr(trials.db, "bind_graph_owner",
                        lambda cur, owner: cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,)))

    from psycopg.types.json import Jsonb

    monkeypatch.setattr(trials.db, "GRAPH_TASK_SCHEMA", "brain_graph")
    trial_id = trials.start(OWNER, ["map"])
    with database() as conn:
        conn.execute("""
            ALTER TABLE intelligence_sources ADD COLUMN observed_at timestamptz DEFAULT clock_timestamp(),
                ADD COLUMN historical boolean DEFAULT false;
            CREATE VIEW graph_node_origins AS
                SELECT 'intelligence_sources'::text AS relation,jsonb_build_array(source_id::text) AS row_key,
                       source_id AS node_id FROM intelligence_sources
                UNION ALL VALUES ('events','["linked"]'::jsonb,-1),('intelligence_projects','["map"]'::jsonb,-2);
            CREATE VIEW graph_readable_binary AS SELECT -1 AS subject_id,-2 AS object_id,'IN_PROJECT'::text AS predicate;
        """)
        project = {"generated": True, "title": "Atlas", "routing": ["atlas"], "baseline": [], "items": {}}
        conn.execute("UPDATE project_brief_trials SET state=%s WHERE trial_id=%s",
                     (Jsonb({"projects": {"map": project}, "order": ["map"]}), trial_id))
        common = "Calendar agenda. " * 150
        for occurrence, agenda in (("linked", "Initial"), ("other", "Initial"), ("linked", "Initial"),
                                   ("linked", common + "Tester onboarding"), ("linked", common + "Release review")):
            conn.execute("""INSERT INTO intelligence_sources(kind,entity_id,owner_email,payload)
                            VALUES ('event',%s,%s,%s)""",
                         (occurrence, OWNER, Jsonb({"title": "Meeting", "text": agenda})))
        conn.commit()
    monkeypatch.setattr(trials.evidence, "READABLE", "true")
    seen = []

    def review(projects, hints, packet, context, **kwargs):
        assert hints["map"]["linked"]
        seen.append((packet, context))
        return {}, {}

    monkeypatch.setattr(trials.model, "review", review)
    assert trials.dispatch_arrivals() == 5
    for _ in range(5):
        assert trials.process_once()
    assert not trials.process_once()
    with database() as conn:
        outcomes = conn.execute("SELECT outcome FROM project_brief_arrivals ORDER BY source_id").fetchall()
    assert [r["outcome"] for r in outcomes] == ["reviewed", "unrelated", "unchanged", "reviewed", "reviewed"]
    assert len(seen) == 3
    packet, (previous,) = seen[-1]
    assert previous["entity_id"] == packet["entity_id"] == "linked"
    assert previous["passages"][-1].endswith("Tester onboarding")
    assert packet["passages"][-1].endswith("Release review")
    activity = trials.get(OWNER, trial_id)["activity"]
    assert [a["review"]["source"]["ref"] for a in activity] == ["source:5", "source:4", "source:1"]


def test_span_replay_targets_only_failed_quote_validation(database):
    trial_id = trials.start(OWNER, ["map"])
    with database() as conn:
        for reason in ("Invalid brief evidence: quote does not match the cited passage", "Missing new evidence"):
            conn.execute("""INSERT INTO project_brief_arrivals(trial_id,source_id,outcome,review_attempts,failure_reason)
                         VALUES (%s,%s,'failed',3,%s)""", (trial_id, insert_source(conn), reason))
        apply_migration(conn, "0128_brief_span_replay.sql")
        rows = conn.execute("SELECT outcome,review_attempts,replay FROM project_brief_arrivals ORDER BY source_id").fetchall()
        assert rows == [{"outcome": None, "review_attempts": 0, "replay": True},
                        {"outcome": "failed", "review_attempts": 3, "replay": False}]


@pytest.mark.parametrize("destination", [None, "other"])
@pytest.mark.parametrize("conversation", [False, True])
def test_correct_project_replays_only_scoped_messages(
    database, monkeypatch, conversation, destination
):
    from fastapi import HTTPException
    from psycopg.types.json import Jsonb

    with database() as conn:
        conn.execute(
            "INSERT INTO intelligence_projects(project_id,user_email,title) VALUES ('other',%s,'Other')",
            (OWNER,),
        )
        conn.commit()
    trial_id = trials.start(OWNER, ["map", "other"])

    def packet(i):
        return {
            "source_id": i,
            "node_id": i,
            "kind": "message",
            "entity_id": str(max(2, i)),
            "container": "chat" if i <= 3 else "elsewhere",
            "ref": f"source:{i}",
            "title": "Notes",
            "passages": ["Update"],
        }

    project = {
        "generated": True,
        "baseline": [],
        "items": {},
        "drafts": {},
        "records": {},
        "links": [],
        "routing": [],
        "title": "Map",
    }
    state = {
        "order": ["map", "other"],
        "projects": {
            "other": project,
            "map": dict(
                project,
                items={
                    str(i): {"id": str(i), "text": "Test", "evidence": [packet(i)]}
                    for i in [2, 3, 4]
                },
            ),
        },
    }
    with database() as conn:
        version = conn.execute(
            "UPDATE project_brief_trials SET state=%s RETURNING version", (Jsonb(state),)
        ).fetchone()["version"]
        for i in range(1, 5):
            conn.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,payload,learning_context_id)
                         VALUES ('message',%s,%s,'{}',%s)""",
                (packet(i)["entity_id"], OWNER, packet(i)["container"]),
            )
        conn.commit()
    assert trials.dispatch_arrivals() == 4
    with database() as conn:
        conn.execute("UPDATE project_brief_arrivals SET outcome='reviewed'")
        conn.commit()

    def correct(owner, version):
        return trials.correct(
            owner, trial_id, "map", 2, version, conversation=conversation, destination=destination
        )

    with pytest.raises(HTTPException) as denied:
        correct("other@example.invalid", version)
    assert denied.value.status_code == 404
    assert correct(OWNER, version)["queued"] == (3 if conversation else 2)
    with pytest.raises(HTTPException) as stale:
        correct(OWNER, version)
    assert stale.value.status_code == 409
    seen = []

    def review(projects, hints, arrival, context, **kwargs):
        assert list(hints) == ["other"] and hints["other"]["assigned"] and kwargs["replay"]
        seen.append(arrival["source_id"])
        return {}, {"other": {"relevant": True, "changes": []}}

    monkeypatch.setattr(trials, "arrival_inputs", lambda _, a: (packet(a["source_id"]), []))
    monkeypatch.setattr(trials.model, "review", review)
    for _ in range(3 if conversation else 2):
        assert trials.process_once()
    assert seen == (([2, 3] if conversation else [2]) if destination else [])
    with database() as conn:
        items = conn.execute("SELECT state FROM project_brief_trials").fetchone()["state"][
            "projects"
        ]["map"]["items"]
        assert set(items) == ({"4"} if conversation else {"3", "4"})
        row = conn.execute("SELECT review FROM project_brief_arrivals WHERE source_id=2").fetchone()
        assert not row["review"]["projects"]["map"]["relevant"]
        if destination:
            assert row["review"]["projects"]["other"]["relevant"]
        else:
            assert "other" not in row["review"]["projects"]


@pytest.mark.parametrize("protected", ["edited", "pinned"])
def test_correction_protects_manual_work(protected):
    from fastapi import HTTPException

    pin = {"kind": "message", "entity_id": "e", "container": "c", "source_id": 1}
    item = {protected: True, "evidence": [pin]}
    project = {"items": {"keep": item}}
    with pytest.raises(HTTPException) as conflict:
        trials._remove_affected(project, {"container": "c"})
    assert conflict.value.status_code == 409
    assert project["items"]["keep"] == item
