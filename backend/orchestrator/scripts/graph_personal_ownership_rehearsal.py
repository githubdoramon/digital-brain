"""Rehearse legacy adoption and two-account isolation in disposable PostgreSQL."""

from unittest.mock import patch

from graph_clean_install import install
from graph_rehearsal_db import local_rehearsal
from psycopg.errors import InsufficientPrivilege

OWNER = "personal-owner@example.invalid"
OTHER = "personal-other@example.invalid"


def run():
    from graph_request_context import as_viewer

    with local_rehearsal("graph_release_fixture_", (OWNER, OTHER), empty=True, graph_schema="brain_graph") as (params, target):
        import contacts
        import db
        import events
        import google_place_cache
        from db_migrations import run_pending_migrations
        from places import ingest_place
        from schemas import ContactIn, PlaceIn, TodoIn
        from todos import ingest_todo

        install(params, target, convert_now=False)
        run_pending_migrations(through="0113", graph_startup=lambda *_: None)
        with db.get_conn() as conn:
            conn.execute("INSERT INTO contacts(contact_id,display_name,comments) VALUES('legacy-contact','Fixture contact','Fixture note')")
            conn.execute("INSERT INTO events(id,start_date,title) VALUES('legacy-event',now(),'Legacy meeting')")
            conn.execute("INSERT INTO todos(todo_id,description,analysis_owner) VALUES('explicit-task','Fixture task',%s)", (OTHER,))
            conn.execute("INSERT INTO documents(document_id,title,file_path,file_name) VALUES('legacy-document','Fixture document','fixture-file','fixture.txt')")
            conn.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
            conn.execute("SELECT graph_change_association('EVENT_CONTACT','legacy-event','legacy-contact',true,'{}')")
            conn.commit()

        assert run_pending_migrations(through="0116") == ["0114_personal_record_ownership.sql", "0116_learning_context_indexes.sql"]
        assert run_pending_migrations(through="0116") == []
        with db.get_conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM graph_scopes WHERE owner_email IS NULL").fetchone()["n"] == 0
            assert {
                r["owner_email"] for r in conn.execute(
                    "SELECT owner_email FROM intelligence_sources WHERE entity_id IN ('legacy-contact','legacy-event','legacy-document')"
                )
            } == {OWNER}
            contact_node = conn.execute("""SELECT node_id FROM graph_node_origins
                WHERE relation='contacts' AND row_key='["legacy-contact"]'""").fetchone()["node_id"]
            task_node = conn.execute("""SELECT node_id FROM graph_node_origins
                WHERE relation='todos' AND row_key='["explicit-task"]'""").fetchone()["node_id"]

        with as_viewer(OWNER), db.get_conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM contacts").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM graph_event_records").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM graph_event_contacts").fetchone()["n"] == 1
            assert conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (contact_node,)).fetchone()["allowed"]
            assert not conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (task_node,)).fetchone()["allowed"]

        with as_viewer(OTHER), db.get_conn() as conn:
            for table in ("contacts", "events", "graph_event_records", "documents", "intelligence_sources"):
                assert conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0
            assert conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (task_node,)).fetchone()["allowed"]
            assert not conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (contact_node,)).fetchone()["allowed"]
            assert conn.execute("UPDATE events SET title='Wrong account' WHERE id='legacy-event'").rowcount == 0
            try:
                with conn.transaction():
                    conn.execute("INSERT INTO graph_required_inputs VALUES(%s,%s)", (task_node, contact_node))
            except InsufficientPrivilege:
                pass
            else:
                raise AssertionError("Created a cross-account dependency")

        provider_event = {
            "id": "same-event", "summary": "Same calendar occurrence", "status": "confirmed",
            "start": {"dateTime": "2026-12-12T10:00:00+00:00"},
            "end": {"dateTime": "2026-12-12T11:00:00+00:00"},
        }
        created = {}
        with patch.object(events, "_generate_event_embedding", return_value=None), patch.object(
            contacts, "_generate_contact_embedding", return_value=None
        ):
            for owner in (OWNER, OTHER):
                with as_viewer(owner), patch.object(events, "_load_current_user_from_env", return_value={"email": owner}):
                    contact = ContactIn(contact_id="same-contact", display_name="Same name", external_id="same-provider-contact")
                    contacts.ingest_contact(contact)
                    event_id = events.ingest_calendar_event("google", "shared-provider-calendar", provider_event)
                    assert event_id == events.ingest_calendar_event("google", "shared-provider-calendar", provider_event)
                    task = TodoIn(todo_id="same-task", description="Personal follow-up", event_ids=[event_id])
                    ingest_todo(task, user_email=owner)
                    place = PlaceIn(place_id="same-place", name="Same place")
                    ingest_place(place)
                    google_place_cache.link_canonical_place("same-provider-place", place.place_id)
                    created[owner] = (contact.contact_id, event_id, task.todo_id, place.place_id)

        assert all(left != right for left, right in zip(created[OWNER], created[OTHER], strict=True))
        for owner, foreign in ((OWNER, OTHER), (OTHER, OWNER)):
            with as_viewer(owner), db.get_conn() as conn:
                private_contact, private_event, private_task, private_place = created[owner]
                assert db.record_job_owner("events", private_event) == owner
                assert not db.record_job_owner("events", created[foreign][1])
                assert conn.execute("SELECT owner_email FROM contacts WHERE contact_id=%s", (private_contact,)).fetchone()["owner_email"] == owner
                assert conn.execute("SELECT owner_email FROM intelligence_sources WHERE entity_id=%s", (private_event,)).fetchone()["owner_email"] == owner
                assert conn.execute("SELECT owner_email FROM todos WHERE todo_id=%s", (private_task,)).fetchone()["owner_email"] == owner
                assert events.get_event_by_id(created[foreign][1]) is None
                assert google_place_cache.get_canonical_place_id("same-provider-place") == private_place

    print("Personal ownership migration, graph constraints, imports, and two-account isolation passed")


if __name__ == "__main__":
    run()
