from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, cast

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

import graph_associations as graph_assoc
from graph_request_context import request_viewer
from observability import learning_activity
from observability.chat_timing import chat_stage
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_bounded_graph_reads = ContextVar("bounded_graph_reads", default=False)
GRAPH_READ_OPTIONS = "-c statement_timeout=10000 -c lock_timeout=2000 -c jit=off"

# Construct DB connection string from environment variables
POSTGRES_USER = os.getenv("POSTGRES_USER")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")
POSTGRES_DB = os.getenv("POSTGRES_DB")
POSTGRES_HOST = os.getenv("POSTGRES_HOST")
POSTGRES_PORT = os.getenv("POSTGRES_PORT")
POSTGRES_SCHEMA = (os.getenv("POSTGRES_SCHEMA") or "public").strip()

GRAPH_TASK_SCHEMA = (os.getenv("BRAIN_GRAPH_SCHEMA") or os.getenv("GRAPH_TASK_SCHEMA") or "").strip()

CHAT_MESSAGES = "graph_conversation_messages" if GRAPH_TASK_SCHEMA == "brain_graph" else "conversation_messages"

DB_DSN = f"postgresql://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"

# Log schema configuration at startup
logger.info("[db] Configured POSTGRES_SCHEMA=%r", POSTGRES_SCHEMA)


def _set_search_path(conn: psycopg.Connection) -> None:
    if not POSTGRES_SCHEMA:
        logger.warning("[db] POSTGRES_SCHEMA is empty, using default search_path")
        return
    schemas = [POSTGRES_SCHEMA]
    if GRAPH_TASK_SCHEMA and GRAPH_TASK_SCHEMA != POSTGRES_SCHEMA:
        schemas.append(GRAPH_TASK_SCHEMA)
    with conn.cursor() as cur:
        names = sql.SQL(", ").join(map(sql.Identifier, schemas))
        cur.execute(sql.SQL("SET search_path TO {}, public").format(names))



@contextmanager
def bounded_graph_reads():
    token = _bounded_graph_reads.set(True)
    try:
        yield
    finally:
        _bounded_graph_reads.reset(token)


@contextmanager
def get_conn(**connection_options):
    if not POSTGRES_PASSWORD:
        raise RuntimeError("POSTGRES_PASSWORD environment variable is not set")
    if GRAPH_TASK_SCHEMA and _bounded_graph_reads.get():
        connection_options.setdefault("connect_timeout", 5)
        connection_options.setdefault("options", GRAPH_READ_OPTIONS)
    if application := learning_activity.database_application_name():
        connection_options.setdefault("application_name", application)
    with chat_stage("database_connect"):
        conn = psycopg.connect(DB_DSN, row_factory=cast(Any, dict_row), **connection_options)  # type: ignore[arg-type]
    try:
        _set_search_path(conn)
        if GRAPH_TASK_SCHEMA:
            conn.execute("SET brain.writer_contract='brain-graph-v1'")
        if GRAPH_TASK_SCHEMA and (owner := request_viewer.get()):
            conn.execute("SELECT set_config('brain.graph_viewer',%s,false)", (owner,))
            conn.execute("""SELECT graph_task_actor() WHERE NOT EXISTS(SELECT FROM graph_scopes s
                JOIN graph_nodes n USING(scope_id) WHERE s.owner_email=%s AND n.kind='principal')""",(owner,))
            conn.execute("SELECT set_config('brain.request_owner',%s,false)", (owner,))
            conn.execute("SET ROLE brain_personal")
        # Session configuration must survive a rollback of the first command.
        conn.commit()
        yield conn
    finally:
        conn.close()


def verify_graph_release(*, require_account_identity: bool = True) -> None:
    """Check admission before launching any service, including background writers."""
    if POSTGRES_SCHEMA != "brain":
        raise RuntimeError("Configure POSTGRES_SCHEMA=brain for this release")
    if GRAPH_TASK_SCHEMA != "brain_graph":
        raise RuntimeError("Configure BRAIN_GRAPH_SCHEMA=brain_graph for this release")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT EXISTS(SELECT FROM brain_graph.graph_release_state
                          WHERE singleton AND contract='brain-graph-v1' AND admission='open') AS ready""")
            if not cur.fetchone()["ready"]:
                raise RuntimeError("Graph release is fenced")
            if require_account_identity:
                cur.execute("SELECT 1 FROM schema_migrations WHERE version='0117'")
                if not cur.fetchone():
                    raise RuntimeError("Run the offline account identity cutover before startup")



def personal_record_key(cur, relation: str, key: str) -> str:
    if not GRAPH_TASK_SCHEMA:
        return key
    cur.execute("SELECT graph_personal_record_key(%s,%s) AS key", (relation, key))
    return cur.fetchone()["key"]


def bind_graph_owner(cur, owner: str) -> None:
    cur.execute("SELECT set_config('brain.graph_viewer',%s,true), set_config('role','brain_personal',true)", (owner,))


def record_job_owner(relation: str, record: str) -> str | None:
    if not GRAPH_TASK_SCHEMA:
        return "system"
    key = {"contacts": "contact_id", "documents": "document_id", "events": "id"}[relation]
    with get_conn() as conn:
        row = conn.execute(
            sql.SQL("SELECT owner_email FROM {} WHERE {}=%s").format(sql.Identifier(relation), sql.Identifier(key)),
            (record,),
        ).fetchone()
    return row["owner_email"] if row else None


def resolve_contact_names(
    cur: Any,
    contact_ids: list[str] | set[str],
) -> dict[str, str]:
    """Batch-resolve contact IDs to display names using an existing cursor."""
    if not contact_ids:
        return {}
    cur.execute(
        "SELECT contact_id, display_name FROM contacts WHERE contact_id = ANY(%s)",
        (list(contact_ids),),
    )
    return {row["contact_id"]: row["display_name"] for row in cur.fetchall()}


def enrich_people(
    raw_people: list[str] | None,
    contact_names: dict[str, str],
) -> list[dict[str, str]]:
    """Map raw contact ID list to [{contact_id, display_name}]."""
    if not raw_people:
        return []
    return [{"contact_id": cid, "display_name": contact_names.get(cid, cid)} for cid in raw_people]


def fetch_event_people(cur: Any, event_ids: list[str]) -> dict[str, list[str]]:
    """Fetch visible contact IDs for the requested events."""
    if not event_ids:
        return {}
    if graph_assoc.ENABLED:
        cur.execute(
            """SELECT requested.event_id,c.row_key->>0 AS contact_id
            FROM (SELECT DISTINCT unnest(%s::text[]) AS event_id) requested
            JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(requested.event_id)
            CROSS JOIN LATERAL (
                SELECT object_id FROM graph_readable_binary
                WHERE subject_id=o.node_id AND predicate='EVENT_CONTACT' OFFSET 0
            ) link
            JOIN graph_node_origins c ON c.node_id=link.object_id AND c.relation='contacts'""",
            (event_ids,),
        )
    else:
        cur.execute(
            f"SELECT event_id, contact_id FROM {graph_assoc.EVENT_CONTACTS} WHERE event_id = ANY(%s)",
            (event_ids,),
        )
    result: dict[str, list[str]] = {}
    for row in cur.fetchall():
        result.setdefault(row["event_id"], []).append(row["contact_id"])
    return result


def fetch_events(ids: list[str], *, include_raw: bool = False):
    if not ids:
        return []
    if graph_assoc.ENABLED:
        venue = """
            FROM events e
            LEFT JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(e.id)
            LEFT JOIN LATERAL (
                SELECT v.object_id FROM graph_readable_binary v
                WHERE v.subject_id=o.node_id AND v.predicate='AT_PLACE' OFFSET 0
            ) v ON true
            LEFT JOIN graph_node_origins place ON place.node_id=v.object_id AND place.relation='places'
            LEFT JOIN places p ON p.place_id=place.row_key->>0
        """
        place_id = "place.row_key->>0"
    else:
        venue = "FROM events e LEFT JOIN places p ON p.place_id=e.place_id"
        place_id = "e.place_id"
    raw_columns = f",e.raw,{place_id} AS source_place_id" if include_raw else ""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT e.id,
                   e.start_date,
                   e.end_date,
                   e.tags,
                   e.types,
                   e.title,
                   e.summary,
                   e.external_id,
                   e.is_cancelled,
                   p.place_id, p.name AS place_name, p.city, p.country, p.lat, p.lon{raw_columns}
            {venue}
            WHERE e.id = ANY(%s)
            """,
            (ids,),
        )
        rows: list[dict[str, Any]] = [dict(row) for row in cur.fetchall()]

        # Fetch people from junction table + resolve display names.
        people_map = fetch_event_people(cur, ids)
        all_people: set[str] = set()
        for cids in people_map.values():
            all_people.update(cids)
        contact_names = resolve_contact_names(cur, all_people)

        for r in rows:
            r["people"] = people_map.get(r["id"], [])
            r["_contact_names"] = contact_names

    index = {id_: i for i, id_ in enumerate(ids)}
    rows.sort(key=lambda r: index[r["id"]])
    return rows
