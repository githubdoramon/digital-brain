"""Bounded primary-phone history requests with durable per-chat progress."""

from __future__ import annotations

import hashlib
from collections import Counter
from enum import Enum, IntEnum
from uuid import uuid4

import db
from db import get_conn
from messaging_history import history_cutoff
from messaging_normalization import jid, present
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


class HistoryState(str, Enum):
    READY = "ready"
    WAITING = "waiting"
    COMPLETE = "complete"
    STALLED = "stalled"


class TransferEnd(IntEnum):
    MORE_ON_PRIMARY = 0
    EXHAUSTED = 1
    MORE_AVAILABLE = 2
    UNAVAILABLE = 3


REQUEST_COUNT = 100
MAX_ATTEMPTS = 3
SYNC_TYPES = {
    0: "initial_bootstrap",
    1: "initial_status",
    2: "full",
    3: "recent",
    4: "push_name",
    5: "non_blocking_data",
    6: "on_demand",
}


def _eligible(cur, account_id: str, generation: int, *, backfill: bool = False) -> bool:
    cur.execute(
        """SELECT account_id FROM messaging_accounts WHERE account_id = %s
        AND provider = 'whatsapp' AND enabled AND generation = %s
        AND (NOT %s OR NOT history_backfill_paused) FOR UPDATE""",
        (account_id, generation, backfill),
    )
    return cur.fetchone() is not None


def _observe(
    cur,
    account_id: str,
    chat: str,
    message_id: str,
    outgoing: bool,
    stamp: int,
    cutoff_ms: int,
    *,
    old: dict | None,
    terminal: TransferEnd | None = None,
    on_demand: bool = False,
):
    seen = old["seen_anchor_ids"] if old else []
    progress = (
        not old
        or stamp < old["oldest_timestamp_ms"]
        or (stamp == old["oldest_timestamp_ms"] and on_demand
            and message_id != old["oldest_message_id"] and message_id not in seen)
    )
    if old and not progress:
        if terminal is None and stamp >= cutoff_ms:
            return False  # Duplicate/recent chunks cannot reset retries or postpone timeout.
        stamp, message_id, outgoing = (
            old["oldest_timestamp_ms"],
            old["oldest_message_id"],
            old["oldest_from_me"],
        )
    complete = stamp < cutoff_ms or terminal == TransferEnd.EXHAUSTED
    state = (
        HistoryState.COMPLETE
        if complete
        else HistoryState.STALLED
        if terminal == TransferEnd.UNAVAILABLE
        else HistoryState.READY
    )
    reason = (
        "cutoff_reached"
        if stamp < cutoff_ms
        else "source_exhausted"
        if terminal == TransferEnd.EXHAUSTED
        else "source_unavailable"
        if terminal == TransferEnd.UNAVAILABLE
        else None
    )
    seen = [*seen, message_id][-128:]
    cur.execute(
        """INSERT INTO whatsapp_history_cursors
        (account_id, external_chat_id, oldest_message_id, oldest_from_me, oldest_timestamp_ms, seen_anchor_ids, state, reason)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (account_id, external_chat_id) DO UPDATE SET
            oldest_message_id = EXCLUDED.oldest_message_id, oldest_from_me = EXCLUDED.oldest_from_me,
            oldest_timestamp_ms = EXCLUDED.oldest_timestamp_ms, seen_anchor_ids = EXCLUDED.seen_anchor_ids,
            state = EXCLUDED.state, reason = EXCLUDED.reason, attempts = 0, recovery_proof = NULL,
            alternate_attempted = FALSE, protocol_probe = FALSE,
            request_token = NULL, next_attempt_at = NOW() + INTERVAL '10 seconds'""",
        (account_id, chat, message_id, outgoing, stamp, seen, state.value, reason),
    )
    if reason == "cutoff_reached" and old and old["state"] != "complete":
        # A previously incomplete counterpart may now bridge the two archives.
        cur.execute("""UPDATE whatsapp_history_cursors h SET recovery_proof=NULL
                       FROM messaging_identity_mappings m WHERE m.account_id=%s AND NOT m.conflicted
                         AND %s IN (m.lid,m.phone) AND h.account_id=m.account_id
                         AND h.external_chat_id IN (m.lid,m.phone) AND h.state='stalled'
                         AND h.recovery_proof='peer_not_covered'""", (account_id, chat))
    return bool(old and progress)


def _attempt_ref(token):
    # A new random token per local attempt. Never expose the token used by
    # finish_send, the phone receipt, or a stable identifier for the chat.
    return hashlib.sha256(token.encode()).hexdigest()[:12] if token else None


def _waiting_alias(cur, account_id, chat):
    # An account-local mapping supplies a candidate, never proof of coverage.
    if not chat.endswith(("@lid", "@s.whatsapp.net")):
        return None
    cur.execute(
        """SELECT h.* FROM messaging_identity_mappings m
           JOIN whatsapp_history_cursors h ON h.account_id=m.account_id
             AND h.external_chat_id=CASE WHEN m.lid=%s THEN m.phone ELSE m.lid END
           WHERE m.account_id=%s AND NOT m.conflicted AND (m.lid=%s OR m.phone=%s)
             AND h.state='waiting' AND h.request_token IS NOT NULL FOR UPDATE OF h""",
        (chat, account_id, chat, chat),
    )
    return cur.fetchone()


def _shared_boundary(cur, account_id, chat, alias):
    """Match a verified direct pair without rewriting either message's provider key."""
    guard = """AND NOT (m.revision_conflict OR m.head_conflict OR m.provisional_sender)
               AND m.thread_parent=''""" if db.GRAPH_TASK_SCHEMA else ""
    cur.execute(
        f"""SELECT c.external_id AS chat,m.external_id,m.body,m.forwarded,m.reply_id,
                   m.attachments,i.external_id AS sender,i.is_self
            FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
            JOIN messaging_identities i ON i.account_id=m.account_id AND i.identity_id=m.sender_identity_id
            WHERE c.account_id=%s AND c.external_id IN (%s,%s)
              AND m.sent_at=to_timestamp(%s / 1000.0) AND m.outgoing=%s
              AND NOT m.deleted AND m.revision_priority=0 {guard}""",
        (account_id, chat, alias["external_chat_id"], alias["oldest_timestamp_ms"], alias["oldest_from_me"]),
    )
    rows = cur.fetchall()
    here = [r for r in rows if r["chat"] == chat]
    there = [r for r in rows if r["chat"] != chat and r["external_id"] == alias["oldest_message_id"]]
    same_id = [r for r in here if r["external_id"] == alias["oldest_message_id"]]
    if same_id:
        if len(same_id) != 1 or len(there) > 1 or (there and same_id[0]["body"] != there[0]["body"]):
            return "boundary_conflict"
        return "archive_overlap"
    if len(there) != 1:
        return "missing_boundary"
    if not here:
        return "no_timestamp_match"
    body = there[0]["body"]
    matches = [r for r in rows if r["body"] == body]
    if not body.strip() or not any(r["body"] == body for r in here):
        return "no_content_match"
    if len(matches) != 2:
        return "ambiguous_content"
    for r in matches:
        if r["forwarded"] or r["reply_id"] or r["attachments"]:
            return "unsupported_content"
        if r["is_self"] != alias["oldest_from_me"] or (
            not r["is_self"] and r["sender"] not in (chat, alias["external_chat_id"])
        ):
            return "sender_mismatch"
    return "content_overlap"


def _sequence_overlap(cur, account_id, chat, row):
    """Look near the boundary for a shared sequence in a cutoff-complete alias.

    Keep both archives. Only original, unambiguous messages in a verified
    direct pair can prove coverage. Gaps are allowed on either side.
    """
    guard = """AND NOT (m.revision_conflict OR m.head_conflict OR m.provisional_sender)
               AND m.thread_parent=''""" if db.GRAPH_TASK_SCHEMA else ""
    other = row["external_chat_id"]

    def window(address, start, end, size):
        cur.execute(
            f"""SELECT m.body, m.outgoing, (extract(epoch FROM m.sent_at)*1000)::bigint AS stamp
                FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
                JOIN messaging_identities i ON i.account_id=m.account_id AND i.identity_id=m.sender_identity_id
                WHERE c.account_id=%s AND c.external_id=%s AND c.kind='direct'
                  AND m.sent_at>=to_timestamp(%s / 1000.0)
                  AND m.sent_at<=coalesce(to_timestamp(%s / 1000.0),'infinity')
                  AND NOT m.deleted AND m.revision_priority=0 AND NOT m.forwarded
                  AND m.reply_id IS NULL AND m.attachments='[]' AND btrim(m.body)<>''
                  AND i.is_self=m.outgoing AND (m.outgoing OR i.external_id IN (%s,%s))
                  {guard}
                ORDER BY m.sent_at,m.message_id LIMIT %s""",
            (account_id, address, start, end, chat, other, size),
        )
        return cur.fetchall()

    left = window(other, row["oldest_timestamp_ms"], None, 17)
    if len(left) < 3:
        return "sparse_sequence"
    # Never infer uniqueness from an incomplete timestamp at the sample edge.
    if len(left) == 17:
        left = [r for r in left if r["stamp"] < left[-1]["stamp"]]
    if len(left) < 3:
        return "sparse_sequence"
    right = window(chat, left[0]["stamp"] - 2000, left[-1]["stamp"] + 2000, 129)
    if len(right) > 128:
        return "ambiguous_sequence"
    if not right:
        return "disjoint_windows"

    def unique(rows):
        counts = Counter(r["body"] for r in rows)
        return {(r["body"], r["outgoing"]): r["stamp"] for r in rows if counts[r["body"]] == 1}

    origin, alternate = unique(left), unique(right)
    # Three distinct bodies at three distinct times with a single bounded
    # clock offset. Repeated acknowledgements never supply multiple votes.
    pairs = [(stamp, alternate[key]) for key, stamp in origin.items() if key in alternate]
    if len({stamp for stamp, _ in pairs}) < 3:
        return "insufficient_overlap"
    offsets = {b - a for a, b in pairs}
    if len(offsets) != 1 or abs(next(iter(offsets))) > 2000:
        return "inconsistent_timing"
    return "sequence_overlap"


def _archive_overlap(cur, account_id, chat, row):
    """Compare the whole retained direct pair. Only aggregates leave Postgres."""
    guard = """AND NOT (m.revision_conflict OR m.head_conflict OR m.provisional_sender)
               AND m.thread_parent=''""" if db.GRAPH_TASK_SCHEMA else ""
    cur.execute(
        f"""WITH originals AS MATERIALIZED (
            SELECT c.external_id=%(local)s AS local_side, m.outgoing, m.sent_at,
                   m.body, NOT m.forwarded AND m.reply_id IS NULL AND m.attachments='[]'
                      AND btrim(m.body)<>'' AS usable
            FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
            JOIN messaging_identities i ON i.account_id=m.account_id AND i.identity_id=m.sender_identity_id
            WHERE c.account_id=%(account)s AND c.external_id IN (%(local)s,%(peer)s) AND c.kind='direct'
              AND NOT m.deleted AND m.revision_priority=0 AND i.is_self=m.outgoing
              AND (m.outgoing OR i.external_id IN (%(local)s,%(peer)s)) {guard}
        ), bounds AS (
            SELECT count(*) FILTER (WHERE local_side) AS local_rows,
                   count(*) FILTER (WHERE NOT local_side) AS peer_rows,
                   count(*) FILTER (WHERE local_side AND usable) AS local_texts,
                   count(*) FILTER (WHERE NOT local_side AND usable) AS peer_texts,
                   min(sent_at) FILTER (WHERE local_side) AS first_local,
                   max(sent_at) FILTER (WHERE local_side) AS last_local,
                   min(sent_at) FILTER (WHERE NOT local_side) AS first_peer,
                   max(sent_at) FILTER (WHERE NOT local_side) AS last_peer
            FROM originals
        ), unique_text AS (
            SELECT body, min(sent_at) FILTER (WHERE local_side) AS here,
                   min(sent_at) FILTER (WHERE NOT local_side) AS there
            FROM originals WHERE usable GROUP BY body
            HAVING count(*)=2 AND bool_or(local_side) AND NOT bool_and(local_side)
                AND bool_and(outgoing)=bool_or(outgoing)
        ), matches AS (
            SELECT count(DISTINCT here) AS matched_times, count(DISTINCT there-here) AS offsets,
                   bool_and(abs(extract(epoch FROM there-here))<=2) AS consistent
            FROM unique_text WHERE here>=to_timestamp(%(stamp)s / 1000.0)
        )
        SELECT b.local_rows,b.peer_rows,b.local_texts,b.peer_texts,
               ceil(extract(epoch FROM (greatest(b.first_local,b.first_peer)-least(b.last_local,b.last_peer)))
                    /86400)::int AS gap_days,
               b.first_local>b.last_peer+interval '2 seconds' OR
                   b.first_peer>b.last_local+interval '2 seconds' AS disjoint,
               m.matched_times, m.offsets, m.consistent
        FROM bounds b CROSS JOIN matches m""",
        {"local": row["external_chat_id"], "peer": chat, "account": account_id, "stamp": row["oldest_timestamp_ms"]},
    )
    stats = dict(cur.fetchone())
    if not stats["local_rows"] or not stats["peer_rows"]:
        proof = "missing_archive"
    elif stats["disjoint"]:
        proof = "disjoint_archives"
    elif stats["matched_times"] < 3:
        proof = "insufficient_overlap"
    elif stats["offsets"] != 1 or not stats["consistent"]:
        proof = "inconsistent_timing"
    else:
        proof = "archive_sequence"
    return proof, stats


def _already_covered(cur, account_id, row, cutoff_ms, traces):
    # The second identity may already have the entire requested range.
    # Preserve the original anchor so a disputed mapping can be undone.
    cur.execute(
        """SELECT m.conflicted,h.external_chat_id,h.state,h.reason,h.oldest_timestamp_ms
           FROM messaging_identity_mappings m LEFT JOIN whatsapp_history_cursors h ON h.account_id=m.account_id
             AND h.external_chat_id=CASE WHEN m.lid=%s THEN m.phone ELSE m.lid END
           WHERE m.account_id=%s AND %s IN (m.lid,m.phone) ORDER BY m.conflicted DESC LIMIT 1""",
        (row["external_chat_id"], account_id, row["external_chat_id"]),
    )
    peer = cur.fetchone()
    details = {}
    if not peer or peer["conflicted"] or peer["state"] != "complete" or (
        peer["reason"] != "cutoff_reached" or peer["oldest_timestamp_ms"] >= cutoff_ms
    ):
        if row["state"] != "stalled":
            return False
        proof = "unmapped" if not peer else "conflicted" if peer["conflicted"] else "peer_not_covered"
        details = {"peer_state": peer["state"] if peer else None,
                   "peer_reason": _reason(peer["reason"]) if peer else None}
    else:
        chat = peer["external_chat_id"]
        proof = _shared_boundary(cur, account_id, chat, row)
        details["boundary"] = proof
        if proof in {"missing_boundary", "no_timestamp_match", "no_content_match", "unsupported_content"}:
            proof = _sequence_overlap(cur, account_id, chat, row)
        if row["state"] == "stalled" and proof in {"sparse_sequence", "disjoint_windows", "insufficient_overlap"}:
            details["near_boundary"] = proof
            proof, stats = _archive_overlap(cur, account_id, chat, row)
            details.update(stats)
    if row["state"] == "stalled":
        cur.execute("""UPDATE whatsapp_history_cursors SET recovery_proof=%s
                       WHERE account_id=%s AND external_chat_id=%s""",
                    (proof, account_id, row["external_chat_id"]))
    covered = proof in {"archive_overlap", "content_overlap", "sequence_overlap", "archive_sequence"}
    if traces is not None:
        traces.append({"kind": "history_attempt", "stage": "alias_coverage", "proof": proof,
                       "covered": covered, **details})
    if not covered:
        return False
    cur.execute("""UPDATE whatsapp_history_cursors SET state='complete',reason='alias_covered',
                   request_token=NULL,request_id=NULL WHERE account_id=%s AND external_chat_id=%s""",
                (account_id, row["external_chat_id"]))
    return True


def _response_grace(cur, account_id, chat, token, anchors):
    # Leave room for another chunk without extending a stale attempt.
    cur.execute(
        """UPDATE whatsapp_history_cursors SET reason=%s,
           next_attempt_at=least(next_attempt_at,NOW()+INTERVAL '10 seconds')
           WHERE account_id=%s AND external_chat_id=%s AND state='waiting'
           AND request_token=%s AND next_attempt_at>NOW()""",
        ("repeated_page" if anchors else "empty_response", account_id, chat, token),
    )
    return cur.rowcount


def _advance_alias(cur, account_id, chat, current, alias, anchors, cutoff_ms, terminal):
    """Only bridge a page that overlaps the waiting thread at a known message."""
    if not anchors:
        return "empty"
    boundary = (alias["oldest_timestamp_ms"], alias["oldest_message_id"], alias["oldest_from_me"])
    oldest = min(anchors)
    if oldest[0] >= boundary[0]:
        return "no_older_message"
    if any(key == boundary[1] and (stamp, key, outgoing) != boundary for stamp, key, outgoing in anchors):
        return "boundary_conflict"
    if boundary in anchors:
        proof = "page_overlap"
    else:
        # A normal page excludes the requested message. For replayed pages
        # require both ends inside a range the responding cursor already covers,
        # and the exact boundary stored in that same account and conversation.
        if not current or current["oldest_timestamp_ms"] > oldest[0]:
            return "no_overlap"
        proof = _shared_boundary(cur, account_id, chat, alias)
        if proof not in {"archive_overlap", "content_overlap"}:
            return proof
    # Never copy a different thread's access status or a stale terminal flag.
    stamp, key, outgoing = oldest
    _observe(cur, account_id, alias["external_chat_id"], key, outgoing, stamp, cutoff_ms,
             old=alias, on_demand=True,
             terminal=TransferEnd.EXHAUSTED if proof == "page_overlap" and terminal == TransferEnd.EXHAUSTED else None)
    return proof


def _history_mappings(cur, account_id, proto, counts):
    """Use only explicit provider pairs while holding the active account lock."""
    from messaging_identity import retain_mapping, verified_pair

    pairs = set()
    for entry in getattr(proto, "phoneNumberToLidMappings", ()):
        pair = verified_pair(entry.pnJid, entry.lidJid)
        if pair:
            pairs.add((pair["lid"], pair["phone"]))
    for chat in proto.conversations:
        # A group can mention a participant. Only pair the direct thread itself.
        for other in (getattr(chat, "pnJid", ""), getattr(chat, "lidJid", "")):
            if other and (pair := verified_pair(chat.id, other)):
                pairs.add((pair["lid"], pair["phone"]))
    if not pairs:
        return
    cur.execute("""SELECT lid,phone FROM messaging_identity_mappings
                   WHERE account_id=%s AND lid=ANY(%s)""", (account_id, list({lid for lid, _ in pairs})))
    known = {(row["lid"], row["phone"]) for row in cur.fetchall()}
    counts["history_pairs_seen"] += len(pairs)
    for lid, phone in sorted(pairs - known):
        retain_mapping(cur, account_id, {"lid": lid, "phone": phone})
        counts["history_pairs_new"] += 1


def _session_match(row, session_id, original_id):
    if not session_id and not original_id:
        return "absent"
    if not row:
        return "unmatched_chat"
    if not row["request_id"]:
        return "receipt_pending"
    if row["request_id"] == session_id:
        return "matched"
    if row["request_id"] == original_id:
        return "original_matched"
    return "different_session"


def _gap_response(cur, account_id, chat, anchors, session_id, original_id, complete_access, marker, traces, counts):
    cur.execute("""SELECT request_token,request_id,gap_start,gap_end FROM whatsapp_history_gap_checks
                   WHERE account_id=%s AND external_chat_id=%s AND state='waiting' FOR UPDATE""", (account_id, chat))
    check = cur.fetchone()
    if not check:
        return False
    correlation = _session_match(check, session_id, original_id)
    start, end = (int(check[k].timestamp()*1000) for k in ("gap_start", "gap_end"))
    inside = sum(start < stamp < end for stamp, _, _ in anchors)
    earlier = sum(stamp <= start for stamp, _, _ in anchors)
    result = "inside" if inside else "crossed" if earlier else "recent_only" if anchors else "empty"
    if correlation != "different_session":
        cur.execute("""UPDATE whatsapp_history_gap_checks SET state=%s,request_token=NULL,request_id=NULL
                       WHERE account_id=%s AND external_chat_id=%s""", (result, account_id, chat))
        counts[f"gap_{result}"] += 1
    if traces is not None and len(traces) < 12:
        traces.append({"kind": "history_attempt", "stage": "gap_response", "session": correlation,
                       "attempt_ref": _attempt_ref(check["request_token"]), "transfer": marker,
                       "complete_access_granted": complete_access, "inside": inside, "before": earlier,
                       "after": len(anchors)-inside-earlier})
    # Capture already staged the page. A middle page cannot set the oldest
    # cursor's terminal flag, even if the primary device sends an end marker.
    return True


def observe_history(account_id: str, generation: int, proto, *, outcomes=None, traces=None, session_id=None, original_id=None, complete_access=None):
    """Call only after every accepted projection in the chunk has committed."""
    cutoff_ms = int(history_cutoff().timestamp() * 1000)
    advanced = 0
    counts = outcomes if outcomes is not None else Counter()
    sync_type = SYNC_TYPES.get(proto.syncType, "unknown") if present(proto, "syncType") else "missing"
    counts[f"chunks_{sync_type}"] += 1
    if not proto.conversations:
        counts["chunks_without_conversations"] += 1
    on_demand = sync_type == "on_demand"
    with get_conn() as conn, conn.cursor() as cur:
        if not _eligible(cur, account_id, generation):
            counts["chunks_inactive_session"] += 1
            return 0
        _history_mappings(cur, account_id, proto, counts)
        for conversation in proto.conversations:
            try:
                chat = jid(conversation.id)
            except ValueError:
                chat = None
            if not chat:
                counts["conversations_unsupported"] += 1
                continue
            anchors = [
                (
                    int(item.message.messageTimestamp) * 1000,
                    item.message.key.id,
                    bool(item.message.key.fromMe),
                )
                for item in conversation.messages
                if item.message.messageTimestamp and item.message.key.id
            ]
            terminal = None
            marker = "missing"
            if present(conversation, "endOfHistoryTransferType"):
                value = conversation.endOfHistoryTransferType
                try:
                    transfer = TransferEnd(value)
                except ValueError:
                    marker = "unknown"
                else:
                    marker = transfer.name.lower()
                    if transfer in (TransferEnd.EXHAUSTED, TransferEnd.UNAVAILABLE):
                        terminal = transfer
                        counts[f"transfer_{marker}"] += 1
            if on_demand and _gap_response(
                cur, account_id, chat, anchors, session_id, original_id, complete_access, marker, traces, counts
            ):
                continue
            if not anchors:
                counts["conversations_without_anchors"] += 1
                if not on_demand and terminal is None:
                    continue
            cur.execute(
                """SELECT oldest_timestamp_ms,oldest_message_id,oldest_from_me,seen_anchor_ids,state,request_token,attempts,request_id,protocol_probe
                   FROM whatsapp_history_cursors WHERE account_id = %s AND external_chat_id = %s""",
                (account_id, chat),
            )
            current = cur.fetchone()
            waiting = bool(current and current["state"] == HistoryState.WAITING.value)
            moved = False
            alias = _waiting_alias(cur, account_id, chat) if on_demand else None
            # A delayed response must not consume another request's wait or
            # terminal status. Real older messages are still archive evidence.
            match = {}
            alias_session = _session_match(alias, session_id, original_id)
            if on_demand:
                target = current if waiting else alias
                correlation = _session_match(target, session_id, original_id)
                counts[f"session_{correlation}"] += 1
                match["session"] = correlation
                if complete_access is not None:
                    match["complete_access_granted"] = complete_access
                    counts["access_complete" if complete_access else "access_limited"] += 1
                else:
                    counts["access_unspecified"] += 1
                if alias:
                    match["alias_session"] = alias_session
                if correlation == "different_session":
                    terminal = None
                if target and target["protocol_probe"]:
                    original = chat if waiting else alias["external_chat_id"]
                    control = _probe_anchors(cur, account_id, original, target)
                    returned = set(anchors)
                    boundary = (target["oldest_timestamp_ms"], target["oldest_message_id"], target["oldest_from_me"])
                    match.update(protocol_probe=True, controls_expected=len(control[:-1]),
                                 controls_returned=len(returned.intersection(control[:-1])),
                                 boundary_returned=boundary in returned,
                                 request_anchor_returned=bool(control and control[-1] in returned))
            alias_result = None
            if alias:
                alias_result = _advance_alias(
                    cur, account_id, chat, current, alias, anchors, cutoff_ms,
                    None if alias_session == "different_session" else terminal,
                )
                counts[f"alias_{alias_result}"] += 1
                if alias_result in {"page_overlap", "archive_overlap", "content_overlap"}:
                    advanced += 1
                    counts["alias_cursors_advanced"] += 1
                elif alias_session != "different_session":
                    # A second cursor can still say waiting long after its
                    # deadline. Only the live token can shorten its own wait.
                    counts["alias_grace"] += _response_grace(
                        cur, account_id, alias["external_chat_id"], alias["request_token"], anchors
                    )
            if on_demand and not waiting:
                state = current["state"] if current else "new"
                counts[f"unmatched_{state}_chunks"] += 1
                counts["unmatched_messages"] += len(conversation.messages)
                if alias:
                    counts["unmatched_verified_alias"] += 1
                if traces is not None and len(traces) < 12:
                    traces.append({
                        "kind": "history_attempt", "stage": "unmatched_chat_chunk", **match,
                        "chat_type": chat.split("@")[1], "cursor_state": state,
                        "messages": len(conversation.messages), "anchors": len(anchors),
                        "transfer": marker,
                        "alias_result": alias_result,
                        "alias_attempt_ref": _attempt_ref(alias["request_token"]) if alias else None,
                    })
            if waiting:
                counts["waiting_conversations_matched"] += 1
                if not anchors:
                    counts["waiting_conversations_without_anchors"] += 1
            if anchors:
                fresh = [
                    item
                    for item in anchors
                    if current
                    and (
                        item[0] < current["oldest_timestamp_ms"]
                        or (
                            on_demand
                            and item[0] == current["oldest_timestamp_ms"]
                            and item[1] != current["oldest_message_id"]
                            and item[1] not in current["seen_anchor_ids"]
                        )
                    )
                ]
                stamp, key, outgoing = min(fresh or anchors)
                if current is None:
                    counts["new_conversation_cursors"] += 1
                elif not fresh:
                    counts["conversations_without_new_anchors"] += 1
                    if waiting:
                        counts["waiting_conversations_without_new_anchors"] += 1
                if stamp < cutoff_ms:
                    counts["conversations_with_anchor_before_cutoff"] += 1
                moved = _observe(
                    cur,
                    account_id,
                    chat,
                    key,
                    outgoing,
                    stamp,
                    cutoff_ms,
                    old=current,
                    terminal=terminal,
                    on_demand=on_demand,
                )
                advanced += moved
                if waiting and moved:
                    counts["waiting_conversations_advanced"] += 1
            elif terminal:
                cur.execute(
                    """UPDATE whatsapp_history_cursors SET state = %s, reason = %s,
                    request_token = NULL WHERE account_id = %s AND external_chat_id = %s""",
                    (
                        HistoryState.COMPLETE.value
                        if terminal == TransferEnd.EXHAUSTED
                        else HistoryState.STALLED.value,
                        "source_exhausted"
                        if terminal == TransferEnd.EXHAUSTED
                        else "source_unavailable",
                        account_id,
                        chat,
                    ),
                )
            if waiting and on_demand and anchors:
                oldest = min(stamp for stamp, _, _ in anchors)
                boundary = current["oldest_timestamp_ms"]
                relation = "older" if oldest < boundary else "same" if oldest == boundary else "newer"
                counts[f"waiting_page_{relation}"] += 1
            if waiting and on_demand and terminal is None and not moved and correlation != "different_session":
                _response_grace(cur, account_id, chat, current["request_token"], anchors)
            if waiting:
                counts[f"waiting_transfer_{marker}"] += 1
                if traces is not None and len(traces) < 12:
                    traces.append({
                        "kind": "history_attempt", "stage": "matched_chat_chunk", **match,
                        "attempt_ref": _attempt_ref(current["request_token"]), "attempt": current["attempts"],
                        **({"alias_result": alias_result, "alias_attempt_ref": _attempt_ref(alias["request_token"])}
                           if alias else {}),
                        "sync_type": sync_type, "messages": len(conversation.messages), "anchors": len(anchors),
                        "missing_message_id": sum(not item.message.key.id for item in conversation.messages),
                        "missing_timestamp": sum(not item.message.messageTimestamp for item in conversation.messages),
                        "transfer": marker,
                        "end_flag": conversation.endOfHistoryTransfer if present(conversation, "endOfHistoryTransfer") else None,
                        "advanced": bool(moved),
                    })
        conn.commit()
    return advanced


def capture_history(account_id: str, generation: int, proto, self_jid: str, *, outcomes=None, traces=None, session_id=None, original_id=None, complete_access=None):
    from messaging_archive import stage_records
    from messaging_normalization import MAX_BATCH, history_records

    batch = []
    errors = []
    counts = outcomes if outcomes is not None else Counter()
    accepted_records = 0
    for record, message_proto in history_records(
        proto, self_jid, on_error=lambda: errors.append(True), cutoff=history_cutoff(), include_proto=True
    ):
        batch.append((record, message_proto))
        if len(batch) == MAX_BATCH:
            accepted = stage_records(account_id, generation, [record for record, _ in batch], outcomes=counts)
            accepted_records += accepted
            if accepted:
                from whatsapp_media import store_seed
                for record, source in batch:
                    store_seed(account_id, record, source)
            batch = []
    if batch:
        accepted = stage_records(account_id, generation, [record for record, _ in batch], outcomes=counts)
        accepted_records += accepted
        if accepted:
            from whatsapp_media import store_seed
            for record, source in batch:
                store_seed(account_id, record, source)
    if errors:
        raise ValueError("history_incomplete")
    counts["accepted_inbox_projections"] += accepted_records
    advanced = observe_history(account_id, generation, proto, outcomes=counts, traces=traces, session_id=session_id,
                               original_id=original_id, complete_access=complete_access)
    from whatsapp_media import recover_history_seeds
    recover_history_seeds(account_id, generation, proto, self_jid, connect=get_conn)
    return advanced


def _request_anchor(cur, account_id, row, *, recovery=False):
    """Retry from a real nearby message without moving the durable boundary."""
    if not row["attempts"] or row["reason"] == "request_failed":
        return
    # A bootstrap anchor may be a control record or no longer on the phone.
    # Ask for an overlapping page. Never synthesize a timestamp or message key.
    cur.execute(
        """SELECT m.external_id, m.outgoing, (extract(epoch FROM m.sent_at)*1000)::bigint AS stamp
           FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
           WHERE c.account_id=%s AND c.external_id=%s AND NOT m.deleted
             AND m.revision_priority=0 AND m.external_id<>%s
             AND m.sent_at>=to_timestamp(%s / 1000.0)
           ORDER BY m.sent_at,m.message_id LIMIT %s""",
        (account_id, row["external_chat_id"], row["oldest_message_id"], row["oldest_timestamp_ms"],
         REQUEST_COUNT // 4 if recovery else 2),
    )
    nearby = cur.fetchall()
    if recovery and len(nearby) < 3:
        return
    if nearby:
        index = len(nearby) - 1 if recovery else min(row["attempts"], len(nearby)) - 1
        candidate = nearby[index]
        row.update(oldest_message_id=candidate["external_id"], oldest_from_me=candidate["outgoing"],
                   oldest_timestamp_ms=candidate["stamp"], overlap=index + 1)


def _alternate_request(cur, account_id):
    # A phone can index a direct chat by its other verified address. Only
    # probe an address with no cursor of its own. Never move or rename the
    # original cursor merely because the phone accepted the request.
    cur.execute(
        """SELECT h.*, peer.address AS request_chat
           FROM whatsapp_history_cursors h JOIN messaging_identity_mappings m
             ON h.account_id=m.account_id AND NOT m.conflicted AND h.external_chat_id IN (m.lid,m.phone)
           CROSS JOIN LATERAL (SELECT CASE WHEN h.external_chat_id=m.lid THEN m.phone ELSE m.lid END AS address) peer
           WHERE h.account_id=%s AND h.state='stalled' AND NOT h.alternate_attempted
             AND h.recovery_proof='peer_not_covered'
             AND h.reason IN ('empty_response','repeated_page','response_timeout')
             AND NOT EXISTS (SELECT FROM whatsapp_history_cursors other
                             WHERE other.account_id=h.account_id AND other.external_chat_id=peer.address)
           ORDER BY h.external_chat_id LIMIT 1 FOR UPDATE OF h""",
        (account_id,),
    )
    row = cur.fetchone()
    if row:
        # A nearby later anchor gives the phone room to return the exact
        # original boundary. _advance_alias still requires overlap.
        _request_anchor(cur, account_id, row)
    return row


def _probe_anchors(cur, account_id, chat, row):
    cur.execute(
        """SELECT (extract(epoch FROM m.sent_at)*1000)::bigint AS stamp,m.external_id,m.outgoing
           FROM messaging_conversations c JOIN messaging_messages m USING(account_id,conversation_id)
           WHERE c.account_id=%s AND c.external_id=%s AND NOT m.deleted AND m.revision_priority=0
             AND m.sent_at>to_timestamp(%s/1000.0)
           ORDER BY m.sent_at,m.message_id LIMIT 5""",
        (account_id, chat, row["oldest_timestamp_ms"]),
    )
    return [(m["stamp"], m["external_id"], m["outgoing"]) for m in cur.fetchall()]


def _recover_stalled(cur, account_id, cutoff_ms, traces):
    # Revisit one exhausted boundary per idle poll. A fourth request is
    # justified only when a different real anchor can span the old boundary.
    cur.execute(
        """SELECT * FROM whatsapp_history_cursors WHERE account_id=%s AND state='stalled'
           AND (protocol_probe OR recovery_proof IS NULL) AND reason IN ('empty_response','repeated_page','response_timeout')
           ORDER BY protocol_probe DESC,external_chat_id LIMIT 1 FOR UPDATE""", (account_id,),
    )
    row = cur.fetchone()
    if not row:
        return _alternate_request(cur, account_id)
    if _already_covered(cur, account_id, row, cutoff_ms, traces):
        return None
    if row["protocol_probe"]:
        controls = _probe_anchors(cur, account_id, row["external_chat_id"], row)
        if len(controls) != 5:
            cur.execute("UPDATE whatsapp_history_cursors SET protocol_probe=false WHERE account_id=%s AND external_chat_id=%s",
                        (account_id, row["external_chat_id"]))
            return None
        stamp, key, outgoing = controls[-1]
        row.update(oldest_message_id=key, oldest_from_me=outgoing, oldest_timestamp_ms=stamp, overlap=5)
        return row
    if row["attempts"] > MAX_ATTEMPTS:
        return None
    _request_anchor(cur, account_id, row, recovery=True)
    if traces is not None:
        traces.append({"kind": "history_attempt", "stage": "archive_recovery",
                       "previous_reason": _reason(row["reason"]), "overlap": row.get("overlap", 0),
                       "outcome": "new_anchor" if row.get("overlap") else "no_new_anchor"})
    return row if row.get("overlap") else None


def _claim_gap(cur, account_id, cutoff_ms):
    # Request before the second message after the gap. This leaves one
    # known message on the recent side as a control.
    cur.execute("""SELECT g.external_chat_id,m.external_id AS oldest_message_id,
                     m.outgoing AS oldest_from_me,(extract(epoch FROM m.sent_at)*1000)::bigint AS oldest_timestamp_ms
                   FROM whatsapp_history_gap_checks g JOIN whatsapp_history_cursors h USING(account_id,external_chat_id)
                   JOIN messaging_conversations c ON c.account_id=g.account_id AND c.external_id=g.external_chat_id
                   CROSS JOIN LATERAL (
                     SELECT sent_at,external_id,outgoing FROM messaging_messages
                     WHERE account_id=c.account_id AND conversation_id=c.conversation_id AND NOT deleted
                       AND revision_priority=0 AND sent_at>=g.gap_end
                     ORDER BY sent_at,message_id LIMIT 1 OFFSET 1
                   ) m WHERE g.account_id=%s AND g.state='ready' AND h.state='complete'
                     AND g.gap_start>=to_timestamp(%s/1000.0)
                   ORDER BY g.external_chat_id LIMIT 1 FOR UPDATE OF g""", (account_id, cutoff_ms))
    row = cur.fetchone()
    if row:
        row.update(state="gap", request_token=uuid4().hex, attempts=0, reason=None, protocol_probe=True)
        cur.execute("""UPDATE whatsapp_history_gap_checks SET state='waiting',request_token=%s,
                       deadline=now()+interval '2 minutes' WHERE account_id=%s AND external_chat_id=%s""",
                    (row["request_token"], account_id, row["external_chat_id"]))
    return row


def claim_request(account_id: str, generation: int, *, traces=None) -> dict | None:
    cutoff_ms = int(history_cutoff().timestamp() * 1000)
    with get_conn() as conn, conn.cursor() as cur:
        if not _eligible(cur, account_id, generation, backfill=True):
            return None
        # Also seed existing sessions/chats when no new bootstrap callback arrives.
        cur.execute(
            """INSERT INTO whatsapp_history_cursors
            (account_id, external_chat_id, oldest_message_id, oldest_from_me, oldest_timestamp_ms, seen_anchor_ids)
            SELECT c.account_id, c.external_id, m.external_id,
                m.outgoing, (extract(epoch FROM m.sent_at) * 1000)::bigint, ARRAY[m.external_id]
            FROM messaging_conversations c CROSS JOIN LATERAL (
                SELECT external_id,outgoing,sent_at FROM messaging_messages
                WHERE conversation_id=c.conversation_id AND account_id=c.account_id AND NOT deleted
                ORDER BY sent_at,message_id LIMIT 1
            ) m WHERE c.account_id=%s AND NOT EXISTS (
                SELECT FROM whatsapp_history_cursors h WHERE h.account_id=c.account_id
                AND h.external_chat_id=c.external_id
            ) ON CONFLICT DO NOTHING""",
            (account_id,),
        )
        cur.execute(
            """UPDATE whatsapp_history_cursors SET state = 'complete',
            reason = 'cutoff_reached', request_token = NULL WHERE account_id = %s
            AND oldest_timestamp_ms < %s AND state IN ('ready', 'waiting', 'stalled')""",
            (account_id, cutoff_ms),
        )
        cur.execute(
            """UPDATE whatsapp_history_cursors SET state = 'stalled', protocol_probe=false,
            reason = CASE WHEN reason IN ('request_failed','empty_response','repeated_page') THEN reason
                          WHEN request_id IS NULL THEN 'send_unconfirmed' ELSE 'response_timeout' END,
            request_token = NULL WHERE account_id = %s AND state IN ('ready', 'waiting')
            AND attempts >= %s AND next_attempt_at <= NOW()""",
            (account_id, MAX_ATTEMPTS),
        )
        cur.execute("""SELECT deadline<=now() AS expired,request_token FROM whatsapp_history_gap_checks
                       WHERE account_id=%s AND state='waiting' FOR UPDATE""", (account_id,))
        outstanding = cur.fetchone()
        if outstanding and outstanding["expired"]:
            cur.execute("""UPDATE whatsapp_history_gap_checks SET state='timeout',request_token=NULL,request_id=NULL
                           WHERE account_id=%s AND request_token=%s""", (account_id, outstanding["request_token"]))
            if traces is not None:
                traces.append({"kind": "history_attempt", "stage": "gap_timeout",
                               "attempt_ref": _attempt_ref(outstanding["request_token"])})
        elif outstanding:
            conn.commit()
            return None
        # One outstanding phone request per account; no unbounded per-chat fan-out.
        cur.execute(
            "SELECT 1 FROM whatsapp_history_cursors WHERE account_id = %s AND state = 'waiting' AND next_attempt_at > NOW()",
            (account_id,),
        )
        if cur.fetchone():
            conn.commit()
            return None
        cur.execute(
            """SELECT * FROM whatsapp_history_cursors WHERE account_id = %s
            AND state IN ('ready', 'waiting') AND attempts < %s AND next_attempt_at <= NOW()
            ORDER BY next_attempt_at, external_chat_id LIMIT 1 FOR UPDATE""",
            (account_id, MAX_ATTEMPTS),
        )
        row = cur.fetchone()
        if row and _already_covered(cur, account_id, row, cutoff_ms, traces):
            conn.commit()
            return None
        if row:
            _request_anchor(cur, account_id, row)
        else:
            gap = _claim_gap(cur, account_id, cutoff_ms)
            if gap:
                conn.commit()
                return gap
            row = _recover_stalled(cur, account_id, cutoff_ms, traces)
        if row:
            row["request_token"] = uuid4().hex
            cur.execute(
                """UPDATE whatsapp_history_cursors SET state = 'waiting', attempts = attempts + 1,
                request_token = %s, request_id = NULL, reason = NULL,
                alternate_attempted = alternate_attempted OR %s,
                recovery_proof = NULL,
                next_attempt_at = NOW() + INTERVAL '2 minutes'
                WHERE account_id = %s AND external_chat_id = %s""",
                (row["request_token"], "request_chat" in row, account_id, row["external_chat_id"]),
            )
        conn.commit()
        return row


def finish_send(account_id: str, generation: int, request: dict, request_id: str | None):
    with get_conn() as conn, conn.cursor() as cur:
        if not _eligible(cur, account_id, generation):
            return False
        if request["state"] == "gap":
            cur.execute("""UPDATE whatsapp_history_gap_checks SET request_id=%s,state=%s
                           WHERE account_id=%s AND external_chat_id=%s AND request_token=%s AND state='waiting'""",
                        (request_id, "waiting" if request_id else "send_failed", account_id,
                         request["external_chat_id"], request["request_token"]))
        elif request_id:
            cur.execute(
                """UPDATE whatsapp_history_cursors SET request_id = %s
                WHERE account_id = %s AND external_chat_id = %s AND request_token = %s AND state = 'waiting'""",
                (request_id, account_id, request["external_chat_id"], request["request_token"]),
            )
        else:
            cur.execute(
                """UPDATE whatsapp_history_cursors SET state = 'ready', reason = 'request_failed',
                next_attempt_at = NOW() + make_interval(secs => 60 * attempts)
                WHERE account_id = %s AND external_chat_id = %s AND request_token = %s AND state = 'waiting'""",
                (account_id, request["external_chat_id"], request["request_token"]),
            )
        saved = cur.rowcount > 0
        conn.commit()
        return saved


async def request_once(client, account_id: str, generation: int, *, on_progress=None, on_trace=None) -> bool:
    import asyncio

    from tryx.types import JID

    if on_progress:
        on_progress("history_claim")
    traces = []
    request = await asyncio.to_thread(claim_request, account_id, generation, traces=traces)
    if on_trace:
        for trace in traces:
            on_trace(trace)
    if not request:
        if on_progress:
            on_progress("history_no_request_due")
        return False
    request_id = None
    server = "unknown"
    # Sparse chats may run out of alternative anchors. Try smaller pages
    # without changing the boundary or inferring that the chat is exhausted.
    count = 50 if request["protocol_probe"] else REQUEST_COUNT
    if (request["state"] != "stalled" and request["attempts"] > request.get("overlap", 0)
            and request["reason"] != "request_failed"):
        count = 50 if request["attempts"] == 1 else 25
    try:
        if on_progress:
            on_progress("history_send")
        user, server = jid(request.get("request_chat", request["external_chat_id"])).split("@")
        request_id = await asyncio.wait_for(
            client.advanced.fetch_message_history(
                JID(user, server),
                request["oldest_message_id"],
                request["oldest_from_me"],
                # Tryx forwards this integer unchanged. WhatsApp's on-demand
                # field is named *Ms but takes Unix seconds (whatsmeow send.go).
                request["oldest_timestamp_ms"] // 1000,
                count,
            ),
            timeout=30,
        )
    finally:
        if on_progress:
            on_progress("history_sent" if request_id else "history_no_send_receipt")
            on_progress("history_save_receipt")
        saved = await asyncio.to_thread(finish_send, account_id, generation, request, request_id)
        if on_trace:
            on_trace({"kind": "history_attempt", "stage": "send_result",
                      "attempt_ref": _attempt_ref(request["request_token"]), "attempt": request["attempts"] + 1,
                      "overlap": request.get("overlap", 0), "page_size": count,
                      "previous_reason": _reason(request["reason"]),
                      "protocol_probe": request["protocol_probe"], "gap_check": request["state"] == "gap",
                      "timestamp_unit": "seconds", "chat_type": server, "alternate_address": "request_chat" in request,
                      "anchor_outgoing": request["oldest_from_me"],
                      "send_receipt": bool(request_id), "saved": saved})
        if on_progress:
            on_progress("history_receipt_saved" if saved else "history_receipt_no_longer_current")
    return True


def _reason(value):
    return value if value in {
        "empty_response", "repeated_page", "alias_covered",
        "response_timeout", "send_unconfirmed", "source_unavailable", "request_failed", "source_exhausted", "cutoff_reached"
    } else "unspecified"


def cursor_progress(cur, owner):
    cur.execute(
        """SELECT h.state,h.reason,COUNT(*) AS n FROM whatsapp_history_cursors h
        JOIN messaging_accounts a USING(account_id)
        WHERE a.user_email=%s AND a.provider='whatsapp' GROUP BY h.state,h.reason""",
        (owner,),
    )
    counts = Counter()
    for row in cur.fetchall():
        key = row["state"]
        if row["reason"] or key in {"complete", "stalled"}:
            key += "." + _reason(row["reason"])
        counts[key] += row["n"]
    return dict(counts)


def retry(owner: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """WITH account AS (
                SELECT account_id FROM messaging_accounts
                WHERE user_email=%s AND provider='whatsapp' AND NOT history_backfill_paused FOR UPDATE
            ), stalled AS (
                SELECT h.account_id,h.external_chat_id,h.reason
                FROM account JOIN whatsapp_history_cursors h USING(account_id)
                WHERE h.state='stalled' FOR UPDATE OF h
            ), retried AS (
                UPDATE whatsapp_history_cursors h SET state='ready',attempts=0,recovery_proof=NULL,alternate_attempted=false,protocol_probe=false,
                    request_token=NULL,next_attempt_at=NOW(),reason=NULL
                FROM stalled s WHERE h.account_id=s.account_id AND h.external_chat_id=s.external_chat_id
                RETURNING s.reason
            ) SELECT reason,COUNT(*) AS n FROM retried GROUP BY reason""",
            (owner,),
        )
        reasons = Counter()
        for row in cur.fetchall():
            reasons[_reason(row["reason"])] += row["n"]
        conn.commit()
    logger.info("[messaging] whatsapp_history_retried cursors=%d previous_reasons=%s", sum(reasons.values()), dict(reasons))


def counts(owner: str) -> dict:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) FILTER (WHERE h.state IN ('ready', 'waiting')) AS history_pending,
            count(*) FILTER (WHERE h.state = 'stalled') AS history_stalled
            FROM whatsapp_history_cursors h JOIN messaging_accounts a USING(account_id)
            WHERE a.user_email = %s AND a.provider = 'whatsapp' AND NOT a.history_backfill_paused""",
            (owner,),
        )
        return cur.fetchone()
