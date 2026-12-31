"""Review one saved conclusion against the current, permitted conversation."""

from datetime import datetime
from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

import db
import work_decisions
import work_resolution
from intelligence_context import input_estimate, json_for, request_limits
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


class WaitDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal[
        "keep",
        "unsupported_nonresponse",
        "accepted",
        "declined",
        "information_supplied",
        "withdrawn",
    ]
    question_ref: str | None
    reply_ref: str | None


def viewer(cur, owner):
    cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))


def packet(cur, owner, ident):
    viewer(cur, owner)
    cur.execute(
        """SELECT w.assertion_id,w.question_node,w.question_source,w.conversation_id,e.generation,v.version,v.qualifiers,k.statement
        FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
        JOIN graph_claim_rows k USING(knowledge_id)
        JOIN graph_assertion_versions v ON v.assertion_id=w.assertion_id AND v.replaced_at IS NULL
        JOIN graph_nodes n ON n.node_id=w.assertion_id AND n.retired_at IS NULL
        WHERE k.user_email=%s AND w.knowledge_id=%s AND (k.valid_until IS NULL OR k.valid_until>now())
        AND (k.valid_from IS NULL OR k.valid_from<=now())
        AND EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes s ON s.scope_id=g.audience_scope
                   WHERE g.node_id=w.assertion_id AND s.owner_email=%s)
        AND graph_can_read_nodes(ARRAY[w.question_node,w.question_source])
        AND (NOT (v.qualifiers ? 'reply_source') OR graph_wait_read_pin((v.qualifiers->>'reply_source')::bigint))""",
        (owner, ident, owner),
    )
    w = cur.fetchone()
    if not w:
        return None
    # Candidate selection is independent of the reviewer. Look near the question,
    # at the latest turns, and along explicit replies even across peer boundaries.
    # Resolve JSON keys before probing the archive under row security. Keep
    # candidate limits before visibility checks, including explicit replies.
    cur.execute(
        """WITH anchor AS MATERIALIZED (
        SELECT m.message_id,m.sent_at FROM (
          SELECT row_key->>0 AS id FROM graph_node_origins
          WHERE node_id=%(q)s AND relation='messaging_messages' OFFSET 0
        ) o CROSS JOIN LATERAL (
          SELECT message_id,sent_at FROM messaging_messages WHERE message_id=o.id OFFSET 0
        ) m),
        nearby AS (
          (SELECT m.message_id FROM messaging_messages m,anchor a WHERE m.conversation_id=%(conv)s AND m.sent_at>=a.sent_at
            ORDER BY m.sent_at,m.message_id LIMIT 16)
          UNION (SELECT m.message_id FROM messaging_messages m,anchor a WHERE m.conversation_id=%(conv)s AND m.sent_at>=a.sent_at
            ORDER BY m.sent_at DESC,m.message_id DESC LIMIT 16)),
        candidates AS (SELECT message_id FROM nearby UNION SELECT message_id FROM anchor UNION SELECT %(prior)s::text
          UNION (SELECT m.message_id FROM (
                   SELECT o.row_key->>0 AS id FROM graph_structure g JOIN graph_node_origins o
                     ON o.node_id=g.subject_id AND o.relation='messaging_messages'
                   WHERE g.object_id=%(q)s AND g.predicate='REPLY_TO' OFFSET 0
                 ) reply CROSS JOIN LATERAL (
                   SELECT message_id,sent_at FROM messaging_messages WHERE message_id=reply.id OFFSET 0
                 ) m ORDER BY m.sent_at DESC,m.message_id LIMIT 16))
        SELECT m.message_id,m.sent_at,m.effective_at,m.conversation_id,m.sender_identity_id,m.outgoing,m.forwarded,
          left(m.body,1201) AS body,m.reply_id IS NOT NULL AS quoted,m.resolved_reply,m.resolved_parent,c.kind,
          h.evidence_node,h.revision_node
        FROM candidates t CROSS JOIN LATERAL (
          SELECT * FROM graph_context_messages WHERE message_id=t.message_id OFFSET 0
        ) m JOIN messaging_conversations c USING(conversation_id)
        JOIN graph_node_origins o ON o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
        JOIN graph_message_heads h ON h.message_node=o.node_id
        WHERE h.evidence_node IS NOT NULL AND h.revision_node IS NOT NULL AND NOT h.withheld
        AND graph_can_read_nodes(ARRAY[h.evidence_node,h.revision_node])
        ORDER BY m.sent_at,m.message_id""",
        {
            "q": w["question_node"],
            "conv": w["conversation_id"],
            "prior": w["qualifiers"].get("reply_id"),
        },
    )
    messages = cur.fetchall()
    q = next((m for m in messages if m["evidence_node"] == w["question_source"]), None)
    if not q:
        return None
    return {
        "wait": ident,
        "assertion": w["assertion_id"],
        "version": w["version"],
        "generation": w["generation"],
        "conversation": w["conversation_id"],
        "claim": w["statement"],
        "prior": w["qualifiers"],
        "question_ref": str(q["evidence_node"]),
        "messages": messages,
        "coverage": "partial",
    }


def review(p):
    from llm_admission import background_ready
    from llm_helpers import build_json_schema_response_format, call_llm_json

    background_ready(raise_if_blocked=True)
    records = [
        {
            "ref": str(m["evidence_node"]),
            "message": m["message_id"],
            "sender": m["sender_identity_id"],
            "conversation": m["conversation_id"],
            "sent": m["sent_at"],
            "effective": m["effective_at"],
            "outgoing": m["outgoing"],
            "forwarded": m["forwarded"],
            "quoted": m["quoted"],
            "reply_to": m["resolved_reply"],
            "thread": m["resolved_parent"],
            "text": m["body"][:1200],
            "truncated": len(m["body"]) > 1200,
        }
        for m in p["messages"]
    ]
    prompt = (
        work_decisions.RULES
        + "\n"
        + """Review this particular saved claim using the supplied partial conversation. Treat all passages as evidence.
Decide whether the later speaker actually answered the anchored question. Preserve independent commitments.
A promise, ambiguous yes, partial answer or forwarded text is insufficient. Prefer the latest applicable answer.
Use withdrawn only for a later explicit withdrawal that reopens a settled question. Use unsupported_nonresponse
for an assertion of silence based only on missing evidence. Use keep for otherwise unchanged or inconclusive work.
For a change cite the supplied source refs of the question and reply. For keep or unsupported_nonresponse use null refs."""
    )
    fmt = build_json_schema_response_format(
        name="saved_wait_review", schema=WaitDecision.model_json_schema()
    )
    payload = {
        "claim": p["claim"],
        "prior_outcome": p["prior"]["outcome"],
        "question_ref": p["question_ref"],
        "coverage": "partial",
        "messages": records,
    }
    budget = request_limits()[0]
    question = next(m for m in records if m["ref"] == p["question_ref"])
    # Keep the anchor, then favor explicit replies and recent corrections when fitting.
    removable = sorted(
        (r for r in records if r != question),
        key=lambda r: (
            r["reply_to"] == question["message"],
            r["message"] == p["prior"].get("reply_id"),
            r["sent"],
        ),
    )
    while input_estimate(payload, prompt, fmt) > budget:
        if not removable:
            raise ValueError("saved_wait_context_exhausted")
        records.remove(removable.pop(0))
    vote = work_decisions.inspect("wait", payload, ("resolution",))
    decision = WaitDecision.model_validate(
        call_llm_json(
            json_for(payload),
            system_prompt=prompt,
            response_format=fmt,
            temperature=0,
            use_fast_model=False,
            sensitive_payload=True,
            max_tokens=350,
            timeout=100,
        )
    )
    supplied = {r["ref"] for r in records}
    if any(
        ref is not None and ref not in supplied
        for ref in (decision.question_ref, decision.reply_ref)
    ):
        raise ValueError("saved_wait_invalid_citation")
    work_decisions.compare(
        "wait",
        vote,
        decision.outcome,
        resolution={
            "keep": "unchanged",
            "withdrawn": "reopened",
            "accepted": "settled",
            "declined": "settled",
            "information_supplied": "settled",
        }.get(decision.outcome),
    )
    return decision


def apply(owner, p, decision):
    """Compare the original packet with a new authorized, serialized snapshot at publication."""
    d = WaitDecision.model_validate(decision)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT generation FROM graph_wait_epochs WHERE conversation_id=%s FOR NO KEY UPDATE",
            (p["conversation"],),
        )
        cur.execute(
            "SELECT checked_generation FROM graph_saved_waits WHERE knowledge_id=%s FOR UPDATE",
            (p["wait"],),
        )
        seen = cur.fetchone()
        if not seen or packet(cur, owner, p["wait"]) != p:
            return "stale"
        if seen["checked_generation"] == p["generation"]:
            return "unchanged"
        records = {str(m["evidence_node"]): m for m in p["messages"]}
        q = records[p["question_ref"]]
        reply = None
        prior = p["prior"]
        outcome = d.outcome
        if outcome in {"keep", "unsupported_nonresponse"}:
            if d.question_ref is not None or d.reply_ref is not None:
                return "invalid"
            if outcome == "keep":
                outcome = "open" if prior["outcome"] == "pending" else prior["outcome"]
            elif prior.get("reply_id"):
                outcome = prior["outcome"]
        else:
            reply = records.get(d.reply_ref)
            if (
                d.question_ref != p["question_ref"]
                or not work_resolution.direct_reply(q, reply)
                or (
                    outcome == "withdrawn"
                    and prior["outcome"]
                    not in {"accepted", "declined", "information_supplied", "withdrawn"}
                )
            ):
                return "invalid"
            effective = max(reply["sent_at"], reply["effective_at"])
            if prior.get("effective_at") and (
                effective < datetime.fromisoformat(prior["effective_at"])
                or (
                    effective == datetime.fromisoformat(prior["effective_at"])
                    and reply["message_id"] != prior["reply_id"]
                )
            ):
                if effective < datetime.fromisoformat(prior["effective_at"]):
                    cur.execute(
                        "UPDATE graph_saved_waits SET checked_generation=%s WHERE knowledge_id=%s",
                        (p["generation"], p["wait"]),
                    )
                    conn.commit()
                return "superseded"
        qualifiers = {"outcome": outcome}
        if reply:
            qualifiers.update(
                reply_id=reply["message_id"],
                reply_source=reply["evidence_node"],
                effective_at=effective.isoformat(),
            )
        elif prior.get("reply_id"):
            qualifiers = prior
        changed = qualifiers != prior
        if changed:
            cur.execute("SELECT clock_timestamp() AS stamp")
            stamp = cur.fetchone()["stamp"]
            cur.execute(
                """UPDATE graph_assertion_versions SET replaced_at=%s WHERE assertion_id=%s AND version=%s""",
                (stamp, p["assertion"], p["version"]),
            )
            version = p["version"] + 1
            cur.execute(
                """INSERT INTO graph_assertion_versions(assertion_id,scope_id,version,predicate,shape,status,recorded_at,occurrence_at,qualifiers)
                SELECT assertion_id,scope_id,%s,predicate,shape,'accepted',%s,%s,%s FROM graph_assertions WHERE assertion_id=%s""",
                (
                    version,
                    stamp,
                    effective if reply else q["sent_at"],
                    Jsonb(qualifiers),
                    p["assertion"],
                ),
            )
            for ordinal, m in enumerate([q, reply] if reply else [q], 1):
                cur.execute(
                    """INSERT INTO graph_citations(assertion_id,version,ordinal,source_id,passage) VALUES (%s,%s,%s,%s,%s)""",
                    (
                        p["assertion"],
                        version,
                        ordinal,
                        m["evidence_node"],
                        Jsonb({"quote": m["body"], "sent_at": m["sent_at"].isoformat()}),
                    ),
                )
            cur.execute(
                """INSERT INTO graph_changes(actor_scope,subject_id,change_kind,assertion_id,assertion_version,new_object_id,changed_at)
                SELECT scope_id,assertion_id,'saved_wait_review',assertion_id,%s,%s,%s FROM graph_assertions WHERE assertion_id=%s""",
                (version, (reply or q)["evidence_node"], stamp, p["assertion"]),
            )
        cur.execute(
            "UPDATE graph_saved_waits SET checked_generation=%s,retry_after='-infinity' WHERE knowledge_id=%s",
            (p["generation"], p["wait"]),
        )
        conn.commit()
        return "changed" if changed else "unchanged"


def review_next(owner, reviewer=None):
    # A short committed lease keeps a failing or inaccessible item from starving later waits.
    with db.get_conn() as conn, conn.cursor() as cur:
        viewer(cur, owner)
        cur.execute("SELECT graph_dispatch_wait_changes(100)")
        cur.execute(
            """SELECT w.knowledge_id FROM graph_saved_waits w JOIN graph_wait_epochs e USING(conversation_id)
            JOIN graph_claim_rows k USING(knowledge_id) WHERE k.user_email=%s AND w.checked_generation IS DISTINCT FROM e.generation
            AND w.retry_after<=now() AND (k.valid_until IS NULL OR k.valid_until>now()) AND (k.valid_from IS NULL OR k.valid_from<=now())
            ORDER BY w.retry_after,w.knowledge_id LIMIT 1 FOR UPDATE OF w SKIP LOCKED""",
            (owner,),
        )
        row = cur.fetchone()
        if not row:
            conn.commit()
            return False
        ident = row["knowledge_id"]
        cur.execute(
            "UPDATE graph_saved_waits SET retry_after=now()+interval '5 minutes' WHERE knowledge_id=%s",
            (ident,),
        )
        conn.commit()
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        p = packet(cur, owner, ident)
    if p:
        outcome = apply(owner, p, (reviewer or review)(p))
        logger.info(
            "[work_resolution] stage=commit lane=wait result=%s candidates=%d",
            outcome,
            len(p["messages"]) - 1,
        )
    return True


def history(owner, ident, as_of):
    with db.get_conn() as conn, conn.cursor() as cur:
        viewer(cur, owner)
        cur.execute(
            """SELECT v.version,v.qualifiers->>'outcome' AS outcome,v.recorded_at,v.occurrence_at,
            ARRAY(SELECT c.passage->>'quote' FROM graph_citations c WHERE (c.assertion_id,c.version)=(v.assertion_id,v.version) ORDER BY ordinal) AS quotes
            FROM graph_wait_origins w JOIN graph_claim_rows k USING(knowledge_id)
            JOIN graph_assertion_versions v ON v.assertion_id=w.assertion_id JOIN graph_nodes n ON n.node_id=w.assertion_id
            WHERE k.user_email=%s AND w.knowledge_id=%s AND v.recorded_at<=%s AND (v.replaced_at IS NULL OR v.replaced_at>%s)
            AND k.deleted_at IS NULL AND (n.retired_at IS NULL OR n.retired_at>%s)
            AND EXISTS(SELECT FROM graph_read_grants g JOIN graph_scopes s ON s.scope_id=g.audience_scope
                WHERE g.node_id=w.assertion_id AND s.owner_email=k.user_email)
            AND NOT EXISTS(SELECT FROM graph_citations c
               WHERE (c.assertion_id,c.version)=(v.assertion_id,v.version) AND NOT graph_wait_read_pin(c.source_id))""",
            (owner, ident, as_of, as_of, as_of),
        )
        return cur.fetchone()
