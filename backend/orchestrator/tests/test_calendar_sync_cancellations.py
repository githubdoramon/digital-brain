import pytest

import events


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_calendar_poll_preserves_cancelled_state_and_can_restore(provider, monkeypatch):
    payload = {
        "id": "appointment",
        "updated": "v1",
        "summary": "Pilot",
        "start": {"dateTime": "2026-12-01T10:00:00Z"},
        "status": "cancelled",
    }
    states = []
    stored = {}

    def save(event):
        states.append(event.is_cancelled)
        stored.update(
            id=event.id,
            raw=event.raw,
            is_cancelled=event.is_cancelled,
            start_date=event.start_date,
            types=[],
            tags=[],
            people=[],
        )

    monkeypatch.setattr(events, "_get_event_id_by_external_id", lambda _: stored.get("id"))
    monkeypatch.setattr(events, "_get_event_by_id", lambda _: stored)
    monkeypatch.setattr(events, "_resolve_attendee_contacts", lambda *a, **k: ([], {}))
    monkeypatch.setattr(events, "_create_coworker_relationships", lambda *_: None)
    monkeypatch.setattr(events, "ingest_event", save)
    for status in ("cancelled", "cancelled", "confirmed", "cancelled"):
        events.ingest_calendar_event(provider, "calendar", {**payload, "status": status})
    assert states == [True, False, True]
