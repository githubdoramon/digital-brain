# ruff: noqa: F811
"""Private scoring from synthetic reviews, persisted decisions and mobile answers."""

import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import intelligence
import intelligence_work as work
import intelligence_work_feedback as feedback
import intelligence_work_roles as roles
from routes.proposals import create_proposals_router, get_current_user
from tests.test_intelligence import OTHER, OWNER, database, run  # noqa: F401
from tests.test_intelligence_conversation import request, task
from tests.test_work_roles import scripted


def propose(database, monkeypatch, score=0.923):
    batch = request(database)
    context = intelligence.context_for(OWNER, batch, work_graph=True)
    candidate = task(batch, context)
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "muse-glimmer-1.5")
    scripted(monkeypatch, batch, actor="owner", score=score, primary="owner_task", tie="owner")
    outcome, decision = work.review(
        candidate, batch, context, now=datetime.now(timezone.utc), owner=OWNER
    )
    assert outcome == "owner_task"
    intelligence.apply_batch(OWNER, run(database), batch, context, [decision])
    [p] = intelligence.list_proposals(OWNER)
    assert "_work_prediction" not in json.dumps(p, default=str)
    return p["proposal_id"], decision, batch, context


@pytest.mark.parametrize("reason", ["not_mine", "not_task", "already_done", None])
def test_dismissal_and_retry_preserve_first_answer(database, monkeypatch, reason):
    pid, decision, batch, ctx = propose(database, monkeypatch)
    intelligence.apply_batch(OWNER, run(database), batch, ctx, [decision])
    app = FastAPI()
    app.include_router(create_proposals_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    url = f"/mobile/proposals/{pid}/dismiss"
    with TestClient(app) as client:
        assert client.post(url, json={"reason": "anything"}).status_code == 422
        assert (
            client.post(url, **({"json": {"reason": reason}} if reason else {})).status_code == 200
        )
        assert client.post(url, json={"reason": "already_done"}).status_code == 200
    with database() as conn:
        [row] = conn.execute("SELECT * FROM intelligence_work_predictions").fetchall()
        assert row["score"] == 0.923 and row["threshold"] == 0.9 and row["skipped_addressee_check"]
        assert row["actor"] == "owner" and row["primary_decision"] == "owner_task"
        assert row["smart_model"] == "muse-glimmer"
        assert row["phase"] == "initial"
        [answer] = conn.execute("SELECT answer FROM intelligence_work_answers").fetchall()
        assert answer["answer"] == (reason or "dismissed")
        report = feedback.scorecard(conn.cursor(), OWNER)
        [group] = report["initial_suggestions"]
        assert group["score_bands"]["90_to_under_95"].get("labeled", 0) == int(bool(reason))
        assert group["totals"].get("both_wrong", 0) == int(bool(reason))
        if reason:
            assert group["skipped_addressee"]["choice_accuracy"] == 0
            assert group["at_or_above"]["0.90"]["mean_choice_score"] == 0.923
            assert group["comparisons"][0]["answer"] == reason
        else:
            assert not group["comparisons"]
        assert not group["at_or_above"]["0.95"]
        assert pid not in json.dumps(report) and OWNER not in json.dumps(report)


@pytest.mark.parametrize("change", [True, False])
def test_acceptance_grades_final_assignee_once(database, monkeypatch, change):
    pid, _, batch, _ = propose(database, monkeypatch, score=0.899)
    assert intelligence.resolve_proposal(OTHER, pid, accept=False) is None
    with database() as conn:
        cur = conn.cursor()
        assert not cur.execute("SELECT * FROM intelligence_work_answers").fetchall()
        trace = feedback.prediction(roles.Vote("other", 0.99), "owner_task", "conflict")
        trace.update(final_decision="uncertain", second_actor="other")
        feedback.record(cur, OWNER, pid, "followup", trace)
    assignee = {"kind": "identity", "ref": batch[0]["payload"]["identity_id"]} if change else None
    assert intelligence.resolve_proposal(OWNER, pid, accept=True, task_assignee=assignee)[
        "accepted"
    ]
    assert intelligence.resolve_proposal(OWNER, pid, accept=True)["accepted"]
    with database() as conn:
        report = feedback.scorecard(conn.cursor(), OWNER)
        assert len(report["review_volume"]) == 2
        [group] = report["initial_suggestions"]
        assert group["totals"]["labeled"] == 1
        assert group["totals"]["accepted_other" if change else "accepted_owner"] == 1
        assert group["totals"]["second_false_owner" if change else "second_correct"] == 1
        assert not group["at_or_above"]["0.90"]
        assert feedback.scorecard(conn.cursor(), OTHER)["initial_suggestions"] == []


def test_disagreement_preserves_raw_votes_and_abstention(monkeypatch, database):
    batch = request(database)
    ctx = intelligence.context_for(OWNER, batch, work_graph=True)
    candidate = task(batch, ctx)
    scripted(monkeypatch, batch, actor="owner", score=0.954, primary="irrelevant", tie="owner")
    outcome, decision = work.review(
        candidate, batch, ctx, now=datetime.now(timezone.utc), owner=OWNER
    )
    assert outcome == "owner_task"
    intelligence.apply_batch(OWNER, run(database), batch, ctx, [decision])
    [p] = intelligence.list_proposals(OWNER)
    pid = p["proposal_id"]
    with database() as conn:
        [row] = conn.execute("SELECT * FROM intelligence_work_predictions").fetchall()
        assert row["primary_decision"] == "irrelevant" and row["second_actor"] == "owner"
        assert row["route"] == "conflict" and row["final_decision"] == "owner_task"
        assert (
            "labeled"
            not in feedback.scorecard(conn.cursor(), OWNER)["initial_suggestions"][0]["totals"]
        )
    intelligence.resolve_proposal(OWNER, pid, accept=True)
    with database() as conn:
        [group] = feedback.scorecard(conn.cursor(), OWNER)["initial_suggestions"]
        assert group["totals"]["choice_wins"] == 1
        assert group["totals"]["primary_missed_owner"] == 1
        assert group["totals"]["second_correct"] == 1


def test_missing_score_and_expiry_are_not_negative_answers(database, monkeypatch):
    pid, _, _, _ = propose(database, monkeypatch, score=None)
    with database() as conn:
        conn.execute(
            "UPDATE intelligence_proposals SET status='expired' WHERE proposal_id=%s", (pid,)
        )
        report = feedback.scorecard(conn.cursor(), OWNER)
        [group] = report["initial_suggestions"]
        assert group["totals"]["expired"] == 1
        assert group["score_bands"] == {"unscored": {"reviews": 1}}
        assert not report["answers_in_window"]


def test_filtered_reviews_are_counted_without_an_answer(database, monkeypatch):
    batch = request(database)
    ctx = intelligence.context_for(OWNER, batch, work_graph=True)
    scripted(monkeypatch, batch, actor="other", score=0.99, primary="irrelevant")
    outcome, decision = work.review(
        task(batch, ctx), batch, ctx, now=datetime.now(timezone.utc), owner=OWNER
    )
    assert outcome == "irrelevant"
    ctx["filtered_work_predictions"] = [decision["_work_prediction"]]
    intelligence.apply_batch(OWNER, run(database), batch, ctx, [])
    with database() as conn:
        report = feedback.scorecard(conn.cursor(), OWNER)
        assert not report["initial_suggestions"]
        assert report["review_volume"][0]["phase"] == "filtered"
        assert report["review_volume"][0]["checks"] == 1


def test_threshold_boundaries_and_correct_owner_but_wrong_reason():
    base = {
        "answer": "already_done",
        "actor": "other",
        "route": "conflict",
        "primary_decision": "owner_task",
        "second_actor": "uncertain",
        "final_decision": "owner_task",
        "skipped_addressee_check": False,
    }
    report = feedback.summarize(
        [{**base, "score": s} for s in (0.799, 0.80, 0.85, 0.899, 0.90, 0.95)]
    )
    assert [g["labeled"] for g in report["at_or_above"].values()] == [5, 4, 2, 1]
    high = report["at_or_above"]["0.90"]
    assert high["choice_accuracy"] == 1 and high["choice_exact_accuracy"] == 0
    assert high["mean_choice_score"] == 0.925 and high["second_abstained"] == 2
    assert high["primary_false_owner"] == 2 and high["already_done"] == 2
