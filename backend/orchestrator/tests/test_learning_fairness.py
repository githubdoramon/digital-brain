# ruff: noqa: F811
"""Continuous new arrivals cannot starve eligible historical extraction."""

import intelligence
import intelligence_jobs
import intelligence_model
import knowledge_jobs
import learning_fairness
import learning_progress
from tests.test_intelligence import (  # noqa: F401
    FUTURE,
    OTHER,
    OWNER,
    database,
    ingest,
    setup_owner,
)
from tests.test_learning_progress import source


def queue(database, name, *, owner=OWNER, historical=False):
    ident = source(
        database,
        name,
        owner=owner,
        historical=historical,
        sent="2025-12-01T12:00:00+00:00" if historical else intelligence.utcnow().isoformat(),
    )
    with database() as conn:
        conn.execute(
            "INSERT INTO knowledge_learning(user_email,source_id,historical) VALUES(%s,%s,%s)",
            (owner, ident, historical),
        )
    return ident


def release(database, job):
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_learning SET status='done',lease_until=NULL WHERE user_email=%s AND source_id=%s",
            (job["user_email"], job["source_id"]),
        )


def test_knowledge_history_gets_every_third_turn_during_continuous_arrivals(database):
    knowledge_jobs.initialize_owner(OWNER)
    for i in range(3):
        queue(database, f"history-{i}", historical=True)
    lanes = []
    for i in range(9):
        queue(database, f"new-{i}")
        job = knowledge_jobs.claim([OWNER])
        lanes.append(job["historical"])
        release(database, job)
        if i == 1:
            # It is database state, not an in-process counter, that forces the next lane.
            with database() as conn:
                assert (
                    conn.execute(
                        "SELECT current_streak FROM knowledge_backfills WHERE user_email=%s",
                        (OWNER,),
                    ).fetchone()["current_streak"]
                    == 2
                )
    assert lanes == [False, False, True] * 3
    report = learning_progress.snapshot(OWNER)
    assert report["fairness"]["knowledge"]["last_history_claimed_at"] is not None
    assert report["fairness"]["max_current_turns"] == 2


def test_history_backoff_is_respected_then_eligible_history_is_immediate(database):
    knowledge_jobs.initialize_owner(OWNER)
    history = queue(database, "history", historical=True)
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_learning SET status='failed',attempts=1,next_attempt_at=NOW()+INTERVAL '5 minutes' WHERE source_id=%s",
            (history,),
        )
    for i in range(5):
        queue(database, f"new-{i}")
        job = knowledge_jobs.claim([OWNER])
        assert not job["historical"]
        release(database, job)
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_learning SET next_attempt_at=NOW() WHERE source_id=%s", (history,)
        )
    queue(database, "one-more-new")
    assert knowledge_jobs.claim([OWNER])["source_id"] == history


def test_knowledge_owners_take_turns_without_sharing_fairness_counters(database):
    for owner in (OWNER, OTHER):
        knowledge_jobs.initialize_owner(owner)
        for i in range(3):
            queue(database, f"{owner}-new-{i}", owner=owner)
        queue(database, f"{owner}-history", owner=owner, historical=True)
    claimed = []
    for _ in range(6):
        job = knowledge_jobs.claim([OWNER, OTHER])
        claimed.append((job["user_email"], job["historical"]))
        release(database, job)
    for owner in (OWNER, OTHER):
        assert [history for who, history in claimed if who == owner] == [False, False, True]


def test_intelligence_only_claims_scheduled_runs_after_history_handoff(database):
    setup_owner(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff) VALUES('current',%s,'current',%s)",
            (OWNER, FUTURE),
        )
    lanes = []
    for i in range(9):
        run = intelligence_jobs.claim_run([OWNER])
        lanes.append(run["knowledge_only"])
        intelligence_jobs.finish_run(run, more=True)
        with database() as conn:
            conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
            conn.execute(
                "INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff) VALUES(%s,%s,%s,%s)",
                (f"new-{i}", OWNER, f"new-{i}", FUTURE),
            )
    assert lanes == [False] * 9
    report = learning_progress.snapshot(OWNER)
    assert report["intelligence"]["history"]["retired"] is True


def test_intelligence_yields_after_one_model_batch(database, monkeypatch):
    setup_owner(database)
    for i in range(2):
        ingest(database, ident=str(i))
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET knowledge_only=FALSE,cutoff=%s", (FUTURE,))
    monkeypatch.setattr(intelligence, "BATCH_SIZE", 1)
    calls = []

    def analyze(*args, **kwargs):
        calls.append(1)
        return {}, []

    monkeypatch.setattr(intelligence_model, "analyze", analyze)
    assert intelligence_jobs.process_once([OWNER])
    assert len(calls) == learning_fairness.INTELLIGENCE_BATCHES_PER_TURN == 1
    with database() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM intelligence_processed").fetchone()["n"] == 1
        assert (
            conn.execute("SELECT status FROM intelligence_runs").fetchone()["status"] == "pending"
        )


def test_expired_historical_run_is_never_reclaimed_by_intelligence(database):
    setup_owner(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,knowledge_only,status,lease_token,lease_until) VALUES('legacy',%s,'legacy',%s,TRUE,'running','old',NOW()-INTERVAL '1 second')",
            (OWNER, FUTURE),
        )
    claimed = intelligence_jobs.claim_run([OWNER])
    assert not claimed["knowledge_only"]
    intelligence_jobs.finish_run(claimed)
    assert intelligence_jobs.claim_run([OWNER]) is None


def test_scheduled_fresh_batches_alternate_with_isolated_and_review_retries(database, monkeypatch):
    setup_owner(database)
    for i in range(52):
        ingest(database, ident=f"source-{i}")
    ids = [row["source_id"] for row in intelligence.next_batch(OWNER, FUTURE)]
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET cutoff=%s,reviewed=true", (FUTURE,))
        conn.execute("INSERT INTO intelligence_processed(user_email,source_id) VALUES (%s,%s)", (OWNER, ids[1]))
        conn.execute("""INSERT INTO intelligence_failures
                     (user_email,source_id,part,review,knowledge_only,error_code,next_attempt_at,batch_limit)
                     VALUES (%s,%s,0,false,false,'invalid_request',now(),1),
                            (%s,%s,0,true,false,'invalid_request',now(),1)""", (OWNER, ids[0], OWNER, ids[1]))
    calls = []

    def analyze(owner, batch, **kwargs):
        calls.append([row["source_id"] for row in batch])
        return {}, []

    monkeypatch.setattr(intelligence_model, "analyze", analyze)
    for _ in range(6):
        with database() as conn:
            conn.execute("UPDATE intelligence_runs SET next_attempt_at=now()")
        assert intelligence_jobs.process_once([OWNER])
    assert [len(call) for call in calls] == [12, 1, 12, 12, 1, 12]
    assert calls[1] == [ids[0]] and calls[4] == [ids[1]]
    assert len({key for call in calls for key in call}) == 50
    with database() as conn:
        assert not conn.execute("SELECT FROM intelligence_failures").fetchone()
        assert conn.execute("SELECT review_cursor FROM intelligence_runs").fetchone()["review_cursor"] == 0


def test_unused_fresh_turns_share_both_retry_queues(monkeypatch):
    def select(owner, cutoff, *, review, retry_only, **kwargs):
        return [{"review": review}] if retry_only else []

    monkeypatch.setattr(intelligence, "next_batch", select)
    run = {"user_email": OWNER, "cutoff": FUTURE, "knowledge_only": False, "reviewed": False}
    first, review, retry = intelligence_jobs._select_work({**run, "recovery_turn": 2})
    assert first and not review and not retry
    first, review, retry = intelligence_jobs._select_work({**run, "recovery_turn": 5})
    assert not first and review and retry


def test_completed_newer_review_only_skips_covered_window(database):
    from datetime import timedelta

    setup_owner(database)
    ingest(database, ident="earlier")
    ingest(database, ident="later")
    cutoff = intelligence.utcnow() + timedelta(minutes=1)
    with database() as conn:
        conn.execute("UPDATE intelligence_sources SET observed_at=%s WHERE source_id=(SELECT min(source_id) FROM intelligence_sources)",
                     (cutoff - timedelta(hours=36),))
        conn.execute("UPDATE intelligence_runs SET cutoff=%s,reviewed=true,status='pending' WHERE user_email=%s",
                     (cutoff + timedelta(days=1), OWNER))
    before = intelligence.next_batch(OWNER, cutoff, review=True)
    assert len(before) == 2
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET status='succeeded' WHERE user_email=%s", (OWNER,))
    assert intelligence.next_batch(OWNER, cutoff, review=True) == before[:1]
    assert len(intelligence.next_batch(OWNER, cutoff)) == 2


def test_regular_reviews_progress_while_both_retry_queues_stay_busy(monkeypatch):
    def select(owner, cutoff, *, review, retry_only, after_source, **kwargs):
        assert after_source == (42 if review and not retry_only else 0)
        return [{"review": review}] if review or retry_only else []

    monkeypatch.setattr(intelligence, "next_batch", select)
    run = {"user_email": OWNER, "cutoff": FUTURE, "knowledge_only": False,
           "reviewed": False, "review_cursor": 42}
    turns = [intelligence_jobs._select_work({**run, "recovery_turn": i}) for i in range(6)]
    assert [(bool(batch), bool(review), retry) for batch, review, retry in turns] == [
        (False, True, False), (True, False, False), (False, True, False),
        (False, True, False), (False, True, True), (False, True, False),
    ]


def test_exhausted_saved_wait_yields_without_failing_run(monkeypatch, caplog):
    jobs = intelligence_jobs
    run = {"user_email": OWNER, "cutoff": FUTURE, "knowledge_only": False,
           "reviewed": True, "run_id": "test"}
    finished = []

    def exhausted(owner):
        raise intelligence_model.LLMOutputExhaustedError("private fixture")

    monkeypatch.setattr(jobs.db, "GRAPH_TASK_SCHEMA", True)
    monkeypatch.setattr(jobs.intelligence_reanalysis, "review_next", lambda run: False)
    monkeypatch.setattr(jobs, "_select_work", lambda run: ([], [], False))
    monkeypatch.setattr(jobs.graph_saved_waits, "review_next", exhausted)
    monkeypatch.setattr(jobs, "finish_run", lambda run, **kwargs: finished.append(kwargs))
    assert jobs._process_run(run)
    assert finished == [{"more": True}]
    assert "saved_wait_postponed" in caplog.text
    assert "private fixture" not in caplog.text
