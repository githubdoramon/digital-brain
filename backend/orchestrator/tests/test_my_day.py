"""The launcher reads the same shared events and owner-visible project records as the app."""

from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import todos
from auth import get_current_user
from routes import my_day
from routes.todos import create_todos_router
from tests.test_intelligence import OTHER, OWNER, database  # noqa: F401


@pytest.fixture
def client(database, monkeypatch):  # noqa: F811
    monkeypatch.setattr(my_day, "get_conn", database)
    monkeypatch.setattr(todos, "get_conn", database)
    with database() as conn:
        conn.execute("""
            ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}', ADD COLUMN end_date timestamptz;
            CREATE TABLE proposed_events(proposal_id text,user_email text,status text,expires_at timestamptz);
            CREATE TABLE contact_enrichment_proposals(user_email text,status text,expires_at timestamptz,contact_id text,kind text DEFAULT 'profession',related_contact_id text);
            INSERT INTO events(id,title,start_date,end_date,raw) VALUES
              ('overnight','Overnight','2026-03-28T23:00Z','2026-03-29T02:00Z','{}'),
              ('ended','Ended','2026-03-28T22:00Z','2026-03-29T00:00Z','{}'),
              ('tomorrow','Tomorrow','2026-03-29T23:00Z',NULL,'{}'),
              ('holiday','Holiday','2026-03-29T00:00Z','2026-03-30T00:00Z',
                 '{"all_day":true,"calendarStartDay":"2026-03-29","calendarEndDay":"2026-03-30"}');
            INSERT INTO events(id,start_date,is_cancelled) VALUES ('cancelled','2026-03-29T10:00Z',true);
        """)
        for idx, owner in enumerate((OWNER, OTHER)):
            conn.execute(
                """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
                VALUES (%s,%s,'Beacon','','[]')""",
                (f"p{idx}", owner),
            )
            conn.execute(
                "INSERT INTO project_record_links(project_id,event_id) VALUES (%s,'overnight')",
                (f"p{idx}",),
            )
            conn.execute(
                """INSERT INTO todos(todo_id,description,due_date,project_id) VALUES (%s,'Review','2026-03-29',%s)""",
                (f"t{idx}", f"p{idx}"),
            )
            conn.execute(
                "INSERT INTO proposed_events VALUES (%s,%s,'pending',now()+interval '1 day')", (f'event{idx}', owner)
            )
        conn.execute("""INSERT INTO todos(todo_id,description,status,due_date) VALUES
            ('old','Old','pending','2000-01-01'),('done','Done','done','2000-01-01')""")
        conn.execute(
            """INSERT INTO contact_enrichment_proposals VALUES
            (%s,'pending',now()+interval '1 day','alex'),(%s,'pending',now()-interval '1 day','alex'),
            (%s,'pending',now()+interval '1 day','missing')""",
            (OWNER, OWNER, OWNER),
        )
        conn.execute(
            """INSERT INTO intelligence_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
            VALUES ('suggestion',%s,'task','example','{}','[]','Example')""",
            (OWNER,),
        )
    app = FastAPI()
    app.include_router(my_day.router)
    app.include_router(create_todos_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    return TestClient(app)


def agenda(client, zone="Europe/Lisbon", **params):
    return client.get(
        "/mobile/my-day", params={"timezone": zone, "day": date(2026, 3, 29), **params}
    )


def test_day_boundaries_membership_and_review(client):
    result = agenda(client)
    assert result.headers["cache-control"] == "private, no-store"
    data = result.json()
    assert [(r["id"], r["project_id"]) for r in data["items"]] == [
        ("overnight", "p0"),
        ("t0", "p0"),
        ("holiday", None),
    ]
    assert data["pending"] == 3 and not data["has_more"]
    assert data["items"][-1]["all_day"]
    assert "holiday" not in [
        r["id"] for r in agenda(client, "America/New_York", day="2026-03-28").json()["items"]
    ]
    assert agenda(client, "Invalid/Zone").status_code == 422


def test_today_hides_finished_timed_events_but_keeps_all_day_and_history(client, database):  # noqa: F811
    with database() as conn:
        conn.execute("""
            INSERT INTO events(id,title,start_date,end_date,raw) VALUES
              ('finished','Finished',now()-interval '1 hour',now()-interval '1 minute','{}'),
              ('no_end_old','No end old',now()-interval '11 minutes',NULL,'{}'),
              ('no_end_recent','No end recent',now()-interval '5 minutes',NULL,'{}'),
              ('in_progress','In progress',now()-interval '1 minute',now()+interval '1 hour','{}'),
              ('all_day_today','All day',date_trunc('day',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',NULL,
               jsonb_build_object('all_day',true,'calendarStartDay',to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD')))
        """)
    # Use UTC for both the selected day and event boundaries.
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).date().isoformat()
    ids = {row['id'] for row in agenda(client, 'UTC', day=today).json()['items']}
    assert not {'finished', 'no_end_old'} & ids
    assert {'no_end_recent', 'in_progress', 'all_day_today'} <= ids


def test_overdue_completion_and_visibility(client):
    assert client.patch("/mobile/todos/t1/status", json={"status": "completed"}).status_code == 404
    result = agenda(client, overdue=True).json()
    assert result["overdue"] == len(result["items"])
    assert {"old"} <= {r["id"] for r in result["items"]}
    assert client.patch("/mobile/todos/old/status", json={"status": "completed"}).status_code == 200
    refreshed = agenda(client, overdue=True).json()
    assert refreshed["overdue"] == result["overdue"] - 1
    assert all(r["id"] != "old" for r in refreshed["items"])


def test_stable_paging_and_additional_project_links(client, database):  # noqa: F811
    with database() as conn:
        conn.execute(
            """
            INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
            VALUES ('second',%s,'Delta','','[]')
        """,
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,event_id) VALUES ('second','overnight')"
        )
        conn.execute("""
            INSERT INTO todos(todo_id,description,due_date)
            SELECT 'new_' || n,'Example task',date '2026-03-29' FROM generate_series(1,55) n
        """)
    first = agenda(client).json()
    second = agenda(client, offset=50).json()
    items = first["items"] + second["items"]
    assert first["has_more"] and not second["has_more"]
    assert len(first["items"]) == 50
    assert len({(r["id"], r["project_id"]) for r in items}) == len(items) == 59
    assert {r["project_id"] for r in items if r["id"] == "overnight"} == {"p0", "second"}


def test_expanded_agenda_prioritizes_selected_day_and_pages_other_open_tasks(client, database):  # noqa: F811
    with database() as conn:
        conn.execute("""
            INSERT INTO todos(todo_id,description,due_date,project_id) VALUES
                ('later','Later','2026-03-30','p0'),('undated','Unscheduled',NULL,'p0'),
                ('private','Private',NULL,'p1');
            INSERT INTO todos(todo_id,description,due_date)
                SELECT 'due_' || n,'Day task','2026-03-29' FROM generate_series(1,48) n;
        """)
    opts = {"include_other_tasks": True}
    first = agenda(client, **opts).json()
    second = agenda(client, offset=50, **opts).json()
    assert first["has_more"] and not second["has_more"]
    rows = first["items"] + second["items"]
    day_count = 48 + 3  # added tasks, two events and the existing due task
    assert all(r["kind"] == "event" or r["due_date"] == "2026-03-29" for r in rows[:day_count])
    assert [r["id"] for r in rows[day_count:]] == ["later", "undated", "old"]
    assert len({(r["id"], r["project_id"]) for r in rows}) == len(rows)
    assert not {"private", "done", "t1"} & {r["id"] for r in rows}
    tomorrow = agenda(client, day="2026-03-30", **opts).json()["items"]
    assert tomorrow[0]["id"] == "later"
    assert "later" not in {r["id"] for r in agenda(client).json()["items"]}
    assert agenda(client, overdue=True, **opts).json() == agenda(client, overdue=True).json()
