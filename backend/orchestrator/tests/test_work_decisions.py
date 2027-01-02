"""Offline checks for attribution, original proof, escalation and privacy."""

from unittest.mock import Mock

import pytest

import work_decisions as routing
import work_resolution as resolution
from decision_adapter import DecisionResult, InvalidDecision

EARLY = "2026-01-01T10:00:00Z"
LATE = "2026-01-02T10:00:00Z"
NOW = "2026-01-03T10:00:00Z"


@pytest.mark.parametrize(
    "stamp,anchors,expected",
    [
        (LATE, [EARLY], True),
        (EARLY, [LATE], False),
        (LATE, [EARLY, LATE], False),
        (LATE, [None, EARLY], False),
        ("2026-01-04T10:00:00Z", [EARLY], False),
        ("2026-01-01T12:00:00+02:00", [EARLY], False),
        ("bad", [EARLY], False),
        (LATE, [], False),
    ],
)
def test_resolution_requires_chronology(stamp, anchors, expected):
    assert resolution.later(stamp, anchors, now=NOW) == expected


def test_direct_reply_not_topic_overlap():
    q = {
        "body": "Does this work?",
        "forwarded": False,
        "sent_at": EARLY,
        "conversation_id": "first",
        "outgoing": True,
        "sender_identity_id": "a",
        "kind": "direct",
        "message_id": "question",
    }
    r = {
        "body": "Yes",
        "forwarded": False,
        "sent_at": LATE,
        "conversation_id": "different",
        "outgoing": False,
        "sender_identity_id": "b",
        "resolved_reply": None,
        "quoted": False,
    }
    assert not resolution.direct_reply(q, r)
    r["resolved_reply"] = "question"
    assert resolution.direct_reply(q, r)
    assert not resolution.direct_reply(q, {**r, "forwarded": True})
    assert not resolution.direct_reply(q, {**r, "outgoing": True})


@pytest.mark.parametrize("label", ["skip", "review", "uncertain"])
def test_intake_one_routing_question(monkeypatch, caplog, label):
    caplog.set_level("INFO")
    client = Mock()
    client.openchoice.return_value = DecisionResult(
        {"routing": label}, "openchoice", scores={"routing": 0.94999}
    )
    monkeypatch.setattr(routing, "adapter", lambda: client)
    result = routing.inspect("intake", {"evidence": "PRIVATE-EVIDENCE"})
    assert result["vote"] == label and result["confidence"] == 0.94999
    assert result["scores"] == {"routing": 0.94999}
    assert client.openchoice.call_args.kwargs == {"trust_env": False}
    questions = client.openchoice.call_args.args[1]
    assert list(questions) == ["routing"]
    assert set(questions["routing"]["criteria"]) == {"skip", "review", "uncertain"}
    assert "stage=vote" in caplog.text and "PRIVATE-EVIDENCE" not in caplog.text


def test_unavailable_invalid_and_oversize_never_suppress(monkeypatch, caplog):
    caplog.set_level("INFO")
    client = Mock()
    client.openchoice.side_effect = InvalidDecision("PRIVATE-ERROR")
    monkeypatch.setattr(routing, "adapter", lambda: client)
    assert routing.inspect("wait", {}, ("resolution",))["route_reason"] == "invalid"
    assert routing.inspect("wait", {"text": "x" * routing.MAX_BYTES})["route_reason"] == "oversize"
    assert client.openchoice.call_count == 1
    monkeypatch.setattr(routing, "adapter", lambda: None)
    assert routing.inspect("wait", {})["vote"] == "unresolved"
    assert "PRIVATE-ERROR" not in caplog.text


def test_feedback_signals_never_copy_content():
    sig = routing.signal(
        {
            "axes": {"owner": "private", "value": "none", "notes": "private"},
            "scores": {"value": "private"},
            "route_reason": "private",
            "reason": "private",
        }
    )
    assert sig == {"axes": {"value": "none"}, "scores": {}, "route_reason": "required"}


def test_cross_thread_requires_exact_parent_and_matching_actor(monkeypatch):
    request = {
        "source_id": 1,
        "kind": "message",
        "payload": {"sent_at": EARLY, "conversation_id": "first"},
    }
    proof = {
        "source_id": 2,
        "kind": "message",
        "payload": {
            "sent_at": LATE,
            "conversation_id": "second",
            "forwarded": False,
            "outgoing": True,
        },
    }
    finding = {
        "assignee_kind": "user",
        "work_basis": "resolved",
        "review_evidence": [{"source_id": 2}],
    }

    def check():
        return resolution.proposal_proof(None, "owner", finding, [request, proof], [request])

    monkeypatch.setattr(resolution, "reply_parent", lambda *_: {"source_id": 3})
    assert not check()
    monkeypatch.setattr(resolution, "reply_parent", lambda *_: {"source_id": 1})
    assert check() == finding["review_evidence"]
    proof["payload"]["outgoing"] = False
    assert not check()


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("timeout", "timeout"),
        ("connection", "transport_error"),
        ("status", "http_error"),
        ("json", "invalid_json"),
        ("answer", "invalid_answer"),
    ],
)
def test_decision_failure_category_without_content(monkeypatch, caplog, failure, reason):
    import httpx

    from decision_adapter import DecisionAdapter

    caplog.set_level("INFO")
    post = Mock()
    if failure in {"timeout", "connection"}:
        error = httpx.ReadTimeout if failure == "timeout" else httpx.ConnectError
        post.side_effect = error("PRIVATE-ERROR")
    else:
        post.return_value = httpx.Response(
            503 if failure == "status" else 200,
            request=httpx.Request("POST", "https://example.invalid/PRIVATE-PATH"),
            text="PRIVATE-ERROR" if failure == "json" else '{"answers":{"PRIVATE-ERROR":0}}',
        )
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(routing, "adapter", DecisionAdapter)
    vote = routing.inspect("intake", {"text": "PRIVATE-SOURCE"})
    assert vote["vote"] == "unresolved" and vote["route_reason"] == reason
    assert routing.signal(vote)["route_reason"] == reason
    assert f"reason={reason}" in caplog.text and "PRIVATE-" not in caplog.text
    if failure == "status":
        assert "http_status=503" in caplog.text


@pytest.mark.parametrize("param", ["model", "questions", "state", "PRIVATE-PARAM"])
def test_gateway_rejection_has_allowlisted_diagnostics(monkeypatch, caplog, param):
    import httpx

    from decision_adapter import DecisionAdapter

    caplog.set_level("INFO")
    response = httpx.Response(
        400, request=httpx.Request("POST", "https://example.invalid"),
        json={"error": {"code": "model_not_found", "param": param, "message": "PRIVATE-ERROR"}},
    )
    monkeypatch.setattr(httpx, "post", Mock(return_value=response))
    monkeypatch.setattr(routing, "adapter", DecisionAdapter)
    monkeypatch.setenv("DECISION_MODEL", "PRIVATE-ALIAS")
    vote = routing.inspect("intake", {"text": "PRIVATE-SOURCE"})
    assert vote["vote"] == "unresolved" and vote["route_reason"] == "http_error"
    assert "model_source=DECISION_MODEL" in caplog.text
    assert "reason=model_not_found" in caplog.text
    assert "provider_code=model_not_found" in caplog.text
    assert f"param={param if param != 'PRIVATE-PARAM' else None}" in caplog.text
    assert "PRIVATE-" not in caplog.text


def test_screening_routes_each_record_independently(monkeypatch):
    client = Mock()
    answers = {"0_routing": "skip", "1_routing": "review"}
    client.openchoice.return_value = DecisionResult(
        answers, "openchoice", scores=dict.fromkeys(answers, 0.99)
    )
    monkeypatch.setattr(routing, "adapter", lambda: client)
    a, b = routing.batch([{}, {"work": [{"title": "Prior work"}]}])
    assert client.openchoice.call_args.args[1].keys() == answers.keys()
    assert a["vote"] == "skip" and b["vote"] == "review"


@pytest.mark.parametrize("threshold", ["", "-1", "nan", "garbage", "1.1", "0"])
def test_bad_or_missing_threshold_stays_in_shadow(monkeypatch, threshold):
    monkeypatch.setenv("DECISION_MODEL_INTAKE_SKIP_THRESHOLD", threshold)
    answer = DecisionResult({"routing": "skip"}, "openchoice", scores={"routing": 1})
    vote = routing.intake_policy(routing._result(answer, "ok", routing.INTAKE))
    assert vote["route_reason"] == "shadow" and vote["intake_threshold"] is None


def test_replay_routing_log_counts_only_eligible_skips(caplog):
    from scripts.intake_report import report

    caplog.set_level("INFO")
    base = {
        "axes": {"routing": "skip", "PRIVATE": "PRIVATE"}, "scores": {"routing": 0.80},
        "intake_threshold": None, "route_reason": "shadow", "reason": "PRIVATE",
    }
    for outcome in ("irrelevant", "proposed", "resolution", "note", "followup", "PRIVATE"):
        routing.log_intake({**base, "routing_outcome": outcome}, "PRIVATE", False)
    routing.log_intake({**base, "routing_outcome": "proposed"}, "clock", True)
    routing.log_intake({**base, "intake_threshold": 0.7, "route": "decision"}, "clock", False)
    routing.log_intake({
        **base, "intake_threshold": 0.7, "route_reason": "quiet_audit",
        "routing_outcome": "note",
    }, "initial", True)
    routing.log_intake({"vote": "required"}, "manual", False)
    assert "PRIVATE" not in caplog.text
    data = report(caplog.text.splitlines())
    cuts = {r["threshold"]: r for r in data["shadow_thresholds"]}
    assert data["shadow_reviews"] == 7
    assert cuts[0.8]["would_skip"] == 6 and cuts[0.85]["would_skip"] == 0
    assert cuts[0.8]["potential_misses"] == 4 and cuts[0.8]["unverified"] == 1
    assert data["live_skips"] == 1 and data["live_audit_outcomes"] == {"note": 1}
