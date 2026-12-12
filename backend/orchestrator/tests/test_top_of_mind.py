"""Authenticated capture on a disposable migrated database, including a second decision point."""

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import messaging_archive as archive
import messaging_sources
import top_of_mind
from auth import get_current_user
from messaging_normalization import Provider
from routes.intelligence import create_intelligence_router
from tests.test_intelligence import OTHER, OWNER, database  # noqa: F401


@pytest.fixture
def client(database, monkeypatch):  # noqa: F811
    monkeypatch.setattr(top_of_mind, "get_conn", database)
    with database() as conn:
        conn.execute("""
            ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}', ADD COLUMN end_date timestamptz;
            CREATE TABLE todo_events(todo_id text, event_id text);
            CREATE TABLE news_topics(topic_id text,label text,enabled boolean,updated_at timestamptz DEFAULT NOW());
        """)
    app = FastAPI()
    app.include_router(create_intelligence_router())
    return TestClient(app)


def test_snapshot_lifecycle_and_scope(database, client):  # noqa: F811
    with database() as conn:
        conn.execute("""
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
    url = "/mobile/intelligence/top-of-mind"
    assert client.post(url).status_code in (401, 403)
    client.app.dependency_overrides[get_current_user] = lambda: {"account_id": OWNER}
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


def test_teams_backfill_uses_source_time_and_current_work(database, client, monkeypatch):  # noqa: F811
    # Ingest two messages together via the normal Teams archive path, then exercise
    # the snapshot with the finding rows the two independent extractors can retain.
    with database() as conn:
        root = Path(__file__).resolve().parents[1] / "db_migrations"
        conn.execute((root / "0100_messaging_source_selection.sql").read_text())
        dates = conn.execute("""SELECT now()-interval '90 days' AS old,
            now()-interval '2 days' AS recent""").fetchone()
    monkeypatch.setattr(messaging_sources, "get_conn", database)
    account = archive.set_connection(OWNER, True, Provider.TEAMS)
    channel = "test-team@teams.channel"
    messaging_sources.replace_discovery(
        OWNER,
        account["account_id"],
        [
            {
                "source_key": "channel",
                "kind": "channel",
                "title": "Test team",
                "archive_chat": channel,
            }
        ],
    )
    version = messaging_sources.set_selected(OWNER, account["account_id"], "channel", True)
    messages = [
        {
            "kind": "message",
            "origin": "history",
            "chat": channel,
            "sender": "member@teams.user",
            "id": key,
            "sent_at": stamp.isoformat(),
            "effective_at": stamp.isoformat(),
            "outgoing": False,
            "name": "Member",
            "title": "Test team",
            "self_jid": "self@teams.user",
            "body": "Please review the form. We use Godot.",
            "attachments": [],
            "reply_id": None,
            "conversation_kind": "channel",
            "forwarded": False,
        }
        for key, stamp in dates.items()
    ]
    archive.stage_records(
        account["account_id"], account["generation"], messages, selection_version=version
    )
    archive.drain_once()
    with database() as conn:
        sources = conn.execute(
            """SELECT source_id,payload->>'sent_at' AS stamp
            FROM intelligence_sources WHERE kind='message' AND owner_email=%s ORDER BY stamp""",
            (OWNER,),
        ).fetchall()
        old, recent = [
            [
                {
                    "source_id": s["source_id"],
                    "part": 0,
                    "kind": "message",
                    "quote": "Please review the form.",
                    "sent_at": s["stamp"],
                }
            ]
            for s in sources
        ]

        def fact(key, predicate, title, evidence, *, category="decision", subject="self"):
            conn.execute(
                """INSERT INTO intelligence_knowledge
                (knowledge_id,user_email,subject_ref,predicate,statement,status,category,evidence)
                VALUES (%s,%s,%s,%s,%s,'current',%s,%s)""",
                (key, OWNER, subject, predicate, title, category, Jsonb(evidence)),
            )

        fact("stale", "open_question.form", "Is the form ready?", old)
        fact("live", "open_question.followup", "Who reviews next?", old + recent)
        fact("resolved", "open_question.review", "Review the form", recent)
        fact("other_ask", "open_question.other", "Review the schedule", recent)
        fact("renewed", "open_question.renewed", "Approve the draft", old + recent)
        fact("engine", "uses_engine", "We use Godot.", [{**old[0], "quote": "We use Godot."}])
        fact("expired", "goal", "Past objective", recent)
        conn.execute(
            "UPDATE intelligence_knowledge SET valid_until=NOW()-interval '1 day' WHERE knowledge_id='expired'"
        )
        conn.execute(
            """INSERT INTO todos(todo_id,description,status,analysis_owner) VALUES
            ('finished','Review the form','completed',%s),('previous','Approve the draft','completed',%s),
            ('ongoing','Deliver the drawings','pending',%s)""",
            (OWNER, OWNER, OWNER),
        )
        conn.execute(
            """INSERT INTO intelligence_task_evidence(todo_id,user_email,action,evidence)
            VALUES ('finished',%s,'created',%s),('previous',%s,'created',%s)""",
            (OWNER, Jsonb(recent), OWNER, Jsonb(old)),
        )
        conn.execute(
            """INSERT INTO events(id,title,start_date) VALUES ('visit','Visit',now()+interval '3 days')"""
        )
        fact("prep", "open_question.prep", "Which form should I bring?", old, subject="event:visit")
        for key, proof, fields in [
            ("old-proposal", old, {"review_evidence": recent}),
            ("new-proposal", recent, {}),
            (
                "due-proposal",
                old,
                {"due_date": (dates["recent"].date() + timedelta(days=7)).isoformat()},
            ),
        ]:
            conn.execute(
                """INSERT INTO intelligence_proposals
                (proposal_id,user_email,kind,dedupe_key,payload,evidence,reason,work_reviewed_at)
                VALUES (%s,%s,'task',%s,%s,%s,'Review',now())""",
                (
                    key,
                    OWNER,
                    key,
                    Jsonb({"work_basis": "owner_task", "statement": key, **fields}),
                    Jsonb(proof),
                ),
            )
    client.app.dependency_overrides[get_current_user] = lambda: {"account_id": OWNER}
    result = client.post("/mobile/intelligence/top-of-mind").json()
    attention = {g["item"]["id"]: g for g in result["attention"]}
    assert set(attention) == {
        "knowledge:live",
        "knowledge:other_ask",
        "knowledge:renewed",
        "event:visit",
        "task:ongoing",
    }
    assert [r["id"] for r in attention["event:visit"]["related"]] == ["knowledge:prep"]
    assert {g["item"]["id"] for g in result["unconfirmed"]} == {
        "proposal:new-proposal",
        "proposal:due-proposal",
    }
    assert [g["item"]["id"] for g in result["following"]] == ["knowledge:engine"]
    assert result["following"][0]["item"]["evidence_at"] == dates["old"].isoformat()
    assert attention["knowledge:live"]["item"]["evidence_at"] == dates["recent"].isoformat()


def test_source_time_before_candidate_limit(database, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(top_of_mind, "PER_KIND", 1)
    with database() as conn:
        conn.execute("""INSERT INTO documents(document_id,title,content,document_date) VALUES
            ('old','Old note','Original text',now()-interval '90 days'),
            ('current','Current note','Original text',now()-interval '2 days'),
            ('edited','Revised note','Original text',now()-interval '1 hour')""")
        conn.execute(
            """INSERT INTO intelligence_knowledge(knowledge_id,user_email,subject_ref,
                predicate,statement,status,importance,evidence,updated_at)
            SELECT entity_id,%s,'self','uses_'||entity_id,entity_id,'current',
                   CASE WHEN entity_id='old' THEN 10 ELSE 5 END,
                   jsonb_build_array(jsonb_build_object('source_id',source_id,'quote','Original text','part',0,'kind','document')),
                   CASE WHEN entity_id='current' THEN now()-interval '1 day' ELSE now() END
            FROM intelligence_sources WHERE kind='document'""",
            (OWNER,),
        )
        conn.execute("UPDATE documents SET content='Revised' WHERE document_id='edited'")
    client.app.dependency_overrides[get_current_user] = lambda: {"account_id": OWNER}
    result = client.post("/mobile/intelligence/top-of-mind").json()
    assert [g["item"]["id"] for g in result["following"]] == ["knowledge:current"]
    assert result["limited"] == ["knowledge"]
