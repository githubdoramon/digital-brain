"""Authenticated capture on a disposable migrated database, including a second decision point."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import top_of_mind
from auth import get_current_user
from routes.intelligence import create_intelligence_router
from tests.test_intelligence import OTHER, OWNER, database  # noqa: F401


def test_snapshot_lifecycle_and_scope(database, monkeypatch):  # noqa: F811
    monkeypatch.setattr(top_of_mind, "get_conn", database)
    with database() as conn:
        conn.execute("""
            ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}', ADD COLUMN end_date timestamptz;
            CREATE TABLE todo_events(todo_id text, event_id text);
            CREATE TABLE news_topics(topic_id text,label text,enabled boolean,updated_at timestamptz DEFAULT NOW());
            INSERT INTO news_topics VALUES ('science','Science',true,now()),('old','Old',false,now());
            INSERT INTO events(id,title,start_date) VALUES ('visit','Clinic visit',now()+interval '3 days');
            INSERT INTO todos(todo_id,description,status) VALUES ('form','Bring the form','pending'),('done','Done','done');
            INSERT INTO todo_events VALUES ('form','visit');
            INSERT INTO contacts(contact_id,display_name,emails) VALUES ('me','Reader',ARRAY['reader@example.com']);
            UPDATE contacts SET birthday_month=extract(month FROM (now() AT TIME ZONE 'Europe/Lisbon')::date+15),
                birthday_day=extract(day FROM (now() AT TIME ZONE 'Europe/Lisbon')::date+15) WHERE contact_id='alex';
            INSERT INTO contact_relationships(relationship_id,from_contact_id,to_contact_id,relationship_type)
                VALUES ('friend','alex','me','Close friend');
            INSERT INTO documents(document_id,title,content) VALUES ('engine','Engine notes','This game uses this engine.');
        """)
        for project_id, owner in (("beacon", OWNER), ("other", OTHER)):
            conn.execute(
                """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence,status)
                VALUES (%s,%s,%s,'','[]','ongoing')""",
                (project_id, owner, project_id),
            )
            conn.execute(
                "INSERT INTO project_record_links(project_id,event_id) VALUES (%s,'visit')",
                (project_id,),
            )
        conn.execute(
            "INSERT INTO todos(todo_id,description,project_id) VALUES ('private','Other owner task','other')"
        )
        source_id = conn.execute(
            "SELECT source_id FROM intelligence_sources WHERE kind='document'"
        ).fetchone()["source_id"]
        proof = Jsonb(
            [
                {
                    "kind": "document",
                    "source_id": source_id,
                    "quote": "This game uses this engine.",
                    "part": 0,
                }
            ]
        )
        for owner, fact in ((OWNER, "engine"), (OTHER, "private")):
            conn.execute(
                """INSERT INTO intelligence_knowledge
                (knowledge_id,user_email,subject_ref,predicate,statement,status,evidence)
                VALUES (%s,%s,%s,'uses_engine','Uses the engine','current',%s)""",
                (fact, owner, "project:beacon" if owner == OWNER else "self", proof),
            )
        conn.execute(
            """INSERT INTO intelligence_proposals
            (proposal_id,user_email,kind,dedupe_key,payload,evidence,reason,work_reviewed_at)
            VALUES ('wait',%s,'task','wait',%s,%s,'Waiting for the clinic to reply.',now())""",
            (
                OWNER,
                Jsonb(
                    {"statement": "Clinic will send the form", "work_basis": "tracked_dependency"}
                ),
                proof,
            ),
        )
        conn.execute(
            "INSERT INTO intelligence_state(user_email,started_at,seeded) VALUES (%s,now()-interval '1 day',true)",
            (OWNER,),
        )
        conn.execute(
            """INSERT INTO knowledge_learning(user_email,source_id,part,status,historical,attempts)
            VALUES (%s,%s,0,'failed',true,3) ON CONFLICT (user_email,source_id,part)
            DO UPDATE SET status='failed',historical=true,attempts=3""",
            (OWNER, source_id),
        )
        conn.execute(
            """INSERT INTO intelligence_failures(user_email,source_id,part,knowledge_only,error_code)
            VALUES (%s,%s,0,false,'invalid_finding')""",
            (OWNER, source_id),
        )
    app = FastAPI()
    app.include_router(create_intelligence_router())
    client = TestClient(app)
    url = "/mobile/intelligence/top-of-mind"
    assert client.post(url).status_code in (401, 403)
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    assert client.post(url, params={"timezone": "bad/timezone"}).status_code == 422
    response = client.post(url)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    first = response.json()
    groups = {g["item"]["id"]: g["related"] for g in first["attention"]}
    assert groups.keys() == {"project:beacon", "birthday:alex"}
    related = {r["id"]: r for r in groups["project:beacon"]}
    assert related.keys() == {"task:form", "event:visit", "knowledge:engine"}
    assert related["knowledge:engine"]["citations"][0]["source_id"] == source_id
    assert related["task:form"]["subjects"] == ["self", "event:visit"]
    assert [g["item"]["id"] for g in first["unconfirmed"]] == ["proposal:wait"]
    assert [g["item"]["id"] for g in first["following"]] == ["topic:science"]
    assert first["coverage"]["work"]["last_review_cutoff"] is None
    assert first["coverage"]["work"]["paused"] == 1
    assert first["coverage"]["history"]["paused"] == first["coverage"]["history"]["remaining"] == 1
    assert not first["limited"]
    with database() as conn:
        conn.execute(
            "UPDATE intelligence_proposals SET status='dismissed' WHERE proposal_id='wait'"
        )
        conn.execute("UPDATE todos SET status='completed' WHERE todo_id='form'")
        conn.execute("UPDATE documents SET content='Engine removed.' WHERE document_id='engine'")
    second = client.post(url).json()
    assert second["unconfirmed"] == []
    project = next(
        group for group in second["attention"] if group["item"]["id"] == "project:beacon"
    )
    assert [r["id"] for r in project["related"]] == ["event:visit"]
    assert second["captured_at"] != first["captured_at"]
    with database() as conn:
        conn.execute("""INSERT INTO news_topics(topic_id,label,enabled)
            SELECT 'topic_'||n,'Subject '||n,true FROM generate_series(1,65) n""")
    third = client.post(url).json()
    assert third["limited"] == ["topic"]
    assert len(third["following"]) == third["limit_per_kind"]
