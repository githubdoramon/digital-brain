"""One private operation may span several requests and durable jobs. No raw content here."""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import UUID, uuid4

from observability.diagnostics import suppress_diagnostics

_active = ContextVar("feedback_operation", default=None)


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")
        ).encode()
    ).hexdigest()


@contextmanager
def operation(stage, previous=()):
    refs = list(previous)
    trace = refs[-1]["trace"] if refs else str(uuid4())
    token = _active.set((trace, stage, refs))
    try:
        with suppress_diagnostics():
            yield refs
    finally:
        _active.reset(token)


def calls():
    current = _active.get()
    return list(current[2]) if current else []


def headers(base, payload, endpoint="chat"):
    current = _active.get()
    if not current:
        return base
    trace, stage, refs = current
    ident = str(uuid4())
    schema = ((payload.get("response_format") or {}).get("json_schema") or {}).get("name")
    refs.append(
        {
            "call": ident,
            "trace": trace,
            "stage": stage,
            "endpoint": endpoint,
            "schema": schema,
            "model": payload.get("model"),
            "sent": datetime.now(timezone.utc).isoformat(),
            "hash": digest(payload),
            "fields": sorted(payload),
        }
    )
    return {**(base or {}), "x-litellm-call-id": ident, "x-litellm-trace-id": trace}


def acknowledged(response):
    """Use the gateway receipt when present. Never persist arbitrary headers."""
    current = _active.get()
    if not current or not current[2]:
        return
    ref = current[2][-1]
    value = (getattr(response, "headers", None) or {}).get("x-litellm-call-id")
    if not isinstance(value, str) or not value:
        ref["receipt"] = "missing"
        return
    try:
        actual = str(UUID(value))
    except ValueError:
        ref["receipt"] = "invalid"
        return
    if actual == ref["call"]:
        ref["receipt"] = "matched"
    else:
        ref["receipt"] = "changed"
        ref["requested_call"] = ref["call"]
        ref["call"] = actual


def output_hash(endpoint, response):
    """Fingerprint what Brain consumed, independent of gateway envelope normalization."""
    if endpoint == "systemone":
        return digest(response.get("answers"))
    return digest(
        [
            [
                c.get("finish_reason"),
                (c.get("message") or {}).get("content"),
                (c.get("message") or {}).get("tool_calls") or [],
            ]
            for c in response.get("choices") or []
        ]
    )


def received(response):
    current = _active.get()
    if current and current[2] and isinstance(response, dict):
        last = current[2][-1]
        try:
            last["output_hash"] = output_hash(last["endpoint"], response)
        except (ValueError, TypeError, AttributeError):
            last["invalid_response"] = True
