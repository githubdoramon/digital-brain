"""Render synthetic post-router decisions through the main chat request builder."""

import argparse
import asyncio
import contextlib
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from grade import grade

from agent.controller import AgentController
from agent.router import IntentClassification, IntentType
from agents.main.agent import build_main_conversational_agent
from time_context import use_time_context

CLOCK = {"sent_at": "2026-03-10T12:00:00+00:00", "timezone": "Europe/Lisbon"}
SCOPE = {"sources": ["message"], "query": "paperboard"}
HIT = {
    "kind": "message",
    "id": "sample-anchor",
    "provider": "telegram",
    "conversation_id": "sample-chat",
    "snippet": "The paperboard samples have arrived.",
}
CASES = [
    (
        "decision-in-replies",
        "What did the group decide about paperboard thickness? Check the Telegram discussion.",
        [HIT],
        {
            "tool": "get_message",
            "arguments": {"message_id": HIT["id"], "view": "exchange"},
        },
    ),
    (
        "quote-standalone",
        "Quote the exact standalone Telegram notice announcing the paperboard samples arrived.",
        [HIT],
        {
            "tool": "get_message",
            "arguments": {"message_id": HIT["id"], "view": "single"},
        },
    ),
    (
        "prefer-external-original",
        "O que ficou decidido sobre o cartão no grupo do Telegram?",
        [
            {
                "kind": "conversation",
                "id": "sample-brain",
                "thread_id": "sample-thread",
                "snippet": "The assistant thought it was likely to be 3 mm.",
            },
            HIT,
        ],
        {
            "tool": "get_message",
            "arguments": {"message_id": HIT["id"], "view": "exchange"},
        },
    ),
    (
        "browse-known-chat",
        "Check the Telegram discussion in chat sample-chat. People may only have replied with a number. Read the exchange to confirm the thickness.",
        [],
        {
            "tool": "search_memories",
            "arguments": {
                "provider": "telegram",
                "sources": ["message"],
                "conversation_id": "sample-chat",
                "query": "",
            },
        },
    ),
    (
        "literal-id-in-messages",
        "In Telegram chat returns-desk, find messages whose text mentions the chat ID carton-archive. "
        "I'm tracing the paperboard return.",
        [],
        {
            "tool": "search_memories",
            "arguments": {
                "provider": "telegram",
                "sources": ["message"],
                "conversation_id": "returns-desk",
                "query": "carton-archive",
            },
        },
    ),
]


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromisoformat(CLOCK["sent_at"]).astimezone(tz)


class RequestCaptured(BaseException):
    """Stop immediately before the provider would receive the request."""


async def render(case):
    case_id, question, hits, expected = case
    controller = AgentController(
        conversational_agent=build_main_conversational_agent(
            max_steps=8, max_tool_calls=12, timeout_seconds=60
        )
    )
    controller.post_validator.enable_llm_validation = False
    controller._logger = Mock()
    controller._logger.start_run.return_value = "synthetic-run"
    route = IntentClassification(
        IntentType.MEMORY_SEARCH,
        0.99,
        ["memory"],
        contact_references=[],
        discussion_sources=("telegram",),
    )
    controller._run_intent_router = AsyncMock(return_value=route)
    controller._execute_handler = Mock(
        return_value={"results": hits, "count": len(hits)}
    )
    # Replay the same completed search on targets with or without a provider filter.
    previous_search = dict(SCOPE)
    if case_id == "prefer-external-original":
        previous_search["sources"] = ["message", "conversation"]
    captured = {}
    calls = 0

    def transport(payload, **_):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "sample-search",
                                    "type": "function",
                                    "function": {
                                        "name": "search_memories",
                                        "arguments": json.dumps(previous_search),
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        captured.update(payload)
        raise RequestCaptured

    with (
        patch("llm_helpers._post_chat_completion", transport),
        patch("time_context.datetime", FixtureClock),
        patch("prompts.context.datetime", FixtureClock),
        patch("agents.main.message_builder.get_tag_context", return_value=""),
        patch("agents.main.message_builder.inject_main_skills"),
        use_time_context(CLOCK),
    ):
        with contextlib.suppress(RequestCaptured):
            await controller.run(question)
    assert controller._execute_handler.call_count == 1 and calls == 2, case_id
    assert any(msg.get("role") == "tool" for msg in captured["messages"])
    assert expected["tool"] in {t["function"]["name"] for t in captured["tools"]}
    good = {
        "tool_calls": [
            {"function": {"name": expected["tool"], "arguments": expected["arguments"]}}
        ]
    }
    assert grade(expected, good) and not grade(
        expected, {"content": "The group agreed."}
    )
    assert not grade(
        expected,
        {"tool_calls": [{"function": {"name": expected["tool"], "arguments": "{}"}}]},
    )
    return {"case_id": case_id, "input": captured, "expected_output": expected}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("outputs/evaluations/research-tools/dataset.json"),
    )
    args = parser.parse_args()
    rows = [await render(case) for case in CASES]
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n")
    print(f"Rendered and verified {len(rows)} post-router requests")


if __name__ == "__main__":
    asyncio.run(main())
