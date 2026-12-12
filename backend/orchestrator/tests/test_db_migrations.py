from __future__ import annotations

from contextlib import contextmanager

import pytest

import db_migrations


class _FakeCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple | None]] = []
        self._applied_rows: list[dict[str, str]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query: str, params=None):
        sql = str(query).strip()
        self.executed.append((sql, params))
        if sql.startswith("INSERT INTO schema_migrations") and params:
            self._applied_rows.append({"version": params[0], "filename": params[1], "checksum": params[2]})
        if sql.startswith("UPDATE schema_migrations") and params:
            for row in self._applied_rows:
                if row["version"] == params[2]:
                    row.update(version=params[0], filename=params[1])

    def fetchall(self):
        return list(self._applied_rows)


class _FakeConn:
    def __init__(self) -> None:
        self.cursor_obj = _FakeCursor()
        self.commit_count = 0
        self.rollback_count = 0

    def rollback(self):
        self.rollback_count += 1

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commit_count += 1


def test_load_migration_files_orders_and_filters(tmp_path):
    (tmp_path / "0002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "invalid-name.sql").write_text("SELECT 0;", encoding="utf-8")
    (tmp_path / "0001_first.sql").write_text("SELECT 1;", encoding="utf-8")

    files = db_migrations._load_migration_files(tmp_path)
    assert [item.filename for item in files] == ["0001_first.sql", "0002_second.sql"]


def test_load_migration_files_rejects_duplicate_versions(tmp_path):
    (tmp_path / "0001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "0001_second.sql").write_text("SELECT 2;", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Duplicate migration version"):
        db_migrations._load_migration_files(tmp_path)


def test_repository_migration_versions_are_unique():
    db_migrations._load_migration_files(db_migrations._MIGRATIONS_DIR)


def test_legacy_record_owner_uses_existing_account_settings(monkeypatch):
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)
    monkeypatch.setenv("ALLOWED_USERS", "first@example.test,owner@example.test")
    monkeypatch.setenv("CURRENT_USER_INFO", '{"email":"owner@example.test"}')
    cur = _FakeCursor()

    db_migrations._bind_legacy_record_owner(cur)

    assert cur.executed[-1][1] == ("owner@example.test",)


def test_legacy_record_owner_rejects_an_ambiguous_or_unapproved_account(monkeypatch):
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)
    monkeypatch.setenv("ALLOWED_USERS", "first@example.test,second@example.test")
    monkeypatch.setenv("CURRENT_USER_INFO", '{"email":"unlisted@example.test"}')
    with pytest.raises(RuntimeError, match=r"CURRENT_USER_INFO\.email"):
        db_migrations._bind_legacy_record_owner(_FakeCursor())


def test_single_account_can_adopt_legacy_records_without_a_profile(monkeypatch):
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)
    monkeypatch.delenv("CURRENT_USER_INFO", raising=False)
    monkeypatch.setenv("ALLOWED_USERS", "owner@example.test")
    cur = _FakeCursor()

    db_migrations._bind_legacy_record_owner(cur)

    assert cur.executed[-1][1] == ("owner@example.test",)


def test_reconciles_workspace_migration_applied_on_branch(monkeypatch, tmp_path):
    workspace = db_migrations._MIGRATIONS_DIR / "0101_thread_workspace.sql"
    (tmp_path / workspace.name).write_bytes(workspace.read_bytes())
    (tmp_path / "0099_work_review.sql").write_text("SELECT 99;", encoding="utf-8")
    fake_conn = _FakeConn()
    fake_conn.cursor_obj._applied_rows = [{
        "version": "0099", "filename": "0099_thread_workspace.sql",
        "checksum": db_migrations._WORKSPACE_CHECKSUM,
    }]

    @contextmanager
    def _fake_get_conn():
        yield fake_conn

    monkeypatch.setattr(db_migrations, "_MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(db_migrations, "get_conn", _fake_get_conn)
    monkeypatch.setenv("DB_AUTO_MIGRATE", "true")
    assert db_migrations.run_pending_migrations() == ["0099_work_review.sql"]
    assert db_migrations.run_pending_migrations() == []
    assert {row["version"] for row in fake_conn.cursor_obj._applied_rows} == {"0099", "0101"}


def test_reconciliation_rejects_occupied_destination(monkeypatch, tmp_path):
    workspace = db_migrations._MIGRATIONS_DIR / "0101_thread_workspace.sql"
    (tmp_path / workspace.name).write_bytes(workspace.read_bytes())
    fake_conn = _FakeConn()
    fake_conn.cursor_obj._applied_rows = [
        {"version": "0099", "filename": "0099_thread_workspace.sql", "checksum": db_migrations._WORKSPACE_CHECKSUM},
        {"version": "0101", "filename": "other.sql", "checksum": "other"},
    ]

    @contextmanager
    def _fake_get_conn():
        yield fake_conn

    monkeypatch.setattr(db_migrations, "_MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(db_migrations, "get_conn", _fake_get_conn)
    monkeypatch.setenv("DB_AUTO_MIGRATE", "true")
    with pytest.raises(RuntimeError, match="Cannot reconcile"):
        db_migrations.run_pending_migrations()


def test_run_pending_migrations_applies_new_files(monkeypatch, tmp_path):
    migration_file = tmp_path / "0001_add_column.sql"
    migration_file.write_text("ALTER TABLE places ADD COLUMN test_col TEXT;", encoding="utf-8")

    fake_conn = _FakeConn()

    @contextmanager
    def _fake_get_conn():
        yield fake_conn

    monkeypatch.setattr(db_migrations, "_MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(db_migrations, "get_conn", _fake_get_conn)
    monkeypatch.setenv("DB_AUTO_MIGRATE", "true")

    applied = db_migrations.run_pending_migrations()

    assert applied == ["0001_add_column.sql"]
    assert any(
        sql.startswith("ALTER TABLE places ADD COLUMN test_col TEXT")
        for sql, _params in fake_conn.cursor_obj.executed
    )
