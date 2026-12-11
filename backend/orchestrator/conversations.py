from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb

import db
from db import CHAT_MESSAGES, get_conn
from graph_projects import bind
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)

_DEFAULT_TITLE_PREFIX = "Untitled conversation"
_LEGACY_MAIN_SESSION_TITLE_PREFIX = "Quick Chat"


def _command_resolved_label(status: str, kind: str) -> str | None:
    normalized_status = str(status or "").strip().lower()
    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind == "event":
        if normalized_status == "created":
            return "Event created"
        if normalized_status == "updated":
            return "Event updated"
        if normalized_status == "cancelled":
            return "Event cancelled"
    if normalized_kind == "contact":
        if normalized_status == "cancelled":
            return "Contact update cancelled"
        if normalized_status in {"created", "updated"}:
            return "Contact changes applied"
    return None


def _normalize_command_resolved_metadata(metadata: Any) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}

    normalized = dict(metadata)
    command_resolved = normalized.get("command_resolved")
    if isinstance(command_resolved, dict) and str(command_resolved.get("status") or "").strip():
        return normalized

    event_status = str(normalized.get("event_resolved") or "").strip().lower()
    if event_status:
        normalized["command_resolved"] = {
            "status": event_status,
            "label": _command_resolved_label(event_status, "event"),
        }
        return normalized

    contact_status = str(normalized.get("contact_resolved") or "").strip().lower()
    if contact_status:
        normalized["command_resolved"] = {
            "status": contact_status,
            "label": _command_resolved_label(contact_status, "contact"),
        }
    return normalized


def _generate_default_title() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    return f"{_DEFAULT_TITLE_PREFIX} - {timestamp} UTC"


def is_default_title(title: str | None) -> bool:
    if not title or not title.strip():
        return True
    prefix, _, suffix = title.partition(" - ")
    if prefix not in {_DEFAULT_TITLE_PREFIX, _LEGACY_MAIN_SESSION_TITLE_PREFIX}:
        return False
    return title == prefix or re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", suffix) is not None


def _generate_thread_id() -> str:
    return f"thread_{uuid4().hex}"


def _normalize_title_candidate(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return None
    # Limit title length to 80 characters similar to ChatGPT behaviour
    if len(cleaned) > 80:
        cleaned = cleaned[:77] + "..."
    return cleaned


def ensure_thread(
    thread_id: str | None,
    user_email: str,
    title: str | None = None,
) -> dict[str, Any]:
    """
    Ensure a thread exists for the given user. If thread_id is None, a new thread is created.
    Returns the thread row as a dict.
    """
    if not user_email:
        raise ValueError("user_email is required to ensure a thread")

    if thread_id:
        with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id, user_email, title, created_at, updated_at
                FROM conversation_threads
                WHERE id = %s
                """,
                (thread_id,),
            )
            row = cur.fetchone()
            if not row:
                raise LookupError("Thread not found")
            if row["user_email"] != user_email:
                raise PermissionError("Thread does not belong to the authenticated user")
            return dict(row)

    new_thread_id = thread_id or _generate_thread_id()
    normalized_title = _normalize_title_candidate(title)
    if not normalized_title:
        normalized_title = _generate_default_title()
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO conversation_threads (id, user_email, title)
            VALUES (%s, %s, %s)
            RETURNING id, user_email, title, created_at, updated_at
            """,
            (new_thread_id, user_email, normalized_title),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            raise RuntimeError("Failed to create conversation thread")
        conn.commit()
        return dict(row)


def list_threads(user_email: str) -> list[dict[str, Any]]:
    if not user_email:
        return []
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT
                t.id,
                t.title,
                t.created_at,
                t.updated_at,
                (
                    SELECT LEFT(content, 160)
                    FROM {CHAT_MESSAGES} m
                    WHERE m.thread_id = t.id
                    ORDER BY m.created_at DESC, m.message_id DESC
                    LIMIT 1
                ) AS last_message_preview
            FROM conversation_threads t
            WHERE t.user_email = %s
            ORDER BY t.updated_at DESC, t.created_at DESC
            """,
            (user_email,),
        )
        rows = cur.fetchall()
    return rows


def _keyword_search_threads(user_email: str, query: str, limit: int = 100) -> list[dict[str, Any]]:
    """Search a user's thread titles and messages with PostgreSQL full-text search."""
    normalized_query = str(query or "").strip()
    if not user_email or not normalized_query:
        return []

    bounded_limit = max(1, min(int(limit), 200))
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            WITH search_query AS (
                SELECT plainto_tsquery('simple', unaccent(%s)) AS tsquery
            ), message_matches AS (
                SELECT DISTINCT ON (m.thread_id)
                    m.thread_id,
                    m.message_id AS matched_message_id,
                    ts_rank_cd(m.content_tsv, q.tsquery) AS message_score,
                    LEFT(m.content, 160) AS matched_message_preview
                FROM {CHAT_MESSAGES} m
                JOIN conversation_threads owner
                    ON owner.id = m.thread_id AND owner.user_email = %s
                CROSS JOIN search_query q
                WHERE m.content_tsv @@ q.tsquery
                ORDER BY m.thread_id, message_score DESC, m.created_at DESC, m.message_id DESC
            )
            SELECT
                t.id,
                t.title,
                t.created_at,
                t.updated_at,
                (
                    SELECT LEFT(content, 160)
                    FROM {CHAT_MESSAGES} m
                    WHERE m.thread_id = t.id
                    ORDER BY m.created_at DESC, m.message_id DESC
                    LIMIT 1
                ) AS last_message_preview,
                mm.matched_message_preview,
                mm.matched_message_id
            FROM conversation_threads t
            CROSS JOIN search_query q
            LEFT JOIN message_matches mm ON mm.thread_id = t.id
            WHERE t.user_email = %s
              AND (
                  t.title_tsv @@ q.tsquery
                  OR mm.thread_id IS NOT NULL
              )
            ORDER BY (
                2 * ts_rank_cd(t.title_tsv, q.tsquery) + COALESCE(mm.message_score, 0)
            ) DESC, t.updated_at DESC, t.created_at DESC
            LIMIT %s
            """,
            (normalized_query, user_email, user_email, bounded_limit),
        )
        return cur.fetchall()


def search_threads(user_email: str, query: str, limit: int = 100) -> list[dict[str, Any]]:
    """Search History with shared keyword and semantic conversation retrieval."""
    import conversation_search

    limit = max(1, min(int(limit), 200))
    lexical = _keyword_search_threads(user_email, query, limit)
    matches = conversation_search.search_messages(user_email, query, limit=limit, per_thread=1)
    threads = {row["id"]: row for row in lexical}
    scores = {row["id"]: 1 / (20 + rank) for rank, row in enumerate(lexical, 1)}
    missing = [row["thread_id"] for row in matches if row["thread_id"] not in threads]
    if missing:
        with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT t.id, t.title, t.created_at, t.updated_at,
                   (SELECT LEFT(m.content, 160) FROM {CHAT_MESSAGES} m WHERE m.thread_id = t.id
                    ORDER BY m.created_at DESC, m.message_id DESC LIMIT 1) AS last_message_preview
                   FROM conversation_threads t WHERE t.user_email = %s AND t.id = ANY(%s)""",
                (user_email, missing),
            )
            threads.update({row["id"]: row for row in cur.fetchall()})
    for rank, match in enumerate(matches, 1):
        thread_id = match["thread_id"]
        if thread_id not in threads:
            continue
        threads[thread_id]["matched_message_preview"] = match["snippet"]
        threads[thread_id]["matched_message_id"] = match["message_id"]
        scores[thread_id] = scores.get(thread_id, 0) + 1 / (20 + rank)
    return sorted(threads.values(), key=lambda row: (-scores.get(row["id"], 0), row["id"]))[:limit]


def get_thread_with_messages(thread_id: str, user_email: str) -> dict[str, Any] | None:
    if not thread_id or not user_email:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, user_email, title, created_at, updated_at
            FROM conversation_threads
            WHERE id = %s AND user_email = %s
            """,
            (thread_id, user_email),
        )
        thread = cur.fetchone()
        if not thread:
            return None

        cur.execute(
            f"""
            SELECT
                message_id,
                role,
                content,
                metadata,
                created_at
            FROM {CHAT_MESSAGES}
            WHERE thread_id = %s
            ORDER BY created_at ASC, message_id ASC
            """,
            (thread_id,),
        )
        messages = cur.fetchall()

    for message in messages:
        message["metadata"] = _normalize_command_resolved_metadata(message.get("metadata"))

    thread["messages"] = messages
    thread.pop("user_email", None)
    return thread


def get_chat_state(user_email: str, thread_id: str | None = None) -> dict[str, Any]:
    """Cheap owner-scoped revision probe. Reads never extend session inactivity."""
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        if thread_id:
            cur.execute(
                "SELECT id, updated_at FROM conversation_threads WHERE id=%s AND user_email=%s",
                (thread_id, user_email),
            )
        else:
            cur.execute(
                """SELECT t.id,t.updated_at,ms.updated_at AS session_updated_at
                FROM main_sessions ms JOIN conversation_threads t
                  ON t.id=ms.current_thread_id AND t.user_email=ms.user_email
                WHERE ms.user_email=%s""", (user_email,),
            )
        row = cur.fetchone()
    if row is None or (not thread_id and _is_main_session_timed_out(row["session_updated_at"])):
        return {"thread_id": None, "revision": None}
    return {"thread_id": row["id"], "revision": row["updated_at"].isoformat()}


def get_conversation_history(thread_id: str, user_email: str) -> list[dict[str, str]]:
    thread = get_thread_with_messages(thread_id, user_email)
    if not thread:
        return []
    history: list[dict[str, str]] = []
    for message in thread["messages"]:
        role = message.get("role")
        content = message.get("content")
        if not role or not content:
            continue
        metadata = message.get("metadata") or {}
        if role == "system" and metadata.get("chat_error"):
            continue
        clock = metadata.get("request_time") or {}
        sent_at = clock.get("sent_at") or message.get("created_at")
        if sent_at:
            content = f"[Message sent at {sent_at}; timezone: {clock.get('timezone', 'unknown')}]\n{content}"
        item = {"role": role, "content": content}
        if sent_at:
            item["sent_at"] = str(sent_at)
            item["timezone"] = str(clock.get("timezone") or "UTC")
        history.append(item)
    return history


def load_working_context(thread_id: str, user_email: str) -> tuple[list[dict], dict, dict | None]:
    """Capture a bounded dialogue and its checkpoint at the same thread revision."""
    import conversation_workspace as workspace

    connection = get_conn(
        connect_timeout=5,
        options=db.GRAPH_READ_OPTIONS,
    ) if db.GRAPH_TASK_SCHEMA else get_conn()
    with connection as conn, conn.cursor(row_factory=dict_row) as cur:
        bind(cur,user_email)
        checkpoint="active_workspace"
        if db.GRAPH_TASK_SCHEMA:
            checkpoint="graph_read_workspace(id,active_workspace)"
        cur.execute(
            f"""SELECT {checkpoint} AS active_workspace, clock_timestamp() AS started_at
               FROM conversation_threads WHERE id = %s AND user_email = %s FOR SHARE""",
            (thread_id, user_email),
        )
        thread = cur.fetchone()
        if not thread:
            raise LookupError("Thread not found for user")
        saved = thread["active_workspace"]
        cur.execute(
            f"""SELECT message_id, role, left(content, %s) AS content, length(content) AS content_length,
                      created_at, metadata->'request_time' AS clock, metadata->'resolved_place' AS place,
                      metadata->>'learning_owner' AS learning_owner,
                      metadata->>'attachment_pdf_id' AS attachment_pdf_id
               FROM {CHAT_MESSAGES} WHERE thread_id = %s AND role IN ('user','assistant')
               ORDER BY created_at DESC, message_id DESC LIMIT %s""",
            (workspace.MAX_MESSAGE_CHARS, thread_id, workspace.RECENT_MESSAGES),
        )
        recent = cur.fetchall()
        sources = {}
        if saved.get("goal_message_id"):
            spans = [{"message_id": saved["goal_message_id"]}, *saved.get("notes", [])]
            cur.execute(
                f"""SELECT m.message_id, left(m.content, 1101) AS content, m.created_at,
                          m.metadata->'request_time' AS clock,
                          substr(m.content, span.start_at + 1, span.size) AS selection
                   FROM unnest(%s::bigint[], %s::int[], %s::int[]) AS span(id, start_at, size)
                   JOIN {CHAT_MESSAGES} m ON m.message_id = span.id
                   WHERE m.thread_id = %s AND m.role = 'user'""",
                ([s["message_id"] for s in spans], [s.get("offset", 0) for s in spans],
                 [s.get("length", 0) for s in spans], thread_id),
            )
            sources = {row["message_id"]: row for row in cur.fetchall()}
        conn.commit()
    saved, draft = workspace.split_research_draft(saved)
    state = workspace.hydrate(saved, sources, recent)
    if draft:
        state["_research_draft"] = draft
    state["started_at"] = thread["started_at"].astimezone(timezone.utc).isoformat(timespec="microseconds")
    latest = next((row for row in recent if row["role"] == "assistant"), {})
    return workspace.recent_dialogue(recent), state, {
        "resolved_place": latest.get("place"),
        "attachment_pdf_id": latest.get("attachment_pdf_id"),
    }


def stage_research_workbook(thread_id, owner, **change):
    from conversation_workspace import stage_research

    # Serialize with record_exchange and apply the same graph reference boundary.
    with get_conn(connect_timeout=3, options="-c lock_timeout=1500 -c statement_timeout=2500") as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            bind(cur, owner)
            body = "graph_read_workspace(id,active_workspace)" if db.GRAPH_TASK_SCHEMA else "active_workspace"
            cur.execute(f"SELECT {body} AS saved FROM conversation_threads WHERE id=%s AND user_email=%s FOR UPDATE",
                        (thread_id, owner))
            row = cur.fetchone()
            checkpoint = stage_research(row["saved"], **change) if row else None
            if checkpoint is None:
                return
            if db.GRAPH_TASK_SCHEMA:
                cur.execute("SELECT graph_write_workspace(%s,%s)", (thread_id, Jsonb(checkpoint)))
            else:
                cur.execute("UPDATE conversation_threads SET active_workspace=%s WHERE id=%s AND user_email=%s",
                            (Jsonb(checkpoint), thread_id, owner))
            conn.commit()


def get_latest_assistant_metadata(thread_id: str, user_email: str) -> dict[str, Any] | None:
    """Return metadata from the latest assistant message in a thread."""
    if not thread_id or not user_email:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT m.metadata
            FROM {CHAT_MESSAGES} m
            JOIN conversation_threads t ON t.id = m.thread_id
            WHERE m.thread_id = %s
              AND t.user_email = %s
              AND m.role = 'assistant'
            ORDER BY m.created_at DESC, m.message_id DESC
            LIMIT 1
            """,
            (thread_id, user_email),
        )
        row = cur.fetchone()

    if not row:
        return None
    metadata = row.get("metadata")
    normalized = _normalize_command_resolved_metadata(metadata)
    return normalized or None


def get_active_command_preview_id(thread_id: str, user_email: str) -> str | None:
    """Return the latest unresolved slash-command preview/clarification id.

    Command preview payloads are persisted on assistant message metadata, while
    the execution cache is best-effort and process-local. This helper lets
    clients recover the active draft after app/server restarts from the durable
    conversation record.
    """
    if not thread_id or not user_email:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT m.metadata
            FROM {CHAT_MESSAGES} m
            JOIN conversation_threads t ON t.id = m.thread_id
            WHERE m.thread_id = %s
              AND t.user_email = %s
              AND m.role = 'assistant'
            ORDER BY m.created_at DESC, m.message_id DESC
            LIMIT 20
            """,
            (thread_id, user_email),
        )
        rows = cur.fetchall()

    for row in rows:
        metadata = _normalize_command_resolved_metadata(row.get("metadata"))
        if not isinstance(metadata, dict):
            continue
        if metadata.get("command_resolved"):
            continue
        command_result = metadata.get("command_result")
        if not isinstance(command_result, dict):
            continue

        result_type = str(command_result.get("type") or "").strip()
        if result_type in {"event_confirmation", "contact_confirmation"}:
            preview_id = str(command_result.get("preview_id") or "").strip()
            if preview_id:
                return preview_id
        if result_type == "need_user_input":
            clarification_id = str(command_result.get("clarification_id") or "").strip()
            if clarification_id:
                return clarification_id

    return None


def get_command_exchange_from_metadata(
    preview_id: str,
    user_email: str,
) -> dict[str, Any] | None:
    """Load a persisted command exchange by preview/clarification id."""
    if not preview_id or not user_email:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT
                m.thread_id,
                m.message_id AS assistant_message_id,
                m.metadata AS assistant_metadata,
                (
                    SELECT u.content
                    FROM {CHAT_MESSAGES} u
                    WHERE u.thread_id = m.thread_id
                      AND u.role = 'user'
                      AND (
                          u.created_at < m.created_at
                          OR (u.created_at = m.created_at AND u.message_id < m.message_id)
                      )
                    ORDER BY u.created_at DESC, u.message_id DESC
                    LIMIT 1
                ) AS user_message
            FROM {CHAT_MESSAGES} m
            JOIN conversation_threads t ON t.id = m.thread_id
            WHERE t.user_email = %s
              AND m.role = 'assistant'
              AND (
                  m.metadata -> 'command_result' ->> 'preview_id' = %s
                  OR m.metadata -> 'command_result' ->> 'clarification_id' = %s
              )
            ORDER BY m.created_at DESC, m.message_id DESC
            LIMIT 1
            """,
            (user_email, preview_id, preview_id),
        )
        row = cur.fetchone()

    if not row:
        return None
    metadata = _normalize_command_resolved_metadata(row.get("assistant_metadata"))
    return {
        "thread_id": row.get("thread_id"),
        "assistant_message_id": row.get("assistant_message_id"),
        "assistant_metadata": metadata,
        "user_message": row.get("user_message"),
    }


def record_exchange(
    thread_id: str,
    user_email: str,
    user_message: str,
    assistant_message: str,
    user_metadata: dict[str, Any] | None = None,
    assistant_metadata: dict[str, Any] | None = None,
    *,
    defer_title: bool = False,
    workspace_change: dict[str, Any] | None = None,
    reply_error: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not thread_id or not user_email:
        raise ValueError("thread_id and user_email are required")

    from time_context import current_context, snapshot

    user_metadata = dict(user_metadata or {})
    user_metadata.setdefault("request_time", current_context() or snapshot())
    if reply_error is not None:
        # A failed reply is visible in the transcript as an app status.
        assistant_metadata = {**(assistant_metadata or {}), "chat_error": reply_error}
    result = (assistant_metadata or {}).get("command_result") or {}
    state = result.get("command_state") or {}
    owner = state.get("command_name")
    if result.get("type") in {"contact_confirmation", "event_confirmation"}:
        owner = result["type"].removesuffix("_confirmation")
    if result.get("source") in {"contact_command", "event_command"}:
        owner = result["source"].removesuffix("_command")
    if owner in {"contact", "event"}:
        user_metadata["learning_owner"] = owner

    title_candidate = None if defer_title else _normalize_title_candidate(user_message)

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT
                id,
                title,
                active_workspace,
                (
                    SELECT COUNT(*)
                    FROM {CHAT_MESSAGES}
                    WHERE thread_id = %s
                ) AS message_count
            FROM conversation_threads
            WHERE id = %s AND user_email = %s
            FOR UPDATE
            """,
            (thread_id, thread_id, user_email),
        )
        row = cur.fetchone()
        if row is None:
            raise LookupError("Thread not found for user")

        current_title = row.get("title")
        message_count_before = row.get("message_count") or 0

        cur.execute(
            """
            INSERT INTO conversation_messages (thread_id, role, content, metadata)
            VALUES
                (%s, 'user', %s, %s),
                (%s, %s, %s, %s)
            RETURNING message_id, role
            """,
            (
                thread_id,
                user_message,
                Json(user_metadata or {}),
                thread_id,
                "system" if reply_error is not None else "assistant",
                assistant_message,
                Json(assistant_metadata or {}),
            ),
        )
        inserted = cur.fetchall()

        if workspace_change is not None:
            from conversation_workspace import advance

            user_id = next(item["message_id"] for item in inserted if item["role"] == "user")
            saved = row["active_workspace"]
            if db.GRAPH_TASK_SCHEMA:
                bind(cur, user_email)
                cur.execute(
                    "SELECT graph_read_workspace(%s,%s) AS checkpoint", (thread_id, Jsonb(saved))
                )
                saved = cur.fetchone()["checkpoint"]
            checkpoint = advance(saved, workspace_change, user_id, user_message)
            if checkpoint is not None:
                if db.GRAPH_TASK_SCHEMA:
                    cur.execute("SELECT graph_write_workspace(%s,%s)", (thread_id, Jsonb(checkpoint)))
                else:
                    cur.execute("UPDATE conversation_threads SET active_workspace=%s WHERE id=%s",
                                (Json(checkpoint), thread_id))

        if title_candidate:
            cur.execute(
                """
                UPDATE conversation_threads
                SET
                    updated_at = NOW(),
                    title = CASE
                        WHEN (title IS NULL OR btrim(title) = '') THEN %s
                        ELSE title
                    END
                WHERE id = %s
                """,
                (title_candidate, thread_id),
            )
        else:
            cur.execute(
                """
                UPDATE conversation_threads
                SET updated_at = NOW()
                WHERE id = %s
                """,
                (thread_id,),
            )

        conn.commit()

    user_id = assistant_id = -1
    for row in inserted:
        if row["role"] == "user":
            user_id = row["message_id"]
        else:
            assistant_id = row["message_id"]
    return {
        "user_message_id": user_id,
        "assistant_message_id": assistant_id,
        "message_count_before": message_count_before,
        "previous_title": current_title,
    }


def set_message_metadata_field(
    message_id: int,
    field: str,
    value: Any,
) -> bool:
    """Merge a single key into a message's metadata JSONB column.

    Returns True if the row was updated, False otherwise.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE conversation_messages
            SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
            WHERE message_id = %s
            RETURNING thread_id
            """,
            (Json({field: value}), message_id),
        )
        changed = cur.fetchone()
        updated = changed is not None
        if updated:
            cur.execute("UPDATE conversation_threads SET updated_at=NOW() WHERE id=%s", (changed["thread_id"],))
            conn.commit()
        else:
            conn.rollback()
        return updated


def find_message_id_by_metadata_preview(preview_id: str) -> int | None:
    """Find the assistant message whose metadata contains a given preview_id.

    Searches ``metadata -> 'command_result' -> 'preview_id'`` in
    ``conversation_messages``. Returns the ``message_id`` or ``None``.
    """
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT message_id
            FROM {CHAT_MESSAGES}
            WHERE role = 'assistant'
              AND metadata -> 'command_result' ->> 'preview_id' = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (preview_id,),
        )
        row = cur.fetchone()
        return row["message_id"] if row else None


def delete_thread(thread_id: str, user_email: str) -> bool:
    if not thread_id or not user_email:
        return False

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM conversation_threads
            WHERE id = %s AND user_email = %s
            RETURNING 1
            """,
            (thread_id, user_email),
        )
        deleted = cur.fetchone() is not None
        if deleted:
            conn.commit()
        else:
            conn.rollback()
        return deleted


def update_thread_title(thread_id: str, user_email: str, title: str) -> dict[str, Any] | None:
    normalized = _normalize_title_candidate(title)
    if not normalized:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE conversation_threads
            SET title = %s, updated_at = NOW()
            WHERE id = %s AND user_email = %s
            RETURNING id, user_email, title, created_at, updated_at
            """,
            (normalized, thread_id, user_email),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        conn.commit()
    return dict(row)


def update_default_thread_title(
    thread_id: str,
    user_email: str,
    title: str,
    *,
    expected_title: str | None,
) -> dict[str, Any] | None:
    """Set an asynchronously generated title only while the thread is untitled."""
    normalized = _normalize_title_candidate(title)
    if not normalized or not is_default_title(expected_title):
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            UPDATE conversation_threads
            SET title = %s, updated_at = NOW()
            WHERE id = %s AND user_email = %s
              AND title IS NOT DISTINCT FROM %s
            RETURNING id, user_email, title, created_at, updated_at
            """,
            (normalized, thread_id, user_email, expected_title),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        conn.commit()
    return dict(row)


# ---------------------------------------------------------------------------
# Main Session (Quick Chat mode)
# ---------------------------------------------------------------------------

DEFAULT_IDLE_MINUTES = 30
RESET_TRIGGERS = ["/new"]


def _is_main_session_timed_out(updated_at: datetime, idle_minutes: int = DEFAULT_IDLE_MINUTES) -> bool:
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - updated_at
    return elapsed.total_seconds() > (idle_minutes * 60)


def parse_session_command(message: str) -> tuple[bool, str]:
    """
    Parse message for session commands like /new.
    Returns (is_reset, stripped_body).

    DEPRECATED: Use commands.parser.parse_command instead.
    This function is maintained for backward compatibility with /new command.
    """
    body = message.strip()
    body_lower = body.lower()
    for trigger in RESET_TRIGGERS:
        if body_lower == trigger:
            return (True, "")
        if body_lower.startswith(f"{trigger} "):
            return (True, body[len(trigger) :].strip())
    return (False, body)


def get_main_session(user_email: str) -> dict[str, Any] | None:
    """Get main session metadata for user, including the thread if it exists."""
    if not user_email:
        return None

    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        # Debug: verify search path before query
        cur.execute("SHOW search_path")
        sp = cur.fetchone()
        logger.debug("[conversations] get_main_session search_path=%s", sp)

        # Debug: check if table exists
        cur.execute("""
            SELECT table_schema, table_name
            FROM information_schema.tables
            WHERE table_name = 'main_sessions'
        """)
        tables = cur.fetchall()
        logger.debug("[conversations] main_sessions table locations: %s", tables)

        cur.execute(
            """
            SELECT
                ms.user_email,
                ms.current_thread_id,
                ms.updated_at,
                t.id AS thread_id,
                t.title AS thread_title,
                t.created_at AS thread_created_at
            FROM main_sessions ms
            LEFT JOIN conversation_threads t ON t.id = ms.current_thread_id
            WHERE ms.user_email = %s
            """,
            (user_email,),
        )
        return cur.fetchone()


def clear_main_session_thread(user_email: str) -> None:
    if not user_email:
        return
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE main_sessions
            SET current_thread_id = NULL,
                updated_at = NOW()
            WHERE user_email = %s
            """,
            (user_email,),
        )
        conn.commit()


def delete_empty_threads(user_email: str | None = None) -> int:
    with get_conn() as conn, conn.cursor() as cur:
        if user_email:
            cur.execute(
                f"""
                DELETE FROM conversation_threads t
                WHERE t.user_email = %s
                  AND NOT EXISTS (
                      SELECT 1
                      FROM {CHAT_MESSAGES} m
                      WHERE m.thread_id = t.id
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM main_sessions ms
                      WHERE ms.user_email = t.user_email
                        AND ms.current_thread_id = t.id
                  )
                RETURNING 1
                """,
                (user_email,),
            )
        else:
            cur.execute(
                f"""
                DELETE FROM conversation_threads t
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM {CHAT_MESSAGES} m
                    WHERE m.thread_id = t.id
                )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM main_sessions ms
                      WHERE ms.current_thread_id = t.id
                  )
                RETURNING 1
                """
            )
        deleted_rows = cur.fetchall()
        conn.commit()
    return len(deleted_rows)


def get_active_main_session(user_email: str, idle_minutes: int = DEFAULT_IDLE_MINUTES) -> dict[str, Any] | None:
    main_session = get_main_session(user_email)
    if not main_session:
        return None

    current_thread_id = main_session.get("current_thread_id")
    thread_id = main_session.get("thread_id")
    updated_at = main_session.get("updated_at")

    if not current_thread_id or not thread_id or not isinstance(updated_at, datetime):
        if current_thread_id and not thread_id:
            clear_main_session_thread(user_email)
        return None

    if _is_main_session_timed_out(updated_at, idle_minutes=idle_minutes):
        clear_main_session_thread(user_email)
        return None

    return main_session


def _upsert_main_session(user_email: str, thread_id: str) -> None:
    """Create or update main session pointer."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO main_sessions (user_email, current_thread_id, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (user_email) DO UPDATE
            SET current_thread_id = EXCLUDED.current_thread_id,
                updated_at = NOW()
            """,
            (user_email, thread_id),
        )
        conn.commit()


def set_main_session_thread(user_email: str, thread_id: str) -> None:
    """Set the main session thread explicitly."""
    if not user_email or not thread_id:
        return
    _upsert_main_session(user_email, thread_id)


def _touch_main_session(user_email: str) -> None:
    """Update the main session timestamp without changing the thread."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE main_sessions
            SET updated_at = NOW()
            WHERE user_email = %s
            """,
            (user_email,),
        )
        conn.commit()


def _create_thread_for_main_session(user_email: str) -> dict[str, Any]:
    """Create a new thread for the main session with a temporary default title."""
    new_thread_id = _generate_thread_id()
    title = _generate_default_title()
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO conversation_threads (id, user_email, title)
            VALUES (%s, %s, %s)
            RETURNING id, user_email, title, created_at, updated_at
            """,
            (new_thread_id, user_email, title),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            raise RuntimeError("Failed to create main session thread")
        conn.commit()
        return dict(row)


def resolve_main_session(
    user_email: str,
    message: str,
    idle_minutes: int = DEFAULT_IDLE_MINUTES,
) -> tuple[dict[str, Any], bool, str]:
    """
    Resolve main session for user.

    Returns: (thread, is_new_session, stripped_message)
    - thread: The conversation thread dict
    - is_new_session: True if a new session was created (timeout or /new command)
    - stripped_message: The message with any command prefix removed
    """
    if not user_email:
        raise ValueError("user_email is required")

    is_reset, stripped_body = parse_session_command(message)
    delete_empty_threads(user_email)
    main_session = get_main_session(user_email)

    # First time user or no main session exists
    if main_session is None:
        thread = _create_thread_for_main_session(user_email)
        _upsert_main_session(user_email, thread["id"])
        return (thread, True, stripped_body)

    # Check if the current thread still exists (may have been deleted)
    current_thread_id = main_session.get("current_thread_id")
    thread_exists = main_session.get("thread_id") is not None

    if not thread_exists or not current_thread_id:
        # Thread was deleted, create a new one
        thread = _create_thread_for_main_session(user_email)
        _upsert_main_session(user_email, thread["id"])
        return (thread, True, stripped_body)

    # Check idle timeout
    updated_at = main_session["updated_at"]
    is_timed_out = _is_main_session_timed_out(updated_at, idle_minutes=idle_minutes)

    if is_reset or is_timed_out:
        # Create new thread, update pointer
        thread = _create_thread_for_main_session(user_email)
        _upsert_main_session(user_email, thread["id"])
        return (thread, True, stripped_body)

    # Use existing thread, update timestamp
    _touch_main_session(user_email)

    # Get the full thread data
    with get_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id, user_email, title, created_at, updated_at
            FROM conversation_threads
            WHERE id = %s AND user_email = %s
            """,
            (current_thread_id, user_email),
        )
        thread = cur.fetchone()

    if not thread:
        # Shouldn't happen, but handle gracefully
        thread = _create_thread_for_main_session(user_email)
        _upsert_main_session(user_email, thread["id"])
        return (thread, True, stripped_body)

    return (thread, False, stripped_body)
