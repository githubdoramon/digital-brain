from __future__ import annotations

import json

import httpx
import pytest

import llm_helpers
from agent import llm_transport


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
