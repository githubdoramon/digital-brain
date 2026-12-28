# ruff: noqa: F811
"""Durable isolation, rejection diagnostics and bounded existing-data recovery."""

from pathlib import Path

import pytest

import intelligence as store
import intelligence_jobs as scheduled
import intelligence_model as model
import knowledge_jobs
from learning_failures import rejection_details
from tests.test_intelligence import (  # noqa: F401
    FUTURE,
    OTHER,
    OWNER,
    database,
    ingest,
    setup_owner,
)
from tests.test_learning_batches import queue, states


@pytest.mark.parametrize("code", ["invalid_schema", "invalid_evidence", "invalid_contact_change"])
def test_scheduled_bad_source_isolated_without_pausing_healthy_sources(database, monkeypatch, code):
    setup_owner(database)
    for i in range(4):
        ingest(database, ident=str(i), body=f"Sample source {i}")
    bad = store.next_batch(OWNER, FUTURE)[1]["source_id"]
    calls = []

    def analyze(owner, batch, **kwargs):
        assert kwargs.get("durable_splits") is True
        calls.append([row["source_id"] for row in batch])
        if any(row["source_id"] == bad for row in batch):
            raise model.InvalidModelOutput(
                code, {"reason": "synthetic_rejection", "field": "evidence"}
            )
        return {}, []

    monkeypatch.setattr(model, "analyze", analyze)
    for _ in range(25):
        with database() as conn:
            conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
            conn.execute("UPDATE intelligence_failures SET next_attempt_at=NOW() WHERE attempts<3")
        scheduled.requeue_deferred(OWNER)
        run = scheduled.claim_run({OWNER})
        if run:
            scheduled._process_run(run)
    with database() as conn:
        failures = list(conn.execute("SELECT * FROM intelligence_failures"))
        assert len(failures) == 1
        failure = failures[0]
        assert failure["source_id"] == bad and failure["attempts"] == 3
        assert failure["batch_limit"] == 1 and failure["next_attempt_at"] is None
        assert failure["error_details"]["details"]["reason"] == "synthetic_rejection"
        assert failure["failed_at"] is not None
        assert conn.execute("SELECT count(*) AS n FROM intelligence_processed").fetchone()["n"] == 3
    assert any(len(call) > 1 for call in calls) and [bad] in calls


@pytest.mark.parametrize("code", ["invalid_schema", "invalid_contact_change", "invalid_subject"])
def test_knowledge_split_preserves_rejection_details(database, monkeypatch, code):
    ids = queue(database, 2)

    def reject(*args, **kwargs):
        raise model.InvalidModelOutput(code, {"reason": "synthetic_rejection"})

    monkeypatch.setattr(model, "analyze", reject)
    assert knowledge_jobs.process_once([OWNER])
    rows = states(database)
    assert all(row["attempts"] == 0 and row["batch_limit"] == 1 for row in rows.values())
    assert knowledge_jobs.process_once([OWNER])
    rows = states(database)
    failed = rows[ids[0]]
    assert failed["status"] == "failed" and failed["attempts"] == 1
    assert failed["error_details"]["details"]["reason"] == "synthetic_rejection"
    assert failed["failed_at"]


def test_provider_rejection_isolates_sources_and_records_only_safe_metadata(database, monkeypatch, caplog):
    import requests

    import llm_helpers
    from llm_policy import LLMRequestRejected

    queue(database, 2)
    response = requests.Response()
    response.status_code = 422
    response._content = b'{"error":"private-body"}'
    monkeypatch.setattr(llm_helpers.requests, "post", lambda *a, **k: response)
    with pytest.raises(LLMRequestRejected) as caught:
        llm_helpers.call_llm_json("Fixture", stream=True, response_format={"type": "json_object"})
    assert "stream_rejected status=422 reason=invalid_request" in caplog.text
    assert "private-body" not in caplog.text

    def reject(*args, **kwargs):
        raise caught.value

    monkeypatch.setattr(model, "analyze", reject)
    assert knowledge_jobs.process_once([OWNER])
    for row in states(database).values():
        assert row["attempts"] == 0 and row["batch_limit"] == 1
        assert row["error_details"]["http_status"] == 422
        assert "private-body" not in str(row["error_details"])


def test_failure_details_redact_credentials_and_bound_size(monkeypatch):
    monkeypatch.setenv("SYNTHETIC_TEST_KEY", "synthetic-secret-value")
    error = model.InvalidModelOutput(
        "invalid_schema", {"api_key": "private", "text": "synthetic-secret-value"}
    )
    details = rejection_details(error)
    assert details["details"] == {"api_key": "[redacted]", "text": "[redacted]"}
    error.details = {"text": "x" * 20000}
    details = rejection_details(error)
    assert details["truncated"] and len(details["preview"]) <= 11000
    error = model.InvalidModelOutput("invalid_subject", {"reason": "unknown_subject_ref", "text": "x" * 20000})
    details = rejection_details(error)
    assert details["truncated"] and details["details"] == {"reason": "unknown_subject_ref"}


def test_failure_export_is_read_only_owner_scoped_and_includes_details(database, monkeypatch):
    from scripts import inspect_learning_failures as inspector

    monkeypatch.setattr(inspector, "get_conn", database)
    ids = queue(database, 1)
    with database() as conn:
        conn.execute("""UPDATE knowledge_learning SET status='failed',attempts=3,
            error_code='invalid_schema',error_details='{"reason":"synthetic_rejection"}',failed_at=NOW()""")
    before = states(database)
    result = inspector.snapshot(OWNER)
    assert len(result["failures"]) == 1
    assert result["failures"][0]["source_id"] == ids[0]
    assert result["failures"][0]["error_details"]["reason"] == "synthetic_rejection"
    assert inspector.snapshot("someone-else@example.com")["failures"] == []
    assert states(database) == before


def test_recovery_migration_retries_only_paused_validation_work(database):
    ids = queue(database, 4)
    path = Path(__file__).parents[1] / "db_migrations/0093_learning_failure_isolation.sql"
    recovery = path.read_text().split("-- One-time recovery", 1)[1]
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_learning SET status='failed',attempts=3,error_code='invalid_schema'"
        )
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (ids[1],))
        conn.execute(
            "UPDATE knowledge_learning SET error_code='model_timeout' WHERE source_id=%s", (ids[2],)
        )
        conn.execute(
            "UPDATE knowledge_learning SET lease_until=NOW()+INTERVAL '1 hour' WHERE source_id=%s",
            (ids[3],),
        )
        # Execute the recovery statements against the post-migration schema.
        conn.execute("-- One-time recovery" + recovery)
    rows = states(database)
    assert rows[ids[0]]["status"] == "pending" and rows[ids[0]]["batch_limit"] == 1
    assert rows[ids[1]]["status"] == "done"
    assert rows[ids[2]]["status"] == "failed"
    assert rows[ids[3]]["status"] == "failed"


def test_scheduled_recovery_migration_wakes_covering_run_and_preserves_other_failures(database):
    setup_owner(database)
    for i in range(3):
        ingest(database, ident=str(i), body=f"Sample recovery source {i}")
    batch = store.next_batch(OWNER, FUTURE)
    path = Path(__file__).parents[1] / "db_migrations/0093_learning_failure_isolation.sql"
    recovery = "-- One-time recovery" + path.read_text().split("-- One-time recovery", 1)[1]
    with database() as conn:
        for row, code in zip(batch, ["invalid_schema", "invalid_evidence", "model_timeout"]):
            conn.execute(
                """INSERT INTO intelligence_failures
                (user_email,source_id,part,knowledge_only,attempts,error_code,next_attempt_at)
                VALUES (%s,%s,0,FALSE,3,%s,NULL)""",
                (OWNER, row["source_id"], code),
            )
        conn.execute("UPDATE intelligence_runs SET status='succeeded'")
        conn.execute(recovery)
        failures = list(conn.execute("SELECT * FROM intelligence_failures ORDER BY source_id"))
    assert all(
        row["attempts"] == 0 and row["batch_limit"] == 1 and row["next_attempt_at"]
        for row in failures[:2]
    )
    assert failures[2]["attempts"] == 3 and failures[2]["next_attempt_at"] is None
    scheduled.requeue_deferred(OWNER)
    assert scheduled.claim_run({OWNER}) is not None
    assert len(store.next_batch(OWNER, FUTURE)) == 1


def test_bounded_recovery_preserves_skips_leases_and_completed_history(database):
    setup_owner(database)
    ids = queue(database, 4)
    migration = Path(__file__).parents[1] / "db_migrations/0121_bounded_recovery.sql"
    with database() as conn:
        conn.execute("ALTER TABLE intelligence_processed ADD COLUMN skip_reason text")
        conn.execute("UPDATE knowledge_learning SET status='failed',attempts=3,error_code='invalid_request'")
        conn.execute("UPDATE knowledge_learning SET status='deferred' WHERE source_id=%s", (ids[1],))
        conn.execute("UPDATE knowledge_learning SET lease_until=now()+interval '1 hour' WHERE source_id=%s", (ids[2],))
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (ids[3],))
        conn.execute("""INSERT INTO intelligence_processed(user_email,source_id,part,skip_reason)
                        VALUES (%s,%s,0,'superseded'),(%s,%s,0,NULL)""", (OWNER, ids[1], OWNER, ids[2]))
        conn.execute("""INSERT INTO intelligence_failures
                     (user_email,source_id,part,review,knowledge_only,attempts,error_code,next_attempt_at)
                     SELECT %s,id,0,review,false,3,'invalid_evidence',NULL
                     FROM unnest(%s::bigint[]) id CROSS JOIN (VALUES (true),(false)) AS f(review)""", (OWNER, ids[:3]))
        conn.execute("INSERT INTO messaging_accounts(account_id,provider,user_email) VALUES ('w','whatsapp',%s)", (OWNER,))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_message_id,oldest_from_me,oldest_timestamp_ms,state,attempts,reason)
                     VALUES ('w','a','key',false,1000,'stalled',3,'empty_response'),
                            ('w','b','key',false,1000,'stalled',3,'source_unavailable'),
                            ('w','c','key',false,1000,'complete',1,'source_exhausted')""")
        conn.execute(migration.read_text().split("\n", 1)[1])
        assert [(r["source_id"], r["review"]) for r in conn.execute(
            """SELECT * FROM intelligence_failures WHERE attempts=2 AND batch_limit=1
               AND next_attempt_at<=now() ORDER BY source_id,review"""
        )] == [(ids[0], False), (ids[0], True), (ids[2], True)]
        assert [(r["state"], r["attempts"]) for r in conn.execute(
            "SELECT * FROM whatsapp_history_cursors ORDER BY external_chat_id"
        )] == [("ready", 1), ("stalled", 3), ("complete", 1)]
    rows = states(database)
    assert rows[ids[0]]["status"] == "pending" and rows[ids[0]]["attempts"] == 2
    assert [rows[i]["status"] for i in ids[1:]] == ["deferred", "failed", "done"]


def test_alias_and_evidence_recovery_only_reopens_eligible_stalls(database):
    setup_owner(database)
    ids = queue(database, 3)
    path = Path(__file__).parents[1] / "db_migrations/0122_history_and_recovery_turns.sql"
    with database() as conn:
        conn.execute("ALTER TABLE intelligence_processed ADD COLUMN skip_reason text")
        conn.execute("UPDATE knowledge_learning SET status='failed',attempts=3,error_code='invalid_evidence'")
        conn.execute("UPDATE knowledge_learning SET status='deferred' WHERE source_id=%s", (ids[1],))
        conn.execute("UPDATE knowledge_learning SET error_code='invalid_request' WHERE source_id=%s", (ids[2],))
        conn.execute("""INSERT INTO intelligence_failures
                      (user_email,source_id,part,review,knowledge_only,error_code,attempts,next_attempt_at)
                      SELECT %s,id,0,true,false,'invalid_evidence',3,NULL FROM unnest(%s::bigint[]) id""", (OWNER, ids[:2]))
        conn.execute("INSERT INTO intelligence_processed(user_email,source_id,skip_reason) VALUES (%s,%s,'superseded')",
                     (OWNER, ids[1]))
        conn.execute("INSERT INTO messaging_accounts(account_id,provider,user_email) VALUES ('w','whatsapp',%s)", (OWNER,))
        conn.execute("""INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted)
                      VALUES ('w','123@lid','15550000001@s.whatsapp.net',false),
                             ('w','456@lid','15550000002@s.whatsapp.net',true)""")
        conn.execute("""INSERT INTO whatsapp_history_cursors
                      (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,attempts,reason)
                      VALUES ('w','123@lid',1000,'abc',false,'stalled',3,'empty_response'),
                             ('w','15550000001@s.whatsapp.net',1000,'abc',false,'stalled',3,'source_unavailable'),
                             ('w','456@lid',1000,'abc',false,'stalled',3,'response_timeout')""")
        conn.execute(path.read_text().split(";", 2)[2])
        assert conn.execute("SELECT external_chat_id FROM whatsapp_history_cursors WHERE state='ready'").fetchall() == [
            {"external_chat_id": "123@lid"}]
        assert conn.execute("SELECT source_id FROM intelligence_failures WHERE next_attempt_at<=now()").fetchall() == [
            {"source_id": ids[0]}]
    rows = states(database)
    assert [rows[i]["status"] for i in ids] == ["pending", "deferred", "failed"]


def test_review_replay_groups_provider_failures_without_swallowing_singletons(database):
    setup_owner(database)
    for i in range(7):
        ingest(database, ident=str(i), body=f"Sample recovery source {i}")
    batch = store.next_batch(OWNER, FUTURE)
    migration = Path(__file__).parents[1] / "db_migrations/0123_review_and_alias_coverage.sql"
    with database() as conn:
        for i, row in enumerate(batch):
            conn.execute("""INSERT INTO intelligence_failures
                (user_email,source_id,part,review,knowledge_only,attempts,batch_limit,error_code,next_attempt_at)
                VALUES (%s,%s,0,true,false,2,1,%s,now())""",
                (OWNER, row["source_id"], "invalid_evidence" if i == 3 else "invalid_request"))
        conn.execute(migration.read_text().split(";", 1)[1])
    rows = store.next_batch(OWNER, FUTURE, review=True, retry_only=True)
    assert [r["source_id"] for r in rows] == [r["source_id"] for r in batch[:3]]
    rows = store.next_batch(OWNER, FUTURE, review=True, retry_only=True, after_source=rows[-1]["source_id"])
    assert [r["source_id"] for r in rows] == [batch[3]["source_id"]]


@pytest.mark.parametrize("review", [False, True])
def test_provider_backlog_groups_both_lanes_without_resetting_failures(database, review):
    setup_owner(database)
    for i in range(10):
        ingest(database, ident=str(i), body=f"Sample recovery source {i}")
    batch = store.next_batch(OWNER, FUTURE)
    migration = Path(__file__).parents[1] / "db_migrations/0124_learning_recovery.sql"
    with database() as conn:
        for i, row in enumerate(batch):
            conn.execute("""INSERT INTO intelligence_failures
                (user_email,source_id,part,review,knowledge_only,attempts,batch_limit,error_code,next_attempt_at)
                VALUES (%s,%s,0,%s,false,2,%s,%s,now())""",
                (OWNER, row["source_id"], review, 4 if review else 1,
                 "invalid_subject" if i == 9 else "output_exhausted"))
        conn.execute("UPDATE intelligence_failures" + migration.read_text().split("UPDATE intelligence_failures")[1])
        assert conn.execute("SELECT count(*) n FROM intelligence_failures WHERE attempts=2 AND batch_limit=8").fetchone()["n"] == 9
    rows = store.next_batch(OWNER, FUTURE, review=review, retry_only=True)
    assert [r["source_id"] for r in rows] == [r["source_id"] for r in batch[:8]]


def test_glimmer_recovery_is_scoped_and_repeatable(database):
    from datetime import datetime, timedelta, timezone

    from scripts.recover_learning_failures import recover

    setup_owner(database)
    setup_owner(database, OTHER)
    before = datetime.now(timezone.utc) - timedelta(minutes=5)
    with database() as conn, conn.cursor() as cur:
        cur.execute("""ALTER TABLE intelligence_processed ADD COLUMN IF NOT EXISTS skip_reason text;
            CREATE TABLE intelligence_source_parts(owner_email text,source_id bigint,part int,
                processed_at timestamptz,learnable bool,kind text,historical bool,observed_at timestamptz,sent_at text)""")
        for i in range(10):
            owner = OTHER if i == 8 else OWNER
            cur.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                VALUES ('message',%s,%s,%s,'{}') RETURNING source_id""",
                (str(i), owner, str(i)),
            )
            key = cur.fetchone()["source_id"]
            cur.execute(
                """INSERT INTO intelligence_source_parts VALUES
                (%s,%s,0,NULL,true,'message',false,'2026-04-02',NULL)""",
                (owner, key),
            )
            if i in (0, 1, 2, 6, 8):
                cur.execute(
                    """INSERT INTO intelligence_processed(user_email,source_id,skip_reason)
                    VALUES (%s,%s,%s)""",
                    (owner, key, "cancelled" if i == 6 else None),
                )
            cur.execute(
                """INSERT INTO intelligence_failures
                (user_email,source_id,part,review,knowledge_only,error_code,attempts,next_attempt_at,failed_at)
                VALUES (%s,%s,0,%s,%s,%s,3,CASE WHEN %s THEN now() END,
                    CASE WHEN %s THEN now() ELSE now()-interval '1 day' END)""",
                (
                    owner,
                    key,
                    i == 2,
                    i == 7,
                    "invalid_request" if i in (0, 5) else "output_exhausted",
                    i == 4,
                    i == 9,
                ),
            )
        expected = {
            "obsolete": 2,
            "retry_extraction": 1,
            "retry_review": 1,
            "already_scheduled": 1,
            "excluded": 2,
        }
        assert recover(cur, OWNER, before) == expected
        assert recover(cur, OWNER, before, apply=True) == expected
        assert recover(cur, OWNER, before, apply=True) == {"already_scheduled": 3, "excluded": 2}
        cur.execute(
            "SELECT count(*) AS n FROM intelligence_failures WHERE attempts=2 AND batch_limit=1"
        )
        assert cur.fetchone()["n"] == 2
        cur.execute("SELECT count(*) AS n FROM intelligence_failures")
        assert cur.fetchone()["n"] == 8
        cur.execute("SELECT count(*) AS n FROM intelligence_processed")
        assert cur.fetchone()["n"] == 5


def test_invalid_subject_isolates_one_historical_message(database, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_MAX_BATCH_PARTS", "48")
    monkeypatch.setattr(store, "_current", lambda *args, **kwargs: True)
    ids = queue(database, 17, kind="message")
    bad = ids[3]

    def analyze(owner, batch, **kwargs):
        if any(r["source_id"] == bad and not r["supporting"] for r in batch):
            raise model.InvalidModelOutput("invalid_subject", {"reason": "entity_binding_changed"})
        return {}, []

    monkeypatch.setattr(model, "analyze", analyze)
    assert knowledge_jobs.process_once([OWNER])
    assert all(r["attempts"] == 0 and r["batch_limit"] == 8 for r in states(database).values())
    for _ in range(34):
        if not knowledge_jobs.process_once([OWNER]):
            break
    rows = states(database)
    assert all(rows[i]["status"] == "done" for i in ids if i != bad)
    assert rows[bad]["attempts"] == 1 and rows[bad]["status"] == "failed"
    assert rows[bad]["error_details"]["source_refs"] == [f"{bad}:0"]
