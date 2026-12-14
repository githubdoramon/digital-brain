"""Scoped archive addresses, ordered revisions and conservative mutation resolution."""

import json
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from messaging_normalization import stable_id


def pending(cur, account, r, version, reason):
    digest = stable_id(json.dumps(r, sort_keys=True), str(version))
    cur.execute(
        """INSERT INTO messaging_pending_mutations(account_id,chat,external_id,thread_parent,digest,record,selection_version,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING""",
        (account, r["chat"], r["id"], r["thread_parent"], digest, Jsonb(r), version, reason),
    )


def reconcile_mapping(cur, account, pair):
    cur.execute(
        """UPDATE messaging_messages m SET revision_conflict=true
        FROM messaging_revision_author_proofs p JOIN messaging_identity_mappings v USING(account_id,lid,phone)
        WHERE m.message_id=p.message_id AND p.account_id=%s AND (p.lid=%s OR p.phone=%s)
        AND v.conflicted AND NOT m.revision_conflict RETURNING m.message_id""",
        (account, pair["lid"], pair["phone"]),
    )
    for changed in cur.fetchall():
        cur.execute("SELECT graph_sync_message(%s)", (changed["message_id"],))
    # A previously unique qualified quote can lose or gain its only target.
    cur.execute(
        """SELECT message_id FROM messaging_messages WHERE account_id=%s AND reply_sender IN (
        SELECT unnest(ARRAY[lid,phone]) FROM messaging_identity_mappings WHERE account_id=%s AND (lid=%s OR phone=%s))""",
        (account, account, pair["lid"], pair["phone"]),
    )
    for reply in cur.fetchall():
        cur.execute("SELECT graph_refresh_replies(%s)", (reply["message_id"],))
    cur.execute(
        """SELECT original.message_id AS original,mut.message_id AS mutation FROM messaging_messages original
        JOIN messaging_messages mut ON (mut.account_id,mut.conversation_id,mut.external_id)=(original.account_id,original.conversation_id,original.external_id)
        JOIN messaging_identities a ON a.identity_id=original.sender_identity_id
        JOIN messaging_identities b ON b.identity_id=mut.sender_identity_id
        WHERE original.account_id=%s AND original.revision_conflict AND mut.revision_conflict
        AND original.outgoing=mut.outgoing AND mut.revision_priority>0
        AND ((a.external_id,b.external_id)=(%s,%s) OR (b.external_id,a.external_id)=(%s,%s))
        AND NOT EXISTS(SELECT FROM messaging_message_redirects WHERE old_id IN(original.message_id,mut.message_id))""",
        (account, pair["lid"], pair["phone"], pair["lid"], pair["phone"]),
    )
    for candidate in cur.fetchall():
        cur.execute(
            "SELECT graph_reconcile_whatsapp(%s,%s)", (candidate["original"], candidate["mutation"])
        )


def resolve(cur, account, r, version):
    """The inbox worker holds the account row lock for this entire operation."""
    conv = stable_id(account, r["chat"])
    slack = r["chat"].endswith("@slack.conversation")
    cur.execute(
        """SELECT m.*,i.external_id AS author FROM messaging_messages m
        JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
        WHERE m.account_id=%s AND m.conversation_id=%s AND m.external_id=%s AND (m.thread_parent=%s OR %s)
        AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id=m.message_id)""",
        (account, conv, r["id"], r["thread_parent"], slack),
    )
    rows = cur.fetchall()
    if slack or r["chat"].endswith(("@teams.chat", "@teams.channel")) or "@telegram." in r["chat"]:
        if len(rows) > 1 or (not rows and r["partial_metadata"]):
            pending(cur, account, r, version, "ambiguous_key" if rows else "awaiting_header")
            return None
        if rows:
            old = rows[0]
            if (
                r["sender"]
                and not old["provisional_sender"]
                and not r["provisional_sender"]
                and r["sender"] != old["author"]
            ):
                pending(cur, account, r, version, "author_conflict")
                cur.execute(
                    "UPDATE messaging_messages SET revision_conflict=true WHERE message_id=%s",
                    (old["message_id"],),
                )
                cur.execute("SELECT graph_sync_message(%s)", (old["message_id"],))
                return None
            if r["partial_metadata"]:
                r.update(
                    sender=old["author"],
                    sent_at=old["sent_at"].isoformat(),
                    outgoing=old["outgoing"],
                    provisional_sender=old["provisional_sender"],
                    thread_parent=old["thread_parent"],
                )
            return old["message_id"]
        return stable_id(account, conv, "" if slack else r["thread_parent"], r["id"])

    cur.execute(
        """SELECT lid,phone FROM messaging_identity_mappings WHERE account_id=%s
                   AND NOT conflicted AND %s IN (lid,phone)""",
        (account, r["sender"]),
    )
    mapping = cur.fetchone()
    authors = {r["sender"]}
    if mapping:
        authors.update((mapping["lid"], mapping["phone"]))
    compatible = [m for m in rows if m["author"] in authors and m["outgoing"] == r["outgoing"]]
    if len(compatible) == 1:
        candidate = compatible[0]
        if candidate["author"] == r["sender"]:
            return candidate["message_id"]
        cur.execute(
            "SELECT FROM messaging_revisions WHERE message_id=%s AND kind='message' LIMIT 1",
            (candidate["message_id"],),
        )
        if cur.fetchone() is None or r["kind"] != "message":
            cur.execute(
                "INSERT INTO messaging_revision_author_proofs VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (candidate["message_id"], account, mapping["lid"], mapping["phone"]),
            )
            return candidate["message_id"]
    if len(compatible) > 1 or any(m["author"] == r["sender"] for m in rows):
        pending(cur, account, r, version, "author_conflict")
        cur.execute(
            "UPDATE messaging_messages SET revision_conflict=true WHERE message_id=ANY(%s) AND NOT revision_conflict RETURNING message_id",
            ([m["message_id"] for m in rows if m["author"] in authors],),
        )
        for changed in cur.fetchall():
            cur.execute("SELECT graph_sync_message(%s)", (changed["message_id"],))
        return None
    legacy_id = stable_id(account, r["chat"], r["sender"], r["id"])
    cur.execute("SELECT current_id FROM messaging_message_redirects WHERE old_id=%s", (legacy_id,))
    redirect = cur.fetchone()
    if redirect:
        if any(m["message_id"] == redirect["current_id"] for m in compatible):
            return redirect["current_id"]
        pending(cur, account, r, version, "author_conflict")
        return None
    return legacy_id


def write(cur, account, r, mid, conv, actor, version):
    rank = {"message": 0, "edit": 1, "revoke": 2}[r["kind"]]
    for k in ("sent_at", "effective_at"):
        r[k] = datetime.fromisoformat(r[k]).astimezone(timezone.utc).isoformat()
    cur.execute(
        """INSERT INTO messaging_messages(message_id,account_id,conversation_id,sender_identity_id,external_id,
        sent_at,effective_at,revision_priority,body,deleted,outgoing,forwarded,attachments,thread_parent,provisional_sender)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(message_id) DO NOTHING""",
        (
            mid,
            account,
            conv,
            actor,
            r["id"],
            r["sent_at"],
            r["effective_at"],
            rank,
            r["body"],
            rank == 2,
            r["outgoing"],
            r["forwarded"],
            Jsonb(r["attachments"]),
            r["thread_parent"],
            r["provisional_sender"],
        ),
    )
    route = {
        k: r[k]
        for k in ("forwarded", "reply_id", "reply_chat", "reply_sender", "unresolved_quote_scope")
        if r.get(k) is not None
    }
    cur.execute(
        """SELECT revision_hash,routing FROM messaging_revisions WHERE message_id=%s AND kind=%s AND
        source_time=%s AND body=%s AND attachments=%s LIMIT 1""",
        (mid, r["kind"], r["effective_at"], r["body"], Jsonb(r["attachments"])),
    )
    existing = cur.fetchone()
    if existing:
        saved = existing["routing"]
        incompatible = any(
            route.get(k) and saved.get(k) and route[k] != saved[k]
            for k in ("reply_id", "reply_chat", "reply_sender")
        )
        if incompatible:
            pending(cur, account, r, version, "quote_conflict")
        route = {
            **route,
            **saved,
            "forwarded": bool(route.get("forwarded") or saved.get("forwarded")),
            "unresolved_quote_scope": bool(
                incompatible
                or route.get("unresolved_quote_scope")
                or saved.get("unresolved_quote_scope")
            ),
        }
    digest = (
        existing["revision_hash"]
        if existing
        else stable_id(
            r["kind"], r["effective_at"], r["body"], json.dumps(r["attachments"], sort_keys=True)
        )
    )
    cur.execute(
        """INSERT INTO messaging_revisions(message_id,revision_hash,kind,source_time,body,attachments,origin,routing)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(message_id,revision_hash) DO UPDATE SET
        routing=EXCLUDED.routing
        WHERE messaging_revisions.routing IS DISTINCT FROM EXCLUDED.routing""",
        (
            mid,
            digest,
            r["kind"],
            r["effective_at"],
            r["body"],
            Jsonb(r["attachments"]),
            r["origin"],
            Jsonb(route),
        ),
    )
    cur.execute(
        """SELECT *, CASE kind WHEN 'revoke' THEN 2 WHEN 'edit' THEN 1 ELSE 0 END AS priority
        FROM messaging_revisions WHERE message_id=%s ORDER BY priority DESC,source_time DESC,revision_hash""",
        (mid,),
    )
    revisions = cur.fetchall()
    head = revisions[0]
    content = next((v for v in revisions if v["kind"] != "revoke"), head)
    quote = next(
        (v["routing"] for v in revisions if v["kind"] != "revoke" and v["routing"].get("reply_id")),
        {},
    )
    if quote:
        quote = dict(quote)
        for v in revisions:
            earlier = v["routing"]
            if earlier.get("reply_id") == quote["reply_id"] and all(
                not quote.get(k) or not earlier.get(k) or quote[k] == earlier[k]
                for k in ("reply_sender", "reply_chat")
            ):
                for k in ("reply_sender", "reply_chat"):
                    if earlier.get(k) and not quote.get(k):
                        quote[k] = earlier[k]
    # An unrecognized provider scope cannot fall back to the local conversation.
    reply_chat = "unresolved" if quote.get("unresolved_quote_scope") else quote.get("reply_chat")
    tied = any(
        v["kind"] == head["kind"]
        and v["source_time"] == head["source_time"]
        and (v["body"], v["attachments"]) != (head["body"], head["attachments"])
        for v in revisions[1:]
    )
    originals = [v["source_time"] for v in revisions if v["kind"] == "message"]
    if head["kind"] == "edit" and originals and head["source_time"] < min(originals):
        tied = True
    cur.execute(
        """UPDATE messaging_messages SET effective_at=%s,revision_priority=%s,deleted=%s,body=%s,
        attachments=%s,reply_id=%s,reply_chat=%s,reply_sender=%s,forwarded=coalesce(%s,forwarded),
        head_conflict=%s,sent_at=least(sent_at,%s),
        sender_identity_id=CASE WHEN (provisional_sender AND NOT %s) OR %s THEN %s ELSE sender_identity_id END,
        provisional_sender=provisional_sender AND %s
        WHERE message_id=%s""",
        (
            head["source_time"],
            head["priority"],
            head["kind"] == "revoke",
            content["body"],
            Jsonb(content["attachments"]),
            quote.get("reply_id"),
            reply_chat,
            quote.get("reply_sender"),
            any(v["routing"].get("forwarded") for v in revisions if v["kind"] != "revoke"),
            tied,
            r["sent_at"],
            r["provisional_sender"],
            r["kind"] == "message" and not any(tag in r["chat"] for tag in ("@teams.", "@telegram.", "@slack.")),
            actor,
            r["provisional_sender"],
            mid,
        ),
    )
    if not any(tag in r["chat"] for tag in ("@teams.", "@telegram.", "@slack.")):
        # A mutation at this key whose author cannot be reconciled might refer to
        # any original at the key. Keep all evidence, withhold those heads.
        cur.execute(
            """UPDATE messaging_messages m SET revision_conflict=true WHERE m.account_id=%s AND m.conversation_id=%s
            AND m.external_id=%s AND NOT m.revision_conflict AND EXISTS (
             SELECT FROM messaging_messages x WHERE x.account_id=m.account_id AND x.conversation_id=m.conversation_id
             AND x.external_id=m.external_id AND x.message_id<>m.message_id AND (x.revision_priority>0 OR m.revision_priority>0)
             AND NOT EXISTS(SELECT FROM messaging_message_redirects d WHERE d.old_id IN (x.message_id,m.message_id))
             AND NOT EXISTS(SELECT FROM messaging_revisions rr WHERE rr.message_id=CASE WHEN x.revision_priority>0 THEN x.message_id ELSE m.message_id END
                AND rr.kind='message')) RETURNING m.message_id""",
            (account, conv, r["id"]),
        )
        for changed in cur.fetchall():
            if changed["message_id"] != mid:
                cur.execute("SELECT graph_sync_message(%s)", (changed["message_id"],))
    cur.execute("SELECT graph_sync_message(%s)", (mid,))

    if "@telegram." in r["chat"] and head["kind"] != "revoke":
        cur.execute(
            """SELECT min(observed_at) AS removed FROM messaging_telegram_deletions
            WHERE account_id=%s AND external_id=%s AND (peer=%s OR (peer='' AND %s NOT LIKE '%%@telegram.channel'))""",
            (account, r["id"], r["chat"], r["chat"]),
        )
        removed = cur.fetchone()["removed"]
        if removed:
            write(
                cur,
                account,
                {
                    **r,
                    "kind": "revoke",
                    "effective_at": removed.isoformat(),
                    "body": "",
                    "attachments": [],
                    "reply_id": None,
                },
                mid,
                conv,
                actor,
                version,
            )
    slack = r["chat"].endswith("@slack.conversation")
    if (slack or "@teams." in r["chat"]) and not r["partial_metadata"]:
        cur.execute(
            """DELETE FROM messaging_pending_mutations WHERE account_id=%s AND chat=%s AND external_id=%s
            AND (thread_parent=%s OR %s) AND reason='awaiting_header' RETURNING record,selection_version""",
            (account, r["chat"], r["id"], r["thread_parent"], slack),
        )
        for pending_row in cur.fetchall():
            if pending_row["selection_version"] == version:
                fragment = pending_row["record"]
                resolved = resolve(cur, account, fragment, version)
                if resolved == mid:
                    write(cur, account, fragment, mid, conv, actor, version)


def telegram_deletions(account, generation, ids, chat):
    from db import get_conn
    from messaging_archive import _apply
    from messaging_normalization import jid

    peer = jid(chat) if chat else ""
    if peer and "@telegram." not in peer:
        raise ValueError("invalid_telegram_peer")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT self_jid FROM messaging_accounts WHERE account_id=%s AND provider='telegram' AND enabled AND generation=%s FOR UPDATE",
            (account, generation),
        )
        account_row = cur.fetchone()
        if not account_row:
            return
        for key in dict.fromkeys(str(i) for i in ids if isinstance(i, int) and i > 0):
            cur.execute(
                "INSERT INTO messaging_telegram_deletions(account_id,peer,external_id) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (account, peer, key),
            )
            cur.execute(
                """SELECT m.*,i.external_id AS author,c.external_id AS chat,c.kind,d.observed_at AS removed
                FROM messaging_telegram_deletions d JOIN messaging_messages m ON m.account_id=d.account_id AND m.external_id=d.external_id
                JOIN messaging_conversations c USING(conversation_id) JOIN messaging_identities i ON i.identity_id=m.sender_identity_id
                WHERE d.account_id=%s AND d.peer=%s AND d.external_id=%s
                AND (c.external_id=d.peer OR (d.peer='' AND c.external_id NOT LIKE '%%@telegram.channel'))""",
                (account, peer, key),
            )
            rows = cur.fetchall()
            if len(rows) == 1 and not rows[0]["deleted"]:
                m = rows[0]
                _apply(
                    cur,
                    account,
                    {
                        "kind": "revoke",
                        "origin": "live",
                        "chat": m["chat"],
                        "sender": m["author"],
                        "id": key,
                        "sent_at": m["sent_at"].isoformat(),
                        "effective_at": m["removed"].isoformat(),
                        "outgoing": m["outgoing"],
                        "conversation_kind": m["kind"],
                        "name": "",
                        "title": "",
                        "self_jid": account_row["self_jid"] or "",
                        "body": "",
                        "attachments": [],
                        "reply_id": None,
                        "provisional_sender": m["provisional_sender"],
                    },
                )
        conn.commit()
