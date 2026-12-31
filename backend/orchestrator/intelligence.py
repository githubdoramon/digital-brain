"""Owner-scoped, evidence-backed knowledge and proposed work.

The model supplies candidates. This module owns validation and atomic effects.
Source snapshots and chunk receipts make interrupted runs replayable without
using a high-water sequence that could skip a concurrently committed record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from time import perf_counter

from psycopg.types.json import Jsonb

import feedback
import graph_archive_links as graph_archive
import graph_associations
import graph_contacts
import graph_knowledge
import graph_projects
import graph_task_link_reads as task_links
import graph_tasks
import intelligence_events
import intelligence_graph
import intelligence_work_feedback as work_feedback
import knowledge_prose
import messenger_reads
import projects as project_store
import work_resolution
from db import bounded_graph_reads, get_conn
from evidence_provenance import is_app_generated
from intelligence_conversation import (
    actor_matches,
    proposal_requested_at,
    resolution_is_current,
    surrounding_messages,
)
from job_leases import LEASE_INTERVAL_SQL
from knowledge_references import contact_ref, normalize_finding
from observability import learning_activity
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)

CHUNK_SIZE = 5000
BATCH_SIZE = 12
SHORT_REPLY_KINDS = ("complete", "event")
MINIMUM_QUOTE = 8
MAX_FINDINGS = 20


def utcnow():
    return datetime.now(timezone.utc)


def key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def json_value(value):
    return Jsonb(json.loads(json.dumps(value, default=str)))


def initialize(owner: str):
    """Register the activation boundary once; seed existing sources as knowledge only."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            ("INSERT INTO intelligence_state(user_email,owner_tasks_only) "
             "SELECT v.owner,EXISTS(SELECT FROM graph_installation_owner WHERE owner_email=v.owner) "
             "FROM (VALUES (%s::text)) v(owner) ON CONFLICT DO NOTHING"
             if graph_tasks.enabled() else
             "INSERT INTO intelligence_state(user_email) VALUES (%s) ON CONFLICT DO NOTHING"),
            (owner,),
        )
        cur.execute("SELECT * FROM intelligence_state WHERE user_email = %s FOR UPDATE", (owner,))
        state = dict(cur.fetchone())
        if not state["seeded"]:
            cur.execute("SELECT pg_advisory_xact_lock(732141974)")
            native_owner = "s.owner_email" if graph_tasks.enabled() else "NULL"
            native_filter = "WHERE s.owner_email = %s" if graph_tasks.enabled() else "WHERE TRUE"
            native_params = (owner,) if graph_tasks.enabled() else ()
            for kind, table, ident, function, owner_sql, where, params in (
                (
                    "message",
                    "messaging_messages",
                    "message_id",
                    "intelligence_message_payload",
                    "a.user_email",
                    "JOIN messaging_accounts a USING(account_id) WHERE a.user_email = %s",
                    (owner,),
                ),
                ("event", "events", "id", "intelligence_event_payload", native_owner, native_filter, native_params),
                (
                    "document",
                    "documents",
                    "document_id",
                    "intelligence_document_payload",
                    native_owner,
                    native_filter,
                    native_params,
                ),
            ):
                # SQL identifiers are static application constants, never model/user input.
                cur.execute(
                    f"""
                    INSERT INTO intelligence_sources(kind, entity_id, owner_email, fingerprint, payload, historical)
                    SELECT %s, s.{ident}, {owner_sql}, md5({function}(s)::text), {function}(s), TRUE
                    FROM {table} s {where} AND NOT EXISTS (
                        SELECT 1 FROM intelligence_sources x WHERE x.kind = %s AND x.entity_id = s.{ident}
                          AND x.owner_email IS NOT DISTINCT FROM {owner_sql})
                """,
                    (kind, *params, kind),
                )
            cur.execute(
                "UPDATE intelligence_state SET seeded = TRUE WHERE user_email = %s", (owner,)
            )
        conn.commit()
    return state


def outstanding_failure_sql():
    """An extraction receipt allows a later review, a calendar skip closes both."""
    skip = " OR done.skip_reason IS NOT NULL" if graph_tasks.enabled() else ""
    return f"""NOT EXISTS (SELECT FROM intelligence_processed done
        WHERE (done.user_email,done.source_id,done.part)=(f.user_email,f.source_id,f.part)
          AND (NOT f.review{skip}))"""


def review_window_end(owner, cutoff):
    """Use the same newer-run coverage boundary for selection and progress."""
    return f"""coalesce((
                    SELECT min(newer.cutoff) - interval '2 days' FROM intelligence_runs newer
                    WHERE newer.user_email={owner} AND NOT newer.knowledge_only AND newer.reviewed
                      AND newer.status='succeeded' AND newer.cutoff>{cutoff}
                      AND newer.cutoff<={cutoff}::timestamptz+interval '2 days'
                ), 'infinity'::timestamptz)"""


def review_covered(cutoff):
    # A newer, still-running pass can cover an older review only for the
    # exact part it committed. Cursors can jump over retries or late inserts.
    return f"""done.reviewed_through>{cutoff} AND
        done.reviewed_through<={cutoff}::timestamptz+interval '2 days'"""


def review_backlog(cur, owner):
    """Count remaining first-pass reviews per open run, separately from shared retries."""
    indexed = graph_tasks.enabled()
    table = "intelligence_source_parts" if indexed else "intelligence_sources"
    scope = "p.owner_email=r.user_email AND p.part=0" if indexed else "(p.owner_email IS NULL OR p.owner_email=r.user_email)"
    sent = "p.sent_at" if indexed else "(p.payload->>'sent_at')"
    # The same skipped source can be in several overlapping windows. Hash the
    # non-null receipt keys once instead of probing a receipt per source per run.
    skip = """AND p.source_id NOT IN (
        SELECT source_id FROM intelligence_processed
        WHERE user_email=%(owner)s AND part=0 AND skip_reason IS NOT NULL
    )""" if indexed else ""
    if indexed:
        skip += f""" AND NOT EXISTS (
            SELECT FROM intelligence_processed done
            WHERE done.user_email=r.user_email AND done.source_id=p.source_id
              AND done.part=0 AND {review_covered("r.cutoff")})"""
    cur.execute(
        f"""WITH runs AS MATERIALIZED (
                SELECT r.*, {review_window_end("r.user_email","r.cutoff")} AS until_time
                FROM intelligence_runs r WHERE r.user_email=%(owner)s AND NOT r.knowledge_only AND r.status<>'succeeded'
            ) SELECT r.run_id,r.slot,r.cutoff,r.status,r.review_cursor,r.reviewed,
            CASE WHEN r.reviewed THEN 0 ELSE (
                SELECT count(*) FROM {table} p
                LEFT JOIN intelligence_failures f ON f.user_email=r.user_email AND f.review
                  AND f.source_id=p.source_id AND f.part=0
                WHERE {scope} AND NOT p.historical AND p.kind IN ('message','event','document')
                  AND p.source_id>r.review_cursor AND p.observed_at<=r.cutoff
                  AND p.observed_at>=greatest(st.started_at,r.cutoff-interval '2 days')
                  AND ({sent} IS NULL OR {sent}::timestamptz>=st.started_at)
                  AND f.source_id IS NULL {skip} AND p.observed_at<r.until_time
            ) END AS remaining
            FROM runs r JOIN intelligence_state st USING(user_email)
            ORDER BY r.cutoff""", {"owner": owner},
    )
    return [dict(row) for row in cur.fetchall()]


def source_is_actionable(row, *, knowledge_only=False):
    actionable = not knowledge_only and not row["historical"] and row["observed_at"] >= row["started_at"]
    if sent := row["payload"].get("sent_at"):
        actionable = actionable and datetime.fromisoformat(sent) >= row["started_at"]
    if row["kind"] == "message":
        actionable = actionable and row["payload"].get("original_known", False)
    return actionable and not row["payload"].get("deleted", False)


def next_batch(
    owner: str, cutoff: datetime, *, knowledge_only=False, review=False, retry_only=False, fresh_only=False, after_source=0
):
    stage = "select_review" if review else "select_batch"
    if retry_only:
        stage += "_retries"
    with learning_activity.stage(stage), bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        params = {
            "owner": owner, "cutoff": cutoff, "after": after_source, "history": knowledge_only,
            "review": review, "size": BATCH_SIZE, "chunk": CHUNK_SIZE, "overlap": CHUNK_SIZE + 400,
        }
        indexed = graph_tasks.enabled()
        if indexed:
            parts = "intelligence_source_parts p"
            scope = "p.owner_email=%(owner)s"
            part = "p.part"
            stamp = "p.sent_at"
        else:
            parts = """intelligence_sources p CROSS JOIN LATERAL generate_series(0,greatest(0,
                (length(coalesce(p.payload->>'text',''))-1)/%(chunk)s)) chunks(part)"""
            scope = "(p.owner_email IS NULL OR p.owner_email=%(owner)s)"
            part = "chunks.part"
            stamp = "(p.payload->>'sent_at')"
        join_type = "JOIN" if retry_only else "LEFT JOIN"
        conditions = []
        if fresh_only:
            conditions.append("f.source_id IS NULL")
        if retry_only:
            conditions.append("f.knowledge_only=%(history)s AND f.next_attempt_at<=NOW()")
        else:
            conditions.append("(f.source_id IS NULL OR f.next_attempt_at<=NOW())")
        if review:
            if indexed:
                conditions.append("""NOT EXISTS (SELECT FROM intelligence_processed skip
                    WHERE skip.user_email=p.owner_email AND skip.source_id=p.source_id
                      AND skip.part=p.part AND skip.skip_reason IS NOT NULL)""")
                if not retry_only:
                    conditions.append(f"""(f.source_id IS NOT NULL OR NOT EXISTS (
                        SELECT FROM intelligence_processed done
                        WHERE done.user_email=p.owner_email AND done.source_id=p.source_id
                          AND done.part=0 AND {review_covered("%(cutoff)s")}))""")
            if not retry_only:
                conditions.append(f"NOT p.historical AND {part}=0 AND p.observed_at >= %(cutoff)s::timestamptz-INTERVAL '2 days'")
                # A finished newer pass covers the intersection of its two-day
                # window with this run. Keep the older prefix and all explicit retries.
                end = review_window_end("%(owner)s", "%(cutoff)s")
                conditions.append(f"(f.source_id IS NOT NULL OR p.observed_at < {end})")
        if not review:
            conditions.append("p.processed_at IS NULL" if indexed else f"""NOT EXISTS (
                SELECT FROM intelligence_processed done WHERE done.user_email=%(owner)s
                AND done.source_id=p.source_id AND done.part={part})""")
        learning_activity.execute(
            cur, f"{stage}_parts",
            f"""WITH page AS MATERIALIZED (
                SELECT p.source_id,p.historical,{part} AS part,st.started_at,
                       coalesce(f.batch_limit,%(size)s) AS batch_limit
                FROM {parts} CROSS JOIN intelligence_state st
                {join_type} intelligence_failures f ON f.user_email=%(owner)s AND f.review=%(review)s
                    AND f.source_id=p.source_id AND f.part={part}
                WHERE st.user_email=%(owner)s AND {scope}
                    AND p.kind IN ('message','event','document') AND p.observed_at<=%(cutoff)s
                    AND p.source_id>%(after)s AND %(history)s=(p.historical OR p.observed_at<st.started_at
                        OR coalesce({stamp}::timestamptz<st.started_at,FALSE))
                    {"".join(" AND " + cond for cond in conditions)}
                ORDER BY p.historical,p.source_id,{part} LIMIT %(size)s
            ) SELECT s.*,p.part,p.started_at,p.batch_limit,
                substring(s.payload->>'text' FROM p.part*%(chunk)s+1 FOR %(overlap)s) AS text
            FROM page p JOIN intelligence_sources s USING(source_id)
            ORDER BY p.historical,p.source_id,p.part""", params,
        )
        rows = [dict(r) for r in cur.fetchall()]
        # Respect every included retry limit without letting a later
        # singleton shrink an otherwise healthy prefix to a single part.
        limit = len(rows)
        for index, row in enumerate(rows):
            if index >= limit or index >= row["batch_limit"]:
                limit = index
                break
            limit = min(limit, row["batch_limit"])
        rows = rows[:limit]
        for r in rows:
            r["ref"] = f"{r['source_id']}:{r['part']}"
            r["actionable"] = source_is_actionable(r, knowledge_only=knowledge_only)
            r["skip"] = bool(
                r["payload"].get("deleted")
                or r["payload"].get("excluded")
                or not _current(cur, r, owner)
            )
    return rows


def progress(owner, cutoff, *, knowledge_only=False):
    """Snapshot source-part coverage, including deferred work, without exposing evidence."""
    with get_conn() as conn, conn.cursor() as cur:
        return progress_with_cursor(cur, owner, cutoff, knowledge_only=knowledge_only)


def progress_with_cursor(cur, owner, cutoff, *, knowledge_only=False):
    """Use the caller's snapshot for API and periodic worker reports."""
    if graph_tasks.enabled():
        table, part, processed, stamp = "intelligence_source_parts", "s.part", "s.processed_at", "s.sent_at"
        parts = ""
    else:
        table, part, processed, stamp = "intelligence_sources", "p.part", "done.processed_at", "(s.payload->>'sent_at')"
        parts = """CROSS JOIN LATERAL generate_series(0, GREATEST(0,
                (length(COALESCE(s.payload->>'text','')) - 1) / %(chunk)s)) p(part)
            LEFT JOIN intelligence_processed done ON done.user_email=st.user_email
                AND done.source_id=s.source_id AND done.part=p.part"""
    learning_activity.execute(
        cur, "scheduled_part_coverage",
        f"""SELECT s.kind,COUNT(*) AS total_parts,
            COUNT(*) FILTER (WHERE {processed} IS NOT NULL) AS processed_parts,
            COUNT(*) FILTER (WHERE {processed} IS NULL) AS remaining_parts,
            COUNT(*) FILTER (WHERE {processed} IS NULL AND
                (f.source_id IS NULL OR f.next_attempt_at <= NOW())) AS ready_parts,
            COUNT(*) FILTER (WHERE {processed} IS NULL AND
                (f.source_id IS NULL OR f.next_attempt_at <= NOW()) AND
                s.observed_at <= (SELECT max(r.cutoff) FROM intelligence_runs r
                    WHERE r.user_email=%(owner)s AND r.knowledge_only=%(history)s
                      AND r.status<>'succeeded' AND r.next_attempt_at<=NOW())) AS eligible_parts,
            COUNT(*) FILTER (WHERE {processed} IS NULL AND
                f.next_attempt_at > NOW()) AS retrying_parts,
            COUNT(*) FILTER (WHERE {processed} IS NULL AND
                f.source_id IS NOT NULL AND f.next_attempt_at IS NULL) AS paused_parts,
            MIN(s.observed_at) FILTER (WHERE {processed} IS NULL) AS oldest_pending_observed_at,
            MIN({stamp}::timestamptz) FILTER (WHERE {processed} IS NULL) AS oldest_pending_source_at,
            MIN(f.next_attempt_at) FILTER (WHERE {processed} IS NULL AND f.next_attempt_at>NOW()) AS next_retry_at,
            MAX({processed}) AS last_success_at
            FROM {table} s JOIN intelligence_state st ON st.user_email=%(owner)s
            {parts}
            LEFT JOIN intelligence_failures f ON f.user_email=st.user_email
                AND f.source_id=s.source_id AND f.part={part} AND NOT f.review
            WHERE s.kind IN ('message','event','document')
                AND (s.owner_email IS NULL OR s.owner_email=st.user_email)
                AND s.observed_at <= %(cutoff)s
                AND (%(history)s = (s.historical OR s.observed_at < st.started_at
                    OR COALESCE({stamp}::timestamptz < st.started_at, FALSE)))
            GROUP BY GROUPING SETS ((s.kind), ())""",
        {"owner": owner,"chunk": CHUNK_SIZE,"cutoff": cutoff,"history": knowledge_only},
    )
    grouped = {row["kind"]: dict(row) for row in cur.fetchall()}
    counts = grouped.pop(None)
    counts.pop("kind")
    if graph_tasks.enabled() and not knowledge_only:
        cur.execute("""SELECT r.skip_reason, count(*) AS n FROM intelligence_processed r
            JOIN intelligence_source_parts p ON (p.source_id,p.part)=(r.source_id,r.part)
            WHERE r.user_email=%s AND r.skip_reason IS NOT NULL AND p.observed_at<=%s
            GROUP BY r.skip_reason""", (owner, cutoff))
        counts["calendar_skips"] = {r["skip_reason"]: r["n"] for r in cur.fetchall()}
        learning_activity.execute(cur, "calendar_backlog", """
            WITH pending AS MATERIALIZED (
                SELECT p.source_id, count(*) AS parts FROM intelligence_source_parts p
                JOIN intelligence_state st ON st.user_email=p.owner_email
                WHERE p.owner_email=%s AND p.kind='event' AND NOT p.historical
                  AND p.processed_at IS NULL AND p.observed_at BETWEEN st.started_at AND %s
                  AND (p.sent_at IS NULL OR p.sent_at::timestamptz>=st.started_at)
                GROUP BY p.source_id
            )
            SELECT CASE WHEN e.raw->>'calendarProvider' IN ('google','microsoft')
                        THEN e.raw->>'calendarProvider' ELSE 'other' END AS provider,
                   count(*) AS revisions, count(DISTINCT s.entity_id) AS occurrences,
                   count(DISTINCT e.raw->>'recurringEventId') AS series,
                   count(*) FILTER (WHERE e.raw->>'recurringEventId' IS NOT NULL) AS recurring,
                   sum(p.parts)::bigint AS parts, max(p.parts) AS largest_revision_parts
            FROM pending p JOIN intelligence_sources s USING(source_id)
            LEFT JOIN events e ON e.id=s.entity_id AND e.owner_email=s.owner_email
            GROUP BY 1""", (owner, cutoff))
        counts["calendar_backlog"] = [dict(row) for row in cur.fetchall()]
    counts["remaining_by_kind"] = {kind: row["remaining_parts"] for kind, row in grouped.items()}
    cur.execute(
        f"""SELECT COUNT(*) FILTER (WHERE f.next_attempt_at IS NOT NULL) AS review_retrying,
            COUNT(*) FILTER (WHERE f.next_attempt_at IS NULL) AS review_paused
            FROM intelligence_failures f JOIN intelligence_sources s USING(source_id)
            WHERE f.user_email=%s AND f.knowledge_only=%s AND f.review AND s.observed_at <= %s
              AND {outstanding_failure_sql()}""",
        (owner, knowledge_only, cutoff),
    )
    return {**counts, **dict(cur.fetchone())}


def _query(text):
    words = list(dict.fromkeys(re.findall(r"[^\W_]{3,}", text.lower(), re.UNICODE)))
    return " | ".join(words[:40]) or "intelligenceemptyquery"


def whatsapp_mentions(text):
    """Return bounded literal mention tokens, not phone numbers embedded in prose."""
    return list(dict.fromkeys(re.findall(r'(?<![\w@])@([1-9][0-9]{5,19})(?![\w@])', text)))[:50]


@learning_activity.stage("load_context")
@bounded_graph_reads()
def context_for(owner, batch, extra_text="", *, work_graph=False, knowledge_only=False):
    """Bound related retrieval, including dismissed proposals and completed tasks."""
    import knowledge_review_focus

    query = _query(extra_text or " ".join(r["text"] for r in batch))
    identities = list({r["payload"].get("identity_id") for r in batch} - {None})
    reviewing = any(r.get("pending_claim") for r in batch)
    intake = knowledge_review_focus.intake_enabled() and not reviewing and graph_tasks.enabled()
    conversations = list({r["payload"].get("conversation_id") for r in batch} - {None})
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur,owner)
        anchors = [
            {"conversation_id": r["payload"].get("conversation_id"), "token": token}
            for r in batch if r["kind"] == "message"
            for token in whatsapp_mentions(r["text"])
            if r["payload"].get("conversation_id")
        ]
        identities_from = f"({graph_archive.IDENTITY_LOOKUP})" if graph_tasks.enabled() else graph_archive.IDENTITIES
        candidates = {}
        if anchors:
            learning_activity.execute(
                cur, "context_whatsapp_mentions",
                f"""WITH matches AS MATERIALIZED (
                    SELECT DISTINCT anchor.conversation_id,anchor.token,i.identity_id
                    FROM jsonb_to_recordset(%s) AS anchor(conversation_id text,token text)
                    JOIN messaging_conversations c ON c.conversation_id=anchor.conversation_id
                    JOIN messaging_accounts a ON a.account_id=c.account_id
                      AND a.user_email=%s AND a.provider='whatsapp'
                    CROSS JOIN LATERAL (
                        SELECT identity_id,external_id FROM messaging_identities
                        WHERE account_id=a.account_id
                          AND external_id IN (anchor.token||'@lid',anchor.token||'@s.whatsapp.net')
                        OFFSET 0
                    ) i
                    WHERE NOT EXISTS (SELECT FROM messaging_identity_mappings m
                        WHERE m.account_id=a.account_id AND m.conflicted AND i.external_id IN (m.lid,m.phone))
                )
                SELECT DISTINCT m.conversation_id,m.token,i.identity_id,i.contact_id,i.display_name,i.is_self
                FROM matches m CROSS JOIN LATERAL (
                    SELECT identity_id,contact_id,display_name,is_self FROM {identities_from} i
                    WHERE i.identity_id=m.identity_id OFFSET 0
                ) i""",
                (Jsonb(anchors), owner),
            )
            for candidate in cur.fetchall():
                candidates.setdefault((candidate["conversation_id"], candidate["token"]), []).append(dict(candidate))
        mentioned = {}
        for (_, token), matches in candidates.items():
            if len(matches) == 1:
                person = matches[0]
                if person['contact_id'] or person['is_self']:
                    mentioned.setdefault(person['identity_id'], set()).add('@' + token)
        learning_activity.execute(
            cur, "context_conversation_identities",
            f"""WITH wanted AS (
                SELECT unnest(%s::text[]) AS id
                UNION SELECT sender_identity_id FROM messaging_messages WHERE conversation_id=ANY(%s)
            )
            SELECT person.* FROM wanted w CROSS JOIN LATERAL (
                SELECT i.identity_id,i.contact_id,i.display_name,i.is_self
                FROM {identities_from} i JOIN messaging_accounts a USING(account_id)
                WHERE i.identity_id=w.id AND a.user_email=%s OFFSET 0
            ) person
            ORDER BY (person.identity_id=ANY(%s)) DESC LIMIT 150""",
            # For a saved claim, use speakers from the bounded evidence batch,
            # explicit mentions and graph endpoints. Avoid scanning every past
            # message in a group to discover unrelated participants.
            (identities, [] if reviewing or intake else conversations, owner, identities),
        )
        people = [dict(r) for r in cur.fetchall()]
        # Mention targets need not have sent a message in the conversation.
        by_id = {p['identity_id']: p for p in people}
        for matches in candidates.values():
            for person in matches:
                if person['identity_id'] in mentioned:
                    by_id.setdefault(person['identity_id'], {k: person[k] for k in
                        ('identity_id', 'contact_id', 'display_name', 'is_self')})
        people = list(by_id.values())
        for person in people:
            person['mention_tokens'] = sorted(mentioned.get(person['identity_id'], ()))
        # Keep the original speaker and competing candidates ahead of unrelated
        # participants even when a group exceeds the contact window.
        review_ids = {ref.removeprefix("contact:") for r in batch
                      for ref in r.get("pending_claim", {}).get("candidate_refs", [])}
        discovered = []
        owner_ids = None
        contact_proposals = None
        review_mentions = []
        source_roles = []
        if not extra_text and (reviewing or intake):
            import knowledge_naming
            import knowledge_review_people

            primaries = [r for r in batch if not r.get("supporting")]
            if intake:
                # Bound directory lookup to one cohort per batch. Graph expansions
                # for unresolved batch members run on their own review turn.
                if len(primaries) > 1:
                    import contact_names

                    words = set().union(*(knowledge_naming._words(r["text"]) for r in primaries))
                    review_ids.update(c["contact_id"] for c in contact_names.cohort(cur, owner, words))
                for primary in primaries:
                    mentions = knowledge_review_people.slack_links(cur, owner, primary)
                    actors = knowledge_naming.source_contacts(cur, owner, primary) if len(primaries) == 1 else []
                    review_ids.update(c["contact_id"] for c in actors)
                    review_ids.update(m["subject_ref"].removeprefix("contact:") for m in mentions
                                      if m["subject_ref"] != "self")
                    source_roles.append({
                        "ref": primary["ref"], "mentions": mentions,
                        "actors": [{"contact_ref": contact_ref(c["contact_id"]), "reasons": c["reasons"]}
                                   for c in actors],
                    })
            for source in batch:
                if source.get("pending_claim") and not source.get("confirmed_wait_ref"):
                    discovered.extend(knowledge_naming.review_contacts(cur, owner, source))
                if source.get("pending_claim") and graph_tasks.enabled():
                    review_mentions = knowledge_review_people.slack_links(cur, owner, source)
                    review_ids.update(
                        link["subject_ref"].removeprefix("contact:")
                        for link in review_mentions if link["subject_ref"] != "self"
                    )
                    if source["pending_claim"].get("reason") == "pending_contact":
                        contact_proposals = knowledge_review_people.proposal_states(cur, owner, source["source_id"])
            # Discover relationship edges from the owner even when the owner
            # is never named. Do not select one of several matching profiles.
            if graph_tasks.enabled():
                cur.execute("""SELECT contact_id FROM contacts c WHERE owner_email=%s
                    AND EXISTS (SELECT FROM unnest(c.emails) a WHERE lower(a)=lower(%s))
                    LIMIT 2""", (owner, owner))
                owner_ids = {r["contact_id"] for r in cur.fetchall()}
                if len(owner_ids) == 1:
                    review_ids.update(owner_ids)
            review_ids.update(c["contact_id"] for c in discovered)
            review_ids.update(p["contact_id"] for p in people
                              if p["identity_id"] in identities and p["contact_id"])
        answers = [r["confirmed_wait_ref"].removeprefix("contact:") for r in batch if r.get("confirmed_wait_ref")]
        review_ids.update(answers)
        contact_ids = list(
            (
                {r["contact_id"] for r in people}
                | {r["payload"].get("contact_id") for r in batch}
                | {ident for r in batch for ident in r["payload"].get("confirmed_contact_ids", [])}
                | review_ids
            )
            - {None}
        )
        learning_activity.execute(
            cur, "context_contacts",
            """SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, tags, comments FROM contacts
            WHERE owner_email=%s AND (
                contact_id = ANY(%s) OR to_tsvector('simple', display_name) @@ to_tsquery('simple', %s))
            ORDER BY (contact_id=ANY(%s)) DESC,(contact_id=ANY(%s)) DESC,
                (contact_id=ANY(%s)) DESC,contact_id LIMIT 40""",
            (owner, contact_ids, query, answers, list(review_ids), contact_ids),
        )
        contacts = [dict(r) for r in cur.fetchall()]
        endpoints = [c["contact_id"] for c in contacts]
        relationship_args = [endpoints, endpoints]
        relationships = f"""SELECT relationship_id,from_contact_id,to_contact_id,relationship_type,reciprocal_type
            FROM {graph_contacts.RELATIONSHIPS} WHERE from_contact_id=ANY(%s) OR to_contact_id=ANY(%s)
            ORDER BY relationship_id LIMIT 100"""
        if graph_tasks.enabled():
            visible = graph_associations.readable_links("""
                SELECT assertion_id,version,subject_id,object_id,qualifiers FROM graph_binary_heads
                WHERE subject_kind='contact' AND object_kind='contact' AND qualifiers ? 'relationship_id'
                  AND (qualifiers->>'from_contact_id'=ANY(%s) OR qualifiers->>'to_contact_id'=ANY(%s))
            """)
            order = "relationship_id"
            if knowledge_review_focus.intake_enabled() and review_ids:
                # Rank inside the readable result before LIMIT. A high-degree
                # owner should not crowd out links among actual participants.
                targets = sorted(review_ids - (owner_ids or set()))
                order = """((qualifiers->>'from_contact_id'=ANY(%s) AND qualifiers->>'to_contact_id'=ANY(%s))
                        OR (qualifiers->>'to_contact_id'=ANY(%s) AND qualifiers->>'from_contact_id'=ANY(%s))) DESC,
                    (qualifiers->>'from_contact_id'=ANY(%s) OR qualifiers->>'to_contact_id'=ANY(%s)) DESC,
                    relationship_id"""
                relationship_args.extend([targets, endpoints, targets, endpoints, targets, targets])
            relationships = f"""
                SELECT qualifiers->>'relationship_id' AS relationship_id,
                       qualifiers->>'from_contact_id' AS from_contact_id,
                       qualifiers->>'to_contact_id' AS to_contact_id,
                       qualifiers->>'relationship_type' AS relationship_type,
                       qualifiers->>'reciprocal_type' AS reciprocal_type
                FROM ({visible}) r ORDER BY {order} LIMIT 100"""
        learning_activity.execute(
            cur, "context_contact_relationships",
            relationships,
            tuple(relationship_args),
        )
        contact_relationships = [dict(r) for r in cur.fetchall()]
        related_contact_ids = list(
            {r[k] for r in contact_relationships for k in ("from_contact_id", "to_contact_id")}
        )
        if related_contact_ids:
            learning_activity.execute(
                cur, "context_relationship_contacts",
                """SELECT contact_id,display_name,aliases,birthday,birthday_month,birthday_day,tags,comments
                FROM contacts WHERE owner_email=%s AND contact_id=ANY(%s) ORDER BY contact_id LIMIT 100""",
                (owner, related_contact_ids),
            )
            contacts = list(
                {c["contact_id"]: c for c in contacts + [dict(r) for r in cur.fetchall()]}.values()
            )
            visible_endpoint_ids = {c["contact_id"] for c in contacts}
            contact_relationships = [
                edge for edge in contact_relationships
                if {edge["from_contact_id"], edge["to_contact_id"]} <= visible_endpoint_ids
            ]
        naming_options = []
        primary = [r for r in batch if not r.get("supporting")]
        if not extra_text and len(primary) == 1 and contacts:
            import knowledge_naming

            naming_options = knowledge_naming.choices(cur, owner, primary[0], contacts)
            if naming_options or primary[0].get("pending_claim") or intake:
                own = owner_ids
                if own is None:
                    cur.execute("""SELECT contact_id FROM contacts c WHERE contact_id=ANY(%s)
                        AND EXISTS (SELECT FROM unnest(c.emails) a WHERE lower(a)=lower(%s))""",
                        ([c["contact_id"] for c in contacts], owner))
                    own = {r["contact_id"] for r in cur.fetchall()}
                if len(own) == 1:
                    for c in contacts:
                        if c["contact_id"] in own:
                            c["is_owner"] = True
        subjects = ["identity:" + i for i in identities] + [contact_ref(c) for c in contact_ids] + ["self"]
        background = []
        review_extraction = graph_tasks.enabled() and reviewing and not extra_text
        if review_extraction:
            import knowledge_review_people

            # Extraction does not use a general knowledge search. Reconciliation
            # still retrieves existing facts using the proposed statement.
            refs = {contact_ref(c) for c in review_ids}
            refs.update("identity:" + p["identity_id"] for p in people if p.get("contact_id") in review_ids)
            background = knowledge_review_people.candidate_history(cur, owner, refs)
        elif graph_tasks.enabled():
            learning_activity.execute(
                cur, "context_graph_knowledge",
                """WITH matched AS MATERIALIZED (
                    SELECT k.knowledge_id,v.assertion_id,v.version AS graph_version,
                           (v.qualifiers->>'updated_at')::timestamptz AS updated_at
                    FROM graph_assertion_versions v JOIN graph_claim_keys k USING(assertion_id)
                    JOIN graph_scopes scope ON scope.scope_id=v.scope_id
                    WHERE scope.owner_email=%s AND v.shape='claim' AND NOT v.archived_snapshot
                      AND NOT EXISTS(SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)
                      AND v.replaced_at IS NULL AND (v.qualifiers->>'subject_ref'=ANY(%s)
                        OR to_tsvector('simple',v.qualifiers->>'statement') @@ to_tsquery('simple',%s))
                ), first_page AS MATERIALIZED (
                    SELECT * FROM matched ORDER BY updated_at DESC,assertion_id LIMIT 60
                ), admitted AS MATERIALIZED (
                    SELECT p.* FROM first_page p
                    JOIN graph_readable_roots(ARRAY(SELECT assertion_id FROM first_page)) v
                      ON v.node_id=p.assertion_id
                    WHERE graph_premises_current(p.assertion_id,p.graph_version)
                ), page AS MATERIALIZED (
                    SELECT * FROM admitted
                    UNION ALL (
                        SELECT * FROM (SELECT * FROM matched ORDER BY updated_at DESC,assertion_id OFFSET 60) rest
                        WHERE graph_can_read_nodes(ARRAY[assertion_id])
                          AND graph_premises_current(assertion_id,graph_version)
                        ORDER BY updated_at DESC,assertion_id LIMIT (SELECT 60-count(*) FROM admitted)
                    )
                )
                SELECT k.* FROM page p CROSS JOIN LATERAL (
                    SELECT * FROM graph_claim_rows WHERE knowledge_id=p.knowledge_id OFFSET 0
                ) k ORDER BY p.updated_at DESC,p.assertion_id""",
                (owner, subjects, query),
            )
        else:
            learning_activity.execute(
                cur, "context_knowledge",
                f"""SELECT k.* FROM {graph_knowledge.ITEMS} k
                WHERE user_email=%s AND (subject_ref=ANY(%s)
                    OR to_tsvector('simple',statement) @@ to_tsquery('simple',%s))
                ORDER BY updated_at DESC LIMIT 60""",
                (owner, subjects, query),
            )
        knowledge = [] if review_extraction else [dict(r) for r in cur.fetchall()]
        instructions = []
        if graph_tasks.enabled():
            import user_rules

            if rules := user_rules.learning_rules(cur, owner):
                instructions.append(rules)
        if knowledge_only:
            tasks = []
        elif graph_tasks.enabled():
            visible = graph_associations.readable_links("""
                    SELECT e.subject_id,e.object_id,e.assertion_id,e.version
                    FROM (SELECT DISTINCT unnest(%s::text[]) AS id) contact
                    JOIN graph_node_origins o ON o.relation='contacts' AND o.row_key=jsonb_build_array(contact.id)
                    CROSS JOIN LATERAL (
                        SELECT subject_id,object_id,assertion_id,version FROM graph_binary_heads
                        WHERE object_id=o.node_id AND predicate='TASK_CONTACT' OFFSET 0
                    ) e
            """)
            learning_activity.execute(
                cur, "context_graph_tasks",
                f"""WITH linked AS MATERIALIZED (
                    SELECT subject_id FROM ({visible}) links
                ), matches AS (
                    SELECT todo_id FROM todos WHERE learning_words @@ to_tsquery('simple',%s)
                        AND owner_email=%s
                    UNION SELECT todo_id FROM todos WHERE owner_email=%s AND status='pending' AND due_date<=CURRENT_DATE+14
                    UNION SELECT o.row_key->>0 FROM linked l JOIN graph_node_origins o
                        ON o.node_id=l.subject_id AND o.relation='todos'
                ), candidates AS MATERIALIZED (
                    SELECT o.node_id,t.todo_id,t.updated_at FROM matches JOIN todos t USING(todo_id)
                    JOIN graph_node_origins o ON o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
                    JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
                    WHERE (t.analysis_owner IS NULL OR t.analysis_owner=%s) AND s.owner_email=%s
                ) SELECT {intelligence_graph.TASK_FIELDS} FROM candidates c
                JOIN graph_readable_page(ARRAY(
                    SELECT node_id FROM candidates ORDER BY updated_at DESC,todo_id
                ),80) visible USING(node_id)
                JOIN todos t ON t.todo_id=c.todo_id
                ORDER BY t.updated_at DESC,t.todo_id""",
                (contact_ids, query, owner, owner, owner, owner),
            )
            tasks = intelligence_graph.task_assignments(cur, owner, cur.fetchall())
        else:
            learning_activity.execute(
                cur, "context_tasks",
                f"""SELECT t.* FROM {graph_projects.TASKS} t WHERE (analysis_owner IS NULL OR analysis_owner=%s)
                AND EXISTS (SELECT FROM {graph_projects.RECORDS} r
                    WHERE r.kind='task' AND r.record_id=t.todo_id AND (r.owner_email IS NULL OR r.owner_email=%s))
                AND (to_tsvector('simple',description) @@ to_tsquery('simple',%s)
                    OR (status='pending' AND due_date<=CURRENT_DATE+14)
                    OR todo_id IN (SELECT todo_id FROM {task_links.CONTACTS} WHERE contact_id=ANY(%s)))
                ORDER BY updated_at DESC LIMIT 80""",
                (owner, owner, query, contact_ids),
            )
            tasks = [dict(r) for r in cur.fetchall()]
        started = perf_counter()
        if knowledge_only:
            proposals = []
        elif graph_tasks.enabled():
            proposals = intelligence_graph.related_proposals(cur, owner, query, conversations)
        else:
            learning_activity.execute(
                cur, "context_proposals",
                f"""SELECT p.* FROM {graph_projects.PROPOSALS} p WHERE p.user_email=%s AND
                    (to_tsvector('simple', p.payload::text) @@ to_tsquery('simple', %s)
                     OR (p.kind IN ('task','project') AND p.status='pending' AND EXISTS (
                        SELECT FROM jsonb_array_elements(p.evidence) e
                        JOIN intelligence_sources s ON s.source_id=(e->>'source_id')::bigint
                        WHERE s.payload->>'conversation_id'=ANY(%s)
                          AND (s.owner_email IS NULL OR s.owner_email=p.user_email))))
                    ORDER BY p.created_at DESC LIMIT 60""",
                (owner, query, conversations),
            )
            proposals = [dict(r) for r in cur.fetchall()]
        if not knowledge_only:
            logger.info("[learning] proposal_context_loaded results=%d conversations=%d elapsed_ms=%.0f",
                    len(proposals), len(conversations), (perf_counter()-started)*1000)
        proposal_sources = list({e["source_id"] for p in proposals for e in p["evidence"]})
        request_sources = []
        if proposal_sources:
            learning_activity.execute(
                cur, "context_proposal_sources",
                """SELECT source_id,payload FROM intelligence_sources WHERE source_id=ANY(%s)
                   AND (owner_email IS NULL OR owner_email=%s)""", (proposal_sources, owner),
            )
            request_sources = cur.fetchall()
        for p in proposals:
            if p["kind"] == "task" and p["status"] == "pending":
                tasks.append(
                    {
                        "todo_id": p["proposal_id"],
                        "description": p["payload"]["statement"],
                        "status": "pending",
                        "created_at": p["created_at"],
                        "updated_at": p["created_at"],
                        "assignee_kind": p["payload"]["assignee_kind"],
                        "assignee_ref": p["payload"].get("assignee_ref"),
                        "intelligence_manual_at": None,
                        "is_proposal": True,
                        "request_evidence": p["evidence"],
                        "project_id": p["payload"].get("project_id"),
                        "requested_at": proposal_requested_at(cur, owner, p, request_sources),
                    }
                )
        source_records = []
        for row in batch:
            kind, record_id = row["kind"], row["entity_id"]
            if kind == "message":
                kind, record_id = "conversation", row["payload"].get("conversation_id")
            elif kind == "chat":
                kind, record_id = "thread", row["payload"].get("thread_id")
            source_records.append({"kind": kind, "record_id": record_id, "ref": row["ref"]})
        source_links = graph_projects.SCOPED_SOURCE_LINKS if graph_tasks.enabled() else f"""
            SELECT l.project_id,s.ref FROM {graph_projects.LINKS} l
            JOIN jsonb_to_recordset(%s) AS s(kind text,record_id text,ref text) USING(kind,record_id)
        """
        learning_activity.execute(
            cur, "context_projects",
            f"""WITH linked AS MATERIALIZED (
                SELECT project_id,array_agg(DISTINCT ref ORDER BY ref) AS linked_refs
                FROM ({source_links}) matched GROUP BY project_id
            ) SELECT p.project_id,p.title,p.goal,p.description,p.status,p.archived,p.version,linked.linked_refs,linked.project_id IS NOT NULL AS linked_source
            FROM intelligence_projects p LEFT JOIN linked USING(project_id)
            WHERE p.user_email=%s AND (linked.project_id IS NOT NULL OR p.project_id=ANY(%s) OR
                p.search_text @@ to_tsquery('simple',%s))
            ORDER BY linked_source DESC, ts_rank(p.search_text,to_tsquery('simple',%s)) DESC,created_at DESC LIMIT 30""",
            (Jsonb(source_records), owner, [t["project_id"] for t in tasks if t.get("project_id")], query, query),
        )
        projects = [dict(r) for r in cur.fetchall()]
        lookback = surrounding_messages(cur, owner, batch, utcnow())
        event_words = "learning_words" if graph_tasks.enabled() else "to_tsvector('simple', coalesce(title,'') || ' ' || coalesce(summary,''))"
        learning_activity.execute(
            cur, "context_events",
            f"""SELECT 'event' AS kind, id AS id, title, start_date AS record_date, left(summary, 1200) AS text FROM events
            WHERE NOT is_cancelled AND {event_words}
                @@ to_tsquery('simple', %s) LIMIT 8""",
            (query,),
        )
        related = [dict(r) for r in cur.fetchall()]
        document_words = "learning_words" if graph_tasks.enabled() else "to_tsvector('simple', title || ' ' || coalesce(content,''))"
        learning_activity.execute(
            cur, "context_documents",
            f"""SELECT 'document' AS kind, document_id AS id, title, left(content, 2000) AS text FROM documents
            WHERE {document_words}
                @@ to_tsquery('simple', %s) LIMIT 8""",
            (query,),
        )
        related += [dict(r) for r in cur.fetchall()]
        graph_sources = []
        message_links = []
        direct_conversations = []
        if work_graph and conversations:
            cur.execute(
                """SELECT c.conversation_id FROM messaging_conversations c
                   JOIN messaging_accounts a USING(account_id)
                   WHERE a.user_email=%s AND c.conversation_id=ANY(%s)
                   AND c.kind='direct' AND NOT c.analysis_excluded""",
                (owner, conversations),
            )
            direct_conversations = [r["conversation_id"] for r in cur.fetchall()]
        if work_graph:
            tasks, knowledge, related, graph_sources, message_links = intelligence_graph.expand(
                cur, owner, batch, query, projects, tasks, knowledge, people, lookback, related, _current, CHUNK_SIZE,
            )
    import knowledge as shared_knowledge

    entities = shared_knowledge.entities_for(
        owner, query=extra_text or " ".join(r["text"] for r in batch), limit=40
    )
    entities += [
        {
            "entity_ref": r["kind"] + ":" + r["id"],
            "kind": r["kind"],
            "label": r.get("title") or r["kind"].title(),
        }
        for r in related
    ]
    entities += [
        {"entity_ref": "project:" + p["project_id"], "kind": "project", "label": p["title"]}
        for p in projects
    ]
    with get_conn() as conn, conn.cursor() as cur:
        learning_activity.execute(
            cur, "context_places",
            "SELECT place_id,name FROM places WHERE to_tsvector('simple',COALESCE(name,'')) @@ to_tsquery('simple',%s) LIMIT 20",
            (query,),
        )
        entities += [
            {"entity_ref": "place:" + p["place_id"], "kind": "place", "label": p["name"]}
            for p in cur.fetchall()
        ]

    visible_ids = {c["contact_id"] for c in contacts}
    review_candidates = [
        {"contact_ref": contact_ref(c["contact_id"]), "reasons": c["reasons"]}
        for c in discovered
        if c["contact_id"] in visible_ids
    ]
    return {
        "entities": entities,
        "source_context": batch,
        "source_roles": source_roles,
        "naming_options": naming_options,
        **({"contact_proposals": contact_proposals} if contact_proposals is not None else {}),
        "review_mentions": [m for m in review_mentions if m["subject_ref"] == "self"
                            or m["subject_ref"].removeprefix("contact:") in visible_ids],
        "review_contacts": [c["contact_ref"] for c in review_candidates],
        "review_candidates": review_candidates,
        "review_background": background,
        "standing_instructions": instructions,
        "people": people,
        "contacts": contacts,
        "contact_relationships": contact_relationships,
        "knowledge": knowledge,
        "tasks": tasks,
        "proposals": proposals,
        "projects": projects,
        "lookback": lookback,
        "related": related,
        "graph_sources": graph_sources,
        "message_links": message_links,
        "direct_conversations": direct_conversations,
    }


def _same_message_instant(saved, current):
    """PostgreSQL serializes timestamptz using the reading session's time zone."""
    if saved == current:
        return True
    if not isinstance(saved, str) or not isinstance(current, str):
        return False
    try:
        left, right = datetime.fromisoformat(saved), datetime.fromisoformat(current)
    except ValueError:
        return False
    return left.tzinfo is not None and right.tzinfo is not None and left == right


def _current(cur, row, owner, *, lock=True):
    """Reject stale evidence and source deletions/monitoring changes during inference."""
    import knowledge

    current = knowledge.source_is_current(cur, row, owner, lock=lock)
    if current is not None:
        return current
    if graph_tasks.enabled() and row["kind"] == "message":
        cur.execute(messenger_reads.query(cur,owner,"""SELECT FROM @messages m JOIN graph_node_origins source
            ON source.relation='intelligence_sources' AND source.row_key=jsonb_build_array(%s::text)
            WHERE m.message_id=%s AND graph_can_read_nodes(ARRAY[source.node_id])"""),(row["source_id"],row["entity_id"]))
        if cur.fetchone() is None:
            return False
    if row["kind"] == "message":
        cur.execute(
            """SELECT intelligence_message_payload(m) AS payload
            FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
            JOIN messaging_conversations c USING(conversation_id, account_id)
            WHERE m.message_id = %s AND a.user_email = %s""" + (" FOR SHARE OF m, c" if lock else ""),
            (row["entity_id"], owner),
        )
    elif row["kind"] == "event" and "meeting" not in row["payload"]:
        # A legacy snapshot can still be current until the first material edit.
        # Compare the four original fields, including the instant across timezones.
        payload = row["payload"]
        title = payload.get("title") or ""
        summary = (payload.get("text") or "").removeprefix(title + "\n")
        cur.execute(
            r"""SELECT 1 FROM events s WHERE s.id=%s
            AND btrim(coalesce(s.title,''), E' \t\r\n') = %s
            AND btrim(replace(coalesce(s.summary,''), E'\r\n', E'\n'), E' \t\r\n') = %s
            AND s.start_date IS NOT DISTINCT FROM %s::timestamptz
            AND s.is_cancelled IS NOT DISTINCT FROM %s
            AND NOT EXISTS (SELECT FROM intelligence_sources newer WHERE newer.kind='event'
                AND newer.entity_id=s.id AND newer.source_id>%s AND newer.payload ? 'meeting')"""
            + (" FOR SHARE OF s" if lock else ""),
            (row["entity_id"], title.strip(" \t\r\n"), summary.replace("\r\n", "\n").strip(" \t\r\n"),
             payload.get("sent_at"), payload.get("deleted"), row["source_id"]),
        )
        return cur.fetchone() is not None
    else:
        table, ident, function = {
            "event": ("events", "id", "intelligence_event_payload"),
            "document": ("documents", "document_id", "intelligence_document_payload"),
        }[row["kind"]]
        cur.execute(
            f"SELECT md5({function}(s)::text) AS fingerprint, FALSE AS excluded FROM {table} s WHERE {ident} = %s"
            + (" FOR SHARE" if lock else ""),
            (row["entity_id"],),
        )
    current = cur.fetchone()
    if current and row["kind"] == "message":
        semantic_fields = {
            "text",
            "deleted",
            "outgoing",
            "forwarded",
            "identity_id",
            "conversation_id",
            "attachments",
        }
        return not current["payload"].get("excluded") and all(
            current["payload"].get(k) == row["payload"].get(k) for k in semantic_fields
        ) and all(
            _same_message_instant(row["payload"].get(k), current["payload"].get(k))
            for k in ("sent_at", "effective_at")
        )
    return bool(
        current and current["fingerprint"] == row["fingerprint"] and not current["excluded"]
    )


def evidence_for(finding, batch):
    from evidence_quotes import source_quote
    from learning_validation import reject

    refs = {r["ref"]: r for r in batch}
    evidence = finding.get("evidence")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
        reject("invalid_evidence", "invalid_evidence_count", finding=finding)
    result = []
    minimum_quote = 1 if finding.get("kind") in SHORT_REPLY_KINDS else MINIMUM_QUOTE
    for e in evidence:
        row = refs.get(e.get("ref"))
        quote = e.get("quote", "")
        exact_quote = source_quote(quote, row["text"]) if row else None
        reason = None
        if not row:
            reason = "unknown_source"
        elif not isinstance(quote, str) or not quote.strip():
            reason = "missing_quote"
        elif len(quote.strip()) < minimum_quote:
            reason = "quote_too_short"
        elif len(quote.strip()) > 1200:
            reason = "quote_too_long"
        elif exact_quote is None:
            reason = "non_exact_quote"
        elif not minimum_quote <= len(exact_quote.strip()) <= 1200:
            reason = "normalized_quote_length"
        if reason:
            reject(
                "invalid_evidence", reason, finding=finding, citation=e,
                quote_chars=len(quote.strip()) if isinstance(quote, str) else 0,
                minimum_chars=minimum_quote, allowed_refs=list(refs),
                source_text=row["text"] if row else None,
            )
        if is_app_generated(row):
            reject("invalid_evidence", "app_generated_source", citation=e, finding=finding)
        if row["payload"].get("deleted") or row["payload"].get("excluded"):
            reject("invalid_evidence", "excluded_source", citation=e, finding=finding)
        result.append(
            {
                "source_id": row["source_id"],
                "part": row["part"],
                "quote": exact_quote,
                "kind": row["kind"],
                "entity_id": row["entity_id"],
                "sent_at": row["payload"].get("sent_at"),
                "effective_at": row["payload"].get("effective_at"),
            }
        )
    return result


def validate_findings(result, batch, context, *, knowledge_only=False):
    findings = result.get("findings")
    if not isinstance(findings, list) or len(findings) > MAX_FINDINGS:
        raise ValueError("invalid_analysis")
    subjects = {"self", "general"}
    subjects.update("identity:" + p["identity_id"] for p in context["people"])
    subjects.update(contact_ref(p["contact_id"]) for p in context["contacts"])
    known_tasks = {t["todo_id"]: t for t in context["tasks"]}
    known_knowledge = {k["knowledge_id"]: k for k in context["knowledge"]}
    projects = {p["project_id"]: p for p in context["projects"]}
    refs = {(r["source_id"], r["part"]): r for r in batch}
    validated = []
    for f in findings:
        f = normalize_finding(f, context)
        if f.get("kind") not in {
            "knowledge",
            "task",
            "event",
            "project",
            "project_link",
            "task_change",
            "complete",
            "contact_change",
        }:
            raise ValueError("invalid_kind")
        e = evidence_for(f, batch)
        if f["kind"] not in {"knowledge", "contact_change"} and (
            knowledge_only or not any(refs[x["source_id"], x["part"]]["actionable"] for x in e)
        ):
            # Old imports are valid knowledge evidence but never actionable work.
            continue
        if f["kind"] == "event":
            # Event proposals represent the owner's attendance. Host/addressee IDs are
            # never task assignees. Independent RSVP review verifies the owner attended or agreed.
            f = {**f, "subject_ref": "self", "assignee_kind": "user", "assignee_ref": None, "due_date": None}
        if f.get("subject_ref") not in subjects and f["kind"] != "knowledge":
            from learning_validation import reject

            reject(
                "invalid_subject", "unknown_subject_ref", finding=f, allowed_refs=sorted(subjects)
            )
        if not isinstance(f.get("statement"), str) or not 3 <= len(f["statement"]) <= 2000:
            raise ValueError("invalid_statement")
        if f["kind"] == "contact_change":
            import contact_learning

            validated.append({**contact_learning.validate(f, context, e), "evidence": e})
            continue
        if f["kind"] == "event" and f.get("existing_id"):
            continue
        if f["kind"] == "project" and (f.get("project_id") or f.get("existing_id")):
            from learning_validation import reject

            reject(
                "invalid_project",
                "A new project must have null project_id and existing_id. "
                "For a source about an existing project use project_link with the supplied project_id "
                "and null existing_id, citing what connects the record to its goal.",
                finding=f,
            )
        if project_id := f.get("project_id"):
            keeps_primary = (
                f["kind"] == "task_change"
                and known_tasks.get(f.get("existing_id"), {}).get("project_id") == project_id
            )
            if project_id not in projects or (
                projects[project_id].get("archived") and not keeps_primary
            ):
                raise ValueError("invalid_project")
            if (
                projects[project_id].get("status") in {"done", "cancelled"}
                and f["kind"] in {"project_link", "task", "task_change"}
                and not keeps_primary
            ):
                continue
        if f["kind"] == "project_link":
            if not project_id or f.get("existing_id"):
                raise ValueError("invalid_project")
            if f.get("confidence") != "high" or not (f.get("reason") or "").strip():
                continue
            target = project_store.cited_target([refs[item["source_id"],item["part"]] for item in e])
            if not target or not all(refs[item["source_id"],item["part"]]["actionable"] for item in e):
                continue
            kind, record_id = target
            f = {
                **f,
                "record_kind": kind,
                "record_id": record_id,
                "project_version": projects[project_id]["version"],
            }
        if f.get("existing_id"):
            existing = known_knowledge if f["kind"] == "knowledge" else known_tasks
            if f["existing_id"] not in existing:
                raise ValueError("invalid_target")
            if f["kind"] == "task":
                continue
        if f["kind"] in {"complete", "task_change"} and f.get("existing_id") not in known_tasks:
            raise ValueError("invalid_target")
        if f["kind"] == "task_change" and known_tasks[f["existing_id"]].get("is_proposal"):
            continue
        if f["kind"] == "knowledge":
            import knowledge

            if candidates := knowledge.ambiguous_candidates(f, context, e):
                primary = {r["ref"] for r in batch if not r.get("supporting")}
                citations = [x["ref"] for x in f["evidence"]]
                if anchor := next((ref for ref in citations if ref in primary), None):
                    context.setdefault("deferred_claims", []).append({
                        "ref": anchor, "statement": f["statement"][:400],
                        "reason": "ambiguous_person", "missing": "Which contact does the shared name refer to?",
                        "candidate_refs": candidates, "supporting_refs": [r for r in citations if r != anchor],
                    })
                continue
            f = {**f, **knowledge.validate_entities(f, context, e)}
            labels = knowledge_prose.context_labels(context)
            labels.update({entity["entity_ref"]: entity["label"] for entity in f["entity_records"]})
            f["statement"] = knowledge_prose.clean(f["statement"], labels)
            if not 3 <= len(f["statement"]) <= 2000:
                raise ValueError("invalid_statement")
            if f.get("inference_reason"):
                f["inference_reason"] = knowledge_prose.clean(f["inference_reason"], labels)
            if f.get("inferred") and not f.get("inference_reason"):
                raise ValueError("invalid_analysis")
            if f.get("category", "general") not in knowledge.CATEGORIES:
                raise ValueError("invalid_analysis")
            if f.get("status") not in {"current", "historical", "uncertain", "conflicted"}:
                raise ValueError("invalid_knowledge_status")
            if not isinstance(f.get("predicate"), str) or not re.fullmatch(
                r"[a-z0-9_.-]{1,100}", f["predicate"]
            ):
                raise ValueError("invalid_predicate")
            for boundary in ("valid_from", "valid_until"):
                if f.get(boundary) and datetime.fromisoformat(f[boundary]).tzinfo is None:
                    raise ValueError("missing_applicability_timezone")
        if f.get("assignee_kind") not in {"user", "contact", "identity", "unknown"}:
            raise ValueError("invalid_assignee")
        if (
            f["assignee_kind"] in {"contact", "identity"}
            and f"{f['assignee_kind']}:{f.get('assignee_ref')}" not in subjects
        ):
            raise ValueError("invalid_assignee")
        if f.get("due_date"):
            from datetime import date

            date.fromisoformat(f["due_date"])
        validated.append({**f, "evidence": e})
    return validated


@learning_activity.stage("commit_batch")
def apply_batch(owner, run, batch, context, findings, *, review=False, advance_review=False, finish_review=True):
    """Commit findings and receipts together, guarded by the claimed run lease."""
    counts = dict.fromkeys(
        (
            "parts_processed",
            "facts_created",
            "facts_updated",
            "facts_supported",
            "facts_protected",
            "proposals_created",
            "tasks_completed",
            "document_completions_observed",
            "proposals_expired",
            "proposals_suppressed",
            "findings_skipped",
            "contact_changes_applied",
            "contact_changes_supported",
        ),
        0,
    )
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur,owner)
        cur.execute(
            """SELECT 1 FROM intelligence_runs WHERE run_id = %s AND user_email = %s
            AND lease_token = %s AND lease_until > NOW() FOR UPDATE""",
            (run["run_id"], owner, run["lease_token"]),
        )
        if not cur.fetchone():
            raise ValueError("lease_expired")
        cur.execute("SELECT set_config('brain.intelligence_write', 'on', TRUE)")
        evidence_rows = context.get("graph_sources", []) + batch
        cited_ids = {
            e["source_id"] for f in findings for e in f["evidence"] + f.get("review_evidence", [])
        }
        with learning_activity.stage("commit_check_evidence"):
            current = {r["source_id"] for r in evidence_rows if r["source_id"] in cited_ids and _current(cur, r, owner)}
            if findings and context.get("source_roles"):
                import knowledge_review_people

                knowledge_review_people.check_intake(cur, owner, batch, context)
        tasks = {t["todo_id"]: t for t in context.get("tasks", [])}
        for f in findings:
            if any(e["source_id"] not in current for e in f["evidence"] + f.get("review_evidence", [])):
                counts["findings_skipped"] += 1
                continue
            if f["kind"] == "knowledge":
                outcome = _save_knowledge(cur, owner, f)
            elif f["kind"] == "contact_change":
                import contact_learning

                outcome = contact_learning.save(cur, owner, f)
            elif f["kind"] == "complete":
                outcome = _complete_task(
                    cur, owner, f, tasks[f["existing_id"]], evidence_rows, context, cutoff=run.get("cutoff")
                )
            elif f.get("work_basis") in {"resolved", "cancelled"}:
                request_ids = {e["source_id"] for e in f["evidence"]}
                requests = [r for r in evidence_rows if r["source_id"] in request_ids]
                if work_resolution.proposal_proof(cur, owner, f, evidence_rows, requests):
                    outcome = "proposals_suppressed"
                else:
                    # An unproved resolution is never grounds to persist unreviewed work.
                    outcome = "findings_skipped"
            elif f["kind"] == "task" and (
                resolution_is_current(cur, owner, f, batch)
                or work_resolution.proposal_proof(cur, owner, f, evidence_rows, batch)
            ):
                outcome = "proposals_suppressed"
            else:
                outcome = _save_proposal(cur, owner, f)
            if (
                outcome != "proposals_created"
                and f["kind"] == "task"
                and f.get("work_basis") in {"owner_task", "tracked_dependency"}
            ):
                work_feedback.record(cur, owner, None, "filtered", f.get("_work_prediction"))
            counts[outcome or "findings_skipped"] += 1
        for trace in context.get("filtered_work_predictions", []):
            work_feedback.record(cur, owner, None, "filtered", trace)
        import knowledge_waits

        claims = context.get("deferred_claims", [])
        for ref in dict.fromkeys(c["ref"] for c in claims):
            row = next((r for r in batch if r["ref"] == ref), None)
            if row and _current(cur, row, owner):
                cur.execute(
                    """INSERT INTO knowledge_learning(user_email,source_id,part,status,historical)
                    VALUES(%s,%s,%s,'deferred',TRUE) ON CONFLICT(user_email,source_id,part)
                    DO UPDATE SET status='deferred',next_attempt_at=NOW()
                    WHERE knowledge_learning.status IN ('done','deferred') RETURNING *""",
                    (owner, row["source_id"], row["part"]),
                )
                if job := cur.fetchone():
                    knowledge_waits.register(
                        cur, {**job, "started_at": run.get("cutoff")}, claims,
                        [r["ref"] for r in batch], changed=counts["contact_changes_applied"],
                    )
        for r in batch:
            cur.execute(
                """DELETE FROM intelligence_failures WHERE user_email=%s AND source_id=%s
                AND part=%s AND review=%s""",
                (owner, r["source_id"], r["part"], review),
            )
            if review:
                continue
            cur.execute(
                """INSERT INTO intelligence_processed(user_email, source_id, part)
                VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
                (owner, r["source_id"], r["part"]),
            )
            counts["parts_processed"] += cur.rowcount
        cur.execute(
            f"""UPDATE intelligence_runs SET batches = batches + 1,
            lease_until = NOW() + {LEASE_INTERVAL_SQL}, reviewed=reviewed OR %s WHERE run_id = %s""",
            (review and finish_review and not advance_review, run["run_id"]),
        )
        if advance_review and batch:
            if review and graph_tasks.enabled():
                # Do not create an extraction receipt or change processed_at.
                cur.execute(
                    """UPDATE intelligence_processed SET reviewed_through=%s
                    WHERE user_email=%s AND part=0 AND source_id=ANY(%s)
                      AND skip_reason IS NULL AND (reviewed_through IS NULL OR reviewed_through<%s)""",
                    (run["cutoff"], owner, [r["source_id"] for r in batch], run["cutoff"]),
                )
            cur.execute(
                "UPDATE intelligence_runs SET review_cursor=GREATEST(review_cursor,%s) WHERE run_id=%s",
                (max(r["source_id"] for r in batch), run["run_id"]),
            )
        with learning_activity.stage("commit_transaction"):
            conn.commit()
    # Emit success only after commit; no owner, source IDs, predicates or content.
    logger.info(
        "[intelligence] batch_committed mode=%s cutoff=%s review=%s source_parts=%d messages_seen=%d findings=%d %s",
        "history" if run.get("knowledge_only") else "scheduled",
        run.get("cutoff"),
        review,
        len(batch),
        len({r["source_id"] for r in batch if r["kind"] == "message"}),
        len(findings),
        " ".join(f"{name}={value}" for name, value in counts.items()),
    )
    return counts


def defer_batch(owner, run, batch, code, *, review=False, details=None, split_size=None, transient=False):
    """Retain failed work. Narrowed batches and transient waits preserve their retry budget."""
    preserve_attempts = bool(split_size or transient)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT 1 FROM intelligence_runs WHERE run_id=%s AND user_email=%s
            AND lease_token=%s AND lease_until > NOW() FOR UPDATE""",
            (run["run_id"], owner, run["lease_token"]),
        )
        if not cur.fetchone():
            raise ValueError("lease_expired")
        for row in batch:
            cur.execute(
                """INSERT INTO intelligence_failures
                (user_email, source_id, part, review, knowledge_only, error_code, next_attempt_at,
                    attempts,batch_limit,error_details,failed_at)
                VALUES (%s,%s,%s,%s,%s,%s,NOW() + make_interval(secs => %s),%s,%s,%s,NOW())
                ON CONFLICT (user_email,source_id,part,review) DO UPDATE SET
                    attempts=CASE WHEN %s THEN intelligence_failures.attempts
                        ELSE LEAST(3,intelligence_failures.attempts+1) END,
                    batch_limit=LEAST(intelligence_failures.batch_limit,EXCLUDED.batch_limit),
                    error_code=EXCLUDED.error_code,
                    error_details=EXCLUDED.error_details,failed_at=NOW(),
                    next_attempt_at=CASE WHEN NOT %s AND intelligence_failures.attempts >= 2 THEN NULL
                        ELSE EXCLUDED.next_attempt_at END""",
                (owner, row["source_id"], row["part"], review, run["knowledge_only"], code,
                 1 if split_size and not transient else 300, 0 if preserve_attempts else 1,
                 split_size or BATCH_SIZE, json_value(details or {}), preserve_attempts, preserve_attempts),
            )
        conn.commit()


def retry_failures(owner):
    """Replay outstanding scheduled work only. Knowledge history has its own queue."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""UPDATE intelligence_failures f SET attempts=0,next_attempt_at=NOW(),batch_limit=1
            WHERE f.user_email=%s AND NOT f.knowledge_only AND {outstanding_failure_sql()}""",
            (owner,),
        )
        count = cur.rowcount
        if not count:
            return 0
        cur.execute(
            f"""UPDATE intelligence_runs r SET status='pending',next_attempt_at=NOW()
            WHERE r.status IN ('failed','succeeded') AND r.run_id IN (
                SELECT DISTINCT ON (x.knowledge_only) x.run_id FROM intelligence_runs x
                WHERE x.user_email=%s AND NOT x.knowledge_only AND EXISTS (
                    SELECT 1 FROM intelligence_failures f JOIN intelligence_sources s USING(source_id)
                    WHERE f.user_email=x.user_email AND f.knowledge_only=x.knowledge_only AND s.observed_at<=x.cutoff
                      AND {outstanding_failure_sql()})
                ORDER BY x.knowledge_only,x.cutoff DESC,x.run_id)""",
            (owner,),
        )
        conn.commit()
        return count


@learning_activity.stage("commit_knowledge")
def _save_knowledge(cur, owner, f):
    import knowledge

    # Serialize writes from scheduled analysis, chat learning and manual corrections.
    learning_activity.execute(cur, "knowledge_lock", "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("knowledge:" + owner,))
    if graph_tasks.enabled():
        import graph_knowledge
        outcome = graph_knowledge.save(cur, owner, f)
    else:
        outcome = _save_knowledge_base(cur, owner, f)
        knowledge.decorate(cur, owner, f, outcome)
    if outcome in {"facts_created", "facts_updated", "facts_supported"}:
        import intelligence_followup
        import knowledge_waits

        knowledge_waits.signal(cur, owner, [f["subject_ref"], *f.get("related_subjects", [])], f["evidence"])
        if outcome != "facts_supported" and f.get("status") == "current":
            intelligence_followup.signal(
                cur, owner, [f["subject_ref"], *f.get("related_subjects", [])],
                knowledge_id=f.get("existing_id") or key(owner, f["subject_ref"], f["predicate"]),
            )
    return outcome


def _save_knowledge_base(cur, owner, f):
    ident = f.get("existing_id") or key(owner, f["subject_ref"], f["predicate"])
    cur.execute(
        """SELECT * FROM intelligence_knowledge WHERE user_email = %s
        AND ((%s::text IS NOT NULL AND knowledge_id = %s) OR (%s::text IS NULL AND subject_ref = %s AND predicate = %s)) FOR UPDATE""",
        (
            owner,
            f.get("existing_id"),
            ident,
            f.get("existing_id"),
            f["subject_ref"],
            f["predicate"],
        ),
    )
    old = cur.fetchone()
    import knowledge

    if not knowledge.permits_relearning(old, f["evidence"]):
        return "facts_protected"
    if old and old.get("legacy_fact_id") and not old["manual"]:
        # Reclassification may improve links without rewriting an imported current
        # statement from older evidence. Observation time is not applicability time.
        dates = [datetime.fromisoformat(e["sent_at"]) for e in f["evidence"] if e.get("sent_at")]
        if not dates or max(dates) <= old["updated_at"]:
            f = {**f, "statement": old["statement"], "status": old["status"]}
    if (
        old
        and old.get("legacy_fact_id")
        and not old["manual"]
        and old["subject_ref"] != f["subject_ref"]
    ):
        cur.execute(
            "INSERT INTO intelligence_knowledge_revisions(knowledge_id,snapshot) VALUES(%s,%s)",
            (old["knowledge_id"], json_value(dict(old))),
        )
        cur.execute(
            "UPDATE intelligence_knowledge SET subject_ref=%s,predicate=%s WHERE knowledge_id=%s",
            (f["subject_ref"], f["predicate"], old["knowledge_id"]),
        )
        old = {**old, "subject_ref": f["subject_ref"]}
    if old and (
        (old["manual"] and not old.get("deleted_at")) or old["subject_ref"] != f["subject_ref"]
    ):
        return "facts_protected"
    if old and old["status"] == "current" and f["status"] in {"uncertain", "historical"}:
        # A possible future change or a historical statement cannot replace a
        # settled current fact, even when it was mentioned more recently.
        return _save_knowledge(
            cur,
            owner,
            {**f, "existing_id": None, "predicate": f["predicate"][:85] + "." + f["status"]},
        )
    if old:
        ident = old["knowledge_id"]
        cur.execute(
            "INSERT INTO intelligence_knowledge_revisions(knowledge_id, snapshot) VALUES (%s, %s)",
            (ident, json_value(dict(old))),
        )
        evidence = (old["evidence"] + f["evidence"])[-64:]
        # Backlog imports and delayed old messages cannot silently roll current
        # knowledge back. Keep their evidence/revision without replacing it.
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        newest_old = max(
            (datetime.fromisoformat(e["sent_at"]) for e in old["evidence"] if e.get("sent_at")),
            default=earliest,
        )
        newest_new = max(
            (datetime.fromisoformat(e["sent_at"]) for e in f["evidence"] if e.get("sent_at")),
            default=earliest,
        )
        if newest_new < newest_old and not f.get("user_confirmed"):
            cur.execute(
                """INSERT INTO intelligence_knowledge_revisions(knowledge_id, snapshot)
                VALUES (%s,%s)""",
                (ident, json_value({**f, "status": "historical"})),
            )
            cur.execute(
                "UPDATE intelligence_knowledge SET evidence=%s WHERE knowledge_id=%s",
                (Jsonb(evidence), ident),
            )
            return "facts_supported"
        cur.execute(
            """UPDATE intelligence_knowledge SET statement = %s, status = %s,
            applicable_at = %s, valid_from=%s, valid_until=%s, evidence = %s, embedding=NULL,
            manual=CASE WHEN deleted_at IS NOT NULL THEN FALSE ELSE manual END,
            deleted_at=NULL, updated_at = NOW() WHERE knowledge_id = %s""",
            (
                f["statement"],
                f["status"],
                f.get("applicable_at"),
                f.get("valid_from"),
                f.get("valid_until"),
                Jsonb(evidence),
                ident,
            ),
        )
        return "facts_updated"
    else:
        cur.execute(
            """INSERT INTO intelligence_knowledge(knowledge_id, user_email, subject_ref,
            predicate, statement, status, applicable_at, valid_from, valid_until, context, evidence)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                ident,
                owner,
                f["subject_ref"],
                f["predicate"],
                f["statement"],
                f["status"],
                f.get("applicable_at"),
                f.get("valid_from"),
                f.get("valid_until"),
                f.get("context", "unclassified"),
                Jsonb(f["evidence"]),
            ),
        )
        return "facts_created"


def _project_accepts_work(cur, owner, finding):
    """Allow edits to an existing primary assignment after the project closes."""
    cur.execute(
        f"""SELECT 1 FROM intelligence_projects p WHERE p.project_id=%s AND p.user_email=%s
        AND ((NOT p.archived AND p.status IN ('planned','ongoing')) OR (%s AND EXISTS (
            SELECT 1 FROM {graph_projects.MEMBERS} m WHERE m.kind='task' AND m.record_id=%s AND m.project_id=p.project_id))) FOR SHARE OF p""",
        (
            finding["project_id"],
            owner,
            finding["kind"] == "task_change",
            finding.get("existing_id"),
        ),
    )
    return cur.fetchone() is not None


def _save_proposal(cur, owner, f, *, replaces=None):
    # Semantic reconciliation happens before this controller-derived replay key.
    # An unchanged dismissed proposal must never resurface on a later run.
    if f["kind"] in {"task", "event"}:
        expected = {
            "user": "owner_task",
            "identity": "tracked_dependency",
            "contact": "tracked_dependency",
        }.get(f["assignee_kind"])
        if f["kind"] == "event":
            expected = "event" if f["assignee_kind"] == "user" else None
        if not expected or f.get("work_basis") != expected or not f.get("review_evidence"):
            return "findings_skipped"
    if f["kind"] == "event" and intelligence_events.matching_event(
        cur, f["statement"], f.get("event_date"), f.get("event_time")
    ):
        return "proposals_suppressed"
    if f["kind"] == "project" and project_store.matching_title(cur, owner, f["statement"]):
        return "proposals_suppressed"
    if (
        f["kind"] in {"task", "event", "task_change"}
        and f.get("project_id")
        and not _project_accepts_work(cur, owner, f)
    ):
        return "proposals_suppressed"
    dedupe = key(
        f["kind"],
        f["subject_ref"],
        re.sub(r"\W+", " ", f["statement"].casefold()).strip(),
        f.get("existing_id"),
        f.get("assignee_ref"),
        f.get("assignee_kind"),
        f.get("due_date"),
        f.get("project_id"),
        f.get("requested_status"),
        *([f.get("event_date"), f.get("event_time")] if f["kind"] == "event" else []),
    )
    if f["kind"] == "event":
        dedupe = key(
            "event",
            re.sub(r"\W+", " ", f["statement"].casefold()).strip(),
            f.get("event_date") or sorted(e["source_id"] for e in f["evidence"]),
            f.get("event_time"),
        )
    if f["kind"] == "project_link":
        cur.execute(
            f"""SELECT p.title,r.title AS record_title FROM intelligence_projects p
            JOIN {graph_projects.RECORDS} r ON r.kind=%s AND r.record_id=%s
            AND (r.owner_email IS NULL OR r.owner_email=p.user_email)
            WHERE p.user_email=%s AND p.project_id=%s AND NOT p.archived AND p.status IN ('planned','ongoing') AND p.version=%s
            AND NOT EXISTS (SELECT 1 FROM {graph_projects.MEMBERS} m WHERE m.project_id=p.project_id
                AND m.kind=r.kind AND m.record_id=r.record_id)""",
            (f["record_kind"], f["record_id"], owner, f["project_id"], f["project_version"]),
        )
        row = cur.fetchone()
        if not row:
            return "proposals_suppressed"
        f = {**f, "statement": f"Link {row['record_title']} to {row['title']}"}
        dedupe = key(
            "project_link",
            f["project_id"],
            f["project_version"],
            f["record_kind"],
            f["record_id"],
            sorted({e["source_id"] for e in f["evidence"]}),
        )
        learning_activity.execute(
            cur, "proposal_check_existing_link",
            f"""SELECT v.proposal_id, v.payload, v.evidence FROM {graph_projects.PENDING_PROPOSALS}
            WHERE v.user_email=%s AND v.kind='project_link'
            AND v.payload->>'project_id'=%s AND v.payload->>'record_kind'=%s AND v.payload->>'record_id'=%s
            FOR UPDATE OF locked""",
            (owner, f["project_id"], f["record_kind"], f["record_id"]),
        )
        pending = cur.fetchone()
        if pending:
            # Several messages can independently establish the same conversation link.
            # Keep the first review while its project and cited revisions remain current.
            ids = {e["source_id"] for e in pending["evidence"]}
            cur.execute(
                """SELECT * FROM intelligence_sources WHERE source_id=ANY(%s)
                AND (owner_email IS NULL OR owner_email=%s)""",
                (list(ids), owner),
            )
            sources = cur.fetchall()
            if (
                pending["payload"]["project_version"] == f["project_version"]
                and len(sources) == len(ids)
                and all(_current(cur, s, owner) for s in sources)
            ):
                return "proposals_suppressed"
            cur.execute(
                f"UPDATE {graph_projects.PROPOSALS} SET status='expired',resolved_at=NOW() WHERE proposal_id=%s",
                (pending["proposal_id"],),
            )
    proposal_id = proposal_revision_id(cur, owner, dedupe, replaces)
    learning_activity.execute(
        cur, "proposal_insert",
        f"""INSERT INTO {graph_projects.PROPOSALS}(proposal_id, user_email, kind, dedupe_key,
        payload, evidence, reason,work_reviewed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN NOW() END)
        ON CONFLICT DO NOTHING""",
        (
            proposal_id,
            owner,
            f["kind"],
            dedupe,
            Jsonb({k: v for k, v in f.items() if k not in {"evidence", "verified_resolution", "document_resolution", "_work_prediction"}}),
            Jsonb(f["evidence"]),
            f.get("reason", ""),
            bool(f.get("work_basis")),
        ),
    )
    if not cur.rowcount:
        return None
    if f["kind"] in feedback.PROPOSALS:
        feedback.origin(cur, owner, proposal_id)
    if f["kind"] == "task":
        work_feedback.record(cur, owner, proposal_id, "initial", f.get("_work_prediction"))
    if f["kind"] in {"task", "event"}:
        import intelligence_followup

        intelligence_followup.register(cur, owner, proposal_id, f, f["evidence"])
    return "proposals_created"


def proposal_revision_id(cur, owner, dedupe, replaces):
    if replaces:
        # Release only the expired predecessor's dedupe slot. Its ID and
        # evidence remain in the audit history, and other receipts still win.
        cur.execute(
            """UPDATE intelligence_proposals SET dedupe_key=%s
               WHERE user_email=%s AND proposal_id=%s AND status='expired' AND dedupe_key=%s""",
            ("superseded:" + replaces, owner, replaces, dedupe),
        )
        return "intel_" + key(owner, dedupe, replaces)
    return "intel_" + key(owner, dedupe)


def _complete_task(cur, owner, f, task, batch, _context, *, cutoff=None):
    """Require explicit completion, an actor match and a fresh task version."""
    if not f.get("explicit_completion") or not f.get("verified_completion"):
        return
    refs = {(r["source_id"],r["part"]): r for r in batch}
    boundary = task["created_at"]
    if task.get("is_proposal"):
        cur.execute(f"""SELECT v.evidence,v.created_at FROM {graph_projects.PENDING_PROPOSALS}
            WHERE v.proposal_id=%s AND v.user_email=%s
            AND v.created_at=%s FOR UPDATE OF locked""", (task["todo_id"], owner, task["created_at"]))
        proposal = cur.fetchone()
        if not proposal:
            return
        boundary = proposal_requested_at(cur, owner, proposal)
    matching = []
    for e in f["evidence"]:
        row = refs[e["source_id"], e["part"]]
        p = row["payload"]
        if (
            f.get("document_review")
            and row["kind"] == "document"
            and row["actionable"]
            and p.get("sent_at")
        ):
            stamp = datetime.fromisoformat(p["sent_at"])
            if (
                not work_resolution.later(stamp, [boundary], now=utcnow())
                or (task.get("intelligence_manual_at") and stamp <= task["intelligence_manual_at"])
            ):
                continue
            cur.execute(
                f"""SELECT 1 FROM {graph_projects.LINKS} l JOIN intelligence_projects p USING(project_id)
                WHERE EXISTS (SELECT FROM {graph_projects.MEMBERS} m WHERE m.kind='task' AND m.record_id=%s AND m.project_id=p.project_id) AND l.document_id=%s AND p.user_email=%s FOR SHARE OF p""",
                (task["todo_id"], row["entity_id"], owner),
            )
            if cur.fetchone():
                matching.append(e)
            continue
        if row["kind"] != "message" or not row["actionable"] or p.get("forwarded", True):
            continue
        matches = actor_matches(cur, task, {"outgoing": p.get("outgoing"), "sender_identity_id": p.get("identity_id")})
        if matches and work_resolution.later(p.get("sent_at"), [boundary], now=cutoff or utcnow()):
            # A manual reopening/edit after this evidence takes precedence.
            if (
                not task.get("intelligence_manual_at")
                or datetime.fromisoformat(p["sent_at"]) > task["intelligence_manual_at"]
            ):
                matching.append(e)
    if not matching:
        return
    if (
        f.get("document_review")
        and not task.get("is_proposal")
        and os.getenv("INTELLIGENCE_DOCUMENT_COMPLETION_MODE", "shadow") != "apply"
    ):
        return "document_completions_observed"
    if task.get("is_proposal"):
        cur.execute(
            f"""UPDATE {graph_projects.PROPOSALS} SET status='expired', resolved_at=NOW(),
            resolution_evidence=%s WHERE user_email=%s AND proposal_id=%s
            AND status='pending' AND created_at=%s""",
            (Jsonb(matching), owner, task["todo_id"], task["created_at"]),
        )
        return "proposals_expired" if cur.rowcount else None
    cur.execute(
        """UPDATE todos SET status = 'completed', updated_at = NOW()
        WHERE todo_id = %s AND status = 'pending' AND updated_at = %s
            AND intelligence_manual_at IS NOT DISTINCT FROM %s
            AND (analysis_owner IS NULL OR analysis_owner = %s)""",
        (task["todo_id"], task["updated_at"], task.get("intelligence_manual_at"), owner),
    )
    if cur.rowcount:
        if graph_tasks.enabled():
            graph_tasks.bind(cur,owner)
            cur.execute("SELECT graph_add_task_action(%s,'completed',%s)",(task["todo_id"],Jsonb(matching)))
        else:
            cur.execute(
                """INSERT INTO intelligence_task_evidence(todo_id, user_email, action, evidence)
                VALUES (%s,%s,'completed',%s)""",
                (task["todo_id"], owner, Jsonb(matching)),
            )
        return "tasks_completed"


def list_proposals(owner):
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        return [
            {
                **dict(r),
                "feedback_version": feedback.version(r),
                "payload": {**r["payload"], "assignee_name": r["assignee_name"]},
                "suggested_value": r["payload"]["statement"],
                "confidence": r["payload"].get("confidence", "high"),
                "contact_name": r["payload"].get("subject_ref"),
                "evidence": r["reason"],
                "source_evidence": r["evidence"],
            }
            for r in pending_reviews(cur, owner)
        ]


def pending_reviews(cur, owner, *, count_only=False):
    import contact_learning

    # Decode decisions only for pending keys. Keep visibility checks inside
    # the limit so revoked proposals cannot crowd out readable ones.
    identity_guard = """AND EXISTS (
        SELECT FROM graph_node_origins o WHERE o.relation='messaging_identities'
          AND o.row_key=jsonb_build_array(i.identity_id)
          AND graph_can_read_nodes(ARRAY[o.node_id]) OFFSET 0
    )""" if graph_projects.enabled() else ""
    select = f"""p.*, CASE p.payload->>'assignee_kind'
            WHEN 'contact' THEN (SELECT c.display_name FROM contacts c
                WHERE c.contact_id=p.payload->>'assignee_ref')
            WHEN 'identity' THEN (SELECT i.display_name FROM messaging_identities i
                JOIN messaging_accounts a USING(account_id)
                WHERE i.identity_id=p.payload->>'assignee_ref' AND a.user_email=p.user_email
                {identity_guard})
            END AS assignee_name"""
    if count_only:
        select = "p.kind, CASE WHEN p.kind='contact_change' THEN p.payload END AS payload"
    reviews = []
    offset = 0
    while len(reviews) < 100:
        cur.execute(
            f"""WITH visible AS MATERIALIZED (
            SELECT v.* FROM intelligence_proposals k CROSS JOIN LATERAL (
                SELECT * FROM {graph_projects.PROPOSALS} p
                WHERE p.proposal_id=k.proposal_id AND p.user_email=k.user_email OFFSET 0
            ) v
            WHERE k.user_email=%s AND k.status='pending' AND {graph_projects.show_work("v")}
            ORDER BY k.created_at DESC,k.proposal_id LIMIT 100 OFFSET %s
        )
        SELECT {select} FROM visible p ORDER BY p.created_at DESC,p.proposal_id""",
            (owner, offset),
        )
        rows = cur.fetchall()
        reviews.extend(contact_learning.visible_reviews(cur, rows))
        if len(rows) < 100:
            break
        offset += len(rows)
    return reviews[:100]


def resolve_proposal(owner, proposal_id, *, accept, contact_resolutions=None, event_edits=None, task_assignee=None, dismissal_reason=None, feedback_version=None):
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur,owner)
        # Serialize the workflow on its owner-scoped record. The graph view also
        # joins optional targets and cannot itself be locked with FOR UPDATE.
        cur.execute("SELECT proposal_id FROM intelligence_proposals WHERE user_email=%s AND proposal_id=%s FOR UPDATE",
                    (owner,proposal_id))
        cur.execute(f"SELECT * FROM {graph_projects.PROPOSALS} WHERE user_email=%s AND proposal_id=%s",
                    (owner,proposal_id))
        row = cur.fetchone()
        if not row:
            # A previously accepted owner receipt may survive revoked evidence.
            # Reject the retry without disclosing its target or source.
            if graph_tasks.enabled():
                cur.execute("""SELECT 1 FROM intelligence_proposals p JOIN graph_node_origins o
                    ON o.relation='intelligence_proposals' AND o.row_key=jsonb_build_array(p.proposal_id)
                    JOIN graph_read_grants g USING(node_id) JOIN graph_scopes s ON s.scope_id=g.audience_scope
                    WHERE p.proposal_id=%s AND p.user_email=%s AND p.status='accepted' AND s.owner_email=p.user_email""",
                    (proposal_id, owner))
                if cur.fetchone():
                    return {"accepted": False, "reason": "related_item_changed"}
            return None
        if row["status"] != "pending":
            if (
                graph_tasks.enabled()
                and row["kind"] in {"task", "task_change"}
                and row["status"] == "accepted"
                and not graph_tasks.replay_authorized(cur, owner, row)
            ):
                return {"accepted": False, "reason": "related_item_changed"}
            return {
                "accepted": row["status"] == "accepted",
                "reason": "already_resolved",
                "id": row["accepted_id"],
            }
        if feedback_version and feedback_version != feedback.version(row):
            feedback.changed()
        original = row
        ident = None
        if accept:
            # Verify each cited revision still exists and is the current observed source.
            sources = []
            for e in row["evidence"]:
                cur.execute(
                    "SELECT * FROM intelligence_sources WHERE source_id = %s AND (owner_email IS NULL OR owner_email = %s)",
                    (e["source_id"], owner),
                )
                source = cur.fetchone()
                if (
                    not source
                    or not _current(cur, source, owner)
                    or source["payload"].get("deleted")
                ):
                    return {"accepted": False, "reason": "source_changed"}
                sources.append(source)
            f = row["payload"]
            if task_assignee is not None:
                kind, ref = task_assignee.get("kind"), task_assignee.get("ref")
                if row["kind"] not in {"task", "task_change"} or not (
                    (kind == "user" and ref is None)
                    or (kind in {"contact", "identity"} and isinstance(ref, str) and ref)
                ):
                    return {"accepted": False, "reason": "assignee_unavailable"}
                # The explicit choice is scoped to this acceptance; do not rewrite the
                # model's proposal or its evidence to claim it reviewed the choice.
                f = {**f, "assignee_kind": kind, "assignee_ref": ref}
                row = {**row, "payload": f}
            if row["kind"] == "contact_change":
                import contact_learning

                try:
                    result = contact_learning.accept(cur, owner, row, contact_resolutions)
                except ValueError:
                    return {"accepted": False, "reason": "contact_changed"}
                conn.commit()
                return result
            if row["kind"] == "project_link":
                ident = f["project_id"]
                cur.execute("""SELECT 1 FROM intelligence_projects WHERE user_email=%s AND project_id=%s
                    AND NOT archived AND status IN ('planned','ongoing') AND version=%s FOR UPDATE""", (owner, ident, f["project_version"]))
                if not cur.fetchone() or project_store.cited_target(sources) != (f["record_kind"], f["record_id"]):
                    return {"accepted": False, "reason": "related_item_changed"}
            elif f.get("project_id") and not _project_accepts_work(cur, owner, f):
                return {"accepted": False, "reason": "related_item_changed"}
            if f.get("assignee_kind") in {"contact", "identity"}:
                if f["assignee_kind"] == "contact":
                    cur.execute(
                        "SELECT 1 FROM contacts WHERE contact_id=%s FOR SHARE",
                        (f.get("assignee_ref"),),
                    )
                else:
                    cur.execute(
                        """SELECT 1 FROM messaging_identities i JOIN messaging_accounts a USING(account_id)
                        WHERE i.identity_id=%s AND a.user_email=%s FOR SHARE OF i""",
                        (f.get("assignee_ref"), owner),
                    )
                if not cur.fetchone():
                    return {"accepted": False, "reason": "related_item_changed"}
            cur.execute("SELECT set_config('brain.intelligence_write', 'on', TRUE)")
            ident = "intel_" + key(owner, proposal_id)
            if row["kind"] == "project_link":
                ident = f["project_id"]
                project_store.set_link(
                    cur, owner, ident, f["record_kind"], f["record_id"], add=True
                )
            elif row["kind"] == "project":
                if project_store.matching_title(cur, owner, f["statement"]):
                    return {"accepted": False, "reason": "project_exists"}
                project_store.create_project(cur, owner, ident, f["statement"], f.get("reason", ""),
                    f.get("project_goal") or "", f.get("project_status") or "planned", row["evidence"])
                project_store.link_cited_sources(cur, owner, ident, sources)
            elif row["kind"] == "event":
                failure = intelligence_events.save(cur, owner, ident, row, event_edits)
                if failure:
                    return {"accepted": False, "reason": failure}
            elif graph_tasks.enabled() and row["kind"] in {"task", "task_change"}:
                if row["kind"] == "task_change":
                    ident = f["existing_id"]
                try:
                    graph_tasks.accept_proposal(cur, owner, row, ident, assignee_confirmed=task_assignee is not None)
                except graph_tasks.TaskConflict as exc:
                    conn.rollback()
                    return {"accepted": False, "reason": exc.reason}
            elif row["kind"] == "task":
                cur.execute(
                    """INSERT INTO todos(todo_id, description, status, due_date,
                    assignee_kind, assignee_ref, project_id, analysis_owner)
                    VALUES (%s,%s,'pending',%s,%s,%s,%s,%s)""",
                    (
                        ident,
                        f["statement"],
                        f.get("due_date"),
                        f["assignee_kind"],
                        f.get("assignee_ref"),
                        f.get("project_id"),
                        owner,
                    ),
                )
                cur.execute(
                    """INSERT INTO intelligence_task_evidence(todo_id, user_email, action, evidence)
                    VALUES (%s,%s,'created',%s)""",
                    (ident, owner, Jsonb(row["evidence"])),
                )
            else:
                ident = f["existing_id"]
                # Proposed edits must be based on the still-current task snapshot.
                cur.execute(
                    """UPDATE todos SET description = %s, due_date = %s,
                    assignee_kind = %s, assignee_ref = %s, project_id = %s, status=%s,
                    intelligence_manual_at=NOW(), updated_at = NOW()
                    WHERE todo_id = %s AND updated_at = %s AND status = %s
                    AND (analysis_owner IS NULL OR analysis_owner = %s)""",
                    (
                        f["statement"],
                        f.get("due_date"),
                        f["assignee_kind"],
                        f.get("assignee_ref"),
                        f.get("project_id"),
                        f.get("requested_status", "pending"),
                        ident,
                        f.get("target_updated_at"),
                        f.get("target_status", "pending"),
                        owner,
                    ),
                )
                if not cur.rowcount:
                    return {"accepted": False, "reason": "task_changed"}
                cur.execute(
                    """INSERT INTO intelligence_task_evidence(todo_id, user_email, action, evidence)
                    VALUES (%s,%s,'changed',%s)""",
                    (ident, owner, Jsonb(row["evidence"])),
                )
        if accept and row["kind"] in {"task", "task_change"} and f.get("requested_status") not in {"completed", "cancelled"}:
            import knowledge_waits

            knowledge_waits.accepted_work(cur, owner, f, row["evidence"], task_id=ident)
        cur.execute(
            f"""UPDATE {graph_projects.PROPOSALS} SET status = %s, accepted_id = %s,
            resolved_at = NOW() WHERE proposal_id = %s""",
            ("accepted" if accept else "dismissed", ident, proposal_id),
        )
        if row["kind"] == "task":
            work_feedback.answer(
                cur, owner, proposal_id, accepted=accept,
                assignee=row["payload"].get("assignee_kind"), reason=dismissal_reason,
            )
        feedback.proposal_action(
            cur, owner, original, "accepted" if accept else "dismissed", reason=dismissal_reason or "",
            changes={"assignee": task_assignee, "event": event_edits.model_dump(mode="json") if event_edits else None} if accept else {},
        )
        conn.commit()
        if accept and row["kind"] == "event":
            from events import _enqueue_event_tag_enrichment

            _enqueue_event_tag_enrichment(ident)
        return {"accepted": accept, "id": ident}


def knowledge_for(owner, *, contact_id=None, query=None, limit=40):
    import knowledge

    subject = contact_ref(contact_id) if contact_id else None
    result = knowledge.list_items(owner, query=query, subject=subject, limit=limit)
    if contact_id:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM contacts, unnest(emails) address WHERE contact_id=%s AND lower(address)=lower(%s)",
                (contact_id, owner),
            )
            if cur.fetchone():
                result = list(
                    {
                        r["knowledge_id"]: r
                        for r in result
                        + knowledge.list_items(owner, query=query, subject="self", limit=limit)
                    }.values()
                )[:limit]
    return result


def _read_briefing_digest_rows(cur, section, query, owner):
    started = perf_counter()
    logger.info("[briefing.digest] query=%s starting", section)
    try:
        cur.execute(query, (owner,))
        rows = [dict(row) for row in cur.fetchall()]
    except Exception as exc:
        logger.warning("[briefing.digest] query=%s elapsed_ms=%.0f error=%s sqlstate=%s",
                       section, (perf_counter() - started) * 1000, type(exc).__name__, getattr(exc, "sqlstate", None))
        raise
    logger.info("[briefing.digest] query=%s elapsed_ms=%.0f rows=%d",
                section, (perf_counter() - started) * 1000, len(rows))
    return rows


# Filter by date and owner before the graph's access and premise checks.
_GRAPH_BRIEFING_KNOWLEDGE = """
    WITH recent AS MATERIALIZED (
        SELECT k.knowledge_id,k.assertion_id,k.graph_version,k.statement,k.status,k.inferred,
               k.updated_at,k.user_email,k.category
        FROM graph_claim_rows k
        WHERE k.user_email=%s AND k.deleted_at IS NULL
          AND k.updated_at >= now() - interval '1 day' AND k.status <> 'historical'
          AND (k.valid_until IS NULL OR k.valid_until >= now())
          AND NOT EXISTS (SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)
          AND NOT EXISTS (SELECT FROM graph_saved_waits w WHERE w.knowledge_id=k.knowledge_id)
    )
    SELECT statement,status,inferred,project_title FROM (
        SELECT k.*,project.title AS project_title,
               (project.title IS NOT NULL AND k.category IN ('constraint','decision','goal')) AS project_priority
        FROM recent k LEFT JOIN LATERAL (
            SELECT p.title FROM graph_claim_subject_rows s JOIN intelligence_projects p
              ON s.subject_ref='project:'||p.project_id AND p.user_email=k.user_email
            WHERE s.knowledge_id=k.knowledge_id AND s.version=k.graph_version
              AND NOT p.archived AND p.status IN ('ongoing','planned')
            ORDER BY p.project_id LIMIT 1
        ) project ON TRUE
        ORDER BY project_priority DESC,k.updated_at DESC OFFSET 0
    ) ranked
    WHERE graph_can_read_nodes(ARRAY[assertion_id]) AND graph_premises_current(assertion_id,graph_version)
    ORDER BY project_priority DESC,updated_at DESC LIMIT 5
"""

_GRAPH_BRIEFING_COMPLETED = """
    WITH recent AS MATERIALIZED (
        SELECT a.action_id,a.recorded_at FROM graph_task_actions a
        JOIN graph_nodes n ON n.node_id=a.action_id JOIN graph_scopes s USING(scope_id)
        WHERE s.owner_email=%s AND a.action='completed' AND a.recorded_at >= now() - interval '1 day'
    )
    SELECT t.description FROM recent a
    JOIN graph_structure e ON e.basis_id=a.action_id AND e.predicate='ACTION_ON'
    JOIN graph_node_origins o ON o.node_id=e.object_id AND o.relation='todos'
    JOIN todos t ON t.todo_id=o.row_key->>0
    WHERE t.status='completed' AND graph_can_read_nodes(ARRAY[a.action_id])
    ORDER BY a.recorded_at DESC LIMIT 5
"""


def briefing_digest(owner):
    with bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        graph_enabled = graph_tasks.enabled()
        waits = []
        if graph_enabled:
            import graph_saved_waits

            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            graph_saved_waits.viewer(cur, owner)
            waits = _read_briefing_digest_rows(cur, "saved_waits", """
                SELECT title FROM graph_open_saved_waits WHERE user_email=%s
                ORDER BY evidence_at DESC,knowledge_id LIMIT 5
            """, owner)
        knowledge_sql = _GRAPH_BRIEFING_KNOWLEDGE if graph_enabled else f"""
            SELECT k.statement,k.status,k.inferred,project.title AS project_title
            FROM {graph_knowledge.ITEMS} k LEFT JOIN LATERAL (
                SELECT p.title FROM {graph_knowledge.SUBJECTS} s JOIN intelligence_projects p
                ON s.subject_ref='project:'||p.project_id AND p.user_email=k.user_email
                WHERE s.knowledge_id=k.knowledge_id AND NOT p.archived AND p.status IN ('ongoing','planned')
                ORDER BY p.project_id LIMIT 1) project ON TRUE
            WHERE k.user_email=%s AND k.deleted_at IS NULL
            AND updated_at >= NOW() - INTERVAL '1 day' AND status <> 'historical'
            AND (valid_until IS NULL OR valid_until >= NOW())
            ORDER BY (project.title IS NOT NULL AND k.category IN ('constraint','decision','goal')) DESC, updated_at DESC LIMIT 5
        """
        completed_sql = _GRAPH_BRIEFING_COMPLETED if graph_enabled else f"""
            SELECT t.description FROM {graph_projects.TASK_EVIDENCE} e JOIN todos t USING(todo_id)
            WHERE e.user_email=%s AND e.action='completed' AND t.status='completed'
            AND e.recorded_at >= NOW() - INTERVAL '1 day' ORDER BY e.recorded_at DESC LIMIT 5
        """
        knowledge = _read_briefing_digest_rows(cur, "recent_knowledge", knowledge_sql, owner)
        completed = _read_briefing_digest_rows(cur, "completed_tasks", completed_sql, owner)
    return {"knowledge": knowledge, "completed": completed, **({"waits": waits} if graph_enabled else {})}
