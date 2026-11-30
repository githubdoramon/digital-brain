from datetime import datetime, timezone

import microsoft_calendar


def test_list_calendars_marks_the_default_calendar_across_pages(monkeypatch):
    calls = []
    next_link = f"{microsoft_calendar.GRAPH_BASE}/me/calendars?$skiptoken=next"

    def graph_get(owner, url, *, params):
        calls.append((owner, url, params))
        if url == next_link:
            return {"value": [{"id": "work", "name": "Work", "isDefaultCalendar": False}]}
        return {
            "value": [{"id": "main", "name": "Calendar", "isDefaultCalendar": True}],
            "@odata.nextLink": next_link,
        }

    monkeypatch.setattr(microsoft_calendar, "_graph_get", graph_get)

    calendars = microsoft_calendar.list_calendars("owner@example.com")

    assert [(calendar["id"], calendar["primary"]) for calendar in calendars] == [
        ("main", True),
        ("work", False),
    ]
    assert "isDefaultCalendar" in calls[0][2]["$select"].split(",")
    assert calls[1] == ("owner@example.com", next_link, None)


def test_calendar_view_preserves_modification_timestamp_without_select(monkeypatch):
    updated = "2026-11-27T10:00:00Z"

    def graph_get(owner, url, *, params, immutable_ids):
        assert owner == "owner@example.com"
        assert url.endswith("/me/calendars/secondary%2Fcalendar/calendarView")
        assert params["startDateTime"] == "2026-11-26T00:00:00Z"
        assert params["endDateTime"] == "2026-11-28T00:00:00Z"
        assert "$select" not in params
        assert immutable_ids
        return {
            "value": [
                {
                    "id": "occurrence",
                    "subject": "Team meeting",
                    "start": {"dateTime": "2026-11-27T11:00:00", "timeZone": "UTC"},
                    "seriesMasterId": "series",
                    "lastModifiedDateTime": updated,
                },
            ],
        }

    monkeypatch.setattr(microsoft_calendar, "_graph_get", graph_get)

    [event] = microsoft_calendar.list_events(
        "owner@example.com",
        "secondary/calendar",
        time_min=datetime(2026, 11, 26, tzinfo=timezone.utc),
        time_max=datetime(2026, 11, 28, tzinfo=timezone.utc),
    )

    assert event["id"] == "occurrence"
    assert event["summary"] == "Team meeting"
    assert event["recurringEventId"] == "series"
    assert event["updated"] == updated


def test_all_day_retains_original_civil_dates_when_graph_returns_utc():
    event = microsoft_calendar._normalize_event({
        "isAllDay": True,
        "originalStartTimeZone": "Tokyo Standard Time",
        "originalEndTimeZone": "Tokyo Standard Time",
        "start": {"dateTime": "2026-03-28T15:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-03-29T15:00:00", "timeZone": "UTC"},
    })
    assert (event["start_day"], event["end_day"]) == ("2026-03-29", "2026-03-30")
