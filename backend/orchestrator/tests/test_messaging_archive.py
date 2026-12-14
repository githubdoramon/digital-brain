"""Contract tests use real WhatsApp protobufs and optional disposable PostgreSQL."""

import json
import os
import time as system_time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row

import messaging_archive as archive
from auth import get_current_user
from messaging_normalization import (
    Origin,
    history_records,
    live_record,
    normalize_message,
    stable_id,
)
from routes.messaging import create_messaging_router

OWNER = "reader@example.com"
OTHER = "other@example.com"


@pytest.fixture(autouse=True)
def historical_fixture_clock(monkeypatch):
    # Existing source fixtures are dated January 2026. Keep their import window
    # deterministic; cutoff-specific cases override or pass their own clock.
    import messaging_history

    monkeypatch.setattr(
        messaging_history, "_utc_now", lambda: datetime(2026, 1, 15, tzinfo=timezone.utc)
    )


def record(
    *,
    kind="message",
    body="The sample quote is ready",
    sender="15550000001@s.whatsapp.net",
    chat="15550000001@s.whatsapp.net",
    time="2026-01-01T12:00:00+00:00",
    origin="live",
    id="ABC",
):
    return {
        "kind": kind,
        "origin": origin,
        "chat": chat,
        "sender": sender,
        "id": id,
        "sent_at": time,
        "effective_at": time,
        "outgoing": False,
        "name": "Sample Contact",
        "title": "",
        "self_jid": "15550000000@s.whatsapp.net",
        "body": body,
        "attachments": [],
        "reply_id": None,
    }


@pytest.fixture
def proto():
    module = pytest.importorskip("tryx.waproto.whatsapp_pb2")
    return module


def test_media_projection_never_contains_attachment_bytes_or_download_keys(proto):
    message = proto.Message()
    message.documentMessage.fileName = "sample-contract.pdf"
    message.documentMessage.caption = "Signed contract"
    message.documentMessage.fileLength = 125
    message.documentMessage.mediaKey = b"secret-key"
    message.documentMessage.jpegThumbnail = b"private-thumbnail"
    message.documentMessage.url = "https://example.com/private-download"
    item = normalize_message(
        proto=message,
        chat="15550000001@s.whatsapp.net",
        sender="15550000001@s.whatsapp.net",
        message_id="ABC",
        sent_at=1700000000,
        outgoing=False,
        origin=Origin.LIVE,
    )
    encoded = json.dumps(item)
    assert "secret" not in encoded and "private" not in encoded and "https" not in encoded
    assert item["body"] == "Signed contract"
    assert item["attachments"] == [
        {"type": "document", "filename": "sample-contract.pdf", "size": 125}
    ]


def test_history_self_group_and_live_share_keys(proto):
    history = proto.HistorySync()
    conversation = history.conversations.add(id="100@g.us", name="Sample group")
    message = conversation.messages.add().message
    message.key.id = "ABC"
    message.key.fromMe = True
    message.messageTimestamp = 1700000000
    message.message.conversation = "Project update"
    own = "15550000000@s.whatsapp.net"
    historical = next(history_records(history, own))
    event = SimpleNamespace(
        data=SimpleNamespace(
            raw_proto=message.message,
            message_info=SimpleNamespace(
                source=SimpleNamespace(chat="100@g.us", sender=own, is_from_me=True),
                id="ABC",
                # Real pinned Tryx uses local datetime.fromtimestamp(epoch),
                # not an aware UTC datetime.
                timestamp=datetime.fromtimestamp(1700000000),
                push_name="",
            ),
        )
    )
    live = live_record(event, own)
    assert (historical["chat"], historical["sender"], historical["id"]) == (
        live["chat"],
        live["sender"],
        live["id"],
    )
    assert historical["body"] == live["body"]
    assert historical["sent_at"] == live["sent_at"]


@pytest.mark.parametrize("zone", ["UTC", "Europe/Lisbon", "America/New_York"])
@pytest.mark.parametrize("epoch", [1792888200, 1792891800, 1782907200])
def test_tryx_local_timestamp_preserves_instant_and_archives(database, proto, zone, epoch):
    from messaging_normalization import timestamp

    previous = os.environ.get("TZ")
    try:
        os.environ["TZ"] = zone
        system_time.tzset()
        # Same conversion as Tryx's PyDateTime::from_timestamp(..., None).
        sdk_time = datetime.fromtimestamp(epoch)
        with pytest.raises(ValueError, match="missing_timezone"):
            timestamp(sdk_time)  # Shared validation must remain strict.
        message = proto.Message(conversation="Please review the sample report")
        event = SimpleNamespace(data=SimpleNamespace(
            raw_proto=message,
            message_info=SimpleNamespace(
                source=SimpleNamespace(chat="15550000001@s.whatsapp.net",
                                       sender="15550000001@s.whatsapp.net", is_from_me=False),
                id="LOCAL-TIME", timestamp=sdk_time, push_name="Sample Person",
            ),
        ))
        account = archive.set_connection(OWNER, True)
        item = live_record(event, "15550000000@s.whatsapp.net")
        assert item["sent_at"] == datetime.fromtimestamp(epoch, timezone.utc).isoformat()
        assert archive.stage_records(account["account_id"], account["generation"], [item]) == 1
        archive.drain_once()
        with database() as conn:
            row = conn.execute("SELECT sent_at, body FROM messaging_messages").fetchone()
            assert row["sent_at"].timestamp() == epoch
            assert row["body"] == message.conversation
            assert conn.execute("SELECT last_capture_at FROM messaging_accounts").fetchone()["last_capture_at"]
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        system_time.tzset()


def test_edit_and_revoke_are_typed_and_attributed_to_original_sender(proto):
    message = proto.Message()
    message.protocolMessage.type = 14
    message.protocolMessage.key.id = "ORIGINAL"
    message.protocolMessage.key.participant = "15550000002@s.whatsapp.net"
    message.protocolMessage.editedMessage.conversation = "Revised quote"
    item = normalize_message(
        proto=message,
        chat="100@g.us",
        sender="15550000001@s.whatsapp.net",
        message_id="EDIT",
        sent_at=1700000000,
        outgoing=False,
        origin=Origin.LIVE,
    )
    assert item["kind"] == "edit" and item["id"] == "ORIGINAL"
    assert item["sender"] == "15550000002@s.whatsapp.net"
    message.protocolMessage.type = 0
    item = normalize_message(
        proto=message,
        chat="100@g.us",
        sender="15550000001@s.whatsapp.net",
        message_id="DELETE",
        sent_at=1700000000,
        outgoing=False,
        origin=Origin.LIVE,
    )
    assert item["kind"] == "revoke" and item["body"] == ""


def test_unattributed_group_revocation_is_not_applied_to_an_arbitrary_sender(proto):
    message = proto.Message()
    message.protocolMessage.type = 0
    message.protocolMessage.key.id = "ORIGINAL"
    with pytest.raises(ValueError, match="unresolved_mutation_sender"):
        normalize_message(
            proto=message,
            chat="100@g.us",
            sender="15550000001@s.whatsapp.net",
            message_id="DELETE",
            sent_at=1700000000,
            outgoing=False,
            origin=Origin.LIVE,
        )


@pytest.fixture
def database(monkeypatch):
    dsn = os.getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("MESSAGING_TEST_DSN must point to a disposable PostgreSQL instance")
    schema = "messaging_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    @contextmanager
    def connect():
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            yield conn

    with connect() as conn:
        conn.execute(
            "CREATE TABLE contacts(contact_id TEXT PRIMARY KEY, display_name TEXT, phones TEXT[])"
        )
        conn.execute(
            "INSERT INTO contacts VALUES ('sample-contact', 'Sample Contact', ARRAY['+15550000001'])"
        )
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0073_messaging_archive.sql"
        conn.execute(migration.read_text())
        conn.execute(migration.with_name("0074_telegram_archive.sql").read_text())
        conn.execute(migration.with_name("0075_whatsapp_history_requests.sql").read_text())
        conn.execute(migration.with_name("0125_history_reconciliation.sql").read_text())
        conn.execute(migration.with_name("0127_whatsapp_alternate_address.sql").read_text())
        conn.execute(migration.with_name("0129_whatsapp_history_probe.sql").read_text())
        conn.execute(migration.with_name("0137_whatsapp_backfill_pause.sql").read_text())
        conn.execute(migration.with_name("0078_messaging_source_links.sql").read_text())
        conn.execute(migration.with_name("0092_messenger_identity_profiles.sql").read_text())
        # This fixture intentionally models only archive tables. Full migration
        # 0076 and its shared-domain dependencies are exercised by test_intelligence.
        conn.execute("ALTER TABLE messaging_messages ADD COLUMN forwarded BOOLEAN NOT NULL DEFAULT TRUE")
        conn.execute(migration.with_name("0106_messaging_media.sql").read_text())
        media_evidence = migration.with_name("0107_messaging_media_evidence.sql").read_text()
        conn.execute(media_evidence.split("CREATE OR REPLACE FUNCTION intelligence_message_payload", 1)[0])
    monkeypatch.setattr(archive, "get_conn", connect)
    import telegram_sync

    monkeypatch.setattr(telegram_sync, "get_conn", connect)
    import whatsapp_history

    monkeypatch.setattr(whatsapp_history, "get_conn", connect)
    yield connect
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def ingest(owner=OWNER, **changes):
    account = archive.account(owner)
    if not account.get("account_id"):
        account = archive.set_connection(owner, True)
    archive.stage_records(account["account_id"], account["generation"], [record(**changes)])
    archive.drain_once()
    return account


def test_live_history_overlap_and_replay_are_idempotent(database):
    ingest()
    ingest(origin="history")
    ingest()
    assert len(archive.search(OWNER, "quote")) == 1
    with database() as conn:
        assert conn.execute("SELECT count(*) FROM messaging_revisions").fetchone()["count"] == 1
        assert (
            conn.execute(
                "SELECT count(*) FROM messaging_inbox WHERE processed_at IS NULL"
            ).fetchone()["count"]
            == 0
        )


def test_same_external_id_across_chat_and_sender_is_not_merged(database):
    ingest(chat="100@g.us")
    ingest(chat="100@g.us", sender="15550000002@s.whatsapp.net")
    ingest(chat="200@g.us")
    assert len(archive.search(OWNER)) == 3


def test_owner_scope_in_search_detail_identity_and_classification(database):
    ingest()
    foreign = archive.set_connection(OTHER, True)
    hit = archive.search(OWNER)[0]
    assert archive.search(OTHER) == []
    assert archive.identities(OTHER) == []
    with pytest.raises(LookupError):
        archive.message_context(OTHER, hit["message_id"])
    identity = archive.identities(OWNER)[0]
    with pytest.raises(LookupError):
        archive.link_identity(OTHER, identity["identity_id"], "sample-contact")
    with pytest.raises(LookupError):
        archive.set_context(OTHER, archive.Context.WORK, hit["conversation_id"])
    assert foreign["account_id"] != archive.account(OWNER)["account_id"]


def test_identity_recent_message_uses_sender_evidence_and_excludes_deleted(database):
    lid = '900000000001@lid'
    ingest(chat='100@g.us', sender=lid, body='See you tomorrow')
    ingest(chat='100@g.us', sender='900000000002@lid',
           body='Someone else', id='OTHER')
    with database() as conn:
        conn.execute("UPDATE messaging_conversations SET title='Friends'")
    row = next(i for i in archive.identities(OWNER) if i['external_id'] == lid)
    assert row['recent_message']['title'] == 'Friends'
    assert row['recent_message']['body'] == 'See you tomorrow'
    assert row['recent_message']['sent_at'].isoformat().startswith('2026-01-01')
    with database() as conn:
        conn.execute('UPDATE messaging_messages SET deleted=TRUE WHERE sender_identity_id=%s',
                     (row['identity_id'],))
    row = next(i for i in archive.identities(OWNER) if i['external_id'] == lid)
    assert row['recent_message'] is None
    assert archive.identities(OTHER) == []


def test_late_history_does_not_undo_edit_and_deletion_retains_evidence(database):
    ingest(kind="edit", body="Revised amount", time="2026-01-02T12:00:00+00:00")
    ingest(origin="history")
    assert archive.search(OWNER)[0]["body"] == "Revised amount"
    ingest(kind="revoke", body="", time="2026-01-03T12:00:00+00:00")
    ingest(origin="history", body="Late stale copy", time="2026-01-04T12:00:00+00:00")
    assert archive.search(OWNER)[0]["deleted"] is True
    with database() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM messaging_revisions WHERE body = 'Revised amount'"
            ).fetchone()["count"]
            == 1
        )


def test_sender_contact_links_are_correctable_and_searchable(database):
    ingest()
    identity = archive.identities(OWNER)[0]
    archive.link_identity(OWNER, identity["identity_id"], "sample-contact")
    assert len(archive.search(OWNER, contact_ids=["sample-contact"])) == 1
    archive.link_identity(OWNER, identity["identity_id"], None)
    assert archive.search(OWNER, contact_ids=["sample-contact"]) == []
    with database() as conn:
        assert (
            conn.execute("SELECT count(*) FROM messaging_identity_links").fetchone()["count"] == 2
        )


def test_context_inheritance_and_explicit_conversation_override(database):
    ingest()
    conversation = archive.conversations(OWNER)[0]
    archive.set_context(OWNER, archive.Context.WORK)
    assert archive.search(OWNER)[0]["context"] == "work"
    archive.set_context(OWNER, archive.Context.PERSONAL, conversation["conversation_id"])
    archive.set_context(OWNER, archive.Context.MIXED)
    assert archive.search(OWNER)[0]["context"] == "personal"


def test_disconnect_invalidates_late_callbacks_but_keeps_accepted_queue(database):
    account = archive.set_connection(OWNER, True)
    archive.stage_records(account["account_id"], account["generation"], [record()])
    archive.set_connection(OWNER, False)
    assert (
        archive.stage_records(account["account_id"], account["generation"], [record(id="LATE")])
        == 0
    )
    archive.drain_once()
    assert len(archive.search(OWNER)) == 1


def test_context_is_centered_on_old_match_not_latest_messages(database):
    for day in range(1, 19):
        ingest(id=str(day), time=f"2026-01-{day:02d}T12:00:00+00:00")
    hit_id = stable_id(
        archive.account(OWNER)["account_id"],
        "15550000001@s.whatsapp.net",
        "15550000001@s.whatsapp.net",
        "7",
    )
    result = archive.message_context(OWNER, hit_id)
    assert len(result["messages"]) == 11
    assert hit_id in {row["message_id"] for row in result["messages"]}
    assert max(row["sent_at"].day for row in result["messages"]) == 12


def test_source_links_are_owner_scoped_and_available_in_search_and_context(database):
    ingest()
    hit = archive.search(OWNER)[0]
    expected = "https://wa.me/15550000001"
    assert hit["source_link"]["url"] == expected
    assert archive.message_context(OWNER, hit["message_id"])["source_link"]["url"] == expected
    assert archive.message_link(OWNER, hit["message_id"])["url"] == expected
    assert archive.message_link(OTHER, hit["message_id"]) is None


def test_telegram_link_metadata_updates_without_reimporting_messages(database):
    from messaging_normalization import Provider

    account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    item = record(sender="1234@telegram.user", chat="1234@telegram.user")
    item.update(self_jid="5678@telegram.user", source_username="first_name",
                source_phone="+15550000001", source_metadata_known=True)
    archive.stage_records(account["account_id"], account["generation"], [item])
    archive.drain_once()
    assert archive.search(OWNER)[0]["source_link"]["url"] == "https://t.me/first_name"
    item["source_username"] = "changed_name"
    archive.stage_records(account["account_id"], account["generation"], [item])
    archive.drain_once()
    assert len(archive.search(OWNER)) == 1
    assert archive.search(OWNER)[0]["source_link"]["url"] == "https://t.me/changed_name"
    item.update(source_username=None, source_phone=None)
    archive.stage_records(account["account_id"], account["generation"], [item])
    archive.drain_once()
    assert archive.search(OWNER)[0]["source_link"] is None


def test_api_requires_auth_and_no_store_pairing(database, monkeypatch):
    app = FastAPI()
    app.include_router(create_messaging_router())
    client = TestClient(app)
    assert client.get("/messaging/status").status_code == 401
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    response = client.get("/messaging/pairing")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"svg": None}
    assert client.put("/messaging/context", json={"context": "invalid"}).status_code == 422


def test_missing_owner_never_falls_back_to_global_data(database):
    ingest()
    from tools.handlers.memory import handle_get_message

    assert handle_get_message({"message_id": archive.search(OWNER)[0]["message_id"]}) == {
        "conversation": None
    }


def test_bad_history_item_does_not_discard_the_remaining_exchange(proto):
    history = proto.HistorySync()
    conversation = history.conversations.add(id="15550000001@s.whatsapp.net")
    bad = conversation.messages.add().message
    bad.key.id = "BAD"
    bad.message.conversation = "Missing date"
    good = conversation.messages.add().message
    good.key.id = "GOOD"
    good.messageTimestamp = 1700000000
    good.message.conversation = "Keep this message"
    errors = []
    rows = list(history_records(history, "", on_error=lambda: errors.append(True)))
    assert [row["id"] for row in rows] == ["GOOD"]
    assert len(errors) == 1


def test_corrected_poison_item_can_retry_without_rolling_back_peers(database):
    account = archive.set_connection(OWNER, True)
    archive.stage_records(
        account["account_id"], account["generation"], [record(id="BAD"), record(id="GOOD")]
    )
    with database() as conn:
        conn.execute("UPDATE messaging_inbox SET payload = '{}' WHERE payload->>'id' = 'BAD'")
    archive.drain_once()
    assert len(archive.search(OWNER)) == 1
    with database() as conn:
        row = conn.execute(
            "SELECT attempts FROM messaging_inbox WHERE processed_at IS NULL"
        ).fetchone()
        assert row["attempts"] == 1
        conn.execute(
            "UPDATE messaging_inbox SET payload = %s WHERE processed_at IS NULL",
            (psycopg.types.json.Jsonb(record(id="BAD")),),
        )
    archive.retry_pending(OWNER)
    archive.drain_once()
    assert len(archive.search(OWNER)) == 2


def test_identity_suggestions_require_matching_identifier_and_confirmation(database):
    ingest()
    identity = archive.identities(OWNER)[0]
    assert identity["contact_id"] is None
    assert identity["suggested_contacts"][0]["contact_id"] == "sample-contact"


def test_pairing_qr_is_owner_scoped_and_never_cached(database, monkeypatch):
    import whatsapp_runtime

    account = archive.set_connection(OWNER, True)
    monkeypatch.setattr(
        whatsapp_runtime,
        "pairing_qr",
        lambda key: "sample-qr-payload" if key == account["account_id"] else None,
    )
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    response = client.get("/messaging/pairing")
    assert response.status_code == 200
    assert "<svg" in response.json()["svg"]
    assert response.headers["cache-control"] == "no-store"
    app.dependency_overrides[get_current_user] = lambda: {"email": OTHER}
    assert client.get("/messaging/pairing").json() == {"svg": None}


def test_stopping_native_host_terminates_and_reaps_it():
    import multiprocessing
    import time

    from whatsapp_runtime import Session, _stop_session

    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=time.sleep, args=(60,), daemon=True)
    process.start()
    pid = process.pid
    child.close()
    _stop_session(Session(process, parent, 0, time.monotonic()))
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


def test_memory_tools_search_and_inspect_the_same_owner_scoped_message(database, monkeypatch):
    import sys

    from agent.state import AgentState
    from tools.handlers.memory import handle_get_message, handle_search_memories

    body = "The sample quote " + "some additional detail " * 120
    ingest(body=body)
    monkeypatch.setitem(sys.modules, "retrieval", SimpleNamespace())
    result = handle_search_memories({"sources": ["message"], "query": "quote"}, user_email=OWNER)
    assert len(result["results"]) == 1
    hit = result["results"][0]
    assert hit["kind"] == "message" and hit["sender_name"] == "Sample Contact"
    state = AgentState(goal="Find the quote")
    detail = handle_get_message({"message_id": hit["message_id"]}, state=state, user_email=OWNER)
    assert detail["conversation"]["message_id"] == hit["message_id"]
    assert hit["snippet"] == body[:1200]
    assert "body" not in hit and "attachments" not in hit
    assert detail["conversation"]["messages"][0]["body"] == body
    assert state.information_candidates[0]["inspected"] is True


def test_message_evidence_requires_inspecting_the_matched_message():
    from agent.state import ToolCallRecord
    from tools.validators.post_execution import GoalCompletionValidator

    validator = GoalCompletionValidator()
    search = ToolCallRecord(
        "search_memories",
        {"query": "quote"},
        {
            "results": [
                {"id": "match", "kind": "message", "title": "Sample group", "score": 1.0},
            ]
        },
        1,
        True,
    )
    args = {
        "goal": "Find the quote",
        "known_facts": ["Found a matching message"],
        "final_content": "The quote is ready.",
    }
    before = validator._check_query_goal_achieved(tool_calls=[search], **args)
    assert before[0] is False and "get_message" in before[2][0]
    wrong = ToolCallRecord(
        "get_message", {}, {"conversation": {"message_id": "other", "messages": [{}]}}, 1, True
    )
    assert validator._check_query_goal_achieved(tool_calls=[search, wrong], **args)[0] is False
    right = ToolCallRecord(
        "get_message", {}, {"conversation": {"message_id": "match", "messages": [{}]}}, 1, True
    )
    assert validator._check_query_goal_achieved(tool_calls=[search, right], **args)[0] is True


def test_chronological_pages_do_not_lose_equal_timestamp_messages(database):
    for index in range(7):
        ingest(id=f"MESSAGE-{index}")
    conversation_id = archive.conversations(OWNER)[0]["conversation_id"]
    first = archive.search(OWNER, conversation_id=conversation_id, limit=3)
    second = archive.search(
        OWNER, conversation_id=conversation_id, limit=3, before_id=first[-1]["message_id"]
    )
    third = archive.search(
        OWNER, conversation_id=conversation_id, limit=3, before_id=second[-1]["message_id"]
    )
    ids = [row["message_id"] for row in first + second + third]
    assert len(ids) == len(set(ids)) == 7


def test_repairing_another_phone_cannot_silently_merge_accounts(database):
    account = ingest()
    other = record(id="ANOTHER-ACCOUNT")
    other["self_jid"] = "15550000009@s.whatsapp.net"
    with pytest.raises(ValueError, match="account_mismatch"):
        archive.stage_records(account["account_id"], account["generation"], [other])
    assert len(archive.search(OWNER)) == 1


def test_contact_scoped_direct_chat_includes_messages_sent_to_that_person(database):
    account = ingest()
    sent = record(id="OUTGOING")
    sent.update(sender=sent["self_jid"], outgoing=True)
    archive.stage_records(account["account_id"], account["generation"], [sent])
    archive.drain_once()
    peer = next(i for i in archive.identities(OWNER) if not i["is_self"])
    archive.link_identity(OWNER, peer["identity_id"], "sample-contact")
    assert len(archive.search(OWNER, contact_ids=["sample-contact"])) == 2


def test_missing_protocol_type_is_not_interpreted_as_revocation(proto):
    message = proto.Message()
    message.protocolMessage.key.id = "ORIGINAL"
    assert (
        normalize_message(
            proto=message,
            chat="15550000001@s.whatsapp.net",
            sender="15550000001@s.whatsapp.net",
            message_id="CONTROL",
            sent_at=1700000000,
            outgoing=False,
            origin=Origin.LIVE,
        )
        is None
    )


def test_web_management_routes_preserve_links_context_and_owner_boundary(database):
    ingest()
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    identity = client.get("/messaging/identities").json()["identities"][0]
    conversation = client.get("/messaging/conversations").json()["conversations"][0]
    link_path = f"/messaging/identities/{identity['identity_id']}/contact"
    assert client.put(link_path, json={"contact_id": "sample-contact"}).status_code == 200
    linked = client.get("/messaging/identities?contact_id=sample-contact").json()["identities"]
    assert linked[0]["contact_name"] == "Sample Contact"
    assert client.put("/messaging/context", json={"context": "personal"}).status_code == 200
    assert (
        client.put(
            "/messaging/context",
            json={"context": "work", "conversation_id": conversation["conversation_id"]},
        ).status_code
        == 200
    )
    result = client.get("/messaging/messages?q=quote").json()["messages"][0]
    assert result["context"] == "work"
    assert client.get(f"/messaging/messages/{result['message_id']}").status_code == 200
    app.dependency_overrides[get_current_user] = lambda: {"email": OTHER}
    assert client.get("/messaging/identities").json() == {"identities": []}
    assert client.put(link_path, json={"contact_id": None}).status_code == 404
    assert client.get(f"/messaging/messages/{result['message_id']}").status_code == 404
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    assert client.put(link_path, json={"contact_id": None}).status_code == 200
    assert client.get("/messaging/identities?contact_id=sample-contact").json() == {
        "identities": []
    }


@pytest.fixture
def telegram_types():
    return pytest.importorskip("telethon.tl.types")


def telegram_record(
    types, *, id=7, user=12, chat=None, body="Telegram project update", edited=False
):
    from telegram_normalization import message_record

    message = types.Message(
        id=id,
        peer_id=chat or types.PeerUser(user),
        from_id=types.PeerUser(user),
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        message=body,
        edit_date=datetime(2026, 1, 2, tzinfo=timezone.utc) if edited else None,
    )
    entity = types.User(id=user, first_name="Telegram Person")
    return message_record(message, 99, entity, entity)


def telegram_ingest(types, **kwargs):
    from messaging_normalization import Provider

    account = archive.account(OWNER, Provider.TELEGRAM)
    if not account.get("account_id"):
        account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    archive.stage_records(
        account["account_id"], account["generation"], [telegram_record(types, **kwargs)]
    )
    archive.drain_once()
    return account


def test_telegram_official_projection_excludes_media_access_credentials(telegram_types):
    from telegram_normalization import message_record

    t = telegram_types
    media = t.MessageMediaDocument(
        document=t.Document(
            id=1,
            access_hash=123456789,
            file_reference=b"private-reference",
            date=datetime.now(timezone.utc),
            mime_type="application/pdf",
            size=123,
            dc_id=2,
            attributes=[t.DocumentAttributeFilename("plan.pdf")],
        )
    )
    message = t.Message(
        id=1,
        peer_id=t.PeerUser(12),
        from_id=t.PeerUser(12),
        date=datetime.now(timezone.utc),
        message="Project plan",
        media=media,
    )
    record = message_record(message, 99, t.User(id=12, first_name="Person"))
    assert record["attachments"] == [{"type": "document", "filename": "plan.pdf", "size": 123}]
    assert "private-reference" not in json.dumps(record)
    assert "123456789" not in json.dumps(record)
    media.ttl_seconds = 30
    assert message_record(message, 99, t.User(id=12)) is None


def test_telegram_and_whatsapp_isolate_management_and_share_ai_retrieval(database, telegram_types):
    from messaging_normalization import Provider
    from tools.handlers.memory import handle_get_message, handle_search_memories

    ingest(body="Project update on WhatsApp")
    telegram_ingest(telegram_types)
    whatsapp = archive.account(OWNER)
    telegram = archive.account(OWNER, Provider.TELEGRAM)
    assert whatsapp["account_id"] != telegram["account_id"]
    hit = archive.search(OWNER, "project", provider=Provider.TELEGRAM)[0]
    assert hit["provider"] == "telegram"
    assert {row["provider"] for row in archive.search(OWNER, "project")} == {"whatsapp", "telegram"}
    identities = archive.identities(OWNER, provider=Provider.TELEGRAM)
    identity = next(i for i in identities if i["external_id"] == "12@telegram.user")
    with pytest.raises(LookupError):
        archive.link_identity(OWNER, identity["identity_id"], "sample-contact")
    archive.link_identity(OWNER, identity["identity_id"], "sample-contact", Provider.TELEGRAM)
    archive.set_context(OWNER, archive.Context.WORK, provider=Provider.TELEGRAM)
    assert archive.account(OWNER)["context"] == "mixed"
    assert archive.account(OWNER, Provider.TELEGRAM)["context"] == "work"
    result = handle_search_memories({"query": "project", "sources": ["message"]}, user_email=OWNER)
    assert {row["provider"] for row in result["results"]} == {"whatsapp", "telegram"}
    assert handle_get_message({"message_id": hit["message_id"]}, user_email=OWNER)["conversation"][
        "messages"
    ]
    assert archive.message_context(OWNER, hit["message_id"], Provider.TELEGRAM)["messages"]
    with pytest.raises(ValueError, match="provider_mismatch"):
        archive.stage_records(
            whatsapp["account_id"], whatsapp["generation"], [telegram_record(telegram_types)]
        )


def test_telegram_history_edit_replay_and_channel_scoped_deletions(database, telegram_types):
    from messaging_normalization import Provider
    from telegram_sync import stage_deletions

    account = telegram_ingest(telegram_types)
    telegram_ingest(telegram_types, body="Revised project update", edited=True)
    telegram_ingest(telegram_types)
    hit = archive.search(OWNER, provider=Provider.TELEGRAM)[0]
    assert hit["body"] == "Revised project update"
    # Same numeric message ID in a megagroup cannot be revoked by chatless updates.
    telegram_ingest(telegram_types, chat=telegram_types.PeerChannel(25))
    stage_deletions(account["account_id"], account["generation"], [7], None)
    archive.drain_once()
    rows = archive.search(OWNER, provider=Provider.TELEGRAM)
    assert next(r for r in rows if r["conversation_external_id"] == "12@telegram.user")["deleted"]
    assert not next(r for r in rows if r["conversation_external_id"] == "25@telegram.channel")[
        "deleted"
    ]
    stage_deletions(account["account_id"], account["generation"], [7], "25@telegram.channel")
    archive.drain_once()
    assert all(r["deleted"] for r in archive.search(OWNER, provider=Provider.TELEGRAM))
    assert all(r["body"] for r in archive.search(OWNER, provider=Provider.TELEGRAM))


def test_telegram_cursors_and_password_challenges_reject_stale_generations(
    database, telegram_types
):
    import time

    import whatsapp_runtime
    from messaging_normalization import Provider
    from telegram_sync import checkpoint, cursor

    account = telegram_ingest(telegram_types)
    checkpoint(account["account_id"], account["generation"], "12@telegram.user", oldest=7, newest=7)
    checkpoint(account["account_id"], account["generation"], "12@telegram.user", oldest=3, newest=8)
    assert cursor(account["account_id"], "12@telegram.user")["oldest_id"] == 3
    archive.set_connection(OWNER, False, Provider.TELEGRAM)
    checkpoint(account["account_id"], account["generation"], "12@telegram.user", newest=999)
    assert cursor(account["account_id"], "12@telegram.user")["newest_id"] == 8
    whatsapp_runtime._PASSWORDS[account["account_id"]] = (
        "challenge",
        account["generation"],
        None,
        time.monotonic() + 60,
    )
    try:
        with pytest.raises(LookupError):
            whatsapp_runtime.submit_password(
                account["account_id"], account["generation"] + 1, "challenge", "secret"
            )
        whatsapp_runtime.submit_password(
            account["account_id"], account["generation"], "challenge", "secret"
        )
        with pytest.raises(LookupError):
            whatsapp_runtime.submit_password(
                account["account_id"], account["generation"], "challenge", "again"
            )
    finally:
        whatsapp_runtime.clear_qr(account["account_id"])
    assert whatsapp_runtime.password_challenge(account["account_id"]) is None


def test_telegram_web_routes_reject_cross_provider_and_owner_access(
    database, telegram_types, monkeypatch
):
    import time

    import whatsapp_runtime

    account = telegram_ingest(telegram_types)
    monkeypatch.setenv("TELEGRAM_API_ID", "123")
    monkeypatch.setenv("TELEGRAM_API_HASH", "a" * 32)
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    status = client.get("/messaging/status?provider=telegram")
    assert status.json()["provider"] == "telegram"
    assert status.json()["messages"] == 1
    assert status.headers["cache-control"] == "no-store"
    assert client.get("/messaging/status?provider=invalid").status_code == 422
    hit = client.get("/messaging/messages?provider=telegram").json()["messages"][0]
    assert client.get(f"/messaging/messages/{hit['message_id']}").status_code == 404
    assert (
        client.get(f"/messaging/messages/{hit['message_id']}?provider=telegram").status_code == 200
    )
    whatsapp_runtime._PASSWORDS[account["account_id"]] = (
        "challenge",
        account["generation"],
        None,
        time.monotonic() + 60,
    )
    try:
        payload = {"challenge": "challenge", "password": "temporary-secret"}
        app.dependency_overrides[get_current_user] = lambda: {"email": OTHER}
        assert client.post("/messaging/telegram/password", json=payload).status_code == 409
        app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
        response = client.post("/messaging/telegram/password", json=payload)
        assert response.status_code == 200
        assert "secret" not in response.text
        assert (
            client.get("/messaging/status?provider=telegram").json()["password_challenge"]
            == "challenge"
        )
    finally:
        whatsapp_runtime.clear_qr(account["account_id"])


@pytest.mark.asyncio
async def test_telegram_qr_rotation_password_retry_and_session_reuse(telegram_types):
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError

    from messaging_normalization import ConnectionState
    from telegram_native import authorize

    logins = [
        SimpleNamespace(
            url="tg://login?token=first",
            expires=datetime.now(timezone.utc) + timedelta(seconds=30),
            wait=AsyncMock(side_effect=asyncio.TimeoutError),
        ),
        SimpleNamespace(
            url="tg://login?token=second",
            expires=datetime.now(timezone.utc) + timedelta(seconds=30),
            wait=AsyncMock(side_effect=SessionPasswordNeededError(None)),
        ),
    ]
    client = SimpleNamespace(
        is_user_authorized=AsyncMock(return_value=False),
        qr_login=AsyncMock(side_effect=logins),
        sign_in=AsyncMock(side_effect=[PasswordHashInvalidError(None), True]),
    )

    class Pipe:
        def __init__(self):
            self.events = []
            self.challenge = None
            self.inputs = ["wrong", "correct"]

        def send(self, value):
            self.events.append(value)
            if value["kind"] == "password_required":
                self.challenge = value["challenge"]

        def poll(self):
            return bool(self.inputs)

        def recv(self):
            return {"challenge": self.challenge, "password": self.inputs.pop(0)}

    pipe = Pipe()
    state = AsyncMock()
    await authorize(client, pipe, state)
    assert [e["code"] for e in pipe.events if e["kind"] == "qr"] == [
        "tg://login?token=first",
        "tg://login?token=second",
    ]
    assert "correct" not in json.dumps(pipe.events)
    state.assert_any_await(ConnectionState.PASSWORD_REQUIRED, "password_incorrect")
    assert pipe.events[-1]["kind"] == "clear_password"
    client.is_user_authorized.return_value = True
    await authorize(client, pipe, state)
    assert client.qr_login.await_count == 2


@pytest.mark.asyncio
async def test_telegram_history_checkpoint_never_skips_failed_page(
    database, telegram_types, monkeypatch
):
    from unittest.mock import AsyncMock

    from messaging_normalization import Provider
    from telegram_native import sync_dialog
    from telegram_sync import cursor

    t = telegram_types
    account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    messages = [
        t.Message(
            id=i,
            peer_id=t.PeerUser(12),
            from_id=t.PeerUser(12),
            date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            message=f"Page message {i}",
        )
        for i in (10, 9)
    ]
    client = SimpleNamespace(get_messages=AsyncMock(return_value=messages))
    dialog = SimpleNamespace(entity=t.User(id=12, first_name="Person"))
    original_stage = archive.stage_records

    def fail(*_args):
        raise RuntimeError("temporary_storage_failure")

    monkeypatch.setattr(archive, "stage_records", fail)
    with pytest.raises(RuntimeError, match="temporary_storage_failure"):
        await sync_dialog(client, dialog, 99, account["account_id"], account["generation"])
    assert cursor(account["account_id"], "12@telegram.user")["newest_id"] == 0
    monkeypatch.setattr(archive, "stage_records", original_stage)
    client.get_messages.side_effect = [messages, []]
    await sync_dialog(client, dialog, 99, account["account_id"], account["generation"])
    archive.drain_once()
    saved = cursor(account["account_id"], "12@telegram.user")
    assert saved["newest_id"] == 10 and saved["oldest_id"] == 9 and saved["backfill_done"]
    assert len(archive.search(OWNER, provider=Provider.TELEGRAM)) == 2


def test_telegram_channel_and_megagroup_kinds_and_disappearing_content(telegram_types):
    from telegram_normalization import message_record, supported_chat

    t = telegram_types
    broadcast = t.Channel(
        id=1,
        title="News",
        photo=t.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc),
        broadcast=True,
    )
    group = t.Channel(
        id=2,
        title="Team",
        photo=t.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc),
        megagroup=True,
    )
    assert supported_chat(broadcast)
    assert supported_chat(group)
    message = t.Message(
        id=1,
        peer_id=t.PeerChannel(2),
        from_id=t.PeerUser(12),
        date=datetime.now(timezone.utc),
        message="Group update",
    )
    assert message_record(message, 99, group)["chat"] == "2@telegram.channel"
    assert message_record(message, 99, broadcast)["conversation_kind"] == "channel"
    assert message_record(message, 99, group)["conversation_kind"] == "group"
    message.ttl_period = 30
    assert message_record(message, 99, group) is None


def test_history_cutoff_uses_calendar_months_and_utc():
    from datetime import timedelta

    from messaging_history import history_cutoff

    assert history_cutoff(datetime(2026, 10, 31, 12, tzinfo=timezone.utc)) == datetime(
        2026, 4, 30, 12, tzinfo=timezone.utc
    )
    assert history_cutoff(datetime(2024, 8, 31, tzinfo=timezone.utc)) == datetime(
        2024, 2, 29, tzinfo=timezone.utc
    )
    assert history_cutoff(
        datetime(2026, 10, 18, 14, tzinfo=timezone(timedelta(hours=2)))
    ) == datetime(2026, 4, 18, 12, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="missing_timezone"):
        history_cutoff(datetime(2026, 10, 18))


def test_whatsapp_history_cutoff_filters_unsorted_messages_and_keeps_boundary(proto):
    cutoff = datetime(2026, 4, 18, tzinfo=timezone.utc)
    history = proto.HistorySync()
    conversation = history.conversations.add(id="15550000001@s.whatsapp.net")
    for id, time in [
        ("older", cutoff.timestamp() - 1),
        ("boundary", cutoff.timestamp()),
        ("newer", cutoff.timestamp() + 1),
    ]:
        message = conversation.messages.add().message
        message.key.id = id
        message.messageTimestamp = int(time)
        message.message.conversation = id
    records = list(history_records(history, "15550000000@s.whatsapp.net", cutoff=cutoff))
    assert [record["id"] for record in records] == ["boundary", "newer"]


@pytest.mark.parametrize("provider", ["whatsapp", "telegram"])
def test_shared_staging_cutoff_uses_original_date_preserves_live_and_existing_archive(
    database, telegram_types, monkeypatch, provider
):
    import messaging_history
    from messaging_normalization import Provider

    monkeypatch.setattr(
        messaging_history, "_utc_now", lambda: datetime(2026, 10, 18, tzinfo=timezone.utc)
    )
    selected = Provider(provider)
    account = archive.set_connection(OWNER, True, selected)
    template = record() if selected == Provider.WHATSAPP else telegram_record(telegram_types)
    historical = {
        **template,
        "origin": "history",
        "id": "100",
        "sent_at": "2026-04-18T00:00:00+00:00",
        "effective_at": "2026-04-18T00:00:00+00:00",
    }
    old_edit = {
        **historical,
        "kind": "edit",
        "id": "101",
        "sent_at": "2026-04-17T23:59:59+00:00",
        "effective_at": "2026-10-18T00:00:00+00:00",
    }
    assert (
        archive.stage_records(account["account_id"], account["generation"], [historical, old_edit])
        == 1
    )
    archive.drain_once()
    assert len(archive.search(OWNER, provider=selected)) == 1
    old_live = {
        **old_edit,
        "kind": "message",
        "origin": "live",
        "body": "Already captured evidence",
    }
    assert archive.stage_records(account["account_id"], account["generation"], [old_live]) == 1
    archive.drain_once()
    assert archive.stage_records(account["account_id"], account["generation"], [old_edit]) == 0
    assert len(archive.search(OWNER, provider=selected)) == 2
    assert (
        archive.search(OWNER, "captured", provider=selected)[0]["body"]
        == "Already captured evidence"
    )


def test_pending_history_outside_cutoff_is_acknowledged_without_archive_insert(
    database, monkeypatch
):
    from psycopg.types.json import Jsonb

    import messaging_history

    account = archive.set_connection(OWNER, True)
    pending = record(origin="history", time="2026-01-01T00:00:00+00:00")
    # Simulate accepted history already queued before this cutoff was deployed.
    with database() as conn:
        conn.execute(
            "INSERT INTO messaging_inbox(account_id, generation, record_hash, payload) VALUES (%s, %s, %s, %s)",
            (account["account_id"], account["generation"], "pre-cutoff", Jsonb(pending)),
        )
    monkeypatch.setattr(
        messaging_history, "_utc_now", lambda: datetime(2026, 10, 18, tzinfo=timezone.utc)
    )
    assert archive.drain_once() == 1
    assert archive.search(OWNER) == []
    assert archive.counts(OWNER)["pending"] == 0
    with database() as conn:
        row = conn.execute("SELECT payload, attempts, processed_at FROM messaging_inbox").fetchone()
        assert row["payload"] == {} and row["attempts"] == 0 and row["processed_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_cursor", [False, True])
async def test_telegram_history_stops_at_six_month_boundary(
    database, telegram_types, monkeypatch, existing_cursor
):
    from unittest.mock import AsyncMock

    import messaging_history
    from messaging_normalization import Provider
    from telegram_native import sync_dialog
    from telegram_sync import checkpoint, cursor

    monkeypatch.setattr(
        messaging_history, "_utc_now", lambda: datetime(2026, 10, 18, tzinfo=timezone.utc)
    )
    t = telegram_types
    account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    cutoff = messaging_history.history_cutoff()
    old = t.Message(
        id=8,
        peer_id=t.PeerUser(12),
        from_id=t.PeerUser(12),
        date=cutoff.replace(day=17),
        message="Too old",
    )
    boundary = t.Message(
        id=9, peer_id=t.PeerUser(12), from_id=t.PeerUser(12), date=cutoff, message="At boundary"
    )
    newer = t.Message(
        id=10,
        peer_id=t.PeerUser(12),
        from_id=t.PeerUser(12),
        date=cutoff.replace(day=19),
        message="Newer",
    )
    old.get_sender = AsyncMock(
        side_effect=AssertionError("old history must be skipped before sender lookup")
    )
    dialog = SimpleNamespace(entity=t.User(id=12, first_name="Person"))
    if existing_cursor:
        checkpoint(
            account["account_id"], account["generation"], "12@telegram.user", oldest=10, newest=10
        )

    async def no_new_messages(*_args, **_kwargs):
        if False:
            yield None

    client = SimpleNamespace(
        get_messages=AsyncMock(
            side_effect=[[newer], [boundary, old]] if existing_cursor else [[newer, boundary, old]]
        ),
        iter_messages=no_new_messages,
    )
    await sync_dialog(client, dialog, 99, account["account_id"], account["generation"])
    archive.drain_once()
    saved = cursor(account["account_id"], "12@telegram.user")
    assert saved["backfill_done"] is True
    assert len(archive.search(OWNER, provider=Provider.TELEGRAM)) == 2
    assert client.get_messages.await_count == (2 if existing_cursor else 1)
    # A subsequent pass may reconcile recent messages, but must not fetch an older page.
    client.get_messages.reset_mock(side_effect=True)
    client.get_messages.return_value = [newer]
    await sync_dialog(client, dialog, 99, account["account_id"], account["generation"])
    assert client.get_messages.await_count == 1
    assert "offset_id" not in client.get_messages.call_args.kwargs


def whatsapp_history_proto(proto, entries, *, chat="15550000001@s.whatsapp.net", terminal=None):
    history = proto.HistorySync(syncType=6)
    conversation = history.conversations.add(id=chat)
    if terminal is not None:
        conversation.endOfHistoryTransferType = terminal
    for id, time in entries:
        message = conversation.messages.add().message
        message.key.id = id
        message.messageTimestamp = int(datetime.fromisoformat(time).timestamp())
        message.message.conversation = f"History {id}"
    return history


def history_due(database, account_id):
    with database() as conn:
        conn.execute(
            "UPDATE whatsapp_history_cursors SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE account_id = %s",
            (account_id,),
        )


@pytest.mark.parametrize("initial_kind", ["message", "edit"])
def test_whatsapp_history_claim_seeds_existing_archive_and_bounds_retries(database, initial_kind):
    import whatsapp_history as history

    account = ingest(kind=initial_kind)
    first = history.claim_request(account["account_id"], account["generation"])
    assert first["oldest_message_id"] == "ABC"
    assert first["oldest_timestamp_ms"] == 1767268800000
    history.finish_send(account["account_id"], account["generation"], first, "request-one")
    assert history.claim_request(account["account_id"], account["generation"]) is None
    for _ in range(2):
        history_due(database, account["account_id"])
        assert history.claim_request(account["account_id"], account["generation"])
    history_due(database, account["account_id"])
    assert history.claim_request(account["account_id"], account["generation"]) is None
    assert history.counts(OWNER) == {"history_pending": 0, "history_stalled": 1}
    with database() as conn, conn.cursor() as cur:
        assert history.cursor_progress(cur, OWNER) == {"stalled.send_unconfirmed": 1}
    assert history.counts(OTHER) == {"history_pending": 0, "history_stalled": 0}
    history.retry(OTHER)
    assert history.counts(OWNER)["history_stalled"] == 1
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    assert client.get("/messaging/status").json()["history_stalled"] == 1
    assert client.post("/messaging/retry").status_code == 200
    assert client.get("/messaging/status").json()["history_stalled"] == 0
    assert history.claim_request(account["account_id"], account["generation"])


def test_pause_whatsapp_backfill_preserves_cursors_and_live_ingestion(database):
    import whatsapp_history as history

    account = ingest()
    peer = ingest(OTHER)
    account_id, generation = account["account_id"], account["generation"]
    request = history.claim_request(account_id, generation)
    assert history.finish_send(account_id, generation, request, "fixture-receipt")

    def cursor():
        with database() as conn:
            return conn.execute(
                "SELECT * FROM whatsapp_history_cursors WHERE account_id=%s", (account_id,)
            ).fetchone()

    with database() as conn:
        conn.execute(
            """UPDATE whatsapp_history_cursors SET state='stalled', reason='empty_response'
               WHERE account_id=%s""", (account_id,)
        )
    saved = cursor()
    assert history.counts(OWNER)["history_stalled"] == 1

    app = FastAPI()
    app.include_router(create_messaging_router())
    client = TestClient(app)
    endpoint = "/messaging/whatsapp/backfill"
    assert client.put(endpoint, json={"paused": True}).status_code == 401
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    assert client.put(endpoint, json={"paused": True}).json() == {"paused": True}
    status = client.get("/messaging/status").json()
    assert status["enabled"] and status["history_backfill_paused"]
    assert status["history_pending"] == status["history_stalled"] == 0
    assert archive.account(OWNER)["generation"] == generation

    assert history.claim_request(account_id, generation) is None
    assert client.post("/messaging/retry").status_code == 200
    assert cursor() == saved
    assert history.claim_request(peer["account_id"], peer["generation"])
    ingest(id="LIVE", body="A new message while paused")
    assert archive.search(OWNER, "while paused")

    assert client.put(endpoint, json={"paused": False}).json() == {"paused": False}
    assert client.get("/messaging/status").json()["history_stalled"] == 1
    assert cursor() == saved
    assert client.post("/messaging/retry").status_code == 200
    assert history.claim_request(account_id, generation)


@pytest.mark.parametrize("send_id,reason", [(None, "request_failed"), ("sent", "response_timeout")])
def test_whatsapp_stall_reason_survives_until_retry_log(database, caplog, send_id, reason):
    import whatsapp_history as history

    account = ingest()
    account_id, generation = account["account_id"], account["generation"]
    for _ in range(history.MAX_ATTEMPTS):
        request = history.claim_request(account_id, generation)
        history.finish_send(account_id, generation, request, send_id)
        history_due(database, account_id)
    assert history.claim_request(account_id, generation) is None
    with database() as conn, conn.cursor() as cur:
        assert history.cursor_progress(cur, OWNER) == {"stalled." + reason: 1}
        assert history.cursor_progress(cur, OTHER) == {}
    with caplog.at_level("INFO"):
        history.retry(OWNER)
    assert f"cursors=1 previous_reasons={{'{reason}': 1}}" in caplog.text
    assert request["external_chat_id"] not in caplog.text


def test_whatsapp_history_advances_only_after_capture_and_deduplicates_pages(
    database, proto, monkeypatch
):
    import whatsapp_history as history

    account = ingest()
    first = history.claim_request(account["account_id"], account["generation"])
    chunk = whatsapp_history_proto(proto, [("older", "2025-12-01T00:00:00+00:00")])
    original_stage = archive.stage_records

    def fail(*_args, **_kwargs):
        raise RuntimeError("database_unavailable")

    monkeypatch.setattr(archive, "stage_records", fail)
    with pytest.raises(RuntimeError):
        history.capture_history(
            account["account_id"], account["generation"], chunk, "15550000000@s.whatsapp.net"
        )
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["oldest_message_id"] == "ABC" and row["state"] == "waiting"
    monkeypatch.setattr(archive, "stage_records", original_stage)
    assert history.capture_history(
        account["account_id"], account["generation"], chunk, "15550000000@s.whatsapp.net"
    ) == 1
    history_due(database, account["account_id"])
    second = history.claim_request(account["account_id"], account["generation"])
    assert second["oldest_message_id"] == "older"
    # A late sender completion from the previous request cannot overwrite progress.
    history.finish_send(account["account_id"], account["generation"], first, None)
    assert history.capture_history(
        account["account_id"], account["generation"], chunk, "15550000000@s.whatsapp.net"
    ) == 0
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["state"] == "waiting" and row["request_token"] == second["request_token"]
        assert row["attempts"] == 1
    archive.drain_once()
    assert len(archive.search(OWNER)) == 2


def test_whatsapp_history_same_second_cursor_progress_and_cutoff(database, proto):
    import whatsapp_history as history

    account = ingest()
    history.claim_request(account["account_id"], account["generation"])
    chunk = whatsapp_history_proto(
        proto, [("ABC", "2026-01-01T12:00:00+00:00"), ("same-second", "2026-01-01T12:00:00+00:00")]
    )
    history.capture_history(
        account["account_id"], account["generation"], chunk, "15550000000@s.whatsapp.net"
    )
    with database() as conn:
        assert (
            conn.execute("SELECT oldest_message_id FROM whatsapp_history_cursors").fetchone()[
                "oldest_message_id"
            ]
            == "same-second"
        )
    boundary = whatsapp_history_proto(proto, [("at-cutoff", "2025-07-15T00:00:00+00:00")])
    history.capture_history(
        account["account_id"], account["generation"], boundary, "15550000000@s.whatsapp.net"
    )
    assert history.counts(OWNER)["history_pending"] == 1
    old = whatsapp_history_proto(proto, [("too-old", "2025-07-14T23:59:59+00:00")])
    history.capture_history(
        account["account_id"], account["generation"], old, "15550000000@s.whatsapp.net"
    )
    archive.drain_once()
    assert history.claim_request(account["account_id"], account["generation"]) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["state"] == "complete" and row["reason"] == "cutoff_reached"
    assert not any(row["body"] == "History too-old" for row in archive.search(OWNER))


def test_whatsapp_history_reports_why_waiting_cursors_did_not_advance(database, proto):
    from collections import Counter

    import whatsapp_history as history

    account = ingest()
    account_id, generation = account["account_id"], account["generation"]
    request = history.claim_request(account_id, generation)
    stats = Counter()
    traces = []
    history.capture_history(
        account_id, generation, proto.HistorySync(syncType=5), "15550000000@s.whatsapp.net", outcomes=stats,
    )
    blank = whatsapp_history_proto(proto, [])
    blank.conversations[0].endOfHistoryTransfer = True
    history.capture_history(account_id, generation, blank, "15550000000@s.whatsapp.net", outcomes=stats, traces=traces)
    with database() as conn:
        row = conn.execute("""SELECT state,reason,next_attempt_at<=NOW()+interval '10 seconds' AS shortened
                              FROM whatsapp_history_cursors""").fetchone()
        assert dict(row) == {"state": "waiting", "reason": "empty_response", "shortened": True}
    assert traces == [{
        "kind": "history_attempt", "stage": "matched_chat_chunk", "attempt_ref": history._attempt_ref(request["request_token"]),
        "attempt": 1, "session": "absent", "sync_type": "on_demand", "messages": 0, "anchors": 0, "missing_message_id": 0,
        "missing_timestamp": 0, "transfer": "missing", "end_flag": True, "advanced": False,
    }]
    assert request["request_token"] not in repr(traces) and request["external_chat_id"] not in repr(traces)
    duplicate = whatsapp_history_proto(proto, [("ABC", "2026-01-01T12:00:00+00:00")])
    assert history.capture_history(
        account_id, generation, duplicate, "15550000000@s.whatsapp.net", outcomes=stats,
    ) == 0
    older = whatsapp_history_proto(proto, [("older", "2025-12-01T00:00:00+00:00")])
    assert history.capture_history(
        account_id, generation, older, "15550000000@s.whatsapp.net", outcomes=stats,
    ) == 1
    assert stats["chunks_non_blocking_data"] == stats["chunks_without_conversations"] == 1
    assert stats["chunks_on_demand"] == stats["waiting_conversations_matched"] == 3
    assert stats["waiting_conversations_without_anchors"] == stats["waiting_conversations_without_new_anchors"] == 1
    assert stats["waiting_page_same"] == stats["waiting_page_older"] == 1
    assert stats["waiting_conversations_advanced"] == 1 and stats["accepted_inbox_projections"] == 2
    assert "15550000001" not in repr(stats) and "ABC" not in repr(stats)


@pytest.mark.parametrize("terminal, expected", [(1, "complete"), (2, "waiting"), (3, "stalled")])
def test_whatsapp_history_empty_response_distinguishes_source_end_and_no_access(
    database, proto, terminal, expected
):
    import whatsapp_history as history

    account = ingest()
    history.claim_request(account["account_id"], account["generation"])
    chunk = whatsapp_history_proto(proto, [], terminal=terminal)
    history.capture_history(
        account["account_id"], account["generation"], chunk, "15550000000@s.whatsapp.net"
    )
    with database() as conn:
        assert (
            conn.execute("SELECT state FROM whatsapp_history_cursors").fetchone()["state"]
            == expected
        )


def test_whatsapp_history_rejects_stale_callbacks_and_telegram_accounts(database, proto):
    import whatsapp_history as history
    from messaging_normalization import Provider

    account = ingest()
    first = history.claim_request(account["account_id"], account["generation"])
    stopped = archive.set_connection(OWNER, False)
    history.finish_send(account["account_id"], account["generation"], first, "late")
    chunk = whatsapp_history_proto(proto, [("older", "2025-12-01T00:00:00+00:00")])
    history.observe_history(account["account_id"], account["generation"], chunk)
    assert history.claim_request(stopped["account_id"], stopped["generation"]) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["oldest_message_id"] == "ABC" and row["request_id"] is None
    telegram = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    assert history.claim_request(telegram["account_id"], telegram["generation"]) is None


@pytest.mark.asyncio
async def test_whatsapp_requester_invokes_bound_method_with_cursor_and_safe_failure_retry(
    database, monkeypatch
):
    from unittest.mock import AsyncMock

    pytest.importorskip("tryx")
    import whatsapp_history as history

    account = ingest()
    method = AsyncMock(return_value="request-id")
    client = SimpleNamespace(advanced=SimpleNamespace(fetch_message_history=method))
    stages = []
    traces = []
    assert await history.request_once(
        client, account["account_id"], account["generation"], on_progress=stages.append, on_trace=traces.append
    )
    assert traces[0]["timestamp_unit"] == "seconds" and traces[0]["send_receipt"]
    assert "15550000001" not in repr(traces) and "request-id" not in repr(traces)
    assert stages == ["history_claim", "history_send", "history_sent", "history_save_receipt", "history_receipt_saved"]
    args = method.call_args.args
    assert str(args[0].user) == "15550000001" and str(args[0].server) == "s.whatsapp.net"
    assert args[1:] == ("ABC", False, 1767268800, 100)
    history_due(database, account["account_id"])
    method.side_effect = RuntimeError("private protocol error")
    stages.clear()
    with pytest.raises(RuntimeError):
        await history.request_once(client, account["account_id"], account["generation"], on_progress=stages.append)
    assert stages == [
        "history_claim", "history_send", "history_no_send_receipt", "history_save_receipt", "history_receipt_saved",
    ]
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["state"] == "ready" and row["reason"] == "request_failed"
        assert "private" not in json.dumps(row, default=str)
    assert history.claim_request(account["account_id"], account["generation"]) is None


def test_whatsapp_archive_logs_safe_apply_reason_without_dropping_inbox_row(database, monkeypatch, caplog):
    from psycopg.errors import UndefinedColumn

    account = archive.set_connection(OWNER, True)
    assert archive.stage_records(account["account_id"], account["generation"], [record()]) == 1

    def reject(*_args):
        raise UndefinedColumn("private query and message")

    monkeypatch.setattr(archive, "_apply", reject)
    assert archive.drain_once() == 1
    with database() as conn:
        row = conn.execute("SELECT attempts,processed_at FROM messaging_inbox WHERE account_id=%s",
                           (account["account_id"],)).fetchone()
    assert row == {"attempts": 1, "processed_at": None}
    assert "archive_apply_failed provider=whatsapp count=1 category=ProgrammingError" in caplog.text
    assert "sqlstate=42703" in caplog.text and "private query" not in caplog.text


@pytest.mark.parametrize('provider', ['whatsapp', 'telegram'])
def test_mobile_identity_management_search_link_move_and_unlink(database, telegram_types, provider):
    from messaging_normalization import Provider

    source = Provider(provider)
    if provider == 'telegram':
        telegram_ingest(telegram_types)
    else:
        ingest()
    identity = next(row for row in archive.identities(OWNER, provider=source) if not row['is_self'])
    with database() as conn:
        conn.execute("INSERT INTO contacts VALUES ('second-contact', 'Second Contact', ARRAY[]::text[])")
        conn.execute("UPDATE messaging_identities SET source_username='unique_handle' WHERE external_id=%s",
                     (identity['external_id'],))
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {'email': OWNER}
    client = TestClient(app)
    base = '/mobile/messaging/identities'
    params = {'provider': provider, 'q': 'UNIQUE_HANDLE', 'limit': 1}
    found = client.get(base, params=params).json()['identities']
    assert [row['identity_id'] for row in found] == [identity['identity_id']]
    expected_url = ('https://t.me/unique_handle' if provider == 'telegram'
                    else 'https://wa.me/15550000001')
    assert found[0]['source_link']['url'] == expected_url
    assert found[0]['source_link']['target'] == 'conversation'
    assert client.get(base, params={**params, 'offset': 1}).json()['identities'] == []
    assert client.get(base, params={**params, 'q': '%_'}).json()['identities'] == []
    path = f"{base}/{identity['identity_id']}/contact?provider={provider}"
    other_provider = 'whatsapp' if provider == 'telegram' else 'telegram'
    assert client.put(path.replace(f'provider={provider}', f'provider={other_provider}'),
                      json={'contact_id': 'sample-contact'}).status_code == 404
    assert client.put(path, json={'contact_id': 'missing-contact'}).status_code == 404
    assert client.put(path, json={'contact_id': 'sample-contact',
                                  'expected_contact_id': None}).status_code == 200
    linked = client.get(base, params={'provider': provider, 'contact_id': 'sample-contact'}).json()['identities']
    assert [row['identity_id'] for row in linked] == [identity['identity_id']]
    assert linked[0]['source_link']['url'] == expected_url
    assert client.put(path, json={'contact_id': 'second-contact',
                                  'expected_contact_id': None}).status_code == 409
    assert client.put(path, json={'contact_id': 'second-contact',
                                  'expected_contact_id': 'sample-contact'}).status_code == 200
    assert client.put(path, json={'contact_id': None,
                                  'expected_contact_id': 'sample-contact'}).status_code == 409
    assert client.put(path, json={'contact_id': None,
                                  'expected_contact_id': 'second-contact'}).status_code == 200
    app.dependency_overrides[get_current_user] = lambda: {'email': OTHER}
    assert client.get(base, params=params).json()['identities'] == []
    assert client.put(path, json={'contact_id': 'sample-contact'}).status_code == 404
    app.dependency_overrides[get_current_user] = lambda: {"email": None}
    assert client.get(base).status_code == 401
    with database() as conn:
        assert conn.execute('SELECT count(*) AS count FROM messaging_identity_links WHERE identity_id=%s',
                            (identity['identity_id'],)).fetchone()['count'] == 3


def test_mobile_identity_search_paginates_equal_names_without_losing_links(database):
    for index in range(4):
        ingest(sender=f'1555000001{index}@s.whatsapp.net', id=f'PERSON-{index}')
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {'email': OWNER}
    client = TestClient(app)
    params = {'q': 'Sample Contact', 'limit': 2}
    first = client.get('/mobile/messaging/identities', params=params).json()['identities']
    second = client.get('/mobile/messaging/identities', params={**params, 'offset': 2}).json()['identities']
    assert len(first) == len(second) == 2
    assert len({row['identity_id'] for row in first + second}) == 4
    assert client.get('/mobile/messaging/identities', params={'limit': 501}).status_code == 422
    assert client.get('/mobile/messaging/identities', params={'offset': -1}).status_code == 422


def test_verified_whatsapp_aliases_preserve_messages_and_manage_links_atomically(database):
    from messaging_identity import observe_mappings

    lid = '900000000001@lid'
    pn = '15550000001@s.whatsapp.net'
    account = ingest()
    ingest(chat=lid, sender=lid, id='LID-MESSAGE')
    before = archive.identities(OWNER)
    assert len(before) == 2
    lid_row = next(row for row in before if row['external_id'] == lid)
    pn_row = next(row for row in before if row['external_id'] == pn)
    archive.link_identity(OWNER, lid_row['identity_id'], 'sample-contact')
    with database() as conn:
        original_messages = conn.execute('SELECT message_id,sender_identity_id,conversation_id FROM messaging_messages ORDER BY message_id').fetchall()
    observe_mappings(account['account_id'], account['generation'], [{'lid': lid, 'phone': pn}])
    merged = archive.identities(OWNER, 'sample-contact')
    assert len(merged) == 1
    assert merged[0]['identity_id'] == pn_row['identity_id']
    assert {row['external_id'] for row in merged[0]['source_identities']} == {lid, pn}
    assert merged[0]['source_link']['url'] == 'https://wa.me/15550000001'
    lightweight = archive.identities(OWNER, 'sample-contact', include_recent_message=False)
    assert len(lightweight) == 1
    assert lightweight[0]['identity_id'] == merged[0]['identity_id']
    assert lightweight[0]['source_identities'] == merged[0]['source_identities']
    assert 'recent_message' not in lightweight[0]
    assert len(archive.identities(OWNER, query=lid.split('@')[0], limit=1)) == 1
    assert archive.identities(OWNER, limit=1, offset=1) == []
    assert archive.identities(OTHER) == []
    # Old identity refs still work, but apply to the complete verified account.
    archive.link_identity(OWNER, lid_row['identity_id'], None,
                          expected_contact_id='sample-contact', require_unchanged=True)
    with database() as conn:
        assert all(row['contact_id'] is None for row in conn.execute('SELECT contact_id FROM messaging_identities'))
        assert conn.execute('SELECT message_id,sender_identity_id,conversation_id FROM messaging_messages ORDER BY message_id').fetchall() == original_messages
    archive.link_identity(OWNER, merged[0]['identity_id'], 'sample-contact',
                          expected_contact_id=None, require_unchanged=True)
    assert len(archive.search(OWNER, contact_ids=['sample-contact'])) == 2
    with pytest.raises(ValueError, match='link_changed'):
        archive.link_identity(OWNER, lid_row['identity_id'], None,
                              expected_contact_id=None, require_unchanged=True)
    with database() as conn:
        assert {row['contact_id'] for row in conn.execute('SELECT contact_id FROM messaging_identities')} == {'sample-contact'}


def test_mapping_conflicts_and_manual_contact_conflicts_are_never_silently_merged(database):
    from messaging_identity import observe_mappings

    lid = '900000000001@lid'
    pn = '15550000001@s.whatsapp.net'
    account = ingest()
    ingest(chat=lid, sender=lid, id='LID-MESSAGE')
    with database() as conn:
        conn.execute("INSERT INTO contacts VALUES ('second', 'Second Contact', ARRAY[]::text[])")
    for row in archive.identities(OWNER):
        archive.link_identity(OWNER, row['identity_id'], 'second' if row['external_id'] == lid else 'sample-contact')
    observe_mappings(account['account_id'], account['generation'], [{'lid': lid, 'phone': pn}])
    assert len(archive.identities(OWNER)) == 2
    with database() as conn:
        assert {row['contact_id'] for row in conn.execute('SELECT contact_id FROM messaging_identities')} == {'second', 'sample-contact'}
    lid_row = next(row for row in archive.identities(OWNER) if row['external_id'] == lid)
    archive.link_identity(OWNER, lid_row['identity_id'], 'sample-contact', expected_contact_id='second', require_unchanged=True)
    assert len(archive.identities(OWNER)) == 1
    # A contradictory provider mapping disables grouping, retaining both proofs.
    observe_mappings(account['account_id'], account['generation'], [{'lid': lid, 'phone': '15550000002@s.whatsapp.net'}])
    assert len(archive.identities(OWNER)) == 2
    with database() as conn:
        assert all(row['conflicted'] for row in conn.execute('SELECT conflicted FROM messaging_identity_mappings'))
    # Stopped generations cannot insert new mappings.
    archive.set_connection(OWNER, False)
    observe_mappings(account['account_id'], account['generation'], [{'lid': '900000000002@lid', 'phone': pn}])
    with database() as conn:
        assert conn.execute('SELECT count(*) AS n FROM messaging_identity_mappings').fetchone()['n'] == 2


def test_telegram_group_profiles_refresh_without_reimport_and_partial_entities_do_not_erase(database, telegram_types):
    from messaging_normalization import Provider
    from telegram_normalization import message_record

    t = telegram_types
    chat = t.Chat(id=500, title='Team', photo=t.ChatPhotoEmpty(), participants_count=2,
                  date=datetime(2026, 1, 1, tzinfo=timezone.utc), version=1)
    message = t.Message(id=1, peer_id=t.PeerChat(500), from_id=t.PeerUser(12),
                        date=datetime(2026, 1, 1, tzinfo=timezone.utc), message='Group update')
    sender = t.User(id=12, first_name='Person', username='first_handle', phone='15550000001')
    account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    def capture(entity):
        item = message_record(message, 99, chat, entity)
        archive.stage_records(account['account_id'], account['generation'], [item])
        archive.drain_once()
    capture(sender)
    row = archive.identities(OWNER, provider=Provider.TELEGRAM)[0]
    assert row['source_link']['url'] == 'https://t.me/first_handle'
    assert row['external_id'] == '12@telegram.user'
    sender.username = 'changed_handle'
    capture(sender)
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_link']['url'] == 'https://t.me/changed_handle'
    capture(t.User(id=12, first_name='Person', min=True))
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_username'] == 'changed_handle'
    # A full, current profile can remove a username; phone is the fallback.
    sender.username = None
    capture(sender)
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_link']['url'] == 'https://t.me/+15550000001'
    sender.phone = None
    capture(sender)
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_link'] is None
    with database() as conn:
        assert conn.execute('SELECT count(*) AS n FROM messaging_messages').fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM messaging_revisions').fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM messaging_inbox').fetchone()['n'] == 1


@pytest.mark.asyncio
async def test_existing_telegram_group_people_are_refreshed_with_generation_checks(database, telegram_types):
    from messaging_identity import refresh_telegram_profiles
    from messaging_normalization import Provider

    account = telegram_ingest(telegram_types, chat=telegram_types.PeerChat(500))
    # This person was archived before participant profile capture existed.
    peer = next(row for row in archive.identities(OWNER, provider=Provider.TELEGRAM) if row['external_id'] == '12@telegram.user')
    with database() as conn:
        conn.execute('UPDATE messaging_identities SET profile_observed_at=NULL, profile_next_refresh_at=NULL WHERE identity_id=%s',
                     (peer['identity_id'],))
    class Client:
        async def get_entity(self, user):
            assert user.user_id == 12
            return telegram_types.User(id=12, first_name='Person', username='recovered_handle')
    await refresh_telegram_profiles(Client(), account['account_id'], account['generation'])
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_link']['url'] == 'https://t.me/recovered_handle'
    with database() as conn:
        assert conn.execute('SELECT count(*) AS n FROM messaging_messages').fetchone()['n'] == 1
        conn.execute('UPDATE messaging_identities SET profile_next_refresh_at=NULL WHERE identity_id=%s', (peer['identity_id'],))
    class DisconnectedClient:
        async def get_entity(self, user):
            archive.set_connection(OWNER, False, Provider.TELEGRAM)
            return telegram_types.User(id=12, first_name='Person', username='stale_handle')
    await refresh_telegram_profiles(DisconnectedClient(), account['account_id'], account['generation'])
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_username'] == 'recovered_handle'


def test_profile_migration_backfills_existing_direct_metadata_and_preserves_ids(database):
    from messaging_normalization import Provider

    account = archive.set_connection(OWNER, True, Provider.TELEGRAM)
    item = record(sender='12@telegram.user', chat='12@telegram.user')
    item.update(self_jid='99@telegram.user', source_username='old_handle', source_phone='+15550000001', source_metadata_known=True)
    archive.stage_records(account['account_id'], account['generation'], [item])
    archive.drain_once()
    with database() as conn:
        before = conn.execute('SELECT message_id,sender_identity_id FROM messaging_messages').fetchall()
        conn.execute('DROP TABLE messaging_identity_mappings')
        conn.execute('ALTER TABLE messaging_identities DROP COLUMN source_username, DROP COLUMN source_phone, DROP COLUMN profile_observed_at, DROP COLUMN profile_next_refresh_at')
        migration = Path(__file__).resolve().parents[1] / 'db_migrations/0092_messenger_identity_profiles.sql'
        conn.execute(migration.read_text())
        assert conn.execute('SELECT message_id,sender_identity_id FROM messaging_messages').fetchall() == before
        row = conn.execute('SELECT * FROM messaging_identities').fetchone()
        assert row['source_username'] == 'old_handle'
        assert row['profile_next_refresh_at'] is None
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_link']['url'] == 'https://t.me/old_handle'


def test_live_verified_alternate_ids_group_without_changing_message_sender(database, proto):
    from messaging_normalization import live_record

    lid = '900000000001@lid'
    pn = '15550000001@s.whatsapp.net'
    account = archive.set_connection(OWNER, True)
    event = SimpleNamespace(data=SimpleNamespace(
        raw_proto=proto.Message(conversation='A live update'),
        message_info=SimpleNamespace(id='LIVE-ALIAS', timestamp=1767268800, push_name='Person',
            source=SimpleNamespace(sender=lid, sender_alt=pn, chat=lid, is_from_me=False))))
    item = live_record(event, '15550000000@s.whatsapp.net')
    assert item['identity_mappings'] == [{'lid': lid, 'phone': pn}]
    archive.stage_records(account['account_id'], account['generation'], [item])
    archive.drain_once()
    assert len(archive.identities(OWNER)) == 1
    assert archive.identities(OWNER)[0]['source_link']['url'] == 'https://wa.me/15550000001'
    with database() as conn:
        sender = conn.execute('SELECT i.external_id FROM messaging_messages m JOIN messaging_identities i ON i.identity_id=m.sender_identity_id').fetchone()
        assert sender['external_id'] == lid
    event.data.message_info.source.sender_alt = '900000000002@lid'
    assert live_record(event, '15550000000@s.whatsapp.net')['identity_mappings'] == []


@pytest.mark.asyncio
async def test_existing_whatsapp_numbers_recover_only_exact_provider_mapping(database):
    pytest.importorskip('tryx')
    from tryx.types import JID

    from messaging_identity import refresh_whatsapp_mappings

    account = ingest()
    lid = '900000000001@lid'
    ingest(chat=lid, sender=lid, id='OLD-LID')
    class Client:
        contact = None
        def __init__(self, exact):
            self.contact = self
            self.exact = exact
        async def get_user_info(self, target):
            assert target.user == '15550000001'
            key = target if self.exact else JID('15550000002', 's.whatsapp.net')
            return {key: SimpleNamespace(lid=JID('900000000001', 'lid'))}
    await refresh_whatsapp_mappings(Client(False), account['account_id'], account['generation'])
    assert len(archive.identities(OWNER)) == 2
    with database() as conn:
        conn.execute('UPDATE messaging_identities SET profile_next_refresh_at=NULL')
    await refresh_whatsapp_mappings(Client(True), account['account_id'], account['generation'])
    assert len(archive.identities(OWNER)) == 1
    with database() as conn:
        row = conn.execute("SELECT profile_next_refresh_at>NOW()+INTERVAL '23 hours' AS backed_off FROM messaging_identities WHERE external_id='15550000001@s.whatsapp.net'").fetchone()
        assert row['backed_off']


def test_old_profile_snapshots_and_cross_provider_observations_are_rejected(database, telegram_types):
    from messaging_identity import retain_profile, telegram_profile
    from messaging_normalization import Provider

    account = telegram_ingest(telegram_types)
    current = telegram_profile(telegram_types.User(id=12, first_name='Person', username='current_handle'))
    old = {**current, 'username': 'old_handle', 'observed_at': '2000-01-01T00:00:00+00:00'}
    with database() as conn, conn.cursor() as cur:
        retain_profile(cur, account['account_id'], current)
        retain_profile(cur, account['account_id'], old)
    assert archive.identities(OWNER, provider=Provider.TELEGRAM)[0]['source_username'] == 'current_handle'
    bad = record()
    bad['profiles'] = [current]
    whatsapp = archive.set_connection(OWNER, True)
    with pytest.raises(ValueError, match='provider_mismatch'):
        archive.stage_records(whatsapp['account_id'], whatsapp['generation'], [bad])
    with database() as conn:
        assert conn.execute('SELECT count(*) AS n FROM messaging_identities WHERE account_id=%s', (whatsapp['account_id'],)).fetchone()['n'] == 0


def test_chat_discovers_exchange_without_keywords_and_retains_exact_message_lookup(database, monkeypatch):
    from tools.handlers.memory import handle_get_message, handle_search_memories

    monkeypatch.setattr("tools.handlers.memory._queue_retrieved_knowledge", lambda *_: None)
    ingest(body="Shall we move the demo to Thursday?", id="QUESTION")
    ingest(body="Yes, the new date works.", id="ANSWER", time="2026-01-01T12:05:00+00:00")
    chat_id = archive.conversations(OWNER)[0]["conversation_id"]
    filters = {"sources": ["message"], "provider": "whatsapp", "conversation_id": chat_id}
    miss = handle_search_memories({**filters, "query": "handover"}, user_email=OWNER)
    assert miss["count"] == 0
    browsed = handle_search_memories(miss["suggested_browse"], question="Look deeper", user_email=OWNER)
    assert browsed["count"] == 2
    assert handle_search_memories({**filters, "provider": "telegram"}, user_email=OWNER)["count"] == 0
    assert handle_search_memories(filters, user_email=OTHER)["count"] == 0

    hit, = handle_search_memories({**filters, "query": "Thursday"}, user_email=OWNER)["results"]
    detail = {"message_id": hit["message_id"]}
    exchange = handle_get_message(detail, user_email=OWNER)["conversation"]
    assert exchange["provider"] == "whatsapp"
    assert [row["body"] for row in exchange["messages"]] == ["Shall we move the demo to Thursday?", "Yes, the new date works."]
    single = handle_get_message({**detail, "view": "single"}, user_email=OWNER)["conversation"]
    assert [row["message_id"] for row in single["messages"]] == [hit["message_id"]]


@pytest.mark.asyncio
async def test_history_overlaps_after_empty_without_advancing_on_recent_messages(database, proto):
    from unittest.mock import AsyncMock

    import whatsapp_history as history

    account = ingest()
    ingest(id="B", time="2026-01-01T12:01:00+00:00")
    ingest(id="C", time="2026-01-01T12:02:00+00:00")
    account_id, generation = account["account_id"], account["generation"]
    method = AsyncMock(return_value="receipt")
    client = SimpleNamespace(advanced=SimpleNamespace(fetch_message_history=method))
    traces = []
    for attempt, (key, page, expected) in enumerate((
        ("ABC", [], 0),
        ("B", [("ABC", "2026-01-01T12:00:00+00:00")], 0),
        ("C", [("older", "2025-12-01T00:00:00+00:00")], 1),
    )):
        history_due(database, account_id)
        assert await history.request_once(client, account_id, generation, on_trace=traces.append)
        assert method.call_args.args[1:] == (key, False, 1767268800 + attempt * 60, 100)
        assert traces[-1]["overlap"] == attempt
        with database() as conn:
            assert conn.execute("SELECT oldest_message_id FROM whatsapp_history_cursors").fetchone()["oldest_message_id"] == "ABC"
        assert history.observe_history(account_id, generation, whatsapp_history_proto(proto, page, terminal=2)) == expected
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["oldest_message_id"] == "older" and row["attempts"] == 0


@pytest.mark.parametrize("conflicted", [False, True])
def test_unmatched_history_correlates_verified_alias_without_merging_cursors(database, proto, conflicted):
    import whatsapp_history as history

    account = ingest()
    account_id, generation = account["account_id"], account["generation"]
    request = history.claim_request(account_id, generation)
    with database() as conn:
        conn.execute("""INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted)
                        VALUES (%s,'987654@lid',%s,%s)""", (account_id, request["external_chat_id"], conflicted))
    page = whatsapp_history_proto(proto, [("older", "2025-12-01T00:00:00+00:00")], chat="987654@lid")
    traces = []
    history.observe_history(account_id, generation, page, traces=traces)
    assert traces[0]["alias_attempt_ref"] == (None if conflicted else history._attempt_ref(request["request_token"]))
    assert traces[0]["messages"] == 1 and traces[0]["cursor_state"] == "new"
    assert "987654" not in repr(traces) and request["external_chat_id"] not in repr(traces)
    with database() as conn:
        assert conn.execute("SELECT oldest_message_id FROM whatsapp_history_cursors WHERE state='waiting'").fetchone()["oldest_message_id"] == "ABC"


def test_history_counts_replayed_inbox_projections_separately(database, proto):
    from collections import Counter

    import whatsapp_history as history

    account = ingest()
    page = whatsapp_history_proto(proto, [("old", "2025-12-01T12:00:00+00:00")])
    stats = Counter()
    for _ in range(2):
        history.capture_history(account["account_id"], account["generation"], page,
                                "15550000000@s.whatsapp.net", outcomes=stats)
        archive.drain_once()
    assert stats["accepted_inbox_projections"] == 2
    assert stats["inserted_inbox_projections"] == stats["duplicate_inbox_projections"] == 1


@pytest.mark.asyncio
async def test_history_sparse_chat_uses_smaller_pages_then_stalls(database, proto):
    from unittest.mock import AsyncMock

    import whatsapp_history as history

    account = ingest()
    account_id, generation = account["account_id"], account["generation"]
    method = AsyncMock(return_value="receipt")
    client = SimpleNamespace(advanced=SimpleNamespace(fetch_message_history=method))
    for count in (100, 50, 25):
        history_due(database, account_id)
        assert await history.request_once(client, account_id, generation)
        assert method.call_args.args[1:] == ("ABC", False, 1767268800, count)
        history.observe_history(account_id, generation, whatsapp_history_proto(proto, [], terminal=2))
    history_due(database, account_id)
    assert not await history.request_once(client, account_id, generation)
    with database() as conn:
        assert history.cursor_progress(conn.cursor(), OWNER) == {"stalled.empty_response": 1}


@pytest.mark.parametrize("case", ["page", "archive", "direction", "timestamp", "conflict", "empty", "no_overlap"])
def test_history_verified_alias_requires_shared_message_before_progress(database, proto, case):
    from collections import Counter

    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id, generation = account["account_id"], account["generation"]
    request = history.claim_request(account_id, generation)
    assert request["external_chat_id"] == lid
    if case == "archive":
        ingest(chat=phone)
    with database() as conn:
        conn.execute("""INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted)
                        VALUES (%s,%s,%s,%s)""", (account_id, lid, phone, case == "conflict"))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason)
                     VALUES (%s,%s,1700000000000,'past',false,'complete','cutoff_reached')""", (account_id, phone))
    entries = [] if case == "empty" else [("older", "2025-12-01T00:00:00+00:00")]
    if case not in {"empty", "archive", "no_overlap"}:
        entries.append(("ABC", "2026-01-01T12:00:00+00:00"))
    page = whatsapp_history_proto(proto, entries, chat=phone, terminal=2)
    if case == "direction":
        page.conversations[0].messages[-1].message.key.fromMe = True
    if case == "timestamp":
        page.conversations[0].messages[-1].message.messageTimestamp += 1
    stats = Counter()
    accepted = case in {"page", "archive"}
    assert history.capture_history(account_id, generation, page, "15550000000@s.whatsapp.net",
                                   outcomes=stats) == int(accepted)
    assert stats["alias_cursors_advanced"] == int(accepted)
    if accepted:
        assert stats[f"alias_{case}_overlap"] == 1
        assert history.observe_history(account_id, generation, page) == 0
        assert not history.finish_send(account_id, generation, request, "late")
    with database() as conn:
        cursors = {r["external_chat_id"]: r for r in conn.execute("SELECT * FROM whatsapp_history_cursors")}
        assert cursors[phone]["state"] == "complete"
        assert cursors[lid]["oldest_message_id"] == ("older" if accepted else "ABC")
        assert cursors[lid]["state"] == ("ready" if accepted else "waiting")
        assert cursors[lid]["attempts"] == (0 if accepted else 1)
        if not accepted:
            shortened = conn.execute("""SELECT next_attempt_at < now()+interval '15 seconds' AS shortened
                FROM whatsapp_history_cursors WHERE external_chat_id=%s""", (lid,)).fetchone()
            assert shortened["shortened"] == (case != "conflict")


@pytest.mark.parametrize("case", ["match", "changed", "same_id_conflict", "duplicate", "forwarded", "different_time", "conflict"])
def test_history_shared_content_requires_unique_verified_original(database, case):
    import messaging_identity
    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id = account["account_id"]
    ingest(id="ABC" if case == "same_id_conflict" else "OTHER",
           body="Other message" if case in {"changed", "same_id_conflict"} else "The sample quote is ready",
           time="2026-01-01T12:00:01+00:00" if case == "different_time" else "2026-01-01T12:00:00+00:00")
    if case == "duplicate":
        ingest(id="REPEAT")
    with database() as conn:
        if case != "forwarded":
            conn.execute("UPDATE messaging_messages SET forwarded=false")
        conn.execute("""INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted)
                        VALUES (%s,%s,%s,%s)""", (account_id, lid, phone, case == "conflict"))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason)
                     VALUES (%s,%s,1700000000000,'past',false,'complete','cutoff_reached')""", (account_id, phone))
    traces = []
    request = history.claim_request(account_id, account["generation"], traces=traces)
    assert (request is None) == (case == "match")
    if case == "match":
        assert traces == [{"kind": "history_attempt", "stage": "alias_coverage",
                           "proof": "content_overlap", "boundary": "content_overlap", "covered": True}]
    assert lid not in repr(traces) and phone not in repr(traces) and "sample quote" not in repr(traces)
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors WHERE external_chat_id=%s", (lid,)).fetchone()
        assert row["oldest_message_id"] == "ABC"
        assert row["state"] == ("complete" if case == "match" else "waiting")
        if case == "match":
            assert row["reason"] == "alias_covered"
            assert conn.execute("SELECT count(*) FROM messaging_messages").fetchone()["count"] == 2
            messaging_identity.retain_mapping(conn.cursor(), account_id, {"lid": lid, "phone": "15550000002@s.whatsapp.net"})
            assert conn.execute("SELECT state FROM whatsapp_history_cursors WHERE external_chat_id=%s",
                                (lid,)).fetchone()["state"] == "ready"


@pytest.mark.parametrize("case", ["overlap", "repeated", "uneven", "far", "short", "forwarded", "incomplete"])
def test_alias_coverage_requires_a_unique_timed_sequence(database, case):
    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id = account["account_id"]
    for i in range(1, 5):
        body = "Same reply" if case == "repeated" else f"Shared original {i}"
        ingest(chat=lid, sender=lid, id=f"left-{i}", time=f"2026-01-01T12:00:{10*i}+00:00", body=body)
        if i == 2 or (case == "short" and i == 4):
            continue
        skew = 5 if case == "far" else 2 if case == "uneven" and i == 3 else 1
        ingest(id=f"right-{i}", time=f"2026-01-01T12:00:{10*i+skew}+00:00", body=body)
    with database() as conn:
        conn.execute("UPDATE messaging_messages SET forwarded=false")
        if case == "forwarded":
            conn.execute("UPDATE messaging_messages SET forwarded=true WHERE external_id='right-1'")
        conn.execute("INSERT INTO messaging_identity_mappings(account_id,lid,phone) VALUES (%s,%s,%s)",
                     (account_id, lid, phone))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason)
                     VALUES (%s,%s,1700000000000,'past',false,'complete',%s)""",
                     (account_id, phone, "source_exhausted" if case == "incomplete" else "cutoff_reached"))
    traces = []
    request = history.claim_request(account_id, account["generation"], traces=traces)
    assert (request is None) == (case == "overlap")
    if case == "overlap":
        assert traces[0]["proof"] == "sequence_overlap" and traces[0]["covered"]
    assert "Shared original" not in repr(traces) and lid not in repr(traces)


def test_late_waiting_cursor_does_not_block_active_alias_grace(database, proto):
    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id, generation = account["account_id"], account["generation"]
    request = history.claim_request(account_id, generation)
    with database() as conn:
        conn.execute("INSERT INTO messaging_identity_mappings(account_id,lid,phone) VALUES (%s,%s,%s)",
                     (account_id, lid, phone))
        conn.execute("""INSERT INTO whatsapp_history_cursors(account_id,external_chat_id,oldest_timestamp_ms,
                     oldest_message_id,oldest_from_me,state,request_token,next_attempt_at)
                     VALUES (%s,%s,1700000000000,'older',false,'waiting','expired',now()-interval '1 minute')""",
                     (account_id, phone))
    history.observe_history(account_id, generation, whatsapp_history_proto(proto, [], chat=phone))
    with database() as conn:
        assert conn.execute("""SELECT count(*) n FROM whatsapp_history_cursors
            WHERE next_attempt_at>now() AND next_attempt_at<now()+interval '15 seconds'
              AND request_token=%s AND attempts=1""", (request["request_token"],)).fetchone()["n"] == 1


@pytest.mark.parametrize("case", ["match", "gap", "duplicate", "skew", "conflict", "mismatched_sender", "refused"])
def test_stalled_archive_search_beyond_first_sixteen(database, case):
    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id = account["account_id"]
    for i in range(1, 21):
        ingest(chat=lid, sender=lid, id=f"left-{i}", time=f"2026-01-01T12:00:{i:02}+00:00", body=f"Local {i}")
    for i in range(18, 21):
        day = "2025-12-30" if case == "gap" else "2026-01-01"
        shift = 2 if case == "skew" and i == 19 else 1
        ingest(id=f"right-{i}", time=f"{day}T12:00:{i+shift:02}+00:00", body=f"Local {i}")
    if case == "duplicate":
        ingest(id="duplicate", time="2026-01-01T12:00:25+00:00", body="Local 18")
    with database() as conn:
        conn.execute("UPDATE messaging_messages SET forwarded=false")
        if case == "mismatched_sender":
            conn.execute("UPDATE messaging_messages SET outgoing=true WHERE external_id='right-18'")
        conn.execute("INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted) VALUES (%s,%s,%s,%s)",
                     (account_id, lid, phone, case == "conflict"))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason,attempts)
                     VALUES (%s,%s,1700000000000,'past',false,'complete','cutoff_reached',0),
                            (%s,%s,1767268800000,'ABC',false,'stalled',%s,3)""",
                     (account_id, phone, account_id, lid, "source_unavailable" if case == "refused" else "repeated_page"))
    traces = []
    request = history.claim_request(account_id, account["generation"], traces=traces)
    assert "Local " not in repr(traces) and lid not in repr(traces) and phone not in repr(traces)
    if case == "match":
        assert request is None and traces[0]["proof"] == "archive_sequence"
        assert traces[0]["near_boundary"] == "disjoint_windows" and traces[0]["matched_times"] == 3
    elif case == "refused":
        assert request is None and not traces
    else:
        if case == "gap":
            assert traces[0]["proof"] == "disjoint_archives" and traces[0]["gap_days"] == 2
        assert request["oldest_message_id"] == "left-20"
        assert history.finish_send(account_id, account["generation"], request, "receipt")
        history_due(database, account_id)
        assert history.claim_request(account_id, account["generation"]) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors WHERE external_chat_id=%s", (lid,)).fetchone()
        assert row["oldest_message_id"] == "ABC"
        assert row["state"] == ("complete" if case == "match" else "stalled")
        assert row["recovery_proof"] == (None if case == "refused" else traces[0]["proof"])


def test_archive_rechecks_new_mapping_without_repeating_exhausted_requests(database):
    import messaging_identity
    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    account_id = account["account_id"]
    ingest()
    with database() as conn:
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason,attempts)
                     VALUES (%s,%s,1700000000000,'past',false,'complete','cutoff_reached',0),
                            (%s,%s,1767268800000,'ABC',false,'stalled','response_timeout',4)""",
                     (account_id, phone, account_id, lid))
    assert history.claim_request(account_id, account["generation"]) is None
    with database() as conn:
        assert conn.execute("SELECT recovery_proof FROM whatsapp_history_cursors WHERE external_chat_id=%s",
                            (lid,)).fetchone()["recovery_proof"] == "unmapped"
        messaging_identity.retain_mapping(conn.cursor(), account_id, {"lid": lid, "phone": phone})
    assert history.claim_request(account_id, account["generation"]) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors WHERE external_chat_id=%s", (lid,)).fetchone()
        assert row["reason"] == "alias_covered" and row["attempts"] == 4


def test_history_provider_pairs_are_account_locked_and_idempotent(database, proto):
    from collections import Counter

    import whatsapp_history as history

    account = ingest()
    args = account["account_id"], account["generation"]
    chunk = proto.HistorySync(syncType=6)
    chunk.phoneNumberToLidMappings.add(pnJid="15550000001@s.whatsapp.net", lidJid="123@lid")
    chunk.conversations.add(id="123@lid", pnJid="15550000001@s.whatsapp.net")
    chunk.conversations.add(id="15550000002@s.whatsapp.net", lidJid="456@lid")
    chunk.conversations.add(id="999@g.us", lidJid="789@lid", pnJid="15550000003@s.whatsapp.net")
    counts = Counter()
    history.observe_history(args[0], args[1]+1, chunk, outcomes=counts)
    history.observe_history(*args, chunk, outcomes=counts)
    history.observe_history(*args, chunk, outcomes=counts)
    assert counts["history_pairs_new"] == 2
    assert counts["history_pairs_seen"] == 4
    with database() as conn:
        assert conn.execute("SELECT count(*) AS n FROM messaging_identity_mappings WHERE account_id=%s AND NOT conflicted",
                            (args[0],)).fetchone()["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["timeout", "overlap", "disjoint", "conflict", "refused"])
async def test_stalled_history_probes_only_unused_verified_address_once(database, proto, reply):
    from unittest.mock import AsyncMock

    import whatsapp_history as history

    lid, phone = "987654@lid", "15550000001@s.whatsapp.net"
    account = ingest(chat=lid, sender=lid)
    ingest(chat=lid, sender=lid, id="B", time="2026-01-01T12:01:00+00:00")
    account_id, generation = account["account_id"], account["generation"]
    with database() as conn:
        conn.execute("INSERT INTO messaging_identity_mappings(account_id,lid,phone,conflicted) VALUES (%s,%s,%s,%s)",
                     (account_id, lid, phone, reply == "conflict"))
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason,attempts,recovery_proof)
                     VALUES (%s,%s,1767268800000,'ABC',false,'stalled',%s,3,'peer_not_covered')""",
                     (account_id, lid, "source_unavailable" if reply == "refused" else "empty_response"))
    method = AsyncMock(return_value="receipt")
    client = SimpleNamespace(advanced=SimpleNamespace(fetch_message_history=method))
    traces = []
    sent = await history.request_once(client, account_id, generation, on_trace=traces.append)
    if reply in ("conflict", "refused"):
        assert not sent
        method.assert_not_called()
        return
    assert sent and traces[-1]["alternate_address"]
    assert str(method.call_args.args[0].user) == phone.split("@")[0]
    assert method.call_args.args[1] == "B"
    assert not history.claim_request(account_id, generation)
    if reply != "timeout":
        page = [("older", "2025-12-01T00:00:00+00:00")]
        if reply == "overlap":
            page.append(("ABC", "2026-01-01T12:00:00+00:00"))
        history.observe_history(account_id, generation, whatsapp_history_proto(proto, page, chat=phone, terminal=1))
    history_due(database, account_id)
    assert history.claim_request(account_id, generation) is None
    assert history.claim_request(account_id, generation) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors WHERE external_chat_id=%s", (lid,)).fetchone()
        assert row["oldest_message_id"] == ("older" if reply == "overlap" else "ABC")
        assert row["state"] == ("complete" if reply == "overlap" else "stalled")


def test_stalled_boundary_ages_out_of_history_window(database):
    import whatsapp_history as history

    account = ingest()
    with database() as conn:
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason,attempts)
                     VALUES (%s,'15550000001@s.whatsapp.net',1700000000000,'past',false,'stalled','response_timeout',4)""",
                     (account["account_id"],))
    assert history.claim_request(account["account_id"], account["generation"]) is None
    with database() as conn:
        assert history.cursor_progress(conn.cursor(), OWNER) == {"complete.cutoff_reached": 1}


@pytest.mark.asyncio
async def test_history_protocol_control_matches_receipt_and_keeps_real_boundary(database, proto):
    from unittest.mock import AsyncMock

    import whatsapp_history as history

    account = ingest()
    account_id, generation = account["account_id"], account["generation"]
    entries = [(f"sample-{n}", f"2026-01-01T12:00:0{n}+00:00") for n in range(1, 6)]
    for key, stamp in entries:
        ingest(id=key, time=stamp)
    with database() as conn:
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason,attempts,recovery_proof)
                     VALUES (%s,'15550000001@s.whatsapp.net',1767268800000,'ABC',false,'stalled','empty_response',4,'unmapped')""",
                     (account_id,))
        conn.execute("DROP TABLE whatsapp_history_gap_checks")
        conn.execute("ALTER TABLE whatsapp_history_cursors DROP COLUMN protocol_probe")
        conn.execute((Path(__file__).parents[1] / "db_migrations/0129_whatsapp_history_probe.sql").read_text())
    method = AsyncMock(return_value="private-receipt")
    client = SimpleNamespace(advanced=SimpleNamespace(fetch_message_history=method))
    traces = []
    assert await history.request_once(client, account_id, generation, on_trace=traces.append)
    assert method.call_args.args[1:] == ("sample-5", False, 1767268805, 50)
    assert traces[-1]["protocol_probe"]
    history.observe_history(account_id, generation, whatsapp_history_proto(proto, [], terminal=1),
                            session_id="earlier-receipt", traces=traces)
    assert traces[-1]["session"] == "different_session"
    with database() as conn:
        assert conn.execute("SELECT state FROM whatsapp_history_cursors").fetchone()["state"] == "waiting"
    page = whatsapp_history_proto(proto, [("ABC", "2026-01-01T12:00:00+00:00"), *entries[:4]], terminal=2)
    assert history.observe_history(account_id, generation, page, session_id="private-receipt", traces=traces) == 0
    trace = traces[-1]
    assert trace["session"] == "matched" and trace["boundary_returned"]
    assert trace["controls_returned"] == trace["controls_expected"] == 4 and not trace["request_anchor_returned"]
    history.observe_history(account_id, generation, page, session_id="unrelated", original_id="private-receipt",
                            complete_access=False, traces=traces)
    assert traces[-1]["session"] == "original_matched" and traces[-1]["complete_access_granted"] is False
    assert "private-receipt" not in repr(traces) and "earlier-receipt" not in repr(traces) and "sample-" not in repr(traces)
    history_due(database, account_id)
    assert history.claim_request(account_id, generation) is None
    assert history.claim_request(account_id, generation) is None
    with database() as conn:
        row = conn.execute("SELECT * FROM whatsapp_history_cursors").fetchone()
        assert row["state"] == "stalled" and not row["protocol_probe"] and row["oldest_message_id"] == "ABC"


@pytest.mark.parametrize("reply", ["inside", "crossed", "empty", "timeout"])
def test_account_wide_gap_uses_real_control_and_preserves_cutoff(database, proto, reply):
    import whatsapp_history as history

    account = ingest()
    ingest(id="after", time="2026-01-01T12:01:00+00:00")
    account_id, generation = account["account_id"], account["generation"]
    with database() as conn:
        conn.execute("""INSERT INTO whatsapp_history_cursors
                     (account_id,external_chat_id,oldest_timestamp_ms,oldest_message_id,oldest_from_me,state,reason)
                     VALUES (%s,'15550000001@s.whatsapp.net',1700000000000,'past',false,'complete','cutoff_reached')""",
                     (account_id,))
        conn.execute("""INSERT INTO whatsapp_history_gap_checks(account_id,external_chat_id,gap_start,gap_end)
                     VALUES (%s,'15550000001@s.whatsapp.net','2025-12-24','2026-01-01')""", (account_id,))
    request = history.claim_request(account_id, generation)
    assert request["state"] == "gap" and request["oldest_message_id"] == "after"
    assert history.finish_send(account_id, generation, request, "private-receipt")
    assert history.claim_request(account_id, generation) is None
    if reply == "timeout":
        with database() as conn:
            conn.execute("UPDATE whatsapp_history_gap_checks SET deadline=now()")
    else:
        page = [] if reply == "empty" else [
            ("ABC", "2026-01-01T12:00:00+00:00"),
            ("previous", "2025-12-26T00:00:00+00:00" if reply == "inside" else "2025-12-23T00:00:00+00:00"),
        ]
        traces = []
        history.capture_history(account_id, generation, whatsapp_history_proto(proto, page, terminal=3),
                                "15550000000@s.whatsapp.net", traces=traces, session_id="private-receipt")
        assert traces[-1]["stage"] == "gap_response" and traces[-1]["inside"] == int(reply=="inside")
        assert "private-receipt" not in repr(traces)
    final_traces = []
    assert history.claim_request(account_id, generation, traces=final_traces) is None
    if reply == "timeout":
        assert final_traces[-1]["stage"] == "gap_timeout"
    with database() as conn:
        assert conn.execute("SELECT state FROM whatsapp_history_gap_checks").fetchone()["state"] == reply
        assert history.cursor_progress(conn.cursor(), OWNER) == {"complete.cutoff_reached": 1}
