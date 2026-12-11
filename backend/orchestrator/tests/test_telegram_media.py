from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageMediaPhoto, PeerUser

import telegram_media


@pytest.mark.asyncio
async def test_downloads_only_exact_archived_message(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    message = SimpleNamespace(media=MessageMediaPhoto(), date=now, edit_date=None, ttl_period=None)
    calls = []
    class Client:
        async def get_messages(self, peer, *, ids):
            calls.append((peer, ids))
            return message
        async def iter_download(self, value, *, request_size):
            assert value is message.media and request_size == 65536
            yield b"image contents"
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    saved = []
    def save(job, path, kind):
        saved.append((path.read_bytes(), kind))
        return True
    monkeypatch.setattr(telegram_media.storage, "save_download", save)
    monkeypatch.setattr(telegram_media.jobs, "fail", lambda *a, **k: pytest.fail("unexpected failure"))
    job = {"job_id": 1, "lease_token": "a" * 32, "chat_id": "42@telegram.user",
           "external_message_id": "17", "effective_at": now, "declared_kind": "image"}
    await telegram_media.download_one(Client(), job)
    assert calls == [(PeerUser(42), 17)]
    assert saved == [(b"image contents", "image")]
    assert not list((tmp_path / "spool").glob("*.part"))


@pytest.mark.asyncio
async def test_changed_message_is_not_downloaded(monkeypatch):
    now = datetime.now(timezone.utc)
    message = SimpleNamespace(media=MessageMediaPhoto(), date=now, edit_date=now, ttl_period=None)
    class Client:
        async def get_messages(self, peer, *, ids):
            return message
    failures = []
    monkeypatch.setattr(telegram_media.jobs, "fail", lambda *a, **k: failures.append((a, k)))
    job = {"chat_id": "42@telegram.user", "external_message_id": "17",
           "effective_at": now.replace(year=now.year - 1), "declared_kind": "image"}
    await telegram_media.download_one(Client(), job)
    assert failures[0][0][1] == "download_failed"


@pytest.mark.asyncio
async def test_flood_wait_defers_without_marking_source_failed(monkeypatch):
    from telethon.errors import FloodWaitError
    class Client:
        async def get_messages(self, peer, *, ids):
            raise FloodWaitError(None, capture=120)
    deferred = []
    monkeypatch.setattr(telegram_media.jobs, "defer", lambda job, seconds: deferred.append(seconds))
    job = {"chat_id": "42@telegram.user", "external_message_id": "17"}
    assert await telegram_media.download_one(Client(), job) == 120
    assert deferred == [120]
