"""Owner-scoped external archive and transactional, replay-safe inbox draining."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from enum import Enum
from time import monotonic

from psycopg.errors import QueryCanceled
from psycopg.types.json import Jsonb

import db
import graph_archive_links as graph_archive
import messenger_reads
from db import get_conn
from messaging_history import history_cutoff, within_history_window
from messaging_normalization import (
    MAX_BATCH,
    MAX_TEXT,
    ConnectionState,
    Origin,
    Provider,
    RecordKind,
    group_identity,
    jid,
    stable_id,
)
from observability import learning_activity
from observability.logger import get_runtime_logger
from whatsapp_diagnostics import failure_event

logger = get_runtime_logger(__name__)


SELECTED_PROVIDERS = {Provider.TEAMS.value, Provider.SLACK.value}


class Context(str, Enum):
    WORK = "work"
    PERSONAL = "personal"
    MIXED = "mixed"
    UNCLASSIFIED = "unclassified"


def account(owner: str, provider: Provider = Provider.WHATSAPP) -> dict:
    with get_conn() as conn, conn.cursor() as cur:
        if provider == Provider.SLACK:
            cur.execute(
                """SELECT bool_or(enabled) AS enabled,
                   CASE WHEN bool_or(enabled AND state='connected') THEN 'connected'
                        WHEN bool_or(enabled AND state='attention') THEN 'attention' ELSE 'disconnected' END AS state,
                   CASE WHEN min(context)=max(context) THEN min(context) ELSE 'mixed' END AS context,
                   max(last_capture_at) AS last_capture_at, sum(capture_failures) AS capture_failures
                   FROM messaging_accounts WHERE user_email=%s AND provider='slack' HAVING count(*)>0""",
                (owner,),
            )
        else:
            cur.execute(
                "SELECT * FROM messaging_accounts WHERE user_email = %s AND provider = %s",
                (owner, provider.value),
            )
        row = cur.fetchone()
        return row or {"enabled": False, "state": "disconnected", "context": "mixed"}


def set_whatsapp_backfill_paused(owner: str, paused: bool) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO messaging_accounts(account_id, user_email, provider, history_backfill_paused)
               VALUES (%s, %s, 'whatsapp', %s)
               ON CONFLICT (user_email, provider) WHERE provider<>'slack' DO UPDATE SET
                   history_backfill_paused = EXCLUDED.history_backfill_paused""",
            (stable_id(owner, Provider.WHATSAPP.value), owner, paused),
        )
        conn.commit()


def set_connection(owner: str, enabled: bool, provider: Provider = Provider.WHATSAPP) -> dict:
    account_id = stable_id(owner, provider.value)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO messaging_accounts(account_id, user_email, provider, enabled, state)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (user_email, provider) WHERE provider<>'slack' DO UPDATE SET
                enabled = EXCLUDED.enabled,
                generation = messaging_accounts.generation + 1,
                state = CASE WHEN EXCLUDED.enabled THEN 'connecting' ELSE 'disconnected' END,
                error_code = NULL
            RETURNING *
        """,
            (
                account_id,
                owner,
                provider.value,
                enabled,
                ConnectionState.CONNECTING.value if enabled else ConnectionState.DISCONNECTED.value,
            ),
        )
        row = cur.fetchone()
        conn.commit()
        return row


def set_context(
    owner: str,
    context: Context,
    conversation_id: str | None = None,
    provider: Provider = Provider.WHATSAPP,
):
    with get_conn() as conn, conn.cursor() as cur:
        if conversation_id:
            cur.execute(
                """
                UPDATE messaging_conversations c SET context = %s
                FROM messaging_accounts a WHERE c.account_id = a.account_id
                  AND a.user_email = %s AND c.conversation_id = %s AND a.provider = %s
            """,
                (context.value, owner, conversation_id, provider.value),
            )
        else:
            cur.execute(
                "UPDATE messaging_accounts SET context = %s WHERE user_email = %s AND provider = %s",
                (context.value, owner, provider.value),
            )
        if not cur.rowcount:
            raise LookupError("not_found")
        conn.commit()


def bind_self(account_id: str, generation: int, provider: Provider, external_id: str):
    """Pin the authenticated account before any capture or cursor can advance."""
    external_id = jid(external_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT self_jid FROM messaging_accounts WHERE account_id = %s AND generation = %s AND enabled AND provider = %s FOR UPDATE",
            (account_id, generation, provider.value),
        )
        row = cur.fetchone()
        if not row or (row["self_jid"] and row["self_jid"] != external_id):
            raise ValueError("account_mismatch")
        cur.execute(
            "UPDATE messaging_accounts SET self_jid = %s WHERE account_id = %s",
            (external_id, account_id),
        )
        conn.commit()


def runtime_state(
    account_id: str, generation: int, state: ConnectionState, error: str | None = None
):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_accounts SET state = %s, error_code = %s,
            capture_failures = capture_failures + CASE WHEN %s IN ('capture_incomplete', 'history_incomplete') THEN 1 ELSE 0 END
            WHERE account_id = %s AND generation = %s AND enabled""",
            (ConnectionState(state).value, error, error, account_id, generation),
        )
        conn.commit()


def validate_record(record: dict) -> dict:
    """Rebuild the allow-list at the persistence boundary, including replay input."""
    result = {
        key: record[key]
        for key in (
            "kind",
            "origin",
            "chat",
            "sender",
            "id",
            "sent_at",
            "effective_at",
            "outgoing",
            "name",
            "title",
            "self_jid",
            "body",
            "attachments",
            "reply_id",
        )
    }
    for name in ("reply_chat", "reply_sender"):
        result[name] = jid(record.get(name)) or None
    result["thread_parent"] = str(record.get("thread_parent") or "")
    for name in ("provisional_sender", "partial_metadata", "unresolved_quote_scope"):
        result[name] = record.get(name) is True
    if any(len(str(result.get(k) or "")) > 512 for k in ("id","reply_id","thread_parent","reply_chat","reply_sender")):
        raise ValueError("invalid_message_key")
    result["conversation_kind"] = record.get("conversation_kind")
    from messaging_links import phone, slack_workspace_label, username

    source_username = slack_workspace_label if str(result["chat"]).endswith("@slack.conversation") else username
    result["source_username"] = source_username(record.get("source_username"))
    result["source_phone"] = phone(record.get("source_phone"))
    result["source_metadata_known"] = record.get("source_metadata_known") is True
    from messaging_identity import validate_mappings, validate_profiles

    result["profiles"] = validate_profiles(record.get("profiles", []))
    result["identity_mappings"] = validate_mappings(record.get("identity_mappings", []))
    result["forwarded"] = bool(record.get("forwarded", True))
    if result["conversation_kind"] not in (None, "direct", "group", "channel"):
        raise ValueError("unsupported_conversation_kind")
    RecordKind(result["kind"])
    Origin(result["origin"])
    for key in ("chat", "sender", "self_jid"):
        result[key] = jid(result[key])
    partial_mutation = (db.GRAPH_TASK_SCHEMA and result["partial_metadata"] and result["kind"] in ("edit","revoke")
                        and result["chat"].endswith(("@teams.chat","@teams.channel","@slack.conversation")))
    if result["thread_parent"] and not result["chat"].endswith(("@teams.channel", "@slack.conversation")):
        raise ValueError("invalid_thread_scope")
    if result["provisional_sender"] and "@telegram." not in result["chat"]:
        raise ValueError("invalid_provisional_sender")
    if not result["chat"] or not (result["sender"] or partial_mutation) or not result["id"]:
        raise ValueError("missing_message_identity")
    for key in ("sent_at", "effective_at"):
        parsed = datetime.fromisoformat(result[key])
        if parsed.tzinfo is None:
            raise ValueError("missing_timezone")
    if len(result["body"]) > MAX_TEXT or len(result["attachments"]) > 5:
        raise ValueError("record_too_large")
    result["attachments"] = [
        {
            "type": str(item["type"])[:32],
            "filename": str(item.get("filename", ""))[:512],
            "size": max(0, int(item.get("size", 0))),
        }
        for item in result["attachments"]
    ]
    return result


def _eligible_arrival(cur, account_id, record, cutoff=None):
    if within_history_window(record, cutoff):
        return True
    if not db.GRAPH_TASK_SCHEMA or record["kind"] not in ("edit","revoke"):
        return False
    # History limits admission of old messages. An already-retained message
    # still accepts subsequent provider corrections and revocations.
    cur.execute("""SELECT FROM messaging_messages WHERE account_id=%s AND conversation_id=%s
        AND external_id=%s AND (thread_parent=%s OR %s) LIMIT 1""",
                (account_id, stable_id(account_id, record["chat"]), record["id"],
                 record.get("thread_parent") or "", record["chat"].endswith("@slack.conversation")))
    return cur.fetchone() is not None


def stage_records(
    account_id: str, generation: int, records: list[dict], *,
    selection_version: int | None = None, outcomes: Counter | None = None,
) -> int:
    if len(records) > MAX_BATCH:
        raise ValueError("batch_too_large")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT generation, enabled, self_jid, provider FROM messaging_accounts WHERE account_id = %s FOR UPDATE",
            (account_id,),
        )
        row = cur.fetchone()
        if not row or not row["enabled"] or row["generation"] != generation:
            return 0  # Late native callbacks cannot repopulate a stopped connection.
        cutoff = history_cutoff()
        records = [validate_record(record) for record in records]
        records = [record for record in records if _eligible_arrival(cur,account_id,record,cutoff)]
        for record in records:
            for key in ("chat", "sender", "self_jid", "reply_chat", "reply_sender"):
                if not record[key]:
                    continue
                identity_provider = ("telegram" if "@telegram." in record[key]
                                     else "teams" if "@teams." in record[key]
                                     else "slack" if "@slack." in record[key]
                                     else "whatsapp")
                if identity_provider != row["provider"]:
                    raise ValueError("provider_mismatch")
        if row["provider"] in SELECTED_PROVIDERS:
            chats = list({record["chat"] for record in records})
            cur.execute("""SELECT archive_chat, selection_version FROM messaging_sources
                WHERE account_id=%s AND selected AND available AND archive_chat = ANY(%s)""",
                (account_id, chats))
            allowed = {item["archive_chat"]: item["selection_version"] for item in cur.fetchall()}
            records = [{**record, "selection_version": allowed[record["chat"]]}
                       for record in records if record["chat"] in allowed
                       and selection_version is not None
                       and allowed[record["chat"]] == selection_version]
        from messaging_identity import retain_mapping, retain_profile

        for record in records:
            if record['profiles'] and row['provider'] != Provider.TELEGRAM.value:
                raise ValueError('provider_mismatch')
            if record['identity_mappings'] and row['provider'] != Provider.WHATSAPP.value:
                raise ValueError('provider_mismatch')
            for profile in record.pop('profiles'):
                if profile['external_id'] not in (record['sender'], record['chat']):
                    raise ValueError('profile_identity_mismatch')
                retain_profile(cur, account_id, profile, row['self_jid'] or record['self_jid'])
            for mapping in record.pop('identity_mappings'):
                retain_mapping(cur, account_id, mapping)
        if row["self_jid"] and any(
            r["self_jid"] and r["self_jid"] != row["self_jid"] for r in records
        ):
            raise ValueError("account_mismatch")
        own_ids = {r["self_jid"] for r in records if r["self_jid"]}
        if len(own_ids) > 1:
            raise ValueError("account_mismatch")
        if own_ids and not row["self_jid"]:
            cur.execute(
                "UPDATE messaging_accounts SET self_jid = %s WHERE account_id = %s",
                (next(iter(own_ids)), account_id),
            )
        cur.execute(
            "SELECT count(*) AS n, COALESCE(sum(pg_column_size(payload)), 0) AS bytes FROM messaging_inbox WHERE account_id = %s AND processed_at IS NULL",
            (account_id,),
        )
        size = cur.fetchone()
        if (
            size["n"] + len(records) > 50000
            or size["bytes"] + sum(len(json.dumps(r).encode()) for r in records) > 128 * 1024 * 1024
        ):
            raise ValueError("queue_full")
        inserted = 0
        for record in records:
            digest = stable_id(json.dumps(record, sort_keys=True))
            cur.execute(
                """INSERT INTO messaging_inbox(account_id, generation, record_hash, payload)
                VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (account_id, generation, digest, Jsonb(record)),
            )
            inserted += cur.rowcount
        if records:
            cur.execute(
                "UPDATE messaging_accounts SET last_capture_at = NOW() WHERE account_id = %s",
                (account_id,),
            )
        conn.commit()
    if outcomes is not None:
        outcomes["inserted_inbox_projections"] += inserted
        outcomes["duplicate_inbox_projections"] += len(records) - inserted
    return len(records)


def _apply(cur, account_id: str, record: dict):
    graph_archive.bind_account(cur,account_id)
    version = record.get("selection_version")
    record = validate_record(record)
    if db.GRAPH_TASK_SCHEMA == 'brain_graph':
        cur.execute("SELECT graph_archive_slot_erased(%s,%s,%s,%s) AS blocked",
                    (account_id,record["chat"],record["id"],record.get("thread_parent")))
        if cur.fetchone()["blocked"]:
            return
    conversation_id = stable_id(account_id, record["chat"])
    identity_id = stable_id(account_id, record["sender"])
    message_id = stable_id(account_id, record["chat"], record["sender"], record["id"])
    if db.GRAPH_TASK_SCHEMA:
        import messenger_revisions
        message_id = messenger_revisions.resolve(cur,account_id,record,version)
        if message_id is None:
            return
        identity_id = stable_id(account_id,record["sender"])
    is_mutation = record["kind"] != RecordKind.MESSAGE.value
    name = "" if is_mutation else record["name"]
    cur.execute(
        """INSERT INTO messaging_identities
        (identity_id, account_id, external_id, display_name, is_self)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (identity_id) DO UPDATE SET
            display_name = COALESCE(NULLIF(messaging_identities.display_name, ''), EXCLUDED.display_name),
            is_self = messaging_identities.is_self OR EXCLUDED.is_self""",
        (
            identity_id,
            account_id,
            record["sender"],
            name,
            record["sender"] == record["self_jid"],
        ),
    )
    cur.execute(
        """INSERT INTO messaging_conversations
        (conversation_id, account_id, external_id, title, kind, source_username, source_phone)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (conversation_id) DO UPDATE SET
        title = COALESCE(NULLIF(messaging_conversations.title, ''), EXCLUDED.title),
        kind = CASE WHEN %s THEN messaging_conversations.kind ELSE EXCLUDED.kind END,
        source_username = CASE WHEN %s THEN EXCLUDED.source_username ELSE messaging_conversations.source_username END,
        source_phone = CASE WHEN %s THEN EXCLUDED.source_phone ELSE messaging_conversations.source_phone END""",
        (
            conversation_id,
            account_id,
            record["chat"],
            record["title"],
            record.get("conversation_kind")
            or ("group" if group_identity(record["chat"]) else "direct"),
            record.get("source_username"),
            record.get("source_phone"),
            is_mutation,
            record.get("source_metadata_known", False),
            record.get("source_metadata_known", False),
        ),
    )
    if not group_identity(record["chat"]):
        cur.execute(
            """INSERT INTO messaging_identities
            (identity_id, account_id, external_id, display_name)
            VALUES (%s, %s, %s, %s) ON CONFLICT (identity_id) DO NOTHING""",
            (stable_id(account_id, record["chat"]), account_id, record["chat"], record["title"]),
        )
    if record["self_jid"]:
        cur.execute(
            "UPDATE messaging_accounts SET self_jid = %s WHERE account_id = %s",
            (record["self_jid"], account_id),
        )
    if not is_mutation and not record["provisional_sender"]:
        if db.GRAPH_TASK_SCHEMA:
            cur.execute("SELECT graph_observe_sender(%s,%s,%s,%s)",(account_id,conversation_id,identity_id,record["sent_at"]))
        else:
            cur.execute(
                """INSERT INTO messaging_memberships
                (account_id, conversation_id, identity_id, first_observed_at, last_observed_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (conversation_id, identity_id) DO UPDATE SET
                    first_observed_at = LEAST(messaging_memberships.first_observed_at, EXCLUDED.first_observed_at),
                    last_observed_at = GREATEST(messaging_memberships.last_observed_at, EXCLUDED.last_observed_at)""",
                (account_id, conversation_id, identity_id, record["sent_at"], record["sent_at"]),
            )
    if db.GRAPH_TASK_SCHEMA:
        messenger_revisions.write(cur,account_id,record,message_id,conversation_id,identity_id,version)
        return
    priority = 2 if record["kind"] == RecordKind.REVOKE.value else int(is_mutation)
    cur.execute(
        """INSERT INTO messaging_messages
        (message_id, account_id, conversation_id, sender_identity_id, external_id,
         sent_at, effective_at, revision_priority, body, deleted, outgoing, reply_id, attachments, forwarded)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (message_id) DO UPDATE SET
            body = CASE WHEN EXCLUDED.deleted THEN messaging_messages.body ELSE EXCLUDED.body END,
            deleted = EXCLUDED.deleted,
            effective_at = EXCLUDED.effective_at, revision_priority = EXCLUDED.revision_priority,
            reply_id = EXCLUDED.reply_id,
            forwarded = CASE WHEN EXCLUDED.deleted THEN messaging_messages.forwarded ELSE EXCLUDED.forwarded END,
            attachments = CASE WHEN EXCLUDED.deleted THEN messaging_messages.attachments ELSE EXCLUDED.attachments END
        WHERE (EXCLUDED.effective_at, EXCLUDED.revision_priority)
            > (messaging_messages.effective_at, messaging_messages.revision_priority)
          AND (EXCLUDED.revision_priority > 0 OR messaging_messages.revision_priority = 0)
          AND (NOT messaging_messages.deleted OR EXCLUDED.deleted)
    """,
        (
            message_id,
            account_id,
            conversation_id,
            identity_id,
            record["id"],
            record["sent_at"],
            record["effective_at"],
            priority,
            record["body"],
            record["kind"] == RecordKind.REVOKE.value,
            record["outgoing"],
            record["reply_id"],
            Jsonb(record["attachments"]),
            record["forwarded"],
        ),
    )
    if not is_mutation:
        cur.execute(
            """UPDATE messaging_messages SET sent_at = LEAST(sent_at, %s)
            WHERE message_id = %s""",
            (record["sent_at"], message_id),
        )
        cur.execute(
            """UPDATE messaging_messages SET body = %s, attachments = %s
            WHERE message_id = %s AND deleted AND body = '' """,
            (record["body"], Jsonb(record["attachments"]), message_id),
        )
    revision_hash = stable_id(
        record["kind"],
        record["effective_at"],
        record["body"],
        json.dumps(record["attachments"], sort_keys=True),
    )
    cur.execute(
        """INSERT INTO messaging_revisions
        (message_id, revision_hash, kind, source_time, body, attachments, origin)
        VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (
            message_id,
            revision_hash,
            record["kind"],
            record["effective_at"],
            record["body"],
            Jsonb(record["attachments"]),
            record["origin"],
        ),
    )


@learning_activity.stage("archive_drain")
def drain_once(account_id: str | None = None) -> int:
    """A committed record is its checkpoint; SKIP LOCKED allows safe worker overlap."""
    with get_conn() as conn, conn.cursor() as cur:
        learning_activity.execute(cur, "archive_claim", """SELECT * FROM messaging_inbox WHERE processed_at IS NULL
            AND attempts < 5 AND next_attempt_at <= NOW() AND (%s::text IS NULL OR account_id=%s)
            ORDER BY (payload->>'origin' = 'live') DESC, inbox_id
            LIMIT 50 FOR UPDATE SKIP LOCKED""",(account_id,account_id))
        rows = cur.fetchall()
        failures = Counter()
        for row in rows:
            # A savepoint permits one malformed item to fail without losing peers.
            account_row = None
            try:
                with conn.transaction():
                    cur.execute("SELECT provider, enabled, generation FROM messaging_accounts WHERE account_id=%s FOR UPDATE", (row["account_id"],))
                    account_row = cur.fetchone()
                    allowed = bool(account_row)
                    if allowed and account_row["provider"] in SELECTED_PROVIDERS:
                        allowed = account_row["enabled"] and account_row["generation"] == row["generation"]
                        cur.execute("""SELECT 1 FROM messaging_sources WHERE account_id=%s
                            AND archive_chat=%s AND selected AND available AND selection_version=%s""",
                            (row["account_id"], row["payload"].get("chat"),
                             row["payload"].get("selection_version")))
                        allowed = allowed and bool(cur.fetchone())
                    if allowed and _eligible_arrival(cur,row["account_id"],row["payload"]):
                        _apply(cur, row["account_id"], row["payload"])
                    cur.execute(
                        """UPDATE messaging_inbox SET processed_at = NOW(),
                        payload = '{}'::jsonb WHERE inbox_id = %s""",
                        (row["inbox_id"],),
                    )
            except Exception as exc:
                provider = account_row["provider"] if account_row else "unknown"
                if provider in ("whatsapp", "unknown"):
                    detail = failure_event("archive_apply", exc)
                    failures[provider, detail["category"], detail["reason"], detail.get("sqlstate")] += 1
                cur.execute(
                    """UPDATE messaging_inbox SET attempts = attempts + 1,
                    next_attempt_at = NOW() + INTERVAL '1 minute' WHERE inbox_id = %s""",
                    (row["inbox_id"],),
                )
        conn.commit()
        for (provider, category, reason, sqlstate), count in failures.items():
            logger.warning(
                "[messaging] archive_apply_failed provider=%s count=%d category=%s reason=%s sqlstate=%s",
                provider, count, category, reason, sqlstate,
            )
        return len(rows)


def identities(
    owner: str, contact_id: str | None = None, provider: Provider = Provider.WHATSAPP,
    *, query: str = "", limit: int = 500, offset: int = 0, include_recent_message: bool = True,
) -> list[dict]:
    from messaging_links import source_link

    if provider == Provider.TEAMS:
        from teams_identity import ensure_existing

        ensure_existing(owner, connection_factory=get_conn)
    with get_conn() as conn, conn.cursor() as cur:
        # Collapse only a provider-verified pair with compatible contact links.
        # Filtering/pagination happen after grouping; message identities stay intact.
        graph_archive.bind_owner(cur,owner)
        identities_from = "messaging_identities i JOIN accounts USING(account_id)"
        identity_args = ()
        if graph_archive.ENABLED and contact_id is None:
            # Scope by account before walking graph dependencies. The general
            # identity view can authorize every identity before this join.
            identities_from = """(
                WITH candidates AS MATERIALIZED (
                    SELECT i.identity_id, o.node_id FROM accounts
                    JOIN messaging_identities i USING(account_id)
                    JOIN graph_node_origins o
                      ON o.relation='messaging_identities' AND o.row_key=jsonb_build_array(i.identity_id)
                )
                SELECT n.*, contact.row_key->>0 AS contact_id, link.qualifiers->>'link_origin' AS link_origin
                FROM candidates src
                JOIN graph_readable_roots(ARRAY(SELECT node_id FROM candidates)) visible USING(node_id)
                JOIN messaging_identities n USING(identity_id)
                LEFT JOIN LATERAL (
                    SELECT object_id, qualifiers FROM graph_readable_binary
                    WHERE subject_id=src.node_id AND predicate='RESOLVES_TO' OFFSET 0
                ) link ON true
                LEFT JOIN graph_node_origins contact
                  ON contact.node_id=link.object_id AND contact.relation='contacts'
            ) i"""
        elif graph_archive.ENABLED:
            identities_from = """(
                SELECT n.*,contact.row_key->>0 AS contact_id,link.qualifiers->>'link_origin' AS link_origin
                FROM graph_node_origins contact
                CROSS JOIN LATERAL (
                    SELECT subject_id,qualifiers FROM graph_readable_binary
                    WHERE object_id=contact.node_id AND predicate='RESOLVES_TO' OFFSET 0
                ) link
                JOIN graph_node_origins source
                  ON source.node_id=link.subject_id AND source.relation='messaging_identities'
                JOIN messaging_identities n ON n.identity_id=source.row_key->>0
                JOIN accounts a ON a.account_id=n.account_id
                WHERE contact.relation='contacts' AND contact.row_key=jsonb_build_array(%s::text)
            ) i"""
            identity_args = (contact_id,)
        workspace = (
            ", (SELECT workspace_name FROM slack_connections WHERE account_id=i.account_id) AS workspace_name"
            if provider == Provider.SLACK else ""
        )
        cur.execute(
            f"""WITH accounts AS (
                SELECT account_id FROM messaging_accounts WHERE user_email=%s AND provider=%s
            ), scoped AS MATERIALIZED (
                SELECT i.*{workspace} FROM {identities_from}
                WHERE (%s::text IS NULL OR i.contact_id=%s)
            ), resolved AS (
                SELECT i.*, c.display_name AS contact_name,
                    COALESCE(p.identity_id, i.identity_id) AS canonical_id
                FROM scoped i
                LEFT JOIN messaging_identity_mappings m ON m.account_id=i.account_id
                    AND m.lid=i.external_id AND NOT m.conflicted
                LEFT JOIN scoped p ON p.account_id=i.account_id AND p.external_id=m.phone
                    AND p.contact_id IS NOT DISTINCT FROM i.contact_id
                LEFT JOIN contacts c ON c.contact_id=i.contact_id
            ), aliases AS (
                SELECT canonical_id, min(NULLIF(display_name,'')) AS alias_name,
                    jsonb_agg(jsonb_build_object('identity_id',identity_id,
                        'external_id',external_id) ORDER BY external_id) AS source_identities,
                    bool_or(strpos(lower(concat_ws(' ', display_name,external_id,
                        source_username,source_phone,contact_name)),lower(%s))>0) AS matches_query
                FROM resolved GROUP BY canonical_id
            ) SELECT r.*,
                COALESCE(NULLIF(r.display_name,''),a.alias_name,r.contact_name,'') AS resolved_display_name,
                a.source_identities,
                COALESCE((SELECT jsonb_agg(suggestion) FROM (
                    SELECT p.contact_id,p.display_name FROM contacts p
                    WHERE r.contact_id IS NULL AND r.external_id LIKE '%%@s.whatsapp.net'
                      AND EXISTS (SELECT 1 FROM unnest(p.phones) AS phone
                        WHERE regexp_replace(phone,'[^0-9]','','g')=split_part(r.external_id,'@',1))
                    ORDER BY p.contact_id LIMIT 3) suggestion),'[]'::jsonb) AS suggested_contacts
            FROM resolved r JOIN aliases a ON a.canonical_id=r.identity_id
            WHERE r.identity_id=r.canonical_id AND a.matches_query
            ORDER BY resolved_display_name,r.external_id,r.identity_id LIMIT %s OFFSET %s""",
            (owner, provider.value, *identity_args, contact_id, contact_id,
             query.strip(), min(max(limit, 1), 500), max(offset, 0)),
        )
        rows = cur.fetchall()
        # Show a recent message as evidence for identifying otherwise opaque IDs.
        # Only include messages actually sent by the account, never infer identity
        # from a mention or from the contents of the message.
        for row in rows if include_recent_message else []:
            aliases = [alias['identity_id'] for alias in row['source_identities']]
            cur.execute(messenger_reads.query(cur,owner,"""SELECT c.title, m.sent_at, left(m.body, 180) AS body
                FROM @messages m JOIN messaging_conversations c
                  ON c.account_id=m.account_id AND c.conversation_id=m.conversation_id
                WHERE m.account_id=%s AND m.sender_identity_id=ANY(%s)
                  AND NOT m.deleted AND m.body<>''
                ORDER BY m.sent_at DESC, m.message_id DESC LIMIT 1"""),
                (row['account_id'], aliases))
            row['recent_message'] = cur.fetchone()
        return [{**row, 'display_name': row['resolved_display_name'], 'source_link': source_link(provider.value, row['external_id'],
                    source_username=row.get('source_username'), source_phone=row.get('source_phone'))}
                for row in rows]


def link_identity(
    owner: str, identity_id: str, contact_id: str | None, provider: Provider = Provider.WHATSAPP,
    *, expected_contact_id: str | None = None, require_unchanged: bool = False,
):
    with get_conn() as conn, conn.cursor() as cur:
        # Match the metadata writer's account-first locking order.
        cur.execute("""SELECT a.account_id FROM messaging_accounts a JOIN messaging_identities i USING(account_id)
            WHERE a.user_email=%s AND a.provider=%s AND i.identity_id=%s FOR UPDATE OF a""",
                    (owner, provider.value, identity_id))
        account = cur.fetchone()
        if not account:
            raise LookupError('not_found')
        graph_archive.bind_owner(cur,owner)
        if db.GRAPH_TASK_SCHEMA:
            cur.execute("SELECT identity_id FROM messaging_identities WHERE identity_id=%s FOR UPDATE",(identity_id,))
        lock="" if db.GRAPH_TASK_SCHEMA else " FOR UPDATE"
        lookup = (
            graph_archive.IDENTITY_LOOKUP if db.GRAPH_TASK_SCHEMA
            else "SELECT i.* FROM messaging_identities i"
        )
        cur.execute(f"{lookup} WHERE i.identity_id=%s{lock}", (identity_id,))
        old = cur.fetchone()
        if not old:
            raise LookupError('not_found')
        if require_unchanged and old['contact_id'] != expected_contact_id:
            raise ValueError('link_changed')
        if contact_id:
            cur.execute('SELECT contact_id FROM contacts WHERE contact_id=%s', (contact_id,))
            if not cur.fetchone():
                raise LookupError('contact_not_found')
        cur.execute(f"""WITH addresses AS (
            SELECT %s::text AS external_id
            UNION SELECT phone FROM messaging_identity_mappings
                WHERE account_id=%s AND lid=%s AND NOT conflicted
            UNION SELECT lid FROM messaging_identity_mappings
                WHERE account_id=%s AND phone=%s AND NOT conflicted
        )
        SELECT linked.identity_id,linked.contact_id FROM addresses
        CROSS JOIN LATERAL (
            {lookup} WHERE i.account_id=%s AND i.external_id=addresses.external_id{lock} OFFSET 0
        ) linked ORDER BY linked.identity_id""",
                    (old['external_id'], account['account_id'], old['external_id'],
                     account['account_id'], old['external_id'], account['account_id']))
        for row in cur.fetchall():
            if row['identity_id'] != identity_id and row['contact_id'] != old['contact_id']:
                continue  # Conflicting assignments remain independent and reviewable.
            if db.GRAPH_TASK_SCHEMA:
                cur.execute("SELECT graph_link_identity(%s,%s,'manual')",(row["identity_id"],contact_id))
                continue
            cur.execute('UPDATE messaging_identities SET contact_id=%s,link_origin=%s WHERE identity_id=%s',
                        (contact_id, 'manual' if contact_id else None, row['identity_id']))
            cur.execute('INSERT INTO messaging_identity_links(identity_id,old_contact_id,new_contact_id) VALUES (%s,%s,%s)',
                        (row['identity_id'], row['contact_id'], contact_id))
        conn.commit()


def retry_pending(owner: str, provider: Provider = Provider.WHATSAPP):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_inbox i SET attempts = 0, next_attempt_at = NOW()
            FROM messaging_accounts a WHERE i.account_id = a.account_id
            AND a.user_email = %s AND a.provider = %s AND i.processed_at IS NULL""",
            (owner, provider.value),
        )
        conn.commit()


def conversations(
    owner: str, provider: Provider = Provider.WHATSAPP, *, include_message_counts: bool = True
) -> list[dict]:
    totals = (
        ", (SELECT count(*) FROM @messages m WHERE m.conversation_id = c.conversation_id) AS message_count"
        if include_message_counts and not db.GRAPH_TASK_SCHEMA else ""
    )
    workspace = (
        ", (SELECT workspace_name FROM slack_connections WHERE account_id=a.account_id) AS workspace_name"
        if provider == Provider.SLACK else ""
    )
    with db.bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            messenger_reads.query(cur,owner,f"""SELECT c.*, COALESCE(c.context, a.context) AS effective_context{totals}{workspace}
            FROM messaging_conversations c JOIN messaging_accounts a USING(account_id)
            WHERE a.user_email = %s AND a.provider = %s ORDER BY c.title, c.external_id LIMIT 500"""),
            (owner, provider.value),
        )
        rows = cur.fetchall()
        if db.GRAPH_TASK_SCHEMA and include_message_counts and rows:
            totals = messenger_reads.message_counts(cur, owner, provider.value, [r["conversation_id"] for r in rows])
            for row in rows:
                row["message_count"] = totals.get(row["conversation_id"], 0)
        return rows


def search(
    owner: str,
    query: str = "",
    *,
    conversation_id: str | None = None,
    contact_ids: list[str] | None = None,
    limit: int = 30,
    time_start: str | None = None,
    time_end: str | None = None,
    before_id: str | None = None,
    provider: Provider | None = None,
    preview_only: bool = False,
) -> list[dict]:
    with db.bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        deadline = monotonic() + 10
        if db.GRAPH_TASK_SCHEMA:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        before_id = messenger_reads.canonical_id(cur,before_id)
        message_source = "messaging_current_messages" if db.GRAPH_TASK_SCHEMA else "messaging_messages"
        sender_filter = "AND NOT m.provisional_sender" if db.GRAPH_TASK_SCHEMA else ""
        sender_columns = (
            "m.sender_identity_id AS _sender_identity" if db.GRAPH_TASK_SCHEMA
            else "i.display_name AS sender_name,i.external_id AS sender_external_id,i.contact_id"
        )
        sender_join = (
            "JOIN messaging_identities i ON i.identity_id=m.sender_identity_id"
            if not db.GRAPH_TASK_SCHEMA else ""
        )
        contact_filter = """AND (i.contact_id = ANY(%s)
                OR (c.kind = 'direct' AND EXISTS (
                    SELECT 1 FROM messaging_identities peer
                    WHERE peer.account_id=m.account_id AND peer.external_id=c.external_id
                      AND peer.contact_id=ANY(%s))))""" if contact_ids else ""
        contact_params = (contact_ids, contact_ids) if contact_ids else ()
        if db.GRAPH_TASK_SCHEMA and contact_ids:
            senders, chats = messenger_reads.contact_scope(cur, owner, contact_ids)
            if not senders and not chats:
                return []
            contact_filter = "AND (m.sender_identity_id=ANY(%s) OR m.conversation_id=ANY(%s))"
            contact_params = (senders, chats)
        media_text = "COALESCE((SELECT messaging_media_text(raw) FROM messaging_messages raw WHERE raw.message_id=m.message_id),'')"
        full_body = f"(m.body || {media_text})"
        content_columns = f"left({full_body},1200) AS snippet,m.reply_id" if preview_only else f"{full_body} AS body,m.attachments,m.reply_id"
        workspace = (
            ", (SELECT workspace_name FROM slack_connections WHERE account_id=a.account_id) AS workspace_name"
            if provider == Provider.SLACK else ""
        )
        candidates = f"""SELECT m.message_id, m.conversation_id, m.sent_at,
            {content_columns}, m.deleted, m.outgoing, m.external_id,
            c.source_username, c.source_phone,
            {sender_columns},
            c.title AS conversation_title, c.external_id AS conversation_external_id, a.provider{workspace},
            COALESCE(c.context, a.context) AS context,
            CASE WHEN %s = '' THEN 0 ELSE
                ts_rank(m.body_tsv, websearch_to_tsquery('simple', %s)) END AS score
            FROM {message_source} m JOIN messaging_accounts a USING(account_id)
            {sender_join}
            JOIN messaging_conversations c ON c.conversation_id = m.conversation_id
            WHERE a.user_email = %s AND (%s::text IS NULL OR a.provider = %s)
              {sender_filter}
              AND (%s = '' OR m.body_tsv @@ websearch_to_tsquery('simple', %s) OR EXISTS (
                SELECT 1 FROM messaging_media_jobs media JOIN messaging_messages raw ON raw.message_id=media.message_id
                WHERE media.message_id=m.message_id AND media.status='complete' AND NOT raw.deleted
                  AND media.source_fingerprint=messaging_media_fingerprint(raw)
                  AND media.result_tsv @@ websearch_to_tsquery('simple', %s)))
              AND (%s::text IS NULL OR m.conversation_id = %s)
              {contact_filter}
              AND (%s::timestamptz IS NULL OR m.sent_at >= %s::timestamptz)
              AND (%s::timestamptz IS NULL OR m.sent_at <= %s::timestamptz)
              AND (%s::text IS NULL OR (m.sent_at, m.message_id) <
                (SELECT t.sent_at, t.message_id FROM @messages t
                 WHERE t.message_id = %s AND t.account_id = m.account_id
                   AND t.conversation_id = m.conversation_id))
            ORDER BY score DESC, m.sent_at DESC, m.message_id DESC"""
        args = (
            query, query, owner,
            provider.value if provider else None, provider.value if provider else None,
            query, query, query, conversation_id, conversation_id,
            *contact_params,
            time_start, time_start, time_end, time_end, before_id, before_id,
        )
        limit = max(1, min(limit, 100))
        if db.GRAPH_TASK_SCHEMA:
            # Bound the amount of graph authorization per query without letting
            # hidden candidates shorten the page of visible results.
            statement = messenger_reads.query(cur, owner, f"""WITH candidates_batch AS MATERIALIZED (
                {candidates} LIMIT %s OFFSET %s
            )
            SELECT page.*,batch.scanned FROM (SELECT count(*) AS scanned FROM candidates_batch) batch
            LEFT JOIN LATERAL (
                SELECT m.*,i.display_name AS sender_name,i.external_id AS sender_external_id,i.contact_id
                FROM candidates_batch m
                CROSS JOIN LATERAL (
                    SELECT 1 FROM graph_node_origins o
                    WHERE o.relation='messaging_messages' AND o.row_key=jsonb_build_array(m.message_id)
                      AND graph_can_read_nodes(ARRAY[o.node_id]) OFFSET 0
                ) readable
                CROSS JOIN LATERAL (
                    {graph_archive.IDENTITY_LOOKUP}
                    WHERE i.identity_id=m._sender_identity OFFSET 0
                ) i
                ORDER BY m.score DESC, m.sent_at DESC, m.message_id DESC LIMIT %s
            ) page ON true
            ORDER BY page.score DESC,page.sent_at DESC,page.message_id DESC""")
            rows = []
            offset = 0
            batch_size = 128
            while len(rows) < limit:
                timeout_ms = int((deadline - monotonic()) * 1000)
                if timeout_ms <= 0:
                    raise QueryCanceled("Message search timed out")
                cur.execute("SELECT set_config('statement_timeout',%s,true)", (str(timeout_ms),))
                cur.execute(statement, (*args, batch_size, offset, limit - len(rows)))
                batch = cur.fetchall()
                scanned = batch[0]["scanned"]
                for row in batch:
                    if row["message_id"] is not None:
                        row.pop("_sender_identity")
                        row.pop("scanned")
                        rows.append(row)
                if scanned < batch_size:
                    break
                offset += batch_size
        else:
            cur.execute(messenger_reads.query(cur, owner, candidates + " LIMIT %s"), (*args, limit))
            rows = cur.fetchall()
        from messaging_links import enrich

        return [enrich(row) for row in rows]


def message_link(owner: str, message_id: str):
    from messaging_links import enrich

    with get_conn() as conn, conn.cursor() as cur:
        message_id = messenger_reads.canonical_id(cur,message_id)
        cur.execute(
            messenger_reads.query(cur,owner,"""SELECT a.provider, c.external_id AS conversation_external_id,
            c.source_username,c.source_phone,m.external_id,m.deleted,m.reply_id
            FROM @messages m JOIN messaging_accounts a USING(account_id)
            JOIN messaging_conversations c ON c.conversation_id=m.conversation_id
            WHERE a.user_email=%s AND m.message_id=%s"""), (owner,message_id),
        )
        row = cur.fetchone()
        return enrich(row)["source_link"] if row else None


def message_context(owner: str, message_id: str, provider: Provider | None = None) -> dict:
    with get_conn() as conn, conn.cursor() as cur:
        message_id = messenger_reads.canonical_id(cur,message_id)
        cur.execute(
            messenger_reads.query(cur,owner,"""SELECT m.conversation_id, a.provider, c.external_id AS conversation_external_id,
            c.source_username, c.source_phone FROM @messages m
            JOIN messaging_accounts a USING(account_id)
            JOIN messaging_conversations c ON c.conversation_id=m.conversation_id
            WHERE a.user_email = %s AND m.message_id = %s AND (%s::text IS NULL OR a.provider = %s)"""),
            (
                owner,
                message_id,
                provider.value if provider else None,
                provider.value if provider else None,
            ),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("not_found")
        # Bounded neighbors centered on the matched message, not newest messages.
        cur.execute(
            messenger_reads.query(cur,owner,"""WITH target AS (SELECT sent_at, message_id FROM @messages
                WHERE message_id = %s), neighbors AS (
                (SELECT m.* FROM @messages m, target t
                 WHERE m.conversation_id = %s AND (m.sent_at, m.message_id) <= (t.sent_at, t.message_id)
                 ORDER BY m.sent_at DESC, m.message_id DESC LIMIT 6)
                UNION ALL
                (SELECT m.* FROM @messages m, target t
                 WHERE m.conversation_id = %s AND (m.sent_at, m.message_id) > (t.sent_at, t.message_id)
                 ORDER BY m.sent_at, m.message_id LIMIT 5))
            SELECT n.message_id, n.external_id, n.sent_at, n.body || COALESCE((
                SELECT messaging_media_text(raw) FROM messaging_messages raw WHERE raw.message_id=n.message_id),'') AS body,
                n.deleted, n.attachments, n.reply_id,
                n.outgoing, i.display_name AS sender_name, i.external_id AS sender_external_id
            FROM neighbors n JOIN messaging_identities i ON i.identity_id = n.sender_identity_id
            ORDER BY n.sent_at, n.message_id"""),
            (message_id, row["conversation_id"], row["conversation_id"]),
        )
        from messaging_links import enrich

        messages = [enrich({**row, **dict(message)}) for message in cur.fetchall()]
        return {
            "message_id": message_id,
            "provider": row["provider"],
            "conversation_id": row["conversation_id"],
            "messages": messages,
            "source_link": next((m["source_link"] for m in messages if m["message_id"] == message_id), None),
        }


def counts(owner: str, provider: Provider = Provider.WHATSAPP) -> dict:
    message_count = (
        "0" if db.GRAPH_TASK_SCHEMA else "coalesce(sum((SELECT count(*) FROM @messages m WHERE m.account_id = a.account_id)),0)::bigint"
    )
    with db.bounded_graph_reads(), get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            messenger_reads.query(cur,owner,f"""SELECT
            {message_count} AS messages,
            coalesce(sum((SELECT count(*) FROM messaging_inbox i WHERE i.account_id = a.account_id AND processed_at IS NULL)),0)::bigint AS pending,
            coalesce(sum((SELECT count(*) FROM messaging_inbox i WHERE i.account_id = a.account_id AND processed_at IS NULL AND attempts >= 5)),0)::bigint AS failed
            FROM messaging_accounts a WHERE a.user_email = %s AND a.provider = %s"""),
            (owner, provider.value),
        )
        row = cur.fetchone()
        if row is None:
            return {"messages": 0, "pending": 0, "failed": 0}
        if db.GRAPH_TASK_SCHEMA:
            row["messages"] = sum(messenger_reads.message_counts(cur, owner, provider.value).values())
        return row
