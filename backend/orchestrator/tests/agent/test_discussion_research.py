"""Research a synthetic project from meetings and external exchanges."""

from unittest.mock import AsyncMock, Mock

import pytest

from agent.controller import AgentController
from agent.discussion_coverage import discussion_coverage
from agent.limits import AgentConfig
from agent.read_synthesis import build_read_synthesis_messages
from agent.research_workbook import planning_messages
from agent.router import IntentClassification, IntentType
from agent.state import AgentState, ToolCallRecord
from messaging_normalization import Provider
from tools.handlers.memory import handle_get_message, handle_search_memories

MEETING = {"id": "event:fixture", "title": "Lantern review", "summary": "The proposal was to ship on Friday."}
CHAT = {"message_id": "anchor", "conversation_id": "chat:fixture", "provider": "telegram",
        "messages": [
            *[{"message_id": str(i), "body": "Earlier discussion"} for i in range(5)],
            {"message_id": "anchor", "sender_name": "Avery", "body": "Which date for Lantern?"},
            {"message_id": "reply", "sender_name": "Morgan", "body": "We agreed on Monday instead."},
        ]}


@pytest.mark.parametrize("provider", list(Provider))
def test_channel_and_chat_are_filters_and_scoped_browsing_preserves_empty_query(monkeypatch, provider):
    controller = AgentController()
    search = Mock(return_value=[])
    monkeypatch.setattr("messaging_archive.search", search)
    args = {"sources": ["message"], "provider": provider.value, "conversation_id": "chat:fixture"}
    state = AgentState(goal="Find our decision")
    args, error = controller._prepare_memory_search_arguments(args, state, state.goal, None, [])
    assert error is None
    assert controller._memory_search_signature(args) != controller._memory_search_signature({**args, "provider": None})
    assert handle_search_memories(args, question=state.goal, user_email="reader@example.com")["count"] == 0
    assert search.call_args.args == ("reader@example.com", "")
    assert search.call_args.kwargs["provider"] == provider
    assert search.call_args.kwargs["conversation_id"] == "chat:fixture"


def test_exchange_and_standalone_reads_and_attributed_replies(monkeypatch):
    monkeypatch.setattr("messaging_archive.message_context", lambda owner, anchor: CHAT)
    monkeypatch.setattr("tools.handlers.memory._queue_retrieved_knowledge", lambda *_: None)
    for view in ["exchange", "single"]:
        data = handle_get_message({"view": view, "message_id": "anchor"}, user_email="reader@example.com")
        evidence = build_read_synthesis_messages("Find the date", "Find the date", [("get_message", data, True)])
        excerpt = evidence[-1]["content"]
        assert "Which date for Lantern?" in excerpt
        assert ("We agreed on Monday" in excerpt) == (view == "exchange")
        assert ("Morgan" in excerpt) == (view == "exchange")


def test_completion_requires_requested_channels_and_matching_context():
    state = AgentState(goal="Research the launch", intent="memory_search", discussion_sources=("event", "telegram", "whatsapp"))
    calls = [
        ToolCallRecord("get_events", {"action": "by_ids"}, {"events": [MEETING]}, 1, True),
        ToolCallRecord("search_memories", {}, {"results": [
            {"id": "brain", "kind": "conversation", "score": 1.0},
            {"id": "anchor", "kind": "message", "provider": "telegram"},
        ]}, 1, True),
        ToolCallRecord("get_message", {}, {"conversation": {**CHAT, "messages": [{"message_id": "other", "body": "Other discussion"}]}}, 1, True),
    ]
    state.tool_calls = calls
    controller = AgentController()
    check = controller._check_goal_completion(state, "The proposal was Friday.")
    assert not check["achieved"] and "anchor" in check["pending_actions"][0]
    state.tool_calls.append(ToolCallRecord("get_message", {}, {"conversation": CHAT}, 1, True))
    check = controller._check_goal_completion(state, "")
    assert len(check["pending_actions"]) == 1 and "whatsapp" in check["pending_actions"][0]
    state.tool_calls.append(ToolCallRecord("get_message", {}, {"conversation": {**CHAT, "provider": "whatsapp"}}, 1, True))
    assert controller._check_goal_completion(state, "The reply moved the date to Monday.")["achieved"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("saved", [False, True])
async def test_mixed_search_failure_returns_inspected_meeting_and_source_gap(monkeypatch, stream, saved):
    controller = AgentController(config=AgentConfig(enable_intent_routing=True))
    controller.post_validator.enable_llm_validation = False
    controller._logger = Mock()
    controller._logger.start_run.return_value = "research"
    route = IntentClassification(IntentType.MEMORY_SEARCH, 0.99, ["memory"], contact_references=[],
                                 discussion_sources=("event", "whatsapp"), workspace_relation="continue")
    monkeypatch.setattr(controller, "_run_intent_router", AsyncMock(return_value=route))
    question = "What did the group settle on after the meeting? The later replies should say."
    original = "When was the Lantern release agreed?"
    context = {"_thread_workspace": {"goal": original}} if saved else None
    monkeypatch.setattr(controller, "_build_messages", lambda *args: [{"role": "user", "content": question}])
    calls = iter([("get_events", {"action": "by_ids", "event_ids": ["event:fixture"]}),
                  *[("search_memories", {"sources": ["message"], "provider": "whatsapp", "query": term})
                    for term in ("lantern", "schedule", "release")]])

    def model(*_):
        tool, args = next(calls)
        return {"message": {"tool_calls": [{"id": str(args), "function": {"name": tool, "arguments": args}}]}}

    async def stream_model(*args):
        yield {**model(*args), "done": True}

    def handle(tool_name, args, *unused, **kwargs):
        if tool_name == "get_events":
            return {"events": [MEETING], "count": 1}
        if args["query"] == "schedule":
            return {"error": "fixture timed out"}
        return {"results": [], "count": 0}

    def synthesize(messages, tools, **kwargs):
        assert tools == []
        assert original in messages[1]["content"]
        assert question in messages[2]["content"]
        assert "reference to Friday" not in messages[-1]["content"]
        assert MEETING["summary"] in messages[-1]["content"]
        assert "fixture timed out" not in messages[-1]["content"]
        return {"message": {"content": "The Lantern review proposed Friday. The date remains unconfirmed."}}

    synthesis = Mock(side_effect=synthesize)
    monkeypatch.setattr(controller, "_call_llm", model)
    monkeypatch.setattr(controller, "_stream_llm", stream_model)
    monkeypatch.setattr(controller, "_execute_handler", handle)
    monkeypatch.setattr("agent.controller.call_llm_with_tools", synthesis)
    history = [{"role": "user", "content": "A side question about printing." if saved else original},
               {"role": "assistant", "content": "I only found a reference to Friday."}]
    if stream:
        events = [event async for event in controller.run_stream(question, conversation_history=history, client_context=context)]
        bundle = events[-1]["bundle"]
        assert events[-2]["content"] == bundle["answer"]
    else:
        bundle = await controller.run(question, conversation_history=history, client_context=context)
    synthesis.assert_called_once()
    assert bundle["outcome"] == "partial" and bundle["limit_hit"] == "no_progress_empty"
    assert bundle["answer"].startswith("The Lantern review proposed Friday.")
    assert "couldn’t finish checking the WhatsApp messages" in bundle["answer"]
    assert "timed out" not in bundle["answer"] and bundle["events_results"][0]["id"] == MEETING["id"]


def test_compacted_meeting_summary_exposes_exact_continuation():
    controller = AgentController()
    event = {**MEETING, "summary": "abc" * 8000}
    page = controller.tool_executor._compact_get_events_result(
        {"events": [event], "count": 1}, args={"action": "by_ids"}, aggressive=True,
    )["events"][0]
    assert event["summary"][:page["next_offset"]] == page["summary"]
    assert page["total_chars"] == len(event["summary"]) and page["text_source"] == "summary"


def test_mixed_search_page_without_message_hits_does_not_prove_a_channel_is_empty():
    mixed = ToolCallRecord("search_memories", {}, {"results": [{"kind": "event", "id": "event:other"}]}, 1, True)
    source, = discussion_coverage(("telegram",), [mixed])
    assert not source.searched and not source.inspected


def test_subset_of_meeting_batch_is_reused_and_a_new_passage_is_read():
    executor = AgentController().tool_executor
    state = AgentState(goal="Review the meetings")
    args = {"action": "by_ids", "event_ids": ["one", "two"]}
    state.record_tool_call(ToolCallRecord("get_events", args, {"events": [{"id": "one"}, {"id": "two"}]}, 1, True))
    subset = {"action": "by_ids", "event_ids": ["one"]}
    result = executor._block_redundant_tool_execution(state=state, tool_name="get_events", args=subset)
    assert result["status"] == "no_progress" and result["events"] == [{"id": "one"}]
    assert executor._block_redundant_tool_execution(
        state=state, tool_name="get_events", args={**subset, "passage": "transcript", "offset": 2000},
    ) is None


def test_router_preserves_all_requested_messenger_sources_on_followup(monkeypatch):
    from agent.router import IntentRouter

    def classify(messages, *, response_format, **kwargs):
        properties = response_format["json_schema"]["schema"]["properties"]
        answers = {key: key in {"read_message", "read_event", "read_whatsapp", "read_telegram"}
                   for key in properties if properties[key]["type"] == "boolean"}
        answers.update(intent="memory_search", confidence=0.93)
        import json
        return {"choices": [{"message": {"content": json.dumps(answers)}}]}

    monkeypatch.delenv("INTENT_ROUTER_DECISION_URL", raising=False)
    monkeypatch.setattr("llm_helpers.call_llm_chat", classify)
    result = IntentRouter()._llm_classify("Use the meetings, WhatsApp and Telegram too.",
                                          [{"role": "user", "content": "Research the Lantern release."}])
    assert set(result.discussion_sources) == {"event", "whatsapp", "telegram"}


def test_keyword_miss_and_empty_scoped_browse_can_end_with_a_gap():
    state = AgentState(goal="Look deeper", discussion_sources=("message",))
    for extra in ({"query": "demo"}, {"contact_ids": ["contact:fixture"]}):
        state.record_tool_call(ToolCallRecord("search_memories", {"sources": ["message"], **extra}, {"results": []}, 1, True))
    assert AgentController._discussion_search_exhausted(state)
    state.discussion_sources = ("event", "message")
    assert not AgentController._discussion_search_exhausted(state)

@pytest.mark.parametrize("provider", list(Provider))
def test_planner_replaces_source_guidance_after_each_result(provider):
    channel = provider.value
    state = AgentState(goal="Find the decision", intent="memory_search", discussion_sources=(channel,))
    messages = [{"role": "user", "content": state.goal}]

    def hint():
        rendered = planning_messages(messages, state)
        notes = [m["content"] for m in rendered if m["role"] == "system"]
        assert len(notes) == 1
        assert messages == [{"role": "user", "content": state.goal}]
        return notes[0]

    assert f"provider='{channel}'" in hint()
    scope = {"sources": ["message"], "provider": channel, "query": "hinge"}
    state.tool_calls.append(ToolCallRecord("search_memories", scope, {"results": []}, 1, True))
    assert "conversation_id" in hint() and "omit the query field" in hint()
    state.tool_calls.append(ToolCallRecord("search_memories", scope, {"results": [
        {"kind": "message", "id": "external-id", "provider": channel},
    ]}, 1, True))
    matched = hint()
    assert "get_message" in matched and "view='single'" in matched and "view='exchange'" in matched
    assert "no matches" not in matched and "external-id" not in matched
    state.tool_calls.append(ToolCallRecord("get_message", {"message_id": "external-id"}, {"conversation": {
        "provider": channel, "messages": [{"message_id": "external-id", "body": "We agreed."}],
    }}, 1, True))
    assert "have inspected" in hint() and "next read" not in hint()


def test_planner_handles_interrupted_read_without_recommending_the_same_anchor():
    source, = discussion_coverage(("telegram",), [
        ToolCallRecord("search_memories", {"sources": ["message"]},
                       {"results": [{"id": "missing", "kind": "message", "provider": "telegram"}]}, 1, True),
        ToolCallRecord("get_message", {"message_id": "missing"}, {"conversation": None}, 1, True),
    ])
    assert "untried" in source.planning_hint() and "report the gap" in source.planning_hint()
