import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("LLM_BASE_URL", "http://localhost:11434/v1")
os.environ.setdefault("LLM_CHAT_MODEL_FAST", "test-fast")
os.environ.setdefault("LLM_CHAT_MODEL_SMART", "test-smart")

import conversations
import llm
from auth import get_current_user
from routes.chat import create_chat_router


@pytest.fixture
def thread():
    return {
        "id": "thread_sample",
        "title": "Quick Chat - 2026-05-09 10:15 UTC",
        "created_at": "2026-05-09T10:15:00Z",
        "updated_at": "2026-05-09T10:15:00Z",
        "messages": [
            {"role": "user", "content": "Help me plan a seed swap."},
            {"role": "assistant", "content": "Invite the neighborhood gardeners."},
        ],
    }


@pytest.mark.parametrize("finish_reason,content", [("length", "Partial"), ("stop", None)])
def test_mobile_regeneration_recovers_from_unusable_completion(
    monkeypatch, thread, finish_reason, content
):
    complete = Mock(
        side_effect=[
            {
                "choices": [
                    {
                        "finish_reason": finish_reason,
                        "message": {"content": content, "reasoning": "scratch"},
                    }
                ]
            },
            {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '"Neighborhood Seed Swap"'}}
                ]
            },
        ]
    )
    monkeypatch.setattr("llm_helpers._post_chat_completion", complete)
    load = Mock(return_value=thread)
    save = Mock(side_effect=lambda tid, owner, title: {**thread, "title": title})
    monkeypatch.setattr(conversations, "get_thread_with_messages", load)
    monkeypatch.setattr(conversations, "update_thread_title", save)

    app = FastAPI()
    app.include_router(create_chat_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": "alex@example.com"}
    response = TestClient(app).post("/mobile/threads/thread_sample/regenerate-title")

    assert response.status_code == 200 and response.json()["title"] == "Neighborhood Seed Swap"
    load.assert_called_once_with(thread["id"], "alex@example.com")
    save.assert_called_once_with(thread["id"], "alex@example.com", "Neighborhood Seed Swap")
    first, second = complete.call_args_list
    assert 48 < first.args[0]["max_tokens"] < second.args[0]["max_tokens"]
    for call in (first, second):
        assert call.args[0]["reasoning_effort"] == "none"
        assert call.kwargs["sensitive_payload"]
        for message in thread["messages"]:
            assert message["content"] in call.args[0]["messages"][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_later_exchange_titles_a_still_untitled_chat(monkeypatch, thread, stream):
    bundle = {"answer": "Bring envelopes."}

    async def run_stream(**kwargs):
        yield {"type": "done", "bundle": bundle}

    monkeypatch.setattr(
        llm,
        "_get_main_controller",
        lambda: SimpleNamespace(
            run=AsyncMock(return_value=bundle),
            run_stream=run_stream,
        ),
    )
    monkeypatch.setattr(
        conversations, "get_conversation_history", Mock(return_value=thread["messages"])
    )
    monkeypatch.setattr(conversations, "get_latest_assistant_metadata", Mock(return_value=None))
    persist = Mock(return_value={"previous_title": thread["title"], "message_count_before": 2})
    monkeypatch.setattr(conversations, "record_exchange", persist)
    monkeypatch.setattr(conversations, "get_thread_with_messages", Mock(return_value=thread))
    monkeypatch.setattr("llm_helpers.call_llm", Mock(return_value="Neighborhood Seed Swap"))
    save = Mock()
    monkeypatch.setattr(conversations, "update_default_thread_title", save)
    owner = "alex@example.com"
    kwargs = {"question": "What should I bring?", "user_email": owner, "session_id": thread["id"]}
    if stream:
        events = [event async for event in llm.answer_question_stream(**kwargs)]
        assert events[-1]["bundle"] == bundle
        await asyncio.gather(*llm._thread_title_tasks)
    else:
        schedule = Mock()
        await llm.answer_question(**kwargs, on_thread_title_needed=schedule)
        save.assert_not_called()
        schedule.assert_called_once_with(session_id=thread["id"], user_email=owner)
        llm.generate_and_update_thread_title(**schedule.call_args.kwargs)

    assert persist.call_args.kwargs["defer_title"]
    save.assert_called_once_with(
        thread["id"], owner, "Neighborhood Seed Swap", expected_title=thread["title"]
    )


def test_repeated_reasoning_only_replies_stop_after_one_retry(monkeypatch, thread):
    complete = Mock(
        return_value={"choices": [{"message": {"reasoning": "scratch", "content": ""}}]}
    )
    monkeypatch.setattr("llm_helpers._post_chat_completion", complete)
    assert llm.generate_thread_title_from_messages(thread["messages"]) is None
    assert complete.call_count == 2


def test_worker_skips_thread_renamed_before_generation(monkeypatch, thread):
    thread["title"] = "Quick Chat About Seeds"
    monkeypatch.setattr(conversations, "get_thread_with_messages", Mock(return_value=thread))
    generate = Mock()
    monkeypatch.setattr(llm, "generate_thread_title_from_messages", generate)
    llm.generate_and_update_thread_title(session_id=thread["id"], user_email="alex@example.com")
    generate.assert_not_called()
