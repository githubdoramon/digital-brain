"""Render both production request forms without making model calls."""
import argparse
import hashlib
import json
from datetime import datetime
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx

from agent.router_decisions import routing_evidence, routing_questions
from cases import cases
from decision_adapter import DecisionAdapter
from grade import Code
from llm_context import CompactionPolicy
from llm_helpers import call_llm_chat
import time_context

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
CLOCK = datetime.fromisoformat("2026-12-09T15:00:00+00:00")
OPENCHOICE_MODEL = "openchoice-gguf-5779bcb7e9b1ceaf-q4_k_m"
OPENCHOICE_ENDPOINT = "http://127.0.0.1:18768/v1/systemone"
QWEN_MODEL = "qwen4-35b-a3b"


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return CLOCK.astimezone(tz)


def capture(text, history, workspace, include_notes, question_overrides):
    messages = routing_evidence(text, history, workspace, include_notes=include_notes)
    questions = routing_questions(workspace, ask_for_notes=not include_notes)
    questions = {key: question_overrides.get(key, query) for key, query in questions.items()}
    answers = {
        key: False if query["type"] == "noul" else next(iter(query["criteria"]))
        for key, query in questions.items()
    }
    chat_wire = {}
    openchoice_wire = {}

    def capture_chat(payload, **_):
        assert not chat_wire, "Fixture must fit in one model call"
        chat_wire.update(payload)
        return {"choices": [{"message": {"content": json.dumps({**answers, "confidence": 0.9})}}]}

    def capture_native(url, *, json, **_):
        openchoice_wire.update(json)
        output = {
            k: {"type": "noul", "noul": 0.1} if q["type"] == "noul" else {
                "type": "choice", "choice": answers[k], "probabilities": {answers[k]: 1.0},
            }
            for k, q in questions.items()
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": output})

    chat = partial(
        call_llm_chat, model=QWEN_MODEL, timeout=20, reasoning_effort="none",
        context_policy=CompactionPolicy(
            current_request=text, recent_dialogue_messages=12, target_input_tokens=12000,
        ),
    )
    kwargs = {"fallback_chat": chat, "confidence_question": "intent"}
    with (
        patch("llm_helpers._post_chat_completion", capture_chat),
        patch("decision_adapter.httpx.post", capture_native),
        patch.object(time_context, "datetime", FrozenClock),
        time_context.use_time_context({"sent_at": CLOCK.isoformat(), "timezone": "Europe/Lisbon"}),
    ):
        DecisionAdapter().decide(messages, questions, **kwargs)
        DecisionAdapter(OPENCHOICE_ENDPOINT, OPENCHOICE_MODEL).decide(messages, questions, **kwargs)
    assert chat_wire["reasoning_effort"] == "none"
    assert chat_wire["messages"][-1] == messages[-1]
    contract = {k: list(q["criteria"]) if q["type"] == "choice" else None for k, q in questions.items()}
    return messages, {"qwen": chat_wire, "openchoice": openchoice_wire}, contract


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--prompt", choices=("production", "v4"), default="production")
    parser.add_argument("--output-dir", type=Path, default=REPO / "outputs/evaluations/intent-router")
    args = parser.parse_args()
    overrides = json.loads((ROOT / "prompt_v4.json").read_text()) if args.prompt == "v4" else {}
    dataset = []
    requests = {}
    fixtures = list(cases())
    if args.holdout:
        from heldout import ROWS

        for key, workspace, text, relation, pending, more, history in ROWS:
            labels = {"workspace_relation": relation, **more, **{
                f"addressed_pending_{i}": i in pending for i in range(len(workspace["pending"]))
            }}
            messages = [{"role": role, "content": content} for role, content in history]
            fixtures.append((key, text, messages, workspace, False, labels))
    grader = Code()
    for case_id, text, history, workspace, include_notes, labels in fixtures:
        messages, payloads, contract = capture(text, history, workspace, include_notes, overrides)
        evidence = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        key = hashlib.sha256(evidence.encode()).hexdigest()
        assert key not in requests, case_id
        if not include_notes and workspace and workspace["notes"]:
            for note in workspace["notes"]:
                assert note["text"] not in evidence, case_id
        assert labels.keys() <= contract.keys(), case_id
        expected = {"contract": contract, "labels": labels}
        good = {k: v[0] if v else False for k, v in contract.items()} | labels | {"confidence": 0.8}
        assert grader(expected, good)["passed"], case_id
        label = next(iter(labels))
        options = contract[label]
        bad = {**good, label: not good[label] if options is None else next(v for v in options if v != good[label])}
        assert grader(expected, bad)["label"] == "incorrect", case_id
        assert grader(expected, {**good, "extra": False})["label"] == "invalid", case_id
        dataset.append({
            "id": "router-followups-" + case_id,
            "case_id": case_id, "input": evidence,
            "expected_output": json.dumps(expected, ensure_ascii=False),
        })
        requests[key] = {"case_id": case_id, **payloads}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"-{args.prompt}" if args.prompt != "production" else ""
    suffix += "-extended" if args.holdout else ""
    for name, contents in (("dataset", dataset), ("requests", requests)):
        (args.output_dir / f"{name}{suffix}.json").write_text(
            json.dumps(contents, ensure_ascii=False, indent=2) + "\n"
        )
    print(f"Rendered and verified {len(dataset)} cases")


if __name__ == "__main__":
    main()
