from datetime import datetime, timedelta, timezone
from pathlib import Path

import messaging_archive as archive
import messaging_sources
from messaging_normalization import Provider

pytest_plugins = ["tests.test_intelligence"]


def test_channel_backfill_with_full_intelligence_schema(database, monkeypatch):
    with database() as conn:
        migration = Path(__file__).resolve().parents[1] / "db_migrations/0100_messaging_source_selection.sql"
        conn.execute(migration.read_text())
    monkeypatch.setattr(archive, "get_conn", database)
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    owner = "owner@example.com"
    account = archive.set_connection(owner, True, Provider.TEAMS)
    account_id = account["account_id"]
    messaging_sources.replace_discovery(owner, account_id, [
        {"source_key": "channel", "kind": "channel", "title": "Team", "archive_chat": "team@teams.channel"}])
    version = messaging_sources.set_selected(owner, account_id, "channel", True)
    old = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    record = {"kind": "message", "origin": "history", "chat": "team@teams.channel", "sender": "user@teams.user",
              "id": "1", "sent_at": old, "effective_at": old, "outgoing": False, "name": "A", "title": "Team",
              "self_jid": "self@teams.user", "body": "channel evidence", "attachments": [], "reply_id": None,
              "conversation_kind": "channel", "forwarded": False}
    archive.stage_records(account_id, account["generation"], [record], selection_version=version)
    archive.drain_once()
    with database() as conn:
        row = conn.execute("SELECT payload, historical FROM intelligence_sources WHERE kind='message'").fetchone()
        assert row["historical"] and not row["payload"]["excluded"]
