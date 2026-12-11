"""Private bounded media spool; filenames never contain provider identifiers."""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from db import get_conn
from messaging_media_jobs import lock_current
from messaging_media_processing import MAX_SOURCE_BYTES

MAX_SPOOL_BYTES = 1024 * 1024 * 1024
_ORPHAN_CURSOR = ""
_SEED_CURSOR = ""


def root() -> Path:
    path = Path(os.getenv("MESSAGING_MEDIA_STORAGE_DIR", "storage/messaging-media"))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("invalid_media_root")
    os.chmod(path, 0o700)
    return path


def media_path(job_id: int) -> Path:
    return root() / f"{int(job_id)}.media"


@contextmanager
def temporary_download(job: dict):
    token = str(job["lease_token"])
    if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise ValueError("invalid_lease")
    path = root() / f"{int(job['job_id'])}.{token}.part"
    lock_fd = os.open(root() / ".quota.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        # Reserve one maximum-size transfer across provider processes. Never
        # block their event loops waiting for the quota lock.
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        used = sum(p.stat().st_size for p in root().iterdir()
                   if not p.is_symlink() and p.is_file() and p.suffix in {".media", ".part"})
        if used > MAX_SPOOL_BYTES - MAX_SOURCE_BYTES:
            raise OSError("media_spool_full")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                yield stream, path
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            with suppress(FileNotFoundError):
                path.unlink()
    finally:
        os.close(lock_fd)


def save_download(job: dict, path: Path, detected_kind: str) -> bool:
    if detected_kind not in {"audio", "image"}:
        raise ValueError("invalid_media_kind")
    expected = root() / f"{int(job['job_id'])}.{job['lease_token']}.part"
    if path != expected or not path.is_file() or path.is_symlink():
        raise ValueError("invalid_spool_file")
    size = path.stat().st_size
    if not 0 < size <= MAX_SOURCE_BYTES:
        raise ValueError("invalid_spool_size")
    with get_conn() as conn, conn.cursor() as cur:
        if not lock_current(cur, job):
            return False
        os.replace(path, media_path(job["job_id"]))
        # Ensure the directory entry survives a crash before publishing the row.
        directory = os.open(root(), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        cur.execute("""UPDATE messaging_media_jobs SET status='downloaded',detected_kind=%s,
            downloaded_at=NOW(),lease_token=NULL,lease_until=NULL,error_code=NULL,attempts=0
            WHERE job_id=%s AND lease_token=%s""", (detected_kind, job["job_id"], job["lease_token"]))
        conn.commit()
        return cur.rowcount == 1


def read_download(job_id: int) -> bytes:
    fd = os.open(media_path(job_id), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        content = stream.read(MAX_SOURCE_BYTES + 1)
    if not 0 < len(content) <= MAX_SOURCE_BYTES:
        raise ValueError("invalid_spool_size")
    return content


def cleanup_complete(job_id: int):
    """Only remove a published original after its derived result is committed."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM messaging_media_jobs WHERE job_id=%s FOR UPDATE", (job_id,))
        row = cur.fetchone()
        if not row or row["status"] != "complete":
            return False
        with suppress(FileNotFoundError):
            media_path(job_id).unlink()
        cur.execute("UPDATE messaging_media_jobs SET cleaned_at=NOW() WHERE job_id=%s", (job_id,))
        conn.commit()
        return True


def reconcile(limit: int = 100):
    """Clean committed originals, superseded downloads and abandoned files."""
    global _ORPHAN_CURSOR, _SEED_CURSOR
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT job_id FROM messaging_media_cleanup ORDER BY created_at,job_id LIMIT %s", (limit,))
        erased = cur.fetchall()
        for item in erased:
            with suppress(FileNotFoundError):
                media_path(item["job_id"]).unlink()
            cur.execute("DELETE FROM messaging_media_cleanup WHERE job_id=%s", (item["job_id"],))
        cur.execute("""UPDATE messaging_media_jobs j SET status='superseded',lease_token=NULL,lease_until=NULL
            FROM messaging_messages m WHERE j.message_id=m.message_id
            AND j.status IN ('pending','downloading','downloaded','processing')
            AND (m.deleted OR j.source_fingerprint<>messaging_media_fingerprint(m))""")
        cur.execute("""SELECT job_id,status FROM messaging_media_jobs
            WHERE status IN ('complete','superseded','unsupported','unavailable') AND cleaned_at IS NULL
            ORDER BY job_id LIMIT %s""", (limit,))
        rows = cur.fetchall()
        conn.commit()
    for row in rows:
        if row["status"] == "complete":
            cleanup_complete(row["job_id"])
            continue
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM messaging_media_jobs WHERE job_id=%s FOR UPDATE", (row["job_id"],))
            current = cur.fetchone()
            if current and current["status"] in {"superseded", "unsupported", "unavailable"}:
                with suppress(FileNotFoundError):
                    media_path(row["job_id"]).unlink()
                cur.execute("UPDATE messaging_media_jobs SET cleaned_at=NOW() WHERE job_id=%s", (row["job_id"],))
            conn.commit()
    # A deleted job or process crash may leave an untracked file. Two hours is
    # longer than a lease or download timeout; never remove fresh files.
    cutoff = time.time() - 7200
    candidates = sorted((p for p in root().iterdir() if p.name > _ORPHAN_CURSOR), key=lambda p: p.name)
    if not candidates:
        _ORPHAN_CURSOR = ""
        candidates = sorted(root().iterdir(), key=lambda p: p.name)
    checked = 0
    for path in candidates:
        _ORPHAN_CURSOR = path.name
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime > cutoff:
                continue
            parts = path.name.split(".")
            if len(parts) == 3 and parts[0].isdigit() and parts[2] == "part":
                checked += 1
                path.unlink()
            elif len(parts) == 2 and parts[0].isdigit() and parts[1] == "media":
                checked += 1
                with get_conn() as conn, conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM messaging_media_jobs WHERE job_id=%s", (int(parts[0]),))
                    if not cur.fetchone():
                        path.unlink()
            if checked >= limit:
                break
        except FileNotFoundError:
            continue
    seeds = root() / "seeds"
    if seeds.is_dir() and not seeds.is_symlink():
        from whatsapp_media import reconcile_seed

        candidates = sorted((p for p in seeds.iterdir() if p.name > _SEED_CURSOR), key=lambda p: p.name)
        if not candidates:
            _SEED_CURSOR = ""
            candidates = sorted(seeds.iterdir(), key=lambda p: p.name)
        checked = 0
        for path in candidates:
            _SEED_CURSOR = path.name
            try:
                # Committed descriptors remain recoverable until processed;
                # only incomplete temporary writes can be aged out here.
                if (not path.is_symlink() and path.is_file() and path.suffix == ".part"
                        and path.stat().st_mtime < cutoff):
                    path.unlink()
                elif (not path.is_symlink() and path.is_file() and path.suffix == ".seed"
                        and path.stat().st_mtime < time.time() - 60):
                    reconcile_seed(path, connect=get_conn)
                    checked += 1
                    if checked >= limit:
                        break
            except FileNotFoundError:
                continue
