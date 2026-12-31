"""Private capture contracts. No live provider or personal records."""

import json
from uuid import UUID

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

    def inference(url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer inference"
        assert UUID(kwargs["headers"]["x-litellm-call-id"])
        assert kwargs["json"] == payload
        return httpx.Response(200, json=response, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", inference)
    client = DecisionAdapter(
        endpoint="https://gateway.invalid/systemone", model="small", api_key="inference"
    )
    with trace.operation("screen") as refs:
        assert client.openchoice(payload["state"], payload["questions"]).answers == {"keep": True}
    ref = refs[0]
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
        response = Mock(status_code=200)
        response.json.return_value = answer("complete")
        return response

    monkeypatch.setattr(llm_helpers.requests, "post", inference)
    with trace.operation("write") as refs:
        llm_helpers._post_chat_completion(request)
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
