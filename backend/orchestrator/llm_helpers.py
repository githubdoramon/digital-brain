"""
Centralized LLM request helpers.

This module provides a unified interface for making LLM requests across the application,
ensuring consistent configuration, error handling, and response parsing.
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, Optional

import httpx
import requests

import feedback_trace
import llm_admission
from llm_config import (
    get_chat_keep_alive,
    get_ollama_api_base_url,
    is_ollama_base_url,
    resolve_chat_model,
)
from llm_context import CompactionPolicy, estimate_input, prepare_request, request_budget
from llm_policy import (
    LLMRequestRejected,
    apply_constraints,
    is_muse_glimmer,
    normalize_reasoning_effort,
    remember_constraint,
    request_rejection,
    request_timeout,
)
from observability.diagnostics import diagnostic, suppress_diagnostics
from observability.instrumentation import traced_llm_request
from observability.logger import get_runtime_logger
from time_context import model_time_message

logger = get_runtime_logger(__name__)

# LLM Configuration
LLM_BASE_URL = os.getenv("LLM_BASE_URL")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_TIMEOUT = request_timeout({})
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "3"))
LLM_RETRY_BASE_DELAY = float(os.getenv("LLM_RETRY_BASE_DELAY", "1.0"))
LLM_WARM_KEEP_ALIVE = os.getenv("LLM_WARM_KEEP_ALIVE", "15m")
LLM_WARMUP_TIMEOUT = int(os.getenv("LLM_WARMUP_TIMEOUT", "180"))
_LLM_KEEP_ALIVE_OVERRIDE: ContextVar[str | int | None] = ContextVar(
    "llm_keep_alive_override", default=None
)


@contextmanager
def use_llm_keep_alive(keep_alive: str | int | None):
    token = _LLM_KEEP_ALIVE_OVERRIDE.set(keep_alive)
    try:
        yield
    finally:
        _LLM_KEEP_ALIVE_OVERRIDE.reset(token)


class LLMUnavailableError(RuntimeError):
    """Raised when the LLM service cannot be reached on a critical path."""


class LLMStreamInterrupted(LLMUnavailableError):
    """The provider failed after opening a streaming response."""


class LLMOutputExhaustedError(RuntimeError):
    """The provider exhausted generation; partial JSON must never be salvaged."""

    code = "output_exhausted"

    def __init__(self, message="output_exhausted", *, details=None):
        super().__init__(message)
        self.details = details or {}


class LLMDegenerateOutputError(LLMOutputExhaustedError):
    """Structured generation was cancelled before it exhausted the full allowance."""

    code = "output_degenerate"

    def __init__(self, reason):
        super().__init__(reason, details={"reason": reason})


class LLMEmptyContentError(ValueError):
    """No usable answer was emitted, including reasoning-only completions."""


def _get_required_setting(name: str, fallback: str | None = None) -> str:
    """Return env setting value, raising only when an actual LLM call needs it."""
    value = os.getenv(name)
    if value is None:
        value = fallback
    normalized = str(value or "").strip()
    if not normalized:
        raise RuntimeError(f"{name} environment variable is required")
    return normalized


def _get_optional_setting(name: str, fallback: str | None = None) -> str:
    """Return env setting value if available, otherwise a normalized fallback."""
    value = os.getenv(name)
    if value is None:
        value = fallback
    return str(value or "").strip()


def get_llm_headers() -> dict[str, str]:
    """
    Get standard headers for LLM API requests.

    Returns:
        Dict with Content-Type and optional Authorization headers
    """
    headers = {"Content-Type": "application/json"}
    api_key = _get_optional_setting("LLM_API_KEY", LLM_API_KEY)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _maybe_attach_keep_alive(payload: dict[str, Any]) -> None:
    base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
    if not is_ollama_base_url(base_url):
        return

    keep_alive_override = _LLM_KEEP_ALIVE_OVERRIDE.get()
    if keep_alive_override is not None:
        payload["keep_alive"] = keep_alive_override
        return

    model_name = str(payload.get("model") or "").strip()
    if not model_name:
        return

    configured_models: set[str] = set()
    for use_fast_model in (True, False):
        try:
            configured_models.add(resolve_chat_model(use_fast_model=use_fast_model))
        except RuntimeError:
            continue

    if model_name not in configured_models:
        return

    payload["keep_alive"] = get_chat_keep_alive()


def _default_reasoning_effort(resolved_model: str) -> str | None:
    """Return the repository default reasoning effort for configured chat models."""
    model_name = str(resolved_model or "").strip()
    if not model_name:
        return None

    try:
        if model_name == resolve_chat_model(use_fast_model=True):
            return "none"
    except RuntimeError:
        pass

    try:
        if model_name == resolve_chat_model(use_fast_model=False):
            return "low"
    except RuntimeError:
        pass

    return None


def build_json_schema_response_format(
    *,
    name: str,
    schema: dict[str, Any],
    strict: bool = True,
) -> dict[str, Any]:
    """Build an OpenAI-compatible structured-output response_format payload."""
    normalized_name = "".join(
        character if character.isalnum() or character in {"_", "-"} else "_"
        for character in str(name or "").strip()
    ).strip("_")
    if not normalized_name:
        normalized_name = "json_response"
    schema = deepcopy(schema)
    if strict:

        def normalize(node):
            if isinstance(node, dict):
                node.pop("default", None)
                if node.get("type") == "object" and "properties" in node:
                    node["required"] = list(node["properties"])
                    node["additionalProperties"] = False
                for key in ("properties", "$defs", "definitions", "patternProperties"):
                    for value in node.get(key, {}).values():
                        normalize(value)
                for key in ("items", "additionalProperties", "not", "contains"):
                    normalize(node.get(key))
                for key in ("anyOf", "allOf", "oneOf", "prefixItems"):
                    for value in node.get(key, []):
                        normalize(value)

        normalize(schema)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": normalized_name[:64],
            "strict": bool(strict),
            "schema": schema,
        },
    }


def _merge_system_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge every system message into one message at the start of the transcript.

    Some model chat templates, including Qwen3.8, only accept a system message
    at index zero. Keep the original order of system content and all non-system
    messages while making the provider-facing transcript compatible with those
    templates.
    """
    system_messages: list[dict[str, Any]] = []
    other_messages: list[dict[str, Any]] = []

    for message in messages:
        if message.get("role") == "system":
            system_messages.append(message)
        else:
            other_messages.append(message)

    if not system_messages:
        return list(messages)

    contents = [message.get("content") for message in system_messages]
    if all(content is None or isinstance(content, str) for content in contents):
        merged_content: Any = "\n\n".join(
            content for content in contents if isinstance(content, str)
        )
    else:
        merged_blocks: list[Any] = []
        for content in contents:
            if merged_blocks:
                merged_blocks.append({"type": "text", "text": "\n\n"})
            if isinstance(content, list):
                merged_blocks.extend(content)
            elif content is not None:
                merged_blocks.append(content)
        merged_content = merged_blocks

    merged_system = dict(system_messages[0])
    merged_system["role"] = "system"
    merged_system["content"] = merged_content
    return [merged_system, *other_messages]


def build_chat_payload(
    messages: list[dict[str, Any]],
    *,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    stream: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
) -> dict[str, Any]:
    resolved_model = resolve_chat_model(model=model, use_fast_model=use_fast_model)
    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "stream": stream,
    }

    if max_tokens:
        payload["max_tokens"] = max_tokens

    if temperature is not None:
        payload["temperature"] = temperature

    if top_p is not None:
        payload["top_p"] = top_p

    if response_format:
        payload["response_format"] = response_format

    if tools:
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

    if reasoning_effort is None:
        reasoning_effort = _default_reasoning_effort(resolved_model)
    if extra_body:
        payload.update(extra_body)
    effort = normalize_reasoning_effort(payload["model"], payload.get("reasoning_effort", reasoning_effort))
    if effort:
        payload["reasoning_effort"] = effort
    else:
        payload.pop("reasoning_effort", None)

    payload["messages"] = _merge_system_messages([model_time_message(), *payload["messages"]])
    _maybe_attach_keep_alive(payload)
    apply_constraints(payload)

    return payload


def _chat_warmup_payload(model: str, keep_alive: str | int | None):
    base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
    if not is_ollama_base_url(base_url):
        logger.info("[llm_helpers] Skip model warmup for non-Ollama base URL")
        return None

    model_name = str(model or "").strip()
    if not model_name:
        raise RuntimeError("model is required for warm_chat_model")

    return {
        "model": model_name,
        # Empty history loads an Ollama model without requesting a generated reply.
        "messages": [],
        "stream": False,
        "keep_alive": keep_alive if keep_alive is not None else LLM_WARM_KEEP_ALIVE,
    }


def _log_chat_model_warmed(payload, data):
    logger.info(
        "[llm_helpers] Warmed chat model model=%s keep_alive=%s done_reason=%s",
        payload["model"],
        payload["keep_alive"],
        data.get("done_reason", ""),
    )


def warm_chat_model(
    model: str,
    *,
    timeout: Optional[int] = None,
    keep_alive: str | int | None = None,
) -> bool:
    """Synchronous warm-up for benchmark workers; startup uses the async path."""
    payload = _chat_warmup_payload(model, keep_alive)
    if payload is None:
        return False
    data = _post_chat_model_warmup(payload, timeout=timeout or LLM_WARMUP_TIMEOUT)
    _log_chat_model_warmed(payload, data)
    return True


def _chat_warmup_requests(payload):
    base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
    return (
        (f"{get_ollama_api_base_url(base_url)}/api/chat", payload),
        (
            f"{base_url}/chat/completions",
            {
                "model": payload["model"],
                "messages": [{"role": "user", "content": "ping"}],
                "stream": False,
                "max_tokens": 1,
                "reasoning_effort": normalize_reasoning_effort(payload["model"], "none"),
            },
        ),
    )


def _chat_warmup_response(response, *, native):
    if native and response.status_code in {404, 405}:
        logger.info("[llm_helpers] Native warmup unavailable; using chat completions")
        return None
    response.raise_for_status()
    data = response.json()
    _raise_for_llm_error(data)
    return data


@llm_admission.admitted(lambda: _get_required_setting("LLM_BASE_URL", LLM_BASE_URL))
@traced_llm_request
def _post_chat_model_warmup(payload: dict[str, Any], *, timeout: int) -> dict[str, Any]:
    """Trace the small Ollama chat request used to warm a configured model."""
    for index, (url, body) in enumerate(_chat_warmup_requests(payload)):
        response = requests.post(
            url,
            headers=get_llm_headers(),
            json=body,
            timeout=timeout,
        )
        data = _chat_warmup_response(response, native=index == 0)
        if data is not None:
            return data
    raise RuntimeError("model_warmup_failed")


@traced_llm_request
async def _post_chat_model_warmup_async(payload: dict[str, Any], *, timeout: int) -> dict[str, Any]:
    with llm_admission.request_slot(_get_required_setting("LLM_BASE_URL", LLM_BASE_URL)):
        # One deadline includes connection setup, native probe and compatible fallback.
        # Native async I/O also makes shutdown cancellation close the in-flight request.
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=min(10, timeout))
            ) as client:
                for index, (url, body) in enumerate(_chat_warmup_requests(payload)):
                    response = await client.post(url, headers=get_llm_headers(), json=body)
                    data = _chat_warmup_response(response, native=index == 0)
                    if data is not None:
                        return data
        raise RuntimeError("model_warmup_failed")


def warm_fast_model(*, timeout: Optional[int] = None) -> bool:
    return warm_chat_model(
        resolve_chat_model(use_fast_model=True),
        timeout=timeout,
        keep_alive=get_chat_keep_alive(),
    )


async def warm_configured_chat_models(*, timeout: Optional[int] = None) -> list[str]:
    """Best-effort cancellable startup warm-up, independent of request timeouts."""
    warmed_models: list[str] = []
    seen_models: set[str] = set()
    keep_alive = get_chat_keep_alive()
    for use_fast_model in (True, False):
        model = resolve_chat_model(use_fast_model=use_fast_model)
        if model in seen_models:
            continue
        seen_models.add(model)
        try:
            payload = _chat_warmup_payload(model, keep_alive)
            if payload is None:
                continue
            data = await _post_chat_model_warmup_async(
                payload, timeout=timeout or LLM_WARMUP_TIMEOUT
            )
            _log_chat_model_warmed(payload, data)
            warmed_models.append(model)
        except Exception as exc:
            logger.warning(
                "[llm_helpers] Chat model warmup failed model=%s timeout=%s reason=%s",
                model,
                timeout or LLM_WARMUP_TIMEOUT,
                type(exc).__name__,
            )
    return warmed_models


def _raise_for_llm_error(data: dict[str, Any]) -> None:
    if "error" in data:
        error_msg = data.get("error", {})
        if isinstance(error_msg, dict):
            error_msg = error_msg.get("message", str(error_msg))
        raise RuntimeError(f"LLM API error: {error_msg}")


def is_llm_unavailable_error(exc: BaseException) -> bool:
    """Return True when an exception means the LLM service is unavailable."""
    return (
        isinstance(
            exc,
            (
                LLMUnavailableError,
                requests.ConnectionError,
                requests.Timeout,
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.ReadTimeout,
            ),
        )
        or (
            isinstance(exc, (requests.HTTPError, httpx.HTTPStatusError))
            and getattr(getattr(exc, "response", None), "status_code", 0) in {429}
        )
        or (
            isinstance(exc, (requests.HTTPError, httpx.HTTPStatusError))
            and int(getattr(getattr(exc, "response", None), "status_code", 0) or 0) >= 500
        )
    )


def _wrap_llm_unavailable(exc: BaseException, *, message: str | None = None) -> LLMUnavailableError:
    detail = message or "LLM service is unavailable"
    wrapped = LLMUnavailableError(detail)
    wrapped.__cause__ = exc
    return wrapped


def _is_retryable_status(status_code: int) -> bool:
    """Return True for HTTP status codes that warrant a retry."""
    return status_code >= 500 or status_code == 429


def _stream_error_status(line: str) -> int | None:
    if '"error"' not in line:
        return None
    try:
        event = json.loads(line.removeprefix("data:").strip())
        error = event.get("error") if isinstance(event, dict) else None
        if isinstance(error, dict):
            return int(error.get("status_code") or error.get("code") or 0)
    except (ValueError, TypeError):
        pass
    return None


@llm_admission.admitted(lambda: _get_required_setting("LLM_BASE_URL", LLM_BASE_URL))
@traced_llm_request
def _post_chat_completion(
    payload: dict[str, Any],
    *,
    timeout: Optional[int] = None,
    sensitive_payload: bool = False,
) -> dict[str, Any]:
    base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
    resolved_timeout = request_timeout(payload, timeout or LLM_TIMEOUT)
    last_exception: Exception | None = None
    model_name = str(payload.get("model") or "").strip() or "(unset)"
    messages = payload.get("messages")
    message_count = len(messages) if isinstance(messages, list) else 0
    request_url = f"{base_url}/chat/completions"

    if sensitive_payload:
        diagnostic(
            "llm_request",
            model=model_name,
            timeout=resolved_timeout,
            messages=messages,
            tools=payload.get("tools"),
            response_format=payload.get("response_format"),
        )
        logger.info(
            "[llm_helpers] Sensitive LLM request model=%s timeout=%ss messages=%d",
            model_name,
            resolved_timeout,
            message_count,
        )
    else:
        logger.info(
            "[llm_helpers] LLM outbound request: %s",
            json.dumps(
                {
                    "url": request_url,
                    "method": "POST",
                    "timeout_seconds": resolved_timeout,
                    "headers": {
                        "content-type": "application/json",
                        "authorization_present": bool(get_llm_headers().get("Authorization")),
                    },
                    "payload": payload,
                },
                ensure_ascii=False,
                default=str,
            ),
        )

    def _preview_response_text(response: requests.Response | None) -> str:
        if response is None:
            return ""
        if sensitive_payload:
            return "[redacted]"
        text = (response.text or "").strip().replace("\n", " ")
        return text[:400]

    retry_limit = 1 if llm_admission.is_background() else LLM_MAX_RETRIES
    for attempt in range(1, retry_limit + 1):
        started_at = time.perf_counter()
        try:
            response = requests.post(
                request_url,
                headers=feedback_trace.headers(get_llm_headers(), payload),
                json=payload,
                timeout=resolved_timeout,
            )
            feedback_trace.acknowledged(response)
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            if response.status_code and _is_retryable_status(response.status_code):
                last_exception = requests.HTTPError(
                    f"HTTP {response.status_code}", response=response
                )
                if attempt < retry_limit:
                    delay = LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                    logger.warning(
                        "[llm_helpers] LLM request failed (HTTP %s) for model=%s in %.1fms (timeout=%ss, messages=%d). Retry in %.1fs (attempt %d/%d). Response: %s",
                        response.status_code,
                        model_name,
                        elapsed_ms,
                        resolved_timeout,
                        message_count,
                        delay,
                        attempt,
                        retry_limit,
                        _preview_response_text(response),
                    )
                    time.sleep(delay)
                    continue
                response.raise_for_status()

            response.raise_for_status()
            content = response.json()
            feedback_trace.received(content)
            if sensitive_payload:
                diagnostic(
                    "llm_response",
                    model=model_name,
                    choices=[
                        {
                            "finish_reason": choice.get("finish_reason"),
                            "content": (choice.get("message") or {}).get("content"),
                        }
                        for choice in content.get("choices") or []
                    ],
                    usage=content.get("usage"),
                    error=content.get("error"),
                )
            _raise_for_llm_error(content)
            return content

        except requests.HTTPError as exc:
            response = getattr(exc, "response", None)
            status_code = response.status_code if response is not None else "unknown"
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            rejected = request_rejection(response) if status_code in {400, 413, 422} else None
            if sensitive_payload:
                diagnostic(
                    "llm_provider_rejected",
                    model=model_name,
                    status=status_code,
                    code=rejected.code if rejected else None,
                    response_body=response.text if response is not None else None,
                )
            logger.error(
                "[llm_helpers] LLM HTTP error status=%s model=%s elapsed=%.1fms timeout=%ss messages=%d attempt=%d/%d reason=%s output_limit=%s response=%s",
                status_code,
                model_name,
                elapsed_ms,
                resolved_timeout,
                message_count,
                attempt,
                retry_limit,
                rejected.code if rejected else "http_error",
                rejected.limit if rejected else None,
                _preview_response_text(response),
            )
            if rejected:
                remember_constraint(model_name, rejected)
                raise rejected from None
            if is_llm_unavailable_error(exc):
                raise _wrap_llm_unavailable(exc) from exc
            raise

        except requests.Timeout as exc:
            last_exception = exc
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            if attempt < retry_limit:
                delay = LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "[llm_helpers] LLM request timed out for model=%s after %.1fms (timeout=%ss, messages=%d). Retry in %.1fs (attempt %d/%d)",
                    model_name,
                    elapsed_ms,
                    resolved_timeout,
                    message_count,
                    delay,
                    attempt,
                    retry_limit,
                )
                time.sleep(delay)
            else:
                logger.error(
                    "[llm_helpers] LLM request timed out for model=%s after %.1fms (timeout=%ss, messages=%d) on final attempt",
                    model_name,
                    elapsed_ms,
                    resolved_timeout,
                    message_count,
                )
                raise _wrap_llm_unavailable(exc) from exc

        except requests.ConnectionError as exc:
            last_exception = exc
            if attempt < retry_limit:
                delay = LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "[llm_helpers] LLM request failed (%s) for model=%s, retrying in %.1fs (attempt %d/%d)",
                    type(exc).__name__,
                    model_name,
                    delay,
                    attempt,
                    retry_limit,
                )
                time.sleep(delay)
            else:
                raise _wrap_llm_unavailable(exc) from exc

    if last_exception is None:
        raise RuntimeError("LLM request failed without an exception")
    assert last_exception is not None
    raise last_exception


@llm_admission.admitted(lambda: _get_required_setting("LLM_BASE_URL", LLM_BASE_URL))
@traced_llm_request
def _post_chat_completion_stream(
    payload: dict[str, Any],
    *,
    timeout: Optional[int] = None,
    sensitive_payload: bool = False,
) -> dict[str, Any]:
    base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
    resolved_timeout = request_timeout(payload, timeout or LLM_TIMEOUT)
    request_url = f"{base_url}/chat/completions"
    from llm_output_guard import JSONOutputGuard

    guard = (
        JSONOutputGuard() if payload.get("response_format") and not payload.get("tools") else None
    )
    deadline = time.monotonic() + resolved_timeout
    saw_done = False
    finish_reason = None
    accumulated_content = ""
    accumulated_reasoning = ""
    accumulated_tool_calls: dict[int, dict[str, Any]] = {}
    accumulated_usage: dict[str, Any] | None = None

    if sensitive_payload:
        diagnostic(
            "llm_request",
            model=payload.get("model"),
            timeout=resolved_timeout,
            messages=payload.get("messages"),
            response_format=payload.get("response_format"),
            tools=payload.get("tools"),
            stream=True,
            max_tokens=payload.get("max_tokens"),
            reasoning_effort=payload.get("reasoning_effort"),
            reasoning=payload.get("reasoning"),
        )
    else:
        logger.info("[llm_helpers] LLM outbound request (stream): model=%s", payload.get("model"))

    response = requests.post(
        request_url,
        headers=feedback_trace.headers(get_llm_headers(), payload),
        json=payload,
        timeout=resolved_timeout,
        stream=True,
    )
    try:
        feedback_trace.acknowledged(response)
        if response.status_code in {400, 413, 422}:
            rejected = request_rejection(response)
            logger.warning(
                "[llm_helpers] stream_rejected status=%s reason=%s messages=%d requested_tokens=%s "
                "output_limit=%s input_limit=%s context_limit=%s structured=%s",
                response.status_code, rejected.code, len(payload.get("messages") or []),
                payload.get("max_tokens"), rejected.limit, rejected.input_limit, rejected.context_limit,
                bool(payload.get("response_format")),
            )
            remember_constraint(payload.get("model"), rejected)
            raise rejected from None
        response.raise_for_status()

        response.encoding = "utf-8"
        for raw_line in response.iter_lines(decode_unicode=True):
            if time.monotonic() > deadline:
                raise requests.Timeout("stream_deadline")
            line = (
                raw_line.decode("utf-8") if isinstance(raw_line, bytes) else str(raw_line or "")
            ).strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line[5:].lstrip()
            if line == "[DONE]":
                saw_done = True
                break
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue

            if chunk.get("error"):
                diagnostic("llm_stream_provider_error", error=chunk["error"])
                raise LLMUnavailableError("stream_provider_error")

            chunk_usage = chunk.get("usage")
            if isinstance(chunk_usage, dict):
                accumulated_usage = chunk_usage

            choice = (chunk.get("choices") or [{}])[0]
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta", {})
            text = str(delta.get("content", "") or "")
            if guard and (reason := guard.feed(text)):
                logger.warning(
                    "[llm_helpers] stream_cancelled reason=%s content_chars=%d", reason, guard.size
                )
                diagnostic("llm_stream_cancelled", reason=reason, content_chars=guard.size)
                raise LLMDegenerateOutputError(reason)
            accumulated_content += text

            reasoning_delta = delta.get("reasoning") or delta.get("reasoning_content")
            if isinstance(reasoning_delta, list):
                for item in reasoning_delta:
                    if isinstance(item, dict):
                        accumulated_reasoning += str(item.get("text") or item.get("content") or "")
            elif reasoning_delta:
                accumulated_reasoning += str(reasoning_delta)

            for tool_call in delta.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                idx = int(tool_call.get("index", 0) or 0)
                bucket = accumulated_tool_calls.setdefault(
                    idx,
                    {
                        "id": tool_call.get("id", ""),
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tool_call.get("id"):
                    bucket["id"] = tool_call["id"]
                function = tool_call.get("function") or {}
                if function.get("name"):
                    bucket["function"]["name"] = function["name"]
                if function.get("arguments"):
                    bucket["function"]["arguments"] += str(function.get("arguments") or "")

        if guard and not saw_done and finish_reason is None:
            raise LLMUnavailableError("incomplete_structured_stream")

        content = {
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": accumulated_content,
                        **({"reasoning": accumulated_reasoning} if accumulated_reasoning else {}),
                        **(
                            {"tool_calls": list(accumulated_tool_calls.values())}
                            if accumulated_tool_calls
                            else {}
                        ),
                    },
                    "finish_reason": finish_reason
                    or ("tool_calls" if accumulated_tool_calls else "stop"),
                }
            ]
        }
        if accumulated_usage is not None:
            content["usage"] = accumulated_usage
        if sensitive_payload:
            diagnostic(
                "llm_response",
                model=payload.get("model"),
                max_tokens=payload.get("max_tokens"),
                choices=[{"finish_reason": finish_reason, "content": accumulated_content}],
                usage=accumulated_usage,
            )
        else:
            logger.info(
                "[llm_helpers] LLM response (stream final sync): model=%s finish_reason=%s",
                payload.get("model"),
                finish_reason,
            )
        feedback_trace.received(content)
        return content

    finally:
        response.close()


def _build_messages(prompt: str, system_prompt: Optional[str] = None) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    return messages


def _learning_operation(payload):
    # Schema names can be caller-supplied. Only expose known internal operations.
    schema = (payload.get("response_format") or {}).get("json_schema") or {}
    name = schema.get("name") if isinstance(schema, dict) else None
    if isinstance(name, str) and name in {
        "open_work_completion", "attendance_review", "work_review", "saved_wait_review",
        "dependency_stake", "direct_owner_request", "document_resolution", "claim_relevance",
        "knowledge_summary", "completion_review", "conversation_completion_review", "scheduled_intelligence",
    }:
        return name
    return "other"


def _expanded_output(payload, response):
    """Retry a short Glimmer generation only when the unchanged evidence still fits."""
    model = payload["model"]
    if not is_muse_glimmer(model) or payload.get("tools") or _learning_operation(payload) == "scheduled_intelligence":
        return None
    choices = response.get("choices") or []
    if not choices or choices[0].get("finish_reason") != "length":
        return None
    keys = [k for k in ("max_tokens", "max_completion_tokens") if payload.get(k)]
    if not keys:
        return None
    current = min(payload[k] for k in keys)
    # Large extraction calls already split or compact at the caller.
    if current >= 8192:
        return None
    target = min(8192, max(4096, current * 2))
    usage = response.get("usage") or {}
    prompt = usage.get("prompt_tokens")
    try:
        # Keep the configured margin even if actual usage exceeded our estimate.
        candidate = {**payload, **dict.fromkeys(keys, target)}
        required = max(estimate_input(candidate), prompt if type(prompt) is int else 0)
        room = request_budget(model, output=1).input_limit + 1 - required
        if room <= current:
            return None
        budget = request_budget(model, output=min(room, target))
    except LLMRequestRejected:
        return None
    if budget.output_limit <= current or required > budget.input_limit:
        return None
    return {**payload, **dict.fromkeys(keys, budget.output_limit)}


def _call_llm_raw(
    messages: list[dict[str, Any]],
    *,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    stream: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
    sensitive_payload: bool = False,
    retry_details: dict[str, Any] | None = None,
    context_policy: CompactionPolicy | None = None,
) -> dict[str, Any]:
    payload = build_chat_payload(
        messages,
        model=model,
        use_fast_model=use_fast_model,
        stream=stream,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        reasoning_effort=reasoning_effort,
        response_format=response_format,
        extra_body=extra_body,
        tools=tools,
        tool_choice=tool_choice,
    )
    payload = _prepare_chat_request(payload, context_policy)

    logger.info(
        "[llm_helpers] LLM request model=%s stream=%s timeout=%s",
        payload.get("model"),
        stream,
        request_timeout(payload, timeout or LLM_TIMEOUT),
    )
    if not sensitive_payload:
        logger.info(
            "[llm_helpers] LLM input: %s",
            json.dumps(payload.get("messages"), ensure_ascii=False),
        )
        logger.info("[llm_helpers] LLM available tools: %s", json.dumps(tools, ensure_ascii=False))
        logger.info(
            "[llm_helpers] LLM tool choice: %s", json.dumps(tool_choice, ensure_ascii=False)
        )

    send = _post_chat_completion_stream if stream else _post_chat_completion
    content = send(payload, timeout=timeout, sensitive_payload=sensitive_payload)
    expanded = _expanded_output(payload, content) if retry_details is not None else None
    if expanded and retry_details is not None:
        key = "max_tokens" if payload.get("max_tokens") else "max_completion_tokens"
        operation = _learning_operation(payload)
        try:
            content = send(expanded, timeout=timeout, sensitive_payload=sensitive_payload)
        except LLMRequestRejected as exc:
            # A rejected expansion cannot justify replaying the exhausted smaller request.
            if exc.code not in {"context_length_exceeded", "output_limit_exceeded"}:
                raise
            outcome = "rejected"
        else:
            retry_details.update(initial_output_budget=payload[key], output_budget=expanded[key])
            choices = content.get("choices") or []
            finish = choices[0].get("finish_reason") if choices else None
            outcome = finish if finish in ("length", "stop") else "other"
        logger.info(
            "[llm_helpers] length_retry operation=%s initial=%d expanded=%d outcome=%s",
            operation, payload[key], expanded[key], outcome,
        )
    if retry_details is not None and is_muse_glimmer(payload["model"]):
        retry_details["operation"] = _learning_operation(payload)
        if payload.get("reasoning_effort") in ("low", "medium", "high", "xhigh"):
            retry_details["reasoning_effort"] = payload["reasoning_effort"]
        retry_details.setdefault("output_budget", payload.get("max_tokens") or payload.get("max_completion_tokens"))

    if sensitive_payload:
        logger.info("[llm_helpers] Sensitive LLM response received model=%s", payload.get("model"))
    else:
        logger.info("[llm_helpers] LLM response: %s", json.dumps(content, ensure_ascii=False))

    return content


def _prepare_chat_request(payload, policy=None):
    def summarize(request):
        # The compactor is itself budget-checked, has no tools, and never logs
        # private source text or generated summaries. No recursive compaction.
        request = prepare_request(request, summarize=summarize)
        result = _post_chat_completion(request, timeout=60, sensitive_payload=True)
        return result.get("choices", [{}])[0].get("message", {}).get("content")

    return prepare_request(payload, summarize=summarize, policy=policy)


def call_llm_chat(
    messages: list[dict[str, Any]],
    *,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    stream: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    sensitive_payload: bool = False,
    context_policy: CompactionPolicy | None = None,
) -> dict[str, Any]:
    data = _call_llm_raw(
        messages,
        model=model,
        use_fast_model=use_fast_model,
        timeout=timeout,
        stream=stream,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        reasoning_effort=reasoning_effort,
        response_format=response_format,
        extra_body=extra_body,
        tools=tools,
        tool_choice=tool_choice,
        sensitive_payload=sensitive_payload,
        context_policy=context_policy if context_policy is not None else CompactionPolicy(),
    )
    _raise_for_llm_error(data)
    return data


@traced_llm_request
async def stream_llm_chat(
    messages: list[dict[str, Any]],
    *,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    context_policy: CompactionPolicy | None = None,
    sensitive_payload: bool = False,
) -> AsyncGenerator[str, None]:
    with llm_admission.request_slot(_get_required_setting("LLM_BASE_URL", LLM_BASE_URL)):
        base_url = _get_required_setting("LLM_BASE_URL", LLM_BASE_URL)
        payload = build_chat_payload(
            messages,
            model=model,
            use_fast_model=use_fast_model,
            stream=True,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            response_format=response_format,
            extra_body=extra_body,
            tools=tools,
            tool_choice=tool_choice,
        )
        def prepare():
            with suppress_diagnostics() if sensitive_payload else nullcontext():
                return _prepare_chat_request(
                    payload, context_policy if context_policy is not None else CompactionPolicy()
                )

        payload = await asyncio.to_thread(prepare)
        if not sensitive_payload:
            logger.info(
                "[llm_helpers] LLM input (stream): %s",
                json.dumps(payload.get("messages"), ensure_ascii=False),
            )
            logger.info(
                "[llm_helpers] LLM available tools (stream): %s", json.dumps(tools, ensure_ascii=False)
            )
            logger.info(
                "[llm_helpers] LLM tool choice (stream): %s",
                json.dumps(tool_choice, ensure_ascii=False),
            )
        resolved_timeout = request_timeout(payload, timeout or LLM_TIMEOUT)
        request_url = f"{base_url}/chat/completions"
        if not sensitive_payload:
            logger.info(
                "[llm_helpers] LLM outbound request (stream): %s",
                json.dumps(
                    {
                        "url": request_url,
                        "method": "POST",
                        "timeout_seconds": resolved_timeout,
                        "headers": {
                            "content-type": "application/json",
                            "authorization_present": bool(get_llm_headers().get("Authorization")),
                        },
                        "payload": payload,
                    },
                    ensure_ascii=False,
                    default=str,
                ),
            )
        timeout_config = httpx.Timeout(resolved_timeout, connect=10.0)
        last_exception: Exception | None = None

        async def _response_error_preview(response: httpx.Response) -> str:
            try:
                body = await response.aread()
            except Exception as exc:  # pragma: no cover - defensive logging path
                return "[redacted]" if sensitive_payload else f"<unable to read error body: {type(exc).__name__}: {exc}>"
            if sensitive_payload:
                return "[redacted]"
            return body.decode("utf-8", errors="replace").strip().replace("\n", " ")[:2000]

        retry_limit = 1 if llm_admission.is_background() else LLM_MAX_RETRIES
        for attempt in range(1, retry_limit + 1):
            started_stream = False
            try:
                async with httpx.AsyncClient(timeout=timeout_config) as client:
                    async with client.stream(
                        "POST",
                        request_url,
                        headers=feedback_trace.headers(get_llm_headers(), payload),
                        json=payload,
                    ) as response:
                        feedback_trace.acknowledged(response)
                        logger.info(
                            "[llm_helpers] LLM stream response status=%s attempt=%d/%d",
                            response.status_code,
                            attempt,
                            retry_limit,
                        )
                        if _is_retryable_status(response.status_code):
                            error_preview = await _response_error_preview(response)
                            last_exception = httpx.HTTPStatusError(
                                f"HTTP {response.status_code}",
                                request=response.request,
                                response=response,
                            )
                            logger.warning(
                                "[llm_helpers] LLM stream request failed status=%s attempt=%d/%d response=%s",
                                response.status_code,
                                attempt,
                                retry_limit,
                                error_preview,
                            )
                            if attempt < retry_limit:
                                delay = LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                                logger.warning(
                                    "[llm_helpers] Stream request failed (HTTP %s), retrying in %.1fs (attempt %d/%d)",
                                    response.status_code,
                                    delay,
                                    attempt,
                                    retry_limit,
                                )
                                await asyncio.sleep(delay)
                                continue
                            response.raise_for_status()

                        if response.status_code >= 400:
                            error_preview = await _response_error_preview(response)
                            if response.status_code in {400, 413, 422}:
                                rejected = request_rejection(response)
                                remember_constraint(payload.get("model"), rejected)
                                raise rejected from None
                            logger.error(
                                "[llm_helpers] LLM stream request rejected status=%s response=%s",
                                response.status_code,
                                error_preview,
                            )
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            status = _stream_error_status(line)
                            if status and _is_retryable_status(status):
                                logger.warning("[llm_helpers] Provider interrupted stream status=%d", status)
                                raise LLMStreamInterrupted("The model provider interrupted the response")
                            started_stream |= bool(line.strip())
                            yield line
                        logger.info(
                            "[llm_helpers] LLM response (stream): completed status=%s attempt=%d/%d",
                            response.status_code,
                            attempt,
                            retry_limit,
                        )
                        return  # success, stop retrying

            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
                if started_stream:
                    raise LLMStreamInterrupted("The model provider interrupted the response") from exc
                last_exception = exc
                if attempt < retry_limit:
                    delay = LLM_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                    logger.warning(
                        "[llm_helpers] Stream request failed (%s), retrying in %.1fs (attempt %d/%d)",
                        type(exc).__name__,
                        delay,
                        attempt,
                        retry_limit,
                    )
                    await asyncio.sleep(delay)
                else:
                    raise _wrap_llm_unavailable(exc) from exc
            except httpx.HTTPStatusError as exc:
                if is_llm_unavailable_error(exc):
                    raise _wrap_llm_unavailable(exc) from exc
                raise
            except httpx.HTTPError as exc:
                logger.error(
                    "[llm_helpers] LLM stream transport error type=%s detail=%s",
                    type(exc).__name__,
                    "[redacted]" if sensitive_payload else str(exc),
                )
                raise

        if last_exception is None:
            raise RuntimeError("LLM stream request failed without an exception")
        assert last_exception is not None
        raise last_exception


def call_llm(
    prompt: str,
    *,
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    stream: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    sensitive_payload: bool = False,
    reject_truncated: bool = False,
) -> str:
    """
    Make a synchronous chat request to the LLM.

    Args:
        prompt: The user prompt/question
        system_prompt: Optional system prompt for instructions
        model: Override the default model
        use_fast_model: Use the fast model when available
        timeout: Override the default timeout (seconds)
        max_tokens: Maximum tokens in response
        temperature: Sampling temperature (0-1, lower = more deterministic)
        top_p: Nucleus sampling threshold (0-1, lower = more focused)

    Returns:
        The LLM response content as a string

    Raises:
        requests.HTTPError: If the API request fails
        RuntimeError: If the response format is unexpected
    """
    messages = _build_messages(prompt, system_prompt=system_prompt)
    retry_details = {} if reject_truncated else None
    data = _call_llm_raw(
        messages,
        model=model,
        use_fast_model=use_fast_model,
        timeout=timeout,
        stream=stream,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        reasoning_effort=reasoning_effort,
        response_format=response_format,
        extra_body=extra_body,
        retry_details=retry_details,
        sensitive_payload=sensitive_payload,
    )
    choice = data.get("choices", [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content", "")
    if reject_truncated and choice.get("finish_reason") == "length":
        usage = data.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        completion_details = usage.get("completion_tokens_details")
        completion_details = completion_details if isinstance(completion_details, dict) else {}
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        stats = {
            "finish_reason": "length",
            "visible_chars": len(content) if isinstance(content, str) else 0,
            "reasoning_chars": len(reasoning) if isinstance(reasoning, str) else None,
        }
        for name, count in (
            ("prompt_tokens", usage.get("prompt_tokens")),
            ("completion_tokens", usage.get("completion_tokens")),
            ("reasoning_tokens", completion_details.get("reasoning_tokens")),
        ):
            if type(count) is int and count >= 0:
                stats[name] = count
        if retry_details:
            stats.update(retry_details)
        logger.debug("[llm_helpers] output_exhausted %s", stats)
        raise LLMOutputExhaustedError(details=stats)

    if not content:
        raise LLMEmptyContentError("LLM returned empty content")

    return content


def _extract_json_content(raw_content: str) -> str:
    """Extract JSON content from a raw LLM string, handling fenced blocks."""
    content = raw_content.strip()

    if "```json" in content:
        return content.split("```json", 1)[1].split("```", 1)[0].strip()
    if "```" in content:
        return content.split("```", 1)[1].split("```", 1)[0].strip()
    return content


def _extract_balanced_json_fragment(content: str) -> str:
    start_index = -1
    opening_char = ""
    for index, char in enumerate(content):
        if char in "[{":
            start_index = index
            opening_char = char
            break

    if start_index < 0:
        return content

    closing_char = "}" if opening_char == "{" else "]"
    depth = 0
    in_string = False
    escape = False

    for index in range(start_index, len(content)):
        char = content[index]
        if escape:
            escape = False
            continue
        if char == "\\":
            escape = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == opening_char:
            depth += 1
        elif char == closing_char:
            depth -= 1
            if depth == 0:
                return content[start_index : index + 1]

    return content[start_index:]


def _strip_trailing_commas(content: str) -> str:
    chars: list[str] = []
    in_string = False
    escape = False

    for index, char in enumerate(content):
        if escape:
            chars.append(char)
            escape = False
            continue
        if char == "\\":
            chars.append(char)
            escape = True
            continue
        if char == '"':
            chars.append(char)
            in_string = not in_string
            continue
        if in_string:
            chars.append(char)
            continue
        if char == ",":
            next_non_whitespace = ""
            for future_char in content[index + 1 :]:
                if not future_char.isspace():
                    next_non_whitespace = future_char
                    break
            if next_non_whitespace in {"]", "}"}:
                continue
        chars.append(char)

    return "".join(chars)


def parse_llm_json_content(raw_content: str) -> dict[str, Any]:
    content = _extract_json_content(raw_content)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        repaired_content = _strip_trailing_commas(_extract_balanced_json_fragment(content))
        if repaired_content != content:
            logger.info("[llm_helpers] Repaired malformed JSON response before parsing")
        return json.loads(repaired_content)


def call_llm_json(
    prompt: str,
    *,
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    stream: bool = False,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    sensitive_payload: bool = False,
) -> dict[str, Any]:
    """
    Make an LLM request and parse the response as JSON.

    Automatically extracts JSON from markdown code blocks if present.

    Args:
        prompt: The user prompt/question
        system_prompt: Optional system prompt for instructions
        model: Override the default model
        use_fast_model: Use the fast model when available
        timeout: Override the default timeout (seconds)
        max_tokens: Maximum tokens in response
        temperature: Sampling temperature (0-1, lower = more deterministic)
        top_p: Nucleus sampling threshold (0-1, lower = more focused)

    Returns:
        Parsed JSON response as a dict

    Raises:
        requests.HTTPError: If the API request fails
        json.JSONDecodeError: If the response is not valid JSON
    """
    adapted = set()
    while True:
        try:
            content = call_llm(
                prompt,
                system_prompt=system_prompt,
                model=model,
                use_fast_model=use_fast_model,
                timeout=timeout,
                stream=stream,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=top_p,
                reasoning_effort=reasoning_effort,
                response_format=response_format,
                extra_body=extra_body,
                sensitive_payload=sensitive_payload,
                reject_truncated=True,
            )
            return parse_llm_json_content(content)
        except LLMRequestRejected as exc:
            if exc.code in adapted:
                raise
            if (
                exc.code == "output_limit_exceeded"
                and exc.limit
                and max_tokens
                and exc.limit < max_tokens
            ):
                max_tokens = exc.limit
            elif (
                exc.code == "unsupported_response_format"
                and response_format
                and response_format.get("type") == "json_schema"
            ):
                # Parsing and caller-side controller validation remain mandatory.
                response_format = {"type": "json_object"}
            else:
                raise
            adapted.add(exc.code)
            remember_constraint(resolve_chat_model(model=model, use_fast_model=use_fast_model), exc)
            logger.info("[llm_helpers] structured_request_adapted reason=%s", exc.code)


def call_llm_json_agentic(
    prompt: str,
    *,
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    response_format: Optional[dict[str, Any]] = None,
    extra_body: Optional[dict[str, Any]] = None,
    sensitive_payload: bool = False,
    max_turns: int = 3,
    max_reasoning_chars: int = 32_000,
    result_validator: Optional[Callable[[dict[str, Any]], bool]] = None,
) -> dict[str, Any]:
    """Run bounded structured-output continuation turns.

    Reasoning-capable local models may finish a turn with reasoning but no
    assistant content. A normal JSON helper must reject that response, but a
    structured agent can continue the same task. This helper carries the
    provider's reasoning-only state into a follow-up turn and also repairs
    malformed JSON, while keeping a finite stop rule for unavailable or stuck
    models.
    """
    if max_turns < 1:
        raise ValueError("max_turns must be at least 1")

    messages = _build_messages(prompt, system_prompt=system_prompt)
    last_failure = "no response"

    def _reasoning_text(message: dict[str, Any]) -> str:
        value = message.get("reasoning") or message.get("reasoning_content")
        if isinstance(value, list):
            parts: list[str] = []
            for item in value:
                if isinstance(item, dict):
                    parts.append(str(item.get("text") or item.get("content") or ""))
                else:
                    parts.append(str(item))
            return "".join(parts).strip()
        return str(value or "").strip()

    def _compact_state(value: str) -> str:
        if len(value) <= max_reasoning_chars:
            return value
        head_chars = max_reasoning_chars // 4
        tail_chars = max_reasoning_chars - head_chars
        return value[:head_chars] + "\n...[middle omitted]...\n" + value[-tail_chars:]

    for turn in range(1, max_turns + 1):
        data = call_llm_chat(
            messages,
            model=model,
            use_fast_model=use_fast_model,
            timeout=timeout,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            response_format=response_format,
            extra_body=extra_body,
            sensitive_payload=sensitive_payload,
        )
        message = data.get("choices", [{}])[0].get("message", {})
        if not isinstance(message, dict):
            message = {}
        content = str(message.get("content") or "").strip()
        reasoning = _reasoning_text(message)

        if content:
            try:
                parsed = parse_llm_json_content(content)
            except json.JSONDecodeError as exc:
                last_failure = f"invalid JSON: {exc}"
            else:
                if isinstance(parsed, dict) and (
                    result_validator is None or result_validator(parsed)
                ):
                    return parsed
                last_failure = "the response failed task-specific result validation"
        else:
            last_failure = "the provider returned reasoning without final content"

        if turn == max_turns:
            break

        continuation = (
            "Continue the same task. Your previous turn did not yet provide a satisfactory "
            "schema-valid JSON object. Do not restart the task or stop after reasoning. "
            "Review the prior attempt, correct any issue, and emit only the final JSON object "
            "matching the supplied response schema."
        )
        if reasoning:
            continuation += (
                "\n\nThe provider exposed the previous turn's reasoning below. Treat it as "
                "scratch state and continue from it:\n<prior_reasoning>\n"
                + _compact_state(reasoning)
                + "\n</prior_reasoning>"
            )
        messages = [
            *messages,
            {"role": "assistant", "content": content},
            {"role": "user", "content": continuation},
        ]

    raise RuntimeError(
        f"LLM did not produce schema-valid JSON after {max_turns} turns: {last_failure}"
    )


def call_llm_with_tools(
    prompt: str,
    *,
    tools: list[dict[str, Any]],
    tool_handlers: dict[str, Any],
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    reasoning_effort: Optional[str] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
    max_steps: int = 6,
    max_tool_calls: int = 12,
) -> dict[str, Any]:
    """
    Make an LLM request with tool calling support.

    Returns a dict containing the final content and full message trace.
    """
    messages = _build_messages(prompt, system_prompt=system_prompt)
    tool_calls_made = 0

    for _ in range(max_steps):
        data = _call_llm_raw(
            messages,
            model=model,
            use_fast_model=use_fast_model,
            timeout=timeout,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            tools=tools,
            tool_choice=tool_choice,
        )
        message = data.get("choices", [{}])[0].get("message", {})
        messages.append(message)

        tool_calls = message.get("tool_calls", [])
        if not tool_calls:
            content = message.get("content", "")
            if not content:
                raise RuntimeError(f"LLM returned empty content: {data}")
            return {"content": content, "messages": messages, "tool_calls": tool_calls_made}

        for tool_call in tool_calls:
            if tool_calls_made >= max_tool_calls:
                raise RuntimeError("Exceeded max_tool_calls")
            tool_calls_made += 1

            function = tool_call.get("function", {})
            name = function.get("name")
            raw_args = function.get("arguments", "{}")
            logger.debug("[llm_helpers] Tool call: %s args=%s", name, raw_args)
            try:
                args = json.loads(raw_args) if raw_args else {}
            except json.JSONDecodeError:
                args = {"_raw": raw_args}

            handler = tool_handlers.get(name)
            if not handler:
                result = {"error": f"Tool handler not found: {name}"}
            else:
                try:
                    result = handler(args)
                except Exception as exc:
                    result = {"error": f"Tool handler error: {exc}"}

            logger.debug("[llm_helpers] Tool result: %s -> %s", name, result)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.get("id", ""),
                    "content": json.dumps(result),
                }
            )

    raise RuntimeError("LLM did not return a final response after tool calls")


def call_llm_json_with_tools(
    prompt: str,
    *,
    tools: list[dict[str, Any]],
    tool_handlers: dict[str, Any],
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    tool_choice: Optional[str | dict[str, Any]] = None,
    max_steps: int = 6,
    max_tool_calls: int = 12,
) -> dict[str, Any]:
    """
    Make an LLM request with tools and parse the final response as JSON.
    """
    result = call_llm_with_tools(
        prompt,
        tools=tools,
        tool_handlers=tool_handlers,
        system_prompt=system_prompt,
        model=model,
        use_fast_model=use_fast_model,
        timeout=timeout,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        tool_choice=tool_choice,
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
    )

    content = result.get("content", "")
    return json.loads(_extract_json_content(content))


def call_llm_with_context(
    prompt: str,
    *,
    user_email: Optional[str] = None,
    time_context: Optional[str] = None,
    additional_context: Optional[dict[str, str]] = None,
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    use_fast_model: Optional[bool] = None,
    timeout: Optional[int] = None,
) -> str:
    """
    Make an LLM request with rich context information.

    Automatically adds user and time context to the prompt.

    Args:
        prompt: The user prompt/question
        user_email: User's email for context
        time_context: Current time context string
        additional_context: Additional context key-value pairs
        system_prompt: Optional system prompt for instructions
        model: Override the default model
        use_fast_model: Use the fast model when available
        timeout: Override the default timeout (seconds)

    Returns:
        The LLM response content as a string
    """
    context_parts = []

    if time_context:
        context_parts.append(f"- Date/time: {time_context}")

    if user_email:
        context_parts.append(f"- User: {user_email}")

    if additional_context:
        for key, value in additional_context.items():
            context_parts.append(f"- {key}: {value}")

    if context_parts:
        context_block = "Current context:\n" + "\n".join(context_parts)
        full_prompt = f"{context_block}\n\n{prompt}"
    else:
        full_prompt = prompt

    return call_llm(
        full_prompt,
        system_prompt=system_prompt,
        model=model,
        use_fast_model=use_fast_model,
        timeout=timeout,
    )
