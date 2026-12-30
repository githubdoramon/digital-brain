"""Production work review with anonymous direct exchanges and independent model doubles."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

import intelligence_work as work
import intelligence_work_roles as roles
from decision_adapter import DecisionResult, InvalidDecision

CASES = json.loads((Path(__file__).parent / "fixtures" / "work_roles.json").read_text())
NOW = datetime(2026, 2, 3, 12, tzinfo=timezone.utc)


def exchange(case):
    rows = []
    for i, message in enumerate(case["messages"], 1):
        rows.append(
            {
                "source_id": i,
                "ref": f"{i}:0",
                "entity_id": f"msg{i}",
                "part": 0,
                "kind": "message",
                "actionable": True,
                "text": message["text"],
                "payload": {
                    "sent_at": f"2026-02-03T10:0{i}:00+00:00",
                    "conversation_id": "direct",
                    "forwarded": False,
                    "outgoing": message["speaker"] == "owner",
                },
            }
        )
    candidate = {
        "statement": case["action"],
        "kind": "task",
        "assignee_kind": "user",
        "assignee_ref": None,
        "evidence": [{"source_id": r["source_id"], "part": 0, "quote": r["text"]} for r in rows],
    }
    return candidate, rows, {"direct_conversations": ["direct"]}


def review(candidate, rows, context):
    return work.review(candidate, rows, context, now=NOW, owner="reader@example.com")


def scripted(monkeypatch, rows, *, actor, score, primary, tie=None, check=True):
    calls = []
    citation = {"ref": rows[0]["ref"], "quote": rows[0]["text"][:1200]}

    class Client:
        def openchoice(self, state, questions, *, trust_env):
            assert not trust_env and questions == roles.QUESTIONS
            calls.append(("openchoice", json.loads(state)))
            if actor is None:
                raise InvalidDecision
            return DecisionResult({"actor": actor}, "openchoice", scores={"actor": score})

    def muse(prompt, *, response_format, sensitive_payload, **kwargs):
        assert sensitive_payload
        name = response_format["json_schema"]["name"]
        data = json.loads(prompt)
        calls.append((name, data))
        if name == "work_review":
            return {
                "decision": primary,
                "reason": "Evidence in the exchange.",
                "title": "Action",
                "date": None,
                "local_time": None,
                "evidence": [citation],
            }
        if name == "work_role_review":
            assert tie
            return {"actor": tie, "citation": citation}
        if name == "attendance_review":
            return {
                "confirmed_attendance": False,
                "open_owner_work": check,
                "title": "",
                "date": None,
                "local_time": None,
                "evidence": [],
            }
        assert name == "direct_owner_request"
        return {"asks_owner_to_do_this": check}

    monkeypatch.setattr(roles.decisions, "adapter", Client)
    monkeypatch.setattr(work, "call_llm_json", muse)
    return calls


@pytest.mark.parametrize(
    "score,primary,expected",
    [
        (0.8999, "owner_task", "ambiguous"),
        (0.90, "owner_task", "agreement"),
        (0.90, "irrelevant", "conflict"),
        (0.90, "uncertain", "ambiguous"),
    ],
)
def test_role_confidence_boundary(score, primary, expected):
    assert roles.route(roles.Vote("owner", score), primary) == expected


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["case"])
def test_direct_exchange_preserves_roles_and_evidence(monkeypatch, case):
    candidate, rows, ctx = exchange(case)
    owner = case["expected_owner"]
    calls = scripted(
        monkeypatch,
        rows,
        actor="owner" if owner else "other",
        score=0.99,
        primary="owner_task" if owner else "irrelevant",
    )
    outcome, decision = review(candidate, list(reversed(rows)), ctx)
    assert (outcome == "owner_task") == owner
    assert calls[0][0] == "openchoice"
    assert calls[0][1] == {
        "action": case["action"],
        "messages": [
            {
                "from": "account_owner" if m["speaker"] == "owner" else "other_participant",
                "to": "other_participant" if m["speaker"] == "owner" else "account_owner",
                "text": m["text"],
            }
            for m in case["messages"]
        ],
    }
    assert calls[1][0] == "work_review"
    assert decision["review_evidence"][0]["quote"] == rows[0]["text"]
    if case["case"] == "request_in":
        assert len(calls) == 2


@pytest.mark.parametrize(
    "actor,score,primary,tie,expected",
    [
        ("other", 0.99, "owner_task", "other", "uncertain"),
        ("owner", 0.99, "irrelevant", "owner", "owner_task"),
        ("owner", 0.88, "owner_task", "none", "uncertain"),
        ("owner", 0, "owner_task", "uncertain", "uncertain"),
        ("closed", 0.99, "uncertain", "closed", "uncertain"),
        ("owner", 0.99, "uncertain", "owner", "owner_task"),
    ],
)
def test_role_escalation_is_blind_and_cannot_close_work(
    monkeypatch, actor, score, primary, tie, expected
):
    candidate, rows, ctx = exchange(CASES[0])
    calls = scripted(monkeypatch, rows, actor=actor, score=score, primary=primary, tie=tie)
    assert review(candidate, rows, ctx)[0] == expected
    [payload] = [p for name, p in calls if name == "work_role_review"]
    assert set(payload) == {"action", "context"}
    assert payload["context"]["lookback"][0]["speaker_role"] == "other_participant"


@pytest.mark.parametrize(
    "skip", ["group", "mixed", "forwarded", "outage", "oversize", "missing_direction"]
)
def test_uncertain_transport_or_speaker_keeps_standard_checks(monkeypatch, skip):
    candidate, rows, ctx = exchange(CASES[0])
    if skip == "group":
        ctx.clear()
    if skip == "mixed":
        candidate["evidence"].append({**candidate["evidence"][0], "source_id": 2})
        rows.append(
            {
                **rows[0],
                "source_id": 2,
                "ref": "2:0",
                "payload": {**rows[0]["payload"], "conversation_id": "group"},
            }
        )
    if skip == "forwarded":
        rows[0]["payload"]["forwarded"] = True
    if skip == "oversize":
        rows[0]["text"] = "a" * 1501
    if skip == "missing_direction":
        rows[0]["payload"].pop("outgoing")
    calls = scripted(monkeypatch, rows, actor=None, score=0, primary="owner_task", check=False)
    assert review(candidate, rows, ctx)[0] != "owner_task"
    assert ("openchoice" in [n for n, _ in calls]) == (skip == "outage")
    assert any(n == "work_review" for n, _ in calls)


def test_linked_context_stays_with_muse(monkeypatch):
    candidate, rows, ctx = exchange(CASES[0])
    ctx["graph_sources"] = [
        {
            **rows[0],
            "source_id": 2,
            "ref": "2:0",
            "text": "Unrelated background",
            "payload": {**rows[0]["payload"], "conversation_id": "other"},
        }
    ]
    calls = scripted(monkeypatch, rows, actor="owner", score=0.99, primary="owner_task")
    assert review(candidate, rows, ctx)[0] == "owner_task"
    assert len(calls[0][1]["messages"]) == 1
    assert len(calls[1][1]["context"]["lookback"]) == 2
    assert calls[-1][0] == "direct_owner_request"


@pytest.fixture
def live_roles(monkeypatch):
    if not os.getenv("WORK_REPLAY_ROLES"):
        pytest.skip("opt-in private model regression")
    monkeypatch.setenv("LLM_BASE_URL", os.environ["WORK_REPLAY_BASE_URL"])
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", os.environ["WORK_REPLAY_MODEL"])
    monkeypatch.setenv("LLM_DIAGNOSTICS_ENABLED", "false")
    client = roles.decisions.adapter()
    assert client
    return client


@pytest.mark.parametrize("name", ["quotation", "pt_event"])
def test_combined_review_rejects_false_tasks(live_roles, name):
    case = next(c for c in CASES if c["case"] == name)
    assert review(*exchange(case))[0] != "owner_task"


def test_live_role_routing(live_roles):
    misses = []
    for case in CASES:
        vote = roles.classify(
            live_roles,
            case["action"],
            [(m["speaker"] == "owner", m["text"]) for m in case["messages"]],
        )
        assert vote is not None, case["case"]
        if (vote.actor == "owner") != case["expected_owner"]:
            misses.append(case["case"])
    print("work role misses", misses)
    # The role experiment missed these two. A different miss requires investigation.
    assert set(misses) <= {"quotation", "pt_event"}
