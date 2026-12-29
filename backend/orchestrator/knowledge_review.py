"""Private, revision-checked clarification of one tentative finding at a time."""

import hashlib
import json

import db
import graph_archive_links
import intelligence
from knowledge_references import contact_ref

_BASE = """
    FROM knowledge_waits w JOIN knowledge_learning j USING(user_email,source_id,part)
    JOIN intelligence_sources s USING(source_id)
    WHERE w.user_email=%s AND s.owner_email=w.user_email AND s.duplicate_of_source_id IS NULL
      AND j.status='deferred' AND w.wake IS NULL AND knowledge_source_learnable(s.payload)
      AND w.claim->>'reason' IN ('ambiguous_person','pending_contact','missing_identity')
"""
_FIELDS = """SELECT w.source_id,w.part,w.claim_key,w.claim,w.checked_at,w.review_until,
    w.answer_contact,s.kind,s.owner_email,s.entity_id,s.payload,s.fingerprint,s.observed_at"""


def _version(row):
    fields = (
        "source_id",
        "part",
        "claim_key",
        "claim",
        "checked_at",
        "review_until",
        "answer_contact",
        "fingerprint",
    )
    return hashlib.sha256(
        json.dumps([row[k] for k in fields], sort_keys=True, default=str).encode()
    ).hexdigest()


def questions(owner, archived=False, offset=0, counts_only=False):
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        graph_archive_links.bind_owner(cur, owner)
        cur.execute("SET LOCAL statement_timeout='5s'")
        cur.execute("SET LOCAL jit=off")
        cur.execute(
            """SELECT count(*) FILTER (WHERE w.review_until>now()) AS active,
            count(*) FILTER (WHERE w.review_until<=now()) AS archived """
            + _BASE,
            (owner,),
        )
        counts = dict(cur.fetchone())
        if counts_only:
            return {**counts, "offset": 0, "question": None}
        total = counts["archived" if archived else "active"]
        offset = min(offset, max(0, total - 1))
        cur.execute(
            _FIELDS
            + _BASE
            + """
            AND (w.review_until<=now())=%s
            ORDER BY w.source_id DESC,w.part,w.claim_key LIMIT 1 OFFSET %s""",
            (owner, archived, offset),
        )
        row = cur.fetchone()
        result = {**counts, "offset": offset, "question": None}
        if not row or not intelligence._current(cur, row, owner, lock=False):
            return result
        claim = row["claim"]
        cur.execute(
            """SELECT count(*) AS total,count(*) FILTER (WHERE w.claim_key<=%s) AS position """
            + _BASE
            + """
            AND (w.review_until<=now())=%s AND w.source_id=%s AND w.part=%s""",
            (row["claim_key"], owner, archived, row["source_id"], row["part"]),
        )
        group = cur.fetchone()
        start = row["part"] * intelligence.CHUNK_SIZE
        excerpt = (row["payload"].get("text") or "")[start : start + intelligence.CHUNK_SIZE + 400]
        refs = set(claim["candidate_refs"])
        if row["answer_contact"]:
            refs.add(contact_ref(row["answer_contact"]))
        if db.GRAPH_TASK_SCHEMA and not row["answer_contact"]:
            import knowledge_naming

            primary = {**row, "text": excerpt, "pending_claim": claim}
            refs.update(
                contact_ref(c["contact_id"])
                for c in knowledge_naming.review_contacts(cur, owner, primary)
            )
        cur.execute(
            """SELECT contact_id,display_name FROM contacts
            WHERE owner_email=%s AND contact_id=ANY(%s::text[]) ORDER BY display_name,contact_id""",
            (owner, [r.removeprefix("contact:") for r in refs if r.startswith("contact:")]),
        )
        result["question"] = {
            "source_id": str(row["source_id"]),
            "part": row["part"],
            "key": row["claim_key"],
            "version": _version(row),
            "kind": row["kind"],
            "date": row["payload"].get("sent_at") or row["observed_at"],
            "source_total": group["total"],
            "source_position": group["position"],
            "statement": claim["statement"],
            "missing": claim["missing"],
            "excerpt": excerpt,
            "contacts": [
                dict(c, selected=c["contact_id"] == row["answer_contact"]) for c in cur.fetchall()
            ],
        }
        return result


def decide(owner, decision):
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_archive_links.bind_owner(cur, owner)
        cur.execute("SET LOCAL lock_timeout='2s'")
        cur.execute(
            _FIELDS
            + _BASE
            + """
            AND w.source_id=%s AND w.part=%s AND w.claim_key=%s FOR UPDATE OF j,w""",
            (owner, decision.source_id, decision.part, decision.key),
        )
        row = cur.fetchone()
        if (
            not row
            or _version(row) != decision.version
            or not intelligence._current(cur, row, owner)
        ):
            return False
        key = (owner, decision.source_id, decision.part, decision.key)
        if decision.action == "confirm":
            cur.execute(
                """SELECT 1 FROM contacts WHERE owner_email=%s AND contact_id=%s
                AND display_name=%s FOR SHARE""",
                (owner, decision.contact_id, decision.display_name),
            )
            if not cur.fetchone():
                return False
            cur.execute(
                """UPDATE knowledge_waits SET answer_contact=%s,recheck_identity=false,
                review_until=now()+interval '90 days',wake='{"contact":"user_confirmation"}'
                WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
                (decision.contact_id, *key),
            )
            cur.execute(
                """UPDATE knowledge_learning SET status='pending',attempts=0,next_attempt_at=now(),
                on_demand=true WHERE (user_email,source_id,part)=(%s,%s,%s)""",
                key[:3],
            )
        else:
            cur.execute(
                """UPDATE knowledge_waits SET review_until=CASE WHEN %s THEN now()
                ELSE now()+interval '90 days' END WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
                (decision.action == "archive", *key),
            )
        conn.commit()
        return True
