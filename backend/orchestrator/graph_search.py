"""Exact graph lookup and hybrid search over owner-visible task and project records."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from psycopg.errors import LockNotAvailable, QueryCanceled
from pydantic import BaseModel, ConfigDict, Field, model_validator

import conversation_search
import db
import embeddings
from graph_projects import bind, scoped_members
from observability.logger import get_runtime_logger
from todos import LEGACY_COMPLETED_STATUSES

MIN_SIMILARITY = 0.55
MAX_RANKED = 500
MAX_LINKED_PROJECTS = 40
SEARCH_STATEMENT_TIMEOUT_MS = 10_000
SEARCH_LOCK_TIMEOUT_MS = 2_000
logger = get_runtime_logger(__name__)
WORK_STATUSES = {
    "task": {"pending", "completed", "cancelled"},
    "project": {"planned", "ongoing", "done", "cancelled"},
}


class SearchUnavailable(RuntimeError):
    """The database could not complete an interactive graph search in time."""

    def __init__(self):
        super().__init__("Graph search is temporarily unavailable. Try again shortly.")


@contextmanager
def _search_snapshot(owner):
    try:
        with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute(
                "SELECT set_config('statement_timeout',%s,true), set_config('lock_timeout',%s,true)",
                (str(SEARCH_STATEMENT_TIMEOUT_MS), str(SEARCH_LOCK_TIMEOUT_MS)),
            )
            bind(cur, owner)
            yield cur
    except (LockNotAvailable, QueryCanceled) as exc:
        logger.warning("[graph_search] Interactive SQL interrupted (%s)", exc.sqlstate)
        raise SearchUnavailable() from None


class _DocumentQuery(BaseModel):
    kind: Literal["task", "project"]
    query: str
    status: str | None = None
    archived: bool | None = None


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal[
        "contact", "task", "project", "event", "document", "place", "thread", "conversation"
    ]
    query: str = Field(default="", max_length=400)
    predicate: str | None = Field(default=None, pattern=r"^[A-Z][A-Z_]{1,39}$")
    side: Literal["subject", "object"] = "subject"
    role: str | None = Field(default=None, pattern=r"^[a-z][a-z_]{0,39}$")
    connected_to: int | None = Field(default=None, ge=-(2**53 - 1), le=2**53 - 1)
    status: Literal["pending", "completed", "planned", "ongoing", "done", "cancelled"] | None = None
    archived: bool | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_criteria(self):
        if not self.predicate and not self.query:
            raise ValueError("Provide a relationship predicate or search text")
        if not self.predicate and (self.role is not None or self.connected_to is not None):
            raise ValueError("Role and connected node require a relationship predicate")
        if self.query and self.kind not in {"task", "project"}:
            raise ValueError("Hybrid text search in this tool applies to tasks and projects")
        if self.query and self.offset >= MAX_RANKED:
            raise ValueError("Refine the query to search beyond the ranking window")
        if self.archived is not None and self.kind != "project":
            raise ValueError("Archive status applies to projects")
        if self.status and self.status not in WORK_STATUSES.get(self.kind, set()):
            raise ValueError("Status does not match the result kind")
        return self


class RelationshipSearchRequest(SearchRequest):
    predicate: str = Field(pattern=r"^[A-Z][A-Z_]{1,39}$")
    time_start: datetime | None = None
    time_end: datetime | None = None

    @model_validator(mode="after")
    def check_dates(self):
        if (self.time_start or self.time_end) and self.kind not in WORK_STATUSES:
            raise ValueError("Relationship date filters apply to tasks and projects")
        return self


def work_date_scope(time_start, time_end):
    scope = {}
    for key, value in (("start", time_start), ("end", time_end)):
        if value is not None:
            timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
            scope.update({key: timestamp, f"{key}_day": timestamp.date()})
    return scope


def enabled():
    return db.GRAPH_TASK_SCHEMA == "brain_graph"


def index_model() -> str:
    settings = f"graph-search-v1|{embeddings.EMBEDDINGS_HOST}|{embeddings.EMBEDDINGS_MODEL}|{embeddings.EMBED_DIM}"
    return hashlib.sha256(settings.encode()).hexdigest()


def encode_embedding(vector):
    return "[" + ",".join(map(str, vector)) + "]"


def exact_matches(cur, request):
    cur.execute(
        "SELECT EXISTS(SELECT FROM graph_predicates WHERE predicate=%s) AS known",
        (request.predicate,),
    )
    if not cur.fetchone()["known"]:
        if request.predicate in {"MOTHER", "MOTHER_OF", "FATHER", "FATHER_OF", "CHILD_OF"}:
            raise ValueError(
                "Use the canonical PARENT_OF predicate. Return a parent with side=subject "
                "and role=mother or role=father, or return a child with side=object."
            )
        raise ValueError("Unknown relationship predicate")
    result_side, other_side = ("subject", "object") if request.side == "subject" else ("object", "subject")
    cur.execute(
        f"""
        WITH matched AS (
            SELECT e.*,
                e.{result_side}_id AS result_node,e.{other_side}_id AS other_node
            FROM graph_edges e
            WHERE e.predicate=%(predicate)s
              AND (%(role)s::text IS NULL OR e.{result_side}_role=%(role)s)
              AND (%(other)s::bigint IS NULL OR e.{other_side}_id=%(other)s)
        ), counted AS (
            SELECT m.*, count(*) OVER(PARTITION BY result_node) AS relationship_count
            FROM matched m JOIN graph_nodes n ON n.node_id=m.result_node WHERE n.kind=%(kind)s
        )
        SELECT DISTINCT ON (result_node) result_node,other_node,predicate,subject_role,object_role,
             basis_id,basis_version,relationship_count
        FROM counted
        ORDER BY result_node,basis_id,basis_version NULLS LAST,other_node,subject_role,object_role
    """,
        {
            "predicate": request.predicate,
            "role": request.role,
            "other": request.connected_to,
            "kind": request.kind,
        },
    )
    return {row["result_node"]: dict(row) for row in cur.fetchall()}


def _scope(request, allowed, thread, project_owner=None, memory_scope=None):
    return {
        "kind": request.kind,
        "contacts": None,
        "start": None,
        "end": None,
        "start_day": None,
        "end_day": None,
        **(memory_scope or {}),
        "allowed": allowed,
        "status": request.status,
        "archived": request.archived,
        "thread": thread,
        "project_owner": project_owner,
        "completed": ["completed", *LEGACY_COMPLETED_STATUSES],
    }


# Eligibility is common to both rankers and to result hydration. PostgreSQL may
# use the graph-backed membership and scope indexes before scoring candidates.
SCOPED_DOCUMENTS = """
    SELECT d.*, CASE WHEN d.kind='task' THEN task.status END AS task_status, p.status AS project_status,
           p.archived, p.goal, p.description AS project_description, p.user_email,
           t.due_date, coalesce(t.created_at,p.created_at) AS created_at,
           coalesce(t.due_date::timestamptz,t.created_at,p.created_at) AS record_date
    FROM graph_search_documents d
    LEFT JOIN todos t ON d.kind='task' AND t.todo_id=d.record_id
    LEFT JOIN intelligence_projects p ON d.kind='project' AND p.project_id=d.record_id
    CROSS JOIN LATERAL (SELECT CASE WHEN lower(t.status)='cancelled' THEN 'cancelled'
           WHEN lower(t.status)=ANY(%(completed)s) THEN 'completed' ELSE 'pending' END AS status) task
    WHERE d.kind=%(kind)s
      AND (%(allowed)s::bigint[] IS NULL OR d.node_id=ANY(%(allowed)s))
      AND (%(status)s::text IS NULL OR CASE WHEN d.kind='task' THEN task.status ELSE p.status END=%(status)s)
      AND (%(project_owner)s::text IS NULL OR p.user_email=%(project_owner)s)
      AND (d.kind='task' OR %(archived)s::boolean IS NULL OR p.archived=%(archived)s)
      AND (%(thread)s::text IS NULL OR EXISTS(
        SELECT FROM graph_project_memberships m
        JOIN conversation_threads chat ON chat.id=m.record_id AND chat.user_email=%(project_owner)s
        WHERE m.kind='thread' AND m.record_id=%(thread)s AND m.project_id=d.record_id))
      AND (%(start)s::timestamptz IS NULL OR CASE WHEN t.due_date IS NOT NULL
           THEN t.due_date >= %(start_day)s ELSE coalesce(t.created_at,p.created_at) >= %(start)s::timestamptz END)
      AND (%(end)s::timestamptz IS NULL OR CASE WHEN t.due_date IS NOT NULL
           THEN t.due_date <= %(end_day)s ELSE coalesce(t.created_at,p.created_at) <= %(end)s::timestamptz END)
      AND (%(contacts)s::text[] IS NULL OR EXISTS (
        SELECT FROM graph_readable_binary e
        JOIN graph_node_origins contact ON contact.relation='contacts'
          AND contact.row_key->>0=ANY(%(contacts)s)
        WHERE (d.kind='task' AND e.subject_id=d.node_id
          AND e.object_id=contact.node_id AND e.predicate IN ('TASK_CONTACT','ASSIGNED_TO'))
           OR (d.kind='project' AND e.object_id=d.node_id
          AND e.subject_id=contact.node_id AND e.predicate='WORKS_ON')
      ))
"""
ELIGIBLE = SCOPED_DOCUMENTS + " AND graph_can_read_nodes(ARRAY[d.node_id])"


def ranked_documents(
    cur, request, vector, *, allowed=None, thread=None, project_owner=None, memory_scope=None
):
    """Use BM25 (k1=1.2, b=0.75) and vector rank, with reciprocal rank fusion."""
    cur.execute(
        f"""
        WITH possible AS (
            SELECT FROM graph_search_documents d WHERE d.kind=%(kind)s AND
                (d.lexemes && tsvector_to_array(graph_search_tokens(%(query)s))
                 OR (d.kind='project' AND strpos(lower(d.title),lower(%(query)s))>0))
            LIMIT 1
        ), scoped AS MATERIALIZED (
            SELECT d.node_id,d.token_count,d.record_id,d.title,d.task_status,d.project_status,d.archived,
                   d.due_date,d.created_at,d.record_date,left(d.goal,500) AS goal,
                   left(d.project_description,300) AS description
            FROM ({SCOPED_DOCUMENTS}) d
            JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
            WHERE s.owner_email=graph_session_owner() AND (%(embedding)s::text IS NOT NULL OR EXISTS (SELECT FROM possible))
        ), eligible AS MATERIALIZED (
            SELECT s.* FROM scoped s JOIN graph_readable_roots(ARRAY(SELECT node_id FROM scoped)) v USING(node_id)
        ),
        query_terms AS MATERIALIZED (
            SELECT q.lexeme FROM unnest(graph_search_tokens(%(query)s)) q
        ), corpus AS (
            SELECT count(*) AS total,greatest(avg(token_count),1.0) AS average FROM eligible
        ), term_hits AS MATERIALIZED (
            SELECT d.node_id,q.lexeme,cardinality(q.positions) AS frequency,d.token_count
            FROM graph_search_documents d JOIN eligible e USING(node_id)
            CROSS JOIN LATERAL unnest(d.terms) q JOIN query_terms w USING(lexeme)
            WHERE d.lexemes && ARRAY(SELECT lexeme FROM query_terms)
        ), frequencies AS (
            SELECT lexeme,count(*) AS df FROM term_hits GROUP BY lexeme
        ), lexical AS (
            SELECT h.node_id,sum(
                ln(1.0+(c.total-f.df+0.5)/(f.df+0.5)) *
                (h.frequency*2.2)/(h.frequency+1.2*(0.25+0.75*h.token_count/c.average))
            ) AS bm25
            FROM term_hits h JOIN frequencies f USING(lexeme) CROSS JOIN corpus c
            GROUP BY h.node_id
        ), vector_scores AS MATERIALIZED (
            SELECT d.node_id,1-(d.embedding <=> %(embedding)s::vector) AS similarity
            FROM eligible e JOIN graph_search_documents d USING(node_id) WHERE %(embedding)s::text IS NOT NULL AND indexed_model=%(model)s
              AND embedding IS NOT NULL
        ), lexical_rank AS (
            SELECT *,row_number() OVER(ORDER BY bm25 DESC,node_id) AS rank FROM lexical
        ), vector_rank AS (
            SELECT *,row_number() OVER(ORDER BY similarity DESC,node_id) AS rank
            FROM vector_scores WHERE similarity >= %(threshold)s
        ), scores AS (
            SELECT coalesce(l.node_id,v.node_id) AS node_id,l.bm25,v.similarity,
               (coalesce(1.0/(60+l.rank),0)+coalesce(1.0/(60+v.rank),0))::double precision AS score
            FROM lexical_rank l FULL JOIN vector_rank v USING(node_id)
        ), hits AS (
            SELECT node_id,bm25,similarity,score,false AS title_only FROM scores
            UNION ALL
            SELECT d.node_id,NULL,NULL,1.0/61.0,true FROM eligible d
            WHERE %(kind)s='project' AND (lower(d.title)=lower(%(query)s) OR
                 strpos(lower(d.title),lower(%(query)s))>0)
            AND NOT EXISTS(SELECT FROM scores s WHERE s.node_id=d.node_id)
        ), page AS MATERIALIZED (
            SELECT d.*,s.bm25,s.similarity,s.score,s.title_only,
                   (%(kind)s='project' AND lower(d.title)=lower(%(query)s)) AS exact_title
            FROM hits s JOIN eligible d USING(node_id)
            ORDER BY exact_title DESC,s.score DESC,d.node_id LIMIT %(cap)s
        )
        SELECT d.node_id,d.record_id,left(d.title,500) AS title,left(native.body,500) AS snippet,
            d.task_status,d.project_status,d.archived,d.due_date,d.created_at,d.record_date,d.goal,
            d.exact_title,d.description,d.bm25::double precision,d.similarity,d.score::double precision,d.title_only
        FROM page d JOIN graph_search_documents native USING(node_id)
        ORDER BY d.exact_title DESC,d.score DESC,d.node_id
    """,
        {
            **_scope(request, allowed, thread, project_owner, memory_scope),
            "query": request.query,
            "embedding": vector,
            "model": index_model(),
            "threshold": MIN_SIMILARITY,
            "cap": MAX_RANKED + 1,
        },
    )
    return [dict(row) for row in cur.fetchall()]


def _expand_projects(cur, request, vector, allowed, direct_rows, projects=None, memory_scope=None):
    """Follow accepted project memberships from strong topic matches."""
    if projects is None:
        projects = ranked_documents(
            cur, _DocumentQuery(kind="project", query=request.query), vector
        )
    by_project = {row["record_id"]: row for row in projects[:MAX_LINKED_PROJECTS]}
    if not by_project:
        return False
    members = scoped_members("unnest(%(projects)s::text[])")
    cur.execute(
        f"""
        WITH members AS MATERIALIZED (
            SELECT * FROM ({members}) membership WHERE kind='task'
        ), linked AS (
            SELECT DISTINCT ON(d.node_id) d.node_id,d.record_id,left(d.title,500) AS title,
                left(d.body,500) AS snippet,d.task_status,d.due_date,d.created_at,d.record_date,
                m.project_id,m.membership_id AS basis_id,m.membership_version AS basis_version,
                array_position(%(projects)s::text[],m.project_id) AS project_rank
            FROM members m CROSS JOIN LATERAL (
                SELECT * FROM ({ELIGIBLE}) eligible WHERE eligible.node_id=m.record_node_id OFFSET 0
            ) d
            ORDER BY d.node_id,project_rank,m.membership_id
        )
        SELECT * FROM linked ORDER BY project_rank,node_id LIMIT %(cap)s
    """,
        {
            **_scope(request, allowed, None, memory_scope=memory_scope),
            "projects": list(by_project),
            "cap": MAX_RANKED + 1,
        },
    )

    linked_rows = cur.fetchall()

    for row in linked_rows[:MAX_RANKED]:
        project = by_project[row["project_id"]]
        before = direct_rows.get(row["node_id"])
        linked_score = project["score"] * 0.35
        explanation = {
            "project_id": row["project_id"],
            "title": project["title"],
            "predicate": "IN_PROJECT",
            "basis_id": row["basis_id"],
            "basis_version": row["basis_version"],
        }
        if before is None:
            direct_rows[row["node_id"]] = {
                **row,
                "score": linked_score,
                "matches": ["linked_project"],
                "linked_projects": [explanation],
            }
        else:
            if "linked_project" not in before["matches"]:
                before["matches"].append("linked_project")
            before.setdefault("linked_projects", []).append(explanation)
    return len(projects) > MAX_LINKED_PROJECTS or len(linked_rows) > MAX_RANKED


def _exact_rows(cur, request, relationships, date_scope):
    if request.kind == "place":
        cur.execute(
            """
           SELECT o.node_id,p.place_id AS record_id,p.name AS title
           FROM graph_node_origins o JOIN places p ON o.row_key=jsonb_build_array(p.place_id)
           WHERE o.relation='places' AND o.node_id=ANY(%s) AND graph_can_read_nodes(ARRAY[o.node_id])
           ORDER BY o.node_id LIMIT %s OFFSET %s
        """,
            (list(relationships), request.limit + 1, request.offset),
        )
    elif request.kind not in {"task", "project"}:
        cur.execute(
            """
           SELECT node_id,record_id,title FROM graph_project_records WHERE kind=%s AND node_id=ANY(%s)
           ORDER BY node_id LIMIT %s OFFSET %s
        """,
            (request.kind, list(relationships), request.limit + 1, request.offset),
        )
    else:
        cur.execute(
            f"""SELECT node_id,record_id,left(title,500) AS title,left(body,500) AS snippet,task_status,project_status,
                archived,due_date FROM ({ELIGIBLE}) filtered
                ORDER BY node_id LIMIT %(page)s OFFSET %(offset)s""",
            {
                **_scope(request, list(relationships), None, memory_scope=date_scope),
                "page": request.limit + 1,
                "offset": request.offset,
            },
        )
    return [
        {**row, "matches": ["relationship"], "relationship": relationships[row["node_id"]]}
        for row in cur.fetchall()
    ]


def _hybrid_rows(
    cur,
    request,
    encoded_vector,
    *,
    allowed=None,
    thread=None,
    project_owner=None,
    projects=None,
    memory_scope=None,
):
    if (
        request.kind == "project"
        and allowed is None
        and projects is not None
        and memory_scope is None
        and request.status is None
        and request.archived is None
    ):
        ranked = projects
    else:
        ranked = ranked_documents(
            cur,
            request,
            encoded_vector,
            allowed=allowed,
            thread=thread,
            project_owner=project_owner,
            memory_scope=memory_scope,
        )
    results = {}
    for hit in ranked[:MAX_RANKED]:
        row = dict(hit)
        row["matches"] = [
            label
            for key, label in (("bm25", "keywords"), ("similarity", "embedding"))
            if row[key] is not None
        ]
        if row.pop("title_only"):
            row["matches"].append("title")
        results[row["node_id"]] = row
    links_truncated = request.kind == "task" and _expand_projects(
        cur, request, encoded_vector, allowed, results, projects, memory_scope
    )
    truncated = len(ranked) > MAX_RANKED or len(results) > MAX_RANKED or links_truncated
    page = sorted(
        results.values(),
        key=lambda row: (not row.get("exact_title", False), -row["score"], row["node_id"]),
    )[:MAX_RANKED]
    return page, truncated


def search(owner: str, request: SearchRequest, *, owned_projects_only=False):
    if not owner:
        raise ValueError("An authenticated owner is required")
    date_scope = (
        work_date_scope(request.time_start, request.time_end)
        if isinstance(request, RelationshipSearchRequest)
        else None
    )
    vector = conversation_search.query_embedding(request.query) if request.query else None
    encoded_vector = encode_embedding(vector) if vector is not None else None
    with _search_snapshot(owner) as cur:
        relationships = exact_matches(cur, request) if request.predicate else None
        if not request.query:
            rows = _exact_rows(cur, request, relationships, date_scope)
            return {
                "results": rows[: request.limit],
                "has_more": len(rows) > request.limit,
                "mode": "exact",
            }

        allowed = list(relationships) if relationships is not None else None
        page, truncated = _hybrid_rows(
            cur,
            request,
            encoded_vector,
            allowed=allowed,
            project_owner=owner if owned_projects_only else None,
            memory_scope=date_scope,
        )
        if relationships is not None:
            for row in page:
                row["relationship"] = relationships[row["node_id"]]
                row["matches"].append("relationship")
        end = request.offset + request.limit
        return {
            "results": page[request.offset : end],
            "has_more": end < len(page),
            "truncated": truncated,
            "mode": "combined" if relationships is not None else "hybrid",
            "vector_available": encoded_vector is not None,
        }


def memory_topics(
    owner,
    query,
    kinds,
    *,
    contact_ids,
    date_scope,
    status=None,
    archived=None,
    thread=None,
    project_listing=None,
):
    """Return one ranked lane per requested kind in one viewer-bound snapshot."""
    if not owner:
        raise ValueError("An authenticated owner is required")
    vector = conversation_search.query_embedding(query) if query else None
    encoded = encode_embedding(vector) if vector is not None else None
    lanes = []
    bounded = []
    with _search_snapshot(owner) as cur:
        scope = (
            {**date_scope, "contacts": contact_ids or None} if date_scope or contact_ids else None
        )
        # Task expansion needs project topic hits even for a task-only request.
        projects = (
            ranked_documents(cur, _DocumentQuery(kind="project", query=query), encoded)
            if "task" in kinds
            else None
        )
        for kind in ("task", "project"):
            if kind not in kinds:
                continue
            request = _DocumentQuery(kind=kind, query=query, status=status, archived=archived)
            if project_listing is not None:
                limit, offset, sort_order = project_listing
                cur.execute(
                    f"""SELECT node_id,record_id,left(title,500) AS title,left(body,500) AS snippet,
                               left(goal,500) AS goal,project_status,archived,created_at,record_date
                        FROM ({ELIGIBLE}) filtered
                        ORDER BY archived,CASE WHEN %(oldest)s THEN created_at END ASC,
                                 created_at DESC,record_id
                        LIMIT %(limit)s OFFSET %(offset)s""",
                    {
                        **_scope(request, None, thread, owner, scope),
                        "oldest": sort_order == "oldest",
                        "limit": limit + 1,
                        "offset": offset,
                    },
                )
                rows, truncated = cur.fetchall(), False
            else:
                rows, truncated = _hybrid_rows(
                    cur,
                    request,
                    encoded,
                    projects=projects,
                    memory_scope=scope,
                    thread=thread,
                    project_owner=owner if thread else None,
                )
            if truncated:
                bounded.append(kind)
            lane = []
            for row in rows:
                hit = {
                    "kind": kind,
                    "id": row["record_id"],
                    "node_id": row["node_id"],
                    "title": row["title"],
                    "snippet": row["snippet"] or row["title"],
                    "score": row.get("score"),
                    "matches": row.get("matches", []),
                    "created_at": row["created_at"].isoformat(),
                    "record_date": row["record_date"].isoformat(),
                }
                if kind == "task":
                    hit.update(
                        todo_id=row["record_id"],
                        status=row["task_status"],
                        due_date=row["due_date"].isoformat() if row["due_date"] else None,
                        linked_projects=row.get("linked_projects", []),
                    )
                else:
                    hit.update(
                        project_id=row["record_id"],
                        status=row["project_status"],
                        archived=row["archived"],
                        goal=row["goal"],
                    )
                lane.append(hit)
            lanes.append(lane)
    return lanes, bounded
