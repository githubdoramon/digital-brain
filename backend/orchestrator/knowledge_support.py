"""Trace a confirmed person's graph links back to a few current, original sources."""

import db
import graph_tasks
import intelligence
import knowledge_relationships
import knowledge_review_people
from evidence_provenance import is_app_generated
from observability import learning_activity
from search_normalization import normalize_search_text


def _links(cur, owner, primary):
    answer = primary["confirmed_wait_ref"]
    query = intelligence._query(primary["text"])
    links = {}
    for fact in knowledge_review_people.candidate_history(cur, owner, [answer], query):
        for evidence in (fact.get("evidence") or [])[:8]:
            if not isinstance(evidence, dict):
                continue
            sid, part = evidence.get("source_id"), evidence.get("part", 0)
            if type(sid) is int and type(part) is int and part >= 0:
                links.setdefault((sid, part), ("claim", fact["assertion_id"], fact["graph_version"]))
    events = knowledge_relationships.shared_events(
        cur, owner, primary["source_id"], {answer}, minimum_links=1
    )
    if events:
        learning_activity.execute(
            cur, "confirmed_event_sources",
            """SELECT e.id,s.source_id FROM unnest(%s::text[]) e(id) CROSS JOIN LATERAL (
                 SELECT source_id FROM intelligence_sources
                 WHERE owner_email=%s AND kind='event' AND entity_id=e.id
                 ORDER BY source_id DESC LIMIT 1
               ) s""",
            ([e["id"] for e in events], owner),
        )
        for row in cur.fetchall():
            links.setdefault((row["source_id"], 0), ("event", row["id"]))
    return links


def discover(cur, owner, primary, excluded):
    links = _links(cur, owner, primary)
    pairs = [(sid, part) for sid, part in links if sid not in excluded][:16]
    if not pairs:
        return []
    learning_activity.execute(
        cur, "confirmed_support_sources",
        """SELECT s.*,p.part FROM unnest(%s::bigint[],%s::integer[]) p(source_id,part)
           JOIN intelligence_sources s USING(source_id)
           WHERE s.owner_email=%s AND s.duplicate_of_source_id IS NULL
             AND s.kind IN ('chat','message','event','document')
             AND knowledge_source_learnable(s.payload)""",
        ([sid for sid, _ in pairs], [part for _, part in pairs], owner),
    )
    words = set(normalize_search_text(primary["text"]).split())
    ranked = []
    for row in cur.fetchall():
        sid, part = row["source_id"], row["part"]
        if ((row["kind"] == primary["kind"] and row["entity_id"] == primary["entity_id"])
                or (row["kind"] == "message" and row["payload"].get("forwarded") is not False)
                or is_app_generated(row)):
            continue
        start = part * intelligence.CHUNK_SIZE
        text = (row["payload"].get("text") or "")[start:start + 1500]
        if not text.strip():
            continue
        rank = len(words.intersection(normalize_search_text(text).split()))
        ranked.append((rank, sid, part, {
            **row, "text": text, "ref": f"{sid}:{part}", "supporting": True,
            "actionable": False, "support_link": links[sid, part],
        }))
    selected = []
    for _, _, _, row in sorted(ranked, reverse=True)[:6]:
        if intelligence._current(cur, row, owner, lock=False):
            selected.append(row)
            if len(selected) == 3:
                break
    return selected


def expand(owner, primary, batch):
    if not graph_tasks.enabled() or primary["payload"].get("forwarded"):
        return []
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        graph_tasks.bind(cur, owner)
        return discover(cur, owner, primary, {s["source_id"] for s in batch})


def current(cur, owner, primary, supporting):
    links = _links(cur, owner, primary)
    return all(links.get((s["source_id"], s["part"])) == s["support_link"] for s in supporting)
