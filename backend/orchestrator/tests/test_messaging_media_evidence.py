from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

import messaging_archive as archive
import messaging_media_jobs as media_jobs
import messaging_media_storage as storage
import messaging_media_worker as worker
import teams_media
import telegram_media
import whatsapp_media
from tests import test_intelligence
from tests.test_messaging_media_processing import png_sample, wav_sample

intelligence_database = test_intelligence.database


@pytest.fixture
def evidence_database(intelligence_database, monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1] / "db_migrations"
    with intelligence_database() as conn:
        conn.execute((root / "0100_messaging_source_selection.sql").read_text())
        conn.execute("ALTER TABLE messaging_messages ADD COLUMN thread_parent TEXT NOT NULL DEFAULT ''")
        conn.execute((root / "0107_messaging_media_evidence.sql").read_text())
        conn.execute("""INSERT INTO messaging_accounts(account_id,user_email,provider,enabled,generation)
            VALUES ('account','owner@example.com','whatsapp',true,1)""")
        conn.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id)
            VALUES ('identity','account','identity-external')""")
        conn.execute("""INSERT INTO messaging_conversations(conversation_id,account_id,external_id,kind)
            VALUES ('chat','account','chat-external','direct')""")
        conn.execute("""INSERT INTO messaging_messages(message_id,account_id,conversation_id,sender_identity_id,
            external_id,sent_at,effective_at,outgoing,attachments,body)
            VALUES ('message','account','chat','identity','message-external',now(),now(),false,%s,'Caption')""",
            (Jsonb([{"type": "audio", "filename": "", "size": 1}]),))
        conn.execute("UPDATE messaging_media_jobs SET status='downloaded',detected_kind='audio',historical=true")
        conn.commit()
    monkeypatch.setattr(media_jobs, "get_conn", intelligence_database)
    monkeypatch.setattr(media_jobs, "ALLOWED_USERS", {"owner@example.com"})
    monkeypatch.setattr(storage, "get_conn", intelligence_database)
    monkeypatch.setenv("MESSAGING_MEDIA_STORAGE_DIR", str(tmp_path / "spool"))
    return intelligence_database


def test_completed_transcript_is_current_historical_evidence_and_withheld_after_deletion(evidence_database):
    job = media_jobs.claim_processing()
    result = SimpleNamespace(kind="transcript", text="Olá, mundo", model="test-model", inspection_status="not_checked")
    assert media_jobs.complete(job, result)
    hits = archive.search("owner@example.com", "mundo")
    assert len(hits) == 1 and "[Audio transcript]\nOlá, mundo" in hits[0]["body"]
    assert "Olá, mundo" in archive.message_context("owner@example.com", "message")["messages"][0]["body"]
    with evidence_database() as conn:
        source = conn.execute("""SELECT payload,historical,fingerprint FROM intelligence_sources
            WHERE kind='message' AND entity_id='message' ORDER BY source_id DESC LIMIT 1""").fetchone()
        assert source["historical"] is True
        assert source["payload"]["text"] == "Caption\n\n[Audio transcript]\nOlá, mundo"
        assert "not_checked" not in str(source["payload"])
        expected = conn.execute("SELECT md5(intelligence_message_payload(m)::text) AS fingerprint FROM messaging_messages m").fetchone()
        assert source["fingerprint"] == expected["fingerprint"]
        conn.execute("UPDATE messaging_messages SET deleted=TRUE WHERE message_id='message'")
        conn.commit()
        current = conn.execute("SELECT messaging_media_text(m) AS text FROM messaging_messages m").fetchone()
        assert current["text"] == ""
    assert archive.search("owner@example.com", "mundo") == []


@pytest.mark.asyncio
async def test_whatsapp_media_is_downloaded_processed_committed_then_cleaned(evidence_database, monkeypatch):
    proto = pytest.importorskip("tryx.waproto.whatsapp_pb2")
    with evidence_database() as conn:
        conn.execute("UPDATE messaging_media_jobs SET status='pending',detected_kind=NULL")
        conn.commit()
    job = media_jobs.claim_download("whatsapp", "account", 1)
    message = proto.Message()
    audio = wav_sample()
    message.audioMessage.fileLength = len(audio)
    message.audioMessage.mediaKey = b"k" * 32
    message.audioMessage.fileEncSha256 = b"h" * 32
    message.audioMessage.directPath = "/v/test/audio.enc"
    record = {"chat": job["chat_id"], "sender": job["sender_id"], "id": job["external_message_id"],
              "effective_at": job["effective_at"].isoformat()}
    whatsapp_media.store_seed("account", record, message)
    class Client:
        async def download_media_bounded(self, source, max_bytes):
            assert source.mediaKey == b"k" * 32
            assert max_bytes == 20 * 1024 * 1024
            return audio
    await whatsapp_media.download_one(Client(), job)
    assert storage.media_path(job["job_id"]).read_bytes() == audio
    normalized = wav_sample(rate=16000)

    def normalize(source):
        assert source == audio
        return normalized

    def transcribe(wav):
        assert wav == normalized
        return {"text": "A useful message", "upstreamModel": "test-model"}

    monkeypatch.setattr(worker.processing, "normalize_audio", normalize)
    monkeypatch.setattr(worker.processing.speech_transcription, "transcribe_messenger_audio", transcribe)
    assert worker.process_one()
    assert not storage.media_path(job["job_id"]).exists()
    with evidence_database() as conn:
        row = conn.execute("SELECT status,result_text,cleaned_at FROM messaging_media_jobs").fetchone()
        assert row["status"] == "complete" and row["result_text"] == "A useful message" and row["cleaned_at"]


def test_teams_discovers_hosted_content_without_storing_provider_url(evidence_database, monkeypatch):
    monkeypatch.setattr(teams_media, "get_conn", evidence_database)
    with evidence_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs")
        conn.execute("UPDATE messaging_accounts SET provider='teams' WHERE account_id='account'")
        conn.execute("""INSERT INTO messaging_sources(account_id,source_key,kind,archive_chat,selected,available,source_metadata)
            VALUES ('account','selected','chat','chat-external',TRUE,TRUE,%s)""", (Jsonb({"chat_id": "chat"}),))
        conn.execute("UPDATE messaging_messages SET effective_at=effective_at+interval '1 second' WHERE message_id='message'")
        conn.execute("UPDATE messaging_media_jobs SET next_attempt_at=NOW() + interval '1 hour' WHERE declared_kind='audio'")
        conn.commit()
    job = media_jobs.claim_teams_download()
    assert job["declared_kind"] == "discover"
    assert teams_media.finish_discovery(job, ["private-hosted-identifier"])
    with evidence_database() as conn:
        item = conn.execute("SELECT hosted_key FROM messaging_media_jobs WHERE attachment_index=100").fetchone()
        assert item["hosted_key"] == teams_media.hosted_key("private-hosted-identifier")
        assert "private-hosted-identifier" not in str(item)
    monkeypatch.setattr(teams_media.teams_connection, "access_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(teams_media, "current_message", lambda *_: {})
    monkeypatch.setattr(teams_media, "hosted_items", lambda *_: ["private-hosted-identifier"])
    monkeypatch.setattr(teams_media, "graph_get", lambda *_args, **_kwargs: (png_sample(), "image/png"))
    import llm_config
    import llm_helpers
    monkeypatch.setattr(llm_config, "get_vision_model", lambda: "vision-model")
    monkeypatch.setattr(llm_helpers, "call_llm_chat", lambda *_args, **_kwargs:
                        {"choices": [{"message": {"content": "A white image"}}]})
    hosted = media_jobs.claim_teams_download()
    teams_media.download_one(hosted)
    assert storage.media_path(hosted["job_id"]).exists()
    assert worker.process_one()
    assert not storage.media_path(hosted["job_id"]).exists()
    with evidence_database() as conn:
        assert conn.execute("SELECT result_text FROM messaging_media_jobs WHERE attachment_index=100").fetchone()["result_text"] == "A white image"


def test_whatsapp_history_recovers_only_matching_archived_media(evidence_database):
    proto = pytest.importorskip("tryx.waproto.whatsapp_pb2")
    with evidence_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs")
        conn.execute("UPDATE messaging_conversations SET external_id='123@s.whatsapp.net'")
        conn.execute("UPDATE messaging_identities SET external_id='123@s.whatsapp.net'")
        conn.execute("UPDATE messaging_messages SET sent_at=date_trunc('second',now()),effective_at=date_trunc('second',now())")
        conn.execute("UPDATE messaging_media_jobs SET status='failed',error_code='media_unavailable'")
        stamp = conn.execute("SELECT extract(epoch FROM sent_at)::bigint AS stamp FROM messaging_messages").fetchone()["stamp"]
        conn.commit()
    history = proto.HistorySync(syncType=6)
    conversation = history.conversations.add(id="123@s.whatsapp.net")
    message = conversation.messages.add().message
    message.key.id = "message-external"
    message.messageTimestamp = stamp
    message.message.audioMessage.fileLength = 6
    message.message.audioMessage.mediaKey = b"k" * 32
    message.message.audioMessage.fileEncSha256 = b"h" * 32
    message.message.audioMessage.directPath = "/v/test/audio.enc"
    whatsapp_media.recover_history_seeds("account", 1, history, "456@s.whatsapp.net", connect=evidence_database)
    with evidence_database() as conn:
        assert conn.execute("SELECT status FROM messaging_media_jobs").fetchone()["status"] == "pending"
    job = media_jobs.claim_download("whatsapp", "account", 1)
    _, recovered, kind, length = whatsapp_media.read_seed(job)
    assert kind == "audio" and length == 6 and recovered.mediaKey == b"k" * 32


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [False, True])
async def test_whatsapp_recovery_requests_window_before_next_archived_message(evidence_database, monkeypatch, paused):
    monkeypatch.setattr(whatsapp_media, "get_conn", evidence_database)
    with evidence_database() as conn:
        conn.execute("UPDATE messaging_accounts SET history_backfill_paused=%s", (paused,))
        conn.execute("UPDATE messaging_conversations SET external_id='123@s.whatsapp.net'")
        conn.execute("""INSERT INTO messaging_messages(message_id,account_id,conversation_id,sender_identity_id,
            external_id,sent_at,effective_at,outgoing,attachments,body)
            SELECT 'later',account_id,conversation_id,sender_identity_id,'later-external',
                sent_at+interval '1 minute',effective_at+interval '1 minute',TRUE,'[]','Later'
            FROM messaging_messages WHERE message_id='message'""")
        conn.execute("UPDATE messaging_media_jobs SET status='pending'")
        conn.commit()
    job = media_jobs.claim_download("whatsapp", "account", 1)
    calls = []
    class Advanced:
        async def fetch_message_history(self, *args):
            calls.append(args)
    client = SimpleNamespace(advanced=Advanced())
    await whatsapp_media.request_historical_window(client, job)
    if paused:
        assert calls == []
        return
    assert len(calls) == 1
    assert calls[0][1] == "later-external" and calls[0][2] is True and calls[0][4] == 100


@pytest.mark.asyncio
async def test_telegram_image_flows_to_source_evidence_and_cleanup(evidence_database, monkeypatch):
    from telethon.tl.types import MessageMediaPhoto

    import llm_config
    import llm_helpers

    with evidence_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs")
        conn.execute("UPDATE messaging_accounts SET provider='telegram' WHERE account_id='account'")
        conn.execute("UPDATE messaging_conversations SET external_id='42@telegram.user'")
        conn.execute("UPDATE messaging_identities SET external_id='42@telegram.user'")
        conn.execute("UPDATE messaging_messages SET external_id='17',attachments=%s,effective_at=effective_at+interval '1 second'",
                     (Jsonb([{"type": "image", "filename": "", "size": 1}]),))
        conn.commit()
    job = media_jobs.claim_download("telegram", "account", 1)
    message = SimpleNamespace(media=MessageMediaPhoto(), date=job["effective_at"], edit_date=None, ttl_period=None)
    class Client:
        async def get_messages(self, peer, *, ids): return message
        async def iter_download(self, value, *, request_size): yield png_sample()
    monkeypatch.setattr(llm_config, "get_vision_model", lambda: "vision-model")
    monkeypatch.setattr(llm_helpers, "call_llm_chat", lambda *_args, **_kwargs:
                        {"choices": [{"message": {"content": "An identifiable white square"}}]})
    await telegram_media.download_one(Client(), job)
    assert storage.media_path(job["job_id"]).exists()
    assert worker.process_one()
    assert not storage.media_path(job["job_id"]).exists()
    hits = archive.search("owner@example.com", "identifiable")
    assert len(hits) == 1 and "[Image description]" in hits[0]["body"]


def test_concurrent_attachment_completion_publishes_one_current_combined_source(evidence_database):
    with evidence_database() as conn:
        conn.execute("DELETE FROM messaging_media_jobs")
        conn.execute("UPDATE messaging_messages SET attachments=%s,effective_at=effective_at+interval '1 second'",
                     (Jsonb([{"type": "audio", "filename": "a", "size": 1},
                             {"type": "audio", "filename": "b", "size": 1}]),))
        conn.execute("UPDATE messaging_media_jobs SET status='downloaded',detected_kind='audio'")
        conn.commit()
    first, second = media_jobs.claim_processing(), media_jobs.claim_processing()
    barrier = Barrier(2)
    def finish(pair):
        job, text = pair
        barrier.wait(timeout=5)
        return media_jobs.complete(job, SimpleNamespace(kind="transcript", text=text, model="model", inspection_status="not_checked"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(finish, [(first, "first transcript"), (second, "second transcript")]))
    with evidence_database() as conn:
        row = conn.execute("""SELECT s.payload->>'text' AS text,
            s.fingerprint=md5(intelligence_message_payload(m)::text) AS current
            FROM intelligence_sources s JOIN messaging_messages m ON m.message_id=s.entity_id
            WHERE s.kind='message' AND s.entity_id='message' ORDER BY s.source_id DESC LIMIT 1""").fetchone()
        assert row["current"] and "first transcript" in row["text"] and "second transcript" in row["text"]
