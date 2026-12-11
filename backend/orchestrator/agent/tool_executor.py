"""Tool-call orchestration and validation pipeline for the main agent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from datetime import date
from time import perf_counter
from typing import Any, cast

from observability import trace
from observability.instrumentation import traced_tool_call
from observability.logger import get_runtime_logger
from tools.action_enums import HomeAssistantAction
from ui_dsl.clarification import extract_need_user_input

from .enums import ToolStatus
from .state import AgentState, ToolCallRecord

logger = get_runtime_logger(__name__)
_VISUAL_FINGERPRINT_KEY = secrets.token_bytes(32)

PARALLEL_SAFE_TOOLS = {
    "search_current_chat",
    "read_current_chat_message",
    "get_project",
    "search_graph",
    "get_message",
    "get_conversation",
    "search_memories",
    "get_events",
    "get_document",
    "lookup_contact",
    "web_search",
    "fetch_web_page",
}

DEDUPLICATION_SAFE_TOOLS = {
    "search_current_chat",
    "read_current_chat_message",
    "get_project",
    "search_graph",
    "get_message",
    "get_conversation",
    "search_memories",
    "get_events",
    "get_document",
    "summarize_memories",
    "lookup_contact",
    "lookup_places",
    "lookup_contact_places",
    "lookup_place_contacts",
    "select_contacts",
    "web_search",
    "fetch_web_page",
}

_SET_LIKE_ARG_KEYS = {
    "sources",
    "contact_ids",
    "event_ids",
    "place_ids",
    "tags",
    "types",
}

ESTIMATED_PROMPT_CHAR_BUDGET = 120_000
ESTIMATED_RESPONSE_CHAR_RESERVE = 12_000
MAX_RAW_TOOL_PAYLOAD_CHARS = 36_000
MAX_COMPACT_TOOL_PAYLOAD_CHARS = 18_000
CONTACT_LOOKUP_PAYLOAD_BYTES = 14_000

SEARCH_RESULT_ITEM_LIMIT = 10
COMPACT_SEARCH_RESULT_ITEM_LIMIT = 6
SEARCH_SNIPPET_CHARS = 600
COMPACT_SEARCH_SNIPPET_CHARS = 320
SEARCH_SUMMARY_CHARS = 900
COMPACT_SEARCH_SUMMARY_CHARS = 420

EVENT_RESULT_ITEM_LIMIT = 12
COMPACT_EVENT_RESULT_ITEM_LIMIT = 6
EVENT_SUMMARY_CHARS = 1600
COMPACT_EVENT_SUMMARY_CHARS = 600
DETAILED_EVENT_SUMMARY_CHARS = 6000
COMPACT_DETAILED_EVENT_SUMMARY_CHARS = 1800

DOCUMENT_PREVIEW_CHARS = 8000
COMPACT_DOCUMENT_PREVIEW_CHARS = 2400
SUMMARY_RESULT_CHARS = 4000
COMPACT_SUMMARY_RESULT_CHARS = 1800
SUMMARY_SOURCE_ITEM_LIMIT = 12
COMPACT_SUMMARY_SOURCE_ITEM_LIMIT = 6

class ToolExecutionCoordinator:
    """Execute tool calls with guardrails, validation, and state bookkeeping."""

    def __init__(self, controller: Any):
        self.controller = controller

    async def handle_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        state: AgentState,
        messages: list[dict[str, Any]],
        question: str,
        search_limit: int,
        run_id: str,
        user_email: str | None = None,
        conversation_history: list[dict[str, str]] | None = None,
    ) -> None:
        """Handle a batch of tool calls and append tool results to messages."""
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": tool_calls,
            }
        )

        for can_parallelize, batch in self._build_execution_batches(tool_calls):
            if can_parallelize and len(batch) > 1:
                trace.trace_decision(
                    "Parallel tool batch",
                    "Independent read-only tools",
                    {"count": len(batch)},
                )
                batch_results = await asyncio.gather(
                    *[
                        self.execute_tool_call(
                            call=call,
                            state=state,
                            question=question,
                            search_limit=search_limit,
                            run_id=run_id,
                            user_email=user_email,
                            conversation_history=conversation_history,
                            allow_parallel_execution=True,
                        )
                        for call in batch
                    ]
                )
                for call, result in zip(batch, batch_results):
                    function = call.get("function", {})
                    tool_name = str(function.get("name") or "").strip()
                    args = self._extract_call_arguments(call)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "content": json.dumps(
                                self.build_tool_message_payload(
                                    tool_name,
                                    result,
                                    args=args if isinstance(args, dict) else None,
                                    messages=messages,
                                ),
                                ensure_ascii=False,
                                default=str,
                            ),
                        }
                    )
                continue

            for call in batch:
                function = call.get("function", {})
                tool_name = str(function.get("name") or "").strip()
                result = await self.execute_tool_call(
                    call=call,
                    state=state,
                    question=question,
                    search_limit=search_limit,
                    run_id=run_id,
                    user_email=user_email,
                    conversation_history=conversation_history,
                )
                args = self._extract_call_arguments(call)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(
                            self.build_tool_message_payload(
                                tool_name,
                                result,
                                args=args if isinstance(args, dict) else None,
                                messages=messages,
                            ),
                            ensure_ascii=False,
                            default=str,
                        ),
                    }
                )

    @traced_tool_call
    async def execute_tool_call(
        self,
        call: dict[str, Any],
        state: AgentState,
        question: str,
        search_limit: int,
        run_id: str,
        user_email: str | None = None,
        conversation_history: list[dict[str, str]] | None = None,
        allow_parallel_execution: bool = False,
    ) -> dict[str, Any]:
        """Execute a single tool call with validation."""
        func = call.get("function", {})
        tool_name = func.get("name", "")
        raw_args = func.get("arguments", "{}")
        call_id = call.get("id", "unknown")
        from voice_context import tool_allowed

        if not tool_allowed(tool_name):
            return {"error": "Device actions require a single supported glasses command. Ask the user to clarify and say it again."}

        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except json.JSONDecodeError:
            error_message = (
                "Invalid visual inspection arguments."
                if tool_name == "visual_inspect"
                else f"Invalid JSON arguments: {raw_args}"
            )
            trace.trace_tool_error(tool_name, error_message)
            return self._finalize_early_tool_result(
                tool_name=tool_name, args={}, result={"error": error_message}, state=state,
                run_id=run_id, call_id=call_id, default_summary="Invalid JSON arguments",
            )

        if not isinstance(args, dict):
            return self._finalize_early_tool_result(
                tool_name=tool_name, args={}, result={"error": "Arguments must be a JSON object"},
                state=state, run_id=run_id, call_id=call_id, default_summary="Invalid arguments",
            )
        if isinstance(args, dict):
            args = {key: value for key, value in args.items() if value is not None}
            args = self._repair_reference_ids(args=args, state=state)

        observed_args = self._safe_observability_args(tool_name, args)
        trace.trace_tool_call_start(tool_name, observed_args)
        trace.trace_tool_lifecycle_start(tool_name, call_id, observed_args)

        if tool_name in {"web_search", "fetch_web_page"}:
            requirements = self.controller._inspect_evidence_requirements(state)
            if requirements["required"] and "Inspect linked participants" not in requirements["completed"]:
                return self._finalize_early_tool_result(
                    tool_name=tool_name, args=args, state=state, run_id=run_id, call_id=call_id,
                    result={"error": requirements["missing"][0], "_prerequisite_blocked": True,
                            "_validation": {"status": "needs_more_tools", "suggested_tools": ["get_events"]}},
                    default_summary="Personal evidence required before external research",
                )
        if tool_name == "resolve_contacts":
            blocked_result = self.controller._block_redundant_contact_resolution(state, args)
            if blocked_result is not None:
                return self._finalize_early_tool_result(
                    tool_name=tool_name,
                    args=args,
                    result=blocked_result,
                    state=state,
                    run_id=run_id,
                    call_id=call_id,
                    default_summary="Blocked redundant contact resolution",
                )

        if tool_name == "search_memories":
            args, preempt_result = self.controller._prepare_memory_search_arguments(
                args=args,
                state=state,
                question=question,
                user_email=user_email,
                conversation_history=conversation_history,
            )
            trace.trace_tool_args_normalized(tool_name, args)
            if preempt_result is not None:
                prompt = ""
                need_user_input = extract_need_user_input(
                    preempt_result,
                    default_source=tool_name,
                )
                if need_user_input:
                    prompt = str(need_user_input.get("prompt") or "").strip()
                if prompt:
                    state.add_question(prompt)
                return self._finalize_early_tool_result(
                    tool_name=tool_name,
                    args=args,
                    result=preempt_result,
                    state=state,
                    run_id=run_id,
                    call_id=call_id,
                    default_summary="Preempted for clarification",
                )

            blocked_search = self.controller._block_redundant_memory_search(state, args)
            if blocked_search is not None:
                return self._finalize_early_tool_result(
                    tool_name=tool_name,
                    args=args,
                    result=blocked_search,
                    state=state,
                    run_id=run_id,
                    call_id=call_id,
                    default_summary="Blocked redundant memory search",
                )
        elif tool_name == "get_events":
            args, preempt_result = self.controller._prepare_get_events_arguments(
                args=args,
                state=state,
                question=question,
                user_email=user_email,
                conversation_history=conversation_history,
            )
            trace.trace_tool_args_normalized(tool_name, args)
            if preempt_result is not None:
                prompt = ""
                need_user_input = extract_need_user_input(
                    preempt_result,
                    default_source=tool_name,
                )
                if need_user_input:
                    prompt = str(need_user_input.get("prompt") or "").strip()
                if prompt:
                    state.add_question(prompt)
                return self._finalize_early_tool_result(
                    tool_name=tool_name,
                    args=args,
                    result=preempt_result,
                    state=state,
                    run_id=run_id,
                    call_id=call_id,
                    default_summary="Preempted for clarification",
                )

        if self.controller.config.enable_validation:
            trace.trace_pre_validation_start(tool_name)
            validation, normalized_args = self.controller.pre_validator.validate_and_normalize(
                tool_name,
                args,
            )
            if not validation.valid:
                state.repair_count += 1
                trace.trace_pre_validation_fail(
                    tool_name,
                    validation.errors,
                    state.repair_count,
                )
                self.controller.logger.log_tool_call(
                    run_id,
                    state.step_count,
                    tool_name,
                    self._safe_observability_args(tool_name, args),
                    pre_validation_passed=False,
                    validation_errors=validation.errors,
                    repair_attempt=state.repair_count,
                )
                feedback = validation.to_feedback()
                feedback["_validation"] = {"status": "failed", "suggested_tools": [tool_name]}
                return self._finalize_early_tool_result(
                    tool_name=tool_name, args=args, result=feedback, state=state,
                    run_id=run_id, call_id=call_id, default_summary="Arguments rejected before execution",
                )
            if isinstance(normalized_args, dict):
                args = normalized_args
                args = self._repair_reference_ids(args=args, state=state)
            trace.trace_pre_validation_pass(tool_name)

        blocked_repeat = self._block_redundant_tool_execution(
            state=state,
            tool_name=tool_name,
            args=args,
        )
        if blocked_repeat is not None:
            return self._finalize_early_tool_result(
                tool_name=tool_name,
                args=args,
                result=blocked_repeat,
                state=state,
                run_id=run_id,
                call_id=call_id,
                default_summary="Reused previous equivalent tool result",
            )

        step_start = perf_counter()
        if (allow_parallel_execution and self._is_parallel_safe_tool(tool_name)) or tool_name == "visual_inspect":
            result = await asyncio.to_thread(
                self.controller._execute_handler,
                tool_name,
                args,
                state,
                question,
                search_limit,
                user_email,
                conversation_history,
            )
        else:
            result = self.controller._execute_handler(
                tool_name=tool_name,
                args=args,
                state=state,
                question=question,
                search_limit=search_limit,
                user_email=user_email,
                conversation_history=conversation_history,
            )
        duration_ms = (perf_counter() - step_start) * 1000

        if tool_name in {"web_search", "fetch_web_page"}:
            requirements = self.controller._inspect_evidence_requirements(state)
            if requirements["required"] and "Inspect linked participants" not in requirements["completed"]:
                return self._finalize_early_tool_result(
                    tool_name=tool_name, args=args, state=state, run_id=run_id, call_id=call_id,
                    result={"error": requirements["missing"][0], "_prerequisite_blocked": True,
                            "_validation": {"status": "needs_more_tools", "suggested_tools": ["get_events"]}},
                    default_summary="Personal evidence required before external research",
                )
        if tool_name == "resolve_contacts":
            self.controller._update_contact_resolution_state(state, args, result)
            self._track_resolved_contact_candidates(state, args, result)
        elif tool_name == "search_memories":
            self._track_information_candidates_from_search(state, args, result)
        elif tool_name == "get_document":
            self._mark_document_candidate_inspected(state, args, result)
        elif tool_name == "get_events":
            self._mark_event_candidates_inspected(state, result)
        elif tool_name == "lookup_contact":
            self._track_contact_candidates(state, result)
        elif tool_name == "lookup_places":
            self._track_place_candidates(state, result)
        elif tool_name == "lookup_contact_places":
            self._track_contact_place_candidates(state, result)
        elif tool_name == "lookup_place_contacts":
            self._track_place_contact_candidates(state, result)

        success = "error" not in result and result.get("success") is not False
        from source_inspection import contains_media_evidence
        private_media = contains_media_evidence(result)
        if private_media:
            result_summary = "Media evidence retrieved"
        elif tool_name == "visual_inspect":
            result_summary = self._safe_visual_result_summary(result)
        else:
            result_summary = self._summarize_result(result, success=success)
        trace.trace_tool_execution_result(tool_name, duration_ms, success, result_summary)
        trace.trace_tool_lifecycle_end(tool_name, call_id, success, duration_ms, result_summary)
        if not success:
            trace.trace_tool_error(tool_name, "[redacted]" if private_media else result.get("error", "Unknown error"))

        record = ToolCallRecord(
            tool_name=tool_name,
            arguments=(
                self._safe_observability_args(tool_name, args)
                if tool_name == "visual_inspect"
                else args
            ),
            result=(
                self._safe_visual_result_record(result)
                if tool_name == "visual_inspect"
                else result
            ),
            duration_ms=duration_ms,
            success=success,
            error=result.get("error"),
            repeat_fingerprint=self._visual_fingerprint(tool_name, args),
        )
        state.record_tool_call(record)
        self.controller.logger.log_tool_call(
            run_id,
            state.step_count,
            tool_name,
            self._safe_observability_args(tool_name, args),
            duration_ms=duration_ms,
            result=(
                self._safe_visual_result_record(result)
                if tool_name == "visual_inspect"
                else {"success": success, "media_evidence": "[redacted]"} if private_media else result
            ),
        )

        if self.controller.config.enable_validation:
            from tools.validators.post_execution import GoalCoverage

            trace.trace_post_validation_start(tool_name)
            post_result = self.controller.post_validator.validate(
                tool_name,
                args,
                result,
                state.goal,
                state.known_facts,
            )

            trace.trace_post_validation_result(
                tool_name,
                coverage=post_result.coverage.value if post_result.coverage else "unknown",
                passed=post_result.coverage != GoalCoverage.FAILED,
                reason="[redacted]" if private_media else post_result.reason,
                suggested_tools=post_result.suggested_next_tools,
            )
            self.controller.logger.log_validation_result(
                validation_type="Post-execution",
                passed=post_result.coverage != GoalCoverage.FAILED,
                coverage=post_result.coverage.value if post_result.coverage else None,
                reason="[redacted]" if private_media else post_result.reason,
                suggested_tools=post_result.suggested_next_tools,
            )

            if post_result.suggested_next_tools:
                result.setdefault("_validation", {})["suggested_tools"] = post_result.suggested_next_tools
            for fact in post_result.extracted_facts:
                state.add_fact(fact)
                trace.trace_fact_extracted("[redacted]" if private_media else fact)
                self.controller.logger.log_state_update("Fact added", "[redacted]" if private_media else fact)

            if post_result.coverage == GoalCoverage.FAILED:
                guidance = self.get_failure_guidance(tool_name, result, post_result)
                trace.trace_decision(
                    "Tool call failed - injecting recovery guidance",
                    "[redacted]" if private_media else post_result.reason,
                    {
                        "guidance": "[redacted]" if private_media else guidance[:100] + "..." if len(guidance) > 100 else guidance
                    },
                )
                result["_validation"] = {
                    "status": "failed",
                    "reason": post_result.reason,
                    "guidance": guidance,
                }
                if post_result.suggested_next_tools:
                    result["_validation"]["suggested_tools"] = post_result.suggested_next_tools
                state.add_fact(f"Tool {tool_name} failed: {post_result.reason}")
            elif post_result.coverage == GoalCoverage.NEED_USER_INPUT:
                clarification_prompt = post_result.reason.strip()
                if clarification_prompt:
                    state.add_question(clarification_prompt)
                    state.add_fact("User clarification required before continuing")
                    result.setdefault("_validation", {})
                    result["_validation"]["status"] = "need_user_input"
                    result["_validation"]["reason"] = clarification_prompt
            elif post_result.coverage == GoalCoverage.SATISFIED:
                result["_validation"] = {
                    "status": "satisfied",
                    "reason": post_result.reason,
                }

        if success:
            evidence = self.get_completion_evidence(tool_name, args, result)
            if evidence:
                state.add_completion_evidence(evidence)
            self._remember_episode_from_tool_result(
                state=state,
                tool_name=tool_name,
                args=args,
                result=result,
                summary=result_summary,
            )

        return result

    def _build_execution_batches(
        self,
        tool_calls: list[dict[str, Any]],
    ) -> list[tuple[bool, list[dict[str, Any]]]]:
        """Build dependency-aware tool batches for sequential/parallel execution."""
        batches: list[tuple[bool, list[dict[str, Any]]]] = []
        current_parallel_batch: list[dict[str, Any]] = []

        for call in tool_calls:
            if self._is_parallelizable_call(call):
                current_parallel_batch.append(call)
                continue

            if current_parallel_batch:
                batches.append((True, current_parallel_batch))
                current_parallel_batch = []
            batches.append((False, [call]))

        if current_parallel_batch:
            batches.append((True, current_parallel_batch))

        return batches

    def _is_parallelizable_call(self, call: dict[str, Any]) -> bool:
        function = call.get("function", {})
        tool_name = str(function.get("name") or "").strip()
        return self._is_parallel_safe_tool(tool_name)

    def _is_parallel_safe_tool(self, tool_name: str) -> bool:
        return tool_name in PARALLEL_SAFE_TOOLS

    def _block_redundant_tool_execution(
        self,
        *,
        state: AgentState,
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Block equivalent repeated read-only calls and reuse prior result."""
        if tool_name not in DEDUPLICATION_SAFE_TOOLS:
            return None

        current_signature = self._tool_call_signature(state=state, tool_name=tool_name, args=args)

        for previous in reversed(state.tool_calls):
            if previous.tool_name != tool_name:
                continue
            if not previous.success:
                continue
            previous_signature = self._tool_call_signature(
                state=state,
                tool_name=tool_name,
                args=previous.arguments,
            )
            previous_result = dict(previous.result or {})
            if previous_signature != current_signature:
                if tool_name != "get_events" or args.get("action") != "by_ids" or not args.get("event_ids"):
                    continue
                # A subset of an inspected batch can reuse the same detail, including photos.
                # A passage or offset changes the requested content and must reach the handler.
                if ({k: v for k, v in args.items() if k != "event_ids"}
                        != {k: v for k, v in previous.arguments.items() if k != "event_ids"}):
                    continue
                cached = {event.get("id"): event for event in previous_result.get("events", [])}
                if not all(key in cached for key in args["event_ids"]):
                    continue
                events = [cached[key] for key in dict.fromkeys(args["event_ids"])]
                previous_result = {"events": events, "count": len(events)}

            if not previous_result:
                continue

            no_progress_message = (
                "Equivalent tool call already executed. "
                "Reuse previous evidence or switch to a different retrieval step."
            )

            if tool_name == "get_events" and args.get("action") == "by_ids":
                no_progress_message = ("These meeting records were already retrieved. Continue a shortened summary "
                                       "with passage='summary' and next_offset, or read passage='transcript' for original wording.")
            previous_meta_raw = previous_result.get("_meta")
            previous_meta = previous_meta_raw if isinstance(previous_meta_raw, dict) else {}

            deduped_result = dict(previous_result)
            deduped_result["status"] = "no_progress"
            deduped_result["message"] = no_progress_message
            deduped_meta = dict(previous_meta)
            deduped_meta["deduplicated"] = True
            deduped_meta["reused_tool"] = tool_name
            deduped_result["_meta"] = deduped_meta
            return deduped_result

        return None

    def _tool_call_signature(
        self,
        *,
        state: AgentState,
        tool_name: str,
        args: dict[str, Any],
    ) -> str:
        """Compute stable signature for dedupe comparisons."""
        canonical_args = self._canonicalize_for_signature(args)
        payload = {
            "tool": tool_name,
            "args": canonical_args,
            "intent": state.intent,
            "goal_hash": hashlib.sha1(str(state.goal or "").encode("utf-8")).hexdigest()[:12],
        }
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha1(serialized.encode("utf-8")).hexdigest()

    def _canonicalize_for_signature(self, value: Any, key: str = "") -> Any:
        """Normalize values to reduce non-semantic signature drift."""
        if isinstance(value, dict):
            return {
                str(k): self._canonicalize_for_signature(v, str(k))
                for k, v in sorted(value.items(), key=lambda item: str(item[0]))
            }

        if isinstance(value, list):
            normalized_items = [self._canonicalize_for_signature(item, key) for item in value]
            if key in _SET_LIKE_ARG_KEYS and all(isinstance(item, str) for item in normalized_items):
                return sorted(dict.fromkeys(item.strip() for item in normalized_items if item.strip()))
            return normalized_items

        if isinstance(value, str):
            text = value.strip()
            if key == "query":
                return " ".join(text.lower().split())
            return text

        return value

    def _remember_episode_from_tool_result(
        self,
        *,
        state: AgentState,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        summary: str,
    ) -> None:
        """Persist a compact episode for future salience hints and verifier context."""
        salience = 0.35
        if tool_name in {"get_document", "get_events"}:
            salience = 0.75
        elif tool_name in {"search_memories", "web_search"}:
            salience = 0.55
        if int(result.get("count", 0) or 0) >= 3:
            salience += 0.1
        state.remember_episode(
            summary=summary,
            source_tool=tool_name,
            salience=min(1.0, salience),
            related_query=str(args.get("query") or "").strip(),
        )

    def _repair_reference_ids(
        self,
        *,
        args: dict[str, Any],
        state: AgentState,
    ) -> dict[str, Any]:
        """Repair shortened/ellipsized ids across generic *_id and *_ids arguments."""
        repaired_args = dict(args)
        repairs: list[tuple[str, str, str]] = []

        for key, value in list(repaired_args.items()):
            if not isinstance(key, str):
                continue
            if key.endswith("_id") and isinstance(value, str):
                repaired_value = self._resolve_reference_id(value, state=state)
                if repaired_value and repaired_value != value:
                    repaired_args[key] = repaired_value
                    repairs.append((key, value, repaired_value))
                continue
            if key.endswith("_ids") and isinstance(value, list):
                repaired_list: list[Any] = []
                changed = False
                for item in value:
                    if isinstance(item, str):
                        repaired_item = self._resolve_reference_id(item, state=state)
                        if repaired_item and repaired_item != item:
                            repaired_list.append(repaired_item)
                            repairs.append((key, item, repaired_item))
                            changed = True
                            continue
                    repaired_list.append(item)
                if changed:
                    repaired_args[key] = repaired_list

        if repairs:
            preview = [f"{key}: {old} -> {new}" for key, old, new in repairs[:3]]
            trace.trace_decision(
                "Repaired shortened id references",
                "Matched against remembered candidates and prior tool results",
                {"repairs": preview},
            )

        return repaired_args

    def _resolve_reference_id(
        self,
        raw_id: str,
        *,
        state: AgentState,
    ) -> str | None:
        text = str(raw_id or "").strip()
        if not text:
            return None
        if "..." not in text:
            return text

        prefix = text.split("...", 1)[0].strip()
        if not prefix:
            return text

        matches: list[str] = []
        for candidate in state.information_candidates:
            if not isinstance(candidate, dict):
                continue
            candidate_id = str(candidate.get("candidate_id") or "").strip()
            if candidate_id.startswith(prefix):
                matches.append(candidate_id)

        if not matches:
            for previous in reversed(state.tool_calls):
                previous_result = previous.result or {}
                for candidate_id in self._collect_ids_from_result(previous_result):
                    if candidate_id.startswith(prefix):
                        matches.append(candidate_id)

        unique_matches = list(dict.fromkeys(match for match in matches if match))
        if len(unique_matches) == 1:
            return unique_matches[0]
        return text

    def _collect_ids_from_result(self, result: dict[str, Any]) -> list[str]:
        """Collect id-like values from prior tool results for generic repair."""
        collected: list[str] = []

        def _walk(value: Any) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if (isinstance(key, str) and key.endswith("_id") and isinstance(item, str)) or (key == "id" and isinstance(item, str)):
                        text = item.strip()
                        if text:
                            collected.append(text)
                    else:
                        _walk(item)
                return
            if isinstance(value, list):
                for item in value:
                    _walk(item)

        _walk(result)
        return list(dict.fromkeys(collected))

    def execute_handler(
        self,
        tool_name: str,
        args: dict[str, Any],
        state: AgentState,
        question: str,
        search_limit: int,
        user_email: str | None = None,
        conversation_history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Execute tool handler."""
        from tools.handlers import get_handler
        from voice_context import tool_allowed

        if not tool_allowed(tool_name):
            return {"error": "Device actions require a single supported glasses command."}

        handler = get_handler(tool_name)
        if not handler:
            return {"error": f"Unknown tool: {tool_name}"}

        try:
            return handler(
                args,
                state=state,
                question=question,
                search_limit=search_limit,
                user_email=user_email,
                conversation_history=conversation_history,
            )
        except Exception as e:
            logger.exception("[controller] Tool execution error: %s", e)
            return {"error": str(e)}

    def get_completion_evidence(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> str | None:
        """Generate completion evidence string for successful tool execution."""
        if tool_name == "home_assistant":
            action = str(args.get("action") or "").strip()
            parsed_action = HomeAssistantAction.from_value(action)
            if parsed_action is HomeAssistantAction.LIST_TOOLS:
                return None
            if parsed_action is HomeAssistantAction.CALL_TOOL:
                return f"Executed HA tool: {args.get('tool_name', 'unknown')}"

        if tool_name in ("search_graph", "search_memories", "search_current_chat", "get_events", "web_search"):
            count = result.get("count", 0)
            if count > 0:
                return f"{tool_name}: found {count} results"
            rows = result.get("rows") or result.get("results") or result.get("events", [])
            if rows:
                return f"{tool_name}: retrieved {len(rows)} items"
            return None

        if tool_name == "read_current_chat_message":
            message = result.get("message") or {}
            return "Retrieved original chat passage" if message.get("content") else None

        if tool_name == "get_project":
            project = result.get("project")
            return f"Retrieved project: {project['title']}" if project else None

        if tool_name == "get_document":
            doc = result.get("document")
            if doc:
                return f"Retrieved document: {doc.get('title', 'untitled')}"
            return None

        if tool_name == "visual_inspect":
            pages = result.get("pages_inspected") or []
            return f"Inspected visual evidence on {len(pages)} page(s)"

        if tool_name == "summarize_memories":
            summary = str(result.get("summary") or "").strip()
            count = int(result.get("count", 0) or 0)
            if summary:
                return f"summarize_memories: synthesized recap from {count} items"
            return None

        if tool_name == "resolve_contacts":
            status = ToolStatus.from_value(result.get("status"))
            resolved = len(result.get("resolved_contacts", []))
            if status is ToolStatus.SUCCESS and resolved > 0:
                return f"Resolved {resolved} contacts from natural language"
            return None

        return f"Executed {tool_name}"

    def get_failure_guidance(
        self,
        tool_name: str,
        result: dict[str, Any],
        post_result: Any,
    ) -> str:
        """Generate guidance message for failed tool calls."""
        if tool_name == "home_assistant":
            error = str(result.get("error") or "")
            if "not found" in error.lower() or "unknown" in error.lower():
                return (
                    "The Home Assistant tool call failed because the tool name was not recognized. "
                    "You MUST call home_assistant with action='list_tools' FIRST to discover "
                    "the actual available tool names for this installation. Do NOT guess tool names."
                )
            return (
                "The Home Assistant call failed. Review the error and try again with "
                "corrected arguments. If unsure, call action='list_tools' to see available tools."
            )

        return f"Tool '{tool_name}' failed: {post_result.reason}. Review and retry with corrected parameters."

    def _finalize_early_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        state: AgentState,
        run_id: str,
        call_id: str,
        default_summary: str,
    ) -> dict[str, Any]:
        """Finalize an early-return tool result while preserving bookkeeping."""
        duration_ms = 0.0
        success = "error" not in result and result.get("success") is not False
        need_user_input = extract_need_user_input(result, default_source=tool_name)
        result_summary = (
            result.get("message") or (need_user_input or {}).get("prompt") or default_summary
        )
        trace.trace_tool_execution_result(tool_name, duration_ms, success, result_summary)
        trace.trace_tool_lifecycle_end(tool_name, call_id, success, duration_ms, result_summary)

        safe_args = self._safe_observability_args(tool_name, args)
        safe_result = self._safe_visual_result_record(result) if tool_name == "visual_inspect" else result
        record = ToolCallRecord(
            tool_name=tool_name,
            arguments=safe_args,
            result=safe_result,
            duration_ms=duration_ms,
            success=success,
            error=result.get("error"),
            repeat_fingerprint=self._visual_fingerprint(tool_name, args),
        )
        state.record_tool_call(record)
        self.controller.logger.log_tool_call(
            run_id,
            state.step_count,
            tool_name,
            safe_args,
            duration_ms=duration_ms,
            result=safe_result,
        )
        return result

    def _summarize_result(self, result: dict[str, Any], success: bool) -> str:
        """Build a short, stable summary used in tracing."""
        if result.get("error"):
            return f"Error: {result.get('error')}"
        representative = self._representative_titles(result)
        if "count" in result:
            count_summary = f"{result['count']} items"
            return f"{count_summary}: {representative}" if representative else count_summary
        if "tools" in result:
            return f"Listed {len(result['tools'])} tools"
        if "rows" in result:
            return f"{len(result['rows'])} rows"
        if "results" in result:
            results_summary = f"{len(result['results'])} results"
            return f"{results_summary}: {representative}" if representative else results_summary
        return "OK" if success else "Failed"

    @staticmethod
    def _visual_fingerprint(tool_name: str, args: dict[str, Any]) -> bytes | None:
        if tool_name == "visual_inspect":
            canonical_args = json.dumps(args, sort_keys=True, default=str).encode()
            return hashlib.blake2b(canonical_args, key=_VISUAL_FINGERPRINT_KEY, digest_size=16).digest()
        return None

    @staticmethod
    def _safe_observability_args(tool_name: str, args: Any) -> Any:
        if tool_name != "visual_inspect" or not isinstance(args, dict):
            return args
        question = str(args.get("question") or "")
        source = str(args.get("source") or "")
        return {
            "source_type": args.get("source_type"),
            "source": "[redacted]" if source else None,
            "source_length": len(source),
            "question": "[redacted]" if question else None,
            "question_length": len(question),
            "mime_type": args.get("mime_type"),
            "pages": args.get("pages"),
            "include_people_matching": bool(args.get("include_people_matching")),
        }

    @staticmethod
    def _safe_visual_result_record(result: dict[str, Any]) -> dict[str, Any]:
        source = result.get("source")
        return {
            "success": bool(result.get("success")),
            "pages_inspected": result.get("pages_inspected") or [],
            "source_type": source.get("mime_type") if isinstance(source, dict) else None,
            "has_description": bool(result.get("description")),
            "people_match_count": len(result.get("people_matches") or []),
        }

    @staticmethod
    def _safe_visual_result_summary(result: dict[str, Any]) -> str:
        page_count = len(result.get("pages_inspected") or [])
        match_count = len(result.get("people_matches") or [])
        suffix = f", {match_count} Immich match(es)" if "people_matches" in result else ""
        return f"Visual inspection complete: {page_count} page(s){suffix}"

    def build_tool_message_payload(
        self,
        tool_name: str,
        result: dict[str, Any],
        *,
        args: dict[str, Any] | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build a budget-aware tool payload for LLM context."""
        def inspected(payload):
            from graph_request_context import request_viewer
            from source_inspection import SourceContext, inspect_source

            owner = request_viewer.get()
            if owner:
                contract = self.controller.tool_registry.get_contract(tool_name)
                if contract and "read_only" in contract.constraints:
                    inspect_source(SourceContext(owner, tool_name, tool_name, "tool_result"),
                                   json.dumps(payload, ensure_ascii=False, default=str))
            return payload

        if not isinstance(result, dict):
            return inspected({"result": str(result)})

        sanitized_result = dict(result)
        sanitized_result.pop("_executed_args", None)

        if tool_name == "lookup_contact" and sanitized_result.get("found"):
            return inspected(self._bound_contact_lookup(sanitized_result))

        if self._should_preserve_raw_tool_result(sanitized_result):
            return inspected(sanitized_result)

        if self._should_keep_raw_tool_result(
            tool_name,
            args=args or {},
            result=sanitized_result,
            messages=messages or [],
        ):
            return inspected(sanitized_result)

        compact_payload = self._compact_tool_result(
            tool_name,
            sanitized_result,
            args=args or {},
            aggressive=False,
        )
        if not self._tool_payload_exceeds_cap(compact_payload, MAX_COMPACT_TOOL_PAYLOAD_CHARS):
            return inspected(compact_payload)

        return inspected(self._compact_tool_result(
            tool_name,
            sanitized_result,
            args=args or {},
            aggressive=True,
        ))

    def _should_preserve_raw_tool_result(self, result: dict[str, Any]) -> bool:
        """Keep validation and execution failures intact for model-visible repair."""
        from llm_context import has_protected_tool_feedback

        return has_protected_tool_feedback(result)

    @staticmethod
    def _bound_contact_lookup(result: dict[str, Any]) -> dict[str, Any]:
        """Bound contact evidence before it reaches the next model request."""
        def fields(row, names, text_limit=300):
            return {
                name: value.isoformat() if isinstance(value, date) else (
                    value[:text_limit] if isinstance(value, str) else value
                )
                for name in names
                if isinstance(value := row.get(name), (str, bool, int, float, date))
            }

        def profile(row):
            projected = fields(row, (
                "contact_id", "display_name", "birthday", "comments", "match_score", "match_reason",
            ), text_limit=600)
            for key in ("aliases", "emails", "phones", "tags", "links"):
                if values := row.get(key):
                    projected[key] = [value[:300] for value in values[:5] if isinstance(value, str)]
            return projected

        def relationship(row):
            edge = fields(row, (
                "contact_id", "contact_name", "type", "other_type", "relationship_id", "direction",
            ))
            if isinstance(related := row.get("related_contact"), dict):
                edge["related_contact"] = profile(related)
            return edge

        def contact(row):
            projected = profile(row)
            if edges := row.get("relationships"):
                projected["relationships"] = [relationship(edge) for edge in edges[:8]]
                projected["relationship_count"] = len(edges)
            return projected

        payload = fields(result, ("action", "query", "found", "count", "relationship_count"))
        for key in ("contact", "primary_contact"):
            if isinstance(row := result.get(key), dict):
                projected = contact(row)
                if len(json.dumps(projected, ensure_ascii=False).encode()) > CONTACT_LOOKUP_PAYLOAD_BYTES // 2:
                    projected = fields(projected, ("contact_id", "display_name", "match_score", "birthday"))
                payload[key] = projected
        if filters := result.get("filter_applied"):
            payload["filter_applied"] = [value[:80] for value in filters[:10]]
        if result.get("_validation"):
            payload["_validation"] = result["_validation"]

        for key, project in (("contacts", contact), ("relationships", relationship), ("related_contacts", relationship)):
            if not isinstance(rows := result.get(key), list):
                continue
            projected_rows = []
            payload[key] = projected_rows
            remaining = CONTACT_LOOKUP_PAYLOAD_BYTES - len(json.dumps(payload, ensure_ascii=False).encode()) - 32
            for index, row in enumerate(rows):
                # Reserve room for identities and relationship labels later in the result.
                projected = project(row)
                size = len(json.dumps(projected, ensure_ascii=False).encode())
                if size > remaining // min(len(rows) - index, 30):
                    brief = fields(projected, (
                        "contact_id", "display_name", "match_score", "contact_name", "type", "other_type",
                        "relationship_count",
                    ))
                    if edges := projected.get("relationships"):
                        brief["relationships"] = [
                            fields(edge, ("contact_id", "contact_name", "type", "other_type"))
                            for edge in edges[:3]
                        ]
                    projected = brief
                    size = len(json.dumps(projected, ensure_ascii=False).encode())
                if size + 2 > remaining:
                    payload["has_more"] = True
                    break
                projected_rows.append(projected)
                remaining -= size + 2
        return payload

    def _compact_search_memories_result(
        self,
        result: dict[str, Any],
        *,
        aggressive: bool,
    ) -> dict[str, Any]:
        rows = result.get("results")
        if not isinstance(rows, list):
            return result

        compact_rows: list[dict[str, Any]] = []
        row_limit = COMPACT_SEARCH_RESULT_ITEM_LIMIT if aggressive else SEARCH_RESULT_ITEM_LIMIT
        snippet_limit = COMPACT_SEARCH_SNIPPET_CHARS if aggressive else SEARCH_SNIPPET_CHARS
        summary_limit = COMPACT_SEARCH_SUMMARY_CHARS if aggressive else SEARCH_SUMMARY_CHARS
        for row_obj in rows[:row_limit]:
            row = row_obj if isinstance(row_obj, dict) else None
            if not isinstance(row, dict):
                continue
            compact_row: dict[str, Any] = {
                "id": row.get("id"),
                "kind": row.get("kind"),
                "title": row.get("title"),
                "score": row.get("score"),
                "document_date": row.get("document_date"),
                "start_date": row.get("start_date"),
                "end_date": row.get("end_date"),
                "tags": row.get("tags"),
                "types": row.get("types"),
            }
            if row.get("kind") in {"task", "project"}:
                for key in ("todo_id", "project_id", "node_id", "status", "due_date", "goal", "archived",
                            "created_at", "record_date", "matches", "linked_projects"):
                    if key in row:
                        compact_row[key] = row[key]
            if row.get("kind") == "knowledge":
                for key in ("knowledge_id", "statement", "subject_ref", "subjects", "category",
                            "status", "inferred", "inference_reason", "confidence", "applicable_at", "valid_from",
                            "valid_until", "evidence", "context", "updated_at", "revision"):
                    if key in row:
                        compact_row[key] = row[key]
            if row.get("kind") == "conversation":
                for key in ("thread_id", "message_id", "role", "created_at", "source_items"):
                    compact_row[key] = row.get(key)
            if row.get("kind") == "message":
                for key in ("message_id", "conversation_id", "sender_name", "sender_external_id", "provider",
                            "created_at", "outgoing", "deleted", "context", "attachments"):
                    compact_row[key] = row.get(key)
            snippet = self._truncate_text(row.get("snippet"), snippet_limit)
            summary = self._truncate_text(row.get("summary"), summary_limit)
            if snippet:
                compact_row["snippet"] = snippet
            if summary:
                compact_row["summary"] = summary
            compact_rows.append(compact_row)
        payload = {"results": compact_rows, "count": int(result.get("count", len(rows)) or 0),
                   "conversation_scope_note": result.get("conversation_scope_note")}
        if "suggested_browse" in result:
            payload["suggested_browse"] = result["suggested_browse"]
            payload["guidance"] = result["guidance"]
        if result.get("truncated_sources"):
            payload["truncated_sources"] = result["truncated_sources"]
        if "has_more" in result:
            payload["has_more"] = result["has_more"] or len(rows) > len(compact_rows)
            if payload["has_more"]:
                page_start = result.get("next_offset", result.get("offset", 0) + len(rows)) - len(rows)
                payload["next_offset"] = page_start + len(compact_rows)
        return payload

    def _compact_get_document_result(
        self,
        result: dict[str, Any],
        *,
        aggressive: bool,
    ) -> dict[str, Any]:
        document = result.get("document")
        if not isinstance(document, dict):
            return result

        raw_metadata_obj = document.get("raw_metadata")
        raw_metadata: dict[str, Any] = (
            cast(dict[str, Any], raw_metadata_obj) if isinstance(raw_metadata_obj, dict) else {}
        )
        preview_source = (
            document.get("content")
            or document.get("content_preview")
            or raw_metadata.get("content")
            or raw_metadata.get("content_english_for_embedding")
            or raw_metadata.get("original_content")
            or ""
        )

        compact_document: dict[str, Any] = {
            "document_id": document.get("document_id"),
            "title": document.get("title"),
            "tags": document.get("tags"),
            "document_date": document.get("document_date"),
            "file_name": document.get("file_name"),
            "file_mime": document.get("file_mime"),
            "file_size": document.get("file_size"),
            "snippet": self._truncate_text(
                document.get("snippet"),
                COMPACT_SEARCH_SNIPPET_CHARS if aggressive else SEARCH_SNIPPET_CHARS,
            ),
        }
        # A document page is already bounded. Its character offsets address
        # the exact returned content, including whitespace and Unicode.
        if "offset" in document and "total_chars" in document:
            for key in (
                "content", "text_source", "offset", "next_offset", "total_chars",
                "match_found", "match_offset", "updated_at",
            ):
                if key in document:
                    compact_document[key] = document[key]
            return {"document": compact_document}
        preview = self._truncate_text(
            preview_source,
            COMPACT_DOCUMENT_PREVIEW_CHARS if aggressive else DOCUMENT_PREVIEW_CHARS,
        )
        if preview:
            compact_document["content_preview"] = preview
        return {"document": compact_document}

    def _compact_get_conversation_result(
        self, result: dict[str, Any], *, aggressive: bool,
    ) -> dict[str, Any]:
        conversation = result.get("conversation")
        if not isinstance(conversation, dict):
            return result
        target_id = str(conversation.get("message_id"))
        messages = []
        for message in (conversation.get("messages") or [])[:5]:
            if not isinstance(message, dict):
                continue
            is_target = str(message.get("message_id")) == target_id
            content_limit = (
                (2400 if aggressive else 6000) if is_target else (500 if aggressive else 1000)
            )
            original = str(message.get("content") or "")
            refs = []
            for ref in (message.get("source_items") or [])[: 2 if aggressive else 3]:
                if not isinstance(ref, dict) or len(str(ref.get("entity_id") or "")) > 512:
                    continue
                refs.append(
                    {
                        "entity_type": ref.get("entity_type"),
                        "entity_id": ref.get("entity_id"),
                        "message_id": ref.get("message_id"),
                        "title": self._truncate_text(ref.get("title"), 160),
                    }
                )
            messages.append(
                {
                    "message_id": message.get("message_id"),
                    "role": message.get("role"),
                    "created_at": message.get("created_at"),
                    "content": self._truncate_text(original, content_limit),
                    "excerpted": bool(message.get("excerpted")) or len(original) > content_limit,
                    "source_items": refs,
                }
            )
        return {
            "conversation": {
                "thread_id": conversation.get("thread_id"),
                "message_id": conversation.get("message_id"),
                "title": self._truncate_text(conversation.get("title"), 200),
                "messages": messages,
            }
        }

    def _compact_get_events_result(
        self,
        result: dict[str, Any],
        *,
        args: dict[str, Any],
        aggressive: bool,
    ) -> dict[str, Any]:
        events = result.get("events", [])
        if not isinstance(events, list):
            return result

        action = str(args.get("action") or "").strip().lower()
        detail_mode = action == "by_ids"
        event_limit = (
            len(events)
            if detail_mode
            else (COMPACT_EVENT_RESULT_ITEM_LIMIT if aggressive else EVENT_RESULT_ITEM_LIMIT)
        )
        summary_limit = (
            (COMPACT_DETAILED_EVENT_SUMMARY_CHARS if aggressive else DETAILED_EVENT_SUMMARY_CHARS)
            if detail_mode
            else (COMPACT_EVENT_SUMMARY_CHARS if aggressive else EVENT_SUMMARY_CHARS)
        )

        compact_events: list[dict[str, Any]] = []
        for event in events[:event_limit]:
            if not isinstance(event, dict):
                continue
            compact_event: dict[str, Any] = {
                "id": event.get("id") or event.get("event_id"),
                "title": event.get("title"),
                "start_date": event.get("start_date"),
                "end_date": event.get("end_date"),
                "summary": self._truncate_text(event.get("summary"), summary_limit),
                "people": event.get("people") or [],
                "tags": event.get("tags"),
                "types": event.get("types"),
            }
            if "text_source" in event:
                for key in ("text_source", "content", "offset", "next_offset", "total_chars"):
                    compact_event[key] = event.get(key)
            elif detail_mode and len(event.get("summary") or "") > summary_limit:
                compact_event.update(summary=event["summary"][:summary_limit], text_source="summary",
                                     offset=0, next_offset=summary_limit, total_chars=len(event["summary"]))
            external_id = event.get("external_id")
            if external_id:
                compact_event["external_id"] = external_id
            place = event.get("place")
            if isinstance(place, dict):
                compact_event["place"] = {
                    "place_id": place.get("place_id"),
                    "name": place.get("name"),
                    "city": place.get("city"),
                }
            compact_events.append(compact_event)
        return {"events": compact_events, "count": int(result.get("count", len(events)) or 0)}

    def _compact_summarize_memories_result(
        self,
        result: dict[str, Any],
        *,
        aggressive: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "summary": self._truncate_text(
                result.get("summary"),
                COMPACT_SUMMARY_RESULT_CHARS if aggressive else SUMMARY_RESULT_CHARS,
            ),
            "focus": result.get("focus"),
            "count": int(result.get("count", 0) or 0),
        }
        source_items = result.get("source_items")
        if isinstance(source_items, list):
            payload["source_items"] = source_items[
                : COMPACT_SUMMARY_SOURCE_ITEM_LIMIT if aggressive else SUMMARY_SOURCE_ITEM_LIMIT
            ]
        events = result.get("events")
        if isinstance(events, list):
            payload["events"] = self._compact_get_events_result(
                {"events": events},
                args={"action": "by_time_span"},
                aggressive=aggressive,
            ).get("events", [])
        documents = result.get("documents")
        if isinstance(documents, list):
            payload["documents"] = [
                {
                    "id": document.get("id"),
                    "title": document.get("title"),
                    "tags": document.get("tags"),
                    "document_date": document.get("document_date"),
                    "snippet": self._truncate_text(
                        document.get("snippet"),
                        COMPACT_SEARCH_SNIPPET_CHARS if aggressive else SEARCH_SNIPPET_CHARS,
                    ),
                }
                for document in documents
                if isinstance(document, dict)
            ][:
                COMPACT_SUMMARY_SOURCE_ITEM_LIMIT if aggressive else SUMMARY_SOURCE_ITEM_LIMIT
            ]
        return payload

    def _should_keep_raw_tool_result(
        self,
        tool_name: str,
        *,
        args: dict[str, Any],
        result: dict[str, Any],
        messages: list[dict[str, Any]],
    ) -> bool:
        raw_chars = self._serialized_size(result)
        if raw_chars <= 0:
            return True
        if raw_chars <= 2_000:
            return True
        if raw_chars > MAX_RAW_TOOL_PAYLOAD_CHARS:
            return False

        message_chars = self._estimate_message_chars(messages)
        available_chars = max(
            20_000,
            ESTIMATED_PROMPT_CHAR_BUDGET - ESTIMATED_RESPONSE_CHAR_RESERVE - message_chars,
        )
        if raw_chars <= available_chars:
            return True

        detail_priority = self._tool_detail_priority(tool_name, args=args, result=result)
        return bool(detail_priority == "high" and raw_chars <= int(available_chars * 1.15))

    def _tool_payload_exceeds_cap(self, payload: dict[str, Any], cap: int) -> bool:
        return self._serialized_size(payload) > cap

    def _compact_tool_result(
        self,
        tool_name: str,
        result: dict[str, Any],
        *,
        args: dict[str, Any],
        aggressive: bool,
    ) -> dict[str, Any]:
        if tool_name == "search_memories":
            payload = self._compact_search_memories_result(result, aggressive=aggressive)
        elif tool_name == "get_document":
            payload = self._compact_get_document_result(result, aggressive=aggressive)
        elif tool_name == "get_conversation":
            payload = self._compact_get_conversation_result(result, aggressive=aggressive)
        elif tool_name == "get_message" and isinstance(result.get("conversation"), dict):
            conversation = result["conversation"]
            target = conversation.get("message_id")
            rows = []
            for row in conversation.get("messages", []):
                cap = (6000 if aggressive else 12000) if row.get("message_id") == target else 1200
                rows.append({**row, "body": self._truncate_text(row.get("body"), cap)})
            payload = {"conversation": {**conversation, "messages": rows}}
        elif tool_name == "get_events":
            payload = self._compact_get_events_result(result, args=args, aggressive=aggressive)
        elif tool_name == "summarize_memories":
            payload = self._compact_summarize_memories_result(result, aggressive=aggressive)
        else:
            payload = result
        if result.get("_validation"):
            payload = {**payload, "_validation": result["_validation"]}
        return self._annotate_budget_compaction(payload, result, aggressive=aggressive)

    def _annotate_budget_compaction(
        self,
        payload: dict[str, Any],
        raw_result: dict[str, Any],
        *,
        aggressive: bool,
    ) -> dict[str, Any]:
        if payload is raw_result:
            return payload
        compact_payload = dict(payload)
        meta_raw = compact_payload.get("_meta")
        meta = dict(meta_raw) if isinstance(meta_raw, dict) else {}
        meta["compacted_for_budget"] = True
        meta["compaction_level"] = "aggressive" if aggressive else "standard"
        meta["raw_chars"] = self._serialized_size(raw_result)
        compact_payload["_meta"] = meta
        return compact_payload

    def _tool_detail_priority(
        self,
        tool_name: str,
        *,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> str:
        if tool_name in {"get_document", "get_conversation", "get_message"}:
            return "high"
        if tool_name == "get_events" and str(args.get("action") or "").strip().lower() == "by_ids":
            return "high"
        if tool_name == "summarize_memories":
            return "medium"
        if tool_name == "get_events" and int(result.get("count", 0) or 0) <= 3:
            return "medium"
        return "low"

    def _estimate_message_chars(self, messages: list[dict[str, Any]]) -> int:
        total = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            total += len(str(message.get("role") or ""))
            content = message.get("content")
            if isinstance(content, str):
                total += len(content)
            else:
                total += len(json.dumps(content, ensure_ascii=False, default=str))
            tool_calls = message.get("tool_calls")
            if tool_calls is not None:
                total += len(json.dumps(tool_calls, ensure_ascii=False, default=str))
        return total

    def _extract_call_arguments(self, call: dict[str, Any]) -> dict[str, Any] | None:
        function = call.get("function")
        if not isinstance(function, dict):
            return None
        raw_args = function.get("arguments", {})
        if isinstance(raw_args, dict):
            return raw_args
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None
        return None

    def _serialized_size(self, value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, default=str))

    def _representative_titles(self, result: dict[str, Any]) -> str:
        items = result.get("events") or result.get("results") or result.get("rows") or []
        if not isinstance(items, list):
            return ""
        labels: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "message":
                continue
            label = str(item.get("title") or item.get("name") or "").strip()
            if not label:
                continue
            labels.append(label)
            if len(labels) >= 2:
                break
        if not labels:
            return ""
        return "; ".join(labels)

    def _track_information_candidates_from_search(
        self,
        state: AgentState,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Persist top high-signal hits from search_memories for later reuse."""
        rows = result.get("results", [])
        if not isinstance(rows, list):
            return

        query = str(args.get("query") or "").strip()
        ranked_rows = sorted(
            [row for row in rows if isinstance(row, dict)],
            key=lambda item: self._safe_score(item.get("score")),
            reverse=True,
        )
        for rank, row in enumerate(ranked_rows[:5], start=1):
            candidate_id = str(row.get("id") or "").strip()
            if not candidate_id:
                continue
            kind = self._infer_candidate_kind(row, candidate_id)
            label = (
                str(row.get("title") or "").strip()
                or self._truncate_text(row.get("statement"), 80)
                or self._truncate_text(row.get("summary"), 80)
                or self._truncate_text(row.get("snippet"), 80)
                or candidate_id
            )
            metadata = {
                "rank": rank,
                "search_query": query,
                "title": str(row.get("title") or "").strip() or None,
                "start_date": row.get("start_date"),
                "end_date": row.get("end_date"),
                "document_date": row.get("document_date"),
                "snippet": row.get("snippet"),
                "thread_id": row.get("thread_id"),
                "message_id": row.get("message_id"),
                "created_at": row.get("created_at"),
                "tags": row.get("tags") if isinstance(row.get("tags"), list) else [],
                "types": row.get("types") if isinstance(row.get("types"), list) else [],
            }
            role_hints = ["evidence_anchor"]
            if rank == 1:
                role_hints.append("primary_answer_anchor")
            if kind == "event":
                place = row.get("place") if isinstance(row.get("place"), dict) else None
                metadata["place_id"] = str((place or {}).get("place_id") or "").strip() or None
                metadata["related_contact_ids"] = self._extract_related_contact_ids(row.get("people"))
            state.remember_information_candidate(
                kind=kind,
                candidate_id=candidate_id,
                label=label,
                score=row.get("score"),
                query=query,
                source_tool="search_memories",
                metadata=metadata,
                role_hints=role_hints,
            )

    def _track_resolved_contact_candidates(
        self,
        state: AgentState,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        query = str(args.get("text") or "").strip()
        resolved_contacts = result.get("resolved_contacts", [])
        if not isinstance(resolved_contacts, list):
            return
        for index, contact in enumerate(resolved_contacts[:5], start=1):
            if not isinstance(contact, dict):
                continue
            self._remember_contact_candidate(
                state,
                contact,
                query=query,
                source_tool="resolve_contacts",
                score=max(0.0, 1.0 - (index * 0.05)),
                role_hints=["subject_entity", "context_anchor"],
                metadata={
                    "resolution_text": str(contact.get("original_text") or "").strip() or None,
                    "aliases": contact.get("aliases") if isinstance(contact.get("aliases"), list) else [],
                },
            )

    def _mark_document_candidate_inspected(
        self,
        state: AgentState,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Mark a document candidate as inspected after `get_document` succeeds."""
        document_obj = result.get("document")
        document: dict[str, Any] = (
            cast(dict[str, Any], document_obj) if isinstance(document_obj, dict) else {}
        )
        document_id = (
            str(document.get("document_id") or "").strip()
            or str(args.get("document_id") or "").strip()
        )
        if not document_id:
            return

        label = str(document.get("title") or "").strip() or document_id
        state.remember_information_candidate(
            kind="document",
            candidate_id=document_id,
            label=label,
            inspected=True,
            source_tool="get_document",
            metadata={
                "title": label,
                "document_date": document.get("document_date"),
                "file_name": document.get("file_name"),
                "tags": document.get("tags") if isinstance(document.get("tags"), list) else [],
                "snippet": document.get("snippet"),
            },
            role_hints=["evidence_anchor"],
        )

    def _mark_event_candidates_inspected(
        self,
        state: AgentState,
        result: dict[str, Any],
    ) -> None:
        """Mark event candidates as inspected after `get_events` succeeds."""
        events = result.get("events", [])
        if not isinstance(events, list):
            return
        for index, event in enumerate(events, start=1):
            if not isinstance(event, dict):
                continue
            event_id = str(event.get("id") or event.get("event_id") or "").strip()
            if not event_id:
                continue
            title = str(event.get("title") or "").strip() or event_id
            place = event.get("place") if isinstance(event.get("place"), dict) else None
            state.remember_information_candidate(
                kind="event",
                candidate_id=event_id,
                label=title,
                inspected=True,
                source_tool="get_events",
                metadata={
                    "title": title,
                    "start_date": event.get("start_date"),
                    "end_date": event.get("end_date"),
                    "tags": event.get("tags") if isinstance(event.get("tags"), list) else [],
                    "types": event.get("types") if isinstance(event.get("types"), list) else [],
                    "place_id": str((place or {}).get("place_id") or "").strip() or None,
                    "related_contact_ids": self._extract_related_contact_ids(event.get("people")),
                },
                role_hints=["evidence_anchor", *(["primary_answer_anchor"] if index == 1 else [])],
            )
            if place:
                self._remember_place_candidate(
                    state,
                    place,
                    query="",
                    source_tool="get_events",
                    role_hints=["context_anchor"],
                    metadata={"via_event_id": event_id},
                )
            for person in event.get("people") or []:
                if not isinstance(person, dict):
                    continue
                self._remember_contact_candidate(
                    state,
                    person,
                    query="",
                    source_tool="get_events",
                    role_hints=["context_anchor"],
                    metadata={"via_event_id": event_id},
                )

    def _track_contact_candidates(
        self,
        state: AgentState,
        result: dict[str, Any],
    ) -> None:
        """Track surfaced contacts from lookup contact style tools."""
        contacts = result.get("contacts", [])
        if isinstance(contacts, list):
            for index, contact in enumerate(contacts[:5], start=1):
                if not isinstance(contact, dict):
                    continue
                self._remember_contact_candidate(
                    state,
                    contact,
                    query=str(result.get("query") or "").strip(),
                    source_tool="lookup_contact",
                    score=max(0.0, 1.0 - (index * 0.05)),
                    role_hints=["subject_entity", *(["primary_answer_anchor"] if index == 1 else [])],
                )
        primary_contact = result.get("primary_contact")
        if isinstance(primary_contact, dict):
            self._remember_contact_candidate(
                state,
                primary_contact,
                query=str(result.get("query") or "").strip(),
                source_tool="lookup_contact",
                score=1.2,
                role_hints=["subject_entity", "primary_answer_anchor"],
            )

    def _track_place_candidates(
        self,
        state: AgentState,
        result: dict[str, Any],
    ) -> None:
        places = result.get("places", [])
        if not isinstance(places, list):
            return
        query = str(result.get("query") or "").strip()
        for index, place in enumerate(places[:5], start=1):
            if not isinstance(place, dict):
                continue
            self._remember_place_candidate(
                state,
                place,
                query=query,
                source_tool="lookup_places",
                score=max(0.0, 1.0 - (index * 0.05)),
                role_hints=["context_anchor", *(["primary_answer_anchor"] if index == 1 else [])],
            )

    def _track_contact_place_candidates(
        self,
        state: AgentState,
        result: dict[str, Any],
    ) -> None:
        contact = result.get("contact")
        if isinstance(contact, dict):
            self._remember_contact_candidate(
                state,
                contact,
                query=str(result.get("contact_query") or "").strip(),
                source_tool="lookup_contact_places",
                role_hints=["subject_entity"],
            )
        suggested = result.get("suggested_place")
        if isinstance(suggested, dict):
            self._remember_place_candidate(
                state,
                suggested,
                query=str(result.get("contact_query") or result.get("group_query") or "").strip(),
                source_tool="lookup_contact_places",
                score=1.1,
                role_hints=["context_anchor", "primary_answer_anchor"],
            )
        places = result.get("contact_places", [])
        if isinstance(places, list):
            for index, place in enumerate(places[:5], start=1):
                if not isinstance(place, dict):
                    continue
                self._remember_place_candidate(
                    state,
                    place,
                    query=str(result.get("contact_query") or result.get("group_query") or "").strip(),
                    source_tool="lookup_contact_places",
                    score=max(0.0, 1.0 - (index * 0.05)),
                    role_hints=["context_anchor", *(["primary_answer_anchor"] if index == 1 else [])],
                )

    def _track_place_contact_candidates(
        self,
        state: AgentState,
        result: dict[str, Any],
    ) -> None:
        place = result.get("place")
        if isinstance(place, dict):
            self._remember_place_candidate(
                state,
                place,
                query=str(result.get("place_query") or "").strip(),
                source_tool="lookup_place_contacts",
                score=1.1,
                role_hints=["context_anchor", "primary_answer_anchor"],
            )
        contacts = result.get("contacts", [])
        if not isinstance(contacts, list):
            return
        for index, contact in enumerate(contacts[:5], start=1):
            if not isinstance(contact, dict):
                continue
            self._remember_contact_candidate(
                state,
                contact,
                query=str(result.get("place_query") or "").strip(),
                source_tool="lookup_place_contacts",
                score=max(0.0, 1.0 - (index * 0.05)),
                role_hints=["subject_entity", *(["primary_answer_anchor"] if index == 1 else [])],
            )

    def _remember_contact_candidate(
        self,
        state: AgentState,
        contact: dict[str, Any],
        *,
        query: str,
        source_tool: str,
        score: Any = None,
        role_hints: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        contact_id = self._extract_contact_candidate_id(contact)
        if not contact_id:
            return
        label = self._extract_contact_label(contact, contact_id)
        candidate_metadata = {
            "display_name": str(contact.get("display_name") or contact.get("name") or "").strip() or None,
            "aliases": contact.get("aliases") if isinstance(contact.get("aliases"), list) else [],
            "emails": contact.get("emails") if isinstance(contact.get("emails"), list) else [],
        }
        if metadata:
            candidate_metadata.update({k: v for k, v in metadata.items() if v is not None})
        state.remember_information_candidate(
            kind="contact",
            candidate_id=contact_id,
            label=label,
            score=score,
            query=query,
            source_tool=source_tool,
            metadata=candidate_metadata,
            role_hints=role_hints,
        )

    def _remember_place_candidate(
        self,
        state: AgentState,
        place: dict[str, Any],
        *,
        query: str,
        source_tool: str,
        score: Any = None,
        role_hints: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        place_id = str(place.get("place_id") or "").strip()
        if not place_id:
            return
        label = str(place.get("name") or place.get("label") or "").strip() or place_id
        candidate_metadata = {
            "name": str(place.get("name") or "").strip() or None,
            "city": str(place.get("city") or "").strip() or None,
            "country": str(place.get("country") or "").strip() or None,
            "address": str(place.get("address") or "").strip() or None,
            "roles": place.get("roles") if isinstance(place.get("roles"), list) else [],
        }
        if metadata:
            candidate_metadata.update({k: v for k, v in metadata.items() if v is not None})
        state.remember_information_candidate(
            kind="place",
            candidate_id=place_id,
            label=label,
            score=score,
            query=query,
            source_tool=source_tool,
            metadata=candidate_metadata,
            role_hints=role_hints,
        )

    def _extract_contact_candidate_id(self, contact: dict[str, Any]) -> str:
        return str(contact.get("contact_id") or contact.get("id") or "").strip()

    def _extract_contact_label(self, contact: dict[str, Any], fallback_id: str) -> str:
        return str(contact.get("display_name") or contact.get("name") or "").strip() or fallback_id

    def _extract_related_contact_ids(self, people: Any) -> list[str]:
        if not isinstance(people, list):
            return []
        collected: list[str] = []
        for person in people:
            if not isinstance(person, dict):
                continue
            contact_id = self._extract_contact_candidate_id(person)
            if contact_id:
                collected.append(contact_id)
        return list(dict.fromkeys(collected))

    def _infer_candidate_kind(self, row: dict[str, Any], candidate_id: str) -> str:
        kind = str(row.get("kind") or "").strip().lower()
        if kind:
            return kind
        prefix = candidate_id.split(":", 1)[0].strip().lower()
        if prefix:
            return prefix
        return "unknown"

    def _safe_score(self, value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return -1.0

    def _truncate_text(self, value: Any, max_chars: int) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 3].rstrip() + "..."
