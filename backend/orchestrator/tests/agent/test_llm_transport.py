from __future__ import annotations

import json

import httpx
import pytest

import llm_helpers
from agent import llm_transport


def test_media_evidence_makes_nonstreaming_request_sensitive(monkeypatch, caplog):
    from observability.diagnostics import diagnostic

    caplog.set_level("INFO")
    captured = {}
    def fake_call(messages, **kwargs):
        captured.update(kwargs)
        diagnostic("must_not_log_media", messages=messages)
        return {"choices": [{"message": {"content": "private transcript text"}}]}
    monkeypatch.setattr(llm_transport, "call_llm_chat", fake_call)
    messages = [{"role": "tool", "content": "[Audio transcript] private transcript text"}]
    result = llm_transport.call_llm_with_tools(messages, [], model="model", timeout=1)
    assert result["message"]["content"] == "private transcript text"
    assert captured["sensitive_payload"] is True
    assert "must_not_log_media" not in caplog.text
    assert "private transcript text" not in caplog.text


async def test_media_evidence_redacts_streamed_response_logs(monkeypatch, caplog):
    caplog.set_level("INFO")
    captured = {}
    async def fake_stream(*args, **kwargs):
        captured.update(kwargs)
        yield json.dumps({"choices": [{"delta": {"content": "private transcript text"}, "finish_reason": "stop"}]})
    monkeypatch.setattr(llm_transport, "stream_llm_chat", fake_stream)
    messages = [{"role": "tool", "content": "[Audio transcript] private transcript text"}]
    result = [chunk async for chunk in llm_transport.stream_llm_with_tools(messages, [], model="model", timeout=1)]
    assert result[-1]["message"]["content"] == "private transcript text"
    assert captured["sensitive_payload"] is True
    assert "private transcript text" not in caplog.text


async def test_real_stream_transport_does_not_log_media_prompt_or_output(monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(llm_helpers, "LLM_BASE_URL", "https://provider.invalid/v1")
    real_client = httpx.AsyncClient
    def handle(_request):
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"private output"},"finish_reason":"stop"}]}\n\n')
    monkeypatch.setattr(llm_helpers.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    messages = [{"role": "tool", "content": "[Image description] private image text"}]
    chunks = [chunk async for chunk in llm_transport.stream_llm_with_tools(messages, [], model="model", timeout=2)]
    assert chunks[-1]["message"]["content"] == "private output"
    assert "private image text" not in caplog.text
    assert "private output" not in caplog.text


async def test_stream_llm_with_tools_ignores_null_tool_calls(monkeypatch):
    async def fake_stream_llm_chat(*args, **kwargs):
        del args, kwargs
        yield json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": None,
                        },
                        "finish_reason": None,
                    }
                ]
            }
        )
        yield json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": "hello"},
                        "finish_reason": "stop",
                    }
                ]
            }
        )

    monkeypatch.setattr(llm_transport, "stream_llm_chat", fake_stream_llm_chat)

    chunks = [
        chunk
        async for chunk in llm_transport.stream_llm_with_tools(
            [{"role": "user", "content": "hi"}],
            [],
            model="test-model",
            timeout=1,
        )
    ]

    assert chunks[-1]["done"] is True
    assert chunks[-1]["message"]["content"] == "hello"


async def test_http_200_stream_error_is_classified_as_a_provider_interruption(monkeypatch):
    seen_requests = []
    real_client = httpx.AsyncClient

    def handle(request):
        seen_requests.append(request)
        return httpx.Response(200, text='data: {"error": {"code": "500", "message": "Synthetic provider error"}}\n\n')

    monkeypatch.setattr(llm_helpers.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    with pytest.raises(llm_helpers.LLMStreamInterrupted, match="provider interrupted"):
        async for _ in llm_transport.stream_llm_with_tools(
            [{"role": "user", "content": "Synthetic request"}], [], model="test-model", timeout=1,
        ):
            pytest.fail("An error frame must not be forwarded as model output")
    assert len(seen_requests) == 1
