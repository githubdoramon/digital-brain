from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from db import get_conn
from graph_cutover.deployment import install_decisions, is_identity_section, release_sections
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "db_migrations"
_MIGRATION_FILENAME_RE = re.compile(r"^(\d+)_([a-z0-9_]+)\.sql$")
_ADVISORY_LOCK_KEY = 732141910
_WORKSPACE_CHECKSUM = "7c8691a97c944e3ca268704afb646cafe45ecbf4109b4d7d7badbef274e8dcb4"


@dataclass(frozen=True)
class MigrationFile:
    version: str
    filename: str
    path: Path
    checksum: str


def apply_graph_release(
    cur, migration: MigrationFile, *, content: bytes | None = None, decisions=None, open_after=False
) -> None:
    # Plain psycopg cursors and the normal dict-row runner share this path.
    # Legacy locks precede the conversion reads. Read committed includes any
    # writer that finished before fencing and avoids a stale catalog snapshot.
    cur.execute("SET LOCAL statement_timeout = 0")
    if content is None:
        content = migration.path.read_bytes()
    if hashlib.sha256(content).hexdigest() != migration.checksum:
        raise RuntimeError("Graph release changed since migration discovery")
    for number, section in enumerate(release_sections(content), 1):
        started = monotonic()
        try:
            cur.execute(section)
            if decisions is not None and is_identity_section(section):
                install_decisions(cur, decisions)
        except Exception as exc:
            exc.graph_release_section = number
            raise
        finally:
            logger.info("[graph_cutover] section=%d seconds=%.2f", number, monotonic() - started)
    if open_after:
        cur.execute("""UPDATE brain_graph.graph_release_state
           SET admission='open',opened_at=clock_timestamp()
           WHERE singleton AND contract='brain-graph-v1' AND admission='fenced'""")
        if cur.rowcount != 1:
            raise RuntimeError("Cannot admit graph writers after conversion")
    cur.execute("SET LOCAL search_path=brain,pg_catalog")
    _record_applied_migration(cur, migration)


def run_pending_migrations(
    *, through: str | None = None, offline_graph: bool = False, graph_startup=None, account_binding=None, file_owners=()
) -> list[str]:
    if (
        graph_startup is None
        and account_binding is None
        and not offline_graph
        and not _env_flag("DB_AUTO_MIGRATE", default=True)
    ):
        logger.info("[db_migrations] Auto-migrate disabled via DB_AUTO_MIGRATE")
        return []

    migration_files = _load_migration_files(_MIGRATIONS_DIR)
    if through is not None:
        migration_files = [m for m in migration_files if int(m.version) <= int(through)]
    if not migration_files:
        logger.info("[db_migrations] No migration files found")
        return []

    applied_now: list[str] = []

    with get_conn() as conn, conn.cursor() as cur:
        _ensure_migration_table(cur)
        conn.commit()

        cur.execute("SELECT pg_advisory_lock(%s)", (_ADVISORY_LOCK_KEY,))
        try:
            cur.execute("SELECT version, filename, checksum FROM schema_migrations")
            applied_rows = cur.fetchall()
            applied = {
                str(row.get("version") or ""): (
                    str(row.get("filename") or ""),
                    str(row.get("checksum") or ""),
                )
                for row in applied_rows
            }

            # A development branch applied this migration as 0099 before it
            # collided with main's work-review migration. Move only that exact
            # recorded migration, leaving unknown histories to checksum checks.
            if applied.get("0099") == ("0099_thread_workspace.sql", _WORKSPACE_CHECKSUM):
                target = next((item for item in migration_files if item.version == "0101"), None)
                if (
                    not target
                    or target.filename != "0101_thread_workspace.sql"
                    or target.checksum != _WORKSPACE_CHECKSUM
                    or "0101" in applied
                ):
                    raise RuntimeError("Cannot reconcile the 0099 thread workspace migration")
                cur.execute(
                    "UPDATE schema_migrations SET version = %s, filename = %s WHERE version = %s",
                    ("0101", target.filename, "0099"),
                )
                conn.commit()
                applied["0101"] = (target.filename, _WORKSPACE_CHECKSUM)
                del applied["0099"]

            for migration in migration_files:
                applied_filename, existing_checksum = applied.get(migration.version, ("", ""))
                if existing_checksum:
                    if existing_checksum != migration.checksum:
                        raise RuntimeError(
                            "Applied migration checksum mismatch for "
                            f"{migration.filename} (version={migration.version}; "
                            f"database_filename={applied_filename or 'unknown'})"
                        )
                    continue

                if migration.version == "0102":
                    if graph_startup is None:
                        raise RuntimeError("Graph conversion requires the offline release command")
                    conn.commit()
                    cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    decisions = graph_startup(conn, migration)
                    apply_graph_release(
                        cur, migration, decisions=decisions, open_after=not offline_graph
                    )
                    conn.commit()
                    applied_now.append(migration.filename)
                    continue

                sql_text = migration.path.read_text(encoding="utf-8").strip()
                if not sql_text:
                    logger.info("[db_migrations] Skipping empty migration %s", migration.filename)
                    _record_applied_migration(cur, migration)
                    conn.commit()
                    applied_now.append(migration.filename)
                    continue

                logger.info("[db_migrations] Applying migration %s", migration.filename)
                if migration.version == "0114":
                    _bind_legacy_record_owner(cur)
                if migration.version == "0117" and account_binding is None:
                    raise RuntimeError("Account identity conversion requires the offline account_cutover command")
                cur.execute(sql_text)
                if migration.version == "0117":
                    from personal_accounts import bind_legacy
                    for owner in sorted(set(file_owners)):
                        cur.execute("""INSERT INTO brain.personal_accounts(storage_namespace) VALUES(%s)
                            ON CONFLICT(storage_namespace) DO NOTHING""", (owner,))
                    bind_legacy(cur, *account_binding)
                _record_applied_migration(cur, migration)
                conn.commit()
                applied_now.append(migration.filename)
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))

    if applied_now:
        logger.info("[db_migrations] Applied %d migration(s)", len(applied_now))
    else:
        logger.info("[db_migrations] No pending migrations")
    return applied_now


def _bind_legacy_record_owner(cur) -> None:
    if _env_flag("DEV_BYPASS_AUTH", default=False):
        configured = {os.getenv("DEV_USER_EMAIL", "").strip()} - {""}
    else:
        configured = {item.strip() for item in os.getenv("ALLOWED_USERS", "").split(",") if item.strip()}
    if len(configured) == 1:
        owner = next(iter(configured))
    else:
        try:
            profile = json.loads(os.getenv("CURRENT_USER_INFO", "{}"))
        except ValueError:
            profile = None
        email = profile.get("email") if isinstance(profile, dict) else None
        owner = email.strip() if isinstance(email, str) else ""
        if owner not in configured:
            raise RuntimeError("CURRENT_USER_INFO.email must identify the allowed account that owns existing personal records")
    cur.execute("SELECT set_config('brain.legacy_record_owner',%s,true)", (owner,))


def _load_migration_files(directory: Path) -> list[MigrationFile]:
    if not directory.exists() or not directory.is_dir():
        return []

    migrations: list[MigrationFile] = []
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_FILENAME_RE.match(path.name)
        if not match:
            logger.warning("[db_migrations] Ignoring invalid migration filename %s", path.name)
            continue
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        migrations.append(
            MigrationFile(
                version=match.group(1),
                filename=path.name,
                path=path,
                checksum=checksum,
            )
        )

    migrations.sort(key=lambda item: (int(item.version), item.filename))
    versions: dict[str, list[str]] = {}
    for migration in migrations:
        versions.setdefault(migration.version, []).append(migration.filename)
    duplicates = {
        version: filenames for version, filenames in versions.items() if len(filenames) > 1
    }
    if duplicates:
        details = "; ".join(
            f"{version}: {', '.join(filenames)}"
            for version, filenames in sorted(duplicates.items(), key=lambda item: int(item[0]))
        )
        raise RuntimeError(f"Duplicate migration version(s): {details}")
    return migrations


def _ensure_migration_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


def _record_applied_migration(cur, migration: MigrationFile) -> None:
    cur.execute(
        """
        INSERT INTO schema_migrations (version, filename, checksum)
        VALUES (%s, %s, %s)
        """,
        (migration.version, migration.filename, migration.checksum),
    )


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default
