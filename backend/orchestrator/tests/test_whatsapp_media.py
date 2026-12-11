from datetime import datetime, timezone

import pytest

import whatsapp_media


@pytest.fixture
def proto():
    return pytest.importorskip("tryx.waproto.whatsapp_pb2")


@pytest.fixture
def sample_record():
    return {"chat": "123@s.whatsapp.net", "sender": "123@s.whatsapp.net", "id": "message",
            "effective_at": "2026-01-01T10:00:00+00:00"}


def test_seed_retains_only_download_fields_and_is_private(monkeypatch, tmp_path, proto, sample_record):
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    message = proto.Message()
    image = message.imageMessage
    image.url = "https://example.invalid/private"
    image.fileLength = 6
    image.mediaKey = b"k" * 32
    image.fileEncSha256 = b"h" * 32
    image.directPath = "/v/test/media.enc"
    image.jpegThumbnail = b"private-thumbnail"
    image.caption = "private-caption"
    whatsapp_media.store_seed("account", sample_record, message)
    job = {"account_id": "account", "chat_id": sample_record["chat"], "sender_id": sample_record["sender"],
           "external_message_id": sample_record["id"], "effective_at": datetime(2026, 1, 1, 10, tzinfo=timezone.utc),
           "attachment_index": 0}
    path, media, kind, length = whatsapp_media.read_seed(job)
    assert kind == "image" and length == 6 and media.mediaKey == b"k" * 32
    assert media.caption == "" and media.jpegThumbnail == b""
    assert path.stat().st_mode & 0o077 == 0
    assert "message" not in path.name


def test_view_once_media_never_gets_a_seed(monkeypatch, tmp_path, proto, sample_record):
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    message = proto.Message()
    message.imageMessage.fileLength = 4
    message.imageMessage.viewOnce = True
    whatsapp_media.store_seed("account", sample_record, message)
    assert not (tmp_path / "spool").exists()


def test_sticker_image_is_a_recoverable_image(monkeypatch, tmp_path, proto, sample_record):
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    message = proto.Message()
    message.stickerMessage.fileLength = 6
    message.stickerMessage.mediaKey = b"k" * 32
    message.stickerMessage.fileEncSha256 = b"h" * 32
    message.stickerMessage.directPath = "/v/test/sticker.enc"
    assert whatsapp_media.store_seed("account", sample_record, message) == 1
    job = {"account_id": "account", "chat_id": sample_record["chat"], "sender_id": sample_record["sender"],
           "external_message_id": sample_record["id"], "effective_at": datetime(2026, 1, 1, 10, tzinfo=timezone.utc),
           "attachment_index": 0}
    _, recovered, kind, _ = whatsapp_media.read_seed(job)
    assert kind == "image" and recovered.mediaKey == b"k" * 32


def test_untrusted_download_path_cannot_replace_the_cdn_authority(proto):
    media = proto.Message.ImageMessage()
    media.mediaKey = b"k" * 32
    media.fileEncSha256 = b"h" * 32
    media.directPath = "@attacker.invalid/steal"
    assert not whatsapp_media.valid_download_fields(media)
    media.directPath = "/o1/v/t62.7118-24/sample.enc?x=1"
    assert whatsapp_media.valid_download_fields(media)
