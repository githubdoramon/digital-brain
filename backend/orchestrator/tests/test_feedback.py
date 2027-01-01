"""Private capture contracts. No live provider or personal records."""

import json
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError

import feedback_capture as capture
import feedback_trace as trace
import llm_helpers
from decision_adapter import DecisionAdapter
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
