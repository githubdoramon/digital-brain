"""Real pgvector checks; opt in with CONVERSATION_TEST_DSN pointing at a disposable DB."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import conversation_search as search
import conversations

pytestmark = pytest.mark.skipif(
    not os.getenv("CONVERSATION_TEST_DSN"), reason="Disposable PostgreSQL not configured"
)


@pytest.fixture
def database(monkeypatch):
    monkeypatch.setattr(search, "_QUERY_CACHE", search.OrderedDict())
    monkeypatch.setattr(search, "_QUERY_FAILURE_UNTIL", 0.0)
    dsn = os.environ["CONVERSATION_TEST_DSN"]
    schema = "conversation_check_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    @contextmanager
    def connect():
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            yield conn

    root = Path(__file__).resolve().parents[4]
    bootstrap = (root / "backend/db/init.sql").read_text()
    tables = bootstrap[
        bootstrap.index("CREATE TABLE IF NOT EXISTS conversation_threads (") : bootstrap.index(
            "-- Durable per-message indexing work."
        )
    ]
    with connect() as conn:
        conn.execute(tables)
        conn.execute(
            "INSERT INTO conversation_threads (id, user_email, title) VALUES ('mine', 'user@example.com', 'Garden plans'), ('other', 'other@example.com', 'Other plans'), ('current', 'user@example.com', 'Current chat')"
        )
        conn.execute(
            "INSERT INTO conversation_messages (thread_id, role, content) VALUES ('mine', 'user', 'Jardín: plant watering schedule'), ('other', 'user', 'Private plant watering schedule'), ('current', 'user', 'Current plant watering schedule')"
        )
        # Existing messages exercise the initial migration backfill.
        conn.execute(
            (
                root / "backend/orchestrator/db_migrations/0072_conversation_semantic_search.sql"
            ).read_text()
        )
    monkeypatch.setattr(search, "get_conn", connect)
    monkeypatch.setattr(conversations, "get_conn", connect)
    monkeypatch.setattr(search.embeddings, "embed_text", lambda text, **kwargs: [1.0] + [0.0] * 767)
    try:
        yield connect
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def drain():
    search.prepare_backfill()
    while search.process_due_once():
        pass


def test_backfill_semantic_keyword_owner_scope_and_history(database):
    drain()
    hits = search.search_messages(
        "user@example.com", "moisture timing", exclude_thread_id="current"
    )
    assert {row["thread_id"] for row in hits} == {"mine"}
    assert hits[0]["role"] == "user"
    exact = search.search_messages("user@example.com", "jardin", exclude_thread_id="current")
    assert "keyword" in exact[0]["match_sources"]
    history = conversations.search_threads("user@example.com", "moisture timing")
    assert {row["id"] for row in history} == {"mine", "current"}
    assert all(row["matched_message_id"] for row in history)


def test_failed_exchange_is_visible_in_the_thread_and_keeps_user_context(database):
    error = {"code": "context_length_exceeded", "run_id": "run_example"}
    conversations.record_exchange(
        "current", "user@example.com", "Compare the watering schedules.",
        "Try asking about one part at a time.", reply_error=error,
    )
    saved = conversations.get_thread_with_messages("current", "user@example.com")
    user, status = saved["messages"][-2:]
    assert user["role"] == "user" and user["content"] == "Compare the watering schedules."
    assert status["role"] == "system" and status["metadata"]["chat_error"] == error
    history, _, _ = conversations.load_working_context("current", "user@example.com")
    assert "Compare the watering schedules." in history[-1]["content"]
    assert all("Try asking" not in row["content"] for row in history)


def test_current_chat_search_and_exact_unicode_paging(database, monkeypatch):
    from agent.state import AgentState
    from tools.handlers import get_handler

    text = "é 🌻\n" * 1000 + "ExactMarker  Keep\nthese\tspaces 🐈.\n"
    with database() as conn:
        message_id = conn.execute(
            """INSERT INTO conversation_messages (thread_id, role, content)
               VALUES ('current', 'user', %s) RETURNING message_id""", (text,),
        ).fetchone()["message_id"]
        private_id = conn.execute(
            """INSERT INTO conversation_messages (thread_id, role, content)
               VALUES ('current', 'system', 'ExactMarker private') RETURNING message_id""",
        ).fetchone()["message_id"]
        conn.execute(
            """INSERT INTO conversation_messages (thread_id, role, content) VALUES
               ('current','assistant','ExactMarker third-party claim'), ('other','user','ExactMarker'),
               ('mine','user','ExactMarker')"""
        )
    args = {"state": AgentState(goal="quote", current_thread_id="current"), "user_email": "user@example.com"}
    lookup = get_handler("search_current_chat")
    read = get_handler("read_current_chat_message")
    # A new or edited message is searchable even while semantic indexing is pending.
    with monkeypatch.context() as m:
        m.setattr(search, "query_embedding", lambda q: None)
        hit, = lookup({"query": "exactmarker", "role": "user"}, **args)["results"]
        assert hit["message_id"] == message_id and hit["role"] == "user"
        assert hit["offset"] > 3000 and "ExactMarker" in hit["snippet"]
        assert text.startswith(hit["snippet"], hit["offset"])

    offset = hit["offset"]
    pages = []
    while offset is not None:
        page = read({"message_id": message_id, "offset": offset, "length": 31}, **args)["message"]
        assert page["total_chars"] == len(text) and page["offset"] == offset
        pages.append(page["content"])
        offset = page["next_offset"]
    assert "".join(pages) == text[hit["offset"]:]
    assert "error" in read({"message_id": private_id}, **args)
    for thread, email in (("current", "other@example.com"), ("mine", "user@example.com")):
        assert search.read_message_page(email, thread, message_id) is None

    drain()
    assert lookup({"query": "unmatched paraphrase", "role": "user"}, **args)["count"] == 2
    assert not search.search_messages("other@example.com", "ExactMarker", thread_id="current")
    assert all(
        row["thread_id"] != "current"
        for row in search.search_messages("user@example.com", "ExactMarker", exclude_thread_id="current")
    )


def test_message_dates_context_and_deletion_cascade(database):
    drain()
    with database() as conn:
        conn.execute(
            "UPDATE conversation_messages SET created_at = '2020-01-01' WHERE thread_id = 'mine'"
        )
    assert not search.search_messages(
        "user@example.com", "watering", exclude_thread_id="current", time_start="2024-01-01"
    )
    mine = search.search_messages("user@example.com", "watering", exclude_thread_id="current")[0]
    assert search.get_context("other@example.com", "mine", mine["message_id"]) is None
    assert (
        search.get_context("user@example.com", "mine", mine["message_id"])["messages"][0]["role"]
        == "user"
    )
    assert conversations.delete_thread("mine", "user@example.com")
    with database() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM conversation_chunks WHERE message_id = %s",
                (mine["message_id"],),
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM conversation_message_index WHERE message_id = %s",
                (mine["message_id"],),
            ).fetchone()["n"]
            == 0
        )
    assert search.get_context("user@example.com", "mine", mine["message_id"]) is None


def test_update_during_inference_cannot_publish_stale_chunks(database, monkeypatch):
    def embed(text, **kwargs):
        with database() as conn:
            conn.execute(
                "UPDATE conversation_messages SET content = 'Corrected watering interval' WHERE thread_id = 'mine'"
            )
        return [1.0] + [0.0] * 767

    monkeypatch.setattr(search.embeddings, "embed_text", embed)
    assert search.process_due_once()
    with database() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM conversation_chunks").fetchone()["n"] == 0
        job = conn.execute(
            "SELECT i.* FROM conversation_message_index i JOIN conversation_messages m USING (message_id) WHERE m.thread_id = 'mine'"
        ).fetchone()
        assert job["indexed_revision"] != job["revision"]


def test_delete_during_inference_cannot_resurrect_thread(database, monkeypatch):
    def embed(text, **kwargs):
        conversations.delete_thread("mine", "user@example.com")
        return [1.0] + [0.0] * 767

    monkeypatch.setattr(search.embeddings, "embed_text", embed)
    assert search.process_due_once()
    with database() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM conversation_chunks").fetchone()["n"] == 0


def test_failures_retry_and_model_changes_reembed(database, monkeypatch):
    def fail(text, **kwargs):
        raise RuntimeError("embedding unavailable")

    monkeypatch.setattr(search.embeddings, "embed_text", fail)
    with pytest.raises(RuntimeError):
        search.process_due_once()
    with database() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM conversation_message_index WHERE attempts = 1 AND next_run_at > NOW()"
            ).fetchone()["n"]
            == 1
        )
        conn.execute("UPDATE conversation_message_index SET next_run_at = NOW()")
    monkeypatch.setattr(search.embeddings, "embed_text", lambda text, **kwargs: [1.0] + [0.0] * 767)
    drain()
    calls = []
    monkeypatch.setattr(search.embeddings, "EMBEDDINGS_MODEL", "different-model")
    monkeypatch.setattr(
        search.embeddings,
        "embed_text",
        lambda text, **kwargs: calls.append(text) or [0.0, 1.0] + [0.0] * 766,
    )
    drain()
    assert len(calls) == 3


def test_new_messages_title_refresh_and_system_exclusion(database, monkeypatch):
    drain()
    with database() as conn:
        conn.execute(
            "UPDATE conversation_threads SET title = 'Greenhouse humidity' WHERE id = 'mine'"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM conversation_message_index WHERE indexed_revision <> revision"
            ).fetchone()["n"]
            == 1
        )
        conn.execute(
            "INSERT INTO conversation_messages (thread_id, role, content) VALUES ('mine', 'system', 'hidden configuration'), ('mine', 'assistant', 'Water the plants every Saturday')"
        )
    drain()
    with database() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM conversation_chunks c JOIN conversation_messages m USING (message_id) WHERE m.role = 'system'"
            ).fetchone()["n"]
            == 0
        )
    monkeypatch.setattr(search, "query_embedding", lambda query: None)
    assert (
        search.search_messages("user@example.com", "greenhouse", exclude_thread_id="current") == []
    )
    history = conversations.search_threads("user@example.com", "greenhouse")
    assert len(history) == 1 and history[0]["id"] == "mine"
    assert history[0]["matched_message_id"] is None
    hits = search.search_messages("user@example.com", "Saturday", exclude_thread_id="current")
    target = next(hit for hit in hits if hit["role"] == "assistant")
    context = search.get_context("user@example.com", "mine", target["message_id"])
    assert all(message["role"] != "system" for message in context["messages"])


def test_late_matching_passage_is_inspectable_and_expired_lease_recovers(database):
    tail = "The revised seedling plan uses a weekly misting cycle."
    with database() as conn:
        row = conn.execute(
            "INSERT INTO conversation_messages (thread_id, role, content) VALUES ('mine', 'assistant', %s) RETURNING message_id",
            ("Earlier context. " * 1500 + tail,),
        ).fetchone()
        message_id = row["message_id"]
        conn.execute(
            "UPDATE conversation_message_index SET lease_until = NOW() - INTERVAL '1 minute' WHERE message_id = %s",
            (message_id,),
        )
    drain()
    matches = search.search_messages("user@example.com", "seedling", exclude_thread_id="current")
    match = next(hit for hit in matches if hit["message_id"] == message_id)
    assert "weekly misting" in match["snippet"]
    context = search.get_context("user@example.com", "mine", message_id, focus=match["snippet"])
    target = next(message for message in context["messages"] if message["message_id"] == message_id)
    assert target["excerpted"] and tail in target["content"]


def test_long_messages_and_busy_threads_cannot_crowd_out_other_threads(database):
    with database() as conn:
        conn.execute(
            "UPDATE conversation_messages SET content = %s WHERE thread_id = 'mine'",
            ("Shared watering context. " * 1500,),
        )
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO conversation_messages (thread_id, role, content) VALUES ('mine', 'assistant', %s)",
                [(f"Shared watering follow-up {i}",) for i in range(60)],
            )
        conn.execute(
            "INSERT INTO conversation_threads (id, user_email, title) VALUES ('separate', 'user@example.com', 'Another discussion')"
        )
        conn.execute(
            "INSERT INTO conversation_messages (thread_id, role, content) VALUES ('separate', 'user', 'Shared watering decision from another discussion')"
        )
    drain()
    for query in ("unmatched paraphrase", "watering"):
        rows = search.search_messages(
            "user@example.com", query, limit=2, per_thread=1, exclude_thread_id="current"
        )
        assert {row["thread_id"] for row in rows} == {"mine", "separate"}
    rows = search.search_messages(
        "user@example.com",
        "unmatched paraphrase",
        limit=2,
        per_thread=1,
        exclude_thread_id="current",
        sort_order="newest",
    )
    with database() as conn:
        latest = conn.execute(
            "SELECT MAX(message_id) AS id FROM conversation_messages WHERE thread_id = 'mine'"
        ).fetchone()["id"]
    assert next(row for row in rows if row["thread_id"] == "mine")["message_id"] == latest


def _save_turn(question, base, *, relation="continue", kind="follow_up", pending=()):
    return conversations.record_exchange(
        "current", "user@example.com", question, "Synthetic answer",
        workspace_change={
            "relation": relation, "note_kind": kind, "version": base["version"],
            "goal_message_id": base.get("goal_message_id"), "started_at": base["started_at"],
            "references": [{"entity_type": "document", "entity_id": "draft-2", "label": "Revised draft"}],
            "pending": list(pending),
        },
    )


def test_workspace_preserves_anchor_across_long_detour_restart_and_partial_history(database):
    import conversation_workspace as workspace
    from llm_context import estimate_input

    def load():
        return conversations.load_working_context("current", "user@example.com")

    _, legacy, _ = load()
    assert legacy["goal"] == "Current plant watering schedule"
    _save_turn("Prepare the greenhouse handover.", legacy, relation="replace")
    _, base, _ = load()
    correction = _save_turn("Use the revised watering schedule.", base, kind="correction",
                            pending=["Check the handover date."])
    for i in range(10):
        conversations.record_exchange("current", "user@example.com", f"Side question {i}", "Garden. " * 2200)
    history, restored, _ = load()
    assert len(history) <= workspace.RECENT_MESSAGES
    assert estimate_input({"messages": [{"role": m["role"], "content": m["content"]} for m in history]}) <= workspace.HISTORY_TOKENS
    assert all("Use the revised" not in m["content"] for m in history)
    assert restored["goal"] == "Prepare the greenhouse handover."
    note, = restored["notes"]
    assert (note["kind"], note["message_id"], note["text"], note["timezone"]) == (
        "correction", correction["user_message_id"], "Use the revised watering schedule.", "UTC",
    )
    assert note["sent_at"]
    assert restored["references"][0]["entity_id"] == "draft-2"
    assert restored["pending"] == ["Check the handover date."]
    with pytest.raises(LookupError):
        conversations.load_working_context("current", "other@example.com")

    # An edit is immediately visible. A deleted source cannot persist as a quoted note.
    with database() as conn:
        conn.execute("UPDATE conversation_messages SET content='Use the final version.' WHERE message_id=%s",
                     (correction["user_message_id"],))
    assert load()[1]["notes"][0]["text"] == "Use the final version."
    with database() as conn:
        conn.execute("DELETE FROM conversation_messages WHERE message_id=%s", (correction["user_message_id"],))
    assert load()[1]["notes"] == []


def test_late_run_keeps_transcript_and_cannot_overwrite_newer_goal(database):
    def load():
        return conversations.load_working_context("current", "user@example.com")[1]

    _save_turn("Prepare the greenhouse handover.", load(), relation="replace")
    earlier, later = load(), load()
    _save_turn("Start a new inventory report.", later, relation="replace")
    stale = _save_turn("Include watering timings.", earlier, kind="correction")
    final = load()
    assert final["goal"] == "Start a new inventory report." and not final["notes"]
    with database() as conn:
        assert conn.execute("SELECT content FROM conversation_messages WHERE message_id=%s",
                            (stale["user_message_id"],)).fetchone()["content"] == "Include watering timings."
    earlier, later = load(), load()
    _save_turn("Cover both sheds.", earlier, kind="instruction")
    _save_turn("Use yesterday's counts.", later, kind="correction")
    assert [n["text"] for n in load()["notes"]] == ["Cover both sheds.", "Use yesterday's counts."]
    earlier, later = load(), load()
    _save_turn("Use the blue list.", later, kind="correction", pending=["Check the blue list."])
    _save_turn("Exclude broken tools.", earlier, kind="instruction", pending=["Outdated question."])
    final = load()
    assert [n["text"] for n in final["notes"]][-2:] == ["Exclude broken tools.", "Use the blue list."]
    assert final["pending"] == ["Check the blue list."]


def test_workspace_migration_and_late_message_excerpt(database):
    migration = (Path(__file__).resolve().parents[2] / "db_migrations/0101_thread_workspace.sql").read_text()
    with database() as conn:
        conn.execute("ALTER TABLE conversation_threads DROP COLUMN active_workspace")
        conn.execute(migration)
        conn.execute(migration)

    def load():
        return conversations.load_working_context("current", "user@example.com")[1]

    _save_turn("Prepare the greenhouse handover.", load(), relation="replace")
    base = load()
    quote = "Use the blue revision for the handover."
    question = ("Long invented draft fragment. " * 400) + quote
    update = {**base, "relation": "continue", "note_kind": "correction", "note_quote": quote,
              "references": [], "pending": []}
    turn = conversations.record_exchange("current", "user@example.com", question, "Understood.", workspace_change=update)
    saved = load()
    assert saved["notes"][0]["text"] == quote
    assert saved["notes"][0]["offset"] == question.index(quote)
    with database() as conn:
        conn.execute("UPDATE conversation_messages SET content='Choose the green revision.' WHERE message_id=%s",
                     (turn["user_message_id"],))
    assert load()["notes"][0]["text"] == "Choose the green revision."


@pytest.mark.asyncio
async def test_chat_resumes_persisted_goal_and_correction_after_detours(database, monkeypatch):
    import json

    import llm
    from agent.controller import AgentController
    from agent.router import IntentRouter
    from agents.main import message_builder

    goal = "New task, draft the greenhouse handover."
    correction = "Use the revised misting interval."
    resume = "Back to the original handover, which interval should it use?"

    def classify(messages, *, response_format, **kwargs):
        question = messages[-1]["content"]
        answers = {
            "intent": "conversational",
            "confidence": 0.99,
            "pre_resolve_contacts": False,
            **{key: False for key in response_format["json_schema"]["schema"]["required"] if key.startswith("read_")},
            "workspace_relation": _relation,
            "workspace_note_kind": "correction" if question == correction else "follow_up",
            "needs_saved_notes": question == resume,
        }
        route = {key: answers[key] for key in response_format["json_schema"]["schema"]["required"]}
        return {"choices": [{"message": {"content": json.dumps(route)}}]}

    def respond(self, messages, tools):
        question = messages[-1]["content"]
        if question == resume:
            saved, = [m["content"] for m in messages if m["content"].startswith("Saved thread context")]
            recovered = json.loads(saved.split("\n", 1)[1])
            assert recovered["goal"] == goal
            assert [(n["kind"], n["text"]) for n in recovered["notes"]] == [("correction", correction)]
            assert all(correction not in m["content"] for m in messages if m["role"] == "user")
            answer = "Use the revised misting interval for the handover."
        else:
            answer = "I have the details for this request."
        return {"message": {"content": answer}}

    async def stream(self, messages, tools):
        yield {**respond(self, messages, tools), "done": True}

    # Keep production routing, prompt assembly, controller, exchange transaction
    # and reload. Only provider answers and unrelated personal context are stubbed.
    router = IntentRouter(llm_model="test", llm_base_url="https://models.example.invalid")
    monkeypatch.setattr(llm, "_get_main_controller", lambda: AgentController(intent_router=router))
    monkeypatch.setattr("llm_helpers.call_llm_chat", classify)
    monkeypatch.setattr(message_builder, "get_self_context", lambda *_: "")
    monkeypatch.setattr(message_builder, "get_user_context", lambda *a, **k: "")
    monkeypatch.setattr(AgentController, "_call_llm", respond)
    monkeypatch.setattr(AgentController, "_stream_llm", stream)

    # The fixture already has a watering goal. Script the semantic router
    # to replace it on the first turn and resume the handover after detours.
    turns = [(goal, "replace"), (correction, "continue"),
             *((f"Quick aside, define term {i}.", "side") for i in range(7)), (resume, "continue")]
    for i, (question, _relation) in enumerate(turns):
        args = {"question": question, "session_id": "current", "user_email": "user@example.com"}
        if i % 2:
            events = [event async for event in llm.answer_question_stream(**args)]
            assert events[-1]["type"] == "done"
            result = events[-1]["bundle"]
        else:
            result = await llm.answer_question(**args)
        assert result["_meta"]["profile"] == "main"
    assert result["answer"] == "Use the revised misting interval for the handover."
