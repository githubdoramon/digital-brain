"""Run via docker exec -i -w /app mem-orchestrator python - . No replay or provider calls."""

import contextlib
import json
import logging
import os
import re
import sys
from collections import Counter
from pathlib import Path

OUT = sys.stdout
FIELDS = {
    "operation": {
        "open_work_completion", "attendance_review", "work_review", "saved_wait_review",
        "dependency_stake", "direct_owner_request", "document_resolution", "claim_relevance",
        "knowledge_summary", "completion_review", "conversation_completion_review", "scheduled_intelligence",
    },
    "reasoning_effort": {"low", "medium", "high", "xhigh"},
    "stage": {"extraction", "reconciliation"},
    "finish_reason": {"length", "stop", "content_filter"},
    "provider_param": {
        "messages",
        "model",
        "response_format",
        "max_tokens",
        "max_completion_tokens",
        "reasoning_effort",
        "reasoning",
        "temperature",
        "stream",
        "tools",
    },
    "provider_code": {
        "invalid_value",
        "unsupported_value",
        "unsupported_parameter",
        "invalid_request_error",
        "context_length_exceeded",
        "invalid_json_schema",
        "model_not_found",
        "string_above_max_length",
        "content_filter",
    },
    "error_type": {
        "LLMRequestRejected",
        "LLMOutputExhaustedError",
        "SourceBatchSplit",
        "InvalidModelOutput",
    },
}
NUMBERS = [
    "attempt",
    "source_parts",
    "candidates",
    "input_estimate",
    "input_budget",
    "initial_output_budget",
    "output_budget",
    "http_status",
    "limit",
    "input_limit",
    "context_limit",
    "elapsed_seconds",
    "visible_chars",
    "reasoning_chars",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
]


def emit(**record):
    print(json.dumps(record, sort_keys=True, allow_nan=False), file=OUT, flush=True)


def safe_details(raw):
    outer = raw if isinstance(raw, dict) else {}
    inner = outer.get("details")
    inner = inner if isinstance(inner, dict) else {}
    result = {}
    for key in NUMBERS:
        value = inner.get(key, outer.get(key))
        if type(value) in (float, int) and 0 <= value < 10**10:
            result[key] = value
    for key, allowed in FIELDS.items():
        value = inner.get(key, outer.get(key))
        if isinstance(value, str) and value in allowed:
            result[key] = value
    if outer.get("truncated") is True:
        result["truncated"] = True
    return result


def run():
    import db
    from intelligence_context import get_smart_model, request_limits

    settings = {}
    for key in (
        "LLM_CONTEXT_WINDOW_TOKENS",
        "LLM_CONTEXT_WINDOW_SMART_TOKENS",
        "LLM_MAX_OUTPUT_TOKENS",
        "KNOWLEDGE_CONTEXT_WINDOW_TOKENS",
        "KNOWLEDGE_MAX_OUTPUT_TOKENS",
        "KNOWLEDGE_CONTEXT_MARGIN_TOKENS",
    ):
        value = os.getenv(key, "")
        if re.fullmatch("[0-9]{1,10}", value):
            settings[key] = int(value)
    try:
        model = get_smart_model()
        if re.fullmatch(r"[a-zA-Z0-9_./:+-]{1,150}", model) and not model.startswith(
            ("sk-", "http")
        ):
            settings["current_model"] = model
        settings["fresh_process_input_output"] = request_limits()
    except Exception:
        settings["limits_unavailable"] = True
    try:
        services = json.loads(Path("config/service_manifest.json").read_text())["services"]
        sha = next(s["git_sha"] for s in services if s["id"] == "orchestrator")
        if re.fullmatch("[0-9a-f]{7,40}", sha):
            settings["commit"] = sha
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        pass
    emit(settings=settings)
    with db.get_conn(
        connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=15000 -c lock_timeout=1000 -c jit=off",
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            if cur.fetchone()["transaction_read_only"] != "on":
                raise RuntimeError()
            owner = os.getenv("REPORT_OWNER")
            if not owner:
                cur.execute("SELECT user_email FROM intelligence_state LIMIT 2")
                owners = cur.fetchall()
                if len(owners) != 1:
                    emit(owner_required=True)
                    return
                owner = owners[0]["user_email"]
            db.bind_graph_owner(cur, owner)
            cur.execute("SELECT set_config('brain.request_owner',%s,true)", (owner,))
            cur.execute(
                """SELECT f.error_code, f.review, f.knowledge_only,
                    f.next_attempt_at IS NULL AS paused, f.attempts, f.batch_limit,
                    (f.failed_at AT TIME ZONE 'UTC')::date AS day, f.error_details,
                    p.kind, p.learnable, p.source_id IS NOT NULL AS projected,
                    done.skip_reason IS NOT NULL AS skipped, done.source_id IS NOT NULL AS processed
                FROM intelligence_failures f
                LEFT JOIN intelligence_source_parts p ON p.owner_email=f.user_email
                    AND p.source_id=f.source_id AND p.part=f.part
                LEFT JOIN intelligence_processed done ON done.user_email=f.user_email
                    AND done.source_id=f.source_id AND done.part=f.part
                WHERE f.user_email=%s AND f.error_code IN ('output_exhausted','invalid_request')""",
                (owner,),
            )
            groups = Counter()
            totals = Counter()
            for row in cur:
                error = row["error_code"]
                totals[error] += 1
                state = (
                    "skipped"
                    if row["skipped"]
                    else "already_processed"
                    if row["processed"] and not row["review"]
                    else "missing_projection"
                    if not row["projected"]
                    else "unlearnable"
                    if not row["learnable"]
                    else "outstanding_candidate"
                )
                group = dict(
                    error=error,
                    review=row["review"],
                    history=row["knowledge_only"],
                    paused=row["paused"],
                    attempts=row["attempts"],
                    batch_limit=row["batch_limit"],
                    day=str(row["day"]),
                    state=state,
                    kind=row["kind"]
                    if row["kind"] in ("event", "message", "document")
                    else "other",
                    **safe_details(row["error_details"]),
                )
                groups[json.dumps(group, sort_keys=True)] += 1
            for group, count in groups.most_common():
                emit(**json.loads(group), count=count)
            emit(finished=True, totals=totals)
        conn.rollback()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with (
        open(os.devnull, "w") as sink,
        contextlib.redirect_stdout(sink),
        contextlib.redirect_stderr(sink),
    ):
        try:
            run()
        except Exception as exc:
            emit(error=type(exc).__name__, sqlstate=getattr(exc, "sqlstate", None))
            sys.exit(1)
