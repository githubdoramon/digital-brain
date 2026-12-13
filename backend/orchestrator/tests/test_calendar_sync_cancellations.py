import json
from unittest.mock import MagicMock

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
        "attendees": [{"email": "one@example.test"}, {"email": "two@example.test"}],
    }
    from collections import Counter

    outcomes = Counter()
    states = []
    stored = {}

    def save(event):
        states.append(event.is_cancelled)
        stored.update(
            id=event.id,
            raw=event.raw,
            is_cancelled=event.is_cancelled,
            start_date=event.start_date,
            end_date=event.end_date,
            summary=event.summary,
            title=event.title,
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
        events.ingest_calendar_event(provider, "calendar", {**payload, "status": status}, outcomes=outcomes)
    assert states == [True, False, True]
    assert outcomes == {"created": 1, "unchanged": 1, "updated": 2}
    events.ingest_calendar_event(provider, "calendar", {**payload, "description": "Agenda amended"})
    assert len(states) == 4 and "Agenda amended" in stored["summary"]

    # A provider watermark and attendee order can change while the actual
    # meeting is identical. Locally enriched titles/notes survive the poll.
    stored.update(title="Pilot debrief", summary="Notes from the pilot")
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    monkeypatch.setattr(events, "get_conn", lambda: connection)
    connection.__enter__.return_value = connection
    poll = {**payload, "description": "Agenda amended", "updated": "v2",
            "attendees": list(reversed(payload["attendees"]))}
    events.ingest_calendar_event(provider, "calendar", poll, outcomes=outcomes)
    cursor.execute.assert_called_once()
    stored["raw"] = json.loads(cursor.execute.call_args.args[1][0])
    assert stored["raw"]["calendarUpdatedAt"] == "v2"
    events.ingest_calendar_event(provider, "calendar", poll, outcomes=outcomes)
    cursor.execute.assert_called_once()
    assert outcomes["raw_updates"] == 1 and outcomes["unchanged"] == 2
    assert len(states) == 4 and stored["title"] == "Pilot debrief" and stored["summary"] == "Notes from the pilot"
    events.ingest_calendar_event(provider, "calendar", {**poll, "start": {"dateTime": "2026-12-01T11:00:00Z"}})
    assert len(states) == 5 and stored["start_date"].hour == 11 and stored["title"] == "Pilot debrief"


def test_calendar_overlapping_pages_choose_latest_per_occurrence():
    first = {"id": "a", "recurringEventId": "series", "updated": "2026-02-01T10:00:00Z"}
    second = {**first, "id": "b"}
    cancelled = {**first, "updated": "2026-02-01T11:00:00Z", "status": "cancelled"}
    assert list(events.calendar_occurrences([first, second, cancelled, first])) == [cancelled, second]


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_delayed_calendar_response_cannot_restore_cancelled_occurrence(provider, monkeypatch):
    monkeypatch.setattr(events, "_get_event_id_by_external_id", lambda _: "occurrence")
    monkeypatch.setattr(events, "_get_event_by_id", lambda _: {
        "is_cancelled": True, "raw": {"calendarUpdatedAt": "2026-02-01T11:00:00Z"},
    })
    monkeypatch.setattr(events, "ingest_event", lambda _: pytest.fail("stale update"))
    assert events.ingest_calendar_event(provider, "calendar", {
        "id": "a", "start": {"dateTime": "2026-02-01T16:00:00Z"},
        "updated": "2026-02-01T11:30:00+01:00", "status": "confirmed",
    }) == "occurrence"
