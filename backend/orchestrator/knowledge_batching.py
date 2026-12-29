"""Bounded, conversation-scoped historical learning batches with per-part receipts."""

import os
from datetime import datetime

import intelligence
import learning_ownership

MAX_PARTS = 48


def max_parts():
    return max(1, min(MAX_PARTS, int(os.getenv("KNOWLEDGE_MAX_BATCH_PARTS", "48"))))


MAX_TEXT_CHARS = 16000
MAX_GAP_SECONDS = 24 * 60 * 60


def eligible_sql():
    return f"""knowledge_source_learnable(s.payload) AND {learning_ownership.learning_scope_sql()} AND ((j.status IN ('pending','failed') AND j.attempts<3 AND j.next_attempt_at<=NOW())
    OR (j.status='running' AND (j.lease_until IS NULL OR j.lease_until<NOW())))"""


def _date(payload):
    try:
        return datetime.fromisoformat(payload.get("sent_at", "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def select(cur, anchor):
    """Called under the owner's scheduling lock; never consume another conversation."""
    if not anchor["historical"]:
        return [anchor]
    cur.execute("SELECT * FROM intelligence_sources WHERE source_id=%s", (anchor["source_id"],))
    source = cur.fetchone()
    if source["kind"] not in {"chat", "message"}:
        return [anchor]
    field = "thread_id" if source["kind"] == "chat" else "conversation_id"
    conversation = source["payload"].get(field)
    if not conversation:
        return [anchor]
    cur.execute(
        f"""SELECT j.*,s.payload FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
        WHERE j.user_email=%s AND j.historical AND s.kind=%s AND s.owner_email=%s
        AND s.payload->>%s=%s AND s.duplicate_of_source_id IS NULL
        AND NOT EXISTS (SELECT FROM knowledge_waits w WHERE
          (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part))
        AND (j.source_id,j.part)>=(%s,%s)
        AND {eligible_sql()}
        ORDER BY j.source_id,j.part FOR UPDATE OF j SKIP LOCKED LIMIT %s""",
        (
            anchor["user_email"],
            source["kind"],
            anchor["user_email"],
            field,
            conversation,
            anchor["source_id"],
            anchor["part"],
            max_parts(),
        ),
    )
    selected, size = [], 0
    batch_limit = min(max_parts(), anchor.get("batch_limit", MAX_PARTS))
    anchor_date = _date(source["payload"])
    for row in cur.fetchall():
        batch_limit = min(batch_limit, row.get("batch_limit", MAX_PARTS))
        if len(selected) >= batch_limit:
            break
        date = _date(row["payload"])
        if anchor_date and date:
            try:
                if abs((date - anchor_date).total_seconds()) > MAX_GAP_SECONDS:
                    break
            except TypeError:  # Mixed timezone certainty is not a safe episode boundary.
                break
        text = row["payload"].get("text") or ""
        part = row["part"]
        length = len(
            text[part * intelligence.CHUNK_SIZE : (part + 1) * intelligence.CHUNK_SIZE + 400]
        )
        if size + length > MAX_TEXT_CHARS:
            break
        selected.append({key: value for key, value in row.items() if key != "payload"})
        size += length
    return selected or [anchor]


def sources(jobs, load):
    """Every claimed part stays primary; share at most six neighboring context parts."""
    primary, supporting = {}, {}
    for job in jobs:
        for row in load(job):
            target = supporting if row["supporting"] else primary
            target.setdefault(row["ref"], row)
    neighbors = [row for ref, row in supporting.items() if ref not in primary]

    def timestamp(row):
        return row.get("learning_at") or row.get("observed_at") or _date(row.get("payload", {}))

    times = [timestamp(r) for r in primary.values() if timestamp(r)]

    def distance(row):
        stamp = timestamp(row)
        return min(abs((stamp - t).total_seconds()) for t in times) if stamp and times else 0

    neighbors.sort(key=lambda r: (not r.get("required_support"), not r.get("linked_parent"), distance(r)))
    limit = max(6, sum(bool(r.get("required_support")) for r in neighbors))
    return sorted(
        [*primary.values(), *neighbors[:limit]],
        key=lambda r: (timestamp(r), r["source_id"], r["part"]),
    )
