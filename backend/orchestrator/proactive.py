"""Owner-scoped trial store. The existing inbox delivers revisions even during bootstrap."""

from contextlib import contextmanager
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from psycopg import errors
from psycopg.types.json import Jsonb

import db
import feedback
import feedback_trace
import proactive_recovery as recovery
import project_brief_evidence as evidence
import project_brief_trials as trials
import top_of_mind
import work_decisions
from intelligence_context import json_for
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


@contextmanager
def session(owner, *, snapshot=False):
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        if snapshot:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.bind_graph_owner(cur, owner)
        yield cur
        conn.commit()


def start(owner, zone):
    tid = uuid4()
    try:
        with session(owner) as cur:
            cur.execute(
                """INSERT INTO project_brief_trials(trial_id,owner_email,state,baseline_snapshot)
               VALUES(%s,%s,%s,pg_current_snapshot())""",
                (tid, owner, Jsonb({"proactive": True, "zone": zone, "projects": {}, "order": []})),
            )
            enqueue(cur, tid, None, "refresh")
    except errors.UniqueViolation:
        raise HTTPException(409, "Stop the active trial first.") from None
    logger.info("[proactive] started")
    return {"trial_id": tid}


def enqueue(cur, tid, ref, kind, payload=None, *, input_refs=None, calls=None):
    cur.execute(
        "INSERT INTO proactive_jobs(trial_id,ref,trigger_kind,payload,input_refs,model_calls) VALUES (%s,%s,%s,%s,%s,%s)",
        (tid, ref, kind, Jsonb(payload or {}), input_refs, Jsonb(calls or [])),
    )


def capture(owner, zone):
    with db.bounded_graph_reads():
        data = top_of_mind._snapshot(
            owner, ZoneInfo(zone), monotonic() + 80, uuid4(), continuous=True
        )
    records = []
    for section in ("attention", "following", "unconfirmed"):
        for group in data[section]:
            for item in [group["item"], *group["related"]]:
                records.append({**item, "section": section, "root": group["item"]["id"]})
    return records


def reconcile(cur, tid, records):
    for r in records:
        r["terms"] = sorted(evidence.words((r.get("title") or "") + " " + (r.get("detail") or "")))
    # One diff, independent jobs. A missing subject is suspended, never inferred completed.
    cur.execute(
        """WITH incoming AS (
      SELECT value AS r, ord FROM jsonb_array_elements(%s) WITH ORDINALITY AS p(value,ord)
    ), changed AS (
      INSERT INTO proactive_subjects(trial_id,ref,record,terms)
      SELECT %s,r->>'id',r-'terms',ARRAY(SELECT jsonb_array_elements_text(r->'terms')) FROM incoming
      ON CONFLICT(trial_id,ref) DO UPDATE SET active=true,terms=excluded.terms,record=excluded.record,version=proactive_subjects.version+1
        WHERE NOT proactive_subjects.active OR proactive_subjects.record<>excluded.record
      RETURNING ref,version
    ) INSERT INTO proactive_jobs(trial_id,ref,trigger_kind)
      SELECT %s,c.ref,CASE WHEN version=1 THEN 'initial' ELSE 'change' END
      FROM changed c JOIN incoming ON r->>'id'=c.ref
      WHERE r->>'kind'<>'proposal'
      ORDER BY CASE r->>'kind' WHEN 'project' THEN 0 WHEN 'event' THEN 1 WHEN 'task' THEN 2 ELSE 3 END,ord""",
        (json_for(records), tid, tid),
    )
    changed = cur.rowcount
    cur.execute(
        """UPDATE proactive_subjects SET active=false,version=version+1
        WHERE trial_id=%s AND active AND record->>'kind'<>'arrival' AND NOT(ref=ANY(%s::text[]))""",
        (tid, [r["id"] for r in records]),
    )
    suspended = cur.rowcount
    if suspended:
        cur.execute(
            """UPDATE proactive_work w SET status='proposed',search_at=NULL,version=w.version+1
            FROM proactive_subjects s WHERE w.trial_id=%s AND w.trial_id=s.trial_id AND w.ref=s.ref
            AND NOT s.active AND NOT w.withheld AND w.status='approved'""", (tid,),
        )
    cur.execute(
        """UPDATE project_brief_trials SET state=state||jsonb_build_object('captured',now()) WHERE trial_id=%s""",
        (tid,),
    )
    cur.execute(
        """INSERT INTO proactive_jobs(trial_id,trigger_kind,due) VALUES(%s,'refresh',now()+interval '30 minutes')""",
        (tid,),
    )
    discovered = local_news(cur, tid)
    return {
        "subjects": len(records),
        "changed": changed,
        "suspended": suspended,
        "found": discovered,
    }


def local_news(cur, tid):
    """Reuse the owner's already ingested public news before requesting new searches."""
    cur.execute(
        """SELECT ref,body,w.id::text AS label,w.presentation,w.title,w.basis,w.input_refs,w.model_calls
      FROM proactive_work w JOIN proactive_subjects s USING(trial_id,ref)
      WHERE trial_id=%s AND NOT w.withheld AND active AND NOT note?'paused' AND kind='monitor' AND status='approved'
      UNION ALL SELECT ref,record->>'title',ref,NULL,NULL,NULL,NULL,NULL FROM proactive_subjects WHERE trial_id=%s AND active
        AND NOT note?'paused' AND record->>'kind'='topic'""",
        (tid, tid),
    )
    watches = {x["label"]: x for x in cur.fetchall()}
    topics = [
        {"label": key, "keywords": [x["body"], *sorted(evidence.words(x["body"]))]}
        for key, x in watches.items()
    ]
    if not topics:
        return 0
    import news_feeds

    cur.execute("""SELECT DISTINCT ON (cluster_id) cluster_id,title,left(summary,1200) AS summary,
        article_url AS url,published_at::text AS date FROM news_story_mentions
        WHERE owner_email=graph_session_owner() AND ingested_at>=now()-interval '2 days'
        ORDER BY cluster_id,ingested_at DESC""")
    count = 0
    for article in cur.fetchall():
        if not (article["url"] or "").startswith(("https://", "http://")):
            continue
        for key in news_feeds._match_topics(article, topics):
            watch = watches[key]
            ref = watch["ref"]
            story = {
                "url": article["url"],
                "title": article["title"],
                "text": article["summary"],
                "date": article["date"],
            }
            payload = {"stories": [story]}
            if watch["presentation"] is not None:
                info = watch["presentation"]
                payload["investigation"] = {
                    "id": key, "generation": info.get("generation", ""), "kind": "monitor",
                    "purpose": info.get("purpose") or watch["title"],
                    "query": watch["body"], "basis": watch["basis"],
                }
            cur.execute(
                """INSERT INTO proactive_jobs(trial_id,ref,trigger_kind,payload,input_refs,model_calls)
                SELECT %s,%s,'discovery',%s,%s,%s WHERE NOT EXISTS(SELECT FROM proactive_jobs
                WHERE trial_id=%s AND ref=%s AND trigger_kind='discovery' AND payload->'stories' @> %s
                  AND coalesce(payload#>>'{investigation,id}',ref)=%s)""",
                (tid, ref, Jsonb(payload), watch["input_refs"], Jsonb(watch["model_calls"] or []),
                 tid, ref, Jsonb([{"url": article["url"]}]), key),
            )
            count += cur.rowcount
    return count


def denied_subjects(cur, tid, refs):
    """Verify current graph access again on reads, replay and before publishing."""
    if not refs:
        return set()
    cur.execute(
        """WITH origins AS MATERIALIZED (
        SELECT s.ref,coalesce((s.record->>'node')::bigint,o.node_id) node_id
        FROM proactive_subjects s LEFT JOIN graph_node_origins o ON o.relation=CASE s.record->>'kind'
          WHEN 'project' THEN 'intelligence_projects' WHEN 'task' THEN 'todos'
          WHEN 'proposal' THEN 'intelligence_proposals' WHEN 'birthday' THEN 'contacts'
          WHEN 'event' THEN 'events' WHEN 'topic' THEN 'news_topics' END
          AND o.row_key=jsonb_build_array(substr(s.ref,strpos(s.ref,':')+1))
        WHERE s.trial_id=%s AND s.ref=ANY(%s) AND s.record->>'kind'<>'arrival'
    ) SELECT ref FROM origins LEFT JOIN graph_readable_roots(
          ARRAY(SELECT node_id FROM origins WHERE node_id IS NOT NULL)) g USING(node_id)
          WHERE g.node_id IS NULL""",
        (tid, list(refs)),
    )
    return {r["ref"] for r in cur.fetchall()}


class SubjectUnavailable(HTTPException):
    def __init__(self, refs):
        self.refs = refs
        super().__init__(409, "The evidence has changed. Refresh subjects before continuing.")


def visible(cur, tid, refs):
    if denied := denied_subjects(cur, tid, refs):
        raise SubjectUnavailable(denied)


def trial(cur, owner, tid, *, writable=False, lock=True):
    row = trials.read_trial(cur, owner, tid, lock=lock or writable)
    if not row["state"].get("proactive"):
        raise HTTPException(404, "Trial not found")
    if writable and row["stopped_at"]:
        raise HTTPException(409, "This trial has stopped.")
    return row


def check_trial(cur, owner, tid, *, mutation=False, writable=False):
    """Do the expensive evidence read before serializing a change or repair."""
    before = trial(cur, owner, tid, lock=False)
    stage = "control" if mutation else "feedback"
    recovery.check_scope(cur, stage)
    denied = recovery.unavailable(cur, tid)
    if not mutation and not denied:
        return
    current = trial(cur, owner, tid, writable=writable)
    # Controls and repairs change version. A worker claim/release changes
    # lease_token or retry_at, and can introduce additional inputs.
    if denied or any(before[k] != current[k] for k in ("version", "lease_token", "retry_at")):
        recovery.recover(cur, tid, stage)


def summary(cur, tid):
    # Materialize only small scalars once. Never fetch historical payloads or
    # full results into Python for counts on the polling path.
    cur.execute(
        """WITH jobs AS MATERIALIZED (
          SELECT trigger_kind, created_at, finished_at, finished_at IS NULL AND due<=now() AS ready,
            CASE WHEN finished_at IS NULL THEN nullif(split_part(ref,':',1),'') END AS kind,
            finished_at IS NULL AND attempts>0 AS retrying, result->>'route' AS route,
            CASE WHEN attempts>0 THEN result->>'stage' END AS stage,
            CASE WHEN result?'error' AND NOT result?'retried' THEN result->>'error' END AS error,
            CASE WHEN trigger_kind='search' AND finished_at IS NOT NULL THEN result->>'outcome' END AS research,
            CASE WHEN trigger_kind='write' AND finished_at IS NOT NULL THEN
              CASE WHEN result?'error' THEN 'failed' WHEN result->>'saved'='true' THEN 'saved'
                   ELSE coalesce(result->>'outcome','skipped') END END AS outcome
          FROM proactive_jobs WHERE trial_id=%s AND NOT withheld
        ), inbox AS MATERIALIZED (
          SELECT outcome,failure_reason FROM project_brief_arrivals
          WHERE trial_id=%s AND (outcome IS NULL OR outcome='failed')
        ), backlog AS (
          SELECT trigger_kind,kind,count(*) AS due,count(*) FILTER(WHERE retrying) AS retries,
            extract(epoch FROM now()-min(created_at))::int AS oldest_seconds
          FROM jobs WHERE ready GROUP BY trigger_kind,kind
        ), issues AS (
          SELECT trigger_kind,stage,error,retrying,count(*) AS n FROM jobs
          WHERE error IS NOT NULL GROUP BY trigger_kind,stage,error,retrying
          UNION ALL SELECT 'inbox','routing',coalesce(failure_reason,'Unknown routing error'),false,count(*)
          FROM inbox WHERE outcome='failed' GROUP BY failure_reason
        ), writing AS (
          SELECT outcome,count(*) AS n FROM jobs WHERE outcome IS NOT NULL GROUP BY outcome
        )
        SELECT count(*) FILTER(WHERE ready) pending,
          count(*) FILTER(WHERE error IS NOT NULL AND finished_at IS NOT NULL) failed,
          count(*) FILTER(WHERE route='decision') quick,
          count(*) FILTER(WHERE route='smart') smart,
          count(*) FILTER(WHERE retrying) retrying,
          extract(epoch FROM now()-min(created_at) FILTER(WHERE ready))::int oldest_seconds,
          count(*) FILTER(WHERE created_at>=now()-interval '1 hour') created_hour,
          count(*) FILTER(WHERE finished_at>=now()-interval '1 hour') finished_hour,
          count(*) FILTER(WHERE trigger_kind='write' AND finished_at IS NULL) writing_pending,
          count(*) FILTER(WHERE research='searched') searches,
          count(*) FILTER(WHERE research='blocked') blocked,
          count(*) FILTER(WHERE research='cached') cached,
          count(*) FILTER(WHERE research='budget') deferred,
          (SELECT count(*) FROM proactive_work WHERE trial_id=%s AND withheld) withheld,
          (SELECT count(*) FROM inbox WHERE outcome IS NULL) inbox,
          (SELECT count(*) FROM inbox WHERE outcome='failed') inbox_failed,
          coalesce((SELECT jsonb_agg(b ORDER BY due DESC,trigger_kind,kind) FROM backlog b),'[]') backlog,
          coalesce((SELECT jsonb_agg(i ORDER BY retrying,n DESC,trigger_kind,error) FROM issues i),'[]') issues,
          coalesce((SELECT jsonb_object_agg(outcome,n) FROM writing),'{}') writing
        FROM jobs""",
        (tid, tid, tid),
    )
    return cur.fetchone()


@contextmanager
def page_request(operation):
    """Keep SQL, private content and request identifiers out of support exports."""
    started = monotonic()
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:
        trace = exc.__traceback__
        location = operation
        while trace:
            if trace.tb_frame.f_globals.get("__name__") in {__name__, recovery.__name__}:
                location = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}"
            trace = trace.tb_next
        transient = isinstance(exc, (errors.LockNotAvailable, errors.QueryCanceled,
                                     errors.DeadlockDetected, errors.SerializationFailure))
        logger.warning(
            "[proactive] page_failed operation=%s location=%s error=%s sqlstate=%s status=%d elapsed_ms=%d",
            operation, location, type(exc).__name__, getattr(exc, "sqlstate", None),
            503 if transient else 500, round((monotonic() - started) * 1000),
        )
        if transient:
            raise HTTPException(
                503, "Brain is busy. Please try again in a moment.", headers={"Retry-After": "3"}
            ) from None
        raise
    else:
        logger.info("[proactive] page_loaded operation=%s elapsed_ms=%d", operation,
                    round((monotonic() - started) * 1000))


def feed(owner, tid, before=None, ref=None, offset=0, search="", activity="all"):
    # Check permissions and read the page from one consistent snapshot. Ordinary
    # polling must never queue behind (or block) the worker's trial row lock.
    with session(owner, snapshot=True) as cur:
        row = trial(cur, owner, tid, lock=False)
        recovery.check_scope(cur, "feed")
        started = monotonic()
        problems = recovery.unavailable(cur, tid)
        logger.info(
            "[proactive] page_evidence denied=%d elapsed_ms=%d",
            len(problems), round((monotonic() - started) * 1000),
        )
        if not problems:
            try:
                return _page(cur, tid, row, before, ref, offset, search, activity)
            except SubjectUnavailable:
                pass

    # A denial may have changed since the snapshot. Recheck under the write lock
    # before quarantining anything, and never return the failed snapshot.
    with session(owner) as cur:
        row = trial(cur, owner, tid)
        recovery.recover(cur, tid, "feed")
        # A removed subject can also appear on older pages and linked cards.
        # If a page fails, check the remaining records together, then reread once.
        try:
            return _page(cur, tid, row, before, ref, offset, search, activity)
        except SubjectUnavailable as exc:
            cur.execute(
                "SELECT ref FROM proactive_subjects WHERE trial_id=%s AND NOT record?'unavailable'",
                (tid,),
            )
            denied = denied_subjects(cur, tid, [x["ref"] for x in cur.fetchall()])
            recovery.recover(cur, tid, "subjects", denied | exc.refs)
            return _page(cur, tid, row, before, ref, offset, search, activity)


def _linked_subjects(cur, tid, work):
    """Fetch each linked preview once, independently of the Following page and filters."""
    links = {ref for card in work if len(card["links"]) > 1 for ref in card["links"]}
    if not links:
        return []
    cur.execute(
        """SELECT ref,record->>'kind' AS kind,record->>'title' AS title,
              record->>'detail' AS detail,record->>'day' AS day,
              CASE WHEN note?'paused' THEN 'Paused' ELSE record->>'state' END AS state,
              note->>'text' AS worknote,note->'basis' AS basis
           FROM proactive_subjects WHERE trial_id=%s AND ref=ANY(%s)
             AND NOT record?'unavailable'""",
        (tid, sorted(links)),
    )
    return cur.fetchall()


def _page(cur, tid, row, before, ref, offset, search, activity="all"):
    cur.execute(
        """SELECT ref,record,note,correction,version,review_at,count(*) OVER() AS total
       FROM proactive_subjects WHERE trial_id=%s AND active
         AND (strpos(lower(record->>'title'),lower(%s))>0 OR ref=%s)
       ORDER BY (ref=%s) DESC,(note?'text') DESC,(record->>'kind'='project') DESC,record->>'day',record->>'kind',ref LIMIT 40 OFFSET %s""",
        (tid, search, ref, ref, offset),
    )
    subjects = cur.fetchall()
    cur.execute(
        """SELECT w.id,w.ref,w.kind,w.title,w.body,w.basis,w.links,w.version,w.status,w.pinned,
       w.updated_at,w.search_at,w.presentation,s.record->>'title' subject,
       CASE WHEN w.presentation->>'form'='offer_checklist' AND NOT w.pinned AND w.status='ready'
         AND s.active AND NOT s.note?'paused' THEN coalesce((
           SELECT CASE WHEN j.finished_at IS NULL THEN 'pending'
              WHEN j.result?'error' THEN 'failed' ELSE 'declined' END
           FROM proactive_jobs j WHERE j.trial_id=w.trial_id AND NOT j.withheld AND j.payload?'checklist'
              AND j.payload->>'checklist'=w.id::text
              AND j.payload->'request'->'opportunity'->>'target_version'=w.version::text
           ORDER BY j.id DESC LIMIT 1),'available') END checklist
       FROM proactive_work w
       JOIN proactive_subjects s USING(trial_id,ref)
       WHERE w.trial_id=%s AND NOT w.withheld AND (s.active OR w.pinned OR EXISTS(SELECT FROM proactive_subjects x WHERE
          x.trial_id=w.trial_id AND x.ref=ANY(w.links) AND x.active))
       ORDER BY updated_at DESC""",
        (tid,),
    )
    work = cur.fetchall()
    linked = _linked_subjects(cur, tid, work)
    cur.execute(
        """SELECT j.id,j.ref,j.trigger_kind,j.attempts,j.created_at,j.finished_at,j.result,
        j.payload->'hint' hint,j.payload->'incoming' incoming,j.payload->'replay' replay,
        s.record->>'title' subject FROM proactive_jobs j LEFT JOIN proactive_subjects s USING(trial_id,ref)
        WHERE j.trial_id=%s AND NOT j.withheld AND (%s::bigint IS NULL OR j.id<%s) AND (%s::text IS NULL OR j.ref=%s)
        AND (j.finished_at IS NOT NULL OR j.attempts>0)
        AND CASE %s WHEN 'writing' THEN j.trigger_kind='write'
          WHEN 'research' THEN j.trigger_kind IN ('search','discovery','investigation')
          WHEN 'issues' THEN j.result?'error' AND NOT j.result?'retried'
          ELSE true END ORDER BY j.id DESC LIMIT 41""",
        (tid, before, before, ref, ref, activity),
    )
    history = cur.fetchall()
    for item in history:
        item["feedback_version"] = feedback_trace.digest(item["result"])
    refs = {x["ref"] for x in [*subjects, *history, *work] if x["ref"]}
    for card in work:
        refs.update(card["links"])
    for entry in [*(x["note"] for x in subjects), *(x["result"] or {} for x in history), *work, *linked]:
        refs.update(pin["subject"] for pin in entry.get("basis") or [] if pin.get("subject"))
    visible(cur, tid, refs)
    return {
        "captured": row["state"].get("captured"),
        "working": row["working"],
        "stopped": row["stopped_at"],
        "subjects": subjects,
        "linked_subjects": {
            entry["ref"]: {k: v for k, v in entry.items() if k not in {"ref", "basis"} and v}
            for entry in linked
        },
        "work": work,
        "history": history[:40],
        "more": len(history) > 40,
        "counts": summary(cur, tid),
    }


def request_checklist(cur, tid, w):
    cur.execute(
        """SELECT version,correction FROM proactive_subjects WHERE trial_id=%s AND ref=%s
        AND active AND NOT note?'paused'""",
        (tid, w["ref"]),
    )
    subject = cur.fetchone()
    if (
        not subject
        or w["presentation"].get("form") != "offer_checklist"
        or w["pinned"]
        or w["status"] != "ready"
    ):
        raise HTTPException(409, "This suggestion is no longer available.")
    cur.execute(
        """SELECT 1 FROM proactive_jobs WHERE trial_id=%s AND payload?'checklist'
        AND payload->>'checklist'=%s AND finished_at IS NULL""",
        (tid, str(w["id"])),
    )
    if cur.fetchone():
        return False
    op = {
        "action": w["kind"],
        "title": w["title"],
        "purpose": "Prepare the offered checklist for the owner.",
        "target": str(w["id"]),
        "target_version": w["version"],
        "basis": w["basis"],
        "links": w["links"],
    }
    enqueue(
        cur,
        tid,
        w["ref"],
        "write",
        {
            "checklist": str(w["id"]),
            "version": subject["version"],
            "request": {
                "trigger": "checklist",
                "subject": w["ref"],
                "correction": subject["correction"],
                "opportunity": op,
                "evidence": w["basis"],
            },
        },
        input_refs=w["input_refs"],
        calls=w["model_calls"],
    )
    return True


def change(owner, tid, cmd):
    with session(owner) as cur:
        check_trial(cur, owner, tid, mutation=True, writable=True)
        action = cmd.action
        if action == "retry":
            cur.execute(
                "UPDATE project_brief_arrivals SET outcome=NULL,failure_reason=NULL WHERE trial_id=%s AND outcome='failed'",
                (tid,),
            )
            cur.execute(
                """UPDATE proactive_jobs SET finished_at=NULL,attempts=0,due=now(),result=NULL,
                payload=payload||'{"retry_requested":true}'::jsonb
                WHERE trial_id=%s AND NOT withheld AND finished_at IS NOT NULL
                AND result?'error' AND NOT result?'retried'""",
                (tid,),
            )
        elif action == "refresh":
            cur.execute(
                "UPDATE proactive_jobs SET due=now() WHERE trial_id=%s AND trigger_kind='refresh' AND finished_at IS NULL",
                (tid,),
            )
            if not cur.rowcount:
                enqueue(cur, tid, None, "refresh")
        elif action == "exclude":
            cur.execute(
                """SELECT *,payload->'incoming' packet FROM proactive_jobs
                WHERE trial_id=%s AND NOT withheld AND id=%s AND trigger_kind='arrival' AND finished_at IS NOT NULL""",
                (tid, cmd.job),
            )
            match = cur.fetchone()
            if not match or not match["packet"] or match["ref"].startswith("source:"):
                raise HTTPException(409, "Choose an arrival tied to an existing subject.")
            feedback.trial_action(cur, owner, tid, "activity", match, action, reason="wrong_subject")
            packet, ref = match["packet"], match["ref"]
            pin = Jsonb([{"ref": packet["ref"]}])
            cur.execute(
                """UPDATE proactive_subjects SET version=version+1,
                model_calls=CASE WHEN note->'basis' @> %s THEN '[]' ELSE model_calls END,
                note=(CASE WHEN note->'basis' @> %s THEN note-'basis'-'text' ELSE note END)
                  || jsonb_build_object('excluded',coalesce(note->'excluded','[]')||%s::jsonb)
                 WHERE trial_id=%s AND ref=%s""",
                (pin, pin, Jsonb([packet["ref"]]), tid, ref),
            )
            cur.execute(
                """UPDATE proactive_work SET status='retired',search_at=NULL,version=version+1,updated_at=now()
                WHERE trial_id=%s AND NOT withheld AND ref=%s AND NOT pinned AND basis @> %s""",
                (tid, ref, pin),
            )
            cur.execute(
                """UPDATE proactive_jobs SET result=result||'{"excluded":true}' WHERE trial_id=%s AND id=%s""",
                (tid, cmd.job),
            )
            enqueue(cur, tid, ref, "correction")
        elif action == "replay":
            cur.execute(
                "SELECT * FROM proactive_jobs WHERE trial_id=%s AND NOT withheld AND id=%s AND finished_at IS NOT NULL",
                (tid, cmd.job),
            )
            job = cur.fetchone()
            if not job or job["trigger_kind"] == "refresh":
                raise HTTPException(409, "Refresh to check all subjects again.")
            cur.execute(
                "UPDATE proactive_jobs SET result=result||'{\"retried\":true}' WHERE id=%s",
                (cmd.job,),
            )
            if job["trigger_kind"] in {"write", "search"} and not job["result"].get("error"):
                enqueue(cur, tid, job["ref"], "manual", {"replay": job["id"]})
            else:
                enqueue(
                    cur,
                    tid,
                    job["ref"],
                    job["trigger_kind"],
                    {**job["payload"], "replay": job["id"]},
                    input_refs=job["input_refs"],
                )
        elif action in {"correct", "pause", "check"}:
            if action == "correct":
                cur.execute("SELECT * FROM proactive_subjects WHERE trial_id=%s AND ref=%s AND active AND version=%s", (tid,cmd.ref,cmd.version))
                if subject := cur.fetchone():
                    feedback.trial_action(cur, owner, tid, "subject", subject, action, changes={"correction":cmd.text})
            cur.execute(
                """UPDATE proactive_subjects SET version=version+1,
                 correction=CASE WHEN %s THEN %s ELSE correction END,
                 review_at=CASE WHEN %s THEN NULL ELSE review_at END,
                 note=CASE WHEN %s THEN note||'{"paused":true}' ELSE note-'paused' END
                 WHERE trial_id=%s AND ref=%s AND active AND version=%s AND record->>'kind'<>'proposal'""",
                (
                    action == "correct",
                    cmd.text,
                    action == "pause",
                    action == "pause",
                    tid,
                    cmd.ref,
                    cmd.version,
                ),
            )
            if not cur.rowcount:
                raise HTTPException(409, "Subject changed. Refresh and retry.")
            if action == "pause":
                cur.execute(
                    """UPDATE proactive_work SET status='proposed',search_at=NULL,version=version+1
                      WHERE trial_id=%s AND NOT withheld AND ref=%s AND status='approved'""",
                    (tid, cmd.ref),
                )
            if action != "pause":
                enqueue(cur, tid, cmd.ref, "correction" if action == "correct" else "manual")
        else:
            cur.execute(
                "SELECT * FROM proactive_work WHERE trial_id=%s AND NOT withheld AND id=%s AND version=%s FOR UPDATE",
                (tid, cmd.work, cmd.version),
            )
            w = cur.fetchone()
            if not w:
                raise HTTPException(409, "Work changed. Refresh and retry.")
            visible(cur, tid, w["links"])
            status = w["status"]
            body = w["body"]
            pinned = w["pinned"]
            if w["kind"] in {"monitor", "research"} and action not in {"redirect", "dismissed"}:
                raise HTTPException(422, "Choose a search action.")
            if action == "checklist":
                if not request_checklist(cur, tid, w):
                    return {"ok": True}
            elif action == "redirect":
                cur.execute(
                    """SELECT 1 FROM proactive_subjects WHERE trial_id=%s AND ref=%s AND active AND NOT note?'paused'""",
                    (tid, w["ref"]),
                )
                if not cur.fetchone():
                    raise HTTPException(409, "Resume this subject before changing a search.")
                if (
                    status not in {"proposed", "approved", "blocked", "searched"}
                    or w["kind"] not in {"monitor", "research"}
                    or not 1 <= len(cmd.text.strip()) <= 180
                ):
                    raise HTTPException(422, "Choose an active search and enter public terms.")
                status = "approved"
                body = cmd.text.strip()
            elif action == "edit":
                if w["kind"] in {"monitor", "research"} or not cmd.text.strip():
                    raise HTTPException(422, "Enter a draft.")
                pinned = True
                body = cmd.text.strip()
            elif action == "pin":
                pinned = not pinned
            else:
                status = action
            feedback.trial_action(cur, owner, tid, "work", w, action, changes={
                "body": body if body != w["body"] else None, "status": status, "pinned": pinned,
            })
            if action != "checklist":
                cur.execute(
                    """UPDATE proactive_work SET body=%s,status=%s,pinned=%s,version=version+1,
                    presentation=CASE WHEN %s THEN '{}' WHEN %s THEN
                       (presentation-'last_run')||jsonb_build_object('generation',version::text) ELSE presentation END,
                    seen=CASE WHEN %s THEN '{}' ELSE seen END,
                    updated_at=now(),search_at=CASE WHEN %s THEN now() WHEN %s THEN search_at END
                    WHERE trial_id=%s AND id=%s""",
                    (
                        body,
                        status,
                        pinned,
                        action == "edit",
                        action == "redirect",
                        action == "redirect" and body != w["body"],
                        action == "redirect",
                        status == "approved",
                        tid,
                        cmd.work,
                    ),
                )
        cur.execute(
            "UPDATE project_brief_trials SET version=version+1,retry_at=now() WHERE trial_id=%s",
            (tid,),
        )
    if action in {"checklist", "useful", "dismissed", "edit", "pin", "redirect"}:
        signals = w["presentation"].get("decisions", {})
        logger.info(
            "[work_decision] stage=feedback action=%s kind=%s pinned_before=%s intake=%s candidate=%s",
            action,
            w["kind"],
            w["pinned"],
            work_decisions.signal(signals.get("intake")),
            work_decisions.signal(signals.get("candidate")),
        )
    logger.info("[proactive] control action=%s", action)
    return {"ok": True}
