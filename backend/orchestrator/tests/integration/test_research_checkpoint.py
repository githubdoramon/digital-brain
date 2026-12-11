"""Verify durable intermediate research checkpoints with a disposable PostgreSQL DSN."""

import os
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import conversations
from agent.research_workbook import references
from agent.state import AgentState, ToolCallRecord
from conversation_workspace import split_research_draft


@pytest.mark.skipif(
    not os.getenv("CONVERSATION_TEST_DSN"), reason="Disposable PostgreSQL not configured"
)
def test_research_batch_persists_before_answer_and_checks_thread_owner(monkeypatch):
    dsn = os.environ["CONVERSATION_TEST_DSN"]
    schema = sql.Identifier("workbook_" + uuid4().hex)
    with psycopg.connect(dsn, autocommit=True) as setup:
        setup.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            setup.execute(sql.SQL("SET search_path TO {}").format(schema))
            setup.execute(
                "CREATE TABLE conversation_threads(id text PRIMARY KEY, user_email text, active_workspace jsonb DEFAULT '{}')"
            )
            setup.execute(
                "INSERT INTO conversation_threads(id,user_email) VALUES ('thread','reader@example.test')"
            )

            @contextmanager
            def connect(**options):
                # Match db.get_conn: closing a connection does not commit writes.
                conn = psycopg.connect(dsn, row_factory=dict_row, **options)
                try:
                    conn.execute(sql.SQL("SET search_path TO {}").format(schema))
                    yield conn
                finally:
                    conn.close()

            monkeypatch.setattr(conversations, "get_conn", connect)
            monkeypatch.setattr(conversations.db, "GRAPH_TASK_SCHEMA", None)
            state = AgentState(goal="Find the decision", intent="memory_search")
            state.record_tool_call(
                ToolCallRecord(
                    "get_events",
                    {"event_ids": ["one"]},
                    {"events": [{"id": "one", "summary": "Friday was proposed."}]},
                    1,
                    True,
                )
            )
            change = {
                "version": 0,
                "started_at": "t1",
                "question_digest": "x",
                "relation": "replace",
                "references": list(references(state)),
            }

            def read():
                return setup.execute(
                    "SELECT active_workspace FROM conversation_threads"
                ).fetchone()[0]

            conversations.stage_research_workbook("thread", "other@example.test", **change)
            assert read() == {}
            conversations.stage_research_workbook("thread", "reader@example.test", **change)
            saved = read()
            committed, draft = split_research_draft(saved)
            assert committed == {} and draft["references"][0]["entity_id"] == "one"
            assert "Friday was proposed." not in str(saved)
            conversations.stage_research_workbook(
                "thread", "reader@example.test", **(change | {"started_at": "t0"})
            )
            assert read() == saved
        finally:
            setup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
