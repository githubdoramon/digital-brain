"""Private capture contracts. No live provider or personal records."""

import json
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError

import feedback_capture as capture
import feedback_trace as trace
import llm_helpers
from decision_adapter import DecisionAdapter
from routes import feedback as routes
from routes.feedback import Submit


def test_retries_and_resumed_operations_use_distinct_calls():
    with trace.operation("intake") as refs:
        payload = {"model": "test", "messages": [{"content": "private text"}]}
        h1 = trace.headers({"Authorization": "dummy"}, payload)
        h2 = trace.headers({}, payload)
        assert trace.calls() == refs
    assert trace.headers({}, payload) == {}
    assert not trace.calls()
    with trace.operation("writing", refs) as continued:
        h3 = trace.headers({}, payload)
        assert len(continued) == 3
    assert len(refs) == 2
    assert len({UUID(h["x-litellm-call-id"]) for h in (h1, h2, h3)}) == 3
    assert len({UUID(h["x-litellm-trace-id"]) for h in (h1, h2, h3)}) == 1
    assert "private text" not in str(continued) and "dummy" not in str(continued)


def test_decision_round_trip(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.invalid/v1/")
    monkeypatch.setenv("LITELLM_LOGS_API_KEY", "read-only")
    monkeypatch.setenv("LLM_API_KEY", "inference")
    payload = {
        "model": "small",
        "state": "á" * 60000,
        "questions": {"keep": {"type": "noul", "instructions": "Useful?"}},
    }
    response = {"answers": {"keep": {"type": "noul", "noul": 0.9}}}

    receipt = str(uuid4())

    def inference(url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer inference"
        assert UUID(kwargs["headers"]["x-litellm-call-id"])
        assert kwargs["json"] == payload
        return httpx.Response(
            200,
            json=response,
            headers={"x-litellm-call-id": receipt},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", inference)
    client = DecisionAdapter(
        endpoint="https://gateway.invalid/systemone", model="small", api_key="inference"
    )
    with trace.operation("screen") as refs:
        assert client.openchoice(payload["state"], payload["questions"]).answers == {"keep": True}
    ref = refs[0]
    assert ref["call"] == receipt and ref["requested_call"] != receipt
    data = {
        "session_id": ref["trace"],
        "litellm_call_id": ref["call"],
        "proxy_server_request": json.dumps(
            {"headers": {"Authorization": "private"}, "body": payload}
        ),
        "response": {**response, "hidden_params": "private"},
        "user": "private",
    }

    def fetch(url, **kwargs):
        assert url == "https://gateway.invalid/spend/logs/ui/" + ref["call"]
        assert kwargs["headers"] == {"Authorization": "Bearer read-only"}
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return httpx.Response(200, json=data)

    monkeypatch.setattr(capture.httpx, "get", fetch)
    assert capture.retrieve(ref) == (
        {"request": payload, "response": response, "gateway": {}},
        None,
    )
    assert capture.extract(ref, {**data, "session_id": "other"}) == (None, "identity_mismatch")
    assert capture.extract(ref, {**data, "litellm_call_id": "other"}) == (None, "identity_mismatch")
    assert capture.extract(
        ref, {**data, "proxy_server_request": {**payload, "state": "masked"}}
    ) == (None, "input_changed")
    assert (
        capture.extract(ref, {**data, "response": {"answers": {"other": True}}})[1]
        == "incomplete_response"
    )
    monkeypatch.setenv("LLM_BASE_URL", "http://gateway.invalid/v1")
    assert capture.retrieve(ref) == (None, "configuration")
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.delenv("LITELLM_LOGS_API_KEY")
    assert capture.retrieve(ref) == (None, "configuration")


def test_no_truncated_answers_or_failed_calls_in_model_cases(monkeypatch):
    request = {"model": "writer", "messages": []}

    def answer(value):
        return {"choices": [{"finish_reason": "stop", "message": {"content": value}}]}

    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.invalid/v1")

    def inference(url, **kwargs):
        from unittest.mock import Mock

        assert UUID(kwargs["headers"]["x-litellm-call-id"])
        assert kwargs["json"] == request
        response = Mock(
            status_code=200, headers={"x-litellm-call-id": kwargs["headers"]["x-litellm-call-id"]}
        )
        response.json.return_value = answer("complete")
        return response

    monkeypatch.setattr(llm_helpers.requests, "post", inference)
    with trace.operation("write") as refs:
        llm_helpers._post_chat_completion(request)
    assert refs[0]["receipt"] == "matched"
    record = {"proxy_server_request": request, "response": answer("complete")}
    assert capture.extract(refs[0], record)[1] is None
    assert (
        capture.extract(refs[0], {**record, "response": answer("truncated")})[1]
        == "response_changed"
    )
    assert capture.extract(refs[0], {**record, "response": {}})[1] == "incomplete_response"
    assert capture.extract(refs[0], {**record, "status": "failed"})[1] == "gateway_failure"
    with pytest.raises(ValidationError):
        Submit(kind="proposal", target="target", version="v", reason="duplicate", call_id="other")


def test_trace_recovery_only_for_verified_unique_call(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.setenv("LITELLM_LOGS_API_KEY", "read-only")
    monkeypatch.setenv("LLM_API_KEY", "inference")
    payload = {"model": "demo", "messages": []}
    answer = {"choices": [{"message": {"content": "sample"}}]}
    with trace.operation("manual") as refs:
        trace.headers({}, payload)
        trace.received(answer)
    ref = {**refs[0], "sent": "2026-01-01T00:02:00+00:00"}
    actual = str(uuid4())
    row = {"session_id": ref["trace"], "litellm_call_id": actual}
    result = {"data": [row]}
    detail = {**row, "proxy_server_request": payload, "response": answer}

    def fetch(url, **kwargs):
        assert kwargs["headers"] == {"Authorization": "Bearer read-only"}
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        if url.endswith("/spend/logs/v2"):
            assert kwargs["params"] == {
                "session_id": ref["trace"],
                "start_date": "2025-12-31 23:57:00",
                "end_date": "2026-01-01 00:32:00",
            }
            return httpx.Response(200, json=result)
        assert url.endswith("/ui/" + actual)
        return httpx.Response(200, json=detail)

    monkeypatch.setattr(capture.httpx, "get", fetch)
    exchange, error = capture.check_trace(ref)
    assert error is None and exchange["gateway"]["lookup"] == "verified_trace"
    assert capture.check_trace({**ref, "receipt": "matched"}) == (None, "trace_id_conflict")
    detail["response"] = {"choices": [{"message": {"content": "other"}}]}
    assert capture.check_trace(ref) == (None, "trace_response_changed")
    detail["proxy_server_request"] = {**payload, "model": "other"}
    assert capture.check_trace(ref) == (None, "trace_input_changed")
    for rows, reason in [
        ([], "trace_empty"),
        ([{**row, "session_id": "other"}], "trace_unverified"),
        ([{**row, "litellm_call_id": ref["call"]}], "call_listed_but_denied"),
        ([row, row], "trace_ambiguous"),
        ([{**row, "litellm_call_id": "../bad"}], "trace_invalid"),
    ]:
        result["data"] = rows
        assert capture.check_trace(ref) == (None, reason)
    monkeypatch.setattr(capture.httpx, "get", lambda *a, **kw: httpx.Response(403, text="private"))
    assert capture.check_trace(ref) == (None, "trace_http_403")
    monkeypatch.setenv("LLM_API_KEY", "read-only")
    assert capture.check_trace(ref) == (None, "same_credentials")


def test_only_store_uuid_from_gateway_headers():
    with trace.operation("manual") as refs:
        requested = trace.headers({}, {"model": "demo"})
        trace.acknowledged(
            httpx.Response(
                200, headers={"x-litellm-call-id": "private", "Authorization": "private"}
            )
        )
    assert refs[0]["call"] == requested["x-litellm-call-id"]
    assert refs[0]["receipt"] == "invalid"
    assert "private" not in str(refs)


@pytest.mark.parametrize("include", [False, True])
def test_bulk_feedback_respects_filters_access_and_exchange_opt_in(monkeypatch, include):
    cur = Mock()
    size = 10 if include else 100
    rows = [
        {
            "id": i, "trial_id": "private-trial", "kind": "work", "action": "edit",
            "original": {
                "body": "before", "basis": ["private-source"], "links": ["private-ref"],
                "presentation": {"summary": "summary", "form": "brief"},
            },
            "expected": "suggestion", "changes": {"body": "after", "unknown": "private-change"},
            "review": {"note": "good example", "selected": False}, "note": "feedback",
        }
        for i in range(size + 1, 0, -1)
    ]
    calls = [
        {"case_id": 2, "position": index, "reference": {"stage": "write", "trace": "private-trace"},
         "state": state, "exchange": {"request": "context", "response": "answer", "gateway": "private-meta"}}
        for index, state in enumerate(("captured", "partial"), 1)
    ]
    cur.fetchall.side_effect = [rows, calls]
    session = Mock(return_value=nullcontext(cur))
    readable = Mock(return_value={2})
    monkeypatch.setattr(routes.proactive, "session", session)
    monkeypatch.setattr(routes, "readable", readable)
    cmd = routes.Download(view="notes", source="proactive", before=200, exchanges=include)
    data = routes.export_feedback(cmd, {"email": "owner"})
    session.assert_called_once_with("owner")
    readable.assert_called_once_with(cur, "owner", rows[:-1])
    sql, params = cur.execute.call_args_list[0].args
    assert "trial_id IS NOT NULL" in sql and "note<>''" in sql
    assert params == ("owner", 200, 200, size + 1)
    sql, params = cur.execute.call_args_list[1].args
    assert ("c.exchange" in sql) is include and params == ("owner", [2])
    assert data["next"] == 2 and "private-" not in json.dumps(data)
    item, = data["items"]
    assert item["id"] == 2 and item["original"]["body"] == "before"
    assert item["original"]["summary"] == "summary" and item["changes"] == {"body": "after"}
    assert item["review"]["note"] == "good example" and item["note"] == "feedback"
    first, partial = item["calls"]
    assert ("request" in first) is include and ("response" in first) is include
    assert "request" not in partial and partial["state"] == "partial"


@pytest.mark.parametrize("kind,original,key", [
    ("task", {"payload": {"statement": "Review", "existing_id": "private-id"}}, "statement"),
    ("event", {"payload": {"due_date": "Friday", "evidence": "private-source"}}, "due_date"),
    ("visit", {"suggested_summary": "Meeting", "place_id": "private-id"}, "suggested_summary"),
    ("subject", {"record": {"detail": "Details", "node": "private-id"}}, "detail"),
    ("activity", {"result": {"reason": "Quiet", "actions": [{"purpose": "Review", "basis": "private"}]}}, "reason"),
    ("missed_work", {}, None),
])
def test_feedback_analysis_has_human_fields_without_underlying_records(kind, original, key):
    case = routes.feedback.analysis_case({
        "kind": kind, "original": original, "changes": {}, "review": None, "expected": "Do this",
    })
    if key:
        assert case["original"][key]
    assert case["expected"] == "Do this" and "private" not in json.dumps(case)


def test_activity_export_preserves_private_routing_comparison_only():
    case = routes.feedback.analysis_case({
        "kind": "activity", "original": {"result": {
            "axes": {"routing": "skip", "unexpected": "private"},
            "scores": {"routing": 0.90001, "unexpected": 1},
            "route_reason": "shadow", "routing_outcome": "proposed", "intake_threshold": None,
            "basis": ["private"],
        }}, "changes": {}, "review": None,
    })
    shown = case["original"]
    assert shown["decisions"]["intake"] == {
        "axes": {"routing": "skip"}, "scores": {"routing": 0.90001}, "route_reason": "shadow",
    }
    assert shown["routing_outcome"] == "proposed" and "private" not in json.dumps(case)


def test_preparation_diagnostics_export_without_raw_search_records():
    run = {"guard": "public_gap", "found": 2, "pages": 1, "outcome": "searched"}
    case = routes.feedback.analysis_case({
        "kind": "work", "original": {
            "presentation": {"last_run": run, "purpose": "Compare options", "focus": "private focus"},
            "basis": ["private evidence"],
        },
        "changes": {"body": "new public query"}, "reason": "wrong_research", "review": None,
    })
    assert case["original"] == {"last_run": run, "purpose": "Compare options", "decisions": {}}
    assert case["changes"]["body"] == "new public query"
    assert "private" not in json.dumps(case)
    activity = routes.feedback.analysis_case({
        "kind": "activity", "original": {"result": {
            **run, "stories": [{"page": "private page"}], "cache_key": "private key",
            "attempt_history": [{"outcome": "missing_deliverable"}],
        }}, "changes": {}, "review": None,
    })
    assert activity["original"]["pages"] == 1 and activity["original"]["attempt_history"]
    assert "private" not in json.dumps(activity)
