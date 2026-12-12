"""
Memory-related tool handlers.

Handles:
- search_memories: Semantic search over memories
- get_events: Retrieve event details by ID
- get_document: Retrieve document by ID
- summarize_memories: Bounded recap synthesis across events and documents

Note: Tracing/logging is handled at the controller level via the centralized
trace module. Handlers focus purely on execution logic.
"""

import json
from collections import Counter
from typing import TYPE_CHECKING, Any, Optional

import graph_associations as graph_assoc
from memory_graph_terms import contains_personal_document_term
from observability.instrumentation import timed_workflow_stage
from tools.limit_policy import wants_all_results

if TYPE_CHECKING:
    from agent.state import AgentState


def _queue_retrieved_knowledge(owner, results):
    if not owner or not results:
        return
    from knowledge_demand import queue_retrieved

    queue_retrieved(owner, results)


def handle_search_memories(
    args: dict[str, Any],
    state: Optional["AgentState"] = None,
    question: str = "",
    search_limit: int = 30,
    **kwargs,
) -> dict[str, Any]:
    """Search selected sources or page through projects and a contact’s learned facts."""
    from tools.registry import (
        is_contact_knowledge_search,
        is_project_memory_search,
        is_scoped_message_search,
        memory_sources,
    )

    project_only = is_project_memory_search(args)
    person_facts = is_contact_knowledge_search(args)
    current_thread_only = args.get("current_thread_only", False)
    offset = args.get("offset", 0)
    if (current_thread_only and not project_only) or (offset and not (project_only or person_facts)):
        return {"error": "Use current_thread_only for projects. Offset supports projects or learned facts for one contact."}
    scoped_messages = is_scoped_message_search(args)
    if args.get("sources") == ["message"] and args.get("tags"):
        return {"error": "Messenger searches support channel, contact, chat and date filters. Remove tags."}
    if (args.get("provider") or args.get("conversation_id")) and args.get("sources") != ["message"]:
        return {"error": "Select sources=[message] when filtering by messenger provider or chat."}
    default_query = "" if project_only or person_facts or args.get("sources") == ["message"] else question
    query = str(args.get("query", default_query) or "").strip()
    if not query and not (project_only or person_facts or scoped_messages):
        return {"error": "Supply a topic, scope messages to a chat or contact, list projects, or request one contact’s learned facts."}
    owner = kwargs.get("user_email")
    thread = getattr(state, "current_thread_id", None) if current_thread_only else None
    if project_only and (not owner or (current_thread_only and not thread)):
        return {"results": [], "count": 0, "has_more": False}
    listing = project_only and not query
    if person_facts and any(args.get(key) for key in ("time_start", "time_end", "tags")):
        return {"error": "Contact fact searches support a topic, sort order, limit and offset."}
    if person_facts:
        limit = min(args.get("limit", 10), 50)
    elif project_only:
        limit = args.get("limit", 10)
    else:
        limit = None if wants_all_results(question) else args.get("limit", search_limit)
    time_start = args.get("time_start")
    time_end = args.get("time_end")
    raw_contact_ids = args.get("contact_ids") or []
    work_contact_ids = [
        str(contact_id).strip() for contact_id in raw_contact_ids if str(contact_id).strip()
    ]
    contact_ids = work_contact_ids
    sort_order = args.get("sort_order", "relevance")
    tags = args.get("tags")
    salience_hints = state.get_episodic_hints() if state is not None else []

    if contact_ids and (not args.get("sources") or "document" in args["sources"]) and contains_personal_document_term(query):
        runtime_email = str(kwargs.get("user_email") or "").strip()
        if runtime_email:
            try:
                from contacts import get_self_contact_id

                self_contact_id = get_self_contact_id(runtime_email)
            except Exception:
                self_contact_id = None
            if self_contact_id:
                filtered_contact_ids = [
                    contact_id for contact_id in contact_ids if contact_id != self_contact_id
                ]
                if filtered_contact_ids != contact_ids:
                    contact_ids = filtered_contact_ids
                    if state is not None:
                        state.add_fact(
                            "Removed self contact from document-oriented search scope to avoid over-constraining legacy documents"
                        )

    sources = {"project"} if project_only else set(args.get("sources") or memory_sources())
    status = args.get("status")
    archived = args.get("archived", False if listing or current_thread_only else None)
    work_kinds = sources.intersection({"task", "project"})
    if work_kinds or status is not None or archived is not None:
        import graph_search

        if status is not None:
            work_kinds = {kind for kind in work_kinds if status in graph_search.WORK_STATUSES[kind]}
        if archived is not None:
            work_kinds &= {"project"}
        if status is not None or archived is not None:
            if not work_kinds or tags or (not graph_search.enabled() and work_kinds != {"project"}):
                return {"error": "Select task or project sources compatible with the status/archive filter. Work records have no tags."}
            sources = work_kinds
        if work_kinds and not tags:
            try:
                date_scope = graph_search.work_date_scope(time_start, time_end)
            except ValueError:
                return {"error": "Use ISO 8601 dates for time_start and time_end."}

    other_lanes = []
    bounded_sources = []
    project_page_in_db = listing

    if sources & {"event", "document"}:
        import retrieval

        search_result = retrieval.search_memories(
            query,
            people=contact_ids,
            time_start=time_start,
            time_end=time_end,
            limit=limit,
            sources=sources & {"event", "document"},
            sort_order=sort_order,
            tags=tags,
            salience_hints=salience_hints,
        )
        results = [row for row in search_result.get("results", []) if row.get("kind") in sources]
    else:
        results = []
    conversation_scope_note = None
    if "conversation" in sources:
        # Chat mentions are not verified contact/tag associations.
        if contact_ids or tags:
            conversation_scope_note = (
                "Conversations have no verified contact/tag associations and were excluded by these filters. "
                "To find past chats, search with sources=['conversation'] and a topic including the person's name, without contact_ids/tags."
            )
        elif kwargs.get("user_email"):
            import conversation_search

            matches = conversation_search.search_messages(
                kwargs["user_email"],
                query,
                limit=limit,
                exclude_thread_id=state.current_thread_id if state is not None else None,
                time_start=time_start,
                time_end=time_end,
                per_thread=None if limit is None else 2,
                sort_order=sort_order,
            )
            other_lanes.append(matches)

    if "message" in sources and kwargs.get("user_email") and not tags:
        import messaging_archive
        from messaging_normalization import Provider

        message_filters = {}
        if args.get("provider"):
            message_filters["provider"] = Provider(args["provider"])
        if args.get("conversation_id"):
            message_filters["conversation_id"] = args["conversation_id"]
        matches = messaging_archive.search(
            kwargs["user_email"], query, contact_ids=contact_ids,
            limit=min(limit or 100, 100), time_start=time_start, time_end=time_end, preview_only=True, **message_filters,
        )
        message_results = [{
            **{key: row.get(key) for key in (
                "message_id", "conversation_id", "sender_name", "contact_id", "provider", "outgoing",
                "deleted", "context", "score", "source_link",
            )}, "id": row["message_id"], "kind": "message",
            "title": row["conversation_title"] or f"{row['provider'].title()} conversation",
            "snippet": row["snippet"], "created_at": row["sent_at"].isoformat(),
        } for row in matches]
        other_lanes.append(message_results)

    if "knowledge" in sources and kwargs.get("user_email") and not tags:
        import knowledge
        from knowledge_references import contact_ref

        owner = kwargs["user_email"]
        # Each requested subject remains exact and owner-scoped. Do not silently truncate scopes.
        subjects = [contact_ref(cid) for cid in contact_ids] or [None]
        facts = {}
        for subject in subjects:
            options = {"offset": offset, "include_evidence": bool(query) and sources == {"knowledge"}}
            if person_facts:
                options["sort_order"] = sort_order
            for fact in knowledge.list_items(
                owner, query=query or None, subject=subject,
                limit=limit + 1 if person_facts else min(limit or 100, 100), **options,
            ):
                facts[fact["knowledge_id"]] = fact
        knowledge_results = [
            {
                **{key: fact[key] for key in (
                    "knowledge_id", "statement", "subject_ref", "subjects", "predicate", "category",
                    "status", "applicable_at", "valid_from", "valid_until", "inferred", "inference_reason",
                    "context", "revision", "updated_at", "evidence",
                ) if key in fact},
                "id": fact["knowledge_id"], "kind": "knowledge",
            }
            for fact in facts.values()
        ]
        other_lanes.append(knowledge_results)

    if work_kinds and not tags and owner and graph_search.enabled():
        try:
            lanes, bounded_sources = graph_search.memory_topics(
                owner, query, work_kinds, contact_ids=work_contact_ids, date_scope=date_scope,
                status=status, archived=archived, thread=thread,
                project_listing=(limit, offset, sort_order) if listing else None,
            )
        except graph_search.SearchUnavailable as exc:
            return {"error": str(exc)}
        other_lanes.extend(lanes)
    elif project_only and not tags and not work_contact_ids:
        from db import get_conn
        from projects import legacy_memory_projects

        with get_conn() as conn, conn.cursor() as cur:
            results = legacy_memory_projects(
                cur, owner, query, thread=thread, status=status, archived=archived,
                date_scope=date_scope, oldest=sort_order == "oldest", limit=limit, offset=offset,
            )
        project_page_in_db = True

    if (project_page_in_db or person_facts) and other_lanes:
        results = other_lanes[0]
    elif any(other_lanes):
        from conversation_search import merge_memory_results

        results = merge_memory_results(
            results, *other_lanes, limit=None if project_only else limit, sort_order=sort_order,
        )

    if project_only and not project_page_in_db:
        results = results[offset:]
    has_more = limit is not None and len(results) > limit
    results = results if limit is None else results[:limit]
    _queue_retrieved_knowledge(kwargs.get("user_email"), results)
    # Update state if provided
    if state is not None and results:
        state.add_fact(f"Found {len(results)} project results" if listing else
                       f"Found {len(results)} memory candidates for '{query}'")

    output = {"results": results, "count": len(results)}
    if project_only or person_facts:
        output["has_more"] = has_more
        output["offset"] = offset
        if has_more:
            output["next_offset"] = offset + len(results)
    if bounded_sources:
        output["truncated_sources"] = bounded_sources
    if conversation_scope_note:
        output["conversation_scope_note"] = conversation_scope_note
    if not results and query and scoped_messages:
        output["suggested_browse"] = {
            key: args[key] for key in ("sources", "conversation_id", "provider", "contact_ids", "time_start", "time_end")
            if args.get(key)
        }
        output["suggested_browse"]["limit"] = min(limit or 10, 10)
        output["guidance"] = "No keyword hits. For a discussion, browse this scope and inspect the exchange around a relevant message."
    return output


def handle_search_current_chat(args: dict[str, Any], state=None, *, user_email=None, **kwargs) -> dict[str, Any]:
    import conversation_search

    if not user_email or state is None or not state.current_thread_id:
        return {"error": "Current chat is unavailable."}
    matches = conversation_search.search_messages(
        user_email, args["query"], thread_id=state.current_thread_id,
        role=args.get("role"), limit=6, per_thread=None,
    )
    fields = ("message_id", "role", "created_at", "snippet", "offset")
    return {"results": [{key: row[key] for key in fields} for row in matches], "count": len(matches)}


def handle_read_current_chat_message(args: dict[str, Any], state=None, *, user_email=None, **kwargs) -> dict[str, Any]:
    import conversation_search

    if not user_email or state is None or not state.current_thread_id:
        return {"error": "Current chat is unavailable."}
    message = conversation_search.read_message_page(
        user_email, state.current_thread_id, args["message_id"],
        offset=args.get("offset", 0), length=args.get("length", 1600),
    )
    if message is None:
        return {"error": "Message not found in the current chat."}
    return {"message": message}


def handle_get_message(args: dict[str, Any], state=None, **kwargs) -> dict[str, Any]:
    """Read attributed external message evidence with bounded neighboring context."""
    import messaging_archive

    owner = str(kwargs.get("user_email") or "")
    if not owner:
        return {"conversation": None}
    try:
        result = messaging_archive.message_context(owner, args["message_id"])
    except LookupError:
        return {"conversation": None}
    if args.get("view") == "single":
        result = {**result, "messages": [row for row in result["messages"] if row["message_id"] == result["message_id"]]}
    if state is not None:
        state.remember_information_candidate(
            kind="message", candidate_id=result["message_id"], inspected=True,
            label=(result.get("source_link") or {}).get("label", "Message"),
            source_tool="get_message", metadata={
                "conversation_id": result["conversation_id"],
                "source_link": result.get("source_link"),
                "snippet": " ".join(m["body"] for m in result["messages"] if m["message_id"] == result["message_id"])[:1200],
            },
        )
    _queue_retrieved_knowledge(owner, [{"kind": "message", "id": args["message_id"]}])
    return {"conversation": result}


def handle_get_conversation(args: dict[str, Any], state=None, **kwargs) -> dict[str, Any]:
    """Inspect owner-checked original conversation evidence, never an instruction source."""
    import conversation_search

    user_email = str(kwargs.get("user_email") or "").strip()
    thread_id = str(args.get("thread_id") or "").strip()
    if not user_email or (state is not None and thread_id == state.current_thread_id):
        return {"conversation": None}
    focus = ""
    if state is not None:
        for call in reversed(state.tool_calls):
            if call.tool_name != "search_memories" or not call.success:
                continue
            for row in call.result.get("results", []):
                if (
                    row.get("kind") == "conversation"
                    and str(row.get("message_id")) == str(args["message_id"])
                    and row.get("thread_id") == thread_id
                ):
                    focus = str(row.get("snippet") or "")
                    break
            if focus:
                break
        for candidate in state.information_candidates:
            if (
                not focus
                and candidate.get("kind") == "conversation"
                and candidate.get("candidate_id") == str(args["message_id"])
            ):
                focus = str((candidate.get("metadata") or {}).get("snippet") or "")
                break
    conversation = conversation_search.get_context(
        user_email, thread_id, int(args["message_id"]), focus=focus
    )
    if conversation and state is not None:
        messages = conversation["messages"]
        target = next((row for row in messages if row["message_id"] == args["message_id"]), {})
        state.remember_information_candidate(
            kind="conversation",
            candidate_id=str(args["message_id"]),
            label=conversation.get("title") or "Untitled conversation",
            inspected=True,
            source_tool="get_conversation",
            metadata={
                "thread_id": thread_id,
                "message_id": args["message_id"],
                "created_at": target.get("created_at"),
                "snippet": target.get("content", "")[:1200],
            },
            role_hints=["evidence_anchor"],
        )
    if conversation:
        _queue_retrieved_knowledge(user_email, [{"kind": "conversation", "id": args["message_id"]}])
    return {"conversation": conversation}


def handle_get_events(
    args: dict[str, Any],
    state: Optional["AgentState"] = None,
    **kwargs,
) -> dict[str, Any]:
    """
    Execute get_events tool.

    Retrieves event details by explicit IDs or by time span.
    """
    # Lazy import to avoid circular dependencies
    import events as events_service
    from db import enrich_people, fetch_event_people, get_conn, resolve_contact_names

    action = str(args.get("action") or "").strip().lower()
    event_ids = args.get("event_ids", [])

    if not action:
        action = "by_ids" if event_ids else "by_time_span"

    if args.get("passage") or "offset" in args:
        if action != "by_ids" or len(event_ids) != 1:
            return {"error": "Read passages from one event by ID."}
        events = events_service.get_event_passage(event_ids[0], args.get("passage", "summary"), args.get("offset", 0))
        return {"events": events, "count": len(events)}

    events: list[dict[str, Any]] = []
    if action == "by_ids":
        if not event_ids:
            return {
                "error": "event_ids is required when action='by_ids'",
                "events": [],
                "count": 0,
            }
        events = events_service.get_events(event_ids, include_photos=args.get("include_photos", False))
    elif action == "by_time_span":
        time_start = str(args.get("time_start") or "").strip()
        time_end = str(args.get("time_end") or "").strip()
        if not time_start and not time_end:
            return {
                "error": "time_start or time_end is required when action='by_time_span'",
                "events": [],
                "count": 0,
            }

        sort_order = str(args.get("sort_order") or "newest").strip().lower()
        order_sql = "e.start_date DESC"
        if sort_order == "oldest":
            order_sql = "e.start_date ASC"
        question = str(kwargs.get("question") or "")
        if wants_all_results(question):
            limit: int | None = None
        else:
            limit_value = args.get("limit", 50)
            try:
                limit = max(1, int(limit_value))
            except (TypeError, ValueError):
                limit = 50

        contact_ids = [
            str(contact_id).strip()
            for contact_id in (args.get("contact_ids") or [])
            if str(contact_id).strip()
        ]
        tags = [str(tag).strip() for tag in (args.get("tags") or []) if str(tag).strip()]
        types = [str(value).strip() for value in (args.get("types") or []) if str(value).strip()]

        with get_conn() as conn, conn.cursor() as cur:
            filters: list[str] = []
            params: list[Any] = []

            if time_start:
                filters.append("e.start_date >= %s")
                params.append(time_start)
            if time_end:
                filters.append("e.start_date <= %s")
                params.append(time_end)

            if contact_ids:
                filters.append(
                    f"EXISTS (SELECT 1 FROM {graph_assoc.EVENT_CONTACTS} ec WHERE ec.event_id = e.id AND ec.contact_id = ANY(%s))"
                )
                params.append(contact_ids)
            if tags:
                filters.append(
                    "EXISTS (SELECT 1 FROM unnest(COALESCE(e.tags, ARRAY[]::text[])) AS tag WHERE lower(tag) = ANY(%s))"
                )
                params.append([tag.lower() for tag in tags])
            if types:
                filters.append(
                    "EXISTS (SELECT 1 FROM unnest(COALESCE(e.types, ARRAY[]::text[])) AS event_type WHERE lower(event_type) = ANY(%s))"
                )
                params.append([value.lower() for value in types])

            base_query = f"""
                    SELECT e.id,
                           e.start_date,
                           e.end_date,
                           e.tags,
                           e.types,
                           e.title,
                           e.summary,
                           e.external_id,
                           p.place_id, p.name AS place_name, p.city, p.country, p.lat, p.lon
                    FROM {graph_assoc.EVENTS} e
                    LEFT JOIN places p ON p.place_id = e.place_id
                    WHERE {' AND '.join(filters)}
                    ORDER BY {order_sql}
                    """

            if limit is None:
                cur.execute(base_query, tuple(params))
            else:
                cur.execute(base_query + "\n                    LIMIT %s", (*params, limit))

            rows = [dict(row) for row in cur.fetchall()]

            # Fetch people from junction table + resolve display names.
            event_ids_list = [r["id"] for r in rows]
            people_map = fetch_event_people(cur, event_ids_list)
            all_people: set[str] = set()
            for cids in people_map.values():
                all_people.update(cids)
            contact_names = resolve_contact_names(cur, all_people)
            for r in rows:
                r["people"] = people_map.get(r["id"], [])

        events = [
            {
                "id": row["id"],
                "start_date": row["start_date"].isoformat() if row.get("start_date") else None,
                "end_date": row["end_date"].isoformat() if row.get("end_date") else None,
                "people": enrich_people(row.get("people"), contact_names),
                "tags": row.get("tags") or [],
                "types": row.get("types") or [],
                "title": row.get("title"),
                "summary": row.get("summary"),
                "external_id": row.get("external_id"),
                "place": (
                    {
                        "place_id": row.get("place_id"),
                        "name": row.get("place_name"),
                        "city": row.get("city"),
                        "country": row.get("country"),
                        "lat": row.get("lat"),
                        "lon": row.get("lon"),
                    }
                    if row.get("place_id")
                    else None
                ),
            }
            for row in rows
        ]
        if args.get("include_photos") and events:
            from event_photos import list_event_photos_for_events

            photos = list_event_photos_for_events(event_ids_list)
            for event in events:
                event["photos"] = photos.get(event["id"], [])
    else:
        return {
            "error": "action must be one of: by_ids, by_time_span",
            "events": [],
            "count": 0,
        }

    # Update state if provided
    if state is not None and events:
        state.add_fact(f"Retrieved {len(events)} event details")

    _queue_retrieved_knowledge(
        kwargs.get("user_email"),
        [{"kind": "event", "id": e.get("id") or e.get("event_id")} for e in events],
    )
    contact_ids = list(dict.fromkeys(person["contact_id"] for event in events
                         for person in event.get("people", []) if isinstance(person, dict) and person.get("contact_id")))
    if contact_ids:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT contact_id, emails FROM contacts WHERE contact_id = ANY(%s)", (contact_ids,))
            details = {row["contact_id"]: row for row in cur.fetchall()}
        from contacts import get_self_contact_id
        self_contact = get_self_contact_id(kwargs["user_email"]) if kwargs.get("user_email") else None
        for event in events:
            for person in event.get("people", []):
                if isinstance(person, dict):
                    person["emails"] = list(details.get(person.get("contact_id"), {}).get("emails") or [])
                    person["is_self"] = bool(self_contact and self_contact == person.get("contact_id"))
    return {"events": events, "count": len(events)}


def _document_page_metadata(document: dict[str, Any]) -> dict[str, Any]:
    page = {
        key: document[key] for key in ("document_id", "created_at", "updated_at", "document_date", "file_size")
        if key in document
    }
    for key, limit in (
        ("title", 400), ("snippet", 240), ("description", 800), ("file_name", 300), ("file_mime", 120),
    ):
        if document.get(key):
            value = document[key]
            if len(value) > limit:
                page[key] = value[:limit - 1].rstrip() + "…"
                page.setdefault("truncated_fields", []).append(key)
            else:
                page[key] = value
    if document.get("download_url") and len(document["download_url"]) <= 512:
        page["download_url"] = document["download_url"]
    # Omit whole excess entries so an abbreviated contact ID or tag is never
    # presented as a real one. Report the total when the display is partial.
    for key, allowance in (("tags", 600), ("linked_contacts", 1500)):
        items = document.get(key)
        if not isinstance(items, list):
            continue
        selected = []
        for item in items[:16]:
            cost = len(json.dumps(item, ensure_ascii=False, default=str)) + 2
            if cost <= allowance:
                selected.append(item)
                allowance -= cost
        page[key] = selected
        total = document.get(f"{key}_total", len(items))
        if len(selected) < total:
            page[f"{key}_total"] = total
    return page


def handle_get_document(
    args: dict[str, Any],
    state: Optional["AgentState"] = None,
    **kwargs,
) -> dict[str, Any]:
    """Return a bounded original passage, with character offsets for subsequent reads."""
    # Lazy import to avoid circular dependencies
    import document_passages

    document_id = str(args.get("document_id") or "").strip()

    if not document_id:
        return {"error": "document_id is required"}
    offset = args.get("offset", 0)
    if type(offset) is not int or offset < 0:
        return {"error": "offset must be a nonnegative integer"}
    find_text = args.get("find_text")
    if find_text is not None and (
        not isinstance(find_text, str) or not find_text.strip() or len(find_text) > 240
    ):
        return {"error": "find_text must contain 1 to 240 characters"}

    document = document_passages.get_document_passage(document_id, offset=offset, find_text=find_text)

    if not document:
        return {"error": f"Document not found: {document_id}"}
    _queue_retrieved_knowledge(kwargs.get("user_email"), [{"kind": "document", "id": document_id}])
    if state is not None:
        state.add_fact(f"Retrieved document: {document.get('title', document_id)}")

    page = _document_page_metadata(document)
    for key in ("total_chars", "text_source", "offset", "match_found", "match_offset"):
        if key in document:
            page[key] = document[key]
    offset = page["offset"]
    passage = document["content"]
    if len(json.dumps(passage, ensure_ascii=False)) > 8000:
        # Control characters can occupy six characters each on the JSON wire.
        passage = passage[:1300]
    end = offset + len(passage)
    page.update(content=passage, next_offset=end if passage and end < page["total_chars"] else None)
    return {"document": page}


def _truncate_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def _normalize_focus(value: Any) -> str:
    normalized = str(value or "summary").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized not in {"summary", "topics", "decisions", "outcomes", "follow_ups"}:
        return "summary"
    return normalized


def _format_event_people(people: list[Any]) -> str:
    names: list[str] = []
    for person in people[:6]:
        if isinstance(person, dict):
            label = str(person.get("display_name") or person.get("contact_id") or "").strip()
        else:
            label = str(person or "").strip()
        if label:
            names.append(label)
    return ", ".join(names)


def _append_bounded_lines(
    target: list[str],
    *,
    line: str,
    current_chars: int,
    max_chars: int,
) -> int:
    if not line:
        return current_chars
    proposed = current_chars + len(line) + 1
    if target and proposed > max_chars:
        return current_chars
    target.append(line)
    return proposed


def _build_summary_fallback(
    *,
    focus: str,
    events: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    inspected_documents: list[dict[str, Any]],
) -> str:
    label_map = {
        "summary": "Summary",
        "topics": "Topics",
        "decisions": "Decisions",
        "outcomes": "Outcomes",
        "follow_ups": "Follow-ups",
    }
    lines = [f"{label_map.get(focus, 'Summary')}: reviewed {len(events)} events and {len(documents)} documents."]
    if events:
        titles = [str(event.get("title") or "Untitled event").strip() for event in events[:3]]
        lines.append("Events: " + "; ".join(title for title in titles if title))
    if inspected_documents:
        doc_titles = [str(doc.get("title") or "Untitled document").strip() for doc in inspected_documents[:3]]
        lines.append("Documents: " + "; ".join(title for title in doc_titles if title))

    topic_counter = Counter()
    for item in [*events, *documents]:
        for tag in item.get("tags") or []:
            candidate = str(tag or "").strip()
            if candidate:
                topic_counter[candidate] += 1
    if topic_counter:
        lines.append(
            "Frequent tags: " + ", ".join(tag for tag, _ in topic_counter.most_common(5))
        )
    return "\n".join(lines)


@timed_workflow_stage("chat", "memory_summary_synthesis")
def _synthesize_memory_summary(
    *,
    question: str,
    focus: str,
    tags: list[str],
    event_types: list[str],
    events: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    inspected_documents: list[dict[str, Any]],
) -> str:
    evidence_char_budget = 48_000
    current_chars = 0
    event_lines: list[str] = []
    for index, event in enumerate(events, start=1):
        people = _format_event_people(event.get("people") or [])
        parts = [
            f"[{index}] {str(event.get('title') or 'Untitled event').strip()}",
            f"date={event.get('start_date') or 'unknown'}",
        ]
        if event.get("types"):
            parts.append("types=" + ", ".join(str(value) for value in event.get("types") or []))
        if event.get("tags"):
            parts.append("tags=" + ", ".join(str(value) for value in event.get("tags") or []))
        if people:
            parts.append(f"people={people}")
        summary = _truncate_text(event.get("summary"), 4000)
        if summary:
            parts.append(f"summary={summary}")
        current_chars = _append_bounded_lines(
            event_lines,
            line=" | ".join(parts),
            current_chars=current_chars,
            max_chars=evidence_char_budget,
        )
        if current_chars >= evidence_char_budget:
            break

    document_lines: list[str] = []
    for index, document in enumerate(inspected_documents, start=1):
        parts = [
            f"[{index}] {str(document.get('title') or 'Untitled document').strip()}",
            f"date={document.get('document_date') or document.get('created_at') or 'unknown'}",
        ]
        if document.get("tags"):
            parts.append("tags=" + ", ".join(str(value) for value in document.get("tags") or []))
        preview = _truncate_text(document.get("content"), 8000)
        if preview:
            parts.append(f"content={preview}")
        current_chars = _append_bounded_lines(
            document_lines,
            line=" | ".join(parts),
            current_chars=current_chars,
            max_chars=evidence_char_budget,
        )
        if current_chars >= evidence_char_budget:
            break

    system_prompt = (
        "You are synthesizing a bounded recap from personal memory evidence. "
        "Use only the provided events and documents. "
        "Documents are equal evidence for outcomes, decisions, and important topics; events are primary for chronology. "
        "Return concise Markdown with these sections when supported by evidence: Overview, Key topics, Outcomes/decisions, Follow-ups. "
        "If evidence is thin, say so explicitly. Do not invent details."
    )
    user_prompt = (
        f"User question: {question.strip()}\n"
        f"Recap focus: {focus}\n"
        f"Domain tags: {', '.join(tags) if tags else 'none'}\n"
        f"Event types: {', '.join(event_types) if event_types else 'none'}\n\n"
        f"Events ({len(events)}):\n" + ("\n".join(event_lines) if event_lines else "None") + "\n\n"
        f"Documents ({len(inspected_documents)} inspected of {len(documents)} matched):\n"
        + ("\n".join(document_lines) if document_lines else "None")
        + (
            "\n\nNote: evidence was budget-bounded after preserving the highest-detail items first."
            if len(event_lines) < len(events) or len(document_lines) < len(inspected_documents)
            else ""
        )
    )
    try:
        from llm_helpers import LLMUnavailableError, call_llm

        return call_llm(
            user_prompt,
            system_prompt=system_prompt,
            timeout=180,
            temperature=0.1,
            reasoning_effort="medium",
        ).strip()
    except Exception as exc:
        if isinstance(exc, LLMUnavailableError):
            from observability.logger import get_runtime_logger

            get_runtime_logger(__name__).warning(
                "[memory] LLM unavailable during bounded summary synthesis; using deterministic fallback"
            )
            return _build_summary_fallback(
                focus=focus,
                events=events,
                documents=documents,
                inspected_documents=inspected_documents,
            )
        return _build_summary_fallback(
            focus=focus,
            events=events,
            documents=documents,
            inspected_documents=inspected_documents,
        )


def handle_summarize_memories(
    args: dict[str, Any],
    state: Optional["AgentState"] = None,
    question: str = "",
    search_limit: int = 30,
    **kwargs,
) -> dict[str, Any]:
    """Execute summarize_memories tool for bounded event+document recaps."""
    import document_passages
    import retrieval

    time_start = str(args.get("time_start") or "").strip()
    time_end = str(args.get("time_end") or "").strip()
    if not time_start or not time_end:
        return {"error": "time_start and time_end are required"}

    focus = _normalize_focus(args.get("query_focus"))
    tags = [str(tag).strip() for tag in (args.get("tags") or []) if str(tag).strip()]
    event_types = [str(value).strip() for value in (args.get("types") or []) if str(value).strip()]
    contact_ids = [
        str(contact_id).strip()
        for contact_id in (args.get("contact_ids") or [])
        if str(contact_id).strip()
    ]

    limit_arg = args.get("limit", search_limit)
    try:
        result_limit = max(1, int(limit_arg))
    except (TypeError, ValueError):
        result_limit = search_limit

    events_result = handle_get_events(
        {
            "action": "by_time_span",
            "time_start": time_start,
            "time_end": time_end,
            "contact_ids": contact_ids,
            "tags": tags,
            "types": event_types,
            "sort_order": "newest",
            "limit": result_limit,
        },
        state=state,
        question=question,
        search_limit=result_limit,
        **kwargs,
    )
    if events_result.get("error"):
        return events_result
    events = [event for event in (events_result.get("events") or []) if isinstance(event, dict)]

    semantic_query = str(question or focus or "").strip()
    if semantic_query.lower() in {"summary", "topics", "decisions", "outcomes", "follow_ups"}:
        semantic_query = ""
    document_search = retrieval.search_memories(
        semantic_query,
        sources={"document"},
        people=contact_ids,
        time_start=time_start,
        time_end=time_end,
        tags=tags,
        limit=result_limit,
        sort_order="newest",
    )
    matched_documents = [
        row
        for row in (document_search.get("results") or [])
        if isinstance(row, dict) and str(row.get("kind") or "").strip().lower() == "document"
    ]

    inspected_documents = document_passages.get_document_recap_excerpts([
        row["id"] for row in matched_documents[:result_limit] if row.get("id")
    ])

    if not events and not matched_documents:
        return {
            "summary": "No matching memories found for that recap window.",
            "focus": focus,
            "events": [],
            "documents": [],
            "inspected_documents": [],
            "count": 0,
            "source_items": [],
        }

    summary = _synthesize_memory_summary(
        question=question,
        focus=focus,
        tags=tags,
        event_types=event_types,
        events=events,
        documents=matched_documents,
        inspected_documents=inspected_documents,
    )

    source_items: list[dict[str, Any]] = []
    for event in events[:5]:
        source_items.append(
            {
                "kind": "event",
                "id": event.get("id"),
                "title": event.get("title"),
                "date": event.get("start_date"),
            }
        )
    for document in inspected_documents[:5]:
        source_items.append(
            {
                "kind": "document",
                "id": document.get("document_id"),
                "title": document.get("title"),
                "date": document.get("document_date") or document.get("created_at"),
            }
        )

    compact_documents = [
        {
            "id": row.get("id"),
            "title": row.get("title"),
            "tags": row.get("tags") or [],
            "document_date": row.get("document_date"),
            "created_at": row.get("created_at"),
            "snippet": row.get("snippet"),
        }
        for row in matched_documents[:result_limit]
    ]

    if state is not None:
        state.add_fact(
            f"Built {focus} recap from {len(events)} events and {len(matched_documents)} documents"
        )

    return {
        "summary": summary,
        "focus": focus,
        "events": events,
        "documents": compact_documents,
        "inspected_documents": [
            {
                "document_id": document.get("document_id"),
                "title": document.get("title"),
                "tags": document.get("tags") or [],
                "document_date": document.get("document_date"),
                "created_at": document.get("created_at"),
                "snippet": _truncate_text(document.get("content"), 240),
            }
            for document in inspected_documents
        ],
        "count": len(events) + len(matched_documents),
        "source_items": source_items,
    }
