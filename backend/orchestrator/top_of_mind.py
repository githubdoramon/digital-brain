"""Build an on-demand working snapshot from records and accepted extraction outputs."""

from datetime import timedelta
from zoneinfo import ZoneInfo

import intelligence
import learning_progress
from db import get_conn
from todos import LEGACY_COMPLETED_STATUSES, TODO_STATUS_COMPLETED

WINDOW_DAYS = 15
PER_KIND = 60

# Each reader returns a canonical id, title and state. Optional parents are explicit
# record links. Dates used for ranking are civil dates in the caller's timezone.
PROJECTS = """
    SELECT project_id AS id, title, status AS state, coalesce(nullif(goal,''),description) AS detail, version AS revision,
        created_at AS recorded_at, evidence
    FROM intelligence_projects p WHERE user_email=%(owner)s AND NOT archived
      AND status IN ('ongoing','planned')
      AND (status='ongoing' OR EXISTS (
        SELECT 1 FROM todos t WHERE t.project_id=p.project_id
        AND lower(trim(coalesce(t.status,''))) <> ALL(%(closed)s)) OR EXISTS (
          SELECT 1 FROM project_record_links l JOIN events e ON e.id=l.event_id
          WHERE l.project_id=p.project_id AND NOT e.is_cancelled AND e.start_date>=NOW()))
    ORDER BY (status='ongoing') DESC, created_at DESC, project_id
"""

TASKS = """
    SELECT t.todo_id AS id, t.description AS title, t.due_date AS day,
        CASE t.assignee_kind WHEN 'user' THEN 'Your commitment'
          WHEN 'unknown' THEN 'Open task' ELSE 'Waiting for someone' END AS state,
        coalesce(c.display_name,i.display_name) AS detail, t.updated_at AS recorded_at,
        CASE WHEN c.contact_id IS NOT NULL THEN 'contact:'||c.contact_id
             WHEN i.identity_id IS NOT NULL THEN 'identity:'||i.identity_id
             WHEN t.assignee_kind='user' THEN 'self' END AS assignee,
        t.project_id, ARRAY(SELECT event_id FROM todo_events WHERE todo_id=t.todo_id ORDER BY event_id) AS event_ids,
        coalesce(proof.evidence,'[]') AS evidence
    FROM todos t JOIN project_record_catalog r ON r.kind='task' AND r.record_id=t.todo_id
    LEFT JOIN contacts c ON t.assignee_kind='contact' AND c.contact_id=t.assignee_ref
    LEFT JOIN (messaging_identities i JOIN messaging_accounts a USING(account_id))
      ON t.assignee_kind='identity' AND i.identity_id=t.assignee_ref AND a.user_email=%(owner)s
    LEFT JOIN LATERAL (SELECT evidence FROM intelligence_task_evidence
        WHERE todo_id=t.todo_id AND user_email=%(owner)s ORDER BY recorded_at DESC LIMIT 1) proof ON TRUE
    WHERE (r.owner_email IS NULL OR r.owner_email=%(owner)s)
        AND lower(trim(coalesce(t.status,''))) <> ALL(%(closed)s)
    ORDER BY CASE WHEN t.due_date BETWEEN %(today)s AND %(through)s THEN 0
                  WHEN t.due_date < %(today)s THEN 1 ELSE 2 END,
        abs(t.due_date-%(today)s::date) NULLS LAST, t.updated_at DESC, t.todo_id
"""

EVENTS = """
    SELECT e.id, coalesce(nullif(e.title,''),'Calendar event') AS title, 'On your calendar' AS state,
        coalesce((e.raw->>'calendarStartDay')::date,(e.start_date AT TIME ZONE %(zone)s)::date) AS day,
        e.start_date AS recorded_at, nullif(left(e.summary,480),'') AS detail,
        ARRAY(SELECT 'contact:'||contact_id FROM event_contacts WHERE event_id=e.id ORDER BY contact_id) AS refs,
        ARRAY(SELECT l.project_id FROM project_record_links l JOIN intelligence_projects p USING(project_id)
              WHERE l.event_id=e.id AND p.user_email=%(owner)s AND NOT p.archived
                AND p.status IN ('ongoing','planned') ORDER BY l.project_id) AS project_ids
    FROM events e WHERE NOT e.is_cancelled AND
        CASE WHEN e.raw->>'calendarStartDay' IS NOT NULL THEN
          (e.raw->>'calendarStartDay')::date <= %(through)s AND
          ((e.raw->>'calendarStartDay')::date >= %(today)s OR (e.raw->>'calendarEndDay')::date > %(today)s)
        ELSE e.start_date < (%(through)s::date + 1)::timestamp AT TIME ZONE %(zone)s
          AND (e.start_date >= NOW() OR e.end_date > NOW()) END
    ORDER BY day,e.start_date,e.id
"""

BIRTHDAYS = """
    WITH close_contacts AS (
      SELECT DISTINCT CASE WHEN r.from_contact_id=me.contact_id THEN r.to_contact_id ELSE r.from_contact_id END AS id
      FROM contacts me JOIN contact_relationships r ON me.contact_id IN (r.from_contact_id,r.to_contact_id)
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

PROPOSALS = """
    SELECT proposal_id AS id, payload->>'statement' AS title,
        CASE payload->>'work_basis' WHEN 'tracked_dependency' THEN 'Possible dependency'
          WHEN 'event' THEN 'Possible attendance' ELSE 'Possible commitment' END AS state,
        reason AS detail, created_at AS recorded_at,
        (SELECT project_id FROM intelligence_projects p
          WHERE p.project_id=payload->>'project_id' AND p.user_email=%(owner)s) AS project_id,
        evidence || coalesce(payload->'review_evidence','[]') AS evidence
    FROM intelligence_proposals WHERE user_email=%(owner)s AND status='pending'
        AND kind IN ('task','event') AND work_reviewed_at IS NOT NULL
        AND payload->>'work_basis' IN ('tracked_dependency','owner_task','event')
    ORDER BY work_reviewed_at DESC, proposal_id
"""

KNOWLEDGE = """
    SELECT k.knowledge_id AS id, k.statement AS title, CASE
        WHEN k.predicate ~ '(^|[_.-])open_question([_.-]|$)' THEN 'open question'
        WHEN k.predicate ~ '(^|[_.-])waiting_for([_.-]|$)' THEN 'waiting for a reply'
        ELSE k.category END AS state, k.inferred,
        k.manual, k.revision, k.updated_at AS recorded_at, k.evidence,
        subjects.refs, subjects.projects AS project_ids, subjects.events AS event_ids
    FROM intelligence_knowledge k
    CROSS JOIN LATERAL (SELECT array_agg(s.subject_ref ORDER BY s.subject_ref) AS refs,
          array_remove(array_agg(p.project_id ORDER BY p.project_id),NULL) AS projects,
          array_remove(array_agg(e.id ORDER BY e.id),NULL) AS events,
          bool_or(s.subject_ref IN ('self','general') OR s.subject_ref=ANY(%(self_refs)s)) AS owner_subject
        FROM knowledge_subjects s LEFT JOIN intelligence_projects p ON s.subject_ref='project:'||p.project_id
          AND p.user_email=k.user_email AND NOT p.archived AND p.status IN ('ongoing','planned')
        LEFT JOIN events e ON s.subject_ref='event:'||e.id AND e.id=ANY(%(event_ids)s)
        WHERE s.knowledge_id=k.knowledge_id) subjects
    WHERE k.user_email=%(owner)s AND k.deleted_at IS NULL AND k.status='current'
      AND (k.valid_until IS NULL OR k.valid_until>NOW()) AND (k.valid_from IS NULL OR k.valid_from<=NOW())
      AND (cardinality(subjects.projects)>0 OR cardinality(subjects.events)>0 OR (subjects.owner_subject AND
        (k.category IN ('goal','decision','constraint','preference','compatibility')
         OR k.predicate ~ '(^|[_.-])(interest|uses|dependency|open_question|waiting_for)([_.-]|$)')))
    ORDER BY k.manual DESC, k.importance DESC, k.updated_at DESC, k.knowledge_id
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


def _assemble(records, current_sources, today):
    items = {}
    for row in records:
        kind = row["kind"]
        evidence = row.get("evidence") or []
        citations = [e for e in evidence if e.get("source_id") in current_sources]
        if kind == "proposal" and (not citations or len(citations) != len(evidence)):
            continue
        if kind == "knowledge" and not row["manual"] and not citations:
            continue
        key = f"{kind}:{row['id']}"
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
            "kind": kind,
            "title": row["title"],
            "state": row["state"],
            "detail": row.get("detail"),
            "day": row.get("day"),
            "recorded_at": row.get("recorded_at"),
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
        stamp = item["recorded_at"]
        return (rank + 2, -stamp.timestamp() if stamp else 0, item["id"])

    def group_rank(group):
        return min(attention(item) for item in [group["item"], *group["related"]])

    result = {"attention": [], "following": [], "unconfirmed": []}
    for group in sorted(groups.values(), key=group_rank):
        item = group["item"]
        group["related"].sort(key=attention)
        if item["kind"] == "proposal":
            section = "unconfirmed"
        elif item["kind"] == "topic" or (
            item["kind"] == "knowledge"
            and item["state"] not in {"goal", "decision", "open question", "waiting for a reply"}
        ):
            section = "following"
        else:
            section = "attention"
        result[section].append(group)
    return result


def snapshot(owner, zone: ZoneInfo):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT NOW() AS captured_at")
        captured_at = cur.fetchone()["captured_at"]
        today = captured_at.astimezone(zone).date()
        params = {
            "owner": owner,
            "today": today,
            "through": today + timedelta(days=WINDOW_DAYS),
            "zone": zone.key,
            "window": WINDOW_DAYS,
            "limit": PER_KIND + 1,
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
        for kind, query in READERS.items():
            if kind == "knowledge":
                params["event_ids"] = [r["id"] for r in records if r["kind"] == "event"]
            cur.execute(query + " LIMIT %(limit)s", params)
            rows = cur.fetchall()
            if len(rows) > PER_KIND:
                limited.append(kind)
            records.extend({**r, "kind": kind} for r in rows[:PER_KIND])
        groups = _assemble(records, _current_citations(cur, owner, records), today)
        coverage = learning_progress.capture_coverage(cur, owner)
    return {
        "captured_at": captured_at,
        "timezone": zone.key,
        "through": params["through"],
        **groups,
        "coverage": coverage,
        "limited": limited,
        "limit_per_kind": PER_KIND,
    }
