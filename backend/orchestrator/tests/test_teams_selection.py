from datetime import datetime, timezone
from pathlib import Path

import messaging_archive as archive
import messaging_sources
from messaging_normalization import Provider

pytest_plugins = ["tests.test_messaging_archive"]


def test_deselection_and_reselection_reject_stale_batches(database, monkeypatch):
    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    account = archive.set_connection("owner@example.com", True, Provider.TEAMS)
    account_id = account["account_id"]
    source = {"source_key": "chat:sample", "kind": "chat", "title": "Sample", "archive_chat": "abc@teams.chat"}
    messaging_sources.replace_discovery("owner@example.com", account_id, [source])
    assert messaging_sources.list_sources("owner@example.com", account_id)[0]["selected"] is False
    version = messaging_sources.set_selected("owner@example.com", account_id, "chat:sample", True)
    now = datetime.now(timezone.utc).isoformat()
    record = {"kind": "message", "origin": "history", "chat": "abc@teams.chat", "sender": "def@teams.user",
              "id": "1", "sent_at": now, "effective_at": now, "outgoing": False, "name": "A", "title": "Sample",
              "self_jid": "self@teams.user", "body": "selected content", "attachments": [], "reply_id": None}
    assert archive.stage_records(account_id, account["generation"], [record], selection_version=version) == 1
    messaging_sources.set_selected("owner@example.com", account_id, "chat:sample", False)
    messaging_sources.set_selected("owner@example.com", account_id, "chat:sample", True)
    assert archive.stage_records(account_id, account["generation"], [record], selection_version=version) == 0
    archive.drain_once()
    assert archive.search("owner@example.com", "selected content") == []


def test_channel_messages_and_replies_enter_archive(database, monkeypatch):
    import teams_sync

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    account = archive.set_connection("owner@example.com", True, Provider.TEAMS)
    account.update(tenant_id="tenant", microsoft_user_id="self")
    source = {"source_key": "channel", "kind": "channel", "title": "General", "archive_chat": "abc@teams.channel",
              "source_metadata": {"team_id": "team", "channel_id": "channel"}}
    messaging_sources.replace_discovery("owner@example.com", account["account_id"], [source])
    version = messaging_sources.set_selected("owner@example.com", account["account_id"], "channel", True)
    source["selection_version"] = version
    now = datetime.now(timezone.utc).isoformat()
    root = {"id": "1", "createdDateTime": now, "from": {"user": {"id": "alice", "displayName": "Alice"}},
            "body": {"contentType": "html", "content": "<p>Hello team</p>"}}
    reply = {**root, "id": "2", "body": {"content": "A reply"}}
    monkeypatch.setattr(teams_sync.teams_graph, "pages", lambda _token, path: iter([reply]))
    monkeypatch.setattr(teams_sync.teams_graph, "page_batches", lambda _token, path: iter([([root], None)]))
    monkeypatch.setattr(teams_sync, "get_conn", database)
    teams_sync._stop.clear()
    teams_sync.sync_source("token", account, source)
    archive.drain_once()
    results = archive.search("owner@example.com")
    assert {row["body"] for row in results} == {"Hello team", "A reply"}
    with database() as conn:
        row = conn.execute("SELECT reply_id FROM messaging_messages WHERE external_id='2'").fetchone()
        assert row["reply_id"] == "1"


def test_teams_channels_enter_intelligence_and_backfill_is_historical(database, monkeypatch):
    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        conn.execute("""CREATE TABLE intelligence_sources (source_id BIGSERIAL PRIMARY KEY, kind TEXT, entity_id TEXT,
                     owner_email TEXT, payload JSONB, historical BOOLEAN NOT NULL DEFAULT FALSE)""")
        conn.execute("""CREATE FUNCTION intelligence_store_source(k TEXT, ident TEXT, owner TEXT, data JSONB)
            RETURNS VOID LANGUAGE SQL AS $$ INSERT INTO intelligence_sources(kind,entity_id,owner_email,payload)
            VALUES(k,ident,owner,data) $$""")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
        conn.execute("""CREATE TRIGGER test_capture AFTER INSERT OR UPDATE OF body,deleted,effective_at,sent_at,attachments,forwarded
                     ON messaging_messages FOR EACH ROW EXECUTE FUNCTION intelligence_capture_message()""")
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    account = archive.set_connection("owner@example.com", True, Provider.TEAMS)
    source = {"source_key": "channel", "kind": "channel", "title": "General", "archive_chat": "abc@teams.channel"}
    messaging_sources.replace_discovery("owner@example.com", account["account_id"], [source])
    version = messaging_sources.set_selected("owner@example.com", account["account_id"], "channel", True)
    from datetime import timedelta
    old = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    record = {"kind": "message", "origin": "history", "chat": "abc@teams.channel", "sender": "def@teams.user",
              "id": "1", "sent_at": old, "effective_at": old, "outgoing": False, "name": "A", "title": "General",
              "self_jid": "self@teams.user", "body": "old channel content", "attachments": [], "reply_id": None,
              "conversation_kind": "channel", "forwarded": False}
    archive.stage_records(account["account_id"], account["generation"], [record], selection_version=version)
    archive.drain_once()
    with database() as conn:
        row = conn.execute("SELECT payload,historical FROM intelligence_sources").fetchone()
        assert row["historical"] is True
        assert row["payload"]["excluded"] is False


def test_sync_checkpoints_after_staging_and_resumes_after_failure(database, monkeypatch):
    import pytest

    import teams_sync

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    monkeypatch.setattr(teams_sync, "get_conn", database)
    account = archive.set_connection("owner@example.com", True, Provider.TEAMS)
    account.update(tenant_id="tenant", microsoft_user_id="self")
    source = {"source_key": "chat", "kind": "chat", "title": "Chat", "archive_chat": "abc@teams.chat",
              "source_metadata": {"chat_id": "chat"}}
    messaging_sources.replace_discovery("owner@example.com", account["account_id"], [source])
    source["selection_version"] = messaging_sources.set_selected("owner@example.com", account["account_id"], "chat", True)
    now = datetime.now(timezone.utc).isoformat()
    message = {"id": "1", "createdDateTime": now, "from": {"user": {"id": "alice"}}, "body": {"content": "page one"}}
    next_url = "https://graph.microsoft.com/v1.0/chats/example/messages?$skiptoken=next"

    def interrupted(_token, _path):
        yield [message], next_url
        raise teams_sync.teams_graph.TeamsGraphError("unavailable")

    monkeypatch.setattr(teams_sync.teams_graph, "page_batches", interrupted)
    teams_sync._stop.clear()
    with pytest.raises(teams_sync.teams_graph.TeamsGraphError):
        teams_sync.sync_source("token", account, source)
    with database() as conn:
        saved = conn.execute("SELECT scan_next_url FROM messaging_sources WHERE account_id=%s", (account["account_id"],)).fetchone()
        assert saved["scan_next_url"] == next_url
        assert conn.execute("SELECT count(*) AS n FROM messaging_inbox").fetchone()["n"] == 1
    source["scan_next_url"] = saved["scan_next_url"]
    seen = []
    def resumed(_token, path):
        seen.append(path)
        yield [], None
    monkeypatch.setattr(teams_sync.teams_graph, "page_batches", resumed)
    teams_sync.sync_source("token", account, source)
    assert seen == [next_url]
    with database() as conn:
        assert conn.execute("SELECT scan_next_url FROM messaging_sources WHERE account_id=%s", (account["account_id"],)).fetchone()["scan_next_url"] is None


def test_source_selection_is_owner_scoped(database, monkeypatch):
    import pytest

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    account = archive.set_connection("owner@example.com", True, Provider.TEAMS)
    messaging_sources.replace_discovery("owner@example.com", account["account_id"], [
        {"source_key": "private", "kind": "chat", "archive_chat": "abc@teams.chat"}])
    assert messaging_sources.list_sources("other@example.com", account["account_id"]) == []
    with pytest.raises(LookupError):
        messaging_sources.set_selected("other@example.com", account["account_id"], "private", True)
    assert not messaging_sources.list_sources("owner@example.com", account["account_id"])[0]["selected"]


def test_teams_connection_verifies_identity_and_rejects_rebinding(database, monkeypatch):
    import base64
    import json
    from unittest.mock import Mock

    import pytest
    from cryptography.fernet import Fernet

    import teams_connection

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(teams_connection, "get_conn", database)
    monkeypatch.setattr(teams_connection, "_fernet", lambda: Fernet(key))
    monkeypatch.setattr(teams_connection, "_oauth_config", lambda: ("client", "secret"))
    key = Fernet.generate_key()
    payload = base64.urlsafe_b64encode(json.dumps({"tid": "tenant"}).encode()).decode().rstrip("=")
    token_response = Mock()
    token_response.json.return_value = {"id_token": f"header.{payload}.signature", "access_token": "access", "refresh_token": "new-refresh"}
    profile_response = Mock()
    profile_response.json.return_value = {"id": "user-1", "mail": "member@example.com"}
    monkeypatch.setattr(teams_connection.requests, "post", lambda *a, **k: token_response)
    monkeypatch.setattr(teams_connection.requests, "get", lambda *a, **k: profile_response)
    teams_connection.store("owner@example.com", "tenant", "user-1", "ignored@example.com", "refresh")
    with database() as conn:
        row = conn.execute("SELECT connected_email, refresh_token_encrypted FROM teams_connections").fetchone()
        assert row["connected_email"] == "member@example.com"
        assert Fernet(key).decrypt(row["refresh_token_encrypted"].encode()).decode() == "new-refresh"
    profile_response.json.return_value = {"id": "user-2", "mail": "other@example.com"}
    with pytest.raises(ValueError, match="account_mismatch"):
        teams_connection.store("owner@example.com", "tenant", "user-2", "other@example.com", "refresh")


def test_chat_discovery_makes_people_linkable_without_selecting_messages(database, monkeypatch):
    from messaging_normalization import stable_id

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    owner = "owner@example.com"
    account = archive.set_connection(owner, True, Provider.TEAMS)
    with database() as conn:
        conn.execute("""INSERT INTO teams_connections(account_id,tenant_id,microsoft_user_id,connected_email)
                     VALUES (%s,'tenant','self','owner@example.com')""", (account["account_id"],))
        conn.commit()
    sources = [{"source_key": "chat:sample", "kind": "chat", "archive_chat": "abc@teams.chat",
                "people": [{"user_id": "self", "tenant_id": "tenant", "display_name": "Owner"},
                           {"user_id": "other", "tenant_id": "tenant", "display_name": "Colleague"}]}]
    messaging_sources.replace_discovery(owner, account["account_id"], sources, generation=account["generation"])
    identities = archive.identities(owner, provider=Provider.TEAMS)
    by_name = {identity["display_name"]: identity for identity in identities}
    assert set(by_name) == {"Owner", "Colleague"}
    assert by_name["Owner"]["is_self"] is True
    assert by_name["Colleague"]["external_id"] == stable_id("tenant", "other") + "@teams.user"
    assert not messaging_sources.list_sources(owner, account["account_id"])[0]["selected"]
    assert archive.search(owner) == []
    archive.link_identity(owner, by_name["Colleague"]["identity_id"], "sample-contact", provider=Provider.TEAMS)
    messaging_sources.replace_discovery(owner, account["account_id"], sources, generation=account["generation"])
    linked = {identity["display_name"]: identity for identity in archive.identities(owner, provider=Provider.TEAMS)}
    assert linked["Colleague"]["contact_id"] == "sample-contact"


def test_direct_and_group_chats_are_auto_selected_but_explicit_opt_out_sticks(database, monkeypatch):
    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    owner = "owner@example.com"
    account = archive.set_connection(owner, True, Provider.TEAMS)
    account_id = account["account_id"]
    # Simulate chats already discovered by the earlier opt-in implementation.
    legacy = {"source_key": "direct", "kind": "chat", "archive_chat": "direct@teams.chat"}
    messaging_sources.replace_discovery(owner, account_id, [legacy])
    sources = [
        {**legacy, "source_metadata": {"chat_type": "oneOnOne"}},
        {"source_key": "group", "kind": "chat", "archive_chat": "group@teams.chat", "source_metadata": {"chat_type": "group"}},
        {"source_key": "meeting", "kind": "chat", "archive_chat": "meeting@teams.chat", "source_metadata": {"chat_type": "meeting"}},
        {"source_key": "channel", "kind": "channel", "archive_chat": "channel@teams.channel"},
    ]
    messaging_sources.replace_discovery(owner, account_id, sources)
    rows = {row["source_key"]: row for row in messaging_sources.list_sources(owner, account_id)}
    assert rows["direct"]["selected"] and rows["direct"]["selected_since"]
    assert rows["group"]["selected"] and rows["group"]["selected_since"]
    assert not rows["meeting"]["selected"] and not rows["channel"]["selected"]
    messaging_sources.set_selected(owner, account_id, "direct", False)
    sources.append({"source_key": "new", "kind": "chat", "archive_chat": "new@teams.chat", "source_metadata": {"chat_type": "oneOnOne"}})
    messaging_sources.replace_discovery(owner, account_id, sources)
    rows = {row["source_key"]: row for row in messaging_sources.list_sources(owner, account_id)}
    assert not rows["direct"]["selected"]
    assert rows["new"]["selected"]
    assert rows["group"]["selected"]


def test_background_sync_discovers_and_enables_new_direct_chats(database, monkeypatch):
    import auth
    import teams_sync

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    monkeypatch.setattr(teams_sync, "get_conn", database)
    owner = "owner@example.com"
    monkeypatch.setattr(auth, "allowed_account_ids", lambda: {owner})
    account = archive.set_connection(owner, True, Provider.TEAMS)
    with database() as conn:
        conn.execute("""INSERT INTO teams_connections(account_id,tenant_id,microsoft_user_id,connected_email)
                     VALUES (%s,'tenant','self','owner@example.com')""", (account["account_id"],))
        conn.commit()
    discovered = [{"source_key": "new", "kind": "chat", "archive_chat": "new@teams.chat",
                   "source_metadata": {"chat_id": "new", "chat_type": "oneOnOne"}, "people": []}]
    monkeypatch.setattr(teams_sync.teams_connection, "access_token", lambda _: "token")
    monkeypatch.setattr(teams_sync.teams_graph, "discover_chats", lambda _: discovered)
    synced = []
    monkeypatch.setattr(teams_sync, "sync_source", lambda _token, _account, source: synced.append(source["source_key"]))
    teams_sync._stop.clear()
    teams_sync.run_once()
    assert synced == ["new"]
    assert messaging_sources.list_sources(owner, account["account_id"])[0]["selected"]


def test_mobile_teams_identity_search_link_and_unlink_are_owner_scoped(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import get_current_user
    from messaging_normalization import stable_id
    from routes.messaging import create_messaging_router

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    owner = "owner@example.com"
    account = archive.set_connection(owner, True, Provider.TEAMS)
    with database() as conn:
        conn.execute("""INSERT INTO teams_connections(account_id,tenant_id,microsoft_user_id,connected_email)
                     VALUES (%s,'tenant','self','owner@example.com')""", (account["account_id"],))
        conn.commit()
    sources = [{"source_key": "chat:sample", "kind": "chat", "archive_chat": "abc@teams.chat",
                "people": [{"user_id": "other", "tenant_id": "tenant", "display_name": "Colleague"}]}]
    messaging_sources.replace_discovery(owner, account["account_id"], sources, generation=account["generation"])
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"account_id": owner}
    client = TestClient(app)
    url = "/mobile/messaging/identities"
    result = client.get(url, params={"provider": "teams", "q": "colleague"})
    assert result.status_code == 200
    identity = result.json()["identities"][0]
    assert identity["external_id"] == stable_id("tenant", "other") + "@teams.user"
    path = f"{url}/{identity['identity_id']}/contact?provider=teams"
    assert client.put(path, json={"contact_id": "sample-contact", "expected_contact_id": None}).status_code == 200
    assert client.get(url, params={"provider": "teams", "contact_id": "sample-contact"}).json()["identities"][0]["identity_id"] == identity["identity_id"]
    assert client.put(path, json={"contact_id": None, "expected_contact_id": None}).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: {"account_id": "other@example.com"}
    assert client.get(url, params={"provider": "teams"}).json()["identities"] == []
    assert client.put(path, json={"contact_id": None, "expected_contact_id": "sample-contact"}).status_code == 404
    app.dependency_overrides[get_current_user] = lambda: {"account_id": owner}
    assert client.put(path, json={"contact_id": None, "expected_contact_id": "sample-contact"}).status_code == 200


def test_existing_connected_teams_self_is_linkable_before_chat_discovery(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import get_current_user
    from messaging_normalization import stable_id
    from routes.messaging import create_messaging_router

    with database() as conn:
        conn.execute("ALTER TABLE messaging_conversations ADD COLUMN analysis_excluded BOOLEAN NOT NULL DEFAULT FALSE")
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    owner = "owner@example.com"
    account = archive.set_connection(owner, True, Provider.TEAMS)
    with database() as conn:
        conn.execute("""INSERT INTO teams_connections(account_id,tenant_id,microsoft_user_id,connected_email,refresh_token_encrypted)
            VALUES (%s,'tenant','self','owner@work.example','encrypted')""", (account["account_id"],))
        conn.commit()
    identities = archive.identities(owner, provider=Provider.TEAMS)
    assert len(identities) == 1
    identity = identities[0]
    assert identity["external_id"] == stable_id("tenant", "self") + "@teams.user"
    assert identity["display_name"] == "owner@work.example"
    assert identity["is_self"] is True
    assert not identity["contact_id"]
    assert archive.identities("other@example.com", provider=Provider.TEAMS) == []
    app = FastAPI()
    app.include_router(create_messaging_router())
    app.dependency_overrides[get_current_user] = lambda: {"account_id": owner}
    client = TestClient(app)
    path = f"/mobile/messaging/identities/{identity['identity_id']}/contact?provider=teams"
    found = client.get("/mobile/messaging/identities", params={"provider": "teams", "q": "owner"})
    assert found.status_code == 200 and found.json()["identities"][0]["is_self"] is True
    assert client.put(path, json={"contact_id": "sample-contact", "expected_contact_id": None}).status_code == 200
    sources = [{"source_key": "chat:sample", "kind": "chat", "archive_chat": "abc@teams.chat",
                "people": [{"user_id": "self", "tenant_id": "tenant", "display_name": "Owner Name"}]}]
    messaging_sources.replace_discovery(owner, account["account_id"], sources, generation=account["generation"])
    refreshed = archive.identities(owner, provider=Provider.TEAMS)
    assert len(refreshed) == 1
    assert refreshed[0]["display_name"] == "Owner Name"
    assert refreshed[0]["contact_id"] == "sample-contact"
    assert refreshed[0]["is_self"] is True
    version = messaging_sources.set_selected(owner, account["account_id"], "chat:sample", True)
    now = datetime.now(timezone.utc).isoformat()
    record = {"kind": "message", "origin": "history", "chat": "abc@teams.chat", "sender": identity["external_id"],
              "id": "own-message", "sent_at": now, "effective_at": now, "outgoing": True, "name": "Owner Name",
              "title": "Chat", "self_jid": identity["external_id"], "body": "sent by owner", "attachments": [],
              "reply_id": None}
    archive.stage_records(account["account_id"], account["generation"], [record], selection_version=version)
    archive.drain_once()
    with database() as conn:
        sent = conn.execute("SELECT sender_identity_id, outgoing FROM messaging_messages WHERE external_id='own-message'").fetchone()
    assert sent["sender_identity_id"] == identity["identity_id"] and sent["outgoing"] is True
