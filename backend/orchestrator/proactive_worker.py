"""One leased turn per trial. Never hold a connection during inference or web access."""

import time
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

import db
import llm_admission
import news_feeds
import proactive as store
import proactive_model as model
import project_brief_evidence as evidence
import project_brief_trials as trials
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def claim():
    owners = [trials.DEV_USER_EMAIL] if trials.DEV_BYPASS_AUTH else sorted(trials.ALLOWED_USERS)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """WITH candidate AS (
            SELECT trial_id FROM project_brief_trials t WHERE stopped_at IS NULL AND state?'proactive'
              AND owner_email=ANY(%s) AND retry_at<=now() AND (lease_until IS NULL OR lease_until<now())
              AND (EXISTS(SELECT FROM proactive_jobs WHERE trial_id=t.trial_id AND finished_at IS NULL AND due<=now())
                OR EXISTS(SELECT FROM project_brief_arrivals WHERE trial_id=t.trial_id AND outcome IS NULL)
                OR EXISTS(SELECT FROM proactive_subjects WHERE trial_id=t.trial_id AND active AND review_at<=now())
                OR EXISTS(SELECT FROM proactive_work WHERE trial_id=t.trial_id AND search_at<=now()))
            ORDER BY retry_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE project_brief_trials t SET lease_token=%s,lease_until=now()+interval '8 minutes'
            FROM candidate c WHERE c.trial_id=t.trial_id RETURNING t.*""",
            (owners, uuid4()),
        )
        row = cur.fetchone()
        conn.commit()
        return row


def superseded(cur, packet):
    cur.execute(
        """SELECT EXISTS(SELECT FROM intelligence_sources
        WHERE owner_email=graph_session_owner() AND kind=%s AND entity_id=%s AND source_id>%s) newer""",
        (packet["kind"], packet["entity_id"], packet["source_id"]),
    )
    return cur.fetchone()["newer"]


def route(cur, t, arrival):
    tid = t["trial_id"]
    packet, context = evidence.arrival_context(
        cur, arrival["source_id"], arrival["arrived_at"], t["started_at"], t["owner_email"]
    )
    outcome = "quiet"
    targets = {}
    if packet and not packet.get("unchanged_meeting") and not packet.get("historical_import"):
        if superseded(cur, packet):
            cur.execute(
                "UPDATE project_brief_arrivals SET outcome='superseded' WHERE trial_id=%s AND arrival_id=%s",
                (tid, arrival["arrival_id"]),
            )
            return 0
        words = evidence.words(
            " ".join(
                [
                    packet.get("routing_text", packet["title"]),
                    *(packet["passages"] if packet["kind"] != "event" else []),
                ]
            )
        )
        matches = []
        membership = {"message": "conversation", "chat": "thread"}.get(
            packet["kind"], packet["kind"]
        )
        container = packet.get("container") or packet["entity_id"]
        direct = [
            packet["ref"],
            f"{packet['kind']}:{packet['entity_id']}",
            *("project:" + p for p in packet.get("linked_projects", [])),
        ]
        cur.execute(
            """SELECT ref,terms,note->'links' links,note->'basis' basis FROM proactive_subjects
            WHERE trial_id=%s AND active AND NOT note?'paused' AND record->>'kind'<>'proposal'
            AND (ref=ANY(%s) OR terms && %s::text[] OR note->'links' @> %s
              OR note->'basis' @> %s OR note->'basis' @> %s)""",
            (
                tid,
                direct,
                list(words),
                Jsonb([[membership, container]]),
                Jsonb([{"container": container}]),
                Jsonb([{"entity_id": packet["entity_id"]}]),
            ),
        )
        for s in cur.fetchall():
            ref = s["ref"]
            linked = (
                ref == packet["ref"]
                or ref == f"{packet['kind']}:{packet['entity_id']}"
                or (
                    [membership, container] in (s["links"] or [])
                    or ref in {"project:" + p for p in packet.get("linked_projects", [])}
                )
            )
            known = any(
                p.get("container") == container or p.get("entity_id") == packet["entity_id"]
                for p in s["basis"] or []
            )
            score = len(words.intersection(s["terms"]))
            if linked or known:
                targets[ref] = {"linked": linked, "prior": known, "overlap": score}
            elif score:
                matches.append((score, ref))
        for score, ref in sorted(matches, reverse=True)[:5]:
            targets[ref] = {"overlap": score}
        if not targets or not any(h.get("linked") or h.get("prior") for h in targets.values()):
            # New situations do not require a project. No historical imports.
            ref = packet["ref"]
            record = {
                "id": ref,
                "kind": "arrival",
                "title": packet["title"] or packet["passages"][0][:130]
                if packet["passages"]
                else packet["kind"],
                "state": "New evidence",
                "subjects": [],
                "root": ref,
            }
            cur.execute(
                """INSERT INTO proactive_subjects(trial_id,ref,record,active)
                VALUES(%s,%s,%s,false) ON CONFLICT DO NOTHING""",
                (tid, ref, Jsonb(record)),
            )
            targets[ref] = {"standalone": True}
        evidence.remember_inputs(cur, tid, [packet, *context])
        for ref, hint in targets.items():
            store.enqueue(
                cur, tid, ref, "arrival", {"incoming": packet, "context": context, "hint": hint}
            )
        outcome = "reviewed"
    cur.execute(
        "UPDATE project_brief_arrivals SET outcome=%s WHERE trial_id=%s AND arrival_id=%s",
        (outcome, tid, arrival["arrival_id"]),
    )
    return len(targets)


def schedule(cur, t):
    tid = t["trial_id"]
    cur.execute(
        """WITH due AS (UPDATE proactive_subjects SET review_at=NULL
        WHERE trial_id=%s AND active AND review_at<=now() AND NOT note?'paused' RETURNING ref)
        INSERT INTO proactive_jobs(trial_id,ref,trigger_kind) SELECT %s,ref,'clock' FROM due""",
        (tid, tid),
    )
    cur.execute(
        """WITH due AS (UPDATE proactive_work SET search_at=NULL WHERE trial_id=%s
        AND status='approved' AND search_at<=now() RETURNING id,ref,version)
        INSERT INTO proactive_jobs(trial_id,ref,trigger_kind,payload)
        SELECT %s,ref,'search',jsonb_build_object('id',id,'version',version) FROM due""",
        (tid, tid),
    )
    if t["state"].get("captured"):
        cur.execute(
            """SELECT * FROM project_brief_arrivals WHERE trial_id=%s AND outcome IS NULL
          ORDER BY arrival_id LIMIT 8""",
            (tid,),
        )
        arrivals = cur.fetchall()
        routed = 0
        for a in arrivals:
            try:
                with cur.connection.transaction():
                    routed += route(cur, t, a)
            except Exception as exc:
                detail = model.brief.rejection_detail(exc)
                cur.execute(
                    """UPDATE project_brief_arrivals SET outcome='failed',failure_reason=%s
                     WHERE trial_id=%s AND arrival_id=%s""",
                    (detail, tid, a["arrival_id"]),
                )
                logger.warning(
                    "[proactive] inbox_failed reason=%s sqlstate=%s",
                    detail,
                    getattr(exc, "sqlstate", None),
                )
        if arrivals:
            logger.info("[proactive] inbox arrivals=%d candidates=%d", len(arrivals), routed)
    cur.execute(
        """SELECT id FROM proactive_jobs WHERE trial_id=%s AND finished_at IS NULL AND due<=now()
        ORDER BY CASE WHEN trigger_kind='refresh' THEN 0
            WHEN trigger_kind IN ('write','correction','manual','discovery','search') THEN 1
            WHEN trigger_kind='initial' AND due>now()-interval '2 hours' THEN 3 ELSE 2 END,due,id LIMIT 1""",
        (tid,),
    )
    first = cur.fetchone()
    if not first:
        return None
    cur.execute("SELECT * FROM proactive_jobs WHERE id=%s", (first["id"],))
    return cur.fetchone()


def record_pin(r):
    return {
        "subject": r["id"],
        **{
            k: r[k]
            for k in (
                "kind",
                "title",
                "detail",
                "state",
                "day",
                "revision",
                "inferred",
                "recorded_at",
            )
            if r.get(k) is not None
        },
        "citations": r.get("citations", [])[:3],
    }


def excerpt(packet):
    return {
        **{
            k: packet[k]
            for k in (
                "ref",
                "title",
                "kind",
                "speaker",
                "context_only",
                "occurred_at",
                "container",
                "entity_id",
                "historical_import",
            )
            if k in packet
        },
        "text": "\n".join(packet["passages"])[:1250],
    }


def context(cur, t, j, s):
    tid, ref = t["trial_id"], s["ref"]
    r = s["record"]
    p = j["payload"]
    excluded = set(s["note"].get("excluded", []))
    pins = [record_pin(r)]
    packets = []
    links = s["note"].get("links", [])
    if p.get("incoming"):
        pins.append({**excerpt(p["incoming"]), "incoming": True})
        pins.extend(excerpt(x) for x in p["context"][-5:] if x["ref"] not in excluded)
    pins.extend(p.get("stories", []))
    # Prior claims aren't evidence. Carry forward only their original source excerpts.
    for pin in s["note"].get("basis", []):
        if pin.get("ref") and pin.get("ref") != p.get("incoming", {}).get("ref"):
            pins.append({k: v for k, v in pin.items() if k != "incoming"})
    cur.execute(
        """SELECT record FROM proactive_subjects WHERE trial_id=%s AND active AND ref<>%s
           AND NOT note?'paused' AND (ref=ANY(%s) OR record->'subjects' ? %s OR record->>'root'=%s)
           ORDER BY (ref=ANY(%s)) DESC,record->>'day',ref LIMIT 12""",
        (tid, ref, r.get("subjects", []), ref, ref, r.get("subjects", [])),
    )
    related = [row["record"] for row in cur.fetchall()]
    store.visible(cur, tid, [x["id"] for x in related])
    pins.extend(record_pin(x) for x in related if x["kind"] != "proposal")
    if r["kind"] == "project" and r["state"] == "ongoing":
        ident = ref.partition(":")[2]
        project = trials.selected_projects(cur, t["owner_email"], [ident])[ident]
        base = evidence.baseline(cur, project)
        links = base["links"]
        packets = [x for x in base["baseline"] if x.get("source_id") and x["ref"] not in excluded][
            :10
        ]
        pins.extend(excerpt(x) for x in packets)
    cur.execute(
        """SELECT id::text,title,kind,status,pinned,left(body,1200) body,version FROM proactive_work
        WHERE trial_id=%s AND (ref=%s OR %s=ANY(links) OR ref=ANY(%s)) ORDER BY updated_at DESC LIMIT 10""",
        (tid, ref, ref, [x["id"] for x in related]),
    )
    works = cur.fetchall()
    data = {
        "now": datetime.now(ZoneInfo(t["state"]["zone"])).isoformat(),
        "trigger": j["trigger_kind"],
        "subject": ref,
        "prior": s["note"].get("text", ""),
        "correction": s["correction"],
        "work": works,
        "unconfirmed": [x["title"] for x in related if x["kind"] == "proposal"],
        "evidence": pins,
    }
    return data, packets, links


def load(t, j):
    tid, ref, kind, p = t["trial_id"], j["ref"], j["trigger_kind"], j["payload"]
    with store.session(t["owner_email"]) as cur:
        store.readable(cur, tid)
        cur.execute("SELECT * FROM proactive_subjects WHERE trial_id=%s AND ref=%s", (tid, ref))
        s = cur.fetchone()
        if (not s["active"] and not p.get("hint", {}).get("standalone")) or s["note"].get("paused"):
            return None
        incoming = p.get("incoming")
        if incoming and (
            incoming["ref"] in s["note"].get("excluded", []) or superseded(cur, incoming)
        ):
            return None
        store.visible(cur, tid, [ref])
        if kind == "search":
            cur.execute(
                """SELECT body,kind,seen FROM proactive_work WHERE trial_id=%s AND id=%s
                AND status='approved' AND version=%s""",
                (tid, p["id"], p["version"]),
            )
            return cur.fetchone()
        if kind == "write":
            if s["version"] != p["version"]:
                return None
            store.visible(
                cur, tid, [x["subject"] for x in p["request"]["evidence"] if x.get("subject")]
            )
            return p["request"]
        return context(cur, t, j, s)


def discover(search):
    stories = []
    keys = []
    for article in news_feeds.trial_search(search["body"], monitor=search["kind"] == "monitor"):
        key = news_feeds._story_fingerprint(article)
        url = article["url"]
        if key in search["seen"] or key in keys or not url.startswith(("https://", "http://")):
            continue
        keys.append(key)
        stories.append(
            {
                "title": article["title"][:300],
                "url": url,
                "text": article["summary"][:1200],
                "date": article.get("published_at"),
            }
        )
    return {"stories": stories, "keys": keys, "monitor": search["kind"] == "monitor"}


def screen(t, j):
    """Only batch first looks at standalone, unedited background knowledge."""
    if j["trigger_kind"] != "initial" or not j["ref"].startswith("knowledge:") or j["payload"]:
        return None
    with store.session(t["owner_email"]) as cur:
        store.readable(cur, t["trial_id"])
        cur.execute(
            """SELECT j.id,s.ref,s.record FROM proactive_jobs j JOIN proactive_subjects s USING(trial_id,ref)
          WHERE j.trial_id=%s AND j.trigger_kind='initial' AND j.finished_at IS NULL AND j.payload='{}'
            AND j.due<=now() AND s.version=1 AND s.active AND s.record->>'section'='following'
            AND s.ref=s.record->>'root' AND s.record->>'kind'='knowledge'
          ORDER BY j.id LIMIT 8""",
            (t["trial_id"],),
        )
        rows = cur.fetchall()
        if len(rows) < 2 or rows[0]["id"] != j["id"]:
            return None
        store.visible(cur, t["trial_id"], [row["ref"] for row in rows])
    decisions = model.screen([record_pin(row["record"]) for row in rows])
    return {"screened": rows, "quiet": decisions}


def save_screen(cur, t, out):
    rows = out["screened"]
    store.visible(cur, t["trial_id"], [row["ref"] for row in rows])
    for i, row in enumerate(rows):
        if i in out["quiet"]:
            result = {
                "route": "decision",
                "vote": "quiet",
                "confidence": out["quiet"][i],
                "reason": "No immediate work indicated by this standing subject.",
            }
            cur.execute(
                "UPDATE proactive_jobs SET finished_at=now(),result=%s WHERE id=%s",
                (Jsonb(result), row["id"]),
            )
            cur.execute(
                "UPDATE proactive_subjects SET review_at=now()+interval '7 days' WHERE trial_id=%s AND ref=%s",
                (t["trial_id"], row["ref"]),
            )
        else:
            cur.execute(
                "UPDATE proactive_jobs SET payload=%s WHERE id=%s",
                (Jsonb({"screened": True}), row["id"]),
            )
    logger.info(
        "[proactive] screening subjects=%d quiet=%d escalated=%d",
        len(rows),
        len(out["quiet"]),
        len(rows) - len(out["quiet"]),
    )


def run(t, j):
    kind = j["trigger_kind"]
    if kind == "refresh":
        return {"records": store.capture(t["owner_email"], t["state"]["zone"])}
    batch = screen(t, j)
    if batch is not None:
        return batch
    arg = load(t, j)
    if not arg:
        return {"skip": True, "reason": "This work is paused, superseded or no longer active."}
    if kind == "search":
        return discover(arg)
    if kind == "write":
        return model.write(arg)
    data, packets, links = arg
    force = (
        kind in {"manual", "correction", "discovery", "change"}
        or j["payload"].get("screened")
        or j["payload"].get("replay")
        or (kind == "initial" and data["evidence"][0]["kind"] == "project")
    )
    result = model.assess(data, force)
    if (
        kind == "arrival"
        and result.get("basis")
        and data["evidence"][0]["kind"] == "project"
        and not any(
            x.get("subject") == j["ref"] or (x.get("ref") and not x.get("incoming"))
            for x in result["basis"]
        )
    ):
        raise model.brief.BriefRejection("Missing independent project connection")
    return {**result, "request": data, "packets": packets, "links": links}


def save_work(cur, j, op, body, basis):
    tid, ref = j["trial_id"], j["ref"]
    target = op["target"]
    # Replaying a create must never overwrite a later edit or revive a dismissal.
    if not target:
        cur.execute("SELECT 1 FROM proactive_work WHERE trial_id=%s AND id=%s", (tid, op["id"]))
        if cur.fetchone():
            return False
    kind = op["action"]
    status = "proposed" if kind in {"monitor", "research"} else "ready"
    if target:
        cur.execute(
            """SELECT * FROM proactive_work WHERE trial_id=%s AND id=%s
            AND NOT pinned AND status IN ('ready','proposed','approved') AND version=%s""",
            (tid, target, op["target_version"]),
        )
        old = cur.fetchone()
        if not old:
            return False
        if kind == "retire":
            cur.execute(
                """UPDATE proactive_work SET status='retired',search_at=NULL,updated_at=now(),
                    version=version+1 WHERE trial_id=%s AND id=%s""",
                (tid, target),
            )
            return True
        if old["kind"] != kind or old["status"] == "approved":
            return False
    links = list(dict.fromkeys([ref, *op["links"]]))
    cur.execute(
        """SELECT id FROM proactive_work WHERE trial_id=%s AND kind=%s AND links && %s
        AND (lower(title)=lower(%s) OR lower(body)=lower(%s)) AND (%s::uuid IS NULL OR id<>%s) LIMIT 1""",
        (tid, kind, links, op["title"], body, target, target),
    )
    if cur.fetchone():
        return False
    cur.execute(
        """INSERT INTO proactive_work(trial_id,id,ref,kind,title,body,links,basis,status)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(trial_id,id) DO UPDATE SET title=excluded.title,body=excluded.body,basis=excluded.basis,
           updated_at=now(),version=proactive_work.version+1,
           links=ARRAY(SELECT DISTINCT unnest(proactive_work.links||excluded.links))""",
        (tid, target or op["id"], ref, kind, op["title"], body, links, Jsonb(basis), status),
    )
    return True


def apply(cur, t, j, out):
    tid, ref, kind, p = t["trial_id"], j["ref"], j["trigger_kind"], j["payload"]
    if out.get("skip"):
        return out
    if kind == "refresh":
        return store.reconcile(cur, tid, out["records"])
    if kind == "search":
        cur.execute(
            """UPDATE proactive_work SET seen=(%s::text[]||seen)[1:300],
             search_at=CASE WHEN %s THEN now()+interval '12 hours' END,
             status=CASE WHEN %s THEN status ELSE 'searched' END,version=version+1,updated_at=now()
             WHERE trial_id=%s AND id=%s AND version=%s AND status='approved'""",
            (out["keys"], out["monitor"], out["monitor"], tid, p["id"], p["version"]),
        )
        if cur.rowcount and out["stories"]:
            store.enqueue(cur, tid, ref, "discovery", {"stories": out["stories"]})
        return {"stories": out["stories"], "found": len(out["stories"])}
    if kind == "write":
        op = p["request"]["opportunity"]
        for pin in op["basis"]:
            if pin not in out["basis"]:
                out["basis"].append(pin)
        saved = save_work(cur, j, op, out["text"], out["basis"])
        return {**out, "saved": saved, "title": op["title"]}
    request = out.pop("request")
    packets = out.pop("packets")
    links = out.pop("links")
    evidence.remember_inputs(cur, tid, packets)
    if packets:
        store.readable(cur, tid)
    hours = out.get("hours") or (24 if request["evidence"][0].get("day") else 168)
    now = datetime.fromisoformat(request["now"])
    next_review = now + timedelta(hours=hours)
    event = request["evidence"][0]
    if event.get("day"):
        due = datetime.fromisoformat(event["day"]).replace(tzinfo=now.tzinfo, hour=9)
        if event["kind"] == "event" and event.get("recorded_at"):
            due = datetime.fromisoformat(event["recorded_at"])
        for lead in (48, 4):
            window = due - timedelta(hours=lead)
            if now < window < next_review:
                next_review = window
    note = {"links": links}
    if out.get("note"):
        note.update(text=out["note"], basis=out["basis"])
    cur.execute(
        """UPDATE proactive_subjects SET note=note||%s,
        review_at=%s,active=active OR %s,version=version+1
        WHERE trial_id=%s AND ref=%s RETURNING version""",
        (Jsonb(note), next_review, bool(out.get("basis")), tid, ref),
    )
    version = cur.fetchone()["version"]
    for op in out.get("actions", []):
        if p.get("incoming"):
            for pin in out["basis"]:
                if pin.get("incoming") and pin not in op["basis"]:
                    op["basis"].append(pin)
        op["id"] = str(uuid4())
        if op["target"]:
            op["target_version"] = next(
                x["version"] for x in request["work"] if x["id"] == op["target"]
            )
        if op["action"] in {"prepare", "decision"}:
            store.enqueue(
                cur,
                tid,
                ref,
                "write",
                {"version": version, "request": {**request, "opportunity": op}},
            )
        else:
            op["saved"] = save_work(cur, j, op, op["query"], op["basis"])
    return out


def locked(cur, t):
    cur.execute(
        """SELECT version FROM project_brief_trials WHERE trial_id=%s AND owner_email=%s
        AND lease_token=%s AND lease_until>now() AND stopped_at IS NULL FOR UPDATE""",
        (t["trial_id"], t["owner_email"], t["lease_token"]),
    )
    return cur.fetchone()


def release(cur, t, delay=0):
    cur.execute(
        """UPDATE project_brief_trials SET lease_until=NULL,lease_token=NULL,
        retry_at=clock_timestamp()+make_interval(secs=>%s) WHERE trial_id=%s AND lease_token=%s""",
        (delay, t["trial_id"], t["lease_token"]),
    )


def tick():
    if not db.GRAPH_TASK_SCHEMA:
        return False
    t = claim()
    if not t:
        return False
    started = time.monotonic()
    j = None
    stage = "dispatch"
    try:
        with store.session(t["owner_email"]) as cur:
            if not locked(cur, t):
                return True
            j = schedule(cur, t)
            if not j:
                release(cur, t, 2)
                return True
        stage = j["trigger_kind"]
        logger.info(
            "[proactive] start stage=%s attempt=%d replay=%s",
            stage,
            j["attempts"] + 1,
            bool(j["payload"].get("replay")),
        )
        with llm_admission.background_work("proactive", poll_seconds=5):
            out = run(t, j)
        stage = "save"
        with store.session(t["owner_email"]) as cur:
            current = locked(cur, t)
            if not current:
                return True
            if current["version"] != t["version"] and j["trigger_kind"] != "search":
                release(cur, t)
                return True
            if "screened" in out:
                save_screen(cur, t, out)
                release(cur, t)
                return True
            if j["trigger_kind"] != "refresh":
                store.readable(cur, t["trial_id"])
            if j["ref"] and not out.get("skip"):
                req = out.get("request", j["payload"].get("request", {}))
                store.visible(
                    cur,
                    t["trial_id"],
                    [
                        j["ref"],
                        *[x["subject"] for x in req.get("evidence", []) if x.get("subject")],
                    ],
                )
            result = apply(cur, t, j, out)
            result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            cur.execute(
                "UPDATE proactive_jobs SET finished_at=now(),result=%s WHERE id=%s",
                (Jsonb(result), j["id"]),
            )
            release(cur, t)
            cur.execute(
                """SELECT count(*) pending,extract(epoch FROM now()-min(created_at))::int oldest_seconds
                FROM proactive_jobs WHERE trial_id=%s AND finished_at IS NULL AND due<=now()""",
                (t["trial_id"],),
            )
            counts = cur.fetchone()
        logger.info(
            "[proactive] completed trigger=%s route=%s vote=%s score=%s opportunities=%d saved=%s found=%s elapsed_ms=%d pending=%d oldest_s=%s subjects=%s changed=%s",
            j["trigger_kind"],
            result.get("route"),
            result.get("vote"),
            result.get("confidence"),
            len(result.get("actions", [])),
            result.get("saved"),
            result.get("found"),
            result["elapsed_ms"],
            counts["pending"],
            counts["oldest_seconds"],
            result.get("subjects"),
            result.get("changed"),
        )
    except llm_admission.BackgroundDeferred as exc:
        with store.session(t["owner_email"]) as cur:
            release(cur, t, exc.delay)
        logger.info("[proactive] deferred stage=%s delay_s=%s", stage, exc.delay)
    except Exception as exc:
        detail = model.brief.rejection_detail(exc)
        if isinstance(exc, news_feeds._TavilyAccessError):
            detail = f"search_http_{exc.status}"
        elif stage == "search" and isinstance(exc, RuntimeError):
            detail = "search_unavailable"
        logger.warning(
            "[proactive] failed stage=%s trigger=%s attempt=%d error=%s reason=%s sqlstate=%s elapsed_ms=%d",
            stage,
            j["trigger_kind"] if j else None,
            j["attempts"] + 1 if j else 1,
            type(exc).__name__,
            detail,
            getattr(exc, "sqlstate", None),
            round((time.monotonic() - started) * 1000),
        )
        with store.session(t["owner_email"]) as cur:
            if locked(cur, t):
                if j:
                    retry = j["trigger_kind"] == "refresh" or j["attempts"] < 2
                    cur.execute(
                        """UPDATE proactive_jobs SET attempts=attempts+1,result=%s,
                        due=now()+make_interval(secs=>%s),finished_at=CASE WHEN %s THEN NULL ELSE now() END
                        WHERE id=%s""",
                        (
                            Jsonb({"stage": stage, "error": detail}),
                            min(600, 15 * (j["attempts"] + 1)),
                            retry,
                            j["id"],
                        ),
                    )
                release(cur, t, 0 if j else 30)
    return True
