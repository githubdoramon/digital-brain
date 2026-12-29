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
