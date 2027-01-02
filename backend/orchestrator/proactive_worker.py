"""One leased turn per trial. Never hold a connection during inference or web access."""

import time
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

import db
import feedback_trace
import llm_admission
import news_feeds
import proactive as store
import proactive_model as model
import proactive_recovery as recovery
import proactive_research as research
import project_brief_evidence as evidence
import project_brief_trials as trials
import work_decisions
import work_resolution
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
            ORDER BY retry_at LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED)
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


def reply_subjects(cur, tid, parent):
    parent_ref = f"source:{parent['source_id']}"
    cur.execute(
        """SELECT ref FROM proactive_subjects WHERE trial_id=%s AND active AND NOT note?'paused'
        AND record->>'kind'<>'proposal' AND NOT coalesce(note->'excluded','[]') ? %s
        AND (ref=%s OR record->'citations' @> %s OR proactive_source_refs(note->'basis') @> %s::text[]
             OR ref IN (SELECT w.ref FROM proactive_work w WHERE w.trial_id=%s AND NOT w.withheld AND proactive_source_refs(w.basis) @> %s::text[]))""",
        (
            tid,
            parent_ref,
            parent_ref,
            Jsonb([{"source_id": parent["source_id"]}]),
            [parent_ref],
            tid,
            [parent_ref],
        ),
    )
    return [x["ref"] for x in cur.fetchall()]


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
        parent = (
            work_resolution.reply_parent(cur, t["owner_email"], packet["source_id"])
            if packet["kind"] == "message"
            else None
        )
        if parent:
            parent_ref = f"source:{parent['source_id']}"
            direct.extend(reply_subjects(cur, tid, parent))
            if not any(x["ref"] == parent_ref for x in context):
                cur.execute(
                    f"""{evidence.SOURCE_NODES} WHERE s.source_id=%s AND s.owner_email=graph_session_owner()
                    AND {evidence.READABLE.format(node="o.node_id")}""",
                    (parent["source_id"],),
                )
                original = cur.fetchone()
                if original and evidence.usable(original):
                    context = [*context, evidence.source_packet(original)]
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
            linked = ref in direct or (
                [membership, container] in (s["links"] or [])
                or ref in {"project:" + p for p in packet.get("linked_projects", [])}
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
        if parent:
            logger.info(
                "[work_resolution] stage=route lane=trial explicit_reply=true candidates=%d",
                len(targets),
            )
        recovery.remember(cur, tid, [packet, *context])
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


CURRENT_BURST = 4
BACKGROUND = ("initial", "clock")


def next_review(cur, t):
    """Finish planned writes before sibling discoveries can advance their subject version."""
    streak = t["state"].get("current_reviews", 0)
    cur.execute(
        """SELECT id FROM proactive_jobs WHERE trial_id=%s AND NOT withheld
        AND finished_at IS NULL AND due<=now()
        ORDER BY CASE WHEN trigger_kind IN ('refresh','write') THEN 0
            WHEN trigger_kind IN ('correction','manual','discovery','investigation','search') THEN 1
            WHEN attempts>0 THEN 2
            WHEN trigger_kind=ANY(%s) THEN
                CASE WHEN payload?'retry_requested' OR payload?'replay' THEN 2 ELSE %s END
            ELSE 4 END,due,id LIMIT 1""",
        (t["trial_id"], list(BACKGROUND), 3 if streak >= CURRENT_BURST else 5),
    )
    first = cur.fetchone()
    if not first:
        return None
    cur.execute("SELECT * FROM proactive_jobs WHERE id=%s", (first["id"],))
    return cur.fetchone()


def record_turn(cur, t, j):
    # Advance only on commit. A busy gateway must not consume a reserved turn.
    kind = j["trigger_kind"]
    if kind not in (*BACKGROUND, "arrival", "change"):
        return
    streak = t["state"].get("current_reviews", 0)
    new = 0 if kind in BACKGROUND else min(CURRENT_BURST, streak + 1)
    if new != streak:
        cur.execute(
            """UPDATE project_brief_trials SET state=jsonb_set(state,'{current_reviews}',to_jsonb(%s::int))
            WHERE trial_id=%s""",
            (new, t["trial_id"]),
        )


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
        AND NOT withheld AND status='approved' AND search_at<=now()
        RETURNING id,ref,version,input_refs,model_calls)
        INSERT INTO proactive_jobs(trial_id,ref,trigger_kind,payload,input_refs,model_calls)
        SELECT %s,ref,'search',jsonb_build_object('id',id,'version',version),input_refs,
          coalesce((SELECT jsonb_agg(c ORDER BY ord)
           FROM jsonb_array_elements(model_calls) WITH ORDINALITY AS x(c,ord)
           WHERE c->>'stage'<>'search'),'[]') FROM due""",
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
    return next_review(cur, t)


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
        **(
            {
                "assignee": "owner"
                if "self" in r.get("subjects", [])
                else "other"
                if any(x.startswith(("contact:", "identity:")) for x in r.get("subjects", []))
                else "unknown"
            }
            if r["kind"] == "task"
            else {}
        ),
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
                "forwarded",
                "context_only",
                "occurred_at",
                "container",
                "entity_id",
                "historical_import",
            )
            if k in packet
        },
        **(
            {"speaker": "owner"}
            if packet["kind"] == "chat" and not packet.get("context_only")
            else {}
        ),
        "text": "\n".join(packet["passages"])[:1250],
    }


def owner_names(cur):
    cur.execute("""SELECT display_name,aliases FROM contacts
        WHERE EXISTS(SELECT FROM unnest(emails) addr WHERE lower(addr)=lower(graph_session_owner()))""")
    return list(
        dict.fromkeys(
            name
            for row in cur.fetchall()
            for name in [row["display_name"], *(row["aliases"] or [])]
            if name
        )
    )


def sources(pins):
    ids = {}
    for pin in pins:
        ref = pin.get("ref", "")
        if ref.startswith("source:") and ref[7:].isdigit():
            ids[int(ref[7:])] = None
        for c in pin.get("citations", []):
            if c.get("source_id"):
                ids[int(c["source_id"])] = None
    return list(ids)


def related_work(cur, tid, record, pins, target=None):
    # Sibling claims can be learned separately from one message. Rank by
    # original source before shared project, never by title similarity.
    ref = record["id"]
    refs = {ref, record.get("root", ref)}
    refs.update(x for x in record.get("subjects", []) if x.startswith(("project:", "event:")))
    refs.update(x["subject"] for x in pins if x.get("subject"))
    refs = list(refs)
    source_refs = [f"source:{i}" for i in sources(pins)]
    cur.execute(
        """SELECT id::text,title,kind,status,pinned,
          CASE WHEN id=%s THEN body ELSE left(body,500) END body,
          version,links,proactive_source_refs(basis) AS sources,
          jsonb_path_query_array(basis,'$[*].subject') AS cited
        FROM proactive_work w WHERE trial_id=%s AND NOT withheld AND (
          id=%s OR proactive_source_refs(basis) && %s::text[] OR links && %s OR
          ref IN (SELECT ref FROM proactive_subjects WHERE trial_id=%s AND record->>'root'=ANY(%s)))
        ORDER BY (id IS NOT DISTINCT FROM %s::uuid) DESC,
          (proactive_source_refs(basis) && %s::text[]) DESC,(ref=%s) DESC,updated_at DESC,id LIMIT 20""",
        (target, tid, target, source_refs, refs, tid, refs, target, source_refs, ref),
    )
    works = cur.fetchall()
    visible = set()
    for w in works:
        visible.update(w.pop("links"))
        visible.update(w.pop("cited"))
    store.visible(cur, tid, visible)
    return works


def turns(cur, basis, excluded):
    # The next few replies and the most recent turns can settle an old
    # request. Use message time, including on out-of-order imports.
    ids = sources(basis)[:3]
    if not ids:
        return []
    cur.execute(
        f"""WITH anchors AS MATERIALIZED (
        SELECT source_id,kind,learning_context_id,learning_at FROM intelligence_sources
        WHERE owner_email=graph_session_owner() AND source_id=ANY(%s)
          AND kind IN ('message','chat') AND learning_context_id IS NOT NULL
    ), relevant AS MATERIALIZED (
        SELECT source_id FROM anchors UNION
        SELECT next.source_id FROM anchors a CROSS JOIN LATERAL (
            (SELECT source_id FROM intelligence_sources n
             WHERE n.owner_email=graph_session_owner() AND n.kind=a.kind
             AND n.learning_context_id=a.learning_context_id AND n.duplicate_of_source_id IS NULL
             AND (n.learning_at,n.source_id)>(a.learning_at,a.source_id)
             ORDER BY n.learning_at,n.source_id LIMIT 3)
            UNION ALL
            (SELECT source_id FROM intelligence_sources n
             WHERE n.owner_email=graph_session_owner() AND n.kind=a.kind
             AND n.learning_context_id=a.learning_context_id AND n.duplicate_of_source_id IS NULL
             AND (n.learning_at,n.source_id)>(a.learning_at,a.source_id)
             ORDER BY n.learning_at DESC,n.source_id DESC LIMIT 3)
        ) next
    )
    {evidence.SOURCE_NODES} JOIN relevant USING(source_id)
    WHERE s.owner_email=graph_session_owner() AND {evidence.READABLE.format(node="o.node_id")}
    AND NOT EXISTS (SELECT FROM intelligence_sources newer WHERE newer.owner_email=s.owner_email
         AND newer.kind=s.kind AND newer.entity_id=s.entity_id AND newer.source_id>s.source_id)
    ORDER BY s.learning_at,s.source_id""",
        (ids,),
    )
    return [
        evidence.source_packet(row)
        for row in cur.fetchall()
        if evidence.usable(row) and f"source:{row['source_id']}" not in excluded
    ]


def resolution_packets(cur, owner, basis, excluded, record=None):
    """Exact graph neighbors first, then other original sources in linked projects."""
    import intelligence
    import intelligence_graph

    linked = work_resolution.related_sources(cur, owner, sources(basis))
    projects = []
    query = ""
    if record:
        query = intelligence._query(record.get("title") or "")
        projects = [
            {"project_id": ref.partition(":")[2]}
            for ref in dict.fromkeys([record["id"], *record.get("subjects", [])])
            if ref.startswith("project:")
        ][:2]
    if projects:
        _, _, records = intelligence_graph.project_context(cur, owner, projects, query)
        linked.extend(records)
    if not linked:
        return []
    rows = intelligence_graph.original_sources(
        cur,
        owner,
        linked,
        lambda c, r, o: intelligence._current(c, r, o, lock=False),
        query=query,
        chunk_size=intelligence.CHUNK_SIZE,
        limit=8,
    )
    ids = [
        r["source_id"]
        for r in rows
        if evidence.usable(r) and f"source:{r['source_id']}" not in excluded
    ]
    if not ids:
        return []
    cur.execute(
        f"""{evidence.SOURCE_NODES} WHERE s.source_id=ANY(%s) AND s.owner_email=graph_session_owner()
        AND {evidence.READABLE.format(node="o.node_id")} ORDER BY array_position(%s::bigint[],s.source_id)""",
        (ids, ids),
    )
    return [evidence.source_packet(row, query) for row in cur.fetchall()]


def extend_evidence(pins, packets, more):
    known = {pin.get("ref") for pin in pins}
    for packet in more:
        if packet["ref"] not in known:
            known.add(packet["ref"])
            pins.append(excerpt(packet))
            packets.append(packet)


def investigate(cur, t, s, focus, pins, packets):
    excluded = set(s["note"].get("excluded", []))
    related, more, missing = research.investigate(
        cur, t["trial_id"], t["owner_email"], focus, excluded,
        {p["subject"] for p in pins if p.get("subject")},
    )
    store.visible(cur, t["trial_id"], [x["id"] for x in related])
    for r in related:
        if not recovery.references([record_pin(r)]) & excluded:
            pin = record_pin(r)
            if r["kind"] == "proposal":
                pin["context_only"] = True
            pins.append(pin)
    before = len(packets)
    extend_evidence(pins, packets, more)
    counts = {"subjects": len(related), "sources": len(packets) - before, "partial": bool(missing)}
    logger.info("[proactive] stage=investigate subjects=%d sources=%d partial=%s",
                counts["subjects"], counts["sources"], counts["partial"])
    return counts


def writing_context(cur, t, j, s):
    tid, p = t["trial_id"], j["payload"]
    req = p["request"].copy()
    op = req["opportunity"]
    if s["version"] != p["version"]:
        return None
    if p.get("checklist"):
        cur.execute(
            """SELECT 1 FROM proactive_work WHERE trial_id=%s AND NOT withheld AND id=%s AND version=%s
            AND status='ready' AND NOT pinned AND presentation->>'form'='offer_checklist'""",
            (tid, p["checklist"], op["target_version"]),
        )
        if not cur.fetchone():
            return None
    pins = list(req["evidence"])
    store.visible(cur, tid, [x["subject"] for x in pins if x.get("subject")])
    excluded = s["note"].get("excluded", [])
    packets = []
    extend_evidence(pins, packets, turns(cur, op["basis"], excluded))
    extend_evidence(
        pins, packets, resolution_packets(cur, t["owner_email"], op["basis"], excluded, s["record"])
    )
    # Refresh here, not just when planning. Other queued writes may have landed.
    req["investigation_counts"] = investigate(
        cur, t, s, op.get("focus") or op["title"], pins, packets
    )
    req.update(
        work=related_work(cur, tid, s["record"], pins, op["target"]),
        owner_names=owner_names(cur),
        evidence=pins,
        requested_checklist=bool(p.get("checklist")),
        now=datetime.now(ZoneInfo(t["state"]["zone"])).isoformat(),
    )
    return req, packets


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
    pins.extend({**story, "discovery": True} for story in p.get("stories", []))
    if p.get("investigation"):
        for pin in p["investigation"].get("basis", []):
            if pin not in pins and pin.get("ref") not in excluded:
                pins.append(pin)
    # Prior claims aren't evidence. Carry forward only their original source excerpts.
    for pin in s["note"].get("basis", []):
        if pin.get("ref") and pin.get("ref") != p.get("incoming", {}).get("ref"):
            pins.append({k: v for k, v in pin.items() if k not in {"incoming", "discovery"}})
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
    anchors = [pins[0], *(pin for pin in pins if pin.get("ref"))]
    extend_evidence(pins, packets, turns(cur, anchors, excluded))
    extend_evidence(pins, packets, resolution_packets(cur, t["owner_email"], anchors, excluded))
    if j["trigger_kind"] == "investigation":
        investigate(cur, t, s, p["investigation"]["focus"], pins, packets)
    data = {
        "work": related_work(cur, tid, r, pins),
        "owner_names": owner_names(cur),
        "now": datetime.now(ZoneInfo(t["state"]["zone"])).isoformat(),
        "trigger": j["trigger_kind"],
        "subject": ref,
        **({"investigation": p["investigation"]} if p.get("investigation") else {}),
        "prior": s["note"].get("text", ""),
        "correction": s["correction"],
        "unconfirmed": [x["title"] for x in related if x["kind"] == "proposal"],
        "evidence": pins,
    }
    return data, packets, links


class InputsUnavailable(Exception):
    """Leave the read snapshot before rechecking and repairing the trial."""


def current_job(cur, t, j):
    current = lease(cur, t, lock=False)
    if not current or current["version"] != t["version"]:
        return False
    recovery.check_scope(cur, "load")
    if recovery.unavailable(cur, t["trial_id"]):
        raise InputsUnavailable
    cur.execute(
        "SELECT 1 FROM proactive_jobs WHERE trial_id=%s AND id=%s AND NOT withheld AND finished_at IS NULL",
        (t["trial_id"], j["id"]),
    )
    return bool(cur.fetchone())


def load(t, j):
    tid, ref, kind, p = t["trial_id"], j["ref"], j["trigger_kind"], j["payload"]
    with store.session(t["owner_email"], snapshot=True) as cur:
        if not current_job(cur, t, j):
            return None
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
        origin = p.get("investigation") or p.get("request", {}).get("investigation")
        if origin:
            cur.execute(
                """SELECT 1 FROM proactive_work WHERE trial_id=%s AND id=%s AND NOT withheld
                AND (status IN ('approved','searched') OR (status='blocked' AND %s))
                AND coalesce(presentation->>'generation','')=%s""",
                (tid, origin["id"], origin.get("internal", False), origin["generation"]),
            )
            if not cur.fetchone():
                return None
        if kind == "search":
            cur.execute(
                """SELECT body,kind,seen,title,basis,links,presentation FROM proactive_work
                WHERE trial_id=%s AND NOT withheld AND id=%s AND status='approved' AND version=%s""",
                (tid, p["id"], p["version"]),
            )
            search = cur.fetchone()
            if not search:
                return None
            store.visible(cur, tid, search["links"])
            info = search["presentation"]
            pins = [record_pin(s["record"]), *search["basis"]]
            packets = []
            extend_evidence(pins, packets, turns(cur, pins, s["note"].get("excluded", [])))
            counts = investigate(cur, t, s, info.get("focus") or search["title"], pins, packets)
            j["input_refs"] = sorted(recovery.references(pins) | set(j["input_refs"] or []))
            return {
                **search, "purpose": info.get("purpose") or search["title"],
                "correction": s["correction"], "evidence": pins, "packets": packets,
                "owner_names": owner_names(cur), "investigation_counts": counts,
                "now": datetime.now(ZoneInfo(t["state"]["zone"])).isoformat(),
            }
        arg = writing_context(cur, t, j, s) if kind == "write" else context(cur, t, j, s)
        if arg:
            request = arg[0]
            refs = recovery.references(request["evidence"])
            refs.update(j["input_refs"] or [])
            if request.get("prior"):
                refs.update(s["note_refs"] or [])
            j["input_refs"] = sorted(refs)
        return arg


discover = research.discover


def search_public(t, arg):
    verdict = research.check(arg)
    result = {
        "guard": verdict, "purpose": arg["purpose"], "query": arg["body"],
        "channel": research.channel(arg),
        "investigation_counts": arg["investigation_counts"], "packets": arg["packets"],
    }
    if verdict != "public_gap":
        return {**result, "outcome": "blocked"}
    with store.session(t["owner_email"]) as cur:
        # A pause, correction or redirect during review invalidates permission to dispatch.
        current = locked(cur, t)
        if not current or current["version"] != t["version"]:
            return {"skip": True, "outcome": "superseded"}
        state, cached = research.reserve(cur, t["trial_id"], research.cache_key(arg))
    if state == "budget":
        return {**result, "outcome": "budget"}
    return {**result, **discover(arg, cached)}


def screen_key(record):
    # A queued batch may be reviewed on a later turn. Compare the same
    # evidence, work and local calendar day without retaining a second copy.
    return feedback_trace.digest({**record, "now": record.get("now", "")[:10]})


def screen(t, j):
    """Batch first looks with the same evidence and routing question as single intake."""
    if (
        j["trigger_kind"] != "initial"
        or not j["ref"].startswith(("knowledge:", "topic:"))
        or j["payload"]
        or j["attempts"]
    ):
        return None
    with store.session(t["owner_email"], snapshot=True) as cur:
        if not current_job(cur, t, j):
            return None
        cur.execute(
            """WITH candidates AS MATERIALIZED (
              SELECT id,trial_id,ref,due FROM proactive_jobs
              WHERE trial_id=%s AND trigger_kind='initial' AND finished_at IS NULL
                AND NOT withheld AND attempts=0 AND payload='{}' AND due<=now()
              ORDER BY due,id LIMIT 16
            )
            SELECT j.id,s.ref,s.record,s.note,s.correction FROM candidates j
            JOIN proactive_subjects s USING(trial_id,ref)
            WHERE s.version=1 AND s.active AND s.correction='' AND s.note='{}'
              AND s.record->>'kind' IN ('knowledge','topic')
            ORDER BY j.due,j.id LIMIT 4""",
            (t["trial_id"],),
        )
        rows = cur.fetchall()
        if len(rows) < 2 or rows[0]["id"] != j["id"]:
            return None
        store.visible(cur, t["trial_id"], [row["ref"] for row in rows])
        records, packets = [], []
        refs = set()
        for row in rows:
            data, sources, _ = context(cur, t, j, row)
            records.append(work_decisions.compact(data))
            row["screen_key"] = screen_key(records[-1])
            packets.extend(sources)
            refs.update(recovery.references(data["evidence"]))
    # All rows reference the same private model call. Retain all its dependencies.
    j["input_refs"] = sorted(refs)
    decisions = model.screen(records)
    return {"screened": rows, "votes": decisions, "packets": packets, "input_refs": j["input_refs"]}


def save_screen(cur, t, out):
    rows = out["screened"]
    store.visible(cur, t["trial_id"], [row["ref"] for row in rows])
    cur.execute(
        """SELECT count(*) AS n FROM proactive_jobs j JOIN proactive_subjects s USING(trial_id,ref)
        WHERE j.trial_id=%s AND j.id=ANY(%s) AND NOT j.withheld AND j.finished_at IS NULL
          AND s.version=1 AND s.active AND s.correction='' AND s.note='{}'""",
        (t["trial_id"], [row["id"] for row in rows]),
    )
    if cur.fetchone()["n"] != len(rows):
        return []
    skipped = []
    for row, vote in zip(rows, out["votes"], strict=True):
        cur.execute(
            "UPDATE proactive_jobs SET model_calls=%s,input_refs=%s WHERE id=%s",
            (Jsonb(out["model_calls"]), out["input_refs"], row["id"]),
        )
        vote = work_decisions.intake_policy(vote, audit=row["id"] % 20 == 0)
        if vote["route_reason"] == "quiet":
            result = {
                "route": "decision",
                **vote,
                "reason": "No immediate work indicated by this standing subject.",
            }
            skipped.append(result)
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
                (Jsonb({"screened": True, "screen_vote": vote, "screen_key": row["screen_key"]}), row["id"]),
            )
    logger.info(
        "[proactive] screening subjects=%d quiet=%d escalated=%d",
        len(rows),
        len(skipped),
        len(rows) - len(skipped),
    )
    return skipped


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
        return search_public(t, arg)
    if kind == "write":
        request, packets = arg
        return {
            **model.write(request, audit=j["id"] % 20 == 0), "packets": packets,
            "investigation_counts": request["investigation_counts"],
            "purpose": request["opportunity"]["purpose"],
            "research": request.get("investigation", {}).get("purpose"),
        }
    data, packets, links = arg
    force = (
        kind in {"manual", "correction", "discovery", "investigation", "change"}
        or (j["payload"].get("screened") and not j["payload"].get("screen_vote"))
        or j["payload"].get("replay")
        or j["payload"].get("retry_requested")
        or (kind == "initial" and data["evidence"][0]["kind"] == "project")
    )
    screened = j["payload"].get("screen_vote")
    if screened and j["payload"].get("screen_key") != screen_key(work_decisions.compact(data)):
        # No paired comparison for a superseded vote. Review current evidence independently.
        force = True
    try:
        result = model.assess(
            data,
            force,
            audit=j.get("id", 1) % 20 == 0,
            screened=None if force else screened,
        )
    except model.UncitedArrival:
        return {**model.silence("uncited_arrival"), "skip": True}
    if result.get("skip"):
        return result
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
    if kind in {"discovery", "investigation"}:
        result["research"] = data.get("investigation", {}).get("purpose")
        result["found"] = len(j["payload"].get("stories", []))
        logger.info("[proactive] stage=discovery origin=%s sources=%d outcome=%s actions=%d",
                    data.get("investigation", {}).get("kind", "feed"), result["found"],
                    result.get("routing_outcome", "withheld"), len(result.get("actions", [])))
    return {**result, "request": data, "packets": packets, "links": links}


def save_work(cur, j, op, body, basis, presentation=None):
    tid, ref = j["trial_id"], j["ref"]
    target = op["target"]
    # Replaying a create must never overwrite a later edit or revive a dismissal.
    if not target:
        cur.execute("SELECT 1 FROM proactive_work WHERE trial_id=%s AND id=%s", (tid, op["id"]))
        if cur.fetchone():
            return False
    kind = op["action"]
    status = "approved" if kind in research.SEARCHES else "ready"
    if target:
        cur.execute(
            """SELECT * FROM proactive_work WHERE trial_id=%s AND id=%s
            AND NOT withheld AND NOT pinned AND status IN ('ready','proposed','approved') AND version=%s""",
            (tid, target, op["target_version"]),
        )
        old = cur.fetchone()
        if not old:
            return False
        if kind == "retire":
            cur.execute(
                """UPDATE proactive_work SET status='retired',search_at=NULL,updated_at=now(),
                    version=version+1,model_calls=%s WHERE trial_id=%s AND id=%s""",
                (Jsonb(j["model_calls"]),tid, target),
            )
            return True
        if old["kind"] != kind or kind in research.SEARCHES:
            return False
    links = list(dict.fromkeys([ref, *op["links"]]))
    if kind == "task":
        links.extend(p["subject"] for p in basis if p.get("kind") == "task"
                     and p.get("subject") and p["subject"] not in links)
    cur.execute(
        """SELECT id FROM proactive_work WHERE trial_id=%s AND NOT withheld AND kind=%s AND links && %s
        AND (lower(title)=lower(%s) OR lower(body)=lower(%s)) AND (%s::uuid IS NULL OR id<>%s) LIMIT 1""",
        (tid, kind, links, op["title"], body, target, target),
    )
    if cur.fetchone():
        return False
    cur.execute(
        """INSERT INTO proactive_work(trial_id,id,ref,kind,title,body,links,basis,status,presentation,input_refs,model_calls,search_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END)
        ON CONFLICT(trial_id,id) DO UPDATE SET title=excluded.title,body=excluded.body,basis=excluded.basis,presentation=excluded.presentation,
           updated_at=now(),version=proactive_work.version+1,input_refs=excluded.input_refs,model_calls=excluded.model_calls,
           links=ARRAY(SELECT DISTINCT unnest(proactive_work.links||excluded.links))""",
        (
            tid,
            target or op["id"],
            ref,
            kind,
            op["title"],
            body,
            links,
            Jsonb(basis),
            status,
            Jsonb(presentation or {}),
            j["input_refs"],
            Jsonb(j.get("model_calls", [])),
            kind in research.SEARCHES,
        ),
    )
    return True


def save_search(cur, j, out):
    tid, p = j["trial_id"], j["payload"]
    out.pop("packets", None)
    state = out["outcome"]
    summary = {k: out[k] for k in ("outcome", "guard", "found", "received", "pages", "investigation_counts") if k in out}
    summary["checked"] = datetime.now(ZoneInfo("UTC")).isoformat()
    cur.execute(
        """UPDATE proactive_work SET seen=(%s::text[]||seen)[1:300],
         search_at=CASE WHEN %s='budget' THEN (date_trunc('day',now() AT TIME ZONE 'UTC')+interval '1 day') AT TIME ZONE 'UTC'
             WHEN %s AND kind='monitor' THEN now()+interval '12 hours' END,
         status=CASE WHEN %s='blocked' THEN 'blocked' WHEN %s='budget' OR kind='monitor' THEN status ELSE 'searched' END,
         presentation=presentation||%s,model_calls=%s,input_refs=%s,version=version+1,updated_at=now()
         WHERE trial_id=%s AND id=%s AND version=%s AND status='approved' AND NOT withheld
         RETURNING basis,presentation,kind""",
        (out.pop("keys", []), state, state != "blocked", state, state,
         Jsonb({"last_run": summary}), Jsonb(j["model_calls"]), j["input_refs"], tid, p["id"], p["version"]),
    )
    row = cur.fetchone()
    if not row:
        return {"skip": True, "outcome": "superseded"}
    internal = out["guard"] == "already_answered" and row["kind"] == "research"
    if out.get("stories") or internal:
        origin = {
            "internal": internal, "focus": row["presentation"].get("focus") or out["purpose"],
            "id": p["id"], "generation": row["presentation"].get("generation", ""),
            "purpose": out["purpose"], "query": out["query"], "kind": row["kind"], "basis": row["basis"],
        }
        store.enqueue(cur, tid, j["ref"], "investigation" if internal else "discovery",
                      {"stories": out.get("stories", []), "investigation": origin},
                      input_refs=j["input_refs"], calls=j["model_calls"])
    logger.info(
        "[proactive] stage=research kind=%s channel=%s guard=%s outcome=%s received=%d fresh=%d pages=%d",
        row["kind"], out.get("channel"), out["guard"], state,
        out.get("received", 0), out.get("found", 0), out.get("pages", 0),
    )
    return out


def apply(cur, t, j, out):
    tid, ref, kind, p = t["trial_id"], j["ref"], j["trigger_kind"], j["payload"]
    if out.get("skip"):
        return out
    if kind == "refresh":
        return store.reconcile(cur, tid, out["records"])
    if kind == "search":
        return save_search(cur, j, out)
    if out.get("resolution_refs") and not work_resolution.current_pair(
        cur, t["owner_email"], [int(ref.removeprefix("source:")) for ref in out["resolution_refs"]]
    ):
        logger.info("[work_resolution] stage=guard lane=trial result=stale_pair")
        if kind != "manual":
            store.enqueue(cur, tid, ref, "manual")
        return {"skip": True, "outcome": "superseded", "reason": "The supporting evidence changed."}
    if out.get("packets"):
        cur.execute(
            """SELECT EXISTS(SELECT FROM jsonb_to_recordset(%s) AS a(kind text, entity_id text,source_id bigint)
            JOIN intelligence_sources newer ON newer.kind=a.kind AND newer.entity_id=a.entity_id
            AND newer.owner_email=graph_session_owner() AND newer.source_id>a.source_id) AS stale""",
            (
                Jsonb(
                    [{k: x[k] for k in ("kind", "entity_id", "source_id")} for x in out["packets"]]
                ),
            ),
        )
        if cur.fetchone()["stale"]:
            if kind != "manual":
                store.enqueue(cur, tid, ref, "manual")
            return {
                "skip": True,
                "outcome": "superseded",
                "reason": "Evidence changed during review.",
            }
    if kind == "write":
        packets = out.pop("packets")
        out["turns"] = len(packets)
        if out.get("saved") is False:
            return out
        op = {**p["request"]["opportunity"], "title": out["title"]}
        for pin in op["basis"]:
            if pin not in out["basis"]:
                out["basis"].append(pin)
        out["presentation"].update(
            purpose=op["purpose"], investigation_counts=out["investigation_counts"],
            attempt_history=out["attempt_history"], reviewer=out.get("reviewer"),
            research=p["request"].get("investigation", {}).get("purpose"),
        )
        out["presentation"]["decisions"] = {
            "intake": work_decisions.signal(p.get("intake_vote")),
            "candidate": work_decisions.signal(out.get("review_vote")),
        }
        out["saved"] = save_work(cur, j, op, out["text"], out["basis"], out["presentation"])
        if not out["saved"]:
            out.update(outcome="duplicate_or_protected", reason="Existing work kept.")
        return out
    request = out.pop("request")
    out.pop("packets")
    links = out.pop("links")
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
        """UPDATE proactive_subjects SET model_calls=CASE WHEN %s THEN %s ELSE model_calls END,note=note||%s,note_refs=CASE WHEN %s THEN %s ELSE note_refs END,
        review_at=%s,active=active OR %s,version=version+1
        WHERE trial_id=%s AND ref=%s RETURNING version""",
        (
            bool(out.get("note")), Jsonb(j.get("model_calls", [])),
            Jsonb(note),
            bool(out.get("note")),
            j["input_refs"],
            next_review,
            bool(out.get("basis")),
            tid,
            ref,
        ),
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
        if op["action"] in {"prepare", "decision", "task"}:
            store.enqueue(
                cur,
                tid,
                ref,
                "write",
                {
                    "version": version,
                    "request": {**request, "opportunity": op},
                    "intake_vote": work_decisions.signal(out),
                },
                input_refs=j["input_refs"],
                calls=j.get("model_calls"),
            )
        else:
            op["saved"] = save_work(
                cur, j, op, op["query"], op["basis"],
                {"decisions": {"intake": work_decisions.signal(out)},
                 "purpose": op["purpose"], "focus": op.get("focus", ""),
                 "channel": op.get("channel", "news") if op["action"] == "monitor" else "web"},
            )
    return out


def lease(cur, t, *, lock):
    # Serialize writers while allowing new arrivals to check their trial FK.
    cur.execute(
        """SELECT version FROM project_brief_trials WHERE trial_id=%s AND owner_email=%s
        AND lease_token=%s AND lease_until>clock_timestamp() AND stopped_at IS NULL"""
        + (" FOR NO KEY UPDATE" if lock else ""),
        (t["trial_id"], t["owner_email"], t["lease_token"]),
    )
    return cur.fetchone()


def locked(cur, t):
    return lease(cur, t, lock=True)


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
        with llm_admission.background_work("proactive", poll_seconds=5), feedback_trace.operation(
            stage, j["model_calls"]
        ) as calls:
            j["model_calls"] = calls
            out = run(t, j)
        stage = "save"
        with store.session(t["owner_email"]) as cur:
            # Only the leased worker adds inputs. Validate the existing set
            # before locking the trial, then check the lease/version and any
            # new or reactivated packets inside the publication transaction.
            tid = t["trial_id"]
            refresh = j["trigger_kind"] == "refresh"
            if not refresh:
                recovery.check_scope(cur, "save")
                problems = recovery.unavailable(cur, tid)
            current = locked(cur, t)
            if not current:
                return True
            if current["version"] != t["version"] and (
                j["trigger_kind"] != "search" or out.get("skip")
            ):
                release(cur, t)
                return True
            if not refresh:
                packets = out.get("packets", [])
                recovery.remember(cur, tid, packets)
                nodes = None if problems else {p["node_id"] for p in packets}
                if (problems or nodes) and recovery.recover(cur, tid, "save", nodes=nodes):
                    release(cur, t)
                    return True
            record_turn(cur, t, j)
            if "screened" in out:
                skipped = save_screen(cur, t, {**out, "model_calls": calls})
                release(cur, t)
            else:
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
                    "UPDATE proactive_jobs SET finished_at=now(),result=%s,input_refs=%s,model_calls=%s WHERE id=%s",
                    (Jsonb(result), j["input_refs"], Jsonb(calls), j["id"]),
                )
                release(cur, t)
                cur.execute(
                    """SELECT count(*) pending,extract(epoch FROM now()-min(created_at))::int oldest_seconds
                    FROM proactive_jobs WHERE trial_id=%s AND NOT withheld AND finished_at IS NULL AND due<=now()""",
                    (t["trial_id"],),
                )
                counts = cur.fetchone()
        if "screened" in out:
            for item in skipped:
                work_decisions.log_intake(item, "initial", False)
            return True
        work_decisions.log_intake(result, j["trigger_kind"], j["id"] % 20 == 0)
        if j["trigger_kind"] == "write":
            logger.info(
                "[work_decision] stage=publish action=%s form=%s attempts=%d researched=%s saved=%s outcome=%s intake=%s candidate=%s elapsed_ms=%d",
                j["payload"].get("request", {}).get("opportunity", {}).get("action"),
                result.get("writer_form"), len(result.get("attempt_history", [])),
                bool(j["payload"].get("request", {}).get("investigation")), result.get("saved", False),
                result.get("outcome", "skipped"),
                work_decisions.signal(j["payload"].get("intake_vote")),
                work_decisions.signal(result.get("review_vote")),
                result["elapsed_ms"],
            )
        elif result.get("resolution"):
            logger.info(
                "[work_resolution] stage=commit lane=trial result=%s proof_count=%d actions=%d",
                result["resolution"],
                len(result.get("resolution_refs", [])),
                len(result.get("actions", [])),
            )
        logger.info(
            "[proactive] completed trigger=%s route=%s vote=%s score=%s opportunities=%d saved=%s found=%s elapsed_ms=%d pending=%d oldest_s=%s subjects=%s changed=%s outcome=%s turns=%s",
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
            result.get("outcome"),
            result.get("turns"),
        )
    except InputsUnavailable:
        with store.session(t["owner_email"]) as cur:
            if locked(cur, t):
                recovery.recover(cur, t["trial_id"], "load")
                release(cur, t)
    except store.SubjectUnavailable as exc:
        # A stale subject in a related card must not strand the current job.
        with store.session(t["owner_email"]) as cur:
            if locked(cur, t):
                denied = store.denied_subjects(cur, t["trial_id"], exc.refs)
                if denied:
                    recovery.recover(cur, t["trial_id"], stage, denied)
                release(cur, t)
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
                    if not retry and j["trigger_kind"] == "search":
                        cur.execute(
                            """UPDATE proactive_work SET search_at=now()+interval '12 hours'
                            WHERE trial_id=%s AND id=%s AND version=%s AND kind='monitor'
                              AND status='approved' AND NOT withheld""",
                            (t["trial_id"], j["payload"]["id"], j["payload"]["version"]),
                        )
                    cur.execute(
                        """UPDATE proactive_jobs SET attempts=attempts+1,result=%s,model_calls=%s,
                        due=now()+make_interval(secs=>%s),finished_at=CASE WHEN %s THEN NULL ELSE now() END
                        WHERE id=%s AND NOT withheld""",
                        (
                            Jsonb({"stage": stage, "error": detail}),
                            Jsonb(j["model_calls"]),
                            min(600, 15 * (j["attempts"] + 1)),
                            retry,
                            j["id"],
                        ),
                    )
                release(cur, t, 0 if j else 30)
    return True
