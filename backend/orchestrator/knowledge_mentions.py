"""An explicit answer can identify one occurrence shared by multiple claims."""

from psycopg.types.json import Jsonb

import knowledge_review_focus as focus
from knowledge_references import contact_ref


def locator(trace):
    if trace:
        return {key: trace.get(key) for key in ("role", "usage", "expression", "span_index")}
    return None


def occurrence(primary, trace):
    from knowledge_question_admission import grounded_name

    name = grounded_name(primary, trace) if trace else None
    if not name or primary["kind"] not in ("chat", "message", "event", "document"):
        return None
    meta = primary["payload"]
    if meta.get("forwarded") or (primary["kind"] == "message" and meta.get("forwarded") is not False):
        return None
    # A span can contain two namesakes. The locator does not give a character offset.
    expression = trace["expression"]
    if primary["text"].casefold().count(expression.casefold()) != 1:
        return None
    return locator(trace)


def prior(cur, owner, primary, key):
    cur.execute(
        """SELECT a.claim_key,a.contact_id,a.question,a.mention
           FROM knowledge_review_answers a
           JOIN contacts c ON c.contact_id=a.contact_id AND c.owner_email=a.user_email
           WHERE (a.user_email,a.source_id,a.part,a.fingerprint)=(%s,%s,%s,%s)
             AND a.claim_key<>%s ORDER BY a.claim_key LIMIT 9 FOR SHARE OF a,c""",
        (owner, primary["source_id"], primary["part"], primary["fingerprint"], key),
    )
    return cur.fetchall()


def match(primary, trace, refs, answers):
    anchor = occurrence(primary, trace)
    if not anchor or not answers or len(answers) > 8:
        return None
    matches = []
    for answer in answers:
        if not answer["mention"]:
            return None
        if occurrence(primary, answer["mention"]) == anchor:
            matches.append(answer)
    if len({r["contact_id"] for r in matches}) != 1 or contact_ref(matches[0]["contact_id"]) not in refs:
        return None
    return matches[0]


def locate_missing(primary, row, answers):
    """For legacy receipts, relocate the disputed words without exposing any answer."""
    from intelligence_model import source_spans

    trace = row["review_trace"]
    if len(answers) != 1 or not focus.enabled():
        return trace
    source = {"kind": primary["kind"], "text_spans": source_spans(primary["text"]),
              "metadata": primary["payload"]}
    if not trace:
        trace = focus.locate(source, row["claim"])
    if occurrence(primary, trace) and answers[0]["mention"] is None:
        answers[0]["mention"] = occurrence(primary, focus.locate(source, answers[0]["question"]))
    return trace


def schedule(cur, row, primary, plan, trace, answers):
    """Fence against concurrent answers, changing choices and new evidence."""
    owner, sid, part, key = row["user_email"], row["source_id"], row["part"], row["claim_key"]
    if not match(primary, trace, plan.refs, answers):
        return False
    current = prior(cur, owner, primary, key)
    if len(current) == len(answers) == 1 and current[0]["mention"] is None:
        if current[0]["question"] != answers[0]["question"] or current[0]["claim_key"] != answers[0]["claim_key"]:
            return False
        current[0]["mention"] = answers[0]["mention"]
        cur.execute(
            """UPDATE knowledge_review_answers SET mention=%s
               WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s) AND mention IS NULL""",
            (Jsonb(current[0]["mention"]), owner, sid, part, current[0]["claim_key"]),
        )
    answer = match(primary, trace, plan.refs, current)
    if not answer:
        return False
    cur.execute(
        """UPDATE knowledge_waits w SET reuse_key=%s,question_state='quiet',question_reason='same_mention',
             wake='{"contact":"same_mention"}',recheck_identity=false,evidence_only=true,
               question_refs=%s,contacts=ARRAY[%s::text],review_trace=coalesce(review_trace,%s)
           FROM knowledge_learning j WHERE (w.user_email,w.source_id,w.part,w.claim_key)=(%s,%s,%s,%s)
             AND (j.user_email,j.source_id,j.part)=(w.user_email,w.source_id,w.part)
             AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
             AND w.question_state='pending' AND w.wake IS NULL
             AND w.checked_at=%s AND w.admission_after=%s AND w.review_until>now()
             AND w.answer_contact IS NULL AND NOT w.evidence_only""",
        (answer["claim_key"], list(plan.refs), contact_ref(answer["contact_id"]), Jsonb(locator(trace)),
         owner, sid, part, key, row["checked_at"], row["admission_after"]),
    )
    if not cur.rowcount:
        return False
    cur.execute(
        """UPDATE knowledge_learning SET status='pending',attempts=0,next_attempt_at=now()
           WHERE (user_email,source_id,part)=(%s,%s,%s) AND status='deferred'""",
        (owner, sid, part),
    )
    return True


def current(cur, owner, primary):
    from knowledge_question_admission import prepare

    key = primary["confirmed_claim_key"]
    cur.execute(
        """SELECT review_trace,question_refs,claim,current_date AS today FROM knowledge_waits
           WHERE (user_email,source_id,part,claim_key,reuse_key)=(%s,%s,%s,%s,%s)
             AND answer_contact IS NULL AND evidence_only FOR SHARE""",
        (owner, primary["source_id"], primary["part"], key, primary["reuse_key"]),
    )
    row = cur.fetchone()
    if not row or row["claim"]["statement"] != primary["pending_claim"]["statement"]:
        return False
    plan = prepare(cur, owner, {**primary, "pending_claim": row["claim"], "confirmed_wait_ref": None},
                   [], row["today"], trace=row["review_trace"])
    if plan.reason != "evaluate" or set(plan.refs) != set(row["question_refs"]):
        return False
    answer = match(primary, row["review_trace"], plan.refs, prior(cur, owner, primary, key))
    return bool(answer and answer["claim_key"] == primary["reuse_key"]
                and contact_ref(answer["contact_id"]) == primary["confirmed_wait_ref"])
