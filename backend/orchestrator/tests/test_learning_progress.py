# ruff: noqa: F811
"""Progress must distinguish incomplete history, active leases and waiting work."""

import json
import logging
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import DivisionByZero

import intelligence
import knowledge_jobs as jobs
import learning_progress as progress
from tests.test_intelligence import OTHER, OWNER, database, setup_owner  # noqa: F401


def source(
    database, ident, *, owner=OWNER, historical=True, kind="chat", sent="2025-12-01T12:00:00+00:00"
):
    with database() as conn:
        return conn.execute(
            """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload,historical)
            VALUES(%s,%s,%s,%s,%s,%s) RETURNING source_id""",
            (
                kind,
                ident,
                owner,
                ident,
                intelligence.json_value({"text": "Private anonymous evidence.", "sent_at": sent}),
                historical,
            ),
        ).fetchone()["source_id"]


def test_uninitialized_does_not_claim_empty_history_is_caught_up(database):
    report = progress.snapshot(OWNER)
    assert not report["initialized"] and not report["history_caught_up"]
    assert report["learning"]["history"]["state"] == "initializing"


def test_census_includes_history_not_yet_enqueued(database):
    setup_owner(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO documents(document_id,title,content) SELECT 'manual-'||n,'Device manual','Retained manual.' FROM generate_series(1,550) n"
        )
    jobs.initialize_owner(OWNER)
    with database() as conn:
        conn.execute("UPDATE knowledge_learning SET status='done'")
    report = progress.snapshot(OWNER)
    history = report["learning"]["history"]
    assert history["total"] == 550 and history["processed"] == 500
    assert history["not_enqueued"] == history["remaining"] == 50
    assert history["state"] == "pending" and not report["history_caught_up"]
    # A deployment must not invent a last-success timestamp for old receipts.
    assert history["last_success_at"] is None
    jobs.initialize_owner(OWNER)
    assert progress.snapshot(OWNER)["learning"]["history"]["ready"] == 50


def test_learning_states_ownership_expired_leases_and_original_dates(database):
    jobs.initialize_owner(OWNER)
    jobs.initialize_owner(OTHER)
    phases = [
        ("done", 1, None, "NOW()", True),
        ("pending", 0, None, "NOW()", True),
        ("running", 3, "NOW()+INTERVAL '15 minutes'", "NOW()", True),
        ("running", 3, "NOW()-INTERVAL '1 second'", "NOW()", True),
        ("failed", 1, None, "NOW()+INTERVAL '5 minutes'", True),
        ("failed", 3, None, "NOW()", True),
        ("deferred", 1, None, "NOW()", True),
        ("pending", 0, None, "NOW()", False),
    ]
    for i, (status, attempts, lease, due, historical) in enumerate(phases):
        ident = source(
            database,
            str(i),
            historical=historical,
            sent="2025-12-01T12:00:00+00:00" if historical else "2100-01-01T00:00:00+00:00",
        )
        with database() as conn:
            conn.execute(
                # Time expressions are constants in this synthetic test matrix.
                f"""INSERT INTO knowledge_learning(user_email,source_id,historical,status,attempts,
                    lease_until,next_attempt_at,started_at,last_success_at)
                VALUES(%s,%s,%s,%s,%s,{lease or "NULL"},{due},NOW()-INTERVAL '1 minute',
                    CASE WHEN %s='done' THEN NOW()-INTERVAL '2 minutes' END)""",
                (OWNER, ident, historical, status, attempts, status),
            )
    foreign = source(database, "foreign", owner=OTHER)
    with database() as conn:
        conn.execute(
            "INSERT INTO knowledge_learning(user_email,source_id) VALUES(%s,%s)", (OTHER, foreign)
        )
    report = progress.snapshot(OWNER)
    lane = report["learning"]["history"]
    assert lane["total"] == 7 and lane["remaining"] == 6
    assert [
        lane[name] for name in ("processed", "ready", "running", "retrying", "paused", "deferred")
    ] == [1, 2, 1, 1, 1, 1]
    assert len(lane["active"]) == 1 and lane["active"][0]["elapsed_s"] >= 60
    assert lane["oldest_pending_source_at"].year == 2025
    assert lane["oldest_pending_observed_at"].year >= 2026
    assert lane["last_success_at"] is not None and lane["next_retry_at"] is not None
    assert report["learning"]["ongoing"]["total"] == 1
    # Expired work is ready to claim. Only a live lease counts as running.
    assert report["counts"] == {"done": 1, "pending": 3, "running": 1, "failed": 2, "deferred": 1}
    assert jobs.progress(OWNER) == report["counts"]


def test_canonical_history_includes_late_imports_and_legacy_lane_is_retired(database):
    jobs.initialize_owner(OWNER)
    old = source(database, "late-import", kind="message", historical=False)
    source(database, "chat")
    source(database, "new", kind="document", historical=False, sent="2100-01-01T00:00:00+00:00")
    jobs.initialize_owner(OWNER)
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_learning SET status='failed',attempts=3,error_code='invalid_evidence' WHERE source_id=%s",
            (old,),
        )
    report = progress.snapshot(OWNER)
    lane = report["learning"]["history"]
    assert lane["total"] == 2 and lane["paused"] == 1
    assert not report["history_caught_up"]
    assert lane["errors"] == {"invalid_evidence": 1}
    assert report["intelligence"]["history"]["retired"]
    assert report["intelligence"]["scheduled"]["total"] == 1


def test_old_source_in_ongoing_queue_still_counts_as_unfinished_history(database):
    jobs.initialize_owner(OWNER)
    ref = source(database, "older-chat", historical=False)
    with database() as conn:
        conn.execute(
            """INSERT INTO knowledge_learning(user_email,source_id,historical,status,lease_until)
            VALUES(%s,%s,FALSE,'running',NOW()+INTERVAL '15 minutes')""",
            (OWNER, ref),
        )
    report = progress.snapshot(OWNER)
    assert report["learning"]["history"]["remaining"] == 1
    assert report["learning"]["ongoing"]["total"] == 0
    assert report["learning"]["history"]["active"][0]["queue_historical"] is False
    assert not report["history_caught_up"]


def test_summary_retries_active_runs_and_current_versions(database):
    jobs.initialize_owner(OWNER)
    with database() as conn:
        conn.execute(
            """INSERT INTO knowledge_summaries(user_email,subject_ref,version,rendered_version,error_code,next_attempt_at,lease_until)
            VALUES (%s,'self',2,1,'invalid_summary',NOW()+INTERVAL '5 minutes',NULL),
                (%s,'entity:current',1,1,NULL,NOW(),NOW()+INTERVAL '15 minutes'),
                (%s,'entity:active',2,1,NULL,NOW(),NOW()+INTERVAL '15 minutes')""",
            (OWNER, OWNER, OWNER),
        )
        conn.execute(
            "INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,status,started_at,lease_until) VALUES('scheduled',%s,'scheduled',NOW(),'running',NOW()-INTERVAL '2 minutes',NOW()+INTERVAL '15 minutes')",
            (OWNER,),
        )
    report = progress.snapshot(OWNER)
    summaries = report["summaries"]
    assert summaries["total"] == 3 and summaries["remaining"] == 2
    assert summaries["processed"] == summaries["running"] == summaries["retrying"] == 1
    assert summaries["errors"] == {"invalid_summary": 1}
    assert len(summaries["active"]) == 1
    scheduled = report["intelligence"]["scheduled"]
    assert scheduled["running_runs"] == 1 and scheduled["running"] == 0
    assert scheduled["active"][0]["elapsed_s"] >= 120
    assert scheduled["state"] == "processing"
    assert report["intelligence"]["history"]["retired"]


def test_summary_debounce_is_waiting_without_failed_retry(database):
    jobs.initialize_owner(OWNER)
    with database() as conn:
        conn.execute(
            """INSERT INTO knowledge_summaries(user_email,subject_ref,next_attempt_at)
            VALUES(%s,'self',NOW()+INTERVAL '2 seconds')""",
            (OWNER,),
        )
    summaries = progress.snapshot(OWNER)["summaries"]
    assert summaries["delayed"] == summaries["remaining"] == 1
    assert summaries["retrying"] == 0 and summaries["errors"] == {}


def test_paused_and_deferred_history_are_not_caught_up(database):
    jobs.initialize_owner(OWNER)
    for status, attempts in (("deferred", 1), ("failed", 3)):
        ref = source(database, status)
        with database() as conn:
            conn.execute(
                "INSERT INTO knowledge_learning(user_email,source_id,status,attempts) VALUES(%s,%s,%s,%s)",
                (OWNER, ref, status, attempts),
            )
    report = progress.snapshot(OWNER)
    assert report["learning"]["history"]["state"] == "waiting"
    assert not report["history_caught_up"]
    with database() as conn:
        conn.execute("UPDATE knowledge_learning SET status='done'")
    assert progress.snapshot(OWNER)["history_caught_up"]


def test_committed_learning_sets_success_time_failures_do_not(database, monkeypatch):
    jobs.initialize_owner(OWNER)
    for ident in ("successful", "failed"):
        ref = source(database, ident)
        with database() as conn:
            conn.execute(
                "INSERT INTO knowledge_learning(user_email,source_id) VALUES(%s,%s)", (OWNER, ref)
            )
    monkeypatch.setattr(jobs.intelligence_model, "analyze", lambda *a, **kw: ({}, []))
    assert jobs.process_once([OWNER])

    def fail(*a, **kw):
        raise ValueError("Synthetic failure")

    monkeypatch.setattr(jobs.intelligence_model, "analyze", fail)
    assert jobs.process_once([OWNER])
    with database() as conn:
        rows = conn.execute(
            "SELECT status,started_at,last_success_at FROM knowledge_learning ORDER BY source_id"
        ).fetchall()
    assert rows[0]["status"] == "done" and rows[0]["last_success_at"] is not None
    assert rows[1]["status"] == "failed" and rows[1]["last_success_at"] is None
    assert all(row["started_at"] is not None for row in rows)


def test_authenticated_api_exposes_same_snapshot_without_evidence(database, monkeypatch, caplog):
    from routes import intelligence as intelligence_routes
    from routes import knowledge as knowledge_routes

    jobs.initialize_owner(OWNER)
    source(database, "private-source")
    monkeypatch.setattr(intelligence_routes, "get_conn", database)
    app = FastAPI()
    app.include_router(knowledge_routes.create_knowledge_router())
    app.include_router(intelligence_routes.create_intelligence_router())
    # Other suites reload auth; override the exact dependencies bound to each router.
    for dependency in (knowledge_routes.get_current_user, intelligence_routes.get_current_user):
        app.dependency_overrides[dependency] = lambda: {"email": OWNER}
    with TestClient(app) as client:
        response = client.get("/mobile/knowledge/progress")
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        assert response.json()["details"]["learning"]["history"]["not_enqueued"] == 1
        assert client.get("/mobile/intelligence/status").json()["progress"]["history"]["total"] == 0
    caplog.set_level(logging.INFO)
    progress.log_snapshot(OWNER)
    assert "[learning] progress" in caplog.text and "lane=knowledge_history" in caplog.text
    assert '"not_enqueued": 1' in caplog.text
    assert "Private anonymous evidence" not in caplog.text + response.text
    assert "private-source" not in caplog.text + response.text
    assert "intelligence_sources" not in json.dumps(response.json())


def test_progress_heartbeat_runs_while_learning_and_summaries_are_blocked(monkeypatch):
    blocked = threading.Event()
    reported = threading.Event()
    monkeypatch.setattr(jobs, "_STOP", threading.Event())
    for name in ("_THREAD", "_SUMMARY_THREAD", "_PROGRESS_THREAD"):
        monkeypatch.setattr(jobs, name, None)
    monkeypatch.setattr(jobs, "_loop", lambda: blocked.wait(5))
    monkeypatch.setattr(jobs, "_summary_loop", lambda: blocked.wait(5))
    import intelligence_jobs

    monkeypatch.setattr(intelligence_jobs, "_owners", lambda: [OWNER])
    monkeypatch.setattr(progress, "log_snapshot", lambda owner: reported.set())
    try:
        jobs.start_worker()
        assert reported.wait(2)
        assert jobs.get_worker_status()["progress_worker_alive"]
        assert jobs.get_worker_status()["summary_worker_alive"]
    finally:
        blocked.set()
        jobs.stop_worker()
    assert not jobs.get_worker_status()["progress_worker_alive"]


def test_worker_sample_identifies_live_database_wait_without_query_text(database, monkeypatch, caplog):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep
    from uuid import uuid4

    import db
    from observability import learning_activity as activity

    monkeypatch.setattr(db, "DB_DSN", os.environ["MESSAGING_TEST_DSN"])
    monkeypatch.setattr(db, "POSTGRES_PASSWORD", "test")
    monkeypatch.setattr(db, "POSTGRES_SCHEMA", "public")
    monkeypatch.setattr(db, "GRAPH_TASK_SCHEMA", "")
    monkeypatch.setattr(progress, "get_conn", db.get_conn)
    lock_key = uuid4().int % (2**63)
    started = threading.Event()

    def blocked_selection():
        with activity.worker("intelligence"), db.get_conn() as conn, conn.cursor() as cur:
            started.set()
            activity.execute(
                cur, "context_proposals", "SELECT pg_advisory_xact_lock(%s) /* private probe */", (lock_key,),
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with database() as blocker:
            blocker.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            blocked = pool.submit(blocked_selection)
            assert started.wait(3)
            deadline = monotonic() + 3
            with caplog.at_level(logging.INFO):
                while '"wait_type": "Lock"' not in caplog.text and monotonic() < deadline:
                    progress.log_worker_sample()
                    sleep(0.01)
            assert '"stage": "context_proposals"' in caplog.text
            assert '"operation": "context_proposals"' in caplog.text
            assert '"wait_event": "advisory"' in caplog.text
            assert '"blockers": 1' in caplog.text
            assert f'"blocking_pids": [{blocker.info.backend_pid}]' in caplog.text
            assert "private probe" not in caplog.text
            with caplog.at_level(logging.INFO):
                sampled = {}
                deadline = monotonic() + 3
                while not sampled and monotonic() < deadline:
                    sampled = progress.sample_slow_queries(sampled)
                    sleep(0.01)
                assert progress.sample_slow_queries(sampled) == sampled
            assert caplog.text.count("slow_database_sample sessions=") == 1
            assert "private probe" not in caplog.text
        blocked.result(timeout=3)
    assert progress.sample_slow_queries(sampled) == {}
    assert not activity.sample()
    with activity.worker("intelligence"), db.get_conn() as conn, conn.cursor() as cur:
        with pytest.raises(DivisionByZero):
            activity.execute(cur, "context_proposals", "SELECT 1 / 0 /* private probe */")
    assert "operation=context_proposals error=DivisionByZero sqlstate=22012" in caplog.text
    assert "private probe" not in caplog.text


def test_delivery_sample_distinguishes_stored_pending_from_visible(database, monkeypatch, caplog):
    import db

    # This fixture substitutes graph projections without installing the production database roles.
    monkeypatch.setattr(db, "bind_graph_owner",
                        lambda cur, owner: cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,)))

    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "db_migrations"
    with database() as conn:
        for name in ("0108_project_brief_trials.sql", "0109_project_brief_startup.sql",
                     "0111_project_brief_review_replay.sql"):
            conn.execute((root / name).read_text().split("\n", 1)[1])
        conn.execute("""CREATE VIEW graph_proposals AS SELECT * FROM intelligence_proposals
                       WHERE proposal_id='visible' AND user_email=current_setting('brain.graph_viewer',true)""")
        conn.execute("""INSERT INTO intelligence_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
                        SELECT id,owner,'task',id,'{}','[]','private description'
                        FROM (VALUES ('visible',%s),('hidden',%s),('other',%s)) v(id,owner)""",
                     (OWNER, OWNER, OTHER))
        conn.execute("""INSERT INTO project_brief_trials(trial_id,owner_email,state)
                     VALUES ('00000000-0000-4000-8000-000000000001',%s,'{}')""", (OWNER,))
        conn.execute("""INSERT INTO messaging_accounts(account_id,provider,user_email)
                        VALUES ('wa-owner','whatsapp',%s),('wa-other','whatsapp',%s)""", (OWNER, OTHER))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                          (account_id,external_chat_id,oldest_message_id,oldest_from_me,oldest_timestamp_ms,state,request_id)
                        VALUES ('wa-owner','private-chat','private-message',false,1,'waiting','private-receipt'),
                               ('wa-other','other-chat','other-message',false,1,'waiting','other-receipt')""")
        conn.execute("""INSERT INTO messaging_inbox(account_id,generation,record_hash,payload,attempts)
                        VALUES ('wa-owner',1,'private-hash','{}',5),('wa-other',1,'other-hash','{}',5)""")
        conn.commit()
    ids = [source(database, ident) for ident in ("pending", "failed", "reviewed")]
    with database() as conn:
        conn.execute("""INSERT INTO project_brief_arrivals(trial_id,source_id,outcome,replay)
                     SELECT '00000000-0000-4000-8000-000000000001', id, outcome, replay
                     FROM unnest(%s::bigint[],%s::text[],%s::bool[]) a(id,outcome,replay)""",
                     (ids, [None, "failed", "reviewed"], [True, False, False]))
        conn.commit()
    monkeypatch.setattr(progress, "get_conn", lambda **_: database())
    monkeypatch.setattr(progress.graph_projects.db, "GRAPH_TASK_SCHEMA", "brain_graph")
    monkeypatch.setattr(progress.graph_projects, "PROPOSALS", "graph_proposals")
    caplog.set_level(logging.INFO)
    progress.log_delivery_sample(OWNER)
    assert '"pending": 2, "created_24h": 2' in caplog.text
    assert '"proposal_visibility": {"pending": 1}' in caplog.text
    assert '"failed": 1, "replay_pending": 1, "reviewed": 1' in caplog.text
    assert '"awaiting_dispatch": 3' in caplog.text
    assert '"whatsapp_stalled_archive": {"groups": 0, "alternate_tried": 0, "without_archived_messages": 0, "without_peer_cursor": 0}' in caplog.text
    assert '"sent_waiting": 1, "send_unconfirmed": 0' in caplog.text
    assert '"capture_failures": 0, "ready": 0, "retry_delayed": 0, "failed": 1' in caplog.text
    assert OWNER not in caplog.text and OTHER not in caplog.text
    for private_value in ("private description", "private-chat", "private-message", "private-receipt", "private-hash"):
        assert private_value not in caplog.text

    with database() as conn:
        conn.execute("DROP VIEW graph_proposals")
        conn.commit()
    caplog.clear()
    progress.log_delivery_sample(OWNER)
    assert '"proposal_visibility": {"error": "UndefinedTable", "sqlstate": "42P01"}' in caplog.text
    assert '"pending": 2, "created_24h": 2' in caplog.text
    assert '"awaiting_dispatch": 3' in caplog.text


def test_coverage_delta_separates_growth_from_stalls(monkeypatch):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(progress, "_previous", {})
    now = datetime.now(UTC)
    step = timedelta(seconds=progress.LOG_INTERVAL_SECONDS)
    counts = {"total": 10, "processed": 3, "ready": 7, "remaining": 7}
    assert progress.coverage_delta(OWNER, "scheduled", now, counts) is None
    assert progress.coverage_delta(OTHER, "scheduled", now, counts) is None
    assert progress.coverage_delta(OWNER, "scheduled", now + step, counts)["ready_without_progress"]
    counts.update(total=12, processed=6, remaining=6)
    delta = progress.coverage_delta(OWNER, "scheduled", now + 2 * step, counts)
    assert delta["total_delta"] == 2 and delta["processed_delta"] == 3
    assert delta["remaining_delta"] == -1 and not delta["ready_without_progress"]


def test_query_costs_include_repeated_short_queries(monkeypatch):
    from observability import learning_activity as activity

    monkeypatch.setattr(activity, "_timings", {})
    for _ in range(500):
        activity.record_query("worker", "lookup", 0.2)
    activity.record_query("worker", "lookup", 2)
    row, = activity.drain_queries()
    assert row["count"] == 501 and row["total_ms"] == 102000
    assert row["p95_upper_ms"] == 256 and row["max_ms"] == 2000
    assert not activity.drain_queries()


def test_scheduled_errors_separate_later_review_from_initial_work(database):
    setup_owner(database)
    part = source(database, "item", historical=False, kind="message", sent="2026-01-03T00:00:00+00:00")
    with database() as conn:
        conn.execute("""INSERT INTO intelligence_failures
                     (user_email,source_id,part,review,knowledge_only,error_code,attempts,next_attempt_at)
                     VALUES (%s,%s,0,false,false,'invalid_request',3,NULL),
                            (%s,%s,0,true,false,'invalid_evidence',3,NULL)""", (OWNER, part, OWNER, part))
    lane = progress.snapshot(OWNER)["intelligence"]["scheduled"]
    assert lane["errors"] == {"invalid_request": 1}
    assert lane["review_errors"] == {"invalid_evidence": 1}


def test_scheduled_warning_requires_due_covering_run(database, monkeypatch):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(progress, "_previous", {})
    setup_owner(database)
    source(database, "fresh", historical=False, kind="message", sent="2026-01-03T00:00:00+00:00")
    now = datetime.now(UTC)
    step = timedelta(seconds=progress.LOG_INTERVAL_SECONDS)
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET cutoff=now()-interval '1 hour',next_attempt_at=now()")
    lane = progress.snapshot(OWNER)["intelligence"]["scheduled"]
    assert lane["ready"] == 1 and lane["eligible"] == 0
    progress.coverage_delta(OWNER, "intelligence_scheduled", now, lane)
    assert not progress.coverage_delta(OWNER, "intelligence_scheduled", now+step, lane)["ready_without_progress"]
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET cutoff=now()")
    due = progress.snapshot(OWNER)["intelligence"]["scheduled"]
    assert due["eligible"] == 1
    assert not progress.coverage_delta(OWNER, "intelligence_scheduled", now+2*step, due)["ready_without_progress"]
    assert progress.coverage_delta(OWNER, "intelligence_scheduled", now+3*step, due)["ready_without_progress"]


def test_subject_errors_expose_categories_only(database):
    setup_owner(database)
    for i, reason in enumerate(("unknown_subject_ref", "private text", "unknown_subject_ref")):
        part = source(database, f"subject-{i}", historical=False, kind="message", sent="2026-01-03T00:00:00+00:00")
        with database() as conn:
            conn.execute("""INSERT INTO intelligence_failures
                (user_email,source_id,part,review,knowledge_only,error_code,attempts,next_attempt_at,error_details)
                VALUES (%s,%s,0,true,false,'invalid_subject',1,now(),
                jsonb_build_object('details',jsonb_build_object('reason',%s::text)))""", (OWNER, part, reason))
    lane = progress.snapshot(OWNER)["intelligence"]["scheduled"]
    assert lane["review_errors"] == {"invalid_subject": 3}
    assert lane["review_subject_errors"] == {"unknown_subject_ref": 2, "unclassified": 1}
    assert "private text" not in str(lane)


def test_remaining_review_count_matches_run_cursor(database):
    setup_owner(database)
    first, second = [
        source(database, name, historical=False, kind="message", sent="2100-01-01T00:00:00+00:00")
        for name in ("first", "second")
    ]
    source(database, "history", kind="message")
    source(
        database,
        "other",
        owner=OTHER,
        historical=False,
        kind="message",
        sent="2100-01-01T00:00:00+00:00",
    )
    with database() as conn:
        cutoff = conn.execute(
            """INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,status,review_cursor)
            VALUES('cursor',%s,'cursor',now(),'running',%s) RETURNING cutoff""",
            (OWNER, first),
        ).fetchone()["cutoff"]
    batch = intelligence.next_batch(OWNER, cutoff, review=True, fresh_only=True, after_source=first)
    assert [r["source_id"] for r in batch] == [second]
    rows = progress.snapshot(OWNER)["intelligence"]["scheduled"]["review_backlog"]
    assert next(row for row in rows if row["slot"] == "cursor")["remaining"] == len(batch)
