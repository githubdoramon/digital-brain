"""Cross-turn focus, retrieval capability routing and checkpoint provenance."""

import json
from unittest.mock import AsyncMock

import pytest

from agent.controller import AgentController
from agent.router import IntentClassification, IntentRouter, IntentType
from agent.state import AgentState, ToolCallRecord
from agent.thread_focus import checkpoint_update, resolve_relation

WORKSPACE = {
    "goal": "Prepare a report on the Lantern meeting.",
    "goal_message_id": 7,
    "goal_sent_at": "2026-03-04T11:00:00+00:00",
    "notes": [{"kind": "correction", "message_id": 9, "text": "Use the revised numbers."}],
    "references": [{"entity_type": "document", "entity_id": "doc:lantern", "label": "Scorecard"}],
    "pending": [],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent,question,relation,expected",
    [
        (IntentType.MEMORY_SEARCH, "What were the costs?", "continue", "continue"),
        (IntentType.WEB_SEARCH, "Look online for comparison figures.", "continue", "continue"),
        (IntentType.CONVERSATIONAL, "Quick aside, tell me a joke.", "continue", "side"),
        (IntentType.MEMORY_SEARCH, "New task, find my trip itinerary.", "continue", "replace"),
    ],
)
async def test_main_owns_every_turn_and_only_continuations_load_checkpoint(
    monkeypatch, intent, question, relation, expected
):
    controller = AgentController()
    route = IntentClassification(
        intent,
        0.9,
        ["web"] if intent is IntentType.WEB_SEARCH else ["memory"],
        contact_references=[],
        workspace_relation=relation,
    )
    monkeypatch.setattr(controller, "_run_intent_router", AsyncMock(return_value=route))
    state = controller._initialize_state(
        question=question, client_context={"_thread_workspace": WORKSPACE}, ui_submission=None
    )
    _, clarification, messages, tools = await controller._prepare_execution_context(
        state=state,
        question=question,
        user_email=None,
        conversation_history=[],
        search_limit=5,
        run_id="focus",
    )
    assert clarification is None
    assert controller._agent_interface().name == state.conversational_profile == "main"
    assert state.workspace_relation == expected
    assert messages[-1] == {"role": "user", "content": question}
    assert WORKSPACE["goal"] not in "\n".join(
        m["content"] for m in messages if m["role"] == "system"
    )
    assert any("doc:lantern" in m["content"] for m in messages) is (expected == "continue")
    assert any("MEMORY EXPERT PROTOCOL" in m["content"] for m in messages) is (
        intent is IntentType.MEMORY_SEARCH
    )
    if intent is IntentType.WEB_SEARCH:
        assert {"get_document", "web_search"} <= {t["function"]["name"] for t in tools}


def test_router_classifies_relation_and_verifies_contact_refs_against_user_text(monkeypatch):
    captured = {}

    def provider(messages, **kwargs):
        captured.update(
            messages=messages, schema=kwargs["response_format"]["json_schema"]["schema"]
        )
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "intent": "contact_lookup",
                                "confidence": 0.95,
                                "workspace_relation": "continue",
                                "workspace_note_kind": "correction",
                                "pre_resolve_contacts": True,
                                "contact_references": ["Lantern", "Scorecard"],
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("llm_helpers.call_llm_chat", provider)
    result = IntentRouter()._llm_classify("Use the earlier contact.", [], workspace=WORKSPACE)
    assert result.workspace_relation == "continue"
    assert result.workspace_note_kind == "correction"
    assert result.contact_references == [
        "Lantern"
    ]  # Tool-returned labels cannot validate identity.
    assert "workspace_relation" in captured["schema"]["required"]
    assert captured["messages"][-2]["role"] == "assistant"
    assert "doc:lantern" not in captured["messages"][-2]["content"]


def test_unavailable_router_preserves_active_focus_without_applying_it_to_unrelated_request():
    assert resolve_relation(WORKSPACE, "What is a waltz?", None) == "side"
    assert resolve_relation(WORKSPACE, "Back to the original report", None) == "continue"
    assert resolve_relation({}, "Draft my report", "continue") == "replace"


def test_checkpoint_only_contains_inspected_sources_and_observed_participants():
    state = AgentState(goal="Prepare a report.")
    state.information_candidates = [
        {"kind": "document", "candidate_id": "doc:unread", "label": "Search hit"},
        {"kind": "document", "candidate_id": "doc:read", "label": "Original", "inspected": True},
    ]
    state.add_question("Which version of the report?")
    for success in [True, False]:
        identifier = "found" if success else "failed"
        state.tool_calls.append(
            ToolCallRecord(
                tool_name="get_events",
                success=success,
                duration_ms=1,
                arguments={},
                result={
                    "events": [
                        {
                            "id": identifier,
                            "title": "Lantern",
                            "people": [
                                {
                                    "contact_id": "contact:reader",
                                    "display_name": "Reader",
                                    "emails": ["reader@example.invalid"],
                                }
                            ],
                        }
                    ]
                },
            )
        )
    update = checkpoint_update(state)
    assert {ref["entity_id"] for ref in update["references"]} == {
        "doc:read",
        "found",
        "contact:reader",
    }
    assert "reader@example.invalid" not in str(update)
    assert update["pending"] == ["Which version of the report?"]


@pytest.mark.parametrize(
    "achieved,relation,expected",
    [(True, "continue", ["Which date?"]), (False, "continue", []), (True, "side", [])],
)
def test_only_verified_answers_to_specific_pending_items_close_them(achieved, relation, expected):
    state = AgentState(goal="Use Monday.", goal_achieved=achieved)
    state.thread_workspace = {"pending": ["Which venue?", "Which date?"]}
    state.workspace_relation = relation
    state.addressed_pending = [1, 42]
    assert checkpoint_update(state)["resolved_pending"] == expected


@pytest.mark.parametrize(
    "generated,expected",
    [
        ("Use the amber version.", "Use the amber version."),
        ("Use the blue version.", ""),
    ],
)
def test_long_user_message_note_requires_an_exact_quote(monkeypatch, generated, expected):
    question = "Appendix. " * 80 + "Use the amber version."

    def provider(messages, **kwargs):
        assert (
            "workspace_note_quote" in kwargs["response_format"]["json_schema"]["schema"]["required"]
        )
        response = {
            "intent": "memory_search",
            "workspace_relation": "continue",
            "workspace_note_kind": "correction",
            "workspace_note_quote": generated,
        }
        return {"choices": [{"message": {"content": json.dumps(response)}}]}

    monkeypatch.setattr("llm_helpers.call_llm_chat", provider)
    route = IntentRouter()._llm_classify(question, [], workspace=WORKSPACE)
    assert route.workspace_note_quote == expected


def test_page_handles_record_returned_ids_and_offsets_without_copying_passages():
    state = AgentState(goal="Compare these passages.", current_thread_id="chat:lantern")
    for tool, result in [
        (
            "read_current_chat_message",
            {
                "message": {
                    "message_id": 19,
                    "offset": 240,
                    "role": "user",
                    "content": "Exact passage",
                }
            },
        ),
        (
            "get_document",
            {
                "document": {
                    "document_id": "doc:read",
                    "offset": 7400,
                    "title": "Lantern",
                    "content": "Original wording",
                }
            },
        ),
        (
            "get_document",
            {
                "document": {
                    "document_id": "doc:empty",
                    "offset": 40,
                    "content": "",
                    "match_found": False,
                }
            },
        ),
    ]:
        state.tool_calls.append(
            ToolCallRecord(tool_name=tool, success=True, duration_ms=1, arguments={}, result=result)
        )
    refs = checkpoint_update(state)["references"]
    assert any(
        r.get("message_id") == 19
        and r["entity_id"] == state.current_thread_id
        and r["offset"] == 240
        for r in refs
    )
    assert any(r["entity_id"] == "doc:read" and r["offset"] == 7400 for r in refs)
    assert all(r["entity_id"] != "doc:empty" and "content" not in r for r in refs)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["conversational", "unknown"])
async def test_exact_chat_reads_recover_with_saved_focus_and_verified_passage(monkeypatch, intent):
    state = AgentState(
        goal="What wording did I use?",
        intent=intent,
        thread_workspace=WORKSPACE,
        workspace_relation="continue",
    )
    controller = AgentController()
    search = ToolCallRecord(
        tool_name="search_current_chat",
        success=True,
        duration_ms=1,
        arguments={},
        result={"results": [{"message_id": 19, "snippet": "Amber"}]},
    )
    state.tool_calls = [search]
    assert await controller._recover_read_answer(state, state.goal) is None
    state.tool_calls.append(
        ToolCallRecord(
            tool_name="read_current_chat_message",
            success=True,
            duration_ms=1,
            arguments={"message_id": 19},
            result={
                "message": {
                    "message_id": 19,
                    "role": "user",
                    "offset": 420,
                    "total_chars": 450,
                    "content": "Choose the amber revision.",
                }
            },
        )
    )

    def synthesize(messages, tools, **kwargs):
        assert tools == []
        assert messages[1]["role"] == "assistant" and WORKSPACE["goal"] in messages[1]["content"]
        assert WORKSPACE["notes"][0]["text"] in messages[1]["content"]
        assert "Choose the amber revision." in messages[-1]["content"]
        return {"message": {"content": "You wrote, “Choose the amber revision.”"}}

    monkeypatch.setattr("agent.controller.call_llm_with_tools", synthesize)
    assert "amber revision" in await controller._recover_read_answer(state, state.goal)
