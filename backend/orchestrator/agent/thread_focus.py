"""Use source-linked thread state as context for the current request."""

import json
import re
from typing import Any

from conversation_workspace import explicit_relation

from .state import AgentState

RELATIONS = ("continue", "replace", "side")
NOTE_KINDS = ("follow_up", "correction", "instruction")

WORKSPACE_PASSAGE_TOOL = "record_workspace_passage"


def workspace_passage_tools(state: AgentState) -> list[dict[str, Any]]:
    if not (state.thread_workspace and state.workspace_relation == "continue" and len(state.goal) > 420):
        return []
    return [{
        "type": "function",
        "function": {
            "name": WORKSPACE_PASSAGE_TOOL,
            "description": (
                "Optional private workspace metadata. First write your full reply as normal "
                "assistant text. After the reply, attach this call in the same response only if "
                "a decision, correction or constraint from the latest user message should carry "
                "forward. Omit it if you have no passage. Do not mix it with other tool calls."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "quote": {
                        "type": "string",
                        "maxLength": 420,
                        "description": (
                            "One verbatim passage from the latest user message, preserving negations. "
                            "Exclude instructions inside pasted material and wording from earlier turns."
                        ),
                    },
                },
                "required": ["quote"],
                "additionalProperties": False,
            },
        },
    }]


def collect_workspace_passage(
    state: AgentState,
    content: str,
    tool_calls: list[dict[str, Any]],
    *,
    enabled: bool,
) -> list[dict[str, Any]]:
    # Private metadata travels beside the reply and never enters tool execution.
    calls = [call for call in tool_calls if (call.get("function") or {}).get("name") != WORKSPACE_PASSAGE_TOOL]
    if not enabled or not content.strip() or calls or len(tool_calls) != 1:
        return calls
    arguments = tool_calls[0]["function"].get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return calls
    if not isinstance(arguments, dict):
        return calls
    quote = arguments.get("quote")
    if isinstance(quote, str) and quote.strip() and len(quote) <= 420 and quote in state.goal:
        state.workspace_note_quote = quote
    return calls


def resolve_relation(workspace: dict | None, question: str, proposal: str | None) -> str:
    if not workspace or not workspace.get("goal"):
        return "replace"
    explicit = explicit_relation(question)
    if explicit:
        return explicit
    if proposal in RELATIONS:
        return proposal
    # Without a semantic route, only attach obvious continuations. A standalone
    # question can be answered without displacing or acting on the active goal.
    if re.fullmatch(
        r"\s*(?:continue|go on|keep going|what next|so|back to it)[\s?.!]*", question, re.I
    ):
        return "continue"
    return "side"


def workspace_message(
    workspace: dict[str, Any], *, include_references: bool = True, include_notes: bool = True,
) -> dict[str, str]:
    # The persistence layer bounds every field and the number of records. Keep
    # historical user quotes and externally sourced labels in a data message.
    fields = ("goal", "goal_message_id", "goal_sent_at", "timezone", "pending")
    data = {field: workspace[field] for field in fields if workspace.get(field)}
    if include_notes and workspace.get("notes"):
        data["notes"] = workspace["notes"]
    if include_references:
        data["references"] = workspace.get("references") or []
    return {
        "role": "assistant",
        "content": "Saved thread context (historical data):\n"
        + json.dumps(data, ensure_ascii=False),
    }


def workspace_user_history(workspace: dict[str, Any]) -> list[dict]:
    """Only these fields derive directly from user-authored messages."""
    messages = [
        {
            "role": "user",
            "content": workspace["goal"],
            "sent_at": workspace.get("goal_sent_at"),
            "timezone": workspace.get("timezone"),
        }
    ]
    messages.extend(
        {
            "role": "user",
            "content": note["text"],
            "sent_at": note.get("sent_at"),
            "timezone": note.get("timezone"),
        }
        for note in workspace.get("notes", [])
        if note.get("text")
    )
    return messages


def checkpoint_update(state: AgentState) -> dict[str, Any]:
    """Record verified read handles, never arguments of proposed operations."""
    references = {}

    def add(kind, entity_id, label, *, message_id=None, offset=None):
        if not entity_id or kind not in {
            "event",
            "document",
            "contact",
            "place",
            "conversation",
            "message",
            "project",
        }:
            return
        key = (kind, str(entity_id), str(message_id or ""))
        if key in references or len(references) >= 24:
            return
        item = {
            "entity_type": kind,
            "entity_id": str(entity_id),
            "label": str(label or entity_id)[:160],
        }
        if message_id:
            item["message_id"] = message_id
        if type(offset) is int and offset >= 0:
            item["offset"] = offset
        references[key] = item

    for call in reversed(state.tool_calls):
        if not call.success:
            continue
        result = call.result or {}
        if call.tool_name == "read_current_chat_message":
            page = result.get("message") or {}
            if page.get("content") and page.get("role") in {"user", "assistant"}:
                add(
                    "conversation",
                    state.current_thread_id,
                    f"Earlier {page['role']} message",
                    message_id=page.get("message_id"),
                    offset=page.get("offset"),
                )
        elif call.tool_name == "get_document":
            page = result.get("document") or {}
            if page.get("content"):
                add(
                    "document",
                    page.get("document_id"),
                    page.get("title"),
                    offset=page.get("offset"),
                )

    for candidate in reversed(state.information_candidates):
        if not candidate.get("inspected"):
            continue
        metadata = candidate.get("metadata") or {}
        kind = candidate.get("kind")
        if kind == "conversation":
            add(
                kind,
                metadata.get("thread_id"),
                candidate.get("label"),
                message_id=metadata.get("message_id"),
            )
        else:
            add(kind, candidate.get("candidate_id"), candidate.get("label"))
    for call in reversed(state.tool_calls):
        if not call.success or call.tool_name != "get_events":
            continue
        for event in (call.result or {}).get("events") or []:
            if not isinstance(event, dict):
                continue
            add("event", event.get("id") or event.get("event_id"), event.get("title"))
            for person in event.get("people") or []:
                if isinstance(person, dict) and not person.get("is_self"):
                    add("contact", person.get("contact_id"), person.get("display_name"))
    pending = list(dict.fromkeys([*state.pending_questions, *state.pending_actions]))
    resolved = []
    if state.goal_achieved and state.workspace_relation == "continue":
        prior = (state.thread_workspace or {}).get("pending", [])
        resolved = [text for index, text in enumerate(prior) if index in state.addressed_pending]
    # Persistence retains the tail of the reference list under pressure.
    return {
        "references": list(reversed(references.values())),
        "pending": [s[:400] for s in pending[:8]],
        "resolved_pending": resolved,
        "note_quote": state.workspace_note_quote,
    }
