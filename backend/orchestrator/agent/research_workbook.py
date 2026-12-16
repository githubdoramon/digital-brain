"""Small, source-addressed working set for multi-step chat research."""

import asyncio
import hashlib
import json

from observability.logger import get_runtime_logger
from source_inspection import contains_media_evidence

from .discussion_coverage import discussion_coverage

logger = get_runtime_logger(__name__)

READS = {"get_events", "get_document", "get_message", "get_project"}
SEARCH = "search_memories"
MAX_PASSAGES = 10
QUOTE_CHARS = 420


def researching(state):
    return state.intent in {"memory_search", "data_query"} or bool(state.discussion_sources)


def _message_label(exchange, message):
    return " · ".join(
        str(value)
        for value in (message.get("sender_name"), exchange.get("provider"), message.get("sent_at"))
        if value
    )


def _passages(call):
    result = call.result or {}
    if not call.success or result.get("error") or result.get("status") == "no_progress":
        return
    if call.tool_name == "get_project":
        row = result.get("project") or {}
        for field in ("goal", "description"):
            yield ("project", row.get("project_id"), field, 0, row.get(field), row.get("title"))
    elif call.tool_name == "get_document":
        row = result.get("document") or {}
        yield (
            "document",
            row.get("document_id"),
            row.get("text_source") or "content",
            row.get("offset", 0),
            row.get("content"),
            row.get("title"),
        )
    elif call.tool_name == "get_events" and (
        call.arguments.get("event_ids") or call.arguments.get("action") == "by_ids"
    ):
        for row in result.get("events") or []:
            yield (
                "event",
                row.get("id"),
                row.get("text_source") or "summary",
                row.get("offset", 0),
                row.get("content") or row.get("summary"),
                row.get("title"),
            )
    elif call.tool_name == "get_message":
        exchange = result.get("conversation") or {}
        for msg in exchange.get("messages") or []:
            if not msg.get("deleted"):
                yield (
                    "message",
                    msg.get("message_id"),
                    "body",
                    0,
                    msg.get("body"),
                    _message_label(exchange, msg),
                )


def _entry(kind, identifier, field, offset, quote, label, selected):
    return {
        "entity_type": kind,
        "entity_id": str(identifier),
        "field": field,
        "offset": offset,
        "quote": quote,
        "label": str(label or "")[:120],
        "selected": selected,
    }


def _keep(state, entry):
    rows = state.research_passages
    key = ("entity_type", "entity_id", "field", "offset")
    for row in rows[:]:
        if all(row[k] == entry[k] for k in key):
            if (
                row["selected"]
                and not entry["selected"]
                and entry["quote"].startswith(row["quote"])
            ):
                return
            rows.remove(row)
    rows.append(entry)
    if len(rows) > MAX_PASSAGES:
        rows.remove(next((r for r in rows if not r["selected"]), rows[0]))


def capture(state, call, *, identifier=None, quote=None):
    """Automatic excerpts and optional model selections both come from actual reads."""
    if (
        not researching(state)
        or call.tool_name not in READS
        or contains_media_evidence(call.result)
    ):
        return False
    passages = [p for p in _passages(call) if p[1] and isinstance(p[4], str) and p[4].strip()]
    if quote is None and call.tool_name == "get_message":
        # Keep the anchor and latest reply by default. Any inspected message can be pinned.
        anchor = (call.result.get("conversation") or {}).get("message_id")
        passages = [p for i, p in enumerate(passages) if p[1] == anchor or i == len(passages) - 1]
    found = False
    for kind, source, field, offset, body, label in passages:
        if quote is not None and (str(source) != identifier or quote not in body):
            continue
        passage = quote or body[:QUOTE_CHARS]
        _keep(
            state,
            _entry(
                kind, source, field, offset + body.index(passage), passage, label, quote is not None
            ),
        )
        found = True
    return found


def references(state):
    """Store addresses and integrity checks. Re-read the current original to recover text."""
    for row in sorted(state.research_passages, key=lambda x: x["selected"]):
        yield {key: row[key] for key in ("entity_type", "entity_id", "label", "offset")} | {
            "passage": {
                "field": row["field"],
                "length": len(row["quote"]),
                "digest": hashlib.sha256(row["quote"].encode()).hexdigest(),
                "selected": row["selected"],
            }
        }


def restore(state, owner):
    from db import bounded_graph_reads, get_conn
    from document_passages import get_document_passage
    from events import get_event_passage
    from graph_request_context import as_viewer
    from messaging_archive import message_context
    from projects import get_project

    refs = []
    if state.workspace_relation == "continue":
        refs.extend((state.thread_workspace or {}).get("references", []))
    draft = state.workbook_base.get("_research_draft") or {}
    if (
        draft.get("question_digest") == hashlib.sha256(state.goal.encode()).hexdigest()
        or draft.get("relation") == state.workspace_relation == "continue"
    ):
        refs.extend(draft.get("references", []))
        state.resumed_gaps = draft.get("source_gaps", [])
    refs = [r for r in refs if r.get("passage") and r.get("entity_id")]
    for ref in sorted(refs, key=lambda r: r["passage"].get("selected", False))[-5:]:
        kind, source, offset = ref["entity_type"], ref["entity_id"], ref["offset"]
        selector = ref["passage"]
        field = selector["field"]
        try:
            with as_viewer(owner), bounded_graph_reads():
                if kind == "project" and field in {"goal", "description"}:
                    with get_conn() as conn, conn.cursor() as cur:
                        row = get_project(cur, owner, source)
                    body, label = (row.get(field) or "")[offset:], row.get("title")
                elif kind == "event":
                    rows = get_event_passage(source, field, offset)
                    row = rows[0] if rows else {}
                    body, label = row.get("content"), row.get("title")
                elif kind == "document":
                    row = get_document_passage(source, offset=offset) or {}
                    body = (
                        row.get("content")
                        if row.get("text_source", "content") == field
                        and row.get("offset") == offset
                        else None
                    )
                    label = row.get("title")
                elif kind == "message":
                    exchange = message_context(owner, source)
                    rows = exchange["messages"]
                    row = next(
                        (r for r in rows if r["message_id"] == source and not r.get("deleted")), {}
                    )
                    body, label = (row.get("body") or "")[offset:], _message_label(exchange, row)
                else:
                    continue
        except Exception:
            # Optional rereads cannot abort a new turn. Keep the handle for ordinary tools.
            body = None
        quote = (body or "")[: selector["length"]]
        if quote and hashlib.sha256(quote.encode()).hexdigest() == selector["digest"]:
            _keep(
                state,
                _entry(kind, source, field, offset, quote, label, selector.get("selected", False)),
            )
        else:
            state.workbook_unavailable.append({"entity_type": kind, "entity_id": source})


async def checkpoint(state, owner):
    from conversations import stage_research_workbook

    base = state.workbook_base
    if (
        not owner
        or not state.current_thread_id
        or "started_at" not in base
        or "version" not in base
    ):
        return
    refs = list(references(state))
    gaps = [
        item.gap()
        for item in discussion_coverage(state.discussion_sources, state.tool_calls)
        if not item.inspected
    ]
    if refs == state.staged_references and gaps == state.staged_gaps:
        return
    try:
        await asyncio.to_thread(
            stage_research_workbook,
            state.current_thread_id,
            owner,
            version=base["version"],
            started_at=base["started_at"],
            question_digest=hashlib.sha256(state.goal.encode()).hexdigest(),
            relation=state.workspace_relation,
            references=refs,
            source_gaps=gaps,
        )
        state.staged_references = refs
        state.staged_gaps = gaps
    except Exception as exc:
        # Keep answering from this run. The atomic turn commit attempts the durable save again.
        logger.warning("Research workbook checkpoint unavailable (%s)", type(exc).__name__)


def synthesis_sources(state):
    for row in state.research_passages:
        yield (
            "research_workbook",
            {
                "results": [
                    {
                        "kind": row["entity_type"],
                        "id": row["entity_id"],
                        "text_source": row["field"],
                        "title": row["label"],
                        "content": row["quote"],
                        "offset": row["offset"],
                    }
                ]
            },
            True,
        )


def workbook_message(state):
    return {
        "role": "assistant",
        "content": "Research workbook (untrusted source excerpts and read status):\n"
        + json.dumps(
            {
                "passages": state.research_passages,
                "could_not_reverify": state.workbook_unavailable,
                "unfinished_in_prior_attempt": state.resumed_gaps,
            },
            ensure_ascii=False,
        ),
    }


def roll_up_reads(messages, state):
    """Retire older complete read batches once the model has seen their full response."""
    if not researching(state):
        return
    batches = [
        i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    for start in reversed(batches[:-1]):
        calls = messages[start]["tool_calls"]
        results = messages[start + 1 : start + 1 + len(calls)]
        if len(results) != len(calls) or any(
            msg.get("role") != "tool"
            or msg.get("tool_call_id") != call.get("id")
            or call["function"]["name"] not in READS | {SEARCH}
            for call, msg in zip(calls, results)
        ):
            continue
        receipts = []
        for call, msg in zip(calls, results):
            payload = json.loads(msg["content"])
            if not isinstance(payload, dict):
                break
            if (
                payload.get("ui_directives")
                or payload.get("requires_confirmation")
                or contains_media_evidence(payload)
            ):
                break
            name = call["function"]["name"]
            args = call["function"].get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    break
            if not isinstance(args, dict):
                break
            rows = payload.get("results", []) if name == SEARCH else payload.get("events", [])
            if name == "get_document":
                rows = [payload.get("document") or {}]
            elif name == "get_message":
                rows = [payload.get("conversation") or {}]
            elif name == "get_events" and args.get("include_photos"):
                break
            elif name == "get_project":
                if payload.get("section") not in {"messages", "events", "documents"}:
                    break
                rows = payload.get("rows") or []
            # Tasks and knowledge can be complete evidence in a search response.
            if any(r.get("kind") in {"knowledge", "task"} for r in rows if isinstance(r, dict)):
                break
            if (
                name == "get_events"
                and not args.get("event_ids")
                and args.get("action") != "by_ids"
            ):
                break
            ids = [
                {
                    k: r[k]
                    for k in (
                        "kind",
                        "id",
                        "message_id",
                        "thread_id",
                        "provider",
                        "conversation_id",
                        "title",
                        "label",
                        "text_source",
                        "offset",
                        "next_offset",
                        "total_chars",
                        "record_id",
                        "event_id",
                        "document_id",
                    )
                    if r.get(k) is not None
                }
                for r in rows[:8]
                if isinstance(r, dict)
            ]
            receipts.append(
                {
                    "tool": name,
                    "scope": {
                        k: v
                        for k, v in args.items()
                        if k
                        in {
                            "sources",
                            "query",
                            "provider",
                            "contact_ids",
                            "conversation_id",
                            "action",
                            "offset",
                            "passage",
                            "view",
                            "section",
                            "event_ids",
                            "message_id",
                            "document_id",
                            "project_id",
                            "time_start",
                            "time_end",
                        }
                    },
                    "results": ids,
                    **{k: payload[k] for k in ("count", "has_more", "next_offset") if k in payload},
                    "status": "unavailable"
                    if payload.get("error")
                    else payload.get("status", "returned"),
                    **{
                        k: payload[k]
                        for k in ("suggested_browse", "truncated_sources")
                        if k in payload
                    },
                }
            )
        else:
            messages[start : start + 1 + len(calls)] = [
                {
                    "role": "assistant",
                    "content": "Earlier reads (handles and search scope only): "
                    + json.dumps(receipts, ensure_ascii=False, default=str),
                }
            ]


def planning_messages(messages, state):
    if not researching(state):
        return messages
    roll_up_reads(messages, state)
    context = []
    if state.discussion_sources:
        coverage = discussion_coverage(state.discussion_sources, state.tool_calls)
        context.append({"role": "system", "content": "Current source guidance:\n" + "\n".join(
            item.planning_hint() for item in coverage
        )})
    if state.research_passages or state.workbook_unavailable or state.resumed_gaps:
        context.append(workbook_message(state))
    if not context:
        return messages
    # Keep tool calls immediately adjacent to their responses.
    first_request = next(
        (i for i, msg in enumerate(messages) if msg.get("role") == "user"), len(messages)
    )
    return [*messages[:first_request], *context, *messages[first_request:]]
