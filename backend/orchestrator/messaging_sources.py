"""Provider-neutral, owner-scoped discovery and selection of messaging sources.

Provider adapters are responsible for verifying their external account identity
before using these functions. Incomplete discovery may add or refresh sources,
but it is never evidence that an unobserved source was removed.
"""

from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb

from db import get_conn


def replace_discovery(owner: str, account_id: str, sources: list[dict], *, complete: bool = True,
                      generation: int | None = None,
                      discovery_started_at: datetime | None = None) -> None:
    """Publish discovery without changing saved selections."""
    keys = [source["source_key"] for source in sources]
    if len(keys) != len(set(keys)) or any(not key or len(key) > 1024 for key in keys):
        raise ValueError("invalid_source_keys")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT account_id, provider, enabled, generation FROM messaging_accounts WHERE account_id=%s AND user_email=%s FOR UPDATE",
            (account_id, owner),
        )
        account = cur.fetchone()
        if not account:
            raise LookupError("account_not_found")
        if generation is not None and (not account["enabled"] or account["generation"] != generation):
            raise LookupError("connection_changed")
        if account["provider"] == "teams" and generation is not None:
            from messaging_normalization import stable_id

            cur.execute("SELECT tenant_id, microsoft_user_id, connected_email FROM teams_connections WHERE account_id=%s", (account_id,))
            connection = cur.fetchone()
            if not connection:
                raise LookupError("connection_changed")
            for source in sources:
                for person in source.get("people", []):
                    user_id = person["user_id"]
                    tenant = person.get("tenant_id") or connection["tenant_id"]
                    if user_id == connection["microsoft_user_id"] and tenant == connection["tenant_id"]:
                        from teams_identity import retain_self

                        retain_self(cur, account_id, tenant, user_id, connection["connected_email"], person["display_name"])
                        continue
                    external_id = stable_id(tenant, user_id) + "@teams.user"
                    cur.execute("""INSERT INTO messaging_identities(identity_id, account_id, external_id, display_name)
                        VALUES (%s, %s, %s, %s) ON CONFLICT (account_id, external_id) DO UPDATE
                        SET display_name=COALESCE(NULLIF(messaging_identities.display_name, ''), EXCLUDED.display_name)""",
                        (stable_id(account_id, external_id), account_id, external_id, person["display_name"]))
        if complete:
            cur.execute("""UPDATE messaging_sources SET available=FALSE,
                selection_version=selection_version + CASE WHEN %s AND available THEN 1 ELSE 0 END
                WHERE account_id=%s AND (%s::timestamptz IS NULL OR last_discovered_at < %s)""",
                        (account["provider"] == "slack", account_id, discovery_started_at, discovery_started_at))
        for source in sources:
            # Version zero denotes an untouched default. Explicit user choices
            # always win, including when a previously enabled chat is turned off.
            default_selected = (account["provider"] == "teams" and source["kind"] == "chat"
                                and source.get("source_metadata", {}).get("chat_type") in {"oneOnOne", "group"})
            cur.execute(
                """INSERT INTO messaging_sources
                (account_id, source_key, kind, title, parent_key, parent_title, archive_chat, source_metadata,
                 selected, selected_since, selection_version)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN NOW() ELSE NULL END,
                        CASE WHEN %s THEN 1 ELSE 0 END)
                ON CONFLICT (account_id, source_key) DO UPDATE SET
                    kind=EXCLUDED.kind,
                    title=CASE WHEN EXCLUDED.source_metadata->>'peer'=EXCLUDED.title
                               THEN COALESCE(NULLIF(messaging_sources.title,''),EXCLUDED.title)
                               ELSE EXCLUDED.title END,
                    parent_key=EXCLUDED.parent_key, parent_title=EXCLUDED.parent_title,
                    archive_chat=EXCLUDED.archive_chat, source_metadata=EXCLUDED.source_metadata,
                    selected=CASE WHEN EXCLUDED.selected AND messaging_sources.selection_version=0
                                  THEN TRUE ELSE messaging_sources.selected END,
                    selected_since=CASE WHEN EXCLUDED.selected AND messaging_sources.selection_version=0
                                        THEN NOW() ELSE messaging_sources.selected_since END,
                    selection_version=CASE WHEN EXCLUDED.selected AND messaging_sources.selection_version=0
                                           THEN 1 ELSE messaging_sources.selection_version END,
                    available=TRUE, last_discovered_at=NOW()""",
                (account_id, source["source_key"], source["kind"], source.get("title", ""),
                 source.get("parent_key"), source.get("parent_title"), source.get("archive_chat"),
                 Jsonb(source.get("source_metadata", {})), default_selected, default_selected, default_selected),
            )
        conn.commit()


def list_sources(owner: str, account_id: str) -> list[dict]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT s.* FROM messaging_sources s JOIN messaging_accounts a USING (account_id)
            WHERE a.user_email=%s AND a.account_id=%s
            ORDER BY s.parent_title NULLS FIRST, s.title, s.source_key""",
            (owner, account_id),
        )
        return cur.fetchall()


def set_selected(owner: str, account_id: str, source_key: str, selected: bool, *,
                 generation: int | None = None) -> int:
    """Change one selection and return its version for guarding in-flight work."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT account_id FROM messaging_accounts WHERE account_id=%s AND user_email=%s
            AND (%s::bigint IS NULL OR (enabled AND generation=%s)) FOR UPDATE""",
                    (account_id, owner, generation, generation))
        if not cur.fetchone():
            raise LookupError("account_not_found")
        cur.execute(
            """UPDATE messaging_sources s SET selected=%s,
              selected_since=CASE WHEN %s AND NOT s.selected THEN NOW() ELSE s.selected_since END,
              scan_next_url=CASE WHEN s.selected IS DISTINCT FROM %s THEN NULL ELSE s.scan_next_url END,
              selection_version=s.selection_version + CASE WHEN s.selected IS DISTINCT FROM %s THEN 1 ELSE 0 END
            FROM messaging_accounts a WHERE a.account_id=s.account_id
              AND a.user_email=%s AND s.account_id=%s AND s.source_key=%s
              AND (s.available OR NOT %s)
            RETURNING s.selection_version""",
            (selected, selected, selected, selected, owner, account_id, source_key, selected),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("source_not_found_or_unavailable")
        conn.commit()
        return row["selection_version"]
