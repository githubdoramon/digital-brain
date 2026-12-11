import hashlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent import research_workbook
from agent.controller import AgentController
from agent.router import IntentClassification, IntentType
from agent.state import AgentState, ToolCallRecord
from agent.thread_focus import WORKSPACE_PASSAGE_TOOL, collect_workspace_passage
from conversation_workspace import advance, split_research_draft, stage_research

QUESTION = "Check the Lantern meeting and the conversation. Which date was finally approved?"
QUOTE = "Friday is a proposal, pending approval."
LONG = "The team reviewed packaging. " * 85 + QUOTE + " Additional detail." * 45
EVENT = {"events": [{"id": "sample-event", "title": "Lantern review", "summary": LONG}], "count": 1}


def function(name, args):
    return {
        "id": f"read-{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_live_turn_offloads_old_result_and_checkpoints_exact_selected_quote(
    monkeypatch, stream
):
    controller = AgentController()
    controller._logger = Mock()
    controller._logger.start_run.return_value = "research"
    controller.post_validator.enable_llm_validation = False
    route = IntentClassification(
        IntentType.MEMORY_SEARCH,
        0.99,
        ["memory"],
        contact_references=[],
        discussion_sources=("event", "telegram"),
    )
    monkeypatch.setattr(controller, "_run_intent_router", AsyncMock(return_value=route))
    monkeypatch.setattr(
        controller, "_build_messages", lambda *a: [{"role": "user", "content": QUESTION}]
    )
    monkeypatch.setattr(controller, "_inject_inferred_location", lambda **kw: None)
    writes = []
    monkeypatch.setattr("conversations.stage_research_workbook", lambda *a, **kw: writes.append(kw))
    args = {"action": "by_ids", "event_ids": ["sample-event"]}
    calls = [
        [function("get_events", args)],
        [
            function(WORKSPACE_PASSAGE_TOOL, {"source_id": "sample-event", "quote": QUOTE}),
            function(
                "search_memories",
                {"sources": ["message"], "provider": "telegram", "query": "lantern"},
            ),
        ],
        [function("get_message", {"message_id": "anchor"})],
    ]
    n = 0

    def model(messages, tools):
        nonlocal n
        n += 1
        if n == 3:
            rendered = json.dumps(messages)
            assert QUOTE in rendered and LONG not in rendered and "Earlier reads" in rendered
            assert writes and any(ref["passage"]["selected"] for ref in writes[-1]["references"])
            assert any("Telegram" in gap for gap in writes[-1]["source_gaps"])
            assert QUOTE not in json.dumps(writes)
            assert [m["role"] for m in messages[-2:]] == ["assistant", "tool"]
        return {
            "message": {"tool_calls": calls[n - 1]}
            if n <= len(calls)
            else {"content": "The review proposed Friday. The group approved Monday."}
        }

    async def stream_model(messages, tools):
        yield {**model(messages, tools), "done": True}

    def handler(name, args, **kwargs):
        if name == "get_events":
            return EVENT
        if name == "search_memories":
            return {
                "results": [{"id": "anchor", "kind": "message", "provider": "telegram"}],
                "count": 1,
            }
        return {
            "conversation": {
                "provider": "telegram",
                "message_id": "anchor",
                "messages": [
                    {"message_id": "anchor", "body": "Which date?"},
                    {"message_id": "reply", "body": "Monday."},
                ],
            }
        }

    monkeypatch.setattr(
        controller, "_execute_handler", lambda tool_name, args, *a, **kw: handler(tool_name, args)
    )
    monkeypatch.setattr(controller, "_call_llm", model)
    monkeypatch.setattr(controller, "_stream_llm", stream_model)
    kw = {
        "user_email": "reader@example.test",
        "session_id": "sample-thread",
        "client_context": {"_thread_workspace": {"version": 0, "started_at": "t1"}},
    }
    if stream:
        events = [e async for e in controller.run_stream(QUESTION, **kw)]
        assert events[-1]["type"] == "done", events[-1]
        answer = events[-1]["bundle"]
    else:
        answer = await controller.run(QUESTION, **kw)
    assert "approved Monday" in answer["answer"] and n == 4
    refs = answer["_workspace_update"]["references"]
    assert any(r["entity_id"] == "reply" and "passage" in r for r in refs)


def test_draft_recovery_rechecks_original_access_content_and_scope(monkeypatch):
    state = AgentState(goal=QUESTION, intent="memory_search")
    state.record_tool_call(
        ToolCallRecord("get_events", {"event_ids": ["sample-event"]}, EVENT, 1, True)
    )
    for quote in ("invented quote", QUOTE):
        collect_workspace_passage(
            state,
            "",
            [function(WORKSPACE_PASSAGE_TOOL, {"source_id": "sample-event", "quote": quote})],
            enabled=True,
        )
    refs = list(research_workbook.references(state))
    assert len(refs) == 2 and refs[-1]["offset"] == LONG.index(QUOTE)
    change = {
        "version": 0,
        "started_at": "t1",
        "relation": "replace",
        "references": refs,
        "question_digest": hashlib.sha256(QUESTION.encode()).hexdigest(),
    }
    staged = stage_research({}, **change)
    assert split_research_draft(staged)[0] == {}
    assert stage_research(staged, **(change | {"started_at": "t0"})) is None
    committed = advance(staged, change | {"pending": [], "note_kind": "follow_up"}, 1, QUESTION)
    assert "research_draft" not in committed
    assert stage_research(committed, **change) is None
    ws = {"references": committed["references"]}
    draft = {"_research_draft": split_research_draft(staged)[1]}
    from graph_request_context import request_viewer

    def reread(source, field, offset):
        assert request_viewer.get() == "reader@example.test"
        return [{"content": LONG[offset:]}]

    monkeypatch.setattr("events.get_event_passage", reread)
    retry = AgentState(goal=QUESTION, intent="memory_search", workbook_base=draft)
    research_workbook.restore(retry, "reader@example.test")
    assert retry.research_passages[-1]["quote"] == QUOTE
    aside = AgentState(
        goal="An unrelated question",
        intent="memory_search",
        workbook_base=draft,
        workspace_relation="side",
        thread_workspace=ws,
    )
    research_workbook.restore(aside, "reader@example.test")
    assert not aside.research_passages
    for result in ([], [{"content": "Changed."}]):
        monkeypatch.setattr("events.get_event_passage", lambda *_, result=result: result)
        resumed = AgentState(
            goal="Continue",
            intent="memory_search",
            workspace_relation="continue",
            thread_workspace=ws,
        )
        research_workbook.restore(resumed, "reader@example.test")
        assert resumed.workbook_unavailable and not resumed.research_passages
