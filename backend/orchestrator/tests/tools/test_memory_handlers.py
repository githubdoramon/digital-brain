import sys
from types import SimpleNamespace

from tools.handlers.memory import (
    handle_get_events,
    handle_search_memories,
    handle_summarize_memories,
)


def test_get_events_by_ids_uses_events_service(monkeypatch):
    fake_events_service = SimpleNamespace(
        get_events=lambda event_ids, *, include_photos: [
            {
                "id": event_ids[0],
                "title": "Sample event",
                "start_date": "2026-02-10T10:00:00+00:00",
                "end_date": "2026-02-10T10:30:00+00:00",
                "people": ["contact:alice"],
            }
        ]
    )
    monkeypatch.setitem(sys.modules, "events", fake_events_service)

    result = handle_get_events({"action": "by_ids", "event_ids": ["event:1"]})

    assert result["count"] == 1
    assert result["events"][0]["id"] == "event:1"


def test_get_events_by_time_span_requires_at_least_one_bound(monkeypatch):
    class _Cursor:
        def execute(self, query, params):
            self.query = query
            self.params = params

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_db = SimpleNamespace(
        get_conn=lambda: _Conn(),
        fetch_event_people=lambda cur, event_ids: {},
        resolve_contact_names=lambda cur, contact_ids: {},
        enrich_people=lambda people, names: people,
    )
    monkeypatch.setitem(sys.modules, "events", SimpleNamespace(get_events=lambda _ids: []))
    monkeypatch.setitem(sys.modules, "db", fake_db)

    result = handle_get_events({"action": "by_time_span", "time_start": "2026-02-01T00:00:00Z"})

    assert "error" not in result
    assert result["count"] == 0


def test_get_events_by_time_span_rejects_missing_all_bounds():
    result = handle_get_events({"action": "by_time_span"})

    assert "error" in result
    assert "time_start or time_end" in result["error"]


def test_search_memories_all_query_uses_unbounded_limit(monkeypatch):
    calls: dict[str, object] = {}

    def fake_search_memories(query, **kwargs):
        calls["query"] = query
        calls["limit"] = kwargs.get("limit")
        return {"results": []}

    monkeypatch.setitem(
        sys.modules, "retrieval", SimpleNamespace(search_memories=fake_search_memories)
    )

    handle_search_memories(
        {
            "query": "gmail",
            "limit": 5,
        },
        question="list all memories about gmail",
    )

    assert calls["query"] == "gmail"
    assert calls["limit"] is None


def test_search_memories_strips_self_contact_for_document_queries(monkeypatch):
    import knowledge
    monkeypatch.setattr(knowledge, "list_items", lambda *a, **k: [])
    import messaging_archive
    monkeypatch.setattr(messaging_archive, "search", lambda *a, **k: [])
    calls: dict[str, object] = {}

    def fake_search_memories(query, **kwargs):
        calls["query"] = query
        calls["people"] = kwargs.get("people")
        return {"results": []}

    monkeypatch.setitem(
        sys.modules, "retrieval", SimpleNamespace(search_memories=fake_search_memories)
    )
    monkeypatch.setitem(
        sys.modules,
        "contacts",
        SimpleNamespace(get_self_contact_id=lambda _email: "contact:self"),
    )

    handle_search_memories(
        {
            "query": "my prescription document",
            "contact_ids": ["contact:self", "contact:daughter"],
        },
        question="my prescription document",
        user_email="user@example.com",
    )

    assert calls["query"] == "my prescription document"
    assert calls["people"] == ["contact:daughter"]


def test_get_events_all_query_uses_unbounded_sql(monkeypatch):
    executed: list[tuple[str, tuple[object, ...]]] = []

    class _Cursor:
        def execute(self, query, params):
            executed.append((query, params))

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_db = SimpleNamespace(
        get_conn=lambda: _Conn(),
        fetch_event_people=lambda cur, event_ids: {},
        resolve_contact_names=lambda cur, contact_ids: {},
        enrich_people=lambda people, names: people,
    )
    monkeypatch.setitem(sys.modules, "events", SimpleNamespace(get_events=lambda _ids: []))
    monkeypatch.setitem(sys.modules, "db", fake_db)

    result = handle_get_events(
        {
            "action": "by_time_span",
            "time_start": "2026-02-01T00:00:00Z",
            "time_end": "2026-02-28T23:59:59Z",
            "limit": 10,
        },
        question="list all events from february",
    )

    assert result["count"] == 0
    assert executed
    query_text, query_params = executed[0]
    assert "LIMIT %s" not in query_text
    assert len(query_params) == 2


def test_get_events_by_time_span_applies_tags_and_types(monkeypatch):
    executed: list[tuple[str, tuple[object, ...]]] = []

    class _Cursor:
        def execute(self, query, params):
            executed.append((query, params))

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_db = SimpleNamespace(
        get_conn=lambda: _Conn(),
        fetch_event_people=lambda cur, event_ids: {},
        resolve_contact_names=lambda cur, contact_ids: {},
        enrich_people=lambda people, names: people,
    )
    monkeypatch.setitem(sys.modules, "events", SimpleNamespace(get_events=lambda _ids: []))
    monkeypatch.setitem(sys.modules, "db", fake_db)

    result = handle_get_events(
        {
            "action": "by_time_span",
            "time_start": "2026-02-01T00:00:00Z",
            "time_end": "2026-02-28T23:59:59Z",
            "tags": ["Work"],
            "types": ["meeting"],
            "limit": 10,
        }
    )

    assert result["count"] == 0
    query_text, query_params = executed[0]
    assert "unnest(COALESCE(e.tags" in query_text
    assert "unnest(COALESCE(e.types" in query_text
    assert ["work"] in query_params
    assert ["meeting"] in query_params


def test_get_events_by_time_span_accepts_only_time_end(monkeypatch):
    executed: list[tuple[str, tuple[object, ...]]] = []

    class _Cursor:
        def execute(self, query, params):
            executed.append((query, params))

        def fetchall(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_db = SimpleNamespace(
        get_conn=lambda: _Conn(),
        fetch_event_people=lambda cur, event_ids: {},
        resolve_contact_names=lambda cur, contact_ids: {},
        enrich_people=lambda people, names: people,
    )
    monkeypatch.setitem(sys.modules, "events", SimpleNamespace(get_events=lambda _ids: []))
    monkeypatch.setitem(sys.modules, "db", fake_db)

    result = handle_get_events(
        {
            "action": "by_time_span",
            "time_end": "2026-02-28T23:59:59Z",
            "limit": 10,
        }
    )

    assert result["count"] == 0
    query_text, query_params = executed[0]
    assert "e.start_date <= %s" in query_text
    assert "e.start_date >= %s" not in query_text
    assert query_params == ("2026-02-28T23:59:59Z", 10)


def test_summarize_memories_combines_events_and_documents(monkeypatch):
    def fake_search_memories(query, **kwargs):
        assert kwargs["tags"] == ["Work"]
        assert kwargs["sources"] == {"document"}
        return {
            "results": [
                {
                    "id": "doc:1",
                    "kind": "document",
                    "title": "Project Apollo notes",
                    "tags": ["Work", "Apollo"],
                    "document_date": "2026-02-10T10:00:00+00:00",
                    "created_at": "2026-02-10T10:00:00+00:00",
                    "snippet": "Decision: ship phase one.",
                }
            ]
        }

    def fake_recap_excerpts(ids):
        assert ids == ["doc:1"]
        return [{
            "document_id": ids[0],
            "title": "Project Apollo notes",
            "tags": ["Work", "Apollo"],
            "document_date": "2026-02-10T10:00:00+00:00",
            "created_at": "2026-02-10T10:00:00+00:00",
            "content": "Decision: ship phase one. " * 300,
        }]

    monkeypatch.setitem(sys.modules, "retrieval", SimpleNamespace(search_memories=fake_search_memories))
    monkeypatch.setitem(sys.modules, "document_passages", SimpleNamespace(get_document_recap_excerpts=fake_recap_excerpts))
    monkeypatch.setattr(
        "tools.handlers.memory.handle_get_events",
        lambda *args, **kwargs: {
            "events": [
                {
                    "id": "event:1",
                    "title": "Apollo weekly sync",
                    "start_date": "2026-02-10T09:00:00+00:00",
                    "summary": "Discussed launch scope and approval timing.",
                    "people": [{"display_name": "Alex"}],
                    "tags": ["Work", "Apollo"],
                    "types": ["meeting"],
                }
            ],
            "count": 1,
        },
    )
    monkeypatch.setattr(
        "tools.handlers.memory._synthesize_memory_summary",
        lambda **kwargs: "Overview\n- Apollo launch scope\n- Decision to ship phase one",
    )

    result = handle_summarize_memories(
        {
            "time_start": "2026-02-01T00:00:00Z",
            "time_end": "2026-02-28T23:59:59Z",
            "tags": ["Work"],
            "types": ["meeting"],
            "query_focus": "decisions",
        },
        question="What came out of my work discussions in February?",
    )

    assert "Apollo" in result["summary"]
    assert result["count"] == 2
    assert result["events"][0]["id"] == "event:1"
    assert result["documents"][0]["id"] == "doc:1"
    assert len(result["inspected_documents"][0]["snippet"]) <= 240
    assert {item["kind"] for item in result["source_items"]} == {"event", "document"}


def test_get_document_passes_literal_and_offset_to_storage(monkeypatch):
    from tools.handlers.memory import handle_get_document
    from tools.registry import get_registry

    def read(document_id, *, offset, find_text):
        assert (document_id, offset, find_text) == ("doc:1", 200, "warranty.")
        return {"document_id": document_id, "total_chars": 2000, "offset": 200, "text_source": "stored",
                "content": "", "match_found": False}

    monkeypatch.setitem(sys.modules, "document_passages", SimpleNamespace(get_document_passage=read))
    schema = get_registry().get_contract("get_document").to_json_schema()
    assert {"find_text", "offset"} <= schema["properties"].keys()
    page = handle_get_document({"document_id": "doc:1", "offset": 200, "find_text": "warranty."})["document"]
    assert page["match_found"] is False and page["next_offset"] is None


def test_document_page_and_validation_bound_large_metadata_and_preserve_passage(monkeypatch):
    import json

    from tools.handlers.memory import handle_get_document
    from tools.registry import get_registry
    from tools.validators.post_execution import VALIDATOR_RESULT_CHAR_BUDGET, PostExecutionValidator

    content = "\x01" * 5500 + "end."
    contact = {"contact_id": "contact:1", "display_name": "Alex"}
    source = {
        "document_id": "doc:1", "content": content[:4000], "total_chars": len(content),
        "text_source": "stored", "offset": 0, "title": "Title " * 9000,
        "snippet": "Preview " * 15000, "description": "Notes" * 18000,
        "tags": ["x" * 80000, "real tag"] + ["work"] * 85,
        "linked_contacts": [dict(contact, display_name="A" * 80000), contact] * 100,
    }
    monkeypatch.setitem(sys.modules, "document_passages", SimpleNamespace(get_document_passage=lambda _, **kwargs: source))
    result = handle_get_document({"document_id": "doc:1"})
    assert len(json.dumps(result, ensure_ascii=False)) < 16000
    page = result["document"]
    assert page["tags_total"] == len(source["tags"]) and "real tag" in page["tags"]
    assert page["linked_contacts_total"] == len(source["linked_contacts"])
    assert contact in page["linked_contacts"]
    assert set(page["truncated_fields"]) == {"title", "snippet", "description"}
    assert page["content"] == content[:page["next_offset"]]

    validator = PostExecutionValidator(get_registry())
    serialized = validator._serialize_result_for_prompt("get_document", result)
    assert len(serialized) <= VALIDATOR_RESULT_CHAR_BUDGET
    preview = json.loads(serialized)["document"]
    assert preview["content"] == page["content"] and preview["next_offset"] == page["next_offset"]
