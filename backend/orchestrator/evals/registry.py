from __future__ import annotations

import inspect
import json
import os
from collections.abc import Awaitable, Callable
from statistics import mean
from time import perf_counter
from typing import Any

from evals.flows import EVAL_FLOWS, EVAL_LLM_TIMEOUT
from evals.types import EvalFlowDefinition, EvalLlmRequestOptions, EvalRunConfig
from llm_helpers import use_llm_keep_alive, warm_chat_model
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
EVAL_LLM_KEEP_ALIVE = os.getenv("EVAL_LLM_KEEP_ALIVE", "180s")

_FLOW_MAP: dict[str, EvalFlowDefinition] = {flow.flow_id: flow for flow in EVAL_FLOWS}


def get_eval_flow(flow_id: str) -> EvalFlowDefinition | None:
    return _FLOW_MAP.get(str(flow_id or "").strip())


def list_eval_flows() -> list[dict[str, Any]]:
    return [
        {
            "flow_id": flow.flow_id,
            "label": flow.label,
            "description": flow.description,
            "case_count": len(flow.cases),
            "cases": [
                {
                    "case_id": case.case_id,
                    "title": case.title,
                    "description": case.description,
                    "response_json_schema": case.response_json_schema,
                }
                for case in flow.cases
            ],
        }
        for flow in EVAL_FLOWS
    ]


async def _execute_case(
    flow: EvalFlowDefinition,
    case: Any,
    run_config: EvalRunConfig,
) -> dict[str, Any]:
    result = flow.execute_case(case, run_config)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _emit_progress(
    callback: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    payload: dict[str, Any],
) -> None:
    if callback is None:
        return
    result = callback(payload)
    if inspect.isawaitable(result):
        await result


def _latency_exclusion_reason(output: dict[str, Any]) -> str | None:
    route_source = str(output.get("route_source") or "").strip().lower()
    if route_source and route_source not in {"llm", "openchoice", "structured_chat"}:
        return f"router_{route_source}"

    extraction_metadata = output.get("extraction_metadata")
    if isinstance(extraction_metadata, dict):
        llm_extraction_ran = bool(extraction_metadata.get("llm_extraction_ran"))
        source = str(extraction_metadata.get("source") or "deterministic").strip().lower()
        if not llm_extraction_ran:
            return f"contact_resolution_{source or 'deterministic'}"

    return None


async def run_eval_flow(
    *,
    flow_id: str,
    llm_model: str | None,
    repetitions: int,
    user_email: str,
    discard_first_attempt: bool = True,
    request_options: EvalLlmRequestOptions | None = None,
    progress_callback: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    flow = get_eval_flow(flow_id)
    if flow is None:
        raise ValueError(f"Unknown eval flow: {flow_id}")

    normalized_repetitions = max(1, min(int(repetitions), 20))
    effective_discard_first_attempt = bool(discard_first_attempt and normalized_repetitions > 1)
    normalized_request_options = request_options or EvalLlmRequestOptions()
    run_config = EvalRunConfig(
        llm_model=llm_model,
        user_email=user_email,
        timeout_seconds=EVAL_LLM_TIMEOUT,
        request_options=normalized_request_options,
    )
    warmup: dict[str, Any] = {
        "attempted": False,
        "performed": False,
        "model": llm_model,
        "keep_alive": EVAL_LLM_KEEP_ALIVE if llm_model else None,
    }

    if llm_model:
        warmup["attempted"] = True
        warm_start = perf_counter()
        try:
            warmup["performed"] = warm_chat_model(
                llm_model,
                timeout=EVAL_LLM_TIMEOUT,
                keep_alive=EVAL_LLM_KEEP_ALIVE,
            )
        except Exception as exc:
            warmup["error"] = str(exc)
            logger.warning(
                "[evals.run] Failed to warm requested model=%r before benchmark: %s",
                llm_model,
                exc,
                exc_info=exc,
            )
        finally:
            warmup["duration_ms"] = (perf_counter() - warm_start) * 1000

    run_started = perf_counter()
    case_results: list[dict[str, Any]] = []
    total_attempts = 0
    passed_attempts = 0
    latency_durations: list[float] = []
    measured_attempts = 0
    discarded_attempts = 0
    latency_excluded_attempts = 0
    shortcut_attempts = 0

    with use_llm_keep_alive(EVAL_LLM_KEEP_ALIVE if llm_model else None):
        for case in flow.cases:
            attempts: list[dict[str, Any]] = []
            case_latency_durations: list[float] = []
            case_passed_attempts = 0
            case_latency_excluded_attempts = 0
            case_shortcut_attempts = 0
            summary_variants: set[str] = set()

            for attempt_index in range(1, normalized_repetitions + 1):
                await _emit_progress(
                    progress_callback,
                    {
                        "current_case": len(case_results) + 1,
                        "total_cases": len(flow.cases),
                        "current_attempt": total_attempts + 1,
                        "total_attempts": len(flow.cases) * normalized_repetitions,
                        "current_case_id": case.case_id,
                        "current_case_title": case.title,
                        "attempt_in_case": attempt_index,
                        "repetitions": normalized_repetitions,
                        "status": "running",
                    },
                )
                started = perf_counter()
                output = await _execute_case(flow, case, run_config)
                duration_ms = (perf_counter() - started) * 1000
                score = flow.score_case(case, output)
                summary = flow.summarize_output(output)
                discarded = bool(effective_discard_first_attempt and attempt_index == 1)
                latency_exclusion_reason = None if discarded else _latency_exclusion_reason(output)
                latency_excluded = bool(latency_exclusion_reason)
                if not discarded:
                    summary_variants.add(json.dumps(summary, sort_keys=True, default=str))

                attempt = {
                    "attempt": attempt_index,
                    "duration_ms": duration_ms,
                    "passed": bool(score.get("passed")),
                    "notes": score.get("notes") or [],
                    "summary": summary,
                    "output": output,
                    "discarded": discarded,
                    "latency_excluded": latency_excluded,
                    "latency_exclusion_reason": latency_exclusion_reason,
                }
                attempts.append(attempt)
                total_attempts += 1
                if discarded:
                    discarded_attempts += 1
                    continue

                measured_attempts += 1
                if latency_excluded:
                    latency_excluded_attempts += 1
                    case_latency_excluded_attempts += 1
                    shortcut_attempts += 1
                    case_shortcut_attempts += 1
                else:
                    case_latency_durations.append(duration_ms)
                    latency_durations.append(duration_ms)
                if attempt["passed"]:
                    case_passed_attempts += 1
                    passed_attempts += 1

            measured_case_attempts = normalized_repetitions - sum(
                1 for attempt in attempts if attempt["discarded"]
            )
            latency_case_attempts = len(case_latency_durations)
            case_results.append(
                {
                    "case_id": case.case_id,
                    "title": case.title,
                    "description": case.description,
                    "response_json_schema": case.response_json_schema,
                    "input": case.input,
                    "expected": case.expected,
                    "metrics": {
                        "attempts": measured_case_attempts,
                        "total_attempts": normalized_repetitions,
                        "discarded_attempts": normalized_repetitions - measured_case_attempts,
                        "latency_attempts": latency_case_attempts,
                        "latency_excluded_attempts": case_latency_excluded_attempts,
                        "shortcut_attempts": case_shortcut_attempts,
                        "passed_attempts": case_passed_attempts,
                        "pass_rate": (case_passed_attempts / measured_case_attempts)
                        if measured_case_attempts
                        else 0.0,
                        "avg_duration_ms": mean(case_latency_durations)
                        if case_latency_durations
                        else 0.0,
                        "variant_count": len(summary_variants),
                    },
                    "attempts": attempts,
                }
            )

    total_duration_ms = (perf_counter() - run_started) * 1000
    await _emit_progress(
        progress_callback,
        {
            "current_case": len(flow.cases),
            "total_cases": len(flow.cases),
            "current_attempt": total_attempts,
            "total_attempts": len(flow.cases) * normalized_repetitions,
            "current_case_id": case_results[-1]["case_id"] if case_results else None,
            "current_case_title": case_results[-1]["title"] if case_results else None,
            "status": "completed",
        },
    )
    return {
        "flow": {
            "flow_id": flow.flow_id,
            "label": flow.label,
            "description": flow.description,
            "case_count": len(flow.cases),
        },
        "llm_model": llm_model,
        "timeout_seconds": EVAL_LLM_TIMEOUT,
        "keep_alive": EVAL_LLM_KEEP_ALIVE if llm_model else None,
        "request_options": {
            "stream": normalized_request_options.stream,
            "temperature": normalized_request_options.temperature,
            "max_tokens": normalized_request_options.max_tokens,
            "reasoning_effort": normalized_request_options.reasoning_effort,
            "strict_json_schema": normalized_request_options.strict_json_schema,
        },
        "repetitions": normalized_repetitions,
        "discard_first_attempt": effective_discard_first_attempt,
        "warmup": warmup,
        "summary": {
            "total_attempts": total_attempts,
            "measured_attempts": measured_attempts,
            "discarded_attempts": discarded_attempts,
            "latency_attempts": len(latency_durations),
            "latency_excluded_attempts": latency_excluded_attempts,
            "shortcut_attempts": shortcut_attempts,
            "passed_attempts": passed_attempts,
            "pass_rate": (passed_attempts / measured_attempts) if measured_attempts else 0.0,
            "avg_duration_ms": mean(latency_durations) if latency_durations else 0.0,
            "total_duration_ms": total_duration_ms,
        },
        "cases": case_results,
    }
