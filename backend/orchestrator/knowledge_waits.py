"""Private, per-claim questions. Only a fresh validated finding can become knowledge."""

from collections import Counter

from psycopg.types.json import Jsonb

import graph_archive_links as archive
import intelligence
import knowledge_review_focus
from observability import learning_activity
from observability.diagnostics import diagnostic
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def receipt(job):
    return job["user_email"], job["source_id"], job["part"]


def register(cur, job, claims, seen, *, changed=False):
    """Keep distinct questions on one receipt independent, even across scheduled reviews."""
    counts = Counter()
    for claim in claims:
        if claim["ref"] != f"{job['source_id']}:{job['part']}":
            continue
        key = intelligence.key(claim["statement"].casefold().strip())
        wake = None
        if changed and claim["reason"] == "pending_contact":
            wake = "contact_created"
        elif knowledge_review_focus.intake_enabled() and claim["reason"] in ("missing_identity", "ambiguous_person"):
            wake = "initial_review"
        cur.execute(
            """INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,seen,wake,checked_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s,now()))
            ON CONFLICT(user_email,source_id,part,claim_key) DO NOTHING""",
            (
                *receipt(job),
                key,
                Jsonb(claim),
                claim["candidate_refs"],
                list(seen),
                Jsonb({"contact": wake}) if wake else None,
                job.get("started_at"),
            ),
        )
        counts[claim["reason"]] += cur.rowcount
    if counts:
        logger.info("[learning] claims_deferred reasons=%s", dict(counts))


def signal(cur, owner, contacts, evidence):
    """A graph subject is a discovery hint. Supply the cited source, never the derived fact."""
    refs = {ref for ref in contacts if ref.startswith("contact:")}
    identities = [ref.removeprefix("identity:") for ref in contacts if ref.startswith("identity:")]
    if identities:
        # Match the indexed native identity first. Read only current graph assignments.
        table = f"({archive.IDENTITY_LOOKUP})" if archive.ENABLED else archive.IDENTITIES
        learning_activity.execute(
            cur, "claim_signal_identity", f"""SELECT i.contact_id FROM {table} i JOIN messaging_accounts a USING(account_id)
                     WHERE i.identity_id=ANY(%s) AND a.user_email=%s AND i.contact_id IS NOT NULL""",
            (identities, owner),
        )
        refs.update("contact:" + r["contact_id"] for r in cur.fetchall())
    if not refs:
        return
    for e in evidence:
        ref = f"{e['source_id']}:{e.get('part', 0)}"
        learning_activity.execute(
            cur, "claim_signal_matches", """UPDATE knowledge_waits SET
                wake=coalesce(wake,'{}') || jsonb_build_object(%s::text,'contact_evidence'),
                review_until=CASE WHEN review_until<=now() THEN now()+interval '90 days' ELSE review_until END
            WHERE user_email=%s AND (review_until>now() OR question_state='quiet')
              AND (contacts && %s::text[] OR
                   (question_state='quiet' AND reuse_key IS NULL AND question_refs && %s::text[]))
              AND source_id<>%s
              AND NOT (%s=ANY(seen)) AND NOT coalesce(wake ? %s,false)""",
            (ref, owner, sorted(refs), sorted(refs), e["source_id"], ref, ref),
        )
        if cur.rowcount:
            logger.info("[learning] claim_matches reason=contact_evidence count=%d", cur.rowcount)


def accepted_work(cur, owner, finding, evidence, *, task_id):
    """Revisit the cited parts and assignee's matching waits. Never infer identity from assignment."""
    for item in evidence:
        cur.execute(
            """UPDATE knowledge_waits SET recheck_identity=true,question_task=%s,
               admission_after=now(),admission_attempts=0,
               question_state=CASE WHEN question_state='restored' THEN question_state ELSE 'pending' END,
               review_until=CASE WHEN review_until<=now() THEN now()+interval '90 days' ELSE review_until END
               WHERE (user_email,source_id,part)=(%s,%s,%s) AND answer_contact IS NULL AND reuse_key IS NULL
                 AND (review_until>now() OR question_state IN ('quiet','ignored'))""",
            (task_id, owner, item["source_id"], item.get("part", 0)),
        )
    kind, ref = finding.get("assignee_kind"), finding.get("assignee_ref")
    if kind in {"contact", "identity"} and ref:
        signal(cur, owner, [f"{kind}:{ref}"], evidence)


def revisit(cur, owner):
    # A wake can expire while waiting for a worker. Make archived questions
    # visible again without reopening ingestion or losing an explicit answer.
    cur.execute("""WITH expired AS (
        UPDATE knowledge_waits SET wake=NULL,recheck_identity=false
        WHERE user_email=%s AND review_until<=now() AND answer_contact IS NULL
          AND (wake IS NOT NULL OR recheck_identity)
        RETURNING user_email,source_id,part
    ) UPDATE knowledge_learning j SET status='deferred',lease_token=NULL,lease_until=NULL
      FROM expired e WHERE (j.user_email,j.source_id,j.part)=(e.user_email,e.source_id,e.part)
      AND j.status='pending' AND (j.lease_until IS NULL OR j.lease_until<=now())
      AND NOT EXISTS (SELECT FROM knowledge_waits w WHERE
        (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
        AND (w.answer_contact IS NOT NULL OR (w.review_until>now() AND w.wake IS NOT NULL)))""", (owner,))
    # Look up new revisions and nearby conversation turns through separate indexes.
    # An unrelated arrival months later cannot restart an entire conversation.
    nearby = " UNION ALL ".join(
        f"""SELECT neighbor.source_id::text||':0','conversation'
        FROM LATERAL (
          SELECT x.source_id,x.observed_at,x.fingerprint
          FROM intelligence_sources x WHERE x.kind=s.kind AND x.owner_email=w.user_email
            AND x.learning_context_id=s.learning_context_id AND x.duplicate_of_source_id IS NULL
            AND (x.learning_at,x.source_id) {op} (s.learning_at,s.source_id)
            AND x.learning_at BETWEEN s.learning_at-interval '2 days' AND s.learning_at+interval '7 days'
            AND knowledge_source_learnable(x.payload)
          ORDER BY x.learning_at {order},x.source_id {order} LIMIT 3
        ) neighbor WHERE neighbor.observed_at>w.checked_at AND neighbor.fingerprint<>s.fingerprint"""
        for op, order in (("<", "DESC"), (">", "ASC"))
    )
    replies = (
        ""
        if not archive.ENABLED
        else """
        UNION ALL
        SELECT candidate.source_id::text||':0','reply' FROM LATERAL (
        SELECT x.source_id,o.node_id AS original,reply.node_id AS answer
        FROM graph_node_origins o
        JOIN graph_structure edge ON edge.object_id=o.node_id AND edge.predicate='REPLY_TO'
        -- Resolve the JSON key once per edge, then probe intelligence_sources_entity.
        -- Keep both boundaries so the planner cannot move equality to a join
        -- filter and scan all sources for each reply under row security.
        CROSS JOIN LATERAL (
          SELECT r.node_id,r.row_key->>0 AS entity_id FROM graph_node_origins r
          WHERE r.node_id=edge.basis_id AND r.relation='messaging_messages' OFFSET 0
        ) reply
        CROSS JOIN LATERAL (
          SELECT src.source_id FROM intelligence_sources src
          WHERE src.kind='message' AND src.entity_id=reply.entity_id
            AND src.owner_email=w.user_email AND src.observed_at>w.checked_at
            AND src.duplicate_of_source_id IS NULL AND knowledge_source_learnable(src.payload) OFFSET 0
        ) x
        WHERE s.kind='message' AND o.relation='messaging_messages' AND o.row_key=jsonb_build_array(s.entity_id)
        OFFSET 0
        ) candidate WHERE graph_can_read_nodes(ARRAY[candidate.original,candidate.answer])
    """
    )
    learning_activity.execute(
        cur, "match_wait_evidence",
        f"""WITH matches AS MATERIALIZED (
          SELECT w.source_id,w.part,w.claim_key,n.ref,n.reason
          FROM knowledge_waits w JOIN intelligence_sources s USING(source_id)
          CROSS JOIN LATERAL (
            SELECT x.source_id::text||':0' AS ref,'revision' AS reason
            FROM intelligence_sources x WHERE x.kind=s.kind AND x.entity_id=s.entity_id
              AND x.owner_email=w.user_email AND x.source_id>s.source_id AND x.observed_at>w.checked_at
              AND x.duplicate_of_source_id IS NULL AND knowledge_source_learnable(x.payload)
            UNION ALL
            {nearby}
            {replies}
          ) n
          WHERE w.user_email=%s AND s.owner_email=w.user_email AND s.duplicate_of_source_id IS NULL
            AND w.review_until>now()
            AND NOT (n.ref=ANY(w.seen))
            AND (w.wake->>n.ref IS NULL OR w.wake->>n.ref IN ('contact_evidence','screened','unrelated'))
        ), grouped AS (
          SELECT source_id,part,claim_key,jsonb_object_agg(ref,reason ORDER BY reason<>'conversation') AS signals
          FROM matches GROUP BY 1,2,3
        ) UPDATE knowledge_waits w SET wake=coalesce(wake,'{{}}') || g.signals
          FROM grouped g WHERE w.user_email=%s AND (w.source_id,w.part,w.claim_key)=(g.source_id,g.part,g.claim_key)""",
        (owner, owner),
    )
    return refill(cur, owner, maintenance=True)


def start_routed_reviews(cur, owner):
    """Revisit admitted claims once on activation. Do not replay all quiet waits."""
    cur.execute(
        """UPDATE knowledge_backfills SET identity_feedback_started_at=now(),
                  identity_routing_started_at=coalesce(identity_routing_started_at,now())
           WHERE user_email=%s AND identity_feedback_started_at IS NULL""",
        (owner,),
    )
    if not cur.rowcount:
        return 0
    cur.execute(
        """UPDATE knowledge_waits w SET recheck_identity=true
           FROM knowledge_learning j JOIN intelligence_sources s USING(source_id)
           WHERE (j.user_email,j.source_id,j.part)=(w.user_email,w.source_id,w.part)
             AND w.user_email=%s AND s.owner_email=w.user_email AND j.status='deferred'
             AND (j.lease_until IS NULL OR j.lease_until<=now())
             AND w.question_state IN ('action','optional') AND w.review_until>now()
             AND w.review_trace IS NULL
             AND w.answer_contact IS NULL AND NOT w.evidence_only
             AND NOT w.recheck_identity AND w.wake IS NULL
             AND w.claim->>'reason' IN ('ambiguous_person','missing_identity')
             AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)""",
        (owner,),
    )
    return cur.rowcount


def refill(cur, owner, *, maintenance=False):
    """Refill a drained queue without repeating the archive and evidence scans."""
    # Revisit old candidates gradually, once. Never reset failures, steal a
    # lease or substitute a fresh model guess for a user's answer.
    learning_activity.execute(
        cur, "recheck_identity_candidates",
        """WITH due AS (
          SELECT w.source_id,w.part,w.claim_key FROM knowledge_waits w
          JOIN knowledge_learning j USING(user_email,source_id,part)
          JOIN intelligence_sources s USING(source_id)
          WHERE w.user_email=%s AND w.recheck_identity AND w.review_until>now()
            AND w.wake IS NULL AND j.status='deferred' AND s.owner_email=w.user_email
            AND (j.lease_until IS NULL OR j.lease_until<=now())
            AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
            AND w.answer_contact IS NULL AND w.reuse_key IS NULL
          ORDER BY w.checked_at,w.source_id,w.part,w.claim_key LIMIT 4 FOR UPDATE OF w SKIP LOCKED
        ) UPDATE knowledge_waits w SET recheck_identity=false,wake='{"contact":"identity_review"}'
          FROM due d WHERE w.user_email=%s AND (w.source_id,w.part,w.claim_key)=(d.source_id,d.part,d.claim_key)""",
        (owner, owner),
    )
    if not cur.rowcount and not maintenance:
        return 0
    learning_activity.execute(
        cur, "queue_signalled_waits",
        """UPDATE knowledge_learning j SET status='pending',attempts=0,next_attempt_at=now()
        WHERE user_email=%s AND status='deferred' AND (lease_until IS NULL OR lease_until<=now()) AND EXISTS (
          SELECT FROM knowledge_waits w WHERE (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
          AND (w.review_until>now() OR w.answer_contact IS NOT NULL) AND w.wake IS NOT NULL)""",
        (owner,),
    )
    return cur.rowcount


def select(cur, job):
    """Attach an active question, returning false if the receipt only has archived questions."""
    # Direct identity changes and accepted contact edits already wake the receipt.
    cur.execute(
        """SELECT claim_key,claim,wake,answer_contact,question_context,reuse_key,
                  (review_until>now() OR answer_contact IS NOT NULL) AS active FROM knowledge_waits
           WHERE (user_email,source_id,part)=(%s,%s,%s)
           ORDER BY active DESC,wake IS NULL,
               CASE WHEN wake IS NULL THEN answer_contact IS NOT NULL OR reuse_key IS NOT NULL
                    ELSE answer_contact IS NULL END,
               checked_at,claim_key LIMIT 1""",
        receipt(job),
    )
    row = cur.fetchone()
    if not row:
        return True
    if not row["active"] or (not row["wake"] and (row["answer_contact"] or row["reuse_key"])):
        # A question can expire after admission but before claim. Never
        # reinterpret the saved question as a fresh historical extraction.
        cur.execute(
            """UPDATE knowledge_learning SET status='deferred',lease_token=NULL,lease_until=NULL
            WHERE (user_email,source_id,part)=(%s,%s,%s)""", receipt(job),
        )
        return False
    if row["reuse_key"]:
        cur.execute(
            """SELECT a.contact_id FROM knowledge_review_answers a
               JOIN intelligence_sources s ON s.owner_email=a.user_email AND s.source_id=a.source_id
               JOIN contacts c ON c.owner_email=a.user_email AND c.contact_id=a.contact_id
               WHERE (a.user_email,a.source_id,a.part,a.claim_key)=(%s,%s,%s,%s)
                 AND a.fingerprint=s.fingerprint""", (*receipt(job), row["reuse_key"]),
        )
        if answer := cur.fetchone():
            row["answer_contact"] = answer["contact_id"]
        else:
            release_mention(cur, job, row)
            cur.execute("""UPDATE knowledge_learning SET status=%s,lease_token=NULL,lease_until=NULL
                        WHERE (user_email,source_id,part)=(%s,%s,%s)""", (status(cur, job), *receipt(job)))
            return False
    if not row["wake"]:
        cur.execute(
            """UPDATE knowledge_waits SET wake='{"contact":"identity_change"}'
            WHERE (user_email,source_id,part)=(%s,%s,%s) AND wake IS NULL
            AND review_until>now() AND answer_contact IS NULL AND reuse_key IS NULL""",
            receipt(job),
        )
        row["wake"] = {"contact": "identity_change"}
    job["wait"] = row
    return True


def release_mention(cur, job, wait):
    cur.execute(
        """UPDATE knowledge_waits SET reuse_key=NULL,question_state='pending',question_reason='reuse_blocked',
               admission_after=now(),admission_attempts=0,evidence_only=false,
               wake=nullif(wake-'contact','{}'::jsonb),contacts=question_refs
           WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s) AND reuse_key IS NOT NULL""",
        (*receipt(job), wait["claim_key"]),
    )


def selected_refs(wait):
    refs = sorted(
        (r for r in wait["wake"] if r != "contact"),
        key=lambda r: (wait["wake"][r] == "conversation", -int(r.split(":")[0])),
    )
    # Leave additional signals queued until actually considered.
    return refs[:4]


def finish(cur, job, outcome, seen, claims):
    wait = job["wait"]
    handled = list(set(selected_refs(wait)) | set(seen) | {"contact"})
    # Preserve the original question and evidence. A clarification can narrow
    # or expand the supplied candidates before another source resolves it.
    updated = wait["claim"]
    if not wait.get("answer_contact") and len(claims) == 1 and claims[0]["ref"] == updated["ref"]:
        # A newly useful supporting turn can fall outside the next neighborhood.
        # Retain only parts actually supplied and still current at commit. A
        # sibling claim on the same part must not change this claim's support.
        if outcome == "waiting" and claims[0]["statement"] == updated["statement"]:
            support = dict.fromkeys(updated["supporting_refs"])
            support.update(dict.fromkeys(r for r in claims[0]["supporting_refs"] if r in seen))
            support.pop(updated["ref"], None)
            updated = {**updated, "supporting_refs": list(support)[:5]}
        updated = {
            **updated,
            "missing": claims[0]["missing"],
            "reason": claims[0]["reason"],
            "candidate_refs": claims[0]["candidate_refs"] or (
                [] if wait.get("clear_candidates") else updated["candidate_refs"]
            ),
        }
    if outcome == "stale":
        cur.execute(
            "DELETE FROM knowledge_waits WHERE (user_email,source_id,part)=(%s,%s,%s)",
            receipt(job),
        )
    elif outcome in {"resolved", "unsupported"}:
        cur.execute(
            """DELETE FROM knowledge_waits WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
            (*receipt(job), wait["claim_key"]),
        )
    else:
        # A screened-out contact match has no bearing on the previous decision.
        # Retain exact new evidence references for the separate admission pass.
        refresh = outcome == "waiting" and not wait.get("answer_contact")
        context = [
            ref for ref in selected_refs(wait)
            if ref in seen and wait["wake"][ref] != "unrelated"
        ]
        context = list(dict.fromkeys(context + wait.get("question_context", [])))[:4]
        trace = wait.get("review_trace")
        # A suggestion can only subscribe this wait to new source evidence.
        # Never put it in the claim, confirmation, or list shown to the user.
        watched = list(updated["candidate_refs"])
        if trace and (suggested := trace.get("suggested")) and suggested not in watched:
            watched.append(suggested)
        cur.execute(
            """UPDATE knowledge_waits SET wake=nullif(wake-%s::text[],'{}'::jsonb),
               seen=ARRAY(SELECT DISTINCT unnest(seen || %s::text[])),checked_at=%s,claim=%s,
               contacts=CASE WHEN %s THEN %s::text[] ELSE contacts END,
               review_trace=CASE WHEN %s THEN %s ELSE review_trace END,
               evidence_only=coalesce(%s,evidence_only),
               question_state=CASE WHEN %s AND question_state<>'restored' THEN %s ELSE question_state END,
               admission_after=CASE WHEN %s THEN now() ELSE admission_after END,
               admission_attempts=CASE WHEN %s THEN 0 ELSE admission_attempts END,
               question_context=CASE WHEN %s THEN %s::text[] ELSE question_context END,
               recheck_identity=CASE WHEN %s THEN false ELSE recheck_identity END
               WHERE (user_email,source_id,part,claim_key)=(%s,%s,%s,%s)""",
            (
                handled,
                list(set(seen) | set(handled)),
                job["started_at"],
                Jsonb(updated),
                refresh, watched, refresh, Jsonb(trace) if trace else None,
                None if outcome == "skipped" else bool(wait.get("answer_contact") or wait.get("evidence_only")),
                refresh, "quiet" if wait.get("evidence_only") else "pending",
                refresh, refresh, refresh, context,
                outcome != "skipped",
                *receipt(job),
                wait["claim_key"],
            ),
        )
    logger.info(
        "[learning] claim_review reason=%s triggers=%s outcome=%s",
        wait["claim"]["reason"],
        sorted(set(wait["wake"].values())),
        outcome,
    )
    if wait.get("answer_contact") and not wait.get("reuse_key"):
        cause = wait["wake"].get("contact")
        if cause not in ("user_confirmation", "answer_recovery", "context_recovery", "addition_recovery"):
            cause = "new_context"
        cur.execute(
            """UPDATE knowledge_review_answers SET review_count=review_count+1,
                      last_review_cause=%s,last_review_outcome=%s,last_review_stage=%s
               WHERE (user_email,source_id,part,claim_key,contact_id)=(%s,%s,%s,%s,%s)""",
            (cause, outcome, wait.get("stage"), *receipt(job), wait["claim_key"], wait["answer_contact"]),
        )
    diagnostic("knowledge_claim_review", claim=wait["claim"], wake=wait["wake"], outcome=outcome)


def status(cur, job):
    cur.execute(
        """SELECT count(*) AS total,bool_or(wake IS NOT NULL AND (review_until>now() OR answer_contact IS NOT NULL)) AS ready FROM knowledge_waits
            WHERE (user_email,source_id,part)=(%s,%s,%s)""",
        receipt(job),
    )
    row = cur.fetchone()
    return "pending" if row["ready"] else "deferred" if row["total"] else "done"
