"""Refresh graph search vectors with revision-checked, restart-safe leases."""

from __future__ import annotations

import math
import threading
from uuid import uuid4

import db
import embeddings
from graph_search import encode_embedding, index_model
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def process_due_once():
    token = uuid4()
    model = index_model()
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            WITH candidate AS (
                SELECT d.node_id,n.access_generation
                FROM graph_search_documents d JOIN graph_nodes n USING(node_id)
                WHERE d.indexed_model IS DISTINCT FROM %s AND d.next_attempt_at<=now()
                  AND (d.lease_until IS NULL OR d.lease_until<=now()) AND n.current_eligible
                  AND n.retired_at IS NULL AND n.erased_at IS NULL
                  AND EXISTS(SELECT FROM graph_read_grants g WHERE g.node_id=n.node_id)
                ORDER BY d.next_attempt_at,d.node_id LIMIT 1 FOR UPDATE OF d SKIP LOCKED
            )
            UPDATE graph_search_documents d SET lease_token=%s,lease_until=clock_timestamp()+interval '60 seconds'
            FROM candidate c WHERE d.node_id=c.node_id
            RETURNING d.node_id,d.title,d.body,d.revision,c.access_generation
        """,
            (model, token),
        )
        row = cur.fetchone()
        conn.commit()
    if row is None:
        return False

    try:
        vector = embeddings.embed_text(
            " ".join((row["title"], row["body"])), log_response_body=False, request_timeout=(2, 20)
        )
        if len(vector) != 768 or not all(math.isfinite(x) for x in vector) or not any(vector):
            raise ValueError("Invalid graph search embedding")
        encoded = encode_embedding(vector)
    except Exception:
        logger.warning("[graph_search] embedding failed; retry scheduled")
        encoded = None

    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT access_generation FROM graph_nodes
            WHERE node_id=%s AND current_eligible AND retired_at IS NULL AND erased_at IS NULL
            FOR SHARE
        """,
            (row["node_id"],),
        )
        state = cur.fetchone()
        current = state is not None and state["access_generation"] == row["access_generation"]
        if not current:
            encoded = None
        cur.execute(
            """
            UPDATE graph_search_documents
            SET embedding=%(vector)s::vector,indexed_model=%(model)s,lease_token=NULL,lease_until=NULL,
                attempts=CASE WHEN %(failed)s THEN attempts+1 ELSE 0 END,
                next_attempt_at=CASE WHEN %(failed)s THEN
                   clock_timestamp()+make_interval(secs=>least(300,5*power(2,least(attempts,6))))
                   ELSE '-infinity' END
            WHERE node_id=%(id)s AND revision=%(revision)s AND lease_token=%(token)s
              AND lease_until>clock_timestamp()
        """,
            {
                "vector": encoded,
                "model": model if encoded else None,
                "failed": current and encoded is None,
                "id": row["node_id"],
                "revision": row["revision"],
                "token": token,
            },
        )
        conn.commit()
    return True


def get_worker_status():
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT kind,count(*) AS total,
                   count(*) FILTER(WHERE indexed_model IS DISTINCT FROM %s) AS pending
            FROM graph_search_documents GROUP BY kind ORDER BY kind
        """,
            (index_model(),),
        )
        groups = [dict(row) for row in cur.fetchall()]
    return {
        "job_type": "graph_search_index",
        "worker_alive": bool(_THREAD and _THREAD.is_alive()),
        "entities": groups,
    }


def _loop():
    while not _STOP.is_set():
        try:
            if process_due_once():
                continue
        except Exception:
            logger.warning("[graph_search] index update failed; retry scheduled")
        _STOP.wait(2)


def start_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="graph-search-index", daemon=True)
    _THREAD.start()


def stop_worker(timeout=5.0):
    _STOP.set()
    if _THREAD:
        _THREAD.join(timeout=timeout)
