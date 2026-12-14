"""Resumable Slack history, thread reconciliation, and event delivery."""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from time import monotonic

from psycopg.types.json import Jsonb

import messaging_archive as archive
import messaging_sources
import slack_api as api
import slack_connection
from db import get_conn
from messaging_history import history_cutoff
from slack_config import SlackConfig, config

PAGE_SIZE = 50
OLDER_ROOT_PAGES = 20
AUTH_ERRORS = {
    "invalid_auth",
    "account_inactive",
    "token_revoked",
    "token_expired",
    "missing_scope",
    "team_access_not_granted",
}
SOURCE_ERRORS = {"channel_not_found", "not_in_channel"}
LOGGER = logging.getLogger(__name__)
_STOP = threading.Event()
_THREAD = None
_PROFILE_CACHE = OrderedDict()
_SOURCE_ACCESS = OrderedDict()


class Client:
    def __init__(self, account: dict, token: str):
        self.account = account
        self.token = token
        self.profile_blocked = False

    def call(self, method: str, **params) -> dict:
        team = self.account["workspace_id"]
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO slack_api_cooldowns VALUES (%s,%s,now()+interval '2 seconds')
                ON CONFLICT(workspace_id,method) DO UPDATE SET retry_at=excluded.retry_at
                WHERE slack_api_cooldowns.retry_at <= now() RETURNING retry_at""",
                (team, method),
            )
            if not cur.fetchone():
                cur.execute(
                    """SELECT greatest(1,ceil(extract(epoch FROM retry_at-now())))::integer AS delay
                    FROM slack_api_cooldowns WHERE workspace_id=%s AND method=%s""",
                    (team, method),
                )
                raise api.SlackError("rate_limited", cur.fetchone()["delay"])
            conn.commit()
        try:
            return api.request(
                method,
                token=self.token,
                params={key: value for key, value in params.items() if value != ""},
            )
        except api.SlackError as exc:
            if exc.retry_after:
                with get_conn() as conn, conn.cursor() as cur:
                    cur.execute(
                        """UPDATE slack_api_cooldowns SET retry_at=GREATEST(retry_at,now()+%s*interval '1 second')
                        WHERE workspace_id=%s AND method=%s""",
                        (exc.retry_after, team, method),
                    )
                    conn.commit()
            raise

    def label(self, user: str) -> str:
        if not user:
            return ""
        key = (self.account["account_id"], self.account["generation"], user)
        cached = _PROFILE_CACHE.get(key)
        if cached and cached[0] > monotonic():
            _PROFILE_CACHE.move_to_end(key)
            return cached[1]
        if self.profile_blocked:
            return ""
        try:
            result = self.call("users.info", user=user).get("user") or {}
        except api.SlackError as exc:
            self.profile_blocked = bool(exc.retry_after)
            return ""
        profile = result.get("profile") or {}
        value = str(
            profile.get("display_name") or result.get("real_name") or result.get("name") or ""
        )
        _PROFILE_CACHE[key] = (monotonic() + 86400, value)
        if len(_PROFILE_CACHE) > 4000:
            _PROFILE_CACHE.popitem(last=False)
        return value

    def check_source(self, job: dict) -> None:
        channel_id = job["source_metadata"]["channel_id"]
        key = (job["account_id"], job["generation"], job["selection_version"], channel_id)
        if _SOURCE_ACCESS.get(key, 0) > monotonic():
            _SOURCE_ACCESS.move_to_end(key)
            return
        channel = self.call("conversations.info", channel=channel_id).get("channel") or {}
        if api.identifier(channel.get("id")) != channel_id or channel.get("is_archived"):
            raise api.SlackError("channel_not_found")
        if not api.source(self.account["workspace_id"], channel, lambda _: ""):
            raise api.SlackError("not_in_channel")
        _SOURCE_ACCESS[key] = monotonic() + 120
        if len(_SOURCE_ACCESS) > 4000:
            _SOURCE_ACCESS.popitem(last=False)


def _now():
    return datetime.now(timezone.utc)


def _connection_update(account: dict, assignments: str, values=()):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""UPDATE slack_connections c SET {assignments} FROM messaging_accounts a
            WHERE c.account_id=a.account_id AND a.account_id=%s AND a.enabled AND a.generation=%s""",
            (*values, account["account_id"], account["generation"]),
        )
        conn.commit()


def discover(client: Client, now: datetime) -> None:
    account = client.account
    if account["discovery_due_at"] > now:
        return
    cursor = account["discovery_cursor"]
    started = account["discovery_started_at"] or now
    try:
        page = client.call(
            "conversations.list",
            types=api.CONVERSATION_TYPES,
            limit=200,
            exclude_archived="true",
            cursor=cursor,
        )
    except api.SlackError as exc:
        if exc.code in AUTH_ERRORS:
            raise
        if exc.code == "invalid_cursor":
            _connection_update(
                account,
                "discovery_cursor='',discovery_started_at=NULL,discovery_complete=FALSE,discovery_due_at=NOW()",
            )
        else:
            _connection_update(
                account,
                "discovery_due_at=NOW()+%s*interval '1 second',last_error=%s",
                (exc.retry_after or 300, exc.code),
            )
        return
    channels = page.get("channels")
    if not isinstance(channels, list):
        raise api.SlackError("invalid_response")
    next_cursor = api.page_cursor(page)
    if next_cursor and next_cursor == cursor:
        raise api.SlackError("invalid_response")
    sources = []
    for channel in channels:
        item = api.source(account["workspace_id"], channel, client.label)
        if item:
            sources.append(item)
    messaging_sources.replace_discovery(
        account["user_email"],
        account["account_id"],
        sources,
        complete=not next_cursor,
        generation=account["generation"],
        discovery_started_at=started,
    )
    _connection_update(
        account,
        """discovery_cursor=%s,discovery_started_at=%s,
        discovery_complete=(discovery_complete OR %s),discovery_due_at=NOW()+%s*interval '1 second',
        last_error=CASE WHEN last_error IN ('rate_limited','slack_unavailable','invalid_response') THEN NULL ELSE last_error END""",
        (
            next_cursor,
            started if next_cursor else None,
            not next_cursor,
            0 if next_cursor else 1800,
        ),
    )


def _refresh_dm_labels(client: Client) -> None:
    if client.profile_blocked:
        return
    account = client.account
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT source_key,archive_chat,title,source_metadata->>'peer' AS peer
            FROM messaging_sources WHERE account_id=%s AND available AND title=source_metadata->>'peer'
            ORDER BY last_discovered_at,source_key LIMIT 20""",
            (account["account_id"],),
        )
        rows = cur.fetchall()
    for row in rows:
        label = client.label(row["peer"])[:250].replace("\x00", "")
        if not label or label == row["title"]:
            if client.profile_blocked:
                return
            continue
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM messaging_accounts WHERE account_id=%s
                AND generation=%s AND enabled FOR UPDATE""",
                (account["account_id"], account["generation"]),
            )
            if not cur.fetchone():
                return
            cur.execute(
                """UPDATE messaging_sources SET title=%s WHERE account_id=%s AND source_key=%s
                AND title=%s AND available RETURNING archive_chat""",
                (label, account["account_id"], row["source_key"], row["title"]),
            )
            if cur.fetchone():
                cur.execute(
                    """UPDATE messaging_conversations SET title=%s WHERE account_id=%s
                    AND external_id=%s AND title=%s""",
                    (label, account["account_id"], row["archive_chat"], row["title"]),
                )
            conn.commit()
        return


def _sync_state(account: dict) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """DELETE FROM slack_source_sync j USING messaging_sources s
            WHERE j.account_id=%s AND (j.account_id,j.source_key)=(s.account_id,s.source_key)
              AND (j.selection_version<>s.selection_version OR j.generation<>%s OR NOT s.selected)""",
            (account["account_id"], account["generation"]),
        )
        cur.execute(
            """INSERT INTO slack_source_sync(account_id,source_key,selection_version,generation)
            SELECT s.account_id,s.source_key,s.selection_version,a.generation FROM messaging_sources s
            JOIN messaging_accounts a USING(account_id)
            WHERE a.account_id=%s AND a.enabled AND a.generation=%s AND s.selected AND s.available
            ON CONFLICT DO NOTHING""",
            (account["account_id"], account["generation"]),
        )
        conn.commit()


def _next_job(account: dict, *, thread=False):
    with get_conn() as conn, conn.cursor() as cur:
        if thread:
            cur.execute(
                """SELECT t.*,j.generation,s.selection_version,s.selected_since,
                s.archive_chat,s.source_metadata,s.title
                FROM slack_thread_sync t JOIN slack_source_sync j USING(account_id,source_key)
                JOIN messaging_sources s USING(account_id,source_key)
                WHERE t.account_id=%s AND j.generation=%s AND j.selection_version=s.selection_version
                  AND s.selected AND s.available AND t.due_at<=NOW()
                ORDER BY t.due_at,t.parent_ts LIMIT 1""",
                (account["account_id"], account["generation"]),
            )
        else:
            cur.execute(
                """SELECT j.*,s.selected_since,s.archive_chat,s.source_metadata,s.title
                FROM slack_source_sync j JOIN messaging_sources s USING(account_id,source_key)
                WHERE j.account_id=%s AND j.generation=%s AND j.selection_version=s.selection_version
                  AND s.selected AND s.available AND j.due_at<=NOW()
                ORDER BY j.due_at,j.source_key LIMIT 1""",
                (account["account_id"], account["generation"]),
            )
        return cur.fetchone()


def _stage(client: Client, job: dict, messages: list[dict], cutoff: datetime) -> None:
    account = client.account
    if not messages:
        return
    records = []
    for message in messages:
        ts = api.message_ts(message.get("ts"))
        if not ts or api.instant(ts) < cutoff:
            continue
        origin = "history" if api.instant(ts) < job["selected_since"] else "live"
        record = api.projection(
            account["workspace_id"],
            account["slack_user_id"],
            job,
            message,
            origin=origin,
            label=client.label,
            host=account["workspace_host"],
        )
        if record:
            records.append(record)
    if records:
        archive.stage_records(
            account["account_id"],
            account["generation"],
            records,
            selection_version=job["selection_version"],
        )


def _roots(messages: list[dict], cutoff: datetime, older: bool) -> set[str]:
    roots = set()
    for message in messages:
        ts = api.message_ts(message.get("ts"))
        thread = api.message_ts(message.get("thread_ts"))
        if not ts or (thread and thread != ts) or not message.get("reply_count"):
            continue
        latest = api.message_ts(message.get("latest_reply"))
        if not older or not latest or api.instant(latest) >= cutoff:
            roots.add(ts)
    return roots


def _page_messages(result: dict) -> list:
    messages = result.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise api.SlackError("invalid_response")
    return messages


def _guard(cur, job: dict) -> bool:
    cur.execute(
        """SELECT 1 FROM messaging_accounts WHERE account_id=%s
        AND generation=%s AND enabled FOR UPDATE""",
        (job["account_id"], job["generation"]),
    )
    if not cur.fetchone():
        return False
    cur.execute(
        """SELECT 1 FROM messaging_sources WHERE account_id=%s AND source_key=%s
        AND selection_version=%s AND selected AND available""",
        (job["account_id"], job["source_key"], job["selection_version"]),
    )
    return cur.fetchone() is not None


def scan_history(client: Client, job: dict, now: datetime) -> None:
    cutoff = history_cutoff(now)
    state = job["state"] or {
        "started": api.boundary(now),
        "phase": "recent" if job["backfill_complete"] else "history",
        "upper": api.boundary(now),
        "lower": api.boundary(max(cutoff, job["last_sync_at"] - timedelta(hours=2)))
        if job["last_sync_at"]
        else "",
        "pages": 0,
    }
    upper = state["upper"]
    older = state["phase"] == "older"
    oldest = "" if older else state["lower"] or api.boundary(cutoff)
    cursor = state.get("cursor", "")
    result = client.call(
        "conversations.history",
        channel=job["source_metadata"]["channel_id"],
        cursor=cursor,
        limit=PAGE_SIZE,
        oldest=oldest,
        latest=upper,
    )
    messages = _page_messages(result)
    next_cursor = api.page_cursor(result)
    if next_cursor and next_cursor == cursor:
        raise api.SlackError("invalid_cursor")
    has_more = bool(next_cursor or result.get("has_more"))
    roots = _roots(messages, cutoff, older)
    if not older:
        _stage(client, job, messages, cutoff)
    state["pages"] += 1
    if has_more and not next_cursor:
        last = api.message_ts(messages[-1].get("ts")) if messages else ""
        if not last or api.instant(last) >= api.instant(upper):
            raise api.SlackError("invalid_response")
        state["upper"] = last
    state["cursor"] = next_cursor
    partial = older and has_more and state["pages"] >= OLDER_ROOT_PAGES
    finished = not has_more or partial
    if finished and state["phase"] == "history":
        state = {
            "phase": "older",
            "started": state["started"],
            "upper": api.boundary(cutoff),
            "lower": "",
            "pages": 0,
        }
        finished = False
    with get_conn() as conn, conn.cursor() as cur:
        if not _guard(cur, job):
            return
        for parent_ts in sorted(roots):
            cur.execute(
                """INSERT INTO slack_thread_sync(account_id,source_key,parent_ts) VALUES (%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (job["account_id"], job["source_key"], parent_ts),
            )
        cur.execute(
            """UPDATE slack_source_sync SET state=%s,due_at=now()+%s*interval '1 second',
            last_sync_at=CASE WHEN %s THEN %s ELSE last_sync_at END,
            backfill_complete=(backfill_complete OR %s),older_threads_partial=(older_threads_partial OR %s)
            WHERE account_id=%s AND source_key=%s""",
            (
                Jsonb({} if finished else state),
                300 if finished else 0,
                finished,
                api.instant(state["started"]),
                finished,
                partial,
                job["account_id"],
                job["source_key"],
            ),
        )
        conn.commit()


def scan_thread(client: Client, job: dict, now: datetime) -> None:
    cutoff = history_cutoff(now)
    oldest = max(cutoff, job["latest_seen"] - timedelta(days=2)) if job["latest_seen"] else cutoff
    floor = job["after_ts"] or api.boundary(oldest)
    until = job["until_at"] or now
    result = client.call(
        "conversations.replies",
        channel=job["source_metadata"]["channel_id"],
        ts=job["parent_ts"],
        oldest=floor,
        latest=api.boundary(until),
        limit=PAGE_SIZE,
        cursor=job["cursor"],
    )
    messages = _page_messages(result)
    next_cursor = api.page_cursor(result)
    if next_cursor and next_cursor == job["cursor"]:
        raise api.SlackError("invalid_cursor")
    has_more = bool(next_cursor or result.get("has_more"))
    if has_more and not next_cursor:
        last = api.message_ts(messages[-1].get("ts")) if messages else ""
        if not last or api.instant(last) <= api.instant(floor):
            raise api.SlackError("invalid_response")
        floor = last
    _stage(client, job, messages, cutoff)
    with get_conn() as conn, conn.cursor() as cur:
        if not _guard(cur, job):
            return
        cur.execute(
            """UPDATE slack_thread_sync SET cursor=%s,after_ts=%s,until_at=%s,
            due_at=now()+%s*interval '1 second',latest_seen=CASE WHEN %s THEN %s ELSE latest_seen END
            WHERE account_id=%s AND source_key=%s AND parent_ts=%s""",
            (
                next_cursor,
                floor if has_more else "",
                until if has_more else None,
                0 if has_more else 21600,
                not has_more,
                until,
                job["account_id"],
                job["source_key"],
                job["parent_ts"],
            ),
        )
        conn.commit()


def _job_failure(job: dict, exc: api.SlackError, *, thread: bool):
    with get_conn() as conn, conn.cursor() as cur:
        if not _guard(cur, job):
            return
        if exc.code in SOURCE_ERRORS:
            cur.execute(
                """UPDATE messaging_sources SET available=FALSE,selection_version=selection_version+1
                WHERE account_id=%s AND source_key=%s""",
                (job["account_id"], job["source_key"]),
            )
        elif thread:
            cur.execute(
                """UPDATE slack_thread_sync SET due_at=NOW()+%s*interval '1 second',
                cursor=CASE WHEN %s THEN '' ELSE cursor END,
                latest_seen=CASE WHEN %s THEN COALESCE(latest_seen,NOW()) ELSE latest_seen END
                WHERE account_id=%s AND source_key=%s AND parent_ts=%s""",
                (
                    exc.retry_after or (21600 if exc.code == "thread_not_found" else 300),
                    exc.code == "invalid_cursor",
                    exc.code == "thread_not_found",
                    job["account_id"],
                    job["source_key"],
                    job["parent_ts"],
                ),
            )
            if exc.code == "thread_not_found":
                cur.execute(
                    """UPDATE slack_source_sync SET older_threads_partial=TRUE
                    WHERE account_id=%s AND source_key=%s""",
                    (job["account_id"], job["source_key"]),
                )
        else:
            cur.execute(
                """UPDATE slack_source_sync SET due_at=NOW()+%s*interval '1 second',
                state=CASE WHEN %s THEN state-'cursor' ELSE state END
                WHERE account_id=%s AND source_key=%s""",
                (
                    exc.retry_after or 300,
                    exc.code == "invalid_cursor",
                    job["account_id"],
                    job["source_key"],
                ),
            )
        conn.commit()


def _drain_events(settings: SlackConfig):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""DELETE FROM slack_event_inbox WHERE received_at < NOW()-interval '2 days'""")
        cur.execute(
            """SELECT e.account_id,e.event_id,e.generation,e.selection_version,e.record
            FROM slack_event_inbox e JOIN slack_connections c USING(account_id)
            JOIN messaging_accounts a USING(account_id)
            WHERE e.record IS NOT NULL AND a.user_email=ANY(%s)
              AND (c.workspace_id,c.app_id) IN (
                  SELECT * FROM unnest(%s::text[],%s::text[])
              )
            ORDER BY received_at LIMIT 100""",
            (
                slack_connection.allowed_owners(),
                list(settings.apps),
                [app.app_id for app in settings.apps.values()],
            ),
        )
        rows = cur.fetchall()
        conn.commit()
    for row in rows:
        try:
            archive.stage_records(
                row["account_id"],
                row["generation"],
                [row["record"]],
                selection_version=row["selection_version"],
            )
        except ValueError as exc:
            if str(exc) == "queue_full":
                continue
            LOGGER.warning("[slack] event_projection_failed")
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE slack_event_inbox SET record=NULL WHERE account_id=%s AND event_id=%s",
                (row["account_id"], row["event_id"]),
            )
            conn.commit()


def _attention(account: dict, code: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE messaging_accounts SET state='attention',generation=generation+1,error_code=%s
            WHERE account_id=%s AND generation=%s AND enabled""",
            (code, account["account_id"], account["generation"]),
        )
        if cur.rowcount and code != "missing_scope":
            cur.execute(
                "UPDATE slack_connections SET token_encrypted=NULL WHERE account_id=%s",
                (account["account_id"],),
            )
        conn.commit()


def run_once(settings: SlackConfig):
    _drain_events(settings)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT c.*,a.generation,a.user_email,NOW() AS db_now FROM slack_connections c
            JOIN messaging_accounts a USING(account_id) WHERE a.enabled AND a.state='connected'
              AND a.user_email=ANY(%s) ORDER BY c.discovery_due_at,a.account_id""",
            (slack_connection.allowed_owners(),),
        )
        accounts = cur.fetchall()
        conn.commit()
    for account in accounts:
        if _STOP.is_set():
            break
        app = settings.apps.get(account["workspace_id"])
        if app is None or account["app_id"] != app.app_id:
            continue
        try:
            client = Client(account, slack_connection.token(account, settings, app))
            discover(client, account["db_now"])
            _sync_state(account)
            for thread, scan in ((False, scan_history), (True, scan_thread)):
                job = _next_job(account, thread=thread)
                if job:
                    try:
                        client.check_source(job)
                        scan(client, job, _now())
                    except api.SlackError as exc:
                        if exc.code in AUTH_ERRORS:
                            raise
                        _job_failure(job, exc, thread=thread)
            _refresh_dm_labels(client)
        except LookupError:
            continue
        except api.SlackError as exc:
            if exc.code in AUTH_ERRORS:
                _attention(account, exc.code)
            else:
                _connection_update(account, "last_error=%s", (exc.code,))
        except Exception:
            LOGGER.warning("[slack] account_sync_failed")


def _loop(settings: SlackConfig):
    while not _STOP.is_set():
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(732141957) AS acquired")
                acquired = cur.fetchone()["acquired"]
                conn.commit()
                if acquired:
                    try:
                        run_once(settings)
                    finally:
                        cur.execute("SELECT pg_advisory_unlock(732141957)")
                        conn.commit()
        except Exception:
            LOGGER.warning("[slack] worker_failed")
        _STOP.wait(5)


def start_worker():
    global _THREAD
    try:
        settings = config()
    except ValueError:
        LOGGER.warning("[slack] configuration_invalid")
        return
    if settings is None or (_THREAD and _THREAD.is_alive()):
        return
    slack_connection.adopt_legacy_connections(settings)
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, args=(settings,), name="slack-sync", daemon=True)
    _THREAD.start()


def stop_worker():
    _STOP.set()
    if _THREAD:
        _THREAD.join(timeout=8)
