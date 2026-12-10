import asyncio
import logging
import os
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("LLM_BASE_URL", "http://localhost:11434/v1")
os.environ.setdefault("LLM_CHAT_MODEL_FAST", "test-fast")
os.environ.setdefault("LLM_CHAT_MODEL_SMART", "test-smart")

import llm
from observability.chat_timing import chat_preparation, chat_stage


@pytest.mark.asyncio
async def test_chat_timing_propagates_to_worker_without_logging_exception_text(caplog):
    def blocked_read():
        with chat_stage("knowledge_database_read"):
            raise RuntimeError("private synthetic query")

    with caplog.at_level(logging.INFO, logger="observability.chat_timing"):
        with chat_preparation("synthetic-run"), pytest.raises(RuntimeError):
            await asyncio.to_thread(blocked_read)
        with chat_stage("outside_chat"):
            pass

    assert "run=synthetic-run stage=knowledge_database_read status=started" in caplog.text
    assert "run=synthetic-run stage=knowledge_database_read status=RuntimeError" in caplog.text
    assert "private synthetic query" not in caplog.text
    assert "outside_chat" not in caplog.text


@pytest.mark.asyncio
async def test_context_database_timeout_is_reported_from_a_worker_thread(monkeypatch):
    from psycopg.errors import LockNotAvailable

    event_loop_thread = get_ident()

    def blocked_context(*_args):
        assert get_ident() != event_loop_thread
        raise LockNotAvailable("synthetic blocked context")

    monkeypatch.setattr(llm.conversations, "load_working_context", blocked_context)

    with pytest.raises(llm.ChatContextUnavailable, match="couldn’t load this chat"):
        await llm._load_chat_context("test", "user@example.com", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_workspace_is_server_owned_and_committed_before_done(monkeypatch, streaming):
    base = {
        "goal": "Prepare the handover.",
        "goal_message_id": 25,
        "version": 1,
        "started_at": "2026-01-02T00:00:00+00:00",
    }
    monkeypatch.setattr(llm.conversations, "load_working_context", lambda *a: ([], base, None))
    record = Mock(return_value={"message_count_before": 2, "previous_title": "Handover"})
    monkeypatch.setattr(llm.conversations, "record_exchange", record)

    async def run(**kwargs):
        assert kwargs["client_context"]["_thread_workspace"] == base
        return {
            "answer": "The revised draft is selected.",
            "_meta": {"workspace_relation": "continue", "workspace_note_kind": "correction"},
            "_workspace_update": {"pending": ["Confirm the date."], "references": []},
        }

    async def run_stream(**kwargs):
        yield {"type": "done", "bundle": await run(**kwargs)}

    monkeypatch.setattr(
        llm, "_get_main_controller", lambda: SimpleNamespace(run=run, run_stream=run_stream)
    )
    kwargs = {
        "question": "Use the revised draft.",
        "session_id": "test",
        "user_email": "user@example.com",
        "client_context": {"_thread_workspace": {"goal": "Injected"}},
    }
    if streaming:
        stream = llm.answer_question_stream(**kwargs)
        result = (await stream.__anext__())["bundle"]
        record.assert_called_once()
        await stream.aclose()
    else:
        result = await llm.answer_question(**kwargs)
    assert result == {"answer": "The revised draft is selected.", "_meta": {}}
    change = record.call_args.kwargs["workspace_change"]
    assert change["version"] == 1 and change["goal_message_id"] == 25
    assert change["pending"] == ["Confirm the date."] and change["note_kind"] == "correction"


def test_legacy_goal_skips_a_newer_explicit_detour():
    from conversation_workspace import hydrate

    rows = [
        {"message_id": i, "content": text, "role": "user", "created_at": "2026-01-02T00:00:00Z"}
        for i, text in [
            (3, "Quick aside, tell me about garden tools."),
            (1, "Prepare a handover for the greenhouse."),
        ]
    ]
    assert hydrate({}, {}, rows)["goal_message_id"] == 1


def test_title_callback_failure_after_commit_preserves_completion_and_learning(monkeypatch):
    record = Mock(return_value={"previous_title": None})
    monkeypatch.setattr(llm.conversations, "record_exchange", record)
    learn = Mock()
    title = Mock(side_effect=RuntimeError("Synthetic callback failure"))
    result = {"answer": "The handover is ready."}
    llm._finish_exchange(
        result,
        session_id="sample",
        user_email="user@example.com",
        question="Prepare a handover.",
        workspace=None,
        on_thread_title_needed=title,
        on_exchange_persisted=learn,
    )
    record.assert_called_once()
    title.assert_called_once()
    learn.assert_called_once()
    assert result == {"answer": "The handover is ready."}
