from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

import messaging_media_jobs as jobs
import messaging_media_storage as storage
import scripts.backfill_messaging_media as backfill
from tests import test_messaging_archive

archive_database = test_messaging_archive.database


@pytest.fixture
def media_database(archive_database, monkeypatch, tmp_path):
    with archive_database() as conn:
        conn.execute("ALTER TABLE messaging_messages ADD COLUMN thread_parent TEXT NOT NULL DEFAULT ''")
        conn.execute("""CREATE TABLE messaging_sources(account_id TEXT,archive_chat TEXT,kind TEXT,source_metadata JSONB,
            selected BOOLEAN,available BOOLEAN)""")
        conn.execute("""INSERT INTO messaging_accounts(account_id,user_email,provider,enabled,generation)
            VALUES ('account','owner@example.com','whatsapp',true,1)""")
        conn.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id)
            VALUES ('identity','account','identity-external')""")
        conn.execute("""INSERT INTO messaging_conversations(conversation_id,account_id,external_id,kind)
            VALUES ('chat','account','chat-external','direct')""")
        conn.execute("""INSERT INTO messaging_messages(message_id,account_id,conversation_id,sender_identity_id,
            external_id,sent_at,effective_at,outgoing,attachments)
            VALUES ('message','account','chat','identity','message-external',now(),now(),false,%s)""",
            (Jsonb([{"type": "audio", "filename": "", "size": 1}]),))
        conn.commit()
    monkeypatch.setattr(jobs, "get_conn", archive_database)
    monkeypatch.setattr(jobs, "allowed_account_ids", lambda: {"owner@example.com"})
    monkeypatch.setattr(storage, "get_conn", archive_database)
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    return archive_database


def test_claim_is_fenced_to_provider_account_and_generation(media_database):
    assert jobs.claim_download("telegram", "account", 1) is None
    assert jobs.claim_download("whatsapp", "different-account", 1) is None
    assert jobs.claim_download("whatsapp", "account", 2) is None
    job = jobs.claim_download("whatsapp", "account", 1)
    assert job["declared_kind"] == "audio"
    assert jobs.claim_download("whatsapp", "account", 1) is None
    with media_database() as conn:
        assert jobs.lock_current(conn.cursor(), job)
        conn.execute("UPDATE messaging_accounts SET generation=2 WHERE account_id='account'")
        assert not jobs.lock_current(conn.cursor(), job)


def test_download_commit_and_message_revision_fencing(media_database):
    job = jobs.claim_download("whatsapp", "account", 1)
    with storage.temporary_download(job) as (stream, path):
        stream.write(b"sample audio")
        stream.flush()
        assert storage.save_download(job, path, "audio")
    assert storage.read_download(job["job_id"]) == b"sample audio"
    processing = jobs.claim_processing()
    assert processing["job_id"] == job["job_id"]
    with media_database() as conn:
        conn.execute("UPDATE messaging_messages SET effective_at=effective_at+interval '1 second' WHERE message_id='message'")
        conn.commit()
        assert not jobs.lock_current(conn.cursor(), processing)
        assert conn.execute("SELECT count(*) AS n FROM messaging_media_jobs").fetchone()["n"] == 2
    result = SimpleNamespace(kind="transcript", text="stale", model="test", inspection_status="not_checked")
    assert not jobs.complete(processing, result)
    assert not storage.cleanup_complete(job["job_id"])


def test_backfill_is_owner_scoped_historical_and_idempotent(media_database, monkeypatch):
    monkeypatch.setattr(backfill, "get_conn", media_database)
    with media_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs")
        conn.commit()
    assert backfill.enqueue("other@example.com", dry_run=True) == 0
    assert backfill.enqueue("owner@example.com", dry_run=True) == 1
    assert backfill.enqueue("owner@example.com") == 1
    assert backfill.enqueue("owner@example.com") == 0
    with media_database() as conn:
        assert conn.execute("SELECT historical FROM messaging_media_jobs").fetchone()["historical"]


def test_erasing_job_schedules_durable_file_cleanup(media_database):
    job = jobs.claim_download("whatsapp", "account", 1)
    with storage.temporary_download(job) as (stream, path):
        stream.write(b"private bytes")
        stream.flush()
        assert storage.save_download(job, path, "audio")
    assert storage.media_path(job["job_id"]).exists()
    with media_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs WHERE job_id=%s", (job["job_id"],))
        conn.commit()
    storage.reconcile()
    assert not storage.media_path(job["job_id"]).exists()
    with media_database() as conn:
        assert conn.execute("SELECT count(*) AS n FROM messaging_media_cleanup").fetchone()["n"] == 0
