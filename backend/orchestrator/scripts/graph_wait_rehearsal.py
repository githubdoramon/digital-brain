"""Aggregate-only replay of archived synthetic conversations on a disposable local clone."""

import contextlib
import json
import logging
import os
import sys
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from graph_messenger_rehearsal import setup as install_messenger
from graph_rehearsal_db import local_rehearsal

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
counts = Counter()


def check(group, ok):
    if not ok:
        raise AssertionError(group)
    counts[group] += 1


def side_effects():
    import db

    # xmin changes on any row update, including attendance fields on events and draft proposals.
    with db.get_conn() as conn:
        counts_by_table = [
            conn.execute("SELECT count(*),sum(xmin::text::bigint) FROM " + table).fetchone()
            for table in ("todos", "events", "intelligence_proposals", "daily_briefings")
        ]
        counts_by_table.append(
            conn.execute(
                "SELECT count(*),sum(xmin::text::bigint) FROM graph_assertion_versions WHERE predicate='EVENT_CONTACT'"
            ).fetchone()
        )
        return counts_by_table


def run_case(case, order, index):
    from tryx.waproto import whatsapp_pb2 as wa

    import db
    import graph_saved_waits as waits
    import intelligence
    import messaging_archive as archive
    import top_of_mind
    from agents.daily_briefing import executor
    from messaging_normalization import Origin, Provider, normalize_message

    owner = f"graph-wait-{index}-{order}@example.invalid"
    self_id = "15555550101@s.whatsapp.net"
    peer = "15555550102@s.whatsapp.net"
    teams_history = case["case_id"] == "followup-changed-rsvp" and order == "history_first"
    provider = Provider.TEAMS if teams_history else Provider.WHATSAPP
    acc = archive.set_connection(owner, True, provider)
    if teams_history:
        source = {
            "archive_chat": "review@teams.chat",
            "title": "Synthetic chat",
            "kind": "chat",
            "source_metadata": {"chat_type": "oneOnOne"},
        }
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO messaging_sources(account_id,source_key,kind,title,selected,archive_chat,selection_version)
                VALUES(%s,'fixture','chat','synthetic',TRUE,%s,1)""",
                (acc["account_id"], source["archive_chat"]),
            )
            conn.commit()
    now = datetime.now(timezone.utc) - timedelta(days=1)
    events = case["packet"]["messages"]
    first = datetime.fromisoformat(events[0]["time"])
    by_ref = {m["ref"]: m for m in events}
    claims = case["packet"]["claims"]
    ids = {}

    def send(m, edit=False):
        stamp = now + (datetime.fromisoformat(m["time"]) - first)
        if teams_history:
            from teams_sync import projection

            item = {
                "id": m["ref"],
                "body": {"content": m["text"]},
                "createdDateTime": stamp.isoformat(),
                "from": {"user": {"id": "self" if m["outgoing"] else "peer"}},
            }
            r = projection(item, source, "tenant", "self", now - timedelta(days=1))
        else:
            proto = wa.Message()
            content = proto
            if edit:
                control = proto.protocolMessage
                control.type = 14
                control.key.id = m["ref"]
                control.key.participant = self_id if m["outgoing"] else peer
                control.key.fromMe = m["outgoing"]
                control.timestampMs = int(stamp.timestamp() * 1000)
                content = control.editedMessage
            part = content.extendedTextMessage
            part.text = m["text"]
            part.contextInfo.isForwarded = m["forwarded"]
            if m["reply_to"]:
                part.contextInfo.stanzaId = m["reply_to"]
            r = normalize_message(
                proto=proto,
                chat=peer,
                sender=self_id if m["outgoing"] else peer,
                message_id=m["ref"],
                sent_at=stamp,
                outgoing=m["outgoing"],
                origin=Origin.LIVE,
                self_jid=self_id,
            )
        archive.stage_records(
            acc["account_id"],
            acc["generation"],
            [r],
            selection_version=1 if teams_history else None,
        )
        while archive.drain_once(acc["account_id"]):
            pass

    def save(c):
        ref = c["basis"][0]
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT s.source_id,m.sent_at FROM messaging_messages m JOIN intelligence_sources s
                ON s.kind='message' AND s.entity_id=m.message_id WHERE m.account_id=%s AND m.external_id=%s ORDER BY s.source_id DESC LIMIT 1""",
                (acc["account_id"], ref),
            )
            src = cur.fetchone()
            predicate = "waiting_for." + c["id"]
            finding = {
                "statement": c["statement"],
                "predicate": predicate,
                "subject_ref": "self",
                "status": "current",
                "evidence": [
                    {
                        "source_id": src["source_id"],
                        "part": 0,
                        "kind": "message",
                        "quote": by_ref[ref]["text"],
                        "sent_at": src["sent_at"].isoformat(),
                    }
                ],
            }
            intelligence._save_knowledge(cur, owner, finding)
            conn.commit()
            ids[c["id"]] = intelligence.key(owner, "self", predicate)

    def packet(ident, actor=owner):
        with db.get_conn() as conn, conn.cursor() as cur:
            return waits.packet(cur, actor, ident)

    def verdict(p, outcome, question=None, reply=None):
        def source(ref):
            if ref is None:
                return None
            m = by_ref[ref]
            matches = [
                r
                for r in p["messages"]
                if r["body"] == m["text"] and r["outgoing"] == m["outgoing"]
            ]
            if len(matches) != 1:
                raise AssertionError("packet_recall")
            return str(matches[0]["evidence_node"])

        return {"outcome": outcome, "question_ref": source(question), "reply_ref": source(reply)}

    def readers(expected, before_save=None):
        snap = top_of_mind.snapshot(owner, ZoneInfo("UTC"))
        seen = {
            item["id"]
            for name in ("attention", "following", "unconfirmed")
            for group in snap[name]
            for item in [group["item"], *group["related"]]
        }
        # Keep production digest, markdown renderer and persistence. Isolate other sections and external services.
        with contextlib.ExitStack() as stack:
            for fn, value in (
                ("_fetch_events_for_span", []),
                ("_fetch_upcoming_birthdays", []),
                ("_fetch_news_safely", []),
                ("_build_weather_summary", None),
            ):
                stack.enter_context(patch.object(executor, fn, return_value=value))
            stack.enter_context(
                patch.object(
                    executor.todos_service, "list_unlinked_relevant_todos", return_value=[]
                )
            )
            if before_save:
                store = executor.daily_briefings.upsert_daily_briefing

                def interleaved_store(**kwargs):
                    before_save()
                    return store(**kwargs)

                stack.enter_context(
                    patch.object(
                        executor.daily_briefings,
                        "upsert_daily_briefing",
                        side_effect=interleaved_store,
                    )
                )
            result = executor.build_daily_briefing(
                date_value=(now + timedelta(days=2)).date().isoformat(),
                timezone_name="UTC",
                user_email=owner,
            )
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT markdown FROM daily_briefings WHERE user_email=%s AND briefing_id=%s",
                (owner, result["briefing_id"]),
            )
            markdown = cur.fetchone()["markdown"]
            check("returned_briefing_checks", markdown == result["markdown"])
        if expected and counts["stored_briefing_revocations"] == 0:
            import daily_briefings

            reopened = daily_briefings.get_daily_briefing(
                user_email=owner, briefing_date=(now + timedelta(days=2)).date(), timezone="UTC"
            )
            check(
                "reopened_briefing_checks",
                reopened is not None and reopened["markdown"] == markdown,
            )
            with db.get_conn() as conn, conn.cursor() as cur:
                waits.viewer(cur, owner)
                cur.execute(
                    """DELETE FROM graph_read_grants WHERE node_id IN (
                    SELECT w.question_source FROM graph_saved_waits w JOIN graph_briefing_wait_pins p USING(assertion_id)
                    WHERE p.briefing_id=%s)""",
                    (result["briefing_id"],),
                )
                check("stored_briefing_revocations", cur.rowcount > 0)
                cur.execute(
                    "SELECT count(*) AS n FROM graph_visible_briefings WHERE briefing_id=%s",
                    (result["briefing_id"],),
                )
                check("stored_briefing_revocations", cur.fetchone()["n"] == 0)
                conn.rollback()
        for c in claims:
            if c["id"] not in ids:
                continue
            open_ = c["id"] in expected
            if not before_save:
                check("top_of_mind_checks", ("knowledge:" + ids[c["id"]] in seen) == open_)
            text = by_ref[c["basis"][0]]["text"]
            check(
                "persisted_briefing_checks",
                ("- " + text in markdown) == open_ and c["statement"] not in markdown,
            )

    # In one order, persist each wait when its question arrives. In the other,
    # deliver the whole transcript newest-first before creating any wait.
    if order == "wait_first":
        for m in events:
            send(m)
            for c in claims:
                if c["basis"] == [m["ref"]]:
                    save(c)
            if case["case_id"] == "followup-short-time" and m == events[0]:
                ident = ids[claims[0]["id"]]
                check(
                    "initial_review_checks", waits.review_next(owner, lambda p: verdict(p, "keep"))
                )
                readers({claims[0]["id"]})
                open_at = datetime.now(timezone.utc)
            if (
                case["case_id"] in {"followup-changed-rsvp", "followup-withdrawn"}
                and m == events[1]
            ):
                decision = (
                    "accepted"
                    if case["case_id"] == "followup-changed-rsvp"
                    else "information_supplied"
                )
                check(
                    "intermediate_review_checks",
                    waits.review_next(
                        owner,
                        lambda p, outcome=decision, ref=m["ref"]: verdict(
                            p, outcome, events[0]["ref"], ref
                        ),
                    ),
                )
                readers(set())
    else:
        for m in reversed(events):
            send(m)
        for c in claims:
            save(c)

    expected = {d["claim_id"]: d for d in case["expected_output"]}
    open_claims = {k for k, d in expected.items() if d["outcome"] == "keep"}
    baseline = side_effects()
    processed = set()

    def recorded(p):
        key = next(k for k, v in ids.items() if v == p["wait"])
        if key in processed:
            raise AssertionError("duplicate_reviewer_dispatch")
        processed.add(key)
        d = expected[key]
        if case["case_id"] == "followup-withdrawn" and order == "wait_first":
            return verdict(p, "withdrawn", events[0]["ref"], events[2]["ref"])
        return verdict(p, d["outcome"], d["question_ref"], d["reply_ref"])

    ident = next(iter(ids.values()))
    p = packet(ident)
    if not p:
        raise AssertionError("missing_packet")
    check("owner_checks", packet(ident, "other-graph-wait@example.invalid") is None)
    if case["case_id"] == "followup-competing":
        import work_resolution

        with db.get_conn() as conn, conn.cursor() as cur:
            waits.viewer(cur, owner)
            cur.execute(
                """SELECT s.source_id FROM intelligence_sources s JOIN messaging_messages m ON m.message_id=s.entity_id
                WHERE s.kind='message' AND m.account_id=%s AND m.external_id=%s""",
                (acc["account_id"], next(m["ref"] for m in events if m["reply_to"])),
            )
            reply_source = cur.fetchone()["source_id"]
            parent = work_resolution.reply_parent(cur, owner, reply_source)
            check("explicit_parent", parent is not None)
            matches = work_resolution.related_sources(cur, owner, [parent["source_id"]])
            check("explicit_child", any(r["expected_source"] == reply_source for r in matches))
            check(
                "explicit_parent_scope",
                not work_resolution.reply_parent(
                    cur, "other-graph-wait@example.invalid", reply_source
                ),
            )
    if case["case_id"] == "followup-short-time" and order == "wait_first":
        with db.get_conn() as conn, conn.cursor() as cur:
            waits.viewer(cur, owner)
            cur.execute(
                "SELECT graph_can_read_nodes(ARRAY[%s::bigint]) AS eligible", (p["assertion"],)
            )
            check("stale_traversal_checks", not cur.fetchone()["eligible"])
    if len(events) > 1:
        check(
            "invalid_reference_checks",
            waits.apply(
                owner,
                p,
                {"outcome": "accepted", "question_ref": p["question_ref"], "reply_ref": "foreign"},
            )
            == "invalid",
        )
    if case["case_id"] == "followup-forward" and order == "wait_first":
        source = p["messages"][-1]["evidence_node"]
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """DELETE FROM graph_read_grants g USING graph_scopes s WHERE g.audience_scope=s.scope_id
                AND s.owner_email=%s AND g.node_id=%s RETURNING g.audience_scope""",
                (owner, source),
            )
            grant = cur.fetchone()["audience_scope"]
            conn.commit()
        check("revocation_checks", waits.apply(owner, p, verdict(p, "keep")) == "stale")
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO graph_read_grants VALUES(%s,%s)", (source, grant))
            conn.commit()
    if case["case_id"] in {"followup-competing", "followup-forward"}:
        check(
            "invalid_basis_checks",
            waits.apply(
                owner, p, verdict(p, "information_supplied", events[0]["ref"], events[-1]["ref"])
            )
            == "invalid",
        )
    if case["case_id"] == "followup-short-time" and order == "wait_first":
        import intelligence_jobs

        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO intelligence_state(user_email) VALUES(%s) ON CONFLICT DO NOTHING",
                (owner,),
            )
            cur.execute(
                """INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,status,lease_token,lease_until,reviewed)
                VALUES(%s,%s,'synthetic',now(),'running','fixture',now()+interval '10 minutes',true) RETURNING *""",
                (ident, owner),
            )
            run = cur.fetchone()
            cur.execute(
                """SELECT s.*,0 AS part FROM intelligence_sources s JOIN messaging_messages m ON m.message_id=s.entity_id
                WHERE s.kind='message' AND m.account_id=%s AND m.external_id=%s ORDER BY source_id DESC LIMIT 1""",
                (acc["account_id"], events[-1]["ref"]),
            )
            part = cur.fetchone()
            conn.commit()
        receipts = intelligence.apply_batch(owner, run, [part], {}, [])
        # Restrict the scheduled pass to the completed synthetic batch. The real worker
        # decides whether to dispatch the wait independently of extraction findings.
        with (
            patch.object(intelligence, "next_batch", return_value=[]),
            patch.object(waits, "review", side_effect=recorded),
        ):
            intelligence_jobs._process_run(run)
        check(
            "zero_finding_worker_checks",
            receipts["parts_processed"] == 1
            and not receipts["facts_created"]
            and len(processed) == 1,
        )
    else:
        for _ in claims:
            if not waits.review_next(owner, recorded):
                raise AssertionError("missing_dispatch")
    check("archive_decisions", len(processed) == len(claims))
    counts["claim_decisions"] += len(processed)
    check("isolated_review_checks", baseline == side_effects())
    readers(open_claims)
    for k, d in expected.items():
        h = waits.history(owner, ids[k], datetime.now(timezone.utc))
        target = d["outcome"] if d["outcome"] != "keep" else "open"
        if case["case_id"] == "followup-withdrawn" and order == "wait_first":
            target = "withdrawn"
        check("history_checks", h is not None and h["outcome"] == target)
        if d["reply_ref"]:
            check("exact_citation_checks", h["quotes"][-1] == by_ref[d["reply_ref"]]["text"])
    send(events[0])
    check("retry_checks", not waits.review_next(owner, recorded))
    if teams_history:
        late = {
            **events[1],
            "ref": "older-import",
            "text": "Earlier confirmation",
            "time": (datetime.fromisoformat(events[1]["time"]) + timedelta(seconds=30)).isoformat(),
        }
        by_ref[late["ref"]] = late
        send(late)
        fresh = packet(ident)
        check(
            "teams_late_history_checks",
            waits.apply(owner, fresh, verdict(fresh, "accepted", events[0]["ref"], late["ref"]))
            == "superseded"
            and waits.history(owner, ident, datetime.now(timezone.utc))["outcome"] == "declined",
        )
        readers(set())
    if case["case_id"] == "followup-promise" and order == "wait_first":

        def resolve_during_render():
            extra = {
                **events[1],
                "ref": "reply-at-save",
                "text": "Room 42.",
                "time": (
                    datetime.fromisoformat(events[1]["time"]) + timedelta(minutes=1)
                ).isoformat(),
            }
            by_ref[extra["ref"]] = extra
            send(extra)
            fresh = packet(ident)
            check(
                "inflight_briefing_checks",
                waits.apply(
                    owner,
                    fresh,
                    verdict(fresh, "information_supplied", events[0]["ref"], extra["ref"]),
                )
                == "changed",
            )

        readers(set(), before_save=resolve_during_render)
        before_edit = datetime.now(timezone.utc)
        anchor = by_ref["reply-at-save"]
        amended = {
            **anchor,
            "text": "Room 43.",
            "time": (datetime.fromisoformat(anchor["time"]) + timedelta(minutes=1)).isoformat(),
        }
        by_ref[amended["ref"]] = amended
        send(amended, edit=True)
        fresh = packet(ident)
        check(
            "edited_reply_checks",
            waits.apply(
                owner,
                fresh,
                verdict(fresh, "information_supplied", events[0]["ref"], amended["ref"]),
            )
            == "changed",
        )
        check(
            "historical_edit_checks",
            waits.history(owner, ident, before_edit)["quotes"][-1] == anchor["text"]
            and waits.history(owner, ident, datetime.now(timezone.utc))["quotes"][-1]
            == amended["text"],
        )
    if case["case_id"] == "followup-short-time" and order == "wait_first":
        check("earlier_history_checks", waits.history(owner, ident, open_at)["outcome"] == "open")
        extra = {
            **events[1],
            "ref": "extra",
            "text": "Às oito",
            "time": (datetime.fromisoformat(events[1]["time"]) + timedelta(minutes=4)).isoformat(),
        }
        by_ref["extra"] = extra
        send(extra)
        p = packet(ident)
        check(
            "short_quote_checks",
            waits.apply(owner, p, verdict(p, "information_supplied", events[0]["ref"], "extra"))
            == "changed"
            and waits.history(owner, ident, datetime.now(timezone.utc))["quotes"][-1] == "Às oito",
        )
        late = {
            **events[1],
            "ref": "late",
            "text": "Earlier schedule",
            "time": (datetime.fromisoformat(events[1]["time"]) + timedelta(seconds=30)).isoformat(),
        }
        by_ref["late"] = late
        send(late)
        p = packet(ident)
        check(
            "late_message_checks",
            waits.apply(owner, p, verdict(p, "information_supplied", events[0]["ref"], "late"))
            == "superseded",
        )
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE messaging_conversations SET analysis_excluded=true WHERE account_id=%s",
                (acc["account_id"],),
            )
            conn.commit()
        check(
            "revocation_checks",
            waits.apply(owner, p, verdict(p, "information_supplied", events[0]["ref"], "extra"))
            == "stale",
        )
        check("revocation_checks", waits.history(owner, ident, open_at) is None)
        readers(set())


def run():
    cases = json.loads((BACKEND / "tests/fixtures/graph_followups.json").read_text())
    with local_rehearsal("graph_wait_fixture_", ()) as (params, target):
        install_messenger(params, target)
        with psycopg.connect(**params, dbname=target) as conn:
            conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
            ddl = (BACKEND / "graph_cutover/graph_saved_waits.sql").read_text()
            conn.execute(ddl)
            conn.execute((BACKEND / "graph_cutover/graph_delivery.sql").read_text())
            before = conn.execute(
                "SELECT count(*),count(assertion_id) FROM graph_saved_waits"
            ).fetchone()
            conn.execute(ddl)
            conn.execute((BACKEND / "graph_cutover/graph_delivery.sql").read_text())
            check(
                "cutover_repeat_checks",
                before
                == conn.execute(
                    "SELECT count(*),count(assertion_id) FROM graph_saved_waits"
                ).fetchone(),
            )
            counts["legacy_message_waits"], counts["legacy_bound_waits"] = before
            remaining = conn.execute("""SELECT count(*) FILTER(WHERE k.status<>'current' OR k.deleted_at IS NOT NULL),
                count(*) FILTER(WHERE k.status='current' AND k.deleted_at IS NULL AND (SELECT count(DISTINCT value->>'source_id') FROM jsonb_array_elements(k.evidence))>1),
                count(*) FILTER(WHERE k.status='current' AND k.deleted_at IS NULL AND (SELECT count(DISTINCT value->>'source_id') FROM jsonb_array_elements(k.evidence))=1)
                FROM graph_saved_waits w JOIN intelligence_knowledge k USING(knowledge_id) WHERE w.assertion_id IS NULL""").fetchone()
            for key, n in zip(
                (
                    "legacy_noncurrent_or_deleted",
                    "legacy_multiple_source_pins",
                    "legacy_unresolved_single_pin",
                ),
                remaining,
                strict=True,
            ):
                counts[key] = n
            check("legacy_reconciliation_checks", sum(remaining) + before[1] == before[0])
        with psycopg.connect(**params, dbname=target) as conn:
            conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
            conn.execute((BACKEND / "graph_cutover/retire_project_storage.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_knowledge.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_proposal_evidence.sql").read_text())
        for i, case in enumerate(cases):
            for order in ("wait_first", "history_first"):
                run_case(case, order, i)
    counts["archived_cases"] = len(cases)
    counts["arrival_orders"] = 2


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            run()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-5:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(counts, sort_keys=True, indent=2))
