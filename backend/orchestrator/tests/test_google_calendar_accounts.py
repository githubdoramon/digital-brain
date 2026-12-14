from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

import google_calendar
import google_calendar_sync_jobs
from auth import get_current_user
from routes.google_calendar import create_google_calendar_router


def test_calendar_routes_scope_operations_to_owner_and_selected_account(monkeypatch):
    calls = []
    monkeypatch.setattr(google_calendar, "get_connection_status", lambda owner, account: {"connected": True})
    monkeypatch.setattr(google_calendar, "list_calendars", lambda owner, account: [{"id": "available"}])
    monkeypatch.setattr(google_calendar, "set_selected_calendars", lambda owner, ids, account: calls.append((owner, account, ids)) or {"connected": True})
    monkeypatch.setattr(google_calendar, "disconnect", lambda owner, account: calls.append((owner, account, "disconnect")))
    app = FastAPI()
    app.include_router(create_google_calendar_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": "OWNER@example.com"}
    client = TestClient(app)
    url = "/integrations/google-calendar/calendars?connected_email=other%40example.com"
    assert client.put(url, json={"calendarIds": ["unavailable"]}).status_code == 400
    assert client.put(url, json={"calendarIds": ["available"]}).status_code == 200
    assert client.delete("/integrations/google-calendar/connection?connected_email=other%40example.com").status_code == 200
    assert calls == [("owner@example.com", "other@example.com", ["available"]), ("owner@example.com", "other@example.com", "disconnect")]


def test_worker_uses_each_account_credentials_with_same_owner(monkeypatch):
    connections = [
        {"user_email": "owner@example.com", "connected_email": account, "selected_calendar_ids": [calendar]}
        for account, calendar in [("one@example.com", "one"), ("two@example.com", "two")]
    ]
    calls = []
    monkeypatch.setattr(google_calendar, "list_connections", lambda: connections)
    monkeypatch.setattr(google_calendar, "list_events", lambda owner, calendar, **kwargs: calls.append((owner, calendar, kwargs["connected_email"])) or [])
    monkeypatch.setattr(google_calendar, "record_sync_result", lambda owner, **kwargs: None)
    monkeypatch.setattr(google_calendar_sync_jobs, "_is_reconciliation_due", lambda now: False)
    google_calendar_sync_jobs.sync_once(now_utc=datetime(2026, 12, 14, tzinfo=timezone.utc))
    assert calls == [("owner@example.com", "one", "one@example.com"), ("owner@example.com", "two", "two@example.com")]
