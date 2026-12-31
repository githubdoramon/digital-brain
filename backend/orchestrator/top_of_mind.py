"""Build an on-demand working snapshot from records and accepted extraction outputs."""

from datetime import timedelta
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg import OperationalError
from psycopg.errors import LockNotAvailable, QueryCanceled

import db
import graph_associations as graph_assoc
import graph_contacts
import graph_knowledge
import graph_projects
import graph_saved_waits
import graph_task_link_reads as task_links
import intelligence
import learning_progress
from db import get_conn
from observability.logger import get_runtime_logger
from todos import LEGACY_COMPLETED_STATUSES, TODO_STATUS_COMPLETED

logger = get_runtime_logger(__name__)
SNAPSHOT_TIMEOUT_SECONDS = 20


class SnapshotUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Top of Mind couldn’t finish loading. Please try again.")

WINDOW_DAYS = 15
RECENT_EVIDENCE_DAYS = 30
PER_KIND = 60

# Each reader returns a canonical id, title and state. Optional parents are explicit
# record links. Dates used for ranking are civil dates in the caller's timezone.
PROJECTS = f"""
    SELECT project_id AS id, title, status AS state, coalesce(nullif(goal,''),description) AS detail, version AS revision,
        created_at AS recorded_at, {graph_projects.CREATION_EVIDENCE} AS evidence
    FROM intelligence_projects p WHERE user_email=%(owner)s AND NOT archived
      AND status IN ('ongoing','planned')
      AND (status='ongoing' OR EXISTS (
        SELECT 1 FROM todos t JOIN {graph_projects.MEMBERS} pm ON pm.kind='task' AND pm.record_id=t.todo_id WHERE pm.project_id=p.project_id
        AND lower(trim(coalesce(t.status,''))) <> ALL(%(closed)s)) OR EXISTS (
          SELECT 1 FROM {graph_projects.LINKS} l JOIN events e ON e.id=l.event_id
          WHERE l.project_id=p.project_id AND NOT e.is_cancelled AND e.start_date>=NOW()))
    ORDER BY (status='ongoing') DESC, created_at DESC, project_id
"""

TASK_ORDER = """
    CASE WHEN t.due_date BETWEEN %(today)s AND %(through)s THEN 0
         WHEN t.due_date < %(today)s THEN 1 ELSE 2 END,
    abs(t.due_date-%(today)s::date) NULLS LAST, t.updated_at DESC, t.todo_id
"""

TASK_CANDIDATES = f"""
    WITH candidates AS MATERIALIZED (
        SELECT t.todo_id,s.node_id FROM todos t
        JOIN LATERAL (
            SELECT o.node_id,scope.owner_email FROM graph_node_origins o
            JOIN graph_nodes n USING(node_id) JOIN graph_scopes scope USING(scope_id)
            WHERE o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
              AND graph_can_read_nodes(ARRAY[o.node_id]) OFFSET 0
        ) s ON true
        WHERE (s.owner_email IS NULL OR s.owner_email=%(owner)s)
          AND lower(trim(coalesce(t.status,''))) <> ALL(%(closed)s)
        ORDER BY {TASK_ORDER}
        LIMIT %(limit)s
    )
"""

TASK_SOURCE = (
    """candidates cnd CROSS JOIN LATERAL (
        SELECT native.todo_id,native.description,native.due_date,native.updated_at,
            CASE n.kind WHEN 'principal' THEN 'user' ELSE n.kind END AS assignee_kind,
            origin.row_key->>0 AS assignee_ref
        FROM todos native
        LEFT JOIN LATERAL (SELECT object_id FROM graph_readable_binary
            WHERE subject_id=cnd.node_id AND predicate='ASSIGNED_TO' OFFSET 0) assignment ON true
        LEFT JOIN graph_nodes n ON n.node_id=assignment.object_id
        LEFT JOIN graph_node_origins origin ON origin.node_id=n.node_id AND origin.relation=CASE n.kind
            WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities' END
        WHERE native.todo_id=cnd.todo_id OFFSET 0
    ) t"""
    if db.GRAPH_TASK_SCHEMA
    else f"{graph_projects.TASKS} t JOIN {graph_projects.RECORDS} r ON r.kind='task' AND r.record_id=t.todo_id"
)
TASK_FILTER = "" if db.GRAPH_TASK_SCHEMA else """
    WHERE (r.owner_email IS NULL OR r.owner_email=%(owner)s)
      AND lower(trim(coalesce(t.status,''))) <> ALL(%(closed)s)
"""

def _graph_targets(node, predicate, relation):
    return f"""
        SELECT o.row_key->>0 AS record_id
        FROM graph_readable_binary e JOIN graph_node_origins o ON o.node_id=e.object_id
        WHERE e.subject_id={node} AND e.predicate='{predicate}' AND o.relation='{relation}'
    """


if db.GRAPH_TASK_SCHEMA:
    TASK_PROJECTS = f"""
        SELECT p.project_id FROM ({_graph_targets('cnd.node_id', 'IN_PROJECT', 'intelligence_projects')}) link
        JOIN intelligence_projects p ON p.project_id=link.record_id
        WHERE p.user_email=%(owner)s ORDER BY p.project_id
    """
    TASK_EVENTS = _graph_targets("cnd.node_id", "TASK_EVENT", "events") + " ORDER BY record_id"
    TASK_PROOF = """
        SELECT coalesce((SELECT jsonb_agg(c.passage ORDER BY c.ordinal) FROM graph_record_citations c
            WHERE c.record_id=action.action_id AND c.path='evidence.source_id'),'[]'::jsonb) AS evidence
        FROM (
            SELECT a.action_id FROM graph_structure e JOIN graph_task_actions a ON a.action_id=e.basis_id
            JOIN graph_nodes n ON n.node_id=a.action_id JOIN graph_scopes s USING(scope_id)
            WHERE e.object_id=cnd.node_id AND e.predicate='ACTION_ON' AND s.owner_email=%(owner)s
              AND graph_can_read_nodes(ARRAY[a.action_id])
            ORDER BY a.recorded_at DESC LIMIT 1
        ) action
    """
else:
    TASK_PROJECTS = f"""
        SELECT pm.project_id FROM {graph_projects.MEMBERS} pm JOIN intelligence_projects proj USING(project_id)
        WHERE pm.kind='task' AND pm.record_id=t.todo_id AND proj.user_email=%(owner)s ORDER BY pm.project_id
    """
    TASK_EVENTS = f"SELECT event_id FROM {task_links.EVENTS} WHERE todo_id=t.todo_id ORDER BY event_id"
    TASK_PROOF = f"""SELECT evidence FROM {graph_projects.TASK_EVIDENCE}
        WHERE todo_id=t.todo_id AND user_email=%(owner)s ORDER BY recorded_at DESC LIMIT 1"""

TASKS = (TASK_CANDIDATES if db.GRAPH_TASK_SCHEMA else "") + f"""
    SELECT t.todo_id AS id, t.description AS title, t.due_date AS day,
        CASE coalesce(t.assignee_kind,'unknown') WHEN 'user' THEN 'Your commitment'
          WHEN 'unknown' THEN 'Open task' ELSE 'Waiting for someone' END AS state,
        coalesce(c.display_name,i.display_name) AS detail, t.updated_at AS recorded_at,
        CASE WHEN c.contact_id IS NOT NULL THEN 'contact:'||c.contact_id
             WHEN i.identity_id IS NOT NULL THEN 'identity:'||i.identity_id
             WHEN t.assignee_kind='user' THEN 'self' END AS assignee,
        ARRAY({TASK_PROJECTS}) AS project_ids, ARRAY({TASK_EVENTS}) AS event_ids,
        coalesce(proof.evidence,'[]') AS evidence
    FROM {TASK_SOURCE}
    LEFT JOIN contacts c ON t.assignee_kind='contact' AND c.contact_id=t.assignee_ref
    LEFT JOIN (messaging_identities i JOIN messaging_accounts a USING(account_id))
      ON t.assignee_kind='identity' AND i.identity_id=t.assignee_ref AND a.user_email=%(owner)s
    LEFT JOIN LATERAL ({TASK_PROOF}) proof ON TRUE
    {TASK_FILTER}
    ORDER BY {TASK_ORDER}
"""

EVENT_CANDIDATES = """
    SELECT e.id,e.title,e.start_date,e.summary,
        coalesce((e.raw->>'calendarStartDay')::date,(e.start_date AT TIME ZONE %(zone)s)::date) AS day
    FROM events e WHERE NOT e.is_cancelled AND
        CASE WHEN e.raw->>'calendarStartDay' IS NOT NULL THEN
          (e.raw->>'calendarStartDay')::date <= %(through)s AND
          ((e.raw->>'calendarStartDay')::date >= %(today)s OR (e.raw->>'calendarEndDay')::date > %(today)s)
        ELSE e.start_date < (%(through)s::date + 1)::timestamp AT TIME ZONE %(zone)s
          AND (e.start_date >= NOW() OR e.end_date > NOW()) END
    ORDER BY day,e.start_date,e.id
    LIMIT %(limit)s
"""

if db.GRAPH_TASK_SCHEMA:
    EVENT_ORIGIN = """
        LEFT JOIN graph_node_origins origin ON origin.relation='events' AND origin.row_key=jsonb_build_array(e.id)
    """
    EVENT_CONTACTS = f"""
        SELECT 'contact:'||l.record_id FROM ({_graph_targets('origin.node_id', 'EVENT_CONTACT', 'contacts')}) l
        ORDER BY l.record_id
    """
    EVENT_PROJECTS = f"""
        SELECT p.project_id FROM ({_graph_targets('origin.node_id', 'IN_PROJECT', 'intelligence_projects')}) l
        JOIN intelligence_projects p ON p.project_id=l.record_id
        WHERE p.user_email=%(owner)s AND NOT p.archived AND p.status IN ('ongoing','planned') ORDER BY p.project_id
    """
else:
    EVENT_ORIGIN = ""
    EVENT_CONTACTS = f"SELECT 'contact:'||contact_id FROM {graph_assoc.EVENT_CONTACTS} WHERE event_id=e.id ORDER BY contact_id"
    EVENT_PROJECTS = f"""
        SELECT l.project_id FROM {graph_projects.LINKS} l JOIN intelligence_projects p USING(project_id)
        WHERE l.event_id=e.id AND p.user_email=%(owner)s AND NOT p.archived
          AND p.status IN ('ongoing','planned') ORDER BY l.project_id
    """

EVENTS = f"""
    WITH candidates AS MATERIALIZED ({EVENT_CANDIDATES})
    SELECT e.id,coalesce(nullif(e.title,''),'Calendar event') AS title,'On your calendar' AS state,
        e.day,e.start_date AS recorded_at,nullif(left(e.summary,480),'') AS detail,
        ARRAY({EVENT_CONTACTS}) AS refs, ARRAY({EVENT_PROJECTS}) AS project_ids
    FROM candidates e {EVENT_ORIGIN}
    ORDER BY e.day,e.start_date,e.id
"""

BIRTHDAYS = f"""
    WITH close_contacts AS (
      SELECT DISTINCT CASE WHEN r.from_contact_id=me.contact_id THEN r.to_contact_id ELSE r.from_contact_id END AS id
      FROM contacts me JOIN {graph_contacts.RELATIONSHIPS} r ON me.contact_id IN (r.from_contact_id,r.to_contact_id)
      WHERE EXISTS (SELECT 1 FROM unnest(me.emails) email WHERE lower(email)=lower(%(owner)s))
        AND lower(r.relationship_type) = ANY(%(relationships)s)
    )
    SELECT c.contact_id AS id, c.display_name || '’s birthday' AS title,
        'Birthday of someone close' AS state, days.day
    FROM close_contacts cc JOIN contacts c ON c.contact_id=cc.id
    JOIN (SELECT %(today)s::date + n AS day FROM generate_series(0,%(window)s) n) days
      ON coalesce(extract(month FROM c.birthday), c.birthday_month)=extract(month FROM days.day)
      AND coalesce(extract(day FROM c.birthday), c.birthday_day)=extract(day FROM days.day)
    ORDER BY days.day, c.contact_id
"""

# Only original supporting citations establish freshness. Review quotes may add
# context, and re-running extraction does not advance the underlying situation.
PROPOSALS = f"""
    SELECT proposal_id AS id, payload->>'statement' AS title,
        CASE payload->>'work_basis' WHEN 'tracked_dependency' THEN 'Possible dependency'
          WHEN 'event' THEN 'Possible attendance' ELSE 'Possible commitment' END AS state,
        reason AS detail, created_at AS recorded_at,
        (SELECT project_id FROM intelligence_projects p
          WHERE p.project_id=payload->>'project_id' AND p.user_email=%(owner)s) AS project_id,
        evidence AS primary_evidence, evidence || coalesce(payload->'review_evidence','[]') AS evidence,
        dates.day, dates.day >= %(today)s AS current_anchor,
        false AS standing, NULL::timestamptz AS confirmed_at, 0 AS importance
    FROM {graph_projects.PROPOSALS} suggestion
    CROSS JOIN LATERAL (SELECT CASE WHEN kind='event' THEN payload->>'event_date'
        ELSE payload->>'due_date' END AS target) timing
    CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(timing.target,'date')
        THEN timing.target::date END AS day) dates
    WHERE user_email=%(owner)s AND status='pending'
        AND kind IN ('task','event') AND work_reviewed_at IS NOT NULL
        AND payload->>'work_basis' IN ('tracked_dependency','owner_task','event')
        AND {graph_projects.show_work("suggestion")}
        AND (kind<>'event' OR dates.day IS NULL OR dates.day >= %(today)s)
        AND NOT EXISTS (SELECT 1 FROM intelligence_projects p
            WHERE p.project_id=payload->>'project_id' AND p.user_email=%(owner)s
            AND (p.archived OR p.status IN ('done','cancelled')))
"""

def _knowledge_query(graph=False):
    title = "coalesce(wait.title,k.statement)" if graph else "k.statement"
    # The visible claim already authorizes every participant in its current version.
    subject_rows = "graph_claim_subject_rows" if graph else graph_knowledge.SUBJECTS
    joins = (
        """LEFT JOIN graph_saved_waits binding USING(knowledge_id)
        LEFT JOIN graph_open_saved_waits wait USING(knowledge_id)"""
        if graph
        else ""
    )
    visible = "AND (binding.knowledge_id IS NULL OR wait.knowledge_id IS NOT NULL)" if graph else ""
    items = "graph_claim_rows" if graph else graph_knowledge.ITEMS
    bases = ",k.assertion_id,k.graph_version" if graph else ""
    matching = f"""
    SELECT k.knowledge_id AS id, {title} AS title, CASE
        WHEN k.predicate ~ '(^|[_.-])open_question([_.-]|$)' THEN 'open question'
        WHEN k.predicate ~ '(^|[_.-])waiting_for([_.-]|$)' THEN 'waiting for a reply'
        ELSE k.category END AS state, k.inferred,
        k.manual, k.revision, k.updated_at AS recorded_at, k.evidence, k.evidence AS primary_evidence,
        subjects.refs, subjects.projects AS project_ids, subjects.events AS event_ids,
        CASE WHEN k.manual THEN k.updated_at END AS confirmed_at, k.importance,
        (cardinality(subjects.events)>0 OR k.valid_until>NOW() OR k.valid_from >= %(recent_since)s) AS current_anchor,
        (k.predicate !~ '(^|[_.-])(open_question|waiting_for)([_.-]|$)' AND
         (k.category IN ('constraint','preference','compatibility') OR
          k.predicate ~ '(^|[_.-])(interest|uses|dependency)([_.-]|$)')) AS standing{bases}
    FROM {items} k {joins}
    CROSS JOIN LATERAL (SELECT array_agg(s.subject_ref ORDER BY s.subject_ref) AS refs,
          array_agg(p.project_id ORDER BY p.project_id) FILTER (WHERE NOT p.archived AND p.status IN ('ongoing','planned')) AS projects,
          array_agg(e.id ORDER BY e.id) FILTER (WHERE e.id=ANY(%(event_ids)s)) AS events,
          bool_or(p.archived OR p.status IN ('done','cancelled') OR e.is_cancelled OR
              coalesce((e.raw->>'calendarEndDay')::date <= %(today)s,
                       coalesce(e.end_date,e.start_date) < NOW())) AS closed_context,
          bool_or((NOT p.archived AND p.status IN ('ongoing','planned')) OR
              (NOT e.is_cancelled AND coalesce((e.raw->>'calendarEndDay')::date > %(today)s,
                                               coalesce(e.end_date,e.start_date) >= NOW()))) AS open_context,
          bool_or(s.subject_ref IN ('self','general') OR s.subject_ref=ANY(%(self_refs)s)) AS owner_subject
        FROM {subject_rows} s LEFT JOIN intelligence_projects p
          ON p.project_id=CASE WHEN s.subject_ref LIKE 'project:%%' THEN substr(s.subject_ref,9) END
          AND p.user_email=k.user_email
        LEFT JOIN events e ON e.id=CASE WHEN s.subject_ref LIKE 'event:%%' THEN substr(s.subject_ref,7) END
        WHERE s.knowledge_id=k.knowledge_id AND s.subject_ref IS NOT NULL) subjects
    WHERE k.user_email=%(owner)s {visible} AND k.deleted_at IS NULL AND k.status='current'
      AND (k.valid_until IS NULL OR k.valid_until>NOW()) AND (k.valid_from IS NULL OR k.valid_from<=NOW())
      AND (subjects.closed_context IS NOT TRUE OR subjects.open_context IS TRUE)
      AND (cardinality(subjects.projects)>0 OR cardinality(subjects.events)>0 OR (subjects.owner_subject AND
        (k.category IN ('goal','decision','constraint','preference','compatibility')
         OR k.predicate ~ '(^|[_.-])(interest|uses|dependency|open_question|waiting_for)([_.-]|$)')))
"""
    if not graph:
        return matching
    return f"""
        WITH relevant AS MATERIALIZED ({matching})
        SELECT r.* FROM relevant r
        JOIN graph_readable_roots(ARRAY(SELECT assertion_id FROM relevant)) visible
          ON visible.node_id=r.assertion_id
        WHERE graph_premises_current(r.assertion_id,r.graph_version)
    """


KNOWLEDGE = _knowledge_query()


def _dated_candidates(query):
    # Older saved citations can lack sent_at. Resolve those by primary key only.
    # A missing original date stays unknown. The archive observation date would
    # incorrectly turn a historical import into current evidence.
    task_scope = (
        """JOIN graph_node_origins o ON o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
        JOIN graph_nodes n USING(node_id) JOIN graph_scopes r USING(scope_id)"""
        if db.GRAPH_TASK_SCHEMA
        else f"JOIN {graph_projects.RECORDS} r ON r.kind='task' AND r.record_id=t.todo_id"
    )
    return f"""
        WITH candidates AS ({query}), closed_requests AS MATERIALIZED (
            SELECT lower(trim(t.description)) AS title, t.updated_at AS closed_at, request
            FROM {graph_projects.TASK_EVIDENCE} proof JOIN todos t USING(todo_id)
            {task_scope}
            CROSS JOIN LATERAL jsonb_array_elements(proof.evidence) request
            WHERE proof.user_email=%(owner)s AND proof.action='created'
              AND (r.owner_email IS NULL OR r.owner_email=%(owner)s)
              AND lower(trim(t.status))=ANY(%(closed)s)
        )
        SELECT c.*, clock.evidence_at, clock.latest_sources
        FROM candidates c CROSS JOIN LATERAL (
            SELECT max(stamp) AS evidence_at, array_agg(source_id) AS latest_sources
            FROM (SELECT ref.source_id, parsed.stamp
                FROM jsonb_to_recordset(c.primary_evidence) ref(source_id bigint, sent_at text)
                CROSS JOIN LATERAL (SELECT coalesce(nullif(ref.sent_at,''),
                    (SELECT s.payload->>'sent_at' FROM intelligence_sources s WHERE s.source_id=ref.source_id
                     AND (s.owner_email IS NULL OR s.owner_email=%(owner)s))) AS original_date) dates
                CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(original_date,'timestamptz')
                    THEN original_date::timestamptz END AS stamp) parsed
                WHERE parsed.stamp<=NOW()
                ORDER BY parsed.stamp DESC FETCH FIRST 1 ROW WITH TIES) newest
        ) clock
        WHERE (c.standing OR c.current_anchor OR
               greatest(c.confirmed_at,clock.evidence_at) >= %(recent_since)s)
          AND (c.standing OR NOT EXISTS (
              SELECT 1 FROM closed_requests closed
              WHERE closed.title=lower(trim(c.title)) AND closed.closed_at >=
                  coalesce(greatest(c.confirmed_at,clock.evidence_at),'-infinity'::timestamptz)
                AND EXISTS (SELECT 1 FROM jsonb_array_elements(c.primary_evidence) original
                    WHERE original->>'source_id'=closed.request->>'source_id'
                      AND (clock.latest_sources IS NULL OR (original->>'source_id')::bigint=ANY(clock.latest_sources))
                      AND original->>'quote'=closed.request->>'quote' AND original->>'quote'<>''
                      AND coalesce(original->>'part','0')=coalesce(closed.request->>'part','0'))))
        ORDER BY greatest(c.confirmed_at,clock.evidence_at) DESC NULLS LAST, c.importance DESC, c.id
    """


TOPICS = """
    SELECT topic_id AS id, label AS title, 'Tracked news topic' AS state, updated_at AS recorded_at
    FROM news_topics WHERE enabled ORDER BY label,topic_id
"""

READERS = {
    "project": PROJECTS,
    "task": TASKS,
    "event": EVENTS,
    "birthday": BIRTHDAYS,
    "proposal": PROPOSALS,
    "knowledge": KNOWLEDGE,
    "topic": TOPICS,
}


def _current_citations(cur, owner, records):
    ids = {
        e["source_id"] for row in records for e in row.get("evidence") or [] if e.get("source_id")
    }
    if not ids:
        return set()
    cur.execute(
        """SELECT * FROM intelligence_sources WHERE source_id=ANY(%s)
           AND (owner_email=%s OR owner_email IS NULL) AND knowledge_source_learnable(payload)
           AND NOT coalesce((payload->>'deleted')::boolean,false)
           AND NOT coalesce((payload->>'excluded')::boolean,false)""",
        (list(ids), owner),
    )
    return {
        s["source_id"] for s in cur.fetchall() if intelligence._current(cur, s, owner, lock=False)
    }


def _set_remaining_timeout(cur, deadline):
    remaining_ms = int((deadline - monotonic()) * 1_000)
    if remaining_ms <= 0:
        raise SnapshotUnavailable()
    cur.execute("SELECT set_config('statement_timeout',%s,true)", (str(min(10_000, remaining_ms)),))


def _read_dated(conn, cur, kind, query, params, sources, deadline):
    """Apply the per-kind limit to eligible findings, including after a source edit."""
    eligible = []
    checked = set(sources)
    with conn.cursor(name=f"mind_{kind}") as scan:
        scan.execute(_dated_candidates(query), params)
        while True:
            _set_remaining_timeout(cur, deadline)
            batch = scan.fetchmany(PER_KIND + 1)
            if not batch:
                break
            _set_remaining_timeout(cur, deadline)
            # Many claims cite the same message. Revalidate each source once per
            # repeatable-read scan, including invalidated sources.
            fresh = {e["source_id"] for row in batch for e in row["evidence"] if e.get("source_id")} - checked
            if fresh:
                sources.update(_current_citations(cur,params["owner"],[{"evidence":[{"source_id":sid} for sid in fresh]}]))
                checked.update(fresh)
            current=sources
            for row in batch:
                citations = {e.get("source_id") for e in row["evidence"]}
                manual = row.get("manual", False)
                if not manual and not (citations & current):
                    continue
                if kind == "proposal" and not citations <= current:
                    continue
                # An edited/deleted latest source cannot give a claim a fresh date.
                if row["latest_sources"] and current.isdisjoint(row["latest_sources"]):
                    if not manual or not (
                        row["standing"]
                        or row["current_anchor"]
                        or row["confirmed_at"] >= params["recent_since"]
                    ):
                        continue
                    row["evidence_at"] = None
                eligible.append(row)
                if params.get("limit") and len(eligible) > PER_KIND:
                    return eligible
    return eligible


def _assemble(records, current_sources, today):
    items = {}
    standing = set()
    for row in records:
        kind = row["kind"]
        evidence = row.get("evidence") or []
        citations = [e for e in evidence if e.get("source_id") in current_sources]
        key = f"{kind}:{row['id']}"
        if row.get("standing"):
            standing.add(key)
        subjects = list(row.get("refs") or [])
        if row.get("assignee"):
            subjects.append(row["assignee"])
        if kind == "birthday":
            subjects.append("contact:" + row["id"])
        subjects.extend("event:" + i for i in row.get("event_ids") or [])
        projects = row.get("project_ids") or []
        if row.get("project_id"):
            projects = [*projects, row["project_id"]]
        subjects.extend("project:" + i for i in projects)
        items[key] = {
            "id": key,
            **({"node": row["assertion_id"]} if row.get("assertion_id") else {}),
            "kind": kind,
            "title": row["title"],
            "state": row["state"],
            "detail": row.get("detail"),
            "day": row.get("day"),
            "recorded_at": row.get("recorded_at"),
            "evidence_at": row.get("evidence_at"),
            "confirmed_at": row.get("confirmed_at"),
            "revision": row.get("revision"),
            "inferred": bool(row.get("inferred")),
            "subjects": list(dict.fromkeys(subjects)),
            "citations": list(
                {
                    (e["source_id"], e.get("part", 0), e.get("quote")): {
                        k: e.get(k) for k in ("source_id", "part", "kind", "quote", "sent_at")
                    }
                    for e in citations
                }.values()
            ),
        }

    parents = {}
    for row in records:
        key = f"{row['kind']}:{row['id']}"
        if key not in items or row["kind"] == "proposal":
            continue
        # A specific upcoming event is a stronger grouping than general project membership.
        for parent_kind, ids in (
            ("event", row.get("event_ids") or []),
            ("project", row.get("project_ids") or [row.get("project_id")]),
        ):
            matches = [f"{parent_kind}:{i}" for i in ids if i and f"{parent_kind}:{i}" in items]
            if len(matches) == 1:
                parents[key] = matches[0]
                break

    groups = {}
    for key, item in items.items():
        root = parents.get(key, key)
        root = parents.get(root, root)  # task -> event -> project
        group = groups.setdefault(root, {"item": items[root], "related": []})
        if key != root:
            group["related"].append(item)

    def attention(item):
        day = item["day"]
        if day:
            rank = 0 if today <= day <= today + timedelta(days=WINDOW_DAYS) else 1
            return (rank, abs((day - today).days), item["id"])
        rank = {"task": 1, "project": 2, "proposal": 4}.get(item["kind"], 3)
        if item["kind"] in {"knowledge", "proposal"}:
            stamp = max(filter(None, (item["evidence_at"], item["confirmed_at"])), default=None)
        else:
            stamp = item["recorded_at"]
        return (rank + 2, -stamp.timestamp() if stamp else float("inf"), item["id"])

    def group_rank(group):
        return min(attention(item) for item in [group["item"], *group["related"]])

    result = {"attention": [], "following": [], "unconfirmed": []}
    for group in sorted(groups.values(), key=group_rank):
        item = group["item"]
        group["related"].sort(key=attention)
        if item["kind"] == "proposal":
            section = "unconfirmed"
        elif (
            item["kind"] == "topic"
            or item["id"] in standing
            or (
                item["kind"] == "knowledge"
                and item["state"]
                not in {"goal", "decision", "open question", "waiting for a reply"}
            )
        ):
            section = "following"
        else:
            section = "attention"
        result[section].append(group)
    return result


def snapshot(owner, zone: ZoneInfo, *, request_id=None):
    request_id = request_id or uuid4()
    started = monotonic()
    logger.info("[top_of_mind] Starting snapshot request_id=%s", request_id)
    try:
        with db.bounded_graph_reads():
            result = _snapshot(owner, zone, started + SNAPSHOT_TIMEOUT_SECONDS, request_id)
    except (LockNotAvailable, QueryCanceled, OperationalError) as exc:
        logger.warning(
            "[top_of_mind] Database read failed request_id=%s error=%s sqlstate=%s seconds=%.2f",
            request_id, type(exc).__name__, exc.sqlstate, monotonic() - started,
        )
        raise SnapshotUnavailable() from None
    except Exception as exc:
        logger.error(
            "[top_of_mind] Snapshot failed request_id=%s error=%s sqlstate=%s seconds=%.2f",
            request_id, type(exc).__name__, getattr(exc, "sqlstate", None), monotonic() - started,
        )
        raise
    logger.info("[top_of_mind] Snapshot finished request_id=%s seconds=%.2f", request_id, monotonic() - started)
    return result


def _snapshot(owner, zone: ZoneInfo, deadline, request_id, *, continuous=False):
    with get_conn() as conn, conn.cursor() as cur:
        logger.info("[top_of_mind] Database connected request_id=%s", request_id)
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if continuous:
            db.bind_graph_owner(cur, owner)
        cur.execute("SELECT NOW() AS captured_at")
        captured_at = cur.fetchone()["captured_at"]
        today = captured_at.astimezone(zone).date()
        params = {
            "owner": owner,
            "recent_since": captured_at - timedelta(days=RECENT_EVIDENCE_DAYS),
            "today": today,
            "through": today + timedelta(days=WINDOW_DAYS),
            "zone": zone.key,
            "window": WINDOW_DAYS,
            "limit": None if continuous else PER_KIND + 1,
            "closed": [TODO_STATUS_COMPLETED, "cancelled", *LEGACY_COMPLETED_STATUSES],
            "relationships": [
                "family",
                "spouse",
                "partner",
                "wife",
                "husband",
                "child",
                "son",
                "daughter",
                "parent",
                "mother",
                "father",
                "sibling",
                "sister",
                "brother",
                "grandparent",
                "grandchild",
                "grandmother",
                "grandfather",
                "granddaughter",
                "grandson",
                "close friend",
                "best friend",
            ],
        }
        cur.execute(
            """SELECT 'contact:'||contact_id AS ref FROM contacts
            WHERE EXISTS (SELECT 1 FROM unnest(emails) addr WHERE lower(addr)=lower(%s))""",
            (owner,),
        )
        params["self_refs"] = [r["ref"] for r in cur.fetchall()]
        records, limited = [], []
        current_sources = set()
        if db.GRAPH_TASK_SCHEMA:
            graph_saved_waits.viewer(cur, owner)
        cap = None if continuous else PER_KIND
        for kind, query in READERS.items():
            started = monotonic()
            logger.info("[top_of_mind] Starting %s reader request_id=%s", kind, request_id)
            _set_remaining_timeout(cur, deadline)
            if kind == "knowledge":
                if db.GRAPH_TASK_SCHEMA:
                    query = _knowledge_query(graph=True)
                params["event_ids"] = [r["id"] for r in records if r["kind"] == "event"]
            if kind in {"proposal", "knowledge"}:
                rows = _read_dated(conn, cur, kind, query, params, current_sources, deadline)
            else:
                cur.execute(query + " LIMIT %(limit)s", params)
                rows = cur.fetchall()
                _set_remaining_timeout(cur, deadline)
                current_sources.update(_current_citations(cur, owner, rows[:cap]))
            if cap and len(rows) > cap:
                limited.append(kind)
            records.extend({**r, "kind": kind} for r in rows[:cap])
            logger.info(
                "[top_of_mind] %s reader finished request_id=%s seconds=%.2f",
                kind, request_id, monotonic() - started,
            )
        groups = _assemble(records, current_sources, today)
        _set_remaining_timeout(cur, deadline)
        logger.info("[top_of_mind] Starting coverage reader request_id=%s", request_id)
        coverage = {} if continuous else learning_progress.capture_coverage(cur, owner)
    return {
        "captured_at": captured_at,
        "timezone": zone.key,
        "through": params["through"],
        **groups,
        "coverage": coverage,
        "limited": limited,
        "limit_per_kind": cap,
    }
