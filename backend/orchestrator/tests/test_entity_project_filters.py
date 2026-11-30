"""Project filters compose with entity search and cannot reveal another owner's links."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

import documents
from auth import get_current_user
from routes import contacts, events, places
from routes.documents import create_documents_router
from tests.test_intelligence import OTHER, OWNER, database  # noqa: F401


def test_entity_filters_follow_owned_project_records(database, monkeypatch):  # noqa: F811
    with database() as conn:
        conn.execute("""
            ALTER TABLE events ADD COLUMN end_date timestamptz, ADD COLUMN place_id text;
            ALTER TABLE places ADD COLUMN aliases text[], ADD COLUMN description text, ADD COLUMN address text,
                ADD COLUMN city text, ADD COLUMN country text, ADD COLUMN lat float8, ADD COLUMN lon float8;
            ALTER TABLE documents ADD COLUMN file_name text DEFAULT 'notes.txt', ADD COLUMN file_mime text,
                ADD COLUMN file_size int, ADD COLUMN tags text[], ADD COLUMN updated_at timestamptz DEFAULT now(),
                ADD COLUMN enhancement_status text, ADD COLUMN enhancement_error text, ADD COLUMN content_tsv tsvector;
            CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql IMMUTABLE AS 'SELECT $1';
            CREATE TABLE event_contacts(event_id text, contact_id text);
            CREATE TABLE document_contacts(document_id text, contact_id text, role text, source text, confidence float8);
            CREATE TABLE todo_places(todo_id text, place_id text);
            INSERT INTO places(place_id) VALUES ('office'), ('school');
            INSERT INTO events(id,place_id) VALUES ('meeting','office'), ('appointment','school');
            INSERT INTO documents(document_id,title) VALUES ('brief','Brief'), ('letter','Letter');
            INSERT INTO documents(document_id,title)
                SELECT 'unrelated-' || n, 'Other notes' FROM generate_series(1,60) n;
            UPDATE documents SET content_tsv = to_tsvector('english',
                CASE WHEN document_id='brief' THEN 'notes' ELSE repeat('notes ',10) END);
            INSERT INTO contacts(contact_id,display_name) VALUES ('pat','Pat'), ('sam','Sam');
            INSERT INTO event_contacts VALUES ('meeting','alex'), ('appointment','sam');
            INSERT INTO document_contacts(document_id,contact_id) VALUES ('brief','pat'), ('letter','sam');
        """)
        for project_id, owner, event, doc in [
            ("a", OWNER, "meeting", "brief"),
            ("b", OTHER, "appointment", "letter"),
        ]:
            conn.execute(
                """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
                    VALUES (%s,%s,'Project','','[]')""",
                (project_id, owner),
            )
            conn.execute(
                "INSERT INTO project_record_links(project_id,event_id) VALUES (%s,%s)",
                (project_id, event),
            )
            conn.execute(
                "INSERT INTO project_record_links(project_id,document_id) VALUES (%s,%s)",
                (project_id, doc),
            )
        conn.execute("""
            INSERT INTO todos(todo_id,description,project_id,assignee_kind,assignee_ref)
                VALUES ('visit','Visit','a','contact','alex');
            INSERT INTO todo_places VALUES ('visit','school');
        """)

    for module in (contacts, places, events, documents):
        monkeypatch.setattr(module, "get_conn", database)
    monkeypatch.setattr(
        contacts.contacts_service,
        "_load_contacts",
        lambda contact_ids, **_: [{"contact_id": value} for value in contact_ids],
    )
    app = FastAPI()
    for router in (
        contacts.create_contacts_router(),
        places.create_places_router(),
        events.create_events_router(),
        create_documents_router(),
    ):
        app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    for path, key, id_field, expected in (
        ("events/search", "events", "id", {"meeting"}),
        ("documents", "documents", "document_id", {"brief"}),
        ("places", "places", "place_id", {"office", "school"}),
        ("contacts", "contacts", "contact_id", {"alex", "pat"}),
    ):
        result = client.get("/mobile/" + path, params={"project_ids": ["a", "b"]})
        assert result.status_code == 200, result.text
        assert {row[id_field] for row in result.json()[key]} == expected
        assert client.get("/mobile/" + path, params={"project_ids": "b"}).json()[key] == []

    def no_vector_matches(query, limit, candidates):
        assert candidates == ["brief"]
        return {}

    monkeypatch.setattr(documents, "_vector_search_documents", no_vector_matches)
    body = {"query": "notes", "project_ids": ["a", "b"], "contact_ids": ["pat"]}
    assert [
        row["document_id"]
        for row in client.post("/mobile/documents/search", json=body).json()["documents"]
    ] == ["brief"]
    body["contact_ids"] = ["sam"]
    assert client.post("/mobile/documents/search", json=body).json()["documents"] == []
