"""Durable, asynchronous capture of selected exchanges from the private inference gateway."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from psycopg.types.json import Jsonb

import db
from feedback_trace import digest, output_hash
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_stop = threading.Event()
_thread = None
# The gateway may return 403 for a valid call before its writer catches up.
DELAYS = (3, 5, 10, 15, 30)
REQUEST_KEYS = {
    "model",
    "state",
    "questions",
    "messages",
    "response_format",
    "tools",
    "tool_choice",
    "temperature",
    "reasoning_effort",
    "reasoning",
    "max_tokens",
    "max_completion_tokens",
    "top_p",
    "stream",
    "stream_options",
    "parallel_tool_calls",
    "stop",
    "seed",
    "frequency_penalty",
    "presence_penalty",
    "extra_body",
    "chat_template_kwargs",
    "thinking",
    "keep_alive",
    "n",
    "logprobs",
    "top_logprobs",
}


def gateway():
    try:
        base = urlsplit(os.getenv("LLM_BASE_URL", "").strip())
    except ValueError:
        return None
    key = os.getenv("LITELLM_LOGS_API_KEY", "").strip()
    if not key or base.scheme != "https" or not base.hostname or base.username or base.password:
        return None
    return f"https://{base.netloc}", key


def parsed(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def extract(ref, data):
    # Never retain proxy headers, authorization, caller metadata or upstream URLs.
    for field, want in (("litellm_call_id", "call"), ("session_id", "trace")):
        if data.get(field) and str(data[field]) != ref[want]:
            return None, "identity_mismatch"
    request = parsed(data.get("proxy_server_request"))
    body = parsed(request.get("body")) or request
    original = {k: body[k] for k in ref["fields"] if k in body and k in REQUEST_KEYS}
    if not original:
        return None, "empty_record"
    response = parsed(data.get("response"))
    answer = {
        k: response[k]
        for k in ("answers", "choices", "model", "usage", "id", "object", "created")
        if k in response
    }
    result = {
        "request": original,
        "response": answer,
        "gateway": {
            k: data[k]
            for k in (
                "model",
                "model_id",
                "model_group",
                "status",
                "startTime",
                "endTime",
                "prompt_tokens",
                "completion_tokens",
            )
            if k in data and isinstance(data[k], (int, float, str))
        },
    }
    if digest(original) != ref["hash"]:
        # A mismatched body may belong to a different request. Do not retain it.
        return None, "input_changed"
    if data.get("status") in {"failure", "failed", "error"} or "error" in response:
        return result, "gateway_failure"
    if ref["endpoint"] == "systemone":
        answers = answer.get("answers")
        if (
            not isinstance(answers, dict)
            or not answers
            or original.get("questions", {}).keys() - answers.keys()
        ):
            return result, "incomplete_response"
    elif not answer.get("choices"):
        return result, "incomplete_response"
    if ref.get("invalid_response") or not ref.get("output_hash"):
        return result, "incomplete_response"
    if output_hash(ref["endpoint"], answer) != ref["output_hash"]:
        return result, "response_changed"
    return result, None


def _get(path, **options):
    config = gateway()
    if not config:
        return None, "configuration"
    base, key = config
    try:
        response = httpx.get(
            base + path,
            headers={"Authorization": f"Bearer {key}"},
            timeout=10,
            trust_env=False,
            follow_redirects=False,
            **options,
        )
        if response.status_code != 200:
            return None, f"http_{response.status_code}"
        return response.json(), None
    except httpx.HTTPError:
        return None, "transport"
    except ValueError:
        return None, "invalid_record"


def retrieve(ref):
    try:
        data, error = _get(f"/spend/logs/ui/{UUID(ref['call'])}")
        if error:
            return None, error
        return extract(ref, parsed(data))
    except (ValueError, TypeError, AttributeError):
        return None, "invalid_record"


def check_trace(ref):
    """Diagnose a persistent 403 with the same restricted credential, once per retry cycle."""
    config = gateway()
    if not config:
        return None, "configuration"
    if config[1] == os.getenv("LLM_API_KEY", "").strip():
        return None, "same_credentials"
    try:
        trace = str(UUID(ref["trace"]))
        sent = datetime.fromisoformat(ref["sent"]).astimezone(timezone.utc)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None, "invalid_reference"
    data, error = _get(
        "/spend/logs/v2",
        params={
            "session_id": trace,
            "start_date": (sent - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
            "end_date": (sent + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    if error:
        return None, "trace_" + error
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None, "trace_invalid"
    if not rows:
        return None, "trace_empty"
    # Never guess among batched calls or use unscoped list entries.
    if any(not isinstance(row, dict) or row.get("session_id") != trace for row in rows):
        return None, "trace_unverified"
    if any(row.get("litellm_call_id") == ref["call"] for row in rows):
        return None, "call_listed_but_denied"
    if len(rows) != 1 or (
        isinstance(data, dict) and (data.get("total_pages", 1) != 1 or data.get("total", 1) != 1)
    ):
        return None, "trace_ambiguous"
    try:
        actual = str(UUID(rows[0]["litellm_call_id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return None, "trace_invalid"
    # Older captures only knew the requested ID. Require both fingerprints before
    # retaining anything recovered under a different gateway-issued ID.
    if ref.get("receipt") in {"matched", "changed"} or not ref.get("output_hash"):
        return None, "trace_id_conflict"
    exchange, error = retrieve({**ref, "call": actual})
    if error:
        return None, "trace_" + error
    exchange["gateway"]["lookup"] = "verified_trace"
    return exchange, None


def tick():
    # Lease one attempt, releasing the DB connection before network I/O.
    with db.get_conn() as conn:
        item = conn.execute("""WITH next AS (
            SELECT case_id,position FROM feedback_calls WHERE state='pending' AND due<=now()
            ORDER BY due,case_id LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE feedback_calls c SET attempts=attempts+1,due=now()+interval '2 minutes'
            FROM next WHERE c.case_id=next.case_id AND c.position=next.position RETURNING c.case_id,c.position,c.attempts,c.reference""").fetchone()
        conn.commit()
    if not item:
        return False
    ref = item["reference"]
    exchange, error = retrieve(ref)
    attempts = item["attempts"]
    if error == "http_403" and attempts > len(DELAYS):
        exchange, error = check_trace(ref)
        logger.info(
            "[feedback] detail_http=403 receipt=%s trace_result=%s",
            ref.get("receipt", "unknown"),
            error or "recovered",
        )
    delay = 0
    if not error:
        state = "captured"
    elif exchange:
        state = "partial"
    elif attempts <= len(DELAYS) and error not in {
        "identity_mismatch",
        "input_changed",
        "configuration",
        "http_401",
    }:
        state = "pending"
        delay = DELAYS[attempts - 1]
    else:
        state = "unavailable"
    with db.get_conn() as conn:
        conn.execute(
            """UPDATE feedback_calls SET exchange=coalesce(%s,exchange),state=%s,failure=%s,due=now()+make_interval(secs=>%s)
            WHERE case_id=%s AND position=%s AND attempts=%s AND state='pending'""",
            (
                Jsonb(exchange) if exchange else None,
                state,
                error,
                delay,
                item["case_id"],
                item["position"],
                attempts,
            ),
        )
        conn.commit()
    log = logger.warning if state in ("partial", "unavailable") else logger.info
    log(
        "[feedback] capture endpoint=%s stage=%s state=%s reason=%s attempt=%d retry_s=%d",
        ref["endpoint"],
        ref["stage"],
        state,
        error or "ok",
        attempts,
        delay,
    )
    return True


def _loop():
    while not _stop.is_set():
        try:
            if tick():
                continue
        except Exception as exc:
            logger.warning("[feedback] capture worker error=%s", type(exc).__name__)
        _stop.wait(5)


def start_worker():
    global _thread
    if _thread and _thread.is_alive():
        return
    logger.info("[feedback] capture worker started configured=%s", bool(gateway()))
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="feedback-capture", daemon=True)
    _thread.start()


def stop_worker():
    _stop.set()
    if _thread:
        _thread.join(timeout=12)
