from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import graph_projects
import graph_task_link_reads as task_links
import graph_tasks
from db import bounded_graph_reads, get_conn
from schemas import TodoIn

__all__ = [
    "delete_todo",
    "get_todo",
    "ingest_todo",
    "list_event_todos",
    "list_todos",
    "list_unlinked_relevant_todos",
    "update_todo_status",
]

TODO_STATUS_PENDING = "pending"
TODO_STATUS_COMPLETED = "completed"
LEGACY_COMPLETED_STATUSES = ("complete", "done", "accomplished", "closed")


def normalize_todo_status(status: str | None) -> str:
    normalized = (status or "").strip().lower()
    if normalized == "cancelled":
        return "cancelled"
    if normalized == TODO_STATUS_COMPLETED or normalized in LEGACY_COMPLETED_STATUSES:
        return TODO_STATUS_COMPLETED
    return TODO_STATUS_PENDING


def _status_sql_expression(column_name: str) -> str:
    return (
        "CASE "
        f"WHEN lower(coalesce({column_name}, '')) = 'cancelled' THEN 'cancelled' "
        f"WHEN lower(coalesce({column_name}, '')) = %s THEN %s "
        f"WHEN lower(coalesce({column_name}, '')) = ANY(%s) THEN %s "
        "ELSE %s END"
    )


def _status_sql_params() -> tuple[str, str, list[str], str, str]:
    return (
        TODO_STATUS_COMPLETED,
        TODO_STATUS_COMPLETED,
        list(LEGACY_COMPLETED_STATUSES),
        TODO_STATUS_COMPLETED,
        TODO_STATUS_PENDING,
    )


def ingest_todo(todo: TodoIn, *, user_email: str) -> None:
    normalized_status = normalize_todo_status(todo.status)
    with get_conn() as conn, conn.cursor() as cur:
        if graph_tasks.enabled():
            graph_tasks.manual(cur, user_email, todo)
            conn.commit()
            return
        cur.execute(
            """
            INSERT INTO todos (
              todo_id,
              description,
              status,
              due_date
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (todo_id) DO UPDATE
              SET description = EXCLUDED.description,
                  status = EXCLUDED.status,
                  due_date = EXCLUDED.due_date,
                  updated_at = NOW()
            """,
            (
                todo.todo_id,
                todo.description,
                normalized_status,
                todo.due_date,
            ),
        )

        _replace_todo_links(
            cur,
            todo.todo_id,
            todo.contact_ids or [],
            todo.event_ids or [],
            todo.place_ids or [],
        )

        conn.commit()


def list_todos(*, open_only: bool = False, order: str | None = None, user_email: str | None = None,
               ranked_ids: list[str] | None = None) -> list[dict[str, Any]]:
    status_expr = _status_sql_expression("status")
    filters = []
    params: list[Any] = list(_status_sql_params())
    if not graph_tasks.enabled():
        params.append(user_email)
    if open_only:
        filters.append(f"({status_expr}) = %s")
        params.extend(_status_sql_params())
        params.append(TODO_STATUS_PENDING)

    if ranked_ids is not None:
        filters.append("todo_id=ANY(%s)")
        params.append(ranked_ids)
    where_clause = "WHERE " + " AND ".join(filters) if filters else ""

    if ranked_ids is not None:
        order_clause = "ORDER BY array_position(%s::text[],todo_id)"
        params.append(ranked_ids)
    elif order == "due":
        order_clause = (
            "ORDER BY "
            "CASE "
            "WHEN due_date IS NULL THEN 3 "
            "WHEN due_date < CURRENT_DATE THEN 0 "
            "WHEN due_date = CURRENT_DATE THEN 1 "
            "ELSE 2 END, "
            "due_date ASC NULLS LAST, "
            "created_at DESC"
        )
    else:
        order_clause = (
            "ORDER BY "
            "CASE WHEN due_date IS NULL THEN 1 ELSE 0 END, "
            "due_date ASC NULLS LAST, "
            "created_at DESC"
        )

    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur,user_email)
        project_col="NULL::text" if graph_tasks.enabled() else "(SELECT p.project_id FROM intelligence_projects p WHERE p.project_id=todos.project_id AND p.user_email=%s)"
        assignment_cols = "" if graph_tasks.enabled() else "assignee_kind,assignee_ref,"
        cur.execute(
            f"""
            SELECT todo_id, description, ({status_expr}) AS status, due_date, created_at, updated_at,
                   {assignment_cols} {project_col} AS project_id
            FROM todos
            {where_clause}
            {order_clause}
            """,
            tuple(params),
        )
        rows = [dict(row) for row in cur.fetchall()]

        todo_ids: list[str] = [str(row.get("todo_id")) for row in rows if row.get("todo_id")]
        if graph_tasks.enabled():
            visible = graph_tasks.assignment_reads(cur, user_email, todo_ids)
            rows = [{**r, **visible[r["todo_id"]]} for r in rows if r["todo_id"] in visible]
            todo_ids = list(visible)
            by_task=graph_projects.memberships(cur,user_email,todo_ids)
            for record in rows:
                linked=by_task.get(record["todo_id"],[])
                record.update(project_id=linked[0]["project_id"] if len(linked)==1 else None,projects=linked)
        link_map = _collect_todo_links(conn, todo_ids)

        todos: list[dict[str, Any]] = []
        for row in rows:
            todo_id = row.get("todo_id")
            if not todo_id:
                continue
            links = link_map.get(todo_id, {})
            todos.append(
                {
                    "todo_id": todo_id,
                    "description": row.get("description"),
                    "status": row.get("status"),
                    "due_date": row["due_date"].isoformat() if row.get("due_date") else None,
                    "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
                    "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
                    "contacts": links.get("contacts", []),
                    "events": links.get("events", []),
                    "places": links.get("places", []),
                    "assignee_kind": row.get("assignee_kind", "user"),
                    "assignee_ref": row.get("assignee_ref"),
                    **{k: row[k] for k in ("assignment_id", "assignment_version") if k in row},
                    "project_id": row.get("project_id"),
                    **({"projects":row["projects"]} if "projects" in row else {}),
                }
            )
        return todos


def list_event_todos(
    event_id: str,
    days: int = 14,
    *,
    pending_only: bool = False,
    user_email: str | None = None,
) -> list[dict[str, Any]]:
    if not event_id:
        return []
    return list_todos_by_event(
        [event_id], days=days, pending_only=pending_only, user_email=user_email
    ).get(event_id, [])


def list_todos_by_event(
    event_ids: list[str], *, days: int = 14, pending_only: bool = False, user_email: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    if not event_ids:
        return {}
    status_expr = _status_sql_expression("t.status")
    if pending_only:
        status_filter = f"AND ({status_expr}) = %s"
        params: tuple = (
            event_ids,
            *_status_sql_params(),
            TODO_STATUS_PENDING,
        )
    else:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        status_filter = (
            "AND ("
            f"  ({status_expr}) = %s"
            "  OR ("
            f"    ({status_expr}) = %s"
            "    AND (t.updated_at >= %s OR (t.updated_at IS NULL AND t.created_at >= %s))"
            "  )"
            ")"
        )
        params = (
            event_ids,
            *_status_sql_params(),
            TODO_STATUS_PENDING,
            *_status_sql_params(),
            TODO_STATUS_COMPLETED,
            cutoff,
            cutoff,
        )
    with get_conn() as conn, conn.cursor() as cur:
        if user_email:
            graph_projects.bind(cur, user_email)
        # Resolve only links from the requested events. The broad task view
        # also expands assignments, which this read never displays.
        links = "SELECT event_id,todo_id FROM todo_events WHERE event_id=ANY(%s)"
        if task_links.GRAPH:
            links = """
                SELECT requested.event_id,origin.row_key->>0 AS todo_id
                FROM (SELECT DISTINCT unnest(%s::text[]) AS event_id) requested
                JOIN graph_node_origins ev ON ev.relation='events'
                  AND ev.row_key=jsonb_build_array(requested.event_id)
                CROSS JOIN LATERAL (
                    SELECT subject_id FROM graph_readable_binary
                    WHERE object_id=ev.node_id AND predicate='TASK_EVENT' OFFSET 0
                ) link
                JOIN graph_node_origins origin ON origin.node_id=link.subject_id AND origin.relation='todos'
                WHERE graph_can_read_nodes(ARRAY[origin.node_id])
            """
        cur.execute(
            f"""
            WITH links AS MATERIALIZED ({links})
            SELECT te.event_id,t.todo_id,t.description,t.status,t.due_date,t.created_at,t.updated_at
            FROM links te JOIN todos t USING(todo_id)
            WHERE TRUE {status_filter}
            ORDER BY
              CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
              t.due_date ASC NULLS LAST,
              t.created_at DESC
            """,
            params,
        )
        rows = [dict(row) for row in cur.fetchall()]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["event_id"], []).append(row)
    return {key: _serialize_todo_rows(items) for key, items in grouped.items()}


def list_unlinked_relevant_todos(
    days: int = 14,
    *,
    pending_only: bool = False,
    user_email: str | None = None,
) -> list[dict[str, Any]]:
    status_expr = _status_sql_expression("t.status")
    if pending_only:
        status_filter = f"AND ({status_expr}) = %s"
        params: tuple = (*_status_sql_params(), TODO_STATUS_PENDING)
    else:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        status_filter = (
            "AND ("
            f"  ({status_expr}) = %s"
            "  OR ("
            f"    ({status_expr}) = %s"
            "    AND (t.updated_at >= %s OR (t.updated_at IS NULL AND t.created_at >= %s))"
            "  )"
            ")"
        )
        params = (
            *_status_sql_params(),
            TODO_STATUS_PENDING,
            *_status_sql_params(),
            TODO_STATUS_COMPLETED,
            cutoff,
            cutoff,
        )
    if graph_tasks.enabled():
        tasks = """todos t JOIN graph_node_origins task
            ON task.relation='todos' AND task.row_key=jsonb_build_array(t.todo_id)"""
        visible = "AND graph_can_read_nodes(ARRAY[task.node_id])"
        event_links = """SELECT 1 FROM graph_readable_binary e
            JOIN graph_node_origins event ON event.node_id=e.object_id AND event.relation='events'
            WHERE e.subject_id=task.node_id AND e.predicate='TASK_EVENT' OFFSET 0"""
    else:
        tasks = "todos t"
        visible = ""
        event_links = "SELECT 1 FROM todo_events te WHERE te.todo_id=t.todo_id"
    with bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        if user_email:
            graph_projects.bind(cur, user_email)
        cur.execute(
            f"""
            SELECT
              t.todo_id,
              t.description,
              t.status,
              t.due_date,
              t.created_at,
              t.updated_at
            FROM {tasks}
            WHERE NOT EXISTS ({event_links})
              {status_filter}
              {visible}
            ORDER BY
              CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
              t.due_date ASC NULLS LAST,
              t.created_at DESC
            """,
            params,
        )
        rows = [dict(row) for row in cur.fetchall()]
    return _serialize_todo_rows(rows)


def _writable_task_node(cur, user_email, todo_id):
    graph_tasks.bind(cur, user_email)
    graph_tasks.lock(cur, "graph_task", todo_id)
    try:
        _, node = graph_tasks.task_access(cur, user_email, todo_id)
    except graph_tasks.TaskConflict:
        return None
    return node


def update_todo_status(todo_id: str, status: str, *, user_email: str) -> bool:
    if not todo_id:
        return False
    cleaned_status = normalize_todo_status(status)
    with get_conn() as conn, conn.cursor() as cur:
        if graph_tasks.enabled() and _writable_task_node(cur, user_email, todo_id) is None:
            return False
        cur.execute(
            f"""
            UPDATE todos
            SET status = %s,
                updated_at = NOW()
            WHERE todo_id = %s AND EXISTS (
                SELECT 1 FROM {graph_projects.RECORDS} r WHERE r.kind='task' AND r.record_id=todos.todo_id
                AND (r.owner_email IS NULL OR r.owner_email=%s)
            )
            """,
            (cleaned_status, todo_id, user_email),
        )
        updated = cur.rowcount > 0
        conn.commit()
    return updated


def get_todo(todo_id: str, *, user_email: str | None = None) -> dict[str, Any] | None:
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur,user_email)
        if graph_tasks.enabled():
            cur.execute("""SELECT t.todo_id,t.description,t.status,t.due_date,t.created_at,t.updated_at
                FROM todos t WHERE t.todo_id=%s""",(todo_id,))
        else:
            cur.execute(
                """
                SELECT t.todo_id, t.description, t.status, t.due_date, t.created_at, t.updated_at,
                       t.assignee_kind, t.assignee_ref, p.project_id, p.title AS project_title,
                       c.display_name AS assignee_name
                FROM todos t LEFT JOIN intelligence_projects p ON p.project_id=t.project_id AND p.user_email=%s
                LEFT JOIN contacts c ON t.assignee_kind='contact' AND c.contact_id=t.assignee_ref
                WHERE t.todo_id = %s
                """,
                (user_email, todo_id),
            )
        raw_row = cur.fetchone()
        row = dict(raw_row) if raw_row else None
        if not row:
            return None

        if graph_tasks.enabled():
            visible = graph_tasks.assignment_reads(cur, user_email, [todo_id])
            if todo_id not in visible:
                return None
            row.update(visible[todo_id])
            linked=graph_projects.memberships(cur,user_email,[todo_id]).get(todo_id,[])
            row.update(projects=linked,project_id=linked[0]["project_id"] if len(linked)==1 else None,
                       project_title=linked[0]["title"] if len(linked)==1 else None)
        link_map = _collect_todo_links(conn, [todo_id])
        links = link_map.get(todo_id, {})
        evidence = []
        if user_email and graph_tasks.enabled():
            evidence = graph_tasks.detail_evidence(cur, user_email, todo_id)
        elif user_email:
            cur.execute(f"""SELECT action, evidence, recorded_at FROM {graph_projects.TASK_EVIDENCE}
                WHERE todo_id=%s AND user_email=%s ORDER BY recorded_at DESC LIMIT 10""", (todo_id, user_email))
            evidence = [dict(r) for r in cur.fetchall()]

        return {
            "todo_id": row.get("todo_id"),
            "description": row.get("description"),
            "status": normalize_todo_status(row.get("status")),
            "due_date": row["due_date"].isoformat() if row.get("due_date") else None,
            "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
            "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
            "contacts": links.get("contacts", []),
            "events": links.get("events", []),
            "places": links.get("places", []),
            "assignee_kind": row.get("assignee_kind", "user"),
            "assignee_ref": row.get("assignee_ref"),
            **{k: row[k] for k in ("assignment_id", "assignment_version") if k in row},
            "assignee_name": row.get("assignee_name"),
            "project_id": row.get("project_id"),
                    **({"projects":row["projects"]} if "projects" in row else {}),
            "project_title": row.get("project_title"),
            "analysis_evidence": evidence,
        }


def delete_todo(todo_id: str, *, user_email: str) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        if graph_tasks.enabled():
            node = _writable_task_node(cur, user_email, todo_id)
            if node is None:
                return False
            cur.execute("UPDATE graph_nodes SET retired_at=clock_timestamp() WHERE node_id=%s", (node,))
        else:
            cur.execute("DELETE FROM todo_contacts WHERE todo_id = %s", (todo_id,))
            cur.execute("DELETE FROM todo_events WHERE todo_id = %s", (todo_id,))
            cur.execute("DELETE FROM todo_places WHERE todo_id = %s", (todo_id,))
        cur.execute(
            """
            DELETE FROM todos
            WHERE todo_id = %s
            """,
            (todo_id,),
        )
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted


def _replace_todo_links(
    cur,
    todo_id: str,
    contact_ids: Sequence[str],
    event_ids: Sequence[str],
    place_ids: Sequence[str],
) -> None:
    if graph_tasks.enabled():
        graph_tasks.replace_links(cur,todo_id,contact_ids,event_ids,place_ids)
        return
    cur.execute("DELETE FROM todo_contacts WHERE todo_id = %s", (todo_id,))
    cur.execute("DELETE FROM todo_events WHERE todo_id = %s", (todo_id,))
    cur.execute("DELETE FROM todo_places WHERE todo_id = %s", (todo_id,))

    for contact_id in contact_ids:
        if contact_id:
            cur.execute(
                "INSERT INTO todo_contacts (todo_id, contact_id) VALUES (%s, %s)",
                (todo_id, contact_id),
            )

    for event_id in event_ids:
        if event_id:
            cur.execute(
                "INSERT INTO todo_events (todo_id, event_id) VALUES (%s, %s)",
                (todo_id, event_id),
            )

    for place_id in place_ids:
        if place_id:
            cur.execute(
                "INSERT INTO todo_places (todo_id, place_id) VALUES (%s, %s)",
                (todo_id, place_id),
            )


def _collect_todo_links(conn, todo_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not todo_ids:
        return {}

    link_map: dict[str, dict[str, Any]] = {
        todo_id: {"contacts": [], "events": [], "places": []} for todo_id in todo_ids
    }

    def event_link(event_id, title, start_date):
        link = {"id": event_id, "title": title or event_id}
        if start_date:
            link["start_date"] = start_date.isoformat()
        return link

    with conn.cursor() as cur:
        if graph_tasks.enabled():
            cur.execute(
                """SELECT task.todo_id,l.predicate,l.record_id,e.title,e.start_date
                FROM (SELECT DISTINCT unnest(%s::text[]) AS todo_id) task
                JOIN graph_node_origins o ON o.relation='todos' AND o.row_key=jsonb_build_array(task.todo_id)
                CROSS JOIN LATERAL (
                    SELECT predicate,record_id FROM graph_task_links WHERE subject_id=o.node_id OFFSET 0
                ) l
                LEFT JOIN events e ON l.predicate='TASK_EVENT' AND e.id=l.record_id
                ORDER BY e.start_date NULLS LAST,l.record_id""",
                (list(todo_ids),),
            )
            for row in cur.fetchall():
                links = link_map[row["todo_id"]]
                predicate, record_id = row["predicate"], row["record_id"]
                if predicate == "TASK_EVENT":
                    links["events"].append(event_link(record_id, row["title"], row["start_date"]))
                elif predicate == "TASK_CONTACT":
                    links["contacts"].append(record_id)
                else:
                    links["places"].append(record_id)
            return link_map

        cur.execute(
            f"""
            SELECT todo_id, contact_id
            FROM {task_links.CONTACTS}
            WHERE todo_id = ANY(%s)
            """,
            (list(todo_ids),),
        )
        for row in cur.fetchall():
            link_map.setdefault(row["todo_id"], {"contacts": [], "events": [], "places": []})[
                "contacts"
            ].append(row["contact_id"])

        cur.execute(
            f"""
            SELECT
              te.todo_id,
              te.event_id,
              ev.title,
              ev.start_date
            FROM {task_links.EVENTS} AS te
            LEFT JOIN events AS ev ON ev.id = te.event_id
            WHERE te.todo_id = ANY(%s)
            ORDER BY ev.start_date NULLS LAST, te.event_id
            """,
            (list(todo_ids),),
        )
        for row in cur.fetchall():
            events = link_map.setdefault(
                row["todo_id"], {"contacts": [], "events": [], "places": []}
            )["events"]
            events.append(event_link(row["event_id"], row.get("title"), row.get("start_date")))

        cur.execute(
            f"""
            SELECT todo_id, place_id
            FROM {task_links.PLACES}
            WHERE todo_id = ANY(%s)
            """,
            (list(todo_ids),),
        )
        for row in cur.fetchall():
            link_map.setdefault(row["todo_id"], {"contacts": [], "events": [], "places": []})[
                "places"
            ].append(row["place_id"])

    return link_map


def _serialize_todo_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    todos: list[dict[str, Any]] = []
    for row in rows:
        todos.append(
            {
                "todo_id": row.get("todo_id"),
                "description": row.get("description"),
                "status": normalize_todo_status(row.get("status")),
                "due_date": row["due_date"].isoformat() if row.get("due_date") else None,
                "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
                "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
            }
        )
    return todos
