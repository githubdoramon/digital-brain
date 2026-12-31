"""Real PostgreSQL contracts; model responses use anonymous deterministic fixtures."""

import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import intelligence as store
import intelligence_jobs as jobs
import intelligence_model as model
import messaging_archive as archive

OWNER = "reader@example.com"
OTHER = "other@example.com"
FUTURE = datetime(2100, 1, 1, tzinfo=timezone.utc)


def install_waits(conn):
    # This isolated schema has no graph roles. Exercise the same DDL and recovery.
    root = Path(__file__).resolve().parents[1] / "db_migrations"
    conn.execute((root / "0116_learning_context_indexes.sql").read_text().split(";", 1)[0].replace("brain.", ""))
    migration = (root / "0134_knowledge_waits.sql").read_text().split(";", 1)[1]
    conn.execute(migration[:migration.index("ALTER TABLE knowledge_waits ENABLE")] +
                 migration[migration.index("-- Index actual"):])
    conn.execute((root / "0142_knowledge_clarifications.sql").read_text().replace("brain.", ""))
    controls = (root / "0147_identity_controls.sql").read_text().split(";", 1)[1]
    conn.execute(controls[:controls.index("ALTER TABLE knowledge_review_answers ENABLE")])
    conn.execute(controls[controls.index("ALTER TABLE knowledge_waits ADD COLUMN evidence_only"):])
    conn.execute((root / "0148_question_admission.sql").read_text().split(";", 1)[1])
    conn.execute((root / "0150_identity_feedback.sql").read_text().split(";", 1)[1])
    conn.execute((root / "0151_confirmed_identity_review.sql").read_text().split(";")[1])
    conn.execute((root / "0152_confirmed_context.sql").read_text().split(";", 1)[1].split("-- Preserve")[0])


def deferred(ref, reason="ambiguous_person"):
    return {"deferred_claims": [{"ref": ref, "reason": reason, "candidate_refs": [],
                                 "statement": "Alex likes quiet keyboards.", "supporting_refs": [],
                                 "missing": "Which Alex?"}]}


@pytest.fixture
def database(monkeypatch, request):
    dsn = os.getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("MESSAGING_TEST_DSN must identify a disposable PostgreSQL instance")
    schema = "intelligence_test_" + uuid4().hex

    @contextmanager
    def connect():
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            yield conn

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        with connect() as conn:
            conn.execute("""
                CREATE TABLE conversation_threads(id TEXT PRIMARY KEY,user_email TEXT,title TEXT,updated_at TIMESTAMPTZ DEFAULT NOW());
                CREATE TABLE conversation_messages(message_id BIGSERIAL PRIMARY KEY,thread_id TEXT REFERENCES conversation_threads,
                    role TEXT,content TEXT,created_at TIMESTAMPTZ DEFAULT NOW(),metadata JSONB DEFAULT '{}');
                CREATE TABLE user_facts(fact_id TEXT PRIMARY KEY,user_email TEXT,content TEXT,category TEXT,
                    importance SMALLINT,fact_mode TEXT DEFAULT 'soft',rule_type TEXT,rule_scope TEXT[] DEFAULT '{}',
                    rule_payload JSONB DEFAULT '{}',source_thread_id TEXT,created_at TIMESTAMPTZ DEFAULT NOW(),updated_at TIMESTAMPTZ DEFAULT NOW());
                CREATE TABLE places(place_id TEXT PRIMARY KEY,name TEXT);
                CREATE TABLE contacts(contact_id TEXT PRIMARY KEY, display_name TEXT, phones TEXT[],
                    aliases TEXT[] DEFAULT '{}', birthday DATE, tags TEXT[] DEFAULT '{}', comments TEXT, emails TEXT[] DEFAULT '{}',
                    links TEXT[] DEFAULT '{}', external_id TEXT, comments_embed FLOAT8[]);
                CREATE TABLE contact_relationships(relationship_id TEXT PRIMARY KEY,
                    from_contact_id TEXT REFERENCES contacts ON DELETE CASCADE,to_contact_id TEXT REFERENCES contacts ON DELETE CASCADE,
                    relationship_type TEXT,reciprocal_type TEXT,created_at TIMESTAMPTZ DEFAULT NOW(),updated_at TIMESTAMPTZ DEFAULT NOW());
                CREATE TABLE events(id TEXT PRIMARY KEY, title TEXT, summary TEXT, start_date TIMESTAMPTZ,
                    is_cancelled BOOLEAN DEFAULT FALSE);
                CREATE TABLE documents(document_id TEXT PRIMARY KEY, title TEXT, description TEXT, content TEXT,
                    document_date TIMESTAMPTZ, created_at TIMESTAMPTZ DEFAULT NOW());
                CREATE TABLE todos(todo_id TEXT PRIMARY KEY, description TEXT, status TEXT DEFAULT 'pending',
                    due_date DATE, created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW());
                CREATE TABLE todo_contacts(todo_id TEXT REFERENCES todos, contact_id TEXT REFERENCES contacts,
                    PRIMARY KEY(todo_id, contact_id));
                CREATE TABLE document_contacts(document_id TEXT REFERENCES documents,contact_id TEXT REFERENCES contacts, role TEXT, source TEXT, confidence FLOAT8, PRIMARY KEY(document_id,contact_id));
                CREATE TABLE event_contacts(event_id TEXT REFERENCES events,contact_id TEXT REFERENCES contacts, PRIMARY KEY(event_id,contact_id));
                INSERT INTO contacts(contact_id, display_name) VALUES ('alex', 'Alex Carter');
            """)
            conn.execute(sql.SQL("ALTER TABLE contacts ADD COLUMN owner_email text NOT NULL DEFAULT {}")
                         .format(sql.Literal(OWNER)))
            root = Path(__file__).resolve().parents[1] / "db_migrations"
            for name in (
                "0073_messaging_archive.sql",
                "0074_telegram_archive.sql",
                "0075_whatsapp_history_requests.sql",
                "0125_history_reconciliation.sql",
                "0127_whatsapp_alternate_address.sql",
                "0129_whatsapp_history_probe.sql",
                "0137_whatsapp_backfill_pause.sql",
                "0076_scheduled_intelligence.sql",
                "0077_intelligence_failures.sql",
                "0078_messaging_source_links.sql",
                "0079_shared_knowledge.sql",
                "0080_learned_contact_changes.sql",
                "0081_learning_reliability.sql",
                "0082_intelligence_context_recovery.sql",
                "0083_learning_validation_recovery.sql",
                "0084_learning_progress.sql",
                "0085_learning_fairness_note_dedup.sql",
                "0086_learning_efficiency.sql",
                "0087_background_learning_recovery.sql",
                "0088_command_learning_ownership.sql",
                "0089_learning_scope.sql",
                "0090_learning_evidence_recovery.sql",
                "0092_messenger_identity_profiles.sql",
                "0093_learning_failure_isolation.sql",
                "0095_generated_document_provenance.sql",
                "0096_project_records.sql",
                "0097_project_context.sql",
                "0098_project_status.sql",
                "0099_work_review.sql",
            ):
                if name in {"0096_project_records.sql", "0097_project_context.sql", "0098_project_status.sql", "0099_work_review.sql"} and getattr(request, "param", None) == "pre_project_links":
                    continue
                if name == "0093_learning_failure_isolation.sql" and getattr(request, "param", None) in {
                    "pre_efficiency", "pre_fairness", "pre_context", "pre_reliability",
                }:
                    # Historical migration tests call current runtime helpers.
                    # Supply their diagnostic columns without applying recovery.
                    conn.execute((root / name).read_text().split("-- One-time recovery", 1)[0])
                    continue
                if (
                    name == "0088_command_learning_ownership.sql"
                    and getattr(request, "param", None) == "pre_command_ownership"
                ):
                    continue
                # Keep the independent messaging schema current, including 0092:
                # context_for checks identity conflicts even in learning-recovery tests.
                if name in {
                    "0086_learning_efficiency.sql",
                    "0087_background_learning_recovery.sql",
                    "0089_learning_scope.sql",
                    "0090_learning_evidence_recovery.sql",
                } and getattr(request, "param", None) in {
                    "pre_efficiency",
                    "pre_fairness",
                    "pre_context",
                    "pre_reliability",
                }:
                    continue
                if (
                    name == "0085_learning_fairness_note_dedup.sql"
                    and getattr(request, "param", None) == "pre_fairness"
                ):
                    continue
                if (
                    name == "0082_intelligence_context_recovery.sql"
                    and getattr(request, "param", None) == "pre_context"
                ):
                    continue
                if (
                    name == "0081_learning_reliability.sql"
                    and getattr(request, "param", None) == "pre_reliability"
                ):
                    continue
                if (
                    name == "0079_shared_knowledge.sql"
                    and getattr(request, "param", None) == "legacy"
                ):
                    conn.execute(
                        "INSERT INTO user_facts(fact_id,user_email,content,category,importance,source_thread_id) VALUES('uf_old',%s,'Prefers quiet keyboards','preference',7,'old-thread')",
                        (OWNER,),
                    )
                    conn.execute(
                        "INSERT INTO user_facts(fact_id,user_email,content,category,importance,fact_mode,rule_type) VALUES('rule_old',%s,'Interpret Alex as Alex Carter','general',8,'hard_rule','entity_alias')",
                        (OWNER,),
                    )
                conn.execute((root / name).read_text())
            conn.execute((root / "0122_history_and_recovery_turns.sql").read_text().split(";", 2)[1])
            conn.execute((root / "0106_messaging_media.sql").read_text())
            conn.execute((root / "0107_messaging_media_evidence.sql").read_text())
            conn.execute((root / "0153_work_context.sql").read_text().split(";", 1)[1].split("-- This preference")[0])
            conn.execute((root / "0154_work_feedback.sql").read_text().split(";", 1)[1].split("ALTER TABLE intelligence_work_predictions ENABLE")[0])
            # Supply lightweight targets for foreign keys in the shared feedback migration.
            conn.execute("""
                CREATE TABLE proposed_events(proposal_id text PRIMARY KEY,user_email text,status text,expires_at timestamptz);
                CREATE TABLE feedback_trial_fixture(trial_id uuid PRIMARY KEY);
                CREATE TABLE proactive_work(trial_id uuid,id uuid,PRIMARY KEY(trial_id,id));
                CREATE TABLE proactive_subjects(trial_id uuid,ref text,PRIMARY KEY(trial_id,ref));
                CREATE TABLE proactive_jobs(id bigint PRIMARY KEY);
            """)
            conn.execute((root / "0159_feedback.sql").read_text().split(";",1)[1].split("ALTER TABLE feedback_cases ENABLE")[0].replace("project_brief_trials","feedback_trial_fixture"))
            if getattr(request, "param", None) not in {"pre_fairness", "pre_command_ownership"}:
                install_waits(conn)
        import knowledge
        import knowledge_jobs
        import learning_progress

        for module in (store, jobs, archive, knowledge, knowledge_jobs, learning_progress):
            monkeypatch.setattr(module, "get_conn", connect)
        monkeypatch.setattr(knowledge, "vector_for", lambda text: None)
        jobs._STOP.clear()
        yield connect
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def setup_owner(database, owner=OWNER):
    store.initialize(owner)
    with database() as conn:
        conn.execute(
            "UPDATE intelligence_state SET started_at='2026-01-01' WHERE user_email=%s", (owner,)
        )
    # Production startup enqueues the latest scheduled slot; history is now owned
    # by knowledge_learning rather than an implicit intelligence backlog run.
    jobs.enqueue_due(owner, now=FUTURE)


def ingest(
    database,
    *,
    body="I sent the full quote to Alex today.",
    ident="1",
    owner=OWNER,
    sent="2026-01-03T12:00:00+00:00",
    outgoing=True,
    forwarded=False,
    kind="message",
):
    a = archive.set_connection(owner, True)
    archive.stage_records(
        a["account_id"],
        a["generation"],
        [
            {
                "kind": kind,
                "origin": "live",
                "chat": "15555550101@s.whatsapp.net",
                "sender": "15555550100@s.whatsapp.net"
                if outgoing
                else "15555550101@s.whatsapp.net",
                "self_jid": "15555550100@s.whatsapp.net",
                "id": ident,
                "sent_at": sent,
                "effective_at": sent,
                "outgoing": outgoing,
                "name": "Alex Carter",
                "title": "",
                "body": body,
                "attachments": [],
                "reply_id": None,
                "forwarded": forwarded,
            }
        ],
    )
    archive.drain_once()


def run(database, owner=OWNER):
    ident = uuid4().hex
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_runs(run_id, user_email, slot, cutoff, lease_token, lease_until)
            VALUES (%s,%s,%s,%s,'token', NOW() + INTERVAL '1 hour')""",
            (ident, owner, ident, FUTURE),
        )
    return {"run_id": ident, "user_email": owner, "lease_token": "token", "cutoff": FUTURE}


def finding(row, *, kind="knowledge", **kwargs):
    return dict(
        kind=kind,
        statement="Alex received the quote",
        subject_ref="self",
        predicate="quote_delivery",
        status="current",
        applicable_at=None,
        valid_from=None,
        valid_until=None,
        context="work",
        existing_id=None,
        assignee_kind="user",
        assignee_ref=None,
        project_id=None,
        due_date=None,
        reason="The sender confirmed delivery.",
        explicit_completion=kind == "complete",
        requested_status="pending",
        evidence=[{"ref": row["ref"], "quote": row["text"]}],
        **kwargs,
    )


def reviewed_task(finding):
    """Controller fixture representing an independently supported work decision."""
    return {**finding, "work_basis": "owner_task", "review_evidence": finding["evidence"]}


def context(batch):
    return {
        "people": [
            {
                "identity_id": r["payload"]["identity_id"],
                "contact_id": None,
                "is_self": True,
                "display_name": "Alex Carter",
            }
            for r in batch
            if r["kind"] == "message"
        ],
        "contacts": [],
        "knowledge": [],
        "tasks": [],
        "projects": [],
        "proposals": [],
    }


def test_calendar_slots_observe_local_daylight_saving():
    assert jobs.latest_slot(datetime(2026, 7, 1, 4, tzinfo=timezone.utc)).hour == 5
    assert jobs.latest_slot(datetime(2026, 1, 1, 4, tzinfo=timezone.utc)).hour == 19
    assert jobs.latest_slot(datetime(2026, 7, 1, 18, tzinfo=timezone.utc)).hour == 19
    assert jobs.latest_slot(datetime(2026, 1, 1, 19, tzinfo=timezone.utc)).hour == 19


def test_seeded_backlog_and_late_old_imports_cannot_produce_tasks(database):
    ingest(database)
    store.initialize(OWNER)
    batch = store.next_batch(OWNER, FUTURE, knowledge_only=True)
    assert batch and not any(r["actionable"] for r in batch)
    assert (
        store.validate_findings(
            {"findings": [finding(batch[0], kind="task")]}, batch, context(batch)
        )
        == []
    )
    setup_owner(database)
    ingest(database, ident="old", sent="2025-12-30T12:00:00+00:00")
    batch = store.next_batch(OWNER, FUTURE, knowledge_only=True)
    old = next(r for r in batch if "2025" in r["payload"]["sent_at"])
    assert not old["actionable"]


def test_cross_source_capture_chunk_receipts_and_owner_isolation(database):
    setup_owner(database)
    setup_owner(database, OTHER)
    ingest(database)
    ingest(database, owner=OTHER)
    with database() as conn:
        conn.execute(
            "INSERT INTO events VALUES ('event1','Sample decision','The quote was approved.','2026-01-03',FALSE)"
        )
        conn.execute(
            "INSERT INTO documents(document_id,title,content) VALUES ('doc1','Sample document',%s)",
            ("A" * 13000,),
        )
    batch = store.next_batch(OWNER, FUTURE)
    assert {r["kind"] for r in batch} == {"message", "event", "document"}
    assert all(r["owner_email"] in (None, OWNER) for r in batch)
    docs = [r for r in batch if r["kind"] == "document"]
    assert len(docs) == 3
    store.apply_batch(OWNER, run(database), batch, context(batch), [])
    assert store.next_batch(OWNER, FUTURE) == []
    assert store.next_batch(OTHER, FUTURE)


def test_source_revert_and_concurrent_late_commit_are_not_skipped(database):
    setup_owner(database)
    with database() as conn:
        conn.execute("INSERT INTO events VALUES ('event1','First','A decision','2026-01-03',FALSE)")
    first = store.next_batch(OWNER, FUTURE)
    store.apply_batch(OWNER, run(database), first, context(first), [])
    with database() as conn:
        conn.execute("UPDATE events SET title='Second' WHERE id='event1'")
        conn.execute("UPDATE events SET title='First' WHERE id='event1'")
    assert len(store.next_batch(OWNER, FUTURE)) == 2


def test_source_changes_during_inference_reject_effects_but_preserve_new_work(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    f = finding(batch[0])
    findings = store.validate_findings({"findings": [f]}, batch, context(batch))
    with database() as conn:
        conn.execute("UPDATE messaging_messages SET body='Correction: the quote is not sent.'")
    store.apply_batch(OWNER, run(database), batch, context(batch), findings)
    assert store.knowledge_for(OWNER) == []
    assert store.next_batch(OWNER, FUTURE)


def test_evidence_and_targets_must_exist_in_scoped_context(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    f = finding(batch[0])
    f["evidence"][0]["quote"] = "invented evidence"
    with pytest.raises(ValueError, match="invalid_evidence"):
        store.validate_findings({"findings": [f]}, batch, context(batch))
    f = finding(batch[0])
    f["subject_ref"] = "contact:not-confirmed"
    with pytest.raises(ValueError, match="invalid_subject"):
        store.validate_findings({"findings": [f]}, batch, context(batch))


def test_knowledge_revisions_manual_protection_and_identity_linking(database):
    setup_owner(database)
    ingest(database, outgoing=False)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    f = finding(batch[0])
    f["subject_ref"] = "identity:" + batch[0]["payload"]["identity_id"]
    findings = store.validate_findings({"findings": [f]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, findings)
    assert len(store.knowledge_for(OWNER)) == 1
    assert store.knowledge_for(OWNER, contact_id="alex") == []
    with database() as conn:
        conn.execute("UPDATE messaging_identities SET contact_id='alex'")
    assert len(store.knowledge_for(OWNER, contact_id="alex")) == 1
    with database() as conn:
        conn.execute("UPDATE intelligence_knowledge SET statement='Manual correction', manual=TRUE")
    store.apply_batch(OWNER, run(database), batch, ctx, findings)
    assert store.knowledge_for(OWNER)[0]["statement"] == "Manual correction"
    assert store.knowledge_for(OTHER) == []


def test_knowledge_revision_serializes_datetimes(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    f = finding(batch[0])
    fs = store.validate_findings({"findings": [f]}, batch, context(batch))
    store.apply_batch(OWNER, run(database), batch, context(batch), fs)
    fs[0]["statement"] = "The quote is delivered"
    store.apply_batch(OWNER, run(database), batch, context(batch), fs)
    with database() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM intelligence_knowledge_revisions").fetchone()[
                "n"
            ]
            == 1
        )


@pytest.mark.parametrize(
    "forwarded,outgoing,manual,fresh,verified,expected",
    [
        (False, True, False, True, True, "completed"),
        (True, True, False, True, True, "pending"),
        (False, False, False, True, True, "pending"),
        (False, True, True, True, True, "pending"),
        (False, True, False, False, True, "pending"),
        (False, True, False, True, False, "pending"),
    ],
)
def test_completion_requires_direct_actor_fresh_version_and_review(
    database, forwarded, outgoing, manual, fresh, verified, expected
):
    setup_owner(database)
    ingest(database, forwarded=forwarded, outgoing=outgoing)
    with database() as conn:
        conn.execute(
            """INSERT INTO todos(todo_id, description, created_at, intelligence_manual_at)
            VALUES ('task1','Send the quote to Alex','2026-01-02',%s)""",
            (store.utcnow() if manual else None,),
        )
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    assert ctx["tasks"]
    f = finding(batch[0], kind="complete")
    f["existing_id"] = "task1"
    fs = store.validate_findings({"findings": [f]}, batch, ctx)
    fs[0]["verified_completion"] = verified
    if not fresh:
        with database() as conn:
            conn.execute("UPDATE todos SET updated_at=NOW() + INTERVAL '1 second'")
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    with database() as conn:
        assert conn.execute("SELECT status FROM todos").fetchone()["status"] == expected
        assert conn.execute("SELECT count(*) AS n FROM intelligence_task_evidence").fetchone()[
            "n"
        ] == (1 if expected == "completed" else 0)


def test_whatsapp_mention_resolves_linked_identity_and_excludes_conflicts(database):
    import intelligence_context

    setup_owner(database)
    ingest(database, body='@900000000001 please check this', outgoing=False)
    with database() as conn:
        account = conn.execute('SELECT account_id FROM messaging_accounts WHERE user_email=%s', (OWNER,)).fetchone()['account_id']
        conn.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id,contact_id)
            VALUES ('mentioned',%s,'900000000001@lid','alex')""", (account,))
    batch = store.next_batch(OWNER, FUTURE)
    context = store.context_for(OWNER, batch)
    person = next(p for p in context['people'] if p['identity_id'] == 'mentioned')
    assert person['mention_tokens'] == ['@900000000001']
    projected = intelligence_context.compact_context(context, extraction=True, query=batch[0]['text'])
    assert any(p['identity_id'] == 'mentioned' for p in projected['people'])
    assert any(c['contact_id'] == 'alex' for c in projected['contacts'])
    with database() as conn:
        conn.execute("""INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted)
            VALUES (%s,'900000000001@lid','15550000001@s.whatsapp.net',TRUE)""", (account,))
    context = store.context_for(OWNER, batch)
    assert not any(p.get('mention_tokens') for p in context['people'])


def test_proposal_acceptance_dismissal_and_replay_are_atomic(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    f = finding(batch[0], kind="task")
    fs = [reviewed_task(item) for item in store.validate_findings({"findings": [f]}, batch, ctx)]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    assert store.resolve_proposal(OTHER, p["proposal_id"], accept=True) is None
    assert store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["accepted"]
    assert store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["accepted"]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert not store.list_proposals(OWNER)
    with database() as conn:
        assert conn.execute("SELECT count(*) AS n FROM todos").fetchone()["n"] == 1
        # A proposal created before prediction capture has no score to reconstruct.
        report = store.work_feedback.scorecard(conn.cursor(), OWNER)
        assert not report["initial_suggestions"]
        assert report["answers_in_window"] == [
            {"answer": "accepted_owner", "answers": 1, "without_initial_prediction": 1}
        ]


def test_stale_proposal_cannot_be_accepted(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0], kind="project")]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    with database() as conn:
        conn.execute("UPDATE messaging_messages SET body='This project was cancelled.'")
    assert (
        store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["reason"] == "source_changed"
    )


def test_leases_recover_and_serialize_runs_per_owner(database):
    setup_owner(database)
    claimed = jobs.claim_run({OWNER})
    assert claimed
    assert jobs.claim_run({OWNER}) is None
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET lease_until=NOW()-INTERVAL '1 second'")
    recovered = jobs.claim_run({OWNER})
    assert recovered["lease_token"] != claimed["lease_token"]
    with pytest.raises(ValueError, match="lease_expired"):
        store.apply_batch(OWNER, claimed, [], {}, [])


def test_blocked_admission_yields_before_model_work(database, monkeypatch):
    setup_owner(database)
    ingest(database)
    admission = jobs.llm_admission
    endpoint = "https://models.example.test/v1"
    monkeypatch.setattr(admission, "_STATES", {})
    monkeypatch.setenv("LLM_BASE_URL", endpoint)
    admission._state(endpoint).background = True

    def unexpected_model(*args, **kwargs):
        pytest.fail("A busy model lane must yield before preparing a request")

    monkeypatch.setattr(model, "analyze", unexpected_model)
    assert jobs.process_once({OWNER}) is True

    with database() as conn:
        run = conn.execute("SELECT status, lease_token, error_code FROM intelligence_runs").fetchone()
        assert dict(run) == {"status": "pending", "lease_token": None, "error_code": "background_busy"}
        assert conn.execute("SELECT COUNT(*) AS n FROM intelligence_processed").fetchone()["n"] == 0

def test_failed_inference_keeps_receipts_unadvanced_and_uses_safe_error(database, monkeypatch):
    setup_owner(database)
    ingest(database)
    # Make the backlog eligible for this controlled new source as well.
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET knowledge_only=FALSE, cutoff=%s", (FUTURE,))

    def fail(*a, **k):
        raise RuntimeError("private source text must not be persisted as an error")

    monkeypatch.setattr(model, "analyze", fail)
    assert jobs.process_once({OWNER})
    assert store.next_batch(OWNER, FUTURE)
    with database() as conn:
        row = conn.execute("SELECT status,error_code FROM intelligence_runs").fetchone()
        assert row == {"status": "failed", "error_code": "analysis_failed"}


def test_structured_model_reconciles_candidates_and_separately_reviews_completion(
    database, monkeypatch
):
    setup_owner(database)
    ingest(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO todos(todo_id,description,created_at) VALUES ('task1','Send quote to Alex','2026-01-02')"
        )
    batch = store.next_batch(OWNER, FUTURE)
    f = finding(batch[0], kind="complete")
    f["existing_id"] = "task1"
    replies = iter([{"findings": [f]}, {"findings": [f]}, {"completed": True}])
    monkeypatch.setattr(model, "call_llm_json", lambda *a, **k: next(replies))
    ctx, fs = model.analyze(OWNER, batch)
    assert fs[0]["verified_completion"] is True
    assert ctx["tasks"][0]["todo_id"] == "task1"


@pytest.mark.parametrize("defect", ["quote", "status", "null_status", "predicate"])
def test_model_repairs_rejected_facts_with_bounded_private_feedback(database, monkeypatch, defect):
    import copy
    import json

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    valid = finding(batch[0])
    bad = copy.deepcopy(valid)
    if defect == "quote":
        bad["evidence"][0]["quote"] = "I sent the complete quote to Alex today."
    elif defect == "predicate":
        bad["predicate"] = "café.delivery"
    else:
        bad["status"] = "open" if defect == "status" else None
    # Bad evidence must be repaired before the reconciliation request.
    replies = iter([{"findings": [bad]}, {"findings": [valid]}, {"findings": [valid]}])
    calls = []

    def ask(prompt, **kwargs):
        calls.append((json.loads(prompt), kwargs))
        return next(replies)

    monkeypatch.setattr(model, "call_llm_json", ask)
    ctx, fs = model.analyze(OWNER, batch)
    assert len(fs) == 1
    assert fs[0]["evidence"][0]["quote"] == batch[0]["text"]
    assert all(kwargs["sensitive_payload"] for _, kwargs in calls)
    assert calls[-1][0]["validation_feedback"]["code"] in {"invalid_schema", "invalid_evidence"}
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert len(store.knowledge_for(OWNER)) == 1


def test_invalid_model_output_stops_after_one_repair_without_leaking_validation_input(
    database, monkeypatch
):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    calls = []

    def ask(*args, **kwargs):
        calls.append(kwargs)
        return {"findings": [{"statement": "PRIVATE_INVALID_MODEL_TEXT"}]}

    monkeypatch.setattr(model, "call_llm_json", ask)
    with pytest.raises(model.InvalidModelOutput, match=r"^invalid_schema$") as error:
        model.analyze(OWNER, batch)
    assert len(calls) == 2
    assert "PRIVATE_INVALID_MODEL_TEXT" not in str(error.value)


def test_model_cites_controller_supplied_spans_without_transcribing_quotes(database, monkeypatch):
    import json

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    candidate = finding(batch[0])
    candidate["evidence"] = [{"ref": batch[0]["ref"], "span_index": 0, "quote": None}]

    def ask(prompt, **kwargs):
        sources = json.loads(prompt)["sources"]
        assert sources[0]["text_spans"] == [batch[0]["text"]]
        assert "text" not in sources[0]
        return {"findings": [candidate]}

    monkeypatch.setattr(model, "call_llm_json", ask)
    ctx, fs = model.analyze(OWNER, batch)
    assert fs[0]["evidence"][0]["quote"] == batch[0]["text"]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert len(store.knowledge_for(OWNER)) == 1


def test_subject_repair_receives_rejected_ref_and_commits_supported_result(database, monkeypatch):
    import json

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    valid = finding(batch[0])
    invalid = {**valid, "subject_ref": "contact:missing"}
    responses = iter(
        [
            {"findings": [invalid]},
            {"findings": [invalid]},
            {"findings": [valid]},
        ]
    )
    from unittest.mock import Mock

    lookup = Mock(wraps=store.context_for)
    monkeypatch.setattr(store, "context_for", lookup)
    calls = []

    def ask(prompt, **kwargs):
        calls.append(json.loads(prompt))
        return next(responses)

    monkeypatch.setattr(model, "call_llm_json", ask)
    ctx, fs = model.analyze(OWNER, batch, knowledge_only=True)
    assert lookup.call_count == 2
    assert len(calls) == 3
    assert calls[2]["candidates"] == calls[1]["candidates"]
    feedback = calls[2]["validation_feedback"]
    assert feedback["code"] == "invalid_subject"
    assert feedback["details"]["rejected_refs"] == ["contact:missing"]
    assert "self" in feedback["details"]["allowed_refs"]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert len(store.knowledge_for(OWNER)) == 1


@pytest.mark.parametrize("count, widths", [(7, [7]), (9, [5, 4]), (20, [7, 7, 6])])
def test_reconciliation_groups_candidates_with_only_their_cited_source_text(database, monkeypatch, count, widths):
    import json

    setup_owner(database)
    ingest(database, body="An anonymous source sentence. " * 160)
    batch = store.next_batch(OWNER, FUTURE)
    candidates = [
        {
            **finding(batch[0]),
            "predicate": f"observation_{index}",
            "evidence": [{"ref": batch[0]["ref"], "span_index": 0, "quote": None}],
        }
        for index in range(count)
    ]
    requests = []

    def ask(prompt, **kwargs):
        payload = json.loads(prompt)
        requests.append(payload)
        if "candidates" not in payload:
            assert not payload["context"]["knowledge"]
            assert not payload["context"]["tasks"]
            return {"findings": candidates}
        assert len(payload["candidates"]) <= store.MAX_FINDINGS
        assert payload["sources"][0]["text_spans"][1:] == [None] * (
            len(model.source_spans(batch[0]["text"])) - 1
        )
        return {"findings": payload["candidates"]}

    monkeypatch.setattr(model, "call_llm_json", ask)
    _, findings = model.analyze(OWNER, batch, knowledge_only=True)
    assert len(findings) == count
    assert [len(request["candidates"]) for request in requests[1:]] == widths


def test_rejected_batches_defer_without_receipts_then_pause_and_allow_other_sources(
    database, monkeypatch
):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET knowledge_only=FALSE, cutoff=%s", (FUTURE,))
    claimed = jobs.claim_run({OWNER})
    for attempt in range(1, 4):
        assert store.next_batch(OWNER, FUTURE)
        store.defer_batch(OWNER, claimed, batch, "invalid_evidence")
        assert store.next_batch(OWNER, FUTURE) == []
        with database() as conn:
            failed = conn.execute("SELECT * FROM intelligence_failures").fetchone()
            assert failed["attempts"] == attempt
            assert (failed["next_attempt_at"] is None) == (attempt == 3)
            assert not conn.execute("SELECT 1 FROM intelligence_processed").fetchone()
            if attempt < 3:
                conn.execute("UPDATE intelligence_failures SET next_attempt_at=NOW()")
    ingest(database, ident="healthy", body="I have moved to Lisbon permanently.")
    assert [r["payload"]["text"] for r in store.next_batch(OWNER, FUTURE)] == [
        "I have moved to Lisbon permanently."
    ]
    monkeypatch.setattr(model, "analyze", lambda *a, **k: ({}, []))
    jobs._process_run(claimed)
    # A committed batch yields; a later turn performs the final drain/review.
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
    jobs.process_once({OWNER})
    with database() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM intelligence_processed").fetchone()["n"] == 1
        assert (
            conn.execute("SELECT status FROM intelligence_runs").fetchone()["status"] == "succeeded"
        )
        conn.execute("UPDATE intelligence_failures SET next_attempt_at=NOW()")
    jobs.requeue_deferred(OWNER)
    recovered = jobs.claim_run({OWNER})
    assert recovered
    retry_batch = store.next_batch(OWNER, FUTURE)
    assert [r["ref"] for r in retry_batch] == [batch[0]["ref"]]
    store.apply_batch(OWNER, recovered, retry_batch, {}, [])
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM intelligence_failures").fetchone()


def test_worker_continues_past_invalid_batch_without_saving_it(database, monkeypatch, caplog):
    setup_owner(database)
    ingest(database)
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET knowledge_only=FALSE, cutoff=%s", (FUTURE,))
    calls = []

    def reject(*args, **kwargs):
        calls.append(1)
        raise model.InvalidModelOutput("invalid_evidence")

    monkeypatch.setattr(model, "analyze", reject)
    assert jobs.process_once({OWNER})
    assert len(calls) == 1
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
    assert jobs.process_once({OWNER})
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM intelligence_processed").fetchone()
        assert (
            conn.execute("SELECT attempts FROM intelligence_failures").fetchone()["attempts"] == 1
        )
        assert (
            conn.execute("SELECT status FROM intelligence_runs").fetchone()["status"] == "succeeded"
        )
    assert "reason=invalid_evidence" in caplog.text


@pytest.mark.parametrize("error_code", ["invalid_request", "database_wait"])
def test_rejected_batch_does_not_block_later_sources(database, monkeypatch, error_code):
    from llm_policy import LLMRequestRejected

    setup_owner(database)
    ingest(database)
    ingest(database, ident="healthy", body="The quote was received this morning.")
    monkeypatch.setattr(store, "BATCH_SIZE", 1)
    first = store.next_batch(OWNER, FUTURE)[0]["source_id"]
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET cutoff=%s,knowledge_only=FALSE", (FUTURE,))

    def analyze(owner, batch, **kwargs):
        if batch[0]["source_id"] == first:
            if error_code == "database_wait":
                raise psycopg.errors.QueryCanceled("synthetic read deadline")
            raise LLMRequestRejected("invalid_request")
        return {}, []

    monkeypatch.setattr(model, "analyze", analyze)
    assert jobs.process_once({OWNER})
    # Rejected and healthy batches get separate turns, leaving room for history.
    for _ in range(2):
        with database() as conn:
            conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
        assert jobs.process_once({OWNER})
    with database() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM intelligence_processed").fetchone()["n"] == 1
        failure = conn.execute("SELECT error_code,attempts FROM intelligence_failures").fetchone()
        assert failure == {"error_code": error_code, "attempts": int(error_code != "database_wait")}
        assert (
            conn.execute("SELECT status FROM intelligence_runs").fetchone()["status"] == "succeeded"
        )


def test_committed_progress_counts_actual_effects_and_redacts_content(database, caplog):
    import logging

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0])]}, batch, ctx)
    active = run(database)
    caplog.set_level(logging.INFO)
    caplog.clear()
    created = store.apply_batch(OWNER, active, batch, ctx, fs)
    assert created["facts_created"] == 1
    assert created["facts_updated"] == 0
    assert created["parts_processed"] == 1
    repeated = store.apply_batch(OWNER, active, batch, ctx, fs)
    assert repeated["facts_created"] == 0
    assert repeated["facts_updated"] == 1
    assert repeated["parts_processed"] == 0
    with database() as conn:
        conn.execute("UPDATE intelligence_knowledge SET manual=TRUE")
    protected = store.apply_batch(OWNER, active, batch, ctx, fs)
    assert protected["facts_protected"] == 1
    assert protected["facts_updated"] == 0
    assert "batch_committed" in caplog.text
    assert "facts_created=1" in caplog.text
    for private in (OWNER, fs[0]["statement"], batch[0]["text"], batch[0]["entity_id"]):
        assert private not in caplog.text


def test_rolled_back_effects_never_log_a_successful_commit(database, monkeypatch, caplog):
    import logging

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0])]}, batch, ctx)
    save = store._save_knowledge

    def abort(cur, owner, f):
        save(cur, owner, f)
        raise RuntimeError("simulated transaction failure")

    monkeypatch.setattr(store, "_save_knowledge", abort)
    caplog.set_level(logging.INFO)
    caplog.clear()
    with pytest.raises(RuntimeError, match="simulated transaction failure"):
        store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert "batch_committed" not in caplog.text
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM intelligence_knowledge").fetchone()
        assert not conn.execute("SELECT 1 FROM intelligence_processed").fetchone()


def test_progress_counts_parts_by_owner_mode_and_deferred_state(database, caplog):
    import logging

    setup_owner(database)
    setup_owner(database, OTHER)
    ingest(database, body="A" * 6000)
    ingest(database, ident="old", sent="2025-12-01T12:00:00+00:00")
    ingest(database, owner=OTHER, ident="private")
    batch = store.next_batch(OWNER, FUTURE)
    assert len(batch) == 2
    active = {**run(database), "knowledge_only": False}
    store.defer_batch(OWNER, active, batch[:1], "invalid_evidence")
    counts = store.progress(OWNER, FUTURE)
    assert counts["total_parts"] == 2
    assert counts["remaining_parts"] == 2
    assert counts["ready_parts"] == counts["retrying_parts"] == 1
    with database() as conn:
        conn.execute("UPDATE intelligence_failures SET attempts=3,next_attempt_at=NULL")
    store.apply_batch(OWNER, active, batch[1:], {}, [])
    counts = store.progress(OWNER, FUTURE)
    assert counts["processed_parts"] == counts["remaining_parts"] == counts["paused_parts"] == 1
    assert counts["ready_parts"] == counts["retrying_parts"] == 0
    assert store.progress(OWNER, FUTURE, knowledge_only=True)["total_parts"] == 1
    caplog.set_level(logging.INFO)
    caplog.clear()
    jobs.finish_run(active)
    assert "run_drained mode=scheduled" in caplog.text
    assert "remaining_parts=1" in caplog.text
    assert "paused_parts=1" in caplog.text
    assert OWNER not in caplog.text


def test_duplicate_proposals_are_not_counted_as_creations(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = [reviewed_task(f) for f in store.validate_findings({"findings": [finding(batch[0], kind="task")]}, batch, ctx)]
    active = run(database)
    assert store.apply_batch(OWNER, active, batch, ctx, fs)["proposals_created"] == 1
    duplicate = store.apply_batch(OWNER, active, batch, ctx, fs)
    assert duplicate["proposals_created"] == 0
    assert duplicate["findings_skipped"] == 1


def test_failed_history_waits_in_canonical_queue_and_retries_when_due(database, monkeypatch):
    import knowledge_jobs

    setup_owner(database)
    ingest(database, sent="2025-12-01T12:00:00+00:00")
    knowledge_jobs.initialize_owner(OWNER)
    monkeypatch.setattr(
        model,
        "analyze",
        lambda *a, **k: (_ for _ in ()).throw(model.InvalidModelOutput("invalid_evidence")),
    )
    assert knowledge_jobs.process_once([OWNER])
    assert not knowledge_jobs.process_once([OWNER])
    with database() as conn:
        assert (
            conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "failed"
        )
        conn.execute("UPDATE knowledge_learning SET next_attempt_at=NOW()")
    monkeypatch.setattr(model, "analyze", lambda *a, **k: ({}, []))
    assert knowledge_jobs.process_once([OWNER])
    assert not knowledge_jobs.process_once([OWNER])


def test_failure_status_and_explicit_retry_are_private_and_owner_scoped(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes import intelligence as routes
    from routes import knowledge as knowledge_routes

    setup_owner(database)
    setup_owner(database, OTHER)
    ingest(database)
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_failures
            (user_email,source_id,part,knowledge_only,attempts,error_code)
            SELECT %s,source_id,0,FALSE,3,'invalid_evidence' FROM intelligence_sources""",
            (OWNER,),
        )
    monkeypatch.setattr(routes, "get_conn", database)
    app = FastAPI()
    app.include_router(routes.create_intelligence_router())
    app.include_router(knowledge_routes.create_knowledge_router())
    app.dependency_overrides[routes.get_current_user] = lambda: {"email": OTHER}
    app.dependency_overrides[knowledge_routes.get_current_user] = lambda: {"email": OTHER}
    with TestClient(app) as client:
        assert client.get("/mobile/intelligence/status").json()["failures"] == {
            "paused": 0,
            "retrying": 0,
        }
        assert client.post("/mobile/intelligence/retry-failures").json() == {"retrying": 0}
        app.dependency_overrides[routes.get_current_user] = lambda: {"email": OWNER}
        app.dependency_overrides[knowledge_routes.get_current_user] = lambda: {"email": OWNER}
        status = client.get("/mobile/intelligence/status")
        assert status.headers["cache-control"] == "no-store"
        assert status.json()["failures"] == {"paused": 1, "retrying": 0}
        assert client.post("/mobile/intelligence/retry-failures").json() == {"retrying": 1}
        assert client.get("/mobile/intelligence/status").json()["failures"] == {
            "paused": 0,
            "retrying": 1,
        }
    with database() as conn:
        assert (
            conn.execute("SELECT attempts FROM intelligence_failures").fetchone()["attempts"] == 0
        )


def test_transactions_committed_out_of_sequence_still_get_processed(database):
    setup_owner(database)
    with database() as delayed:
        delayed.execute(
            "INSERT INTO events VALUES ('early','Early source','Earlier allocation','2026-01-03',FALSE)"
        )
        with database() as committed:
            committed.execute(
                "INSERT INTO events VALUES ('later','Later source','Committed first','2026-01-03',FALSE)"
            )
        batch = store.next_batch(OWNER, FUTURE)
        assert [r["entity_id"] for r in batch] == ["later"]
        store.apply_batch(OWNER, run(database), batch, context(batch), [])
    assert [r["entity_id"] for r in store.next_batch(OWNER, FUTURE)] == ["early"]


def test_slots_dedupe_and_scheduled_work_precedes_backlog(database):
    setup_owner(database)
    now = store.utcnow()
    assert jobs.enqueue_due(OWNER, now=now)
    assert not jobs.enqueue_due(OWNER, now=now)
    claimed = jobs.claim_run({OWNER})
    assert not claimed["knowledge_only"]


def test_broadcast_and_announcement_sources_never_reach_the_model(database, monkeypatch):
    setup_owner(database)
    ingest(database)
    with database() as conn:
        conn.execute("UPDATE messaging_conversations SET kind='channel'")
        conn.execute("UPDATE messaging_messages SET body='Channel broadcast update'")
    batch = store.next_batch(OWNER, FUTURE)
    excluded = [r for r in batch if r["payload"]["excluded"]]
    assert excluded
    monkeypatch.setattr(
        model, "call_llm_json", lambda *a, **k: pytest.fail("excluded source reached model")
    )
    ctx, fs = model.analyze(OWNER, batch)
    assert fs == []
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert not store.knowledge_for(OWNER)


def test_old_knowledge_cannot_replace_newer_current_facts(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    fs = store.validate_findings({"findings": [finding(batch[0])]}, batch, context(batch))
    store.apply_batch(OWNER, run(database), batch, context(batch), fs)
    ingest(
        database,
        ident="older",
        body="The earlier quote was still unfinished.",
        sent="2026-01-02T12:00:00+00:00",
    )
    old = store.next_batch(OWNER, FUTURE)
    f = finding(old[0])
    f["statement"] = "The quote is unfinished"
    fs = store.validate_findings({"findings": [f]}, old, context(old))
    store.apply_batch(OWNER, run(database), old, context(old), fs)
    assert store.knowledge_for(OWNER)[0]["statement"] == "Alex received the quote"


def test_uncertain_information_does_not_replace_a_settled_fact_and_expiry_is_visible(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    f = finding(batch[0])
    f["valid_until"] = "2026-01-04T00:00:00+00:00"
    fs = store.validate_findings({"findings": [f]}, batch, context(batch))
    store.apply_batch(OWNER, run(database), batch, context(batch), fs)
    assert store.knowledge_for(OWNER)[0]["status"] == "historical"
    f.update(status="uncertain", statement="Delivery may be delayed", valid_until=None)
    fs = store.validate_findings({"findings": [f]}, batch, context(batch))
    store.apply_batch(OWNER, run(database), batch, context(batch), fs)
    assert len(store.knowledge_for(OWNER)) == 2


def test_manual_task_changes_are_stamped_and_proposal_changes_require_current_version(database):
    setup_owner(database)
    ingest(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO todos(todo_id,description) VALUES ('task1','Send the quote to Alex')"
        )
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    f = finding(batch[0], kind="task_change")
    f.update(
        existing_id="task1",
        requested_status="cancelled",
        target_updated_at=ctx["tasks"][0]["updated_at"].isoformat(),
    )
    fs = store.validate_findings({"findings": [f]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    with database() as conn:
        conn.execute(
            "UPDATE todos SET description='A manually revised task', updated_at=NOW() WHERE todo_id='task1'"
        )
        assert (
            conn.execute("SELECT intelligence_manual_at FROM todos").fetchone()[
                "intelligence_manual_at"
            ]
            is not None
        )
    assert store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["reason"] == "task_changed"


def test_project_and_task_change_acceptance_apply_once(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0], kind="project")]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    accepted = store.resolve_proposal(OWNER, p["proposal_id"], accept=True)
    assert accepted["accepted"]
    with database() as conn:
        conn.execute(
            "INSERT INTO todos(todo_id,description) VALUES ('task1','Send the quote to Alex')"
        )
    ctx = store.context_for(OWNER, batch)
    f = finding(batch[0], kind="task_change")
    f.update(
        existing_id="task1",
        project_id=accepted["id"],
        requested_status="cancelled",
        target_updated_at=ctx["tasks"][0]["updated_at"].isoformat(),
    )
    fs = store.validate_findings({"findings": [f]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    proposal = store.list_proposals(OWNER)[0]
    assert store.resolve_proposal(OWNER, proposal["proposal_id"], accept=True)["accepted"]
    with database() as conn:
        assert conn.execute("SELECT status FROM todos").fetchone()["status"] == "cancelled"


def test_forwarded_flag_survives_wrappers_without_exposing_forwarding_authors():
    proto = pytest.importorskip("tryx.waproto.whatsapp_pb2")
    from messaging_normalization import Origin, normalize_message

    message = proto.Message()
    nested = message.ephemeralMessage.message.extendedTextMessage
    nested.text = "I sent the quote yesterday."
    nested.contextInfo.isForwarded = True
    normalized = normalize_message(
        proto=message,
        chat="15555550101@s.whatsapp.net",
        sender="15555550100@s.whatsapp.net",
        message_id="sample",
        sent_at=1767441600,
        outgoing=True,
        origin=Origin.LIVE,
    )
    assert normalized["forwarded"] is True
    assert "contextInfo" not in normalized


def test_context_budget_does_not_grow_with_accumulated_evidence():
    huge = {"statement": "sample fact", "evidence": [{"quote": "A" * 10000} for _ in range(1000)]}
    bounded = model._bounded_context({"knowledge": [huge] * 100})
    import json

    assert len(json.dumps(bounded)) < 9000


def test_source_inspection_and_corrections_are_owner_scoped_and_uncached(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes import intelligence as routes
    from routes import knowledge as knowledge_routes

    monkeypatch.setattr(routes, "get_conn", database)
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0])]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    knowledge_id = store.knowledge_for(OWNER)[0]["knowledge_id"]
    app = FastAPI()
    app.include_router(routes.create_intelligence_router())
    app.include_router(knowledge_routes.create_knowledge_router())
    # Auth configuration tests reload auth; override the callable captured by this router.
    app.dependency_overrides[routes.get_current_user] = lambda: {"email": OTHER}
    app.dependency_overrides[knowledge_routes.get_current_user] = lambda: {"email": OTHER}
    with TestClient(app) as client:
        assert (
            client.get(f"/mobile/intelligence/sources/{batch[0]['source_id']}").status_code == 404
        )
        assert (
            client.patch(
                f"/mobile/knowledge/{knowledge_id}",
                json={"statement": "A manual correction"},
            ).status_code
            == 404
        )
        app.dependency_overrides[routes.get_current_user] = lambda: {"email": OWNER}
        app.dependency_overrides[knowledge_routes.get_current_user] = lambda: {"email": OWNER}
        response = client.get(f"/mobile/intelligence/sources/{batch[0]['source_id']}")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["speaker"] == "You"
        assert response.json()["source_link"]["url"] == "https://wa.me/15555550101"
        assert (
            client.patch(
                f"/mobile/knowledge/{knowledge_id}",
                json={"statement": "A manual correction"},
            ).status_code
            == 200
        )
    assert store.knowledge_for(OWNER)[0]["manual"] is True


def test_task_detail_exposes_assignment_project_and_owner_checked_evidence(database, monkeypatch):
    import todos

    monkeypatch.setattr(todos, "get_conn", database)
    monkeypatch.setattr(todos, "_collect_todo_links", lambda *a: {})
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = [reviewed_task(f) for f in store.validate_findings({"findings": [finding(batch[0], kind="task")]}, batch, ctx)]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    proposal = store.list_proposals(OWNER)[0]
    result = store.resolve_proposal(OWNER, proposal["proposal_id"], accept=True)
    detail = todos.get_todo(result["id"], user_email=OWNER)
    assert detail["assignee_kind"] == "user"
    assert detail["analysis_evidence"][0]["action"] == "created"
    assert todos.get_todo(result["id"], user_email=OTHER)["analysis_evidence"] == []
    assert todos.normalize_todo_status("cancelled") == "cancelled"


def test_confirmed_completion_withdraws_a_pending_task_suggestion(database):
    setup_owner(database)
    now = store.utcnow()
    ingest(
        database,
        body="I will send Alex the full quote.",
        sent=(now - timedelta(minutes=1)).isoformat(),
    )
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = [reviewed_task(f) for f in store.validate_findings({"findings": [finding(batch[0], kind="task")]}, batch, ctx)]
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    ingest(database, ident="completion", sent=(now + timedelta(minutes=1)).isoformat())
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    f = finding(batch[0], kind="complete")
    f["existing_id"] = p["proposal_id"]
    fs = store.validate_findings({"findings": [f]}, batch, ctx)
    fs[0]["verified_completion"] = True
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert not store.list_proposals(OWNER)
    assert not store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["accepted"]


def test_late_history_extends_only_the_knowledge_queue(database):
    import knowledge_jobs

    setup_owner(database)
    knowledge_jobs.initialize_owner(OWNER)
    ingest(database, sent="2025-12-30T12:00:00+00:00", ident="historical")
    assert not store.next_batch(OWNER, FUTURE)
    knowledge_jobs.initialize_owner(OWNER)
    historical = knowledge_jobs.claim([OWNER])
    assert historical["historical"]
    ingest(database, ident="fresh")
    current = jobs.claim_run([OWNER])
    assert not current["knowledge_only"]
    batch = store.next_batch(OWNER, current["cutoff"])
    assert len(batch) == 1 and batch[0]["actionable"]
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM intelligence_runs WHERE knowledge_only").fetchone()


def test_self_knowledge_appears_only_on_the_confirmed_owner_contact(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = store.validate_findings({"findings": [finding(batch[0])]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, fs)
    assert not store.knowledge_for(OWNER, contact_id="alex")
    with database() as conn:
        conn.execute("UPDATE contacts SET emails=ARRAY[%s] WHERE contact_id='alex'", (OWNER,))
    assert len(store.knowledge_for(OWNER, contact_id="alex")) == 1


def test_first_observed_edit_without_original_cannot_generate_work(database):
    setup_owner(database)
    ingest(database, kind="edit")
    batch = store.next_batch(OWNER, FUTURE)
    assert batch and not batch[0]["actionable"]
    assert not store.validate_findings(
        {"findings": [finding(batch[0], kind="task")]}, batch, context(batch)
    )


def test_project_recovered_in_reconciliation_then_linked_on_acceptance(database, monkeypatch):
    setup_owner(database)
    ingest(
        database,
        body="We will assemble the lending shelves and arrange donations for the seed library.",
    )
    batch = store.next_batch(OWNER, FUTURE)
    task = {**finding(batch[0], kind="task"), "statement": "Assemble lending shelves"}
    project = {**finding(batch[0], kind="project"), "statement": "Seed library", "project_goal": "Open a lending library for seeds.", "project_status": "ongoing"}
    def review(_prompt, *, response_format, **kwargs):
        if response_format["json_schema"]["name"] == "attendance_review":
            return {"confirmed_attendance": False, "open_owner_work": True, "title": "", "date": None, "local_time": None, "evidence": []}
        return {
            "decision": "owner_task",
            "reason": "The sender committed to the work.",
            "title": task["statement"],
            "date": None,
            "local_time": None,
            "evidence": [{"ref": batch[0]["ref"], "quote": batch[0]["text"]}],
        }

    monkeypatch.setattr(model.intelligence_work, "call_llm_json", review)
    replies = iter([{"findings": [task]}, {"findings": [task, project]}])
    monkeypatch.setattr(model, "call_llm_json", lambda *a, **k: next(replies))
    ctx, findings = model.analyze(OWNER, batch)
    store.apply_batch(OWNER, run(database), batch, ctx, findings)
    suggestion = next(p for p in store.list_proposals(OWNER) if p["kind"] == "project")
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM intelligence_projects").fetchone()
    accepted = store.resolve_proposal(OWNER, suggestion["proposal_id"], accept=True)
    assert accepted["accepted"]
    linked = store.context_for(OWNER, batch, "unrelated vocabulary")["projects"]
    assert linked[0]["linked_refs"] == [batch[0]["ref"]]
    assert linked[0]["status"] == "ongoing"
    assert linked[0]["goal"] == project["project_goal"]
    assert [(p["project_id"], p["linked_source"]) for p in linked] == [(accepted["id"], True)]
    with database() as conn:
        assert conn.execute("SELECT kind,record_id FROM project_members").fetchall() == [
            {"kind": "conversation", "record_id": batch[0]["payload"]["conversation_id"]}
        ]
    assert store.validate_findings({"findings": [project]}, batch, ctx, knowledge_only=True) == []


def test_project_management_and_membership_through_mobile_routes(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import get_current_user
    from routes import projects as project_routes
    from routes.intelligence import create_intelligence_router

    monkeypatch.setattr(project_routes, "get_conn", database)
    app = FastAPI()
    app.include_router(create_intelligence_router())
    account = {"email": OWNER}
    app.dependency_overrides[get_current_user] = lambda: account
    client = TestClient(app)
    base = "/mobile/intelligence/projects"

    def create(title):
        response = client.post(base, json={"title": title, "goal": " Open to local gardeners "})
        assert response.status_code == 201
        return base + "/" + response.json()["project_id"]

    with database() as conn:
        conn.execute("INSERT INTO events(id,title,start_date) VALUES('event','Seed fair',NOW())")
        conn.execute("INSERT INTO documents(document_id,title) VALUES('doc','Seed catalog')")
        conn.execute("INSERT INTO todos(todo_id,description) VALUES('task','Order shelves')")
        conn.execute(
            "INSERT INTO conversation_threads(id,user_email,title) VALUES('mine',%s,'Supplies'),('theirs',%s,'Supplies')",
            (OWNER, OTHER),
        )
    ingest(database)
    ingest(database, owner=OTHER)
    with database() as conn:
        chats = {
            r["user_email"]: r["conversation_id"]
            for r in conn.execute(
                "SELECT a.user_email,c.conversation_id FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)"
            )
        }
    first, second = create("Seed library"), create("Spring fair")
    assert client.post(base, json={"title": " seed LIBRARY "}).status_code == 409

    for kind, record_id in [
        ("event", "event"),
        ("document", "doc"),
        ("thread", "mine"),
        ("conversation", chats[OWNER]),
        ("task", "task"),
    ]:
        params = {"kind": kind, "record_id": record_id}
        assert client.put(first + "/links", params=params).status_code == 200
        assert client.put(first + "/links", params=params).status_code == 200
        assert client.put(second + "/links", params=params).status_code == (
            409 if kind == "task" else 200
        )
    assert len(client.get(first + "/records").json()["records"]) == 5
    assert (
        client.get(
            first + "/records", params={"candidates": True, "kind": "thread", "q": "Supplies"}
        ).json()["records"]
        == []
    )
    for kind, record_id in [("conversation", chats[OTHER]), ("thread", "theirs")]:
        assert (
            client.put(first + "/links", params={"kind": kind, "record_id": record_id}).status_code
            == 404
        )
    assert client.delete(
        first + "/links", params={"kind": "event", "record_id": "event"}
    ).is_success
    assert (
        client.get(second + "/records", params={"kind": "event"}).json()["records"][0]["title"]
        == "Seed fair"
    )
    with database() as conn:
        conn.execute("DELETE FROM events WHERE id='event'")
    assert not client.get(second + "/records", params={"kind": "event"}).json()["records"]

    fields = {
        "title": "Library opening",
        "description": "Prepare for opening day",
        "archived": True,
        "version": 1,
    }
    assert client.get(first).json()["status"] == "planned"
    assert client.post(base, json={"title":"Mistyped","status":"complete"}).status_code == 422
    assert len(client.get(base, params={"q":"library"}).json()["projects"]) == 1
    assert client.get(first).json()["goal"] == "Open to local gardeners"
    fields["status"] = "done"
    assert client.put(first, json=fields).json()["goal"] == "Open to local gardeners"
    assert client.put(first, json=fields).status_code == 409
    assert (
        client.get(base, params={"archived": True}).json()["projects"][0]["title"]
        == fields["title"]
    )
    assert (
        client.delete(first + "/links", params={"kind": "task", "record_id": "task"}).status_code
        == 409
    )
    assert client.put(first, json={**fields, "archived": False, "goal": "Welcome school groups", "version": 2}).json()["goal"] == "Welcome school groups"
    assert client.get(first).json()["status"] == "done"
    older_client = {"title":"Library opening","description":"","archived":False,"version":3}
    assert client.put(first,json=older_client).json()["status"] == "done"
    assert client.put(first,json={**older_client,"status":"ongoing","version":4}).json()["status"] == "ongoing"
    assert client.delete(first + "/links", params={"kind": "task", "record_id": "task"}).is_success
    assert client.put(second + "/links", params={"kind": "task", "record_id": "task"}).is_success

    account["email"] = OTHER
    assert client.get(base).json()["projects"] == []
    assert client.get(first + "/records").status_code == 404
    assert client.put(first, json=fields).status_code == 404
    assert (
        client.delete(first + "/links", params={"kind": "document", "record_id": "doc"}).status_code
        == 404
    )


@pytest.mark.parametrize("database", ["pre_project_links"], indirect=True)
def test_project_upgrade_backfills_surviving_visible_citations(database):
    ingest(database)
    ingest(database, owner=OTHER)
    with database() as conn:
        conn.execute("INSERT INTO events(id,title,start_date) VALUES('fair','Seed fair',NOW())")
        conn.execute("INSERT INTO documents(document_id,title) VALUES('catalog','Seed catalog')")
        conn.execute("INSERT INTO documents(document_id,title) VALUES('gone','Discarded draft')")
        conn.execute("DELETE FROM documents WHERE document_id='gone'")
        conn.execute(
            """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
            SELECT 'original',%s,'Seed library','',jsonb_agg(jsonb_build_object('source_id',source_id))
            FROM intelligence_sources""",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO todos(todo_id,description,project_id) VALUES ('shelves','Order shelves','original')"
        )
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0096_project_records.sql"
        conn.execute(migration.read_text())
        conn.execute(migration.with_name("0097_project_context.sql").read_text())
        conn.execute(migration.with_name("0098_project_status.sql").read_text())
        assert conn.execute("SELECT status FROM intelligence_projects WHERE project_id='original'").fetchone()["status"] == "ongoing"
        own_chat = conn.execute(
            """SELECT conversation_id FROM messaging_conversations
            JOIN messaging_accounts USING(account_id) WHERE user_email=%s""",
            (OWNER,),
        ).fetchone()
        members = conn.execute(
            "SELECT kind,record_id FROM project_members WHERE project_id='original'"
        ).fetchall()
        assert {(r["kind"], r["record_id"]) for r in members} == {
            ("task", "shelves"),
            ("event", "fair"),
            ("document", "catalog"),
            ("conversation", own_chat["conversation_id"]),
        }


def test_project_suggestion_cannot_attach_sources_to_same_named_manual_project(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    candidate = {**finding(batch[0], kind="project"), "statement": "Seed library"}
    ctx = context(batch)
    validated = store.validate_findings({"findings": [candidate]}, batch, ctx)
    store.apply_batch(OWNER, run(database), batch, ctx, validated)
    proposal = store.list_proposals(OWNER)[0]
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
            VALUES ('manual',%s,'Seed Library','','[]')""",
            (OWNER,),
        )
    assert (
        store.resolve_proposal(OWNER, proposal["proposal_id"], accept=True)["reason"]
        == "project_exists"
    )
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM project_members").fetchone()


def test_goal_recognition_and_reviewed_membership(database, monkeypatch):
    import db
    from agent.state import AgentState
    from tools.handlers import projects as reads

    setup_owner(database)
    monkeypatch.setattr(reads, "get_conn", database)
    monkeypatch.setattr(db, "get_conn", database)
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_projects(project_id,user_email,title,goal,description,evidence)
            VALUES('lark',%s,'Lark','Open a seed library','','[]'),
                  ('other',%s,'Private','Open a seed library','','[]')""",
            (OWNER, OTHER),
        )
        conn.execute("""INSERT INTO documents(document_id,title,content,document_date)
            VALUES('doc','Opening checklist','Open a seed library for borrowers.',NOW())""")
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    assert [p["goal"] for p in ctx["projects"]] == ["Open a seed library"]
    source = batch[0]
    link = {**finding(source, kind="project_link"), "confidence": "high", "project_id": "lark"}
    validated = store.validate_findings({"findings": [link]}, batch, ctx, knowledge_only=False)
    assert store.validate_findings({"findings": [link]}, batch, ctx, knowledge_only=True) == []
    assert (
        store.validate_findings(
            {"findings": [{**link, "confidence": "medium"}]}, batch, ctx, knowledge_only=False
        )
        == []
    )
    assert validated[0]["record_kind"] == "document"
    store.apply_batch(OWNER, run(database), batch, ctx, validated)
    (suggestion,) = store.list_proposals(OWNER)
    assert reads.handle_get_project({"project_id": "lark"}, user_email=OWNER)["member_counts"] == {}
    assert store.resolve_proposal(OTHER, suggestion["proposal_id"], accept=True) is None
    assert store.resolve_proposal(OWNER, suggestion["proposal_id"], accept=True)["id"] == "lark"
    assert (
        store.resolve_proposal(OWNER, suggestion["proposal_id"], accept=True)["reason"]
        == "already_resolved"
    )
    assert (
        reads.handle_get_project({"project_id": "lark", "section": "document"}, user_email=OWNER)[
            "rows"
        ][0]["record_id"]
        == "doc"
    )

    ingest(database, body="This group coordinates all the seed library volunteers.")
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    link = {**finding(batch[0], kind="project_link"), "confidence": "high", "project_id": "lark"}
    valid = store.validate_findings({"findings": [link]}, batch, ctx, knowledge_only=False)
    assert valid[0]["record_kind"] == "conversation"
    store.apply_batch(OWNER, run(database), batch, ctx, valid)
    (suggestion,) = store.list_proposals(OWNER)
    ingest(database, ident="2", body="This seed library group coordinates the garden volunteers.")
    follow_up = store.next_batch(OWNER, FUTURE)
    ctx2 = store.context_for(OWNER, follow_up)
    another = {
        **finding(follow_up[0], kind="project_link"),
        "confidence": "high",
        "project_id": "lark",
    }
    valid2 = store.validate_findings({"findings": [another]}, follow_up, ctx2, knowledge_only=False)
    store.apply_batch(OWNER, run(database), follow_up, ctx2, valid2)
    assert [row["proposal_id"] for row in store.list_proposals(OWNER)] == [
        suggestion["proposal_id"]
    ]
    with database() as conn:
        conn.execute(
            "UPDATE intelligence_projects SET goal='Restore wetlands',version=version+1 WHERE project_id='lark'"
        )
    assert (
        store.resolve_proposal(OWNER, suggestion["proposal_id"], accept=True)["reason"]
        == "related_item_changed"
    )

    thread = AgentState(goal="What is still open?", current_thread_id="chat")
    with database() as conn:
        conn.execute(
            "INSERT INTO conversation_threads(id,user_email,title) VALUES('chat',%s,'Work')",
            (OWNER,),
        )
        conn.execute("INSERT INTO project_record_links(project_id,thread_id) VALUES('lark','chat')")
        conn.execute(
            "INSERT INTO project_record_links(project_id,conversation_id) VALUES('lark',%s)",
            (batch[0]["payload"]["conversation_id"],),
        )
        conn.execute(
            "INSERT INTO todos(todo_id,project_id,description,status) VALUES('todo','lark','Plant reeds','pending'),('old','lark','Buy tools','completed')"
        )
        conn.execute(
            """INSERT INTO intelligence_knowledge(knowledge_id,user_email,subject_ref,predicate,statement,category,status,evidence)
            VALUES('choice',%s,'project:lark','plant','Use native reeds','decision','current','[]')""",
            (OWNER,),
        )
    from tools.handlers.memory import handle_search_memories as search

    assert search({"query": "wetlands", "sources": ["project"]}, user_email=OWNER)["results"][0]["title"] == "Lark"
    assert (
        search({"current_thread_only": True}, thread, user_email=OWNER)["results"][0]["project_id"]
        == "lark"
    )
    assert not search({"current_thread_only": True}, thread, user_email=OTHER)["results"]
    assert not search({"current_thread_only": True}, user_email=OWNER)["results"]
    get = reads.handle_get_project
    assert get({"project_id": "lark"}, user_email=OTHER)["project"] is None
    assert [
        r["todo_id"]
        for r in get({"project_id": "lark", "section": "open_tasks"}, thread, user_email=OWNER)[
            "rows"
        ]
    ] == ["todo"]
    assert thread.information_candidates[0]["inspected"]
    assert [
        r["statement"]
        for r in get({"project_id": "lark", "section": "decisions"}, user_email=OWNER)["rows"]
    ] == ["Use native reeds"]
    hits = get(
        {"project_id": "lark", "section": "messages", "query": "coordinates all"},
        thread,
        user_email=OWNER,
    )["rows"]
    assert [(h["conversation_id"], h["message_id"]) for h in hits] == [
        (batch[0]["payload"]["conversation_id"], batch[0]["entity_id"])
    ]
    with database() as conn:
        conn.execute("UPDATE intelligence_projects SET status='cancelled', archived=true WHERE project_id='lark'")
    project_topic = {"query": "wetlands", "sources": ["project"]}
    assert not search({**project_topic, "archived": False}, user_email=OWNER)["results"]
    assert search(project_topic, user_email=OWNER)["results"][0]["archived"]
    from tools.handlers.graph import handle_query_graph

    counts = {"entity": "projects", "operation": "group_by", "group_by": "status"}
    assert handle_query_graph(counts, user_email=OWNER)["groups"] == [
        {"key": "cancelled", "count": 1}
    ]
    assert handle_query_graph({**counts, "_project_owner": OWNER}, user_email=OTHER)["groups"] == [
        {"key": "planned", "count": 1}
    ]
    assert (
        handle_query_graph(
            {"entity": "projects", "operation": "count", "status": "active"}, user_email=OWNER
        )["count"]
        == 0
    )


@pytest.mark.parametrize("closed_status", ["done", "cancelled"])
def test_closed_project_visible_to_learning_and_excluded_from_new_work(database, closed_status):
    setup_owner(database)
    ingest(database, body="The seed library needs a new cabinet.")
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence,status)
            VALUES('garden',%s,'Seed library','','[]','ongoing')""",
            (OWNER,),
        )
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    proposals = [
        {**finding(batch[0], kind=kind), "project_id": "garden", "confidence": "high"}
        for kind in ("task", "project_link")
    ]
    validated = store.validate_findings({"findings": proposals}, batch, ctx, knowledge_only=False)
    store.apply_batch(OWNER, run(database), batch, ctx, [reviewed_task(f) if f["kind"]=="task" else f for f in validated])
    pending = store.list_proposals(OWNER)
    assert {p["kind"] for p in pending} == {"task", "project_link"}
    with database() as conn:
        conn.execute(
            "UPDATE intelligence_projects SET status=%s,version=version+1 WHERE project_id='garden'",
            (closed_status,),
        )
    for proposal in pending:
        assert (
            store.resolve_proposal(OWNER, proposal["proposal_id"], accept=True)["reason"]
            == "related_item_changed"
        )
    ctx = store.context_for(OWNER, batch)
    assert ctx["projects"][0]["status"] == closed_status
    assert not store.validate_findings({"findings": proposals}, batch, ctx, knowledge_only=False)


def test_meeting_revisions_compare_occurrence_content_before_enqueue(database):
    """Upgrade an active archive and exercise the real source and dispatch triggers."""
    from project_brief_evidence import source_packet

    root = Path(__file__).resolve().parents[1] / "db_migrations"
    with database() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}', ADD COLUMN end_date timestamptz")
        for filename in ("0108_project_brief_trials.sql", "0109_project_brief_startup.sql"):
            cur.execute((root / filename).read_text().split("\n", 1)[1])
        cur.execute("""INSERT INTO events(id,title,summary,start_date,raw)
            VALUES('a','Agenda','Pilot onboarding','2026-04-04T10:00:00Z',
            '{"attendees":["A@example.test","b@example.test"]}')""")
        legacy = conn.execute("SELECT * FROM intelligence_sources WHERE kind='event'").fetchone()
        cur.execute((root / "0112_meeting_evidence_revisions.sql").read_text().split("\n", 1)[1])
        cur.execute("SET LOCAL TIME ZONE 'America/New_York'")
        cur.execute("""UPDATE events SET raw=raw || '{"calendarUpdatedAt":"v2",
            "attendees":[" B@example.test ","a@example.test","a@example.test"]}'::jsonb""")
        assert store._current(cur, legacy, OWNER)
        assert conn.execute("SELECT count(*) AS n FROM project_brief_source_queue").fetchone()["n"] == 1

        cur.execute("UPDATE events SET end_date=start_date + interval '30 minutes'")
        latest = conn.execute("SELECT * FROM intelligence_sources ORDER BY source_id DESC LIMIT 1").fetchone()
        assert store._current(cur, latest, OWNER) and not store._current(cur, legacy, OWNER)
        for edit in (
            "raw=raw || '{\"calendarLocation\":\"Studio\"}'::jsonb",
            "summary='Review the pilot agenda'",
            "start_date=start_date+interval '1 hour', end_date=end_date+interval '1 hour'",
            "is_cancelled=true", "is_cancelled=false",
            "raw=raw || '{\"attendees\":[\"b@example.test\"]}'::jsonb",
        ):
            cur.execute("UPDATE events SET " + edit)
        cur.execute("UPDATE events SET summary=summary || E'\\r\\n', raw=raw || '{\"sync\":1}'::jsonb")
        cur.execute("""INSERT INTO events(id,title,summary,start_date,raw,end_date)
            SELECT 'b',title,summary,start_date,raw,end_date FROM events WHERE id='a'""")
        rows = conn.execute("SELECT * FROM intelligence_sources ORDER BY source_id").fetchall()
        assert len(rows) == 9
        assert conn.execute("SELECT count(*) AS n FROM project_brief_source_queue").fetchone()["n"] == 9
        assert [r["payload"]["deleted"] for r in rows[5:7]] == [True, False]
        assert rows[-1]["entity_id"] != rows[-2]["entity_id"] and rows[-1]["payload"] == rows[-2]["payload"]
        passages = source_packet({**rows[-1], "node_id": 1})["passages"]
        assert "Location: Studio" in passages and "Attendees: b@example.test" in passages


def test_newest_cutoff_gets_two_turns_then_rotates_and_review_cannot_acknowledge(database):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    assert batch
    with database() as conn:
        conn.execute("""INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff)
            SELECT 'older',user_email,'older',cutoff-interval '1 day' FROM intelligence_runs""")
    for older in (False, False, True):
        run = jobs.claim_run({OWNER})
        assert (run["run_id"] == "older") == older
        store.apply_batch(OWNER, run, batch, {}, [], review=True)
        jobs.finish_run(run, more=True)
        with database() as conn:
            conn.execute("UPDATE intelligence_runs SET next_attempt_at=NOW()")
            assert not conn.execute("SELECT 1 FROM intelligence_processed").fetchone()


def test_knowledge_only_context_does_not_read_work_queues(database, monkeypatch):
    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    calls = []
    execute = store.learning_activity.execute

    def track(cur, operation, *args, **kwargs):
        calls.append(operation)
        return execute(cur, operation, *args, **kwargs)

    monkeypatch.setattr(store.learning_activity, "execute", track)
    context = store.context_for(OWNER, batch, knowledge_only=True)
    assert context["tasks"] == context["proposals"] == []
    assert "context_knowledge" in calls
    assert not {"context_tasks", "context_proposals", "context_proposal_sources"}.intersection(calls)
    store.context_for(OWNER, batch, work_graph=True)
    assert {"context_tasks", "context_proposals"}.issubset(calls)


def test_feedback_preserves_shown_task_and_retries_private_capture(database, monkeypatch):
    from fastapi import HTTPException

    import feedback_capture as capture
    import feedback_trace as trace
    from routes import feedback as api

    setup_owner(database)
    ingest(database)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = context(batch)
    fs = [reviewed_task(f) for f in store.validate_findings(
        {"findings": [finding(batch[0], kind="task")]}, batch, ctx)]
    payload = {"model": "test", "messages": [{"role": "user", "content": "sample"}]}
    response = {"choices": [{"message": {"content": "draft"}}]}
    with trace.operation("extract"):
        trace.headers({}, payload)
        trace.received(response)
        store.apply_batch(OWNER, run(database), batch, ctx, fs)
    p = store.list_proposals(OWNER)[0]
    user = {"email": OWNER}
    other = {"email": OTHER}
    monkeypatch.setattr(capture.db, "get_conn", database)
    monkeypatch.setattr(capture.db, "bind_graph_owner", lambda cur, owner: None)
    cmd = api.Submit(kind="proposal", target=p["proposal_id"], version=p["feedback_version"],
                     reason="duplicate", expected="Leave this alone.")
    for who, request in [(other, cmd), (user, cmd.model_copy(update={"version": "old"}))]:
        with pytest.raises(HTTPException) as exc:
            api.submit(request, who)
        assert exc.value.status_code == 409
    ident = api.submit(cmd, user)["id"]
    assert store.list_proposals(OWNER) == [p]
    with pytest.raises(HTTPException) as exc:
        store.resolve_proposal(OWNER, p["proposal_id"], accept=False, feedback_version="old")
    assert exc.value.status_code == 409
    assert api.detail(ident, user)["original"]["payload"]["statement"] == p["suggested_value"]
    with pytest.raises(HTTPException) as exc:
        api.detail(ident, other)
    assert exc.value.status_code == 404
    review = api.Review(revision=1, selected=True, position=1, expected=cmd.expected, verdict="bad")
    with pytest.raises(HTTPException) as exc:
        api.review(ident, review, user)
    assert exc.value.status_code == 422
    responses = iter([(None, "http_403"), ({"request": payload, "response": response, "gateway": {}}, None)])
    monkeypatch.setattr(capture, "retrieve", lambda ref: next(responses))
    assert capture.tick()
    assert api.detail(ident, user)["calls"][0]["state"] == "pending"
    with database() as conn:
        conn.execute("UPDATE feedback_calls SET due=now()")
    assert capture.tick()
    assert not capture.tick()
    assert api.review(ident, review, user)["revision"] == 2
    with pytest.raises(HTTPException) as exc:
        api.review(ident, review, user)
    assert exc.value.status_code == 409
    case = api.export_case(ident, user)
    assert case["scope"] == "model" and case["request"] == payload and case["response"] == response
    assert case["review"]["expected"] == cmd.expected
    assert not api.delete(ident, other)["deleted"]
    assert api.delete(ident, user)["deleted"]
    assert store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["accepted"]
    assert store.resolve_proposal(OWNER, p["proposal_id"], accept=True)["accepted"]
    with database() as conn:
        signal, = conn.execute("SELECT action,review FROM feedback_cases").fetchall()
        assert signal == {"action": "accepted", "review": None}
        assert conn.execute("SELECT count(*) n FROM feedback_calls").fetchone()["n"] == 1


def test_unlinked_miss_is_an_outcome_only(database, monkeypatch):
    from fastapi import HTTPException

    import db
    from routes import feedback as api

    user = {"email": OWNER}
    monkeypatch.setattr(db, "get_conn", database)
    monkeypatch.setattr(db, "bind_graph_owner", lambda cur, owner: None)
    ident = api.submit(api.Missed(kind="missed_event", expected="Offer an event"), user)["id"]
    assert api.inbox(None, "notes", "event", user)["items"][0]["id"] == ident
    assert not api.inbox(None, "all", "task", user)["items"]
    with pytest.raises(HTTPException):
        api.export_case(ident, user)
    api.review(ident, api.Review(revision=1, selected=True, expected="Offer an event"), user)
    sample = api.export_case(ident, user)
    assert sample["scope"] == "outcome" and "request" not in sample
