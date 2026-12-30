"""Private, revision-checked clarification of one tentative finding at a time."""

import hashlib
import json

from psycopg.types.json import Jsonb

import db
import graph_archive_links
import intelligence
import knowledge_mentions
import knowledge_routing
from knowledge_references import contact_ref

_BASE = """
    FROM knowledge_waits w JOIN knowledge_learning j USING(user_email,source_id,part)
    JOIN intelligence_sources s USING(source_id)
    WHERE w.user_email=%s AND s.owner_email=w.user_email AND s.duplicate_of_source_id IS NULL
      AND j.status='deferred' AND w.wake IS NULL AND NOT w.evidence_only AND w.answer_contact IS NULL
      AND w.question_state IN ('action','optional','restored')
      AND (w.question_name IS NULL OR w.question_state='restored' OR w.review_until<=now()
           OR NOT EXISTS (
               SELECT FROM knowledge_waits sibling
               WHERE (sibling.user_email,sibling.source_id,sibling.part)=(w.user_email,w.source_id,w.part)
                 AND sibling.question_name=w.question_name AND sibling.question_refs=w.question_refs
                 AND sibling.question_state IN ('action','optional')
                 AND sibling.review_until>now() AND sibling.wake IS NULL AND NOT sibling.evidence_only
                 AND sibling.answer_contact IS NULL
                 AND (sibling.question_state<>'action',sibling.claim_key)<(w.question_state<>'action',w.claim_key)
           ))
      AND knowledge_source_learnable(s.payload)
      AND w.claim->>'reason' IN ('ambiguous_person','pending_contact','missing_identity')
"""
_FIELDS = """SELECT w.source_id,w.part,w.claim_key,w.claim,w.checked_at,w.review_until,
    w.question_state,w.question_refs,w.question_name,w.review_trace,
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
        "question_state",
        "question_refs",
        "question_name",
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
            ORDER BY (w.question_state='action') DESC,w.source_id DESC,w.part,w.claim_key LIMIT 1 OFFSET %s""",
            (owner, archived, offset),
        )
        row = cur.fetchone()
        result = {**counts, "offset": offset, "question": None}
        if not row or not intelligence._current(cur, row, owner, lock=False):
            return result
        claim = row["claim"]
        cur.execute(
            """SELECT count(*) AS total,count(*) FILTER (
                WHERE (w.question_state<>'action',w.claim_key)<=(%s,%s)) AS position """
            + _BASE
            + """
            AND (w.review_until<=now())=%s AND w.source_id=%s AND w.part=%s""",
            (row["question_state"] != "action", row["claim_key"], owner, archived, row["source_id"], row["part"]),
        )
        group = cur.fetchone()
        start = row["part"] * intelligence.CHUNK_SIZE
        excerpt = (row["payload"].get("text") or "")[start : start + intelligence.CHUNK_SIZE + 400]
        refs = set(row["question_refs"] or claim["candidate_refs"])
        if db.GRAPH_TASK_SCHEMA and not row["question_refs"]:
            import knowledge_naming

            primary = {**row, "text": excerpt, "pending_claim": claim}
            refs.update(
                contact_ref(c["contact_id"])
                for c in knowledge_naming.review_contacts(cur, owner, primary)
                if claim["reason"] != "missing_identity"
                or {"source_name","claim_name"}.issubset(c["reasons"])
            )
        cur.execute(
            """SELECT contact_id,display_name FROM contacts
            WHERE owner_email=%s AND contact_id=ANY(%s::text[]) ORDER BY display_name,contact_id""",
            (owner, [r.removeprefix("contact:") for r in refs if r.startswith("contact:")]),
        )
        missing = claim["missing"]
        if row["question_name"] and row["question_state"] in ("action", "optional"):
            # Ask about the same expression as the admitted alternatives, even
            # when the original model question omitted it or named other actors.
            spelling = (row["review_trace"] or {}).get("expression") or row["question_name"].title()
            missing = f"Which contact does “{spelling}” refer to here?"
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
            "missing": missing,
            "excerpt": excerpt,
            "contacts": [
                dict(c, selected=False) for c in cur.fetchall()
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
            score = knowledge_routing.calibration(row["review_trace"], contact_ref(decision.contact_id))
            cur.execute(
                """INSERT INTO knowledge_review_answers
                (user_email,source_id,part,claim_key,fingerprint,question,contact_id,calibration,mention)
                SELECT w.user_email,w.source_id,w.part,w.claim_key,%s,w.claim,%s,%s,%s
                FROM knowledge_waits w
                WHERE (w.user_email,w.source_id,w.part,w.claim_key)=(%s,%s,%s,%s)
                ON CONFLICT (user_email,source_id,part,claim_key) DO UPDATE
                SET contact_id=excluded.contact_id, answered_at=now(),
                    question=excluded.question, fingerprint=excluded.fingerprint,
                    calibration=excluded.calibration,mention=excluded.mention,review_count=0,last_review_cause=NULL,
                    last_review_outcome=NULL,last_review_stage=NULL""",
                (row["fingerprint"], decision.contact_id, Jsonb(score) if score else None,
                 Jsonb(knowledge_mentions.locator(row["review_trace"])) if row["review_trace"] else None, *key),
            )
            # Recheck only automatically admitted siblings. Never manufacture a user answer.
            cur.execute(
                """UPDATE knowledge_waits SET question_state='pending',admission_after=now(),admission_attempts=0
                   WHERE (user_email,source_id,part)=(%s,%s,%s) AND claim_key<>%s
                     AND question_state IN ('action','optional') AND review_until>now()
                     AND answer_contact IS NULL AND NOT evidence_only AND wake IS NULL
                     AND question_name=%s AND %s=ANY(question_refs)""",
                (*key, row["question_name"], contact_ref(decision.contact_id)),
            )
            cur.execute(
                """UPDATE knowledge_waits SET answer_contact=%s,recheck_identity=false,
                question_state='quiet',question_reason='answered',evidence_only=true,
                contacts=ARRAY[%s::text],question_refs='{}',
                review_until=now()+interval '90 days',wake='{"contact":"user_confirmation"}'
                WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
                (decision.contact_id, contact_ref(decision.contact_id), *key),
            )
            cur.execute(
                """UPDATE knowledge_learning SET status='pending',attempts=0,next_attempt_at=now(),
                on_demand=true WHERE (user_email,source_id,part)=(%s,%s,%s)""",
                key[:3],
            )
        else:
            cur.execute(
                """UPDATE knowledge_waits SET question_state='restored',review_until=CASE WHEN %s THEN now()
                ELSE now()+interval '90 days' END WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
                (decision.action == "archive", *key),
            )
        conn.commit()
        return True


def regression_examples(cur, owner, limit=50):
    """Read-only local evaluation. Keep labels outside the source loader and model."""
    graph_archive_links.bind_owner(cur, owner)
    cur.execute(
        """SELECT a.source_id,a.part,a.question,a.contact_id AS expected,
            s.kind,s.entity_id,s.owner_email,s.payload,s.fingerprint
        FROM knowledge_review_answers a
        JOIN contacts c ON c.contact_id=a.contact_id AND c.owner_email=a.user_email
        JOIN intelligence_sources s ON s.source_id=a.source_id AND s.owner_email=a.user_email
        WHERE a.user_email=%s AND a.fingerprint=s.fingerprint
          AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
        ORDER BY a.answered_at DESC,a.source_id,a.part,a.claim_key LIMIT %s""",
        (owner, max(1, min(100, limit))),
    )
    for row in cur.fetchall():
        if intelligence._current(cur, row, owner, lock=False):
            job = {
                "user_email": owner,
                "source_id": row["source_id"],
                "part": row["part"],
                "wait": {"claim": row["question"], "wake": {"contact": "identity_review"}},
            }
            yield job, contact_ref(row["expected"])
