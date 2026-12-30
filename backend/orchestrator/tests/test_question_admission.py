# ruff: noqa: F811
"""Exercise admission through the same PostgreSQL receipts and app reads as review."""

import pytest

import db
import intelligence_model
import knowledge_jobs
import knowledge_question_admission as admission
import knowledge_review
import knowledge_waits
from tests.test_intelligence import OTHER, OWNER, database, deferred, setup_owner  # noqa: F401
from tests.test_knowledge_waits import chat

YES = {"support": "yes", "impact": "lasting", "person": "ambiguous", "ask": "yes"}


@pytest.fixture
def saved(database, monkeypatch):
    monkeypatch.setattr(db, "get_conn", database)
    setup_owner(database)
    with database() as conn:
        conn.execute(
            """INSERT INTO contacts(contact_id,display_name,owner_email)
            VALUES('two','Alex Grey',%s),('private','Alex Frost',%s),('third','Sam Reed',%s)""",
            (OWNER, OTHER, OWNER),
        )
        sid = chat(conn, "music", "Alex teaches the flute every week.")
        conn.execute("UPDATE knowledge_learning SET status='deferred' WHERE source_id=%s", (sid,))
        claim = deferred(f"{sid}:0")["deferred_claims"][0]
        claim.update(
            statement="Alex teaches the flute weekly.",
            candidate_refs=["contact:alex", "contact:two", "contact:third", "contact:private"],
        )
        job = {"user_email": OWNER, "source_id": sid, "part": 0}
        knowledge_waits.register(conn.cursor(), job, [claim], [claim["ref"]])
    return job


def snapshot(database):
    with database() as conn:
        return conn.execute("SELECT * FROM knowledge_waits").fetchone()


@pytest.mark.parametrize("usage", ["plain", "quoted", "conflicting", "uncertain", "legacy"])
def test_source_reference_independent_of_question_wording(saved, database, monkeypatch, usage):
    from psycopg.types.json import Jsonb

    trace = {"expression": "Alex", "usage": usage, "role": "named_person", "span_index": 0}
    with database() as conn:
        claim = conn.execute("SELECT claim FROM knowledge_waits").fetchone()["claim"]
        claim["missing"] = "Who is the instructor?"
        if usage != "legacy":
            claim.update(statement="The instructor teaches weekly.", candidate_refs=[])
        conn.execute("UPDATE knowledge_waits SET claim=%s,review_trace=%s",
                     (Jsonb(claim), None if usage == "legacy" else Jsonb(trace)))
    calls = []

    def vote(body, *args):
        calls.append(body["name"])
        return YES

    monkeypatch.setattr(admission.focus, "small_check", vote)
    assert admission.process(OWNER)
    if usage in ("plain", "legacy"):
        assert calls == ["alex", "alex"]
        assert snapshot(database)["question_refs"] == ["contact:alex", "contact:two"]
        question = knowledge_review.questions(OWNER)["question"]
        assert "alex" in question["missing"].lower()
        assert "instructor" not in question["missing"]
    else:
        assert not calls and not knowledge_review.questions(OWNER)["active"]


def test_disputed_reference_must_be_a_whole_name_in_the_same_span():
    trace = {"expression": "Alex", "usage": "plain", "role": "named_person", "span_index": 0}
    for text in ("Alexandra plays.", "Sam plays.", "x" * 999 + " Alex plays."):
        assert admission.grounded_name({"text": text}, trace) is None


def test_legacy_recovery_abstains_on_two_competing_sets(saved, database):
    with database() as conn:
        conn.execute("INSERT INTO contacts(contact_id,display_name,owner_email) VALUES('four','Sam Beck',%s)", (OWNER,))
        claim = conn.execute("SELECT claim FROM knowledge_waits").fetchone()["claim"]
        claim.update(statement="Alex and Sam teach.", missing="Who teaches?")
        claim["candidate_refs"].append("contact:four")
        plan = admission.prepare(conn.cursor(), OWNER, {
            "text": "Alex and Sam teach.", "kind": "chat", "payload": {}, "pending_claim": claim,
        }, [], "2026-01-01")
        assert not plan.request and not plan.refs


@pytest.mark.parametrize(
    "second,expected", [(YES, 1), ({**YES, "ask": "wait"}, 0), ({**YES, "impact": "routine"}, 0)]
)
def test_two_checks_required_and_only_matching_options_reach_app(
    saved, database, monkeypatch, second, expected
):
    calls = []

    def assess(body, system, fmt, **kw):
        assert "contact:" not in str(body) and "Alex Grey" not in str(body)
        calls.append(system)
        return second if len(calls) > 1 else YES

    monkeypatch.setattr(admission.focus, "small_check", assess)
    assert not knowledge_review.questions(OWNER)["active"]
    assert not admission.process(OTHER)
    assert admission.process(OWNER)
    assert not admission.process(OWNER)
    assert len(calls) == 2 and calls[0] != calls[1]
    result = knowledge_review.questions(OWNER)
    assert result["active"] == expected
    assert not result["archived"]
    if expected:
        assert {c["contact_id"] for c in result["question"]["contacts"]} == {"alex", "two"}
    assert snapshot(database)["answer_contact"] is None


def test_relevant_evidence_reopens_quiet_wait_and_unrelated_evidence_does_not(
    saved, database, monkeypatch
):
    monkeypatch.setattr(
        admission.focus, "small_check", lambda *a, **k: {**YES, "support": "partial"}
    )
    assert admission.process(OWNER)
    assert snapshot(database)["question_state"] == "quiet"
    with database() as conn:
        conn.execute("UPDATE knowledge_waits SET review_until=now()-interval '2 days'")
        support = chat(conn, "more", "Alex starts the weekly lesson on Saturday.")
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (support,))
        evidence = [{"source_id": support, "part": 0}]
        knowledge_waits.signal(conn.cursor(), OTHER, ["contact:alex"], evidence)
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:other"], evidence)
        assert not conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"]
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], evidence)
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    monkeypatch.setattr("knowledge_screen.assess", lambda *args: [])

    def review(owner, batch, **kw):
        assert any(r["source_id"] == support for r in batch)
        return {"wait_outcome": "waiting", "identity_basis": "missing_context"}, []

    monkeypatch.setattr(intelligence_model, "analyze", review)
    assert knowledge_jobs.process_once([OWNER])
    assert snapshot(database)["question_state"] == "pending"

    def confirm(body, *args, **kwargs):
        assert "Alex starts the weekly lesson on Saturday." in body["context"]
        return YES

    monkeypatch.setattr(admission.focus, "small_check", confirm)
    assert admission.process(OWNER)
    assert knowledge_review.questions(OWNER)["active"] == 1
    with database() as conn:
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], evidence)
        assert not conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"]


def test_late_vote_cannot_override_new_signal(saved, database, monkeypatch):
    def delayed(*args, **kwargs):
        with database() as conn:
            knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], [{"source_id": 500}])
        return YES

    monkeypatch.setattr(admission.focus, "small_check", delayed)
    assert admission.process(OWNER)
    row = snapshot(database)
    assert row["question_state"] == "pending" and row["wake"]
    assert not knowledge_review.questions(OWNER)["active"]


def test_routine_claim_retained_and_accepted_work_can_revisit(saved, database, monkeypatch):
    monkeypatch.setattr(
        admission.focus, "small_check", lambda *args, **kw: {**YES, "impact": "routine"}
    )
    assert admission.process(OWNER)
    assert snapshot(database)["question_state"] == "ignored"
    with database() as conn:
        knowledge_waits.accepted_work(conn.cursor(), OWNER, {}, [saved], task_id="lesson")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    assert snapshot(database)["wake"] == {"contact": "identity_review"}


def test_malformed_assessment_retries_without_stealing_learning_lease(saved, database, monkeypatch):
    monkeypatch.setattr(admission.focus, "small_check", lambda *args, **kw: {})
    assert admission.process(OWNER)
    assert not admission.process(OWNER)
    row = snapshot(database)
    assert row["admission_attempts"] == 1 and row["question_state"] == "pending"
    assert not knowledge_review.questions(OWNER)["active"]
    with database() as conn:
        assert (
            conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "deferred"
        )


def test_admission_preserves_recheck_and_surfaces_one_decision_per_name(
    saved, database, monkeypatch
):
    from types import SimpleNamespace

    with database() as conn:
        conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts)
            SELECT user_email,source_id,part,'sibling',claim || '{"statement":"Alex conducts a choir."}','{contact:alex,contact:two}'
            FROM knowledge_waits""")

    def approve(body, *args, **kwargs):
        return {**YES, "impact": "action"} if body["proposal"] == "Alex conducts a choir." else YES

    monkeypatch.setattr(admission.focus, "small_check", approve)
    assert admission.process(OWNER)
    assert admission.process(OWNER)
    assert not admission.process(OWNER)
    with database() as conn:
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge_waits WHERE recheck_identity"
            ).fetchone()["n"]
            == 1
        )
    page = knowledge_review.questions(OWNER)
    assert page["active"] == 1
    question = page["question"]
    assert question["key"] == "sibling"
    assert question["source_total"] == question["source_position"] == 1
    assert knowledge_review.decide(
        OWNER,
        SimpleNamespace(
            **{
                **question,
                "source_id": saved["source_id"],
                "action": "confirm",
                "contact_id": "alex",
                "display_name": "Alex Carter",
            }
        ),
    )
    with database() as conn:
        assert (
            conn.execute(
                "SELECT answer_contact FROM knowledge_waits WHERE claim_key<>'sibling'"
            ).fetchone()["answer_contact"]
            is None
        )


def test_newly_admitted_legacy_choice_requests_only_one_comparison(saved, database, monkeypatch):
    import knowledge_routing

    monkeypatch.setattr(db, "GRAPH_TASK_SCHEMA", "synthetic")
    monkeypatch.setattr(knowledge_routing, "configuration", lambda: {"decision_routing": True})
    with database() as conn, conn.cursor() as cur:
        cur.execute("UPDATE knowledge_waits SET question_reason='unclear_target'")
        for expected in (True, False):
            row = admission.reserve(cur, OWNER)
            assert admission.save(cur, row, "optional", ["contact:alex", "contact:two"], name="alex")
            cur.execute("SELECT recheck_identity FROM knowledge_waits")
            assert cur.fetchone()["recheck_identity"] is expected
            cur.execute("UPDATE knowledge_waits SET question_state='pending', recheck_identity=false, admission_after=now()")


def test_feedback_upgrade_only_reopens_eligible_visibility_checks(saved, database):
    from pathlib import Path

    migration = (Path(__file__).resolve().parents[1] / "db_migrations/0150_identity_feedback.sql").read_text()
    with database() as conn:
        conn.execute("ALTER TABLE knowledge_waits DROP COLUMN review_trace")
        conn.execute("ALTER TABLE knowledge_review_answers DROP COLUMN calibration")
        conn.execute("ALTER TABLE knowledge_backfills DROP COLUMN identity_feedback_started_at")
        conn.execute("UPDATE knowledge_waits SET question_state='quiet', question_reason='no_target'")
        conn.execute("""INSERT INTO knowledge_waits
            (user_email,source_id,part,claim_key,claim,contacts,question_state,question_reason,
             review_until,evidence_only,recheck_identity,answer_contact,wake)
            SELECT user_email,source_id,part,k,claim,
                CASE WHEN k='empty' THEN '{}'::text[] ELSE contacts END,
                CASE WHEN k='restored' THEN 'restored' ELSE 'quiet' END,
                CASE WHEN k='weak' THEN 'weak_evidence' ELSE 'unclear_target' END,
                CASE WHEN k='expired' THEN now()-interval '1 hour' ELSE review_until END,
                k='evidence', k='scheduled', CASE WHEN k='answered' THEN 'alex' END,
                CASE WHEN k='awake' THEN '{"contact":"identity_change"}'::jsonb END
            FROM knowledge_waits CROSS JOIN unnest(ARRAY['empty','restored','weak','expired',
              'evidence','scheduled','answered','awake','eligible']) k""")
        conn.execute(migration.split(";", 1)[1])
        due = conn.execute("SELECT question_reason FROM knowledge_waits WHERE question_state='pending'").fetchall()
        assert sorted(r["question_reason"] for r in due) == ["no_target", "unclear_target"]
        assert conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "deferred"


def test_new_contact_evidence_can_find_previously_empty_roster(saved, database, monkeypatch):
    with database() as conn:
        conn.execute(
            """UPDATE knowledge_waits SET contacts='{}',claim=claim||'{"candidate_refs":[]}'"""
        )
    monkeypatch.setattr(
        admission.focus, "small_check", lambda *a, **k: pytest.fail("no contact choice")
    )
    assert admission.process(OWNER)
    assert not knowledge_review.questions(OWNER)["active"]
    assert snapshot(database)["question_refs"] == ["contact:alex", "contact:two"]
    with database() as conn:
        support = chat(conn, "change", "Alex joined the orchestra.")
        evidence = [{"source_id": support}]
        knowledge_waits.accepted_work(
            conn.cursor(),
            OWNER,
            {"assignee_kind": "contact", "assignee_ref": "two"},
            evidence,
            task_id="lesson",
        )
    assert snapshot(database)["wake"] == {f"{support}:0": "contact_evidence"}


def test_admission_abstains_when_profile_changes_during_vote(saved, database, monkeypatch):
    def delayed(*args, **kwargs):
        with database() as conn:
            conn.execute("UPDATE contacts SET display_name='Sam Grey' WHERE contact_id='two'")
        return YES

    monkeypatch.setattr(admission.focus, "small_check", delayed)
    assert admission.process(OWNER)
    assert not knowledge_review.questions(OWNER)["active"]
    assert snapshot(database)["question_reason"] == "changed"


def test_exhausted_classification_retries_end_in_visible_diagnostics_only(
    saved, database, monkeypatch
):
    monkeypatch.setattr(admission.focus, "small_check", lambda *a, **kw: {})
    for _ in range(3):
        with database() as conn:
            conn.execute("UPDATE knowledge_waits SET admission_after=now()")
        assert admission.process(OWNER)
    assert snapshot(database)["question_state"] == "quiet"
    assert snapshot(database)["question_reason"] == "error"
    assert not knowledge_review.questions(OWNER)["active"]


def test_new_commitment_changes_relevance_without_identifying_anyone(saved, database, monkeypatch):
    with database() as conn:
        conn.execute(
            """INSERT INTO todos(todo_id,description,status,analysis_owner) VALUES('lesson','Book a lesson','pending',%s)""",
            (OWNER,),
        )
        knowledge_waits.accepted_work(conn.cursor(), OWNER, {}, [saved], task_id="lesson")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    monkeypatch.setattr(
        intelligence_model,
        "analyze",
        lambda *a, **kw: ({"wait_outcome": "waiting", "identity_basis": "missing_context"}, []),
    )
    assert knowledge_jobs.process_once([OWNER])

    def vote(body, *args, **kwargs):
        assert body["pending_task_cites_source"] is True
        assert "Book a lesson" not in str(body)
        return {**YES, "impact": "action"}

    monkeypatch.setattr(admission.focus, "small_check", vote)
    assert admission.process(OWNER)
    row = snapshot(database)
    assert row["question_state"] == "action" and row["answer_contact"] is None


@pytest.mark.parametrize(
    "links,expected",
    [
        ([], "evaluate"),
        (["private"], "evaluate"),
        (["alex"], "linked"),
        (["alex", "two"], "evaluate"),
    ],
)
def test_external_event_uses_only_visible_saved_links(saved, database, links, expected):
    import knowledge_naming

    with database() as conn:
        conn.execute("ALTER TABLE events ADD COLUMN external_id text, ADD COLUMN raw jsonb")
        conn.execute("""INSERT INTO events(id,title,start_date,external_id,raw)
            VALUES ('lesson','Weekly lesson',now(),'from-sync',
            '{"calendarProvider":"google","attendees":["Alex Carter"]}')""")
        for contact in links:
            conn.execute("INSERT INTO event_contacts VALUES('lesson',%s)", (contact,))
        row = {
            "kind": "event",
            "entity_id": "lesson",
            "text": "Alex teaches the flute every week.",
            "payload": {"sent_at": "2026-01-01"},
            "pending_claim": conn.execute("SELECT claim FROM knowledge_waits").fetchone()["claim"],
        }
        cur = conn.cursor()
        assert not knowledge_naming._personal_source(cur, row, OWNER)
        assert admission.prepare(cur, OWNER, row, [], "2026-01-01").reason == expected
        if expected == "linked":
            conn.execute("""INSERT INTO contacts(contact_id,display_name,owner_email)
                SELECT 'more-'||i,'Alex Example '||i,%s FROM generate_series(1,8) i""", (OWNER,))
            trace = {"expression": "Alex", "usage": "plain", "role": "named_person", "span_index": 0}
            plan = admission.prepare(cur, OWNER, row, [], "2026-01-01", trace=trace)
            assert plan.reason == "linked" and plan.refs == ("contact:alex",)
            assert not plan.request
            conn.execute("UPDATE events SET is_cancelled=true")
            assert not knowledge_naming.event_people(cur, OWNER, row)


def test_linked_imported_meeting_gets_one_background_review_without_an_answer(database, monkeypatch):
    monkeypatch.setattr(db, "get_conn", database)
    monkeypatch.setattr(admission.focus, "small_check", lambda *_: pytest.fail("No question needed"))
    setup_owner(database)
    with database() as conn:
        conn.execute("ALTER TABLE events ADD COLUMN external_id text")
        conn.execute("INSERT INTO contacts(contact_id,display_name) VALUES('two','Alex Grey')")
        conn.execute("""INSERT INTO events(id,title,summary,start_date,external_id)
            VALUES('lesson','Weekly lesson','Alex demonstrated a new flute technique.',now(),'sync')""")
        conn.execute("INSERT INTO event_contacts VALUES('lesson','alex')")
        sid = conn.execute("""UPDATE intelligence_sources SET owner_email=%s
            WHERE kind='event' AND entity_id='lesson' RETURNING source_id""", (OWNER,)).fetchone()["source_id"]
        conn.execute("""INSERT INTO knowledge_learning(user_email,source_id,status)
            VALUES(%s,%s,'deferred') ON CONFLICT (user_email,source_id,part)
            DO UPDATE SET status='deferred'""", (OWNER, sid))
        job = {"user_email": OWNER, "source_id": sid, "part": 0}
        claim = deferred(f"{sid}:0")["deferred_claims"][0]
        claim.update(statement="Alex demonstrated a new flute technique.",
                     candidate_refs=["contact:alex", "contact:two"])
        knowledge_waits.register(conn.cursor(), job, [claim], [claim["ref"]])
    assert admission.process(OWNER)
    row = snapshot(database)
    assert row["question_reason"] == "linked" and row["recheck_identity"]
    assert row["answer_contact"] is None
    assert not knowledge_review.questions(OWNER)["active"]
    with database() as conn:
        assert knowledge_waits.refill(conn.cursor(), OWNER) == 1
        assert knowledge_waits.refill(conn.cursor(), OWNER) == 0
    assert snapshot(database)["wake"] == {"contact": "identity_review"}
