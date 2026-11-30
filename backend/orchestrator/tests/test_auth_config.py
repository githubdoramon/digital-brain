from __future__ import annotations

from runpy import run_module

import pytest


def test_auth_requires_non_empty_allowlist(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_IDS", "test-client-id")
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)
    monkeypatch.delenv("DEV_USER_EMAIL", raising=False)
    monkeypatch.delenv("ALLOWED_USERS", raising=False)

    with pytest.raises(ValueError, match="ALLOWED_USERS must be configured and non-empty"):
        run_module("auth")


def test_auth_allows_dev_bypass_without_allowlist(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_IDS", "test-client-id")
    monkeypatch.setenv("DEV_BYPASS_AUTH", "true")
    monkeypatch.setenv("DEV_USER_EMAIL", "dev@example.com")
    monkeypatch.delenv("ALLOWED_USERS", raising=False)

    config = run_module("auth")

    assert config["DEV_BYPASS_AUTH"] is True
    assert set() == config["ALLOWED_USERS"]


def test_auth_accepts_multiple_google_client_ids(monkeypatch):
    monkeypatch.setenv(
        "GOOGLE_CLIENT_IDS",
        "web-client-id, desktop-client-id, web-client-id",
    )
    monkeypatch.setenv("ALLOWED_USERS", "user@example.com")
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)

    config = run_module("auth")

    assert config["GOOGLE_CLIENT_IDS"] == [
        "web-client-id",
        "desktop-client-id",
    ]


def test_auth_requires_at_least_one_google_client_id(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_IDS", raising=False)
    monkeypatch.setenv("ALLOWED_USERS", "user@example.com")
    monkeypatch.delenv("DEV_BYPASS_AUTH", raising=False)

    with pytest.raises(ValueError, match="GOOGLE_CLIENT_IDS is not set"):
        run_module("auth")
