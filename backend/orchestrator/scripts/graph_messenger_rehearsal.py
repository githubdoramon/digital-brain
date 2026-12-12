"""Rehearse sanitized provider events through the archive and authorized graph reader."""

import contextlib
import json
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from graph_rehearsal_db import local_rehearsal

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
OWNER = "messenger-fixture@example.invalid"
OTHER = "other-fixture@example.invalid"
counts = {}


def check(group, passed):
    if not passed:
        raise AssertionError(group)
    counts[group] = counts.get(group, 0) + 1


def setup(params, target):
    files = BACKEND / "graph_cutover"
    with psycopg.connect(**params, dbname=target) as conn:
        conn.execute("SET LOCAL search_path=brain,pg_catalog")
        conn.execute((files / "messenger_archive.sql").read_text())
        conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
        from graph_foundation import contact_role_schema

        conn.execute(contact_role_schema())
        from graph_cutover.manifest import RUNTIME_SQL

        for filename in RUNTIME_SQL:
            conn.execute((files / filename).read_text())
        conn.execute((files / "repair_whatsapp.sql").read_text())
        counts["legacy_split_candidates"], counts["legacy_unified"], counts["legacy_withheld"] = (
            conn.execute(
                "SELECT count(*),count(*) FILTER(WHERE verified),count(*) FILTER(WHERE NOT verified) FROM repair_pairs"
            ).fetchone()
        )
        for kind, n, accepted in conn.execute(
            "SELECT mutation_kind,count(*),count(*) FILTER(WHERE verified) FROM repair_pairs GROUP BY 1"
        ):
            counts["legacy_" + kind + "_candidates"] = n
            counts["legacy_" + kind + "_unified"] = accepted
            counts["legacy_" + kind + "_withheld"] = n - accepted
        check(
            "cutover_checks",
            conn.execute("""SELECT NOT EXISTS(SELECT FROM repair_pairs p WHERE verified AND (
          (SELECT count(*) FROM messaging_current_messages m WHERE m.message_id IN(p.original_id,p.edited_id))>1 OR
          EXISTS(SELECT revision_hash FROM messaging_revisions WHERE message_id=p.edited_id EXCEPT SELECT revision_hash FROM messaging_revisions WHERE message_id=p.original_id)
          OR (SELECT count(DISTINCT g.object_id) FROM intelligence_sources s JOIN graph_node_origins o ON o.relation='intelligence_sources'
             AND o.row_key=jsonb_build_array(s.source_id::text) JOIN graph_structure g ON g.basis_id=o.node_id AND g.predicate='SOURCE_ROOT'
             WHERE s.kind='message' AND s.entity_id IN(p.original_id,p.edited_id))<>1))""").fetchone()[
                0
            ],
        )
        check(
            "cutover_checks",
            conn.execute("""SELECT NOT EXISTS(SELECT FROM repair_pairs p JOIN messaging_current_messages m
             ON m.message_id IN(p.original_id,p.edited_id) WHERE NOT verified)""").fetchone()[0],
        )
        check(
            "cutover_checks",
            not conn.execute("""SELECT EXISTS(SELECT FROM repair_pairs p JOIN messaging_current_messages m
             ON m.message_id=p.original_id WHERE p.mutation_kind='revoke')""").fetchone()[0],
        )
        conn.execute("DROP TABLE repair_pairs")
        conn.execute((files / "repair_whatsapp.sql").read_text())
        check(
            "cutover_checks",
            conn.execute("SELECT count(*) FROM repair_pairs WHERE verified").fetchone()[0] == 0,
        )


def exercise():
    from telethon.tl import types as t
    from tryx.waproto import whatsapp_pb2 as wa

    import db
    import messaging_archive as archive
    from messaging_normalization import Origin, Provider, normalize_message, stable_id
    from teams_sync import projection
    from telegram_normalization import message_record
    from telegram_sync import stage_deletions

    now = datetime.now(timezone.utc) - timedelta(days=1)
    accounts = {p.value: archive.set_connection(OWNER, True, p) for p in Provider}

    def send(provider, *events, version=None):
        a = accounts[provider]
        archive.stage_records(
            a["account_id"], a["generation"], list(events), selection_version=version
        )
        # Drain only the synthetic account records on the disposable copy.
        while archive.drain_once(a["account_id"]):
            pass
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM messaging_inbox WHERE account_id=%s AND processed_at IS NULL",
                (a["account_id"],),
            )
            if cur.fetchone()["n"]:
                raise AssertionError("inbox")

    def row(provider, chat, key, parent=""):
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT m.* FROM messaging_messages m JOIN messaging_conversations c USING(account_id,conversation_id)
                WHERE m.account_id=%s AND c.external_id=%s AND m.external_id=%s AND m.thread_parent=%s
                AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id)""",
                (accounts[provider]["account_id"], chat, key, parent),
            )
            rows = cur.fetchall()
            if len(rows) != 1:
                raise AssertionError("single_message")
            return rows[0]

    def edge(message, predicate, expected=None, owner=OWNER):
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))
            cur.execute(
                "SELECT node_id FROM graph_node_origins WHERE relation='messaging_messages' AND row_key=jsonb_build_array(%s::text)",
                (message["message_id"],),
            )
            src = cur.fetchone()["node_id"]
            cur.execute(
                """SELECT EXISTS(SELECT FROM graph_edges e JOIN graph_node_origins dst ON dst.node_id=e.object_id
                WHERE e.subject_id=%s AND e.predicate=%s AND (%s::text IS NULL OR dst.row_key=jsonb_build_array(%s::text))) AS found""",
                (src, predicate, expected, expected),
            )
            return cur.fetchone()["found"]

    def changes(m):
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT count(*) AS n FROM graph_changes g JOIN graph_node_origins o ON o.node_id=g.subject_id
                WHERE o.relation='messaging_messages' AND o.row_key=jsonb_build_array(%s::text)""",
                (m["message_id"],),
            )
            return cur.fetchone()["n"]

    def revisions(m):
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM messaging_revisions WHERE message_id=%s",
                (m["message_id"],),
            )
            return cur.fetchone()["n"]

    chat = "1234@g.us"
    phone = "15555550101@s.whatsapp.net"
    lid = "77777@lid"

    def whatsapp(key, body, kind="message", sender=phone, reply=None):
        proto = wa.Message()
        part = proto
        if kind != "message":
            control = proto.protocolMessage
            control.type = 14 if kind == "edit" else 0
            control.key.id = key
            control.key.participant = sender
            control.key.fromMe = False
            control.timestampMs = int((now.timestamp() + 10) * 1000)
            part = control.editedMessage
        if kind != "revoke":
            if reply:
                part.extendedTextMessage.text = body
                part.extendedTextMessage.contextInfo.stanzaId = reply
                part.extendedTextMessage.contextInfo.participant = phone
            else:
                part.conversation = body
        r = normalize_message(
            proto=proto,
            chat=chat,
            sender=sender,
            message_id=key,
            sent_at=now if kind == "message" else now + timedelta(seconds=10),
            outgoing=False,
            origin=Origin.LIVE,
        )
        r["identity_mappings"] = [{"lid": lid, "phone": phone}]
        return r

    send("whatsapp", whatsapp("question", "When?"))
    question = row("whatsapp", chat, "question")
    # Use an independently registered reader so cross-owner denial exercises grants.
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OTHER,))
        cur.execute("SELECT graph_task_actor()")
        conn.commit()
    for first in (False, True):
        key = "w" + str(first)
        base = whatsapp(key, "Soon", reply="question")
        edit = whatsapp(key, "Às oito", "edit", lid)
        for event in [edit, base] if first else [base, edit]:
            send("whatsapp", event)
        m = row("whatsapp", chat, key)
        check(
            "whatsapp_checks",
            m["body"] == "Às oito" and m["sent_at"] == now and m["reply_sender"] == phone,
        )
        check("whatsapp_checks", edge(m, "REPLY_TO", question["message_id"]))
        check("permission_checks", not edge(m, "REPLY_TO", owner=OTHER))
        before = changes(m)
        send("whatsapp", {**edit, "origin": "history"}, base)
        check("retry_checks", revisions(m) == 2 and changes(m) == before)
        send("whatsapp", whatsapp(key, "", "revoke", lid))
        send("whatsapp", {**base, "origin": "history"})
        check(
            "revocation_checks",
            row("whatsapp", chat, key)["deleted"] and not edge(m, "REPLY_TO") and revisions(m) == 3,
        )

    # Resolve a pair when the verified sender mapping arrives in a later batch.
    pn2 = "15555550102@s.whatsapp.net"
    lid2 = "88888@lid"
    base = whatsapp("late-map", "base", sender=pn2)
    edit = whatsapp("late-map", "changed", "edit", lid2)
    send("whatsapp", base, edit)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM messaging_current_messages WHERE account_id=%s AND external_id='late-map'",
            (accounts["whatsapp"]["account_id"],),
        )
        check("whatsapp_checks", cur.fetchone()["n"] == 0)
    mapping = whatsapp("unrelated", "separate")
    mapping["identity_mappings"] = [{"lid": lid2, "phone": pn2}]
    send("whatsapp", mapping)
    repaired = row("whatsapp", chat, "late-map")
    check("whatsapp_checks", repaired["body"] == "changed" and revisions(repaired) == 2)
    alias = stable_id(accounts["whatsapp"]["account_id"], chat, lid2, "late-map")
    check(
        "whatsapp_checks",
        archive.message_context(OWNER, alias)["message_id"] == repaired["message_id"],
    )
    import messaging_identity

    a = accounts["whatsapp"]
    messaging_identity.observe_mappings(
        a["account_id"], a["generation"], [{"lid": lid2, "phone": "15555550199@s.whatsapp.net"}]
    )
    try:
        archive.message_context(OWNER, alias)
        withheld = False
    except LookupError:
        withheld = True
    check("whatsapp_checks", row("whatsapp", chat, "late-map")["revision_conflict"] and withheld)
    # Two real authors can use one provider key. Only the qualified quote resolves.
    send("whatsapp", whatsapp("collision", "one"), whatsapp("collision", "two", sender=pn2))
    generic = whatsapp("unqualified", "reply", reply="collision")
    generic.pop("reply_sender")
    send("whatsapp", generic, whatsapp("qualified", "reply", reply="collision"))
    check("reply_checks", not edge(row("whatsapp", chat, "unqualified"), "REPLY_TO"))
    check(
        "reply_checks",
        edge(
            row("whatsapp", chat, "qualified"),
            "REPLY_TO",
            stable_id(accounts["whatsapp"]["account_id"], chat, phone, "collision"),
        ),
    )
    send("whatsapp", whatsapp("reply-first", "where?", reply="later-target"))
    early = row("whatsapp", chat, "reply-first")
    check("reply_checks", not edge(early, "REPLY_TO"))
    send("whatsapp", whatsapp("later-target", "there"))
    check("reply_checks", edge(early, "REPLY_TO"))
    # Check the consumer's actual citation eligibility before and after an edit.
    import intelligence_conversation
    import top_of_mind

    key = "reader-evidence"
    send("whatsapp", whatsapp(key, "before"))
    snapshot = row("whatsapp", chat, key)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT max(source_id) AS id FROM intelligence_sources WHERE kind='message' AND entity_id=%s",
            (snapshot["message_id"],),
        )
        source = cur.fetchone()["id"]
        evidence = [{"evidence": [{"source_id": source}]}]
        check("reader_checks", top_of_mind._current_citations(cur, OWNER, evidence) == {source})
    send("whatsapp", whatsapp(key, "corrected", "edit"))
    with db.get_conn() as conn, conn.cursor() as cur:
        check("reader_checks", not top_of_mind._current_citations(cur, OWNER, evidence))
    # A decisive short reply can be edited. The archive keeps both exact passages.
    # A forwarded original remains forwarded when an edit omits that metadata.
    fwd = whatsapp("forward", "Yes")
    fwd["forwarded"] = True
    send("whatsapp", fwd, whatsapp("forward", "Yes, confirmed", "edit"))
    check("whatsapp_checks", row("whatsapp", chat, "forward")["forwarded"])
    # Outgoing conflicts persist even when an author alias is verified.
    wrong = whatsapp("direction", "ambiguous", "edit", lid)
    wrong["outgoing"] = True
    send("whatsapp", whatsapp("direction", "old"), wrong)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM messaging_current_messages WHERE account_id=%s AND external_id='direction'",
            (accounts["whatsapp"]["account_id"],),
        )
        check("whatsapp_checks", cur.fetchone()["n"] == 0)

    def telegram(n, peer, body, actor=None, edit=False, reply=None, reply_peer=None):
        channel = isinstance(peer, t.PeerChannel)
        entity = (
            t.Channel(
                id=peer.channel_id,
                title="synthetic",
                photo=t.ChatPhotoEmpty(),
                date=now,
                megagroup=True,
            )
            if channel
            else t.User(id=peer.user_id)
        )
        msg = t.Message(
            id=n,
            peer_id=peer,
            from_id=t.PeerUser(actor) if actor else None,
            date=now,
            message=body,
            edit_date=now + timedelta(seconds=2) if edit else None,
            reply_to=t.MessageReplyHeader(reply_to_msg_id=reply, reply_to_peer_id=reply_peer)
            if reply
            else None,
        )
        return message_record(msg, 99, entity)

    chan = t.PeerChannel(41)
    other = t.PeerChannel(42)
    dm = t.PeerUser(43)
    a = accounts["telegram"]
    send(
        "telegram",
        telegram(7, chan, "first"),
        telegram(7, other, "other", 8),
        telegram(7, dm, "dm", 43),
    )
    send("telegram", telegram(7, chan, "edited", 9, True))
    tm = row("telegram", "41@telegram.channel", "7")
    check(
        "telegram_checks",
        not tm["provisional_sender"] and tm["body"] == "edited" and revisions(tm) == 2,
    )
    send("telegram", telegram(9, other, "reply", 8, reply=7, reply_peer=chan))
    reply = row("telegram", "42@telegram.channel", "9")
    check("telegram_checks", edge(reply, "REPLY_TO", tm["message_id"]))
    with db.get_conn() as conn, conn.cursor() as cur:
        nearby = intelligence_conversation.surrounding_messages(
            cur,
            OWNER,
            [{"kind": "message", "entity_id": reply["message_id"], "ref": "test"}],
            now + timedelta(days=1),
        )
        check("reader_checks", any(n["message_id"] == tm["message_id"] for n in nearby))
    stage_deletions(a["account_id"], a["generation"], [7, 22], None)
    stage_deletions(a["account_id"], a["generation"], [7, 22], None)
    send("telegram", telegram(22, dm, "older", 43))
    check(
        "revocation_checks",
        row("telegram", "43@telegram.user", "22")["deleted"]
        and row("telegram", "43@telegram.user", "7")["deleted"],
    )
    check(
        "telegram_checks",
        not row("telegram", "41@telegram.channel", "7")["deleted"]
        and not row("telegram", "42@telegram.channel", "7")["deleted"],
    )
    stage_deletions(a["account_id"], a["generation"], [7], "41@telegram.channel")
    check(
        "revocation_checks",
        not edge(reply, "REPLY_TO") and not row("telegram", "42@telegram.channel", "7")["deleted"],
    )

    send("telegram", telegram(40, chan, "edit arrived first", 9, True), telegram(40, chan, "old"))
    hydrated = row("telegram", "41@telegram.channel", "40")
    check(
        "telegram_checks",
        not hydrated["provisional_sender"]
        and hydrated["body"] == "edit arrived first"
        and revisions(hydrated) == 2,
    )
    stage_deletions(a["account_id"], a["generation"], [45], "41@telegram.channel")
    send("telegram", telegram(45, chan, "older", 8), telegram(45, other, "separate", 8))
    check(
        "revocation_checks",
        row("telegram", "41@telegram.channel", "45")["deleted"]
        and not row("telegram", "42@telegram.channel", "45")["deleted"],
    )
    a = accounts["teams"]
    tc = "fixture@teams.channel"
    source = {"archive_chat": tc, "title": "synthetic", "kind": "channel"}
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO messaging_sources(account_id,source_key,kind,title,selected,archive_chat,selection_version)
            VALUES(%s,'fixture','channel','synthetic',TRUE,%s,1)""",
            (a["account_id"], tc),
        )
        conn.commit()

    def teams(key, body="", parent=None, edit=None, delete=None, partial=False):
        item = {"id": key, "body": {"content": body}}
        if not partial:
            item.update(createdDateTime=now.isoformat(), **{"from": {"user": {"id": "sender"}}})
        if edit:
            item["lastEditedDateTime"] = (now + timedelta(seconds=edit)).isoformat()
        if delete:
            item["deletedDateTime"] = (now + timedelta(seconds=delete)).isoformat()
        return projection(item, source, "tenant", "self", now - timedelta(days=1), parent)

    send("teams", teams("p", "parent"), teams("q", "other parent"), version=1)
    for first, parent in ((False, "p"), (True, "q")):
        base = teams("r", "base", parent)
        edit = teams("r", "edited", parent, edit=5, partial=True)
        for event in [edit, base] if first else [base, edit]:
            send("teams", event, version=1)
        send("teams", base, edit, version=1)
        m = row("teams", tc, "r", parent)
        check(
            "teams_checks",
            m["body"] == "edited"
            and edge(m, "THREAD_PARENT", row("teams", tc, parent)["message_id"]),
        )
        check("retry_checks", revisions(m) == 2)
    send("teams", teams("r", parent="p", delete=12, partial=True), version=1)
    check(
        "revocation_checks",
        row("teams", tc, "r", "p")["deleted"] and not row("teams", tc, "r", "q")["deleted"],
    )
    send("teams", teams("delete-first", parent="q", delete=15, partial=True), version=1)
    send("teams", teams("delete-first", "older", "q"), version=1)
    check("revocation_checks", row("teams", tc, "delete-first", "q")["deleted"])
    # The same provider keys in another selected channel and another tenant stay independent.
    second = {**source, "archive_chat": "second@teams.channel"}
    alt = archive.set_connection(OTHER, True, Provider.TEAMS)
    with db.get_conn() as conn, conn.cursor() as cur:
        for acc, src in ((a, second), (alt, source)):
            cur.execute(
                """INSERT INTO messaging_sources(account_id,source_key,kind,title,selected,archive_chat,selection_version)
                VALUES(%s,%s,'channel','synthetic',TRUE,%s,1)""",
                (acc["account_id"], src["archive_chat"], src["archive_chat"]),
            )
        conn.commit()
    item = {
        "id": "p",
        "createdDateTime": now.isoformat(),
        "from": {"user": {"id": "sender"}},
        "body": {"content": "separate"},
    }
    send("teams", projection(item, second, "tenant", "self", now - timedelta(days=1)), version=1)
    archive.stage_records(
        alt["account_id"],
        alt["generation"],
        [projection(item, source, "second-tenant", "second-self", now - timedelta(days=1))],
        selection_version=1,
    )
    while archive.drain_once(alt["account_id"]):
        pass
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT count(DISTINCT message_id) AS n FROM messaging_messages WHERE external_id='p'
            AND account_id=ANY(%s)""",
            ([a["account_id"], alt["account_id"]],),
        )
        check("teams_checks", cur.fetchone()["n"] == 3)
    foreign = teams("disputed", "unverified", parent="p", edit=6, partial=True)
    foreign["sender"] = stable_id("tenant", "different") + "@teams.user"
    send("teams", foreign, version=1)
    send("teams", teams("disputed", "base", "p"), version=1)
    disputed = row("teams", tc, "disputed", "p")
    check(
        "teams_checks",
        disputed["body"] == "base"
        and disputed["revision_conflict"]
        and not edge(disputed, "THREAD_PARENT"),
    )
    # A pending incomplete edit belongs to one source selection epoch.
    send("teams", teams("pending", "stale", parent="p", edit=5, partial=True), version=1)
    m = row("teams", tc, "r", "q")
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE messaging_sources SET selected=false,selection_version=2 WHERE account_id=%s AND archive_chat=%s",
            (a["account_id"], tc),
        )
        conn.commit()
    check("permission_checks", not edge(m, "THREAD_PARENT"))
    send("teams", teams("r", "late page", "q", edit=15), version=1)
    check("teams_checks", revisions(m) == 2)
    check("permission_checks", archive.search(OWNER, conversation_id=m["conversation_id"]) == [])
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) AS n FROM graph_changes g JOIN graph_node_origins o ON o.node_id=g.subject_id
            WHERE o.relation='messaging_conversations' AND o.row_key=jsonb_build_array(%s::text) AND g.change_kind='message_access'""",
            (m["conversation_id"],),
        )
        check("outbox_checks", cur.fetchone()["n"] == 1)
    check("outbox_checks", changes(early) >= 2)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE messaging_sources SET selected=true,selection_version=3 WHERE account_id=%s AND archive_chat=%s",
            (a["account_id"], tc),
        )
        conn.commit()
    send("teams", teams("pending", "fresh", "p"), version=3)
    check("permission_checks", row("teams", tc, "pending", "p")["body"] == "fresh")
    if db.GRAPH_TASK_SCHEMA == "brain_graph":
        with db.get_conn() as conn:
            conn.execute("INSERT INTO contacts(contact_id,display_name,owner_email) VALUES('archive-sender','Fixture sender',%s)", (OWNER,))
            conn.commit()
        sender = row("teams", tc, "pending", "p")
        archive.link_identity(OWNER, sender["sender_identity_id"], "archive-sender", Provider.TEAMS)
        check("reader_checks", any(
            r["message_id"] == sender["message_id"]
            for r in archive.search(OWNER, contact_ids=["archive-sender"], provider=Provider.TEAMS)
        ))
        check("reader_checks", not archive.search(OTHER, contact_ids=["archive-sender"], provider=Provider.TEAMS))
        visible = archive.search(OWNER, provider=Provider.TEAMS)
        total = archive.counts(OWNER, Provider.TEAMS)["messages"]
        newest = visible[0]["message_id"]
        with db.get_conn() as conn:
            removed = conn.execute("""DELETE FROM graph_read_grants WHERE node_id=(
                SELECT node_id FROM graph_node_origins
                WHERE relation='messaging_messages' AND row_key=jsonb_build_array(%s::text))
                RETURNING node_id,audience_scope""", (newest,)).fetchall()
            conn.commit()
        check("reader_checks", archive.counts(OWNER, Provider.TEAMS)["messages"] == total - 1)
        check("reader_checks", sum(
            r["message_count"] for r in archive.conversations(OWNER, Provider.TEAMS)
        ) == total - 1)
        check("reader_checks", archive.search(OWNER, provider=Provider.TEAMS, limit=1) == visible[1:2])
        check("reader_checks", all(
            "message_count" not in r for r in archive.conversations(OWNER, Provider.TEAMS, include_message_counts=False)
        ))
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.executemany("INSERT INTO graph_read_grants VALUES(%(node_id)s,%(audience_scope)s)", removed)
            conn.commit()
        first = teams("erasable", "synthetic original", "p")
        send("teams", first, version=3)
        stored = row("teams", tc, "erasable", "p")
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
            cur.execute(
                """SELECT graph_explicit_erase(node_id) AS receipt FROM graph_node_origins
                WHERE relation='messaging_messages' AND row_key=jsonb_build_array(%s::text)""",
                (stored["message_id"],),
            )
            check(
                "erasure_checks",
                cur.fetchone()["receipt"]["status"] in ("erased", "held_for_review"),
            )
            conn.commit()
        send("teams", first, teams("erasable", "synthetic amended", "p"), version=3)
        stored = row("teams", tc, "erasable", "p")
        check("erasure_checks", stored["deleted"] and not stored["body"])
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM messaging_revisions WHERE message_id=%s",
                (stored["message_id"],),
            )
            check("erasure_checks", cur.fetchone()["n"] == 0)
        # Two anchors share tied timestamps, hidden neighbors and out-of-window replies.
        test_chat = "6789@g.us"
        records = []
        for i in range(40):
            parent = {18: 0, 30: 1, 39: 18}.get(i)
            record = whatsapp(f"probe-{i}", "test", reply=f"probe-{parent}" if parent is not None else None)
            offset = timedelta(days=-4 if i == 0 else 8) if i in (0, 39) else timedelta(seconds=i // 2)
            record.update(chat=test_chat, sent_at=(now+offset).isoformat(), effective_at=(now+offset).isoformat())
            records.append(record)
        send("whatsapp", *records)
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
            cur.execute("""DELETE FROM graph_read_grants g USING graph_node_origins o,messaging_messages m
                WHERE g.node_id=o.node_id AND o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
                  AND m.account_id=%s AND m.external_id=ANY(%s)""",
                        (accounts["whatsapp"]["account_id"], [f"probe-{i}" for i in (15,16,17,20,21,22)]))
            cur.execute("""SELECT message_id,external_id,resolved_reply,sent_at FROM graph_context_messages
                WHERE conversation_id=%s""", (row("whatsapp",test_chat,"probe-18")["conversation_id"],))
            heads = cur.fetchall()
            by_key = {h["external_id"]: h for h in heads}
            check("reader_checks", by_key["probe-18"]["resolved_reply"] == by_key["probe-0"]["message_id"])
            check("reader_checks", by_key["probe-39"]["resolved_reply"] == by_key["probe-18"]["message_id"])
            anchors = [h for h in heads if h["external_id"] in {"probe-18","probe-19"}]
            expected = []
            for h in anchors:
                stamp, mid = h["sent_at"], h["message_id"]
                before = [m for m in heads if (m["sent_at"],m["message_id"])<(stamp,mid)
                          and (m["sent_at"]>=stamp-timedelta(days=2) or m["message_id"]==h["resolved_reply"])]
                before.sort(key=lambda m: (m["message_id"]!=h["resolved_reply"],-m["sent_at"].timestamp(),m["message_id"]))
                after = [m for m in heads if (m["sent_at"],m["message_id"])>(stamp,mid)
                         and (m["sent_at"]<=stamp+timedelta(days=7) or m["resolved_reply"]==mid)]
                after.sort(key=lambda m: (m["resolved_reply"]!=mid,m["resolved_reply"] is None,m["sent_at"],m["message_id"]))
                for side, neighbors in (("before",before[:6]),("after",after[:12])):
                    expected.extend((rank,h["external_id"],side,m["message_id"]) for rank,m in enumerate(neighbors))
            actual = intelligence_conversation.surrounding_messages(cur, OWNER, [
                {"kind":"message","entity_id":h["message_id"],"ref":h["external_id"]} for h in anchors
            ], now+timedelta(days=10))
            check("reader_checks", len(expected)==36 and
                  [(r["anchor_ref"],r["direction"],r["message_id"]) for r in actual]==[r[1:] for r in sorted(expected)])
    counts["providers_rehearsed"] = len(accounts)


def run():
    with local_rehearsal("graph_messenger_fixture_", (OWNER, OTHER)) as (params, target):
        setup(params, target)
        with psycopg.connect(**params, dbname=target) as conn:
            conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
            conn.execute((BACKEND / "graph_cutover/graph_saved_waits.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_delivery.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_project_storage.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_knowledge.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_proposal_evidence.sql").read_text())
        exercise()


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
            "Rehearsal failed:",
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-5:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(counts, sort_keys=True, indent=2))
