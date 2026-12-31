"""Coalesce changes for one existing commitment. Discovery never grants authority."""

from datetime import timedelta
from uuid import uuid4

import db
import graph_archive_links
import graph_knowledge
import graph_projects
import intelligence
import llm_admission
import work_resolution
from evidence_provenance import is_app_generated
from job_leases import LEASE_INTERVAL_SQL, lease_heartbeat


def references(source):
    meta = source["payload"]
    refs = {f"{source['kind']}:{source['entity_id']}"}
    for kind in ("contact", "identity", "conversation", "project"):
        if value := meta.get(kind + "_id"):
            refs.add(f"{kind}:{value}")
    refs.update("contact:" + cid for cid in meta.get("confirmed_contact_ids", []) if cid)
    return refs


def routing_refs(cur, owner, row):
    refs = references(row)
    if row["kind"] == "message":
        # A speaker can participate in many unrelated conversations.
        return {s for s in refs if s.startswith("conversation:")}
    if db.GRAPH_TASK_SCHEMA and row["kind"] in ("event", "document"):
        relation = "documents" if row["kind"] == "document" else "events"
        links = graph_projects.memberships(cur, owner, [row["entity_id"]], relation=relation)
        refs.update("project:" + p["project_id"] for p in links.get(row["entity_id"], []))
    return refs


def register(cur, owner, proposal_id, payload, evidence):
    ids = list({e["source_id"] for e in evidence})
    cur.execute(
        """SELECT kind,entity_id,payload FROM intelligence_sources
                   WHERE owner_email=%s AND source_id=ANY(%s)""",
        (owner, ids),
    )
    refs = set()
    for source in cur.fetchall():
        refs.update(references(source))
    ids = [r.removeprefix("identity:") for r in refs if r.startswith("identity:")]
    if ids:
        identities = (
            f"({graph_archive_links.IDENTITY_LOOKUP})"
            if db.GRAPH_TASK_SCHEMA
            else graph_archive_links.IDENTITIES
        )
        cur.execute(
            f"""SELECT i.contact_id FROM {identities} i
            JOIN messaging_accounts a USING(account_id)
            WHERE a.user_email=%s AND i.identity_id=ANY(%s) AND NOT i.is_self
              AND i.contact_id IS NOT NULL""",
            (owner, ids),
        )
        refs.update("contact:" + r["contact_id"] for r in cur.fetchall())
    if project := payload.get("project_id"):
        refs.add("project:" + project)
    if payload.get("assignee_kind") in ("identity", "contact") and payload.get("assignee_ref"):
        refs.add(payload["assignee_kind"] + ":" + payload["assignee_ref"])
    refs.update(
        ref
        for ref in [payload.get("subject_ref"), *payload.get("related_subjects", [])]
        if ref and ref.startswith(("identity:", "contact:", "project:"))
    )
    cur.execute(
        """INSERT INTO intelligence_work_watch(user_email,proposal_id,subjects) VALUES (%s,%s,%s)
                   ON CONFLICT (proposal_id) DO UPDATE SET subjects=excluded.subjects
                   WHERE intelligence_work_watch.user_email=excluded.user_email""",
        (owner, proposal_id, sorted(refs)),
    )


def signal(cur, owner, refs, source=None, *, knowledge_id=None):
    """No generic self/topic fan-out. Only live arrivals can be proof of completion."""
    refs = sorted(
        {
            r
            for r in refs
            if r.startswith(
                ("contact:", "identity:", "project:", "conversation:", "event:", "document:")
            )
        }
    )
    if not refs:
        return
    sid = source["source_id"] if source else None
    cur.execute(
        """UPDATE intelligence_work_watch w SET
           arrivals=CASE WHEN %(sid)s::bigint IS NULL THEN arrivals
                         ELSE array_prepend(%(sid)s::bigint,arrivals[1:7]) END,
           knowledge_ids=CASE WHEN %(kid)s::text IS NULL THEN knowledge_ids
                         ELSE array_prepend(%(kid)s::text,(array_remove(knowledge_ids,%(kid)s))[1:3]) END,
           generation=generation+1, attempts=0,
           ready_at=least(ready_at,now()+interval '60 seconds')
        FROM intelligence_proposals p
        WHERE w.user_email=%(owner)s AND p.user_email=w.user_email AND p.proposal_id=w.proposal_id
          AND (p.status='pending' OR (p.status='accepted' AND p.kind='task' AND %(sid)s::bigint IS NOT NULL))
          AND w.subjects && %(refs)s::text[]
          AND (%(sid)s::bigint IS NULL OR NOT %(sid)s::bigint=ANY(arrivals))""",
        {"owner": owner, "refs": refs, "sid": sid, "kid": knowledge_id},
    )


def facts(cur, job):
    if not job["knowledge_ids"]:
        return []
    cur.execute(
        f"""SELECT k.* FROM unnest(%s::text[]) WITH ORDINALITY AS ids(id,pos)
        CROSS JOIN LATERAL (SELECT * FROM {graph_knowledge.ITEMS}
            WHERE knowledge_id=ids.id AND user_email=%s AND deleted_at IS NULL
              AND status='current' AND (valid_until IS NULL OR valid_until>now())
              AND (valid_from IS NULL OR valid_from<=now()) OFFSET 0) k ORDER BY ids.pos""",
        (job["knowledge_ids"], job["user_email"]),
    )
    return cur.fetchall()


def arrival(cur, owner, row):
    if (
        row["kind"] not in ("message", "document", "event")
        or row.get("historical")
        or row.get("supporting")
        or row["payload"].get("forwarded")
        or row["payload"].get("deleted")
        or row["payload"].get("excluded")
        or is_app_generated(row)
    ):
        return
    signal(cur, owner, routing_refs(cur, owner, row), row)


def bootstrap(owner):
    """Gradually subscribe existing open proposals and accepted tasks after upgrade."""
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        cur.execute(
            f"""SELECT v.* FROM (
              SELECT p.proposal_id FROM intelligence_proposals p
              WHERE p.user_email=%s AND p.kind IN ('task','event')
                AND (p.status='pending' OR (p.kind='task' AND p.status='accepted'))
                AND NOT EXISTS (SELECT FROM intelligence_work_watch w WHERE w.proposal_id=p.proposal_id)
              ORDER BY p.created_at DESC
            ) k CROSS JOIN LATERAL (
                SELECT * FROM {graph_projects.PROPOSALS} v WHERE v.proposal_id=k.proposal_id
                  AND v.user_email=%s OFFSET 0
            ) v LIMIT 10""",
            (owner, owner),
        )
        for p in cur.fetchall():
            if p["status"] == "accepted" and not active_task(cur, owner, p):
                register(cur, owner, p["proposal_id"], {}, [])
            else:
                register(cur, owner, p["proposal_id"], p["payload"], p["evidence"])
        conn.commit()


def dispatch(owner):
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        cur.execute(
            """WITH page AS (
            SELECT source_id FROM intelligence_work_arrivals WHERE user_email=%s
            ORDER BY source_id LIMIT 32
        ) DELETE FROM intelligence_work_arrivals a USING page p,intelligence_sources s
          WHERE a.source_id=p.source_id AND s.source_id=p.source_id AND a.user_email=s.owner_email
          RETURNING s.source_id,s.kind,s.entity_id,s.historical,s.payload""",
            (owner,),
        )
        rows = cur.fetchall()
        for row in sorted(rows, key=lambda source: source["source_id"]):
            arrival(cur, owner, row)
        conn.commit()
        return bool(rows)


def active_task(cur, owner, proposal):
    cur.execute(
        f"""SELECT * FROM {graph_projects.TASKS}
        WHERE todo_id=%s AND analysis_owner=%s AND status='pending'""",
        (proposal["accepted_id"], owner),
    )
    return cur.fetchone()


def claim(owners):
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""WITH candidate AS (
            SELECT w.proposal_id FROM intelligence_work_watch w JOIN intelligence_state i USING(user_email)
            WHERE w.user_email=ANY(%s) AND w.ready_at<=now() AND (w.lease_until IS NULL OR w.lease_until<=now())
              AND NOT EXISTS (SELECT FROM intelligence_runs r WHERE r.user_email=w.user_email AND lease_until>now())
              AND NOT EXISTS (SELECT FROM intelligence_work_watch active WHERE active.user_email=w.user_email
                              AND active.lease_until>now())
            ORDER BY ready_at,proposal_id FOR UPDATE SKIP LOCKED LIMIT 1
        ) UPDATE intelligence_work_watch w SET lease_until=now()+{LEASE_INTERVAL_SQL},lease_token=%s
          FROM candidate c WHERE w.proposal_id=c.proposal_id RETURNING w.*,now() AS cutoff""",
            (list(owners), uuid4().hex),
        )
        job = cur.fetchone()
        conn.commit()
        return job


def finish(cur, job, outcome, delay=None):
    """Do not consume a signal that arrived during the model call."""
    cur.execute(
        """UPDATE intelligence_work_watch SET
        ready_at=CASE WHEN generation<>%(generation)s THEN ready_at ELSE %(retry)s END,
        lease_until=NULL,lease_token=NULL,reviewed_at=now(),outcome=%(result)s,
        attempts=CASE WHEN generation=%(generation)s AND %(result)s='failed' THEN attempts+1 ELSE attempts END,
        subjects=CASE WHEN generation=%(generation)s AND %(result)s IN ('closed','tasks_completed') THEN '{}' ELSE subjects END,
        knowledge_ids=CASE WHEN generation=%(generation)s AND %(retry)s::timestamptz IS NULL THEN '{}' ELSE knowledge_ids END,
        arrivals=CASE WHEN generation=%(generation)s AND %(retry)s::timestamptz IS NULL THEN '{}' ELSE arrivals END
        WHERE user_email=%(user_email)s AND proposal_id=%(proposal_id)s AND lease_token=%(lease_token)s
          AND lease_until>now() RETURNING generation""",
        {
            **job,
            "result": outcome,
            "retry": intelligence.utcnow() + timedelta(seconds=delay) if delay else None,
        },
    )
    row = cur.fetchone()
    return row and row["generation"] == job["generation"]


def sources(cur, job):
    owner = job["user_email"]
    cur.execute(
        """SELECT s.*,i.started_at FROM intelligence_sources s JOIN intelligence_state i
                 ON i.user_email=s.owner_email WHERE s.owner_email=%s AND s.source_id=ANY(%s)
                 ORDER BY s.source_id DESC""",
        (owner, job["arrivals"]),
    )
    rows = []
    for row in cur.fetchall():
        if (
            row["kind"] not in ("message", "document", "event")
            or not intelligence.source_is_actionable(row)
            or row["payload"].get("forwarded")
            or row["payload"].get("excluded")
            or is_app_generated(row)
            or not routing_refs(cur, owner, row).intersection(job["subjects"])
            or not intelligence._current(cur, row, owner, lock=False)
        ):
            continue
        rows.append(
            {
                **row,
                "ref": f"{row['source_id']}:0",
                "part": 0,
                "actionable": True,
                "text": row["payload"]["text"][: intelligence.CHUNK_SIZE],
            }
        )
    return rows


def review_task(job, proposal, task, requests, arrivals):
    """Only direct new evidence may close an accepted task. No general extraction."""
    import intelligence_model as model

    owner = job["user_email"]
    eligible = [
        r
        for r in arrivals
        if r["kind"] in ("message", "document")
        and (
            r["kind"] != "message"
            or task["assignee_kind"] != "user"
            or r["payload"].get("outgoing")
        )
        and r["payload"].get("sent_at")
        and work_resolution.later(r["payload"]["sent_at"], [task["created_at"]], now=job["cutoff"])
    ]
    verified = None
    if eligible and task["assignee_kind"] in ("user", "contact", "identity"):
        context = intelligence.context_for(owner, eligible, task["description"], work_graph=True)
        task = {**task, "request_evidence": proposal["evidence"]}
        tasks = {t["todo_id"]: t for t in context["tasks"]}
        tasks[task["todo_id"]] = task
        context["tasks"] = list(tasks.values())
        sources = [
            {
                "ref": r["ref"],
                "kind": r["kind"],
                "text_spans": model.source_spans(r["text"]),
                "metadata": {
                    k: r["payload"].get(k)
                    for k in ("sent_at", "outgoing", "identity_id", "conversation_id")
                },
            }
            for r in eligible
        ]
        selected = model._select_completions(sources, [task], context)
        expanded = model.expand_citations({"findings": selected}, eligible)
        for finding in intelligence.validate_findings(expanded, eligible, context):
            if model.verify_completion(finding, tasks, eligible, context) and finding.get(
                "verified_completion"
            ):
                verified = finding
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        cur.execute(
            f"""SELECT * FROM {graph_projects.PROPOSALS} WHERE proposal_id=%s AND user_email=%s
                        AND status='accepted'""",
            (job["proposal_id"], owner),
        )
        live = cur.fetchone()
        current = active_task(cur, owner, live) if live else None
        outcome = "open" if current else "closed"
        if verified and current:
            if (
                live["evidence"] != proposal["evidence"]
                or any(current[k] != task[k] for k in current)
                or not all(intelligence._current(cur, r, owner) for r in requests + eligible)
            ):
                outcome = "stale"
            else:
                cur.execute("SELECT set_config('brain.intelligence_write','on',true)")
                outcome = (
                    intelligence._complete_task(
                        cur, owner, verified, task, eligible, context, cutoff=job["cutoff"]
                    )
                    or "open"
                )
        if finish(cur, job, outcome):
            conn.commit()
            intelligence.logger.info(
                "[work_resolution] stage=commit lane=accepted candidates=%d eligible=%d verified=%s result=%s",
                len(arrivals),
                len(eligible),
                bool(verified),
                outcome,
            )
        else:
            conn.rollback()
            graph_projects.bind(cur, owner)
            finish(cur, job, "stale")
            conn.commit()
    return True


def renew(job):
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""UPDATE intelligence_work_watch SET lease_until=now()+{LEASE_INTERVAL_SQL}
                        WHERE user_email=%s AND proposal_id=%s AND lease_token=%s AND lease_until>now()""",
            (job["user_email"], job["proposal_id"], job["lease_token"]),
        )
        conn.commit()
        return bool(cur.rowcount)


def process(owners):
    import intelligence_pending

    dispatched = [dispatch(owner) for owner in owners]
    job = claim(owners)
    if not job:
        return any(dispatched)
    try:
        llm_admission.background_ready(raise_if_blocked=True)
        with lease_heartbeat(lambda: renew(job)):
            return intelligence_pending.review_next(job, targeted=True)
    except llm_admission.BackgroundDeferred as exc:
        outcome, delay = "deferred", exc.delay
    except Exception as exc:
        intelligence.logger.warning("[intelligence] followup_failed error=%s", type(exc).__name__)
        outcome, delay = "failed", 300 if job["attempts"] < 2 else None
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, job["user_email"])
        finish(cur, job, outcome, delay)
        conn.commit()
    return True
