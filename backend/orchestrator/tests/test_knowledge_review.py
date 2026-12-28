# ruff: noqa: F811
"""Clarification answers never replace source evidence or another account's answer."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import intelligence_model
import knowledge
import knowledge_jobs as jobs
import knowledge_waits
from auth import get_current_user
from routes.knowledge import create_knowledge_router
from tests.test_intelligence import (  # noqa: F401
    OTHER,
    OWNER,
    database,
    deferred,
    finding,
    setup_owner,
)
from tests.test_knowledge_waits import chat


@pytest.fixture
def review(database, monkeypatch):
    setup_owner(database)
    monkeypatch.setattr(db, "get_conn", database)
    with database() as conn:
        conn.execute("ALTER TABLE contacts ADD COLUMN owner_email text")
        conn.execute("UPDATE contacts SET owner_email=%s", (OWNER,))
        conn.execute(
            "INSERT INTO contacts(contact_id,display_name,owner_email) VALUES ('two','Alex Grey',%s),('private','Alex Stone',%s)",
            (OWNER, OTHER),
        )
        sid = chat(conn, "one", "Alex likes quiet keyboards.")
    ref = f"{sid}:0"
    claim = deferred(ref)["deferred_claims"][0]
    claim["candidate_refs"] = ["contact:alex", "contact:two"]
    monkeypatch.setattr(
        intelligence_model,
        "call_llm_json",
        lambda *a, **k: {"findings": [], "deferred_claims": [claim]},
    )
    assert jobs.process_once([OWNER])
    app = FastAPI()
    app.include_router(create_knowledge_router())
    user = {"email": OWNER}
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app), user, ref


URL = "/mobile/knowledge/questions"


@pytest.mark.parametrize("match", [True, False])
def test_answer_requires_same_contact_and_validated_evidence(review, database, monkeypatch, match):
    client, user, ref = review
    page = client.get(URL).json()
    assert page["active"] == 1 and page["archived"] == 0
    q = page["question"]
    assert q["excerpt"] == "Alex likes quiet keyboards."
    assert len(q["contacts"]) == 2
    answer = {**q, "action": "confirm", "contact_id": "alex", "display_name": "Alex Carter"}
    user["email"] = OTHER
    assert client.get(URL).json()["active"] == 0
    assert client.post(URL, json=answer).status_code == 409
    user["email"] = OWNER
    assert (
        client.post(
            URL, json={**answer, "contact_id": "private", "display_name": "Alex Stone"}
        ).status_code
        == 409
    )
    assert client.post(URL, json={**answer, "display_name": "Renamed"}).status_code == 409
    assert client.post(URL, json=answer).status_code == 200
    assert client.post(URL, json=answer).status_code == 409
    assert not knowledge.list_items(OWNER)
    seen = []

    def extract(body, **kwargs):
        payload = json.loads(body)
        seen.append(payload["confirmed_wait_ref"])
        item = {
            **finding({"ref": ref, "text": "fixture"}),
            "subject_ref": "contact:alex" if match else "contact:two",
            "statement": "Alex likes quiet keyboards.",
            "evidence": [{"ref": ref, "span_index": 0, "quote": None}],
        }
        result = {"findings": [item], "deferred_claims": []}
        if "candidates" not in payload:
            result["wait_outcome"] = "resolved"
        return result

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert seen == ["contact:alex", "contact:alex"]
    assert len(knowledge.list_items(OWNER)) == int(match)
    assert client.get(URL).json()["active"] == int(not match)


def test_archive_restore_and_stale_question(review, database):
    client, _, _ = review
    q = client.get(URL).json()["question"]
    assert client.post(URL, json={**q, "action": "archive"}).status_code == 200
    with database() as conn:
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], [{"source_id": 9876}])
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] is None
    archived = client.get(URL + "?archived=true").json()
    assert archived["active"] == 0 and archived["archived"] == 1
    assert client.post(URL, json={**archived["question"], "action": "restore"}).status_code == 200
    assert client.post(URL, json={**q, "action": "archive"}).status_code == 409
    with database() as conn:
        conn.execute(
            "UPDATE knowledge_waits SET review_until=now()-interval '1 day',checked_at=now()"
        )
    assert client.get(URL).json()["archived"] == 1
    with database() as conn:
        conn.execute("UPDATE conversation_messages SET content='Revised source.'")
    assert client.get(URL + "?archived=true").json()["question"] is None
    assert client.post(URL, json={**archived["question"], "action": "restore"}).status_code == 409


def test_recheck_once(review, database):
    with database() as conn:
        conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {
            "contact": "identity_review"
        }
        conn.execute("UPDATE knowledge_learning SET status='deferred'")
        conn.execute("UPDATE knowledge_waits SET wake=NULL")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0


@pytest.mark.parametrize("outgoing,forwarded", [(False, False), (False, True), (True, False)])
def test_verified_author_supports_only_original_incoming_messages(
    database, monkeypatch, outgoing, forwarded
):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(database, body="I prefer quiet keyboards.", outgoing=outgoing, forwarded=forwarded)
    with database() as conn:
        conn.execute("UPDATE messaging_identities SET contact_id='alex' WHERE NOT is_self")
    batch = intelligence.next_batch(OWNER, FUTURE)
    row = batch[0]
    row["pending_claim"] = deferred(row["ref"])["deferred_claims"][0]
    row["confirmed_wait_ref"] = "contact:alex"
    sender = row["payload"]["identity_id"]
    calls = []

    def extract(body, **kwargs):
        payload = json.loads(body)
        calls.append(payload["sources"][0]["metadata"].get("sender_contact_ref"))
        item = {
            **finding(row),
            "subject_ref": f"identity:{sender}",
            "statement": "The author prefers quiet keyboards.",
            "evidence": [{"ref": row["ref"], "span_index": 0, "quote": None}],
        }
        result = {"findings": [item], "deferred_claims": []}
        if "candidates" not in payload:
            result["wait_outcome"] = "resolved"
        return result

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    expected = not (outgoing or forwarded)
    assert calls == (["contact:alex"] if expected else [None]) * 2
    assert bool(items) == expected
    assert context["wait_review"]["decision"] == "resolved"
    assert context["wait_review"]["linked_sender"] is expected
    assert context["wait_review"]["stage"] == ("validated" if expected else "confirmed_contact")
    assert context["wait_outcome"] == ("resolved" if expected else "waiting")


def test_sibling_questions_share_navigation_but_keep_independent_answers(review, database):
    client, _, _ = review
    with database() as conn:
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts)
            SELECT user_email,source_id,part,'sibling',claim || '{"statement":"Sam likes puzzles.","missing":"Which Sam?","candidate_refs":[]}', '{}'
            FROM knowledge_waits""")
    counts = client.get(URL + "?counts_only=true").json()
    assert counts["active"] == 2 and counts["question"] is None
    questions = [client.get(URL + f"?offset={i}").json()["question"] for i in range(2)]
    assert [q["source_position"] for q in questions] == [1, 2]
    assert all(q["source_total"] == 2 for q in questions)
    other = next(q for q in questions if q["key"] == "sibling")
    assert other["contacts"] == []
    assert (
        client.post(
            URL,
            json={
                **other,
                "action": "confirm",
                "contact_id": "alex",
                "display_name": "Alex Carter",
            },
        ).status_code
        == 200
    )
    with database() as conn:
        assert (
            conn.execute(
                "SELECT answer_contact FROM knowledge_waits WHERE claim_key<>'sibling'"
            ).fetchone()["answer_contact"]
            is None
        )


def test_recheck_respects_archive_and_sweep_limit(review, database):
    with database() as conn:
        conn.execute("""UPDATE knowledge_waits SET review_until=now(),recheck_identity=true""")
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,recheck_identity)
            SELECT user_email,source_id,part,n::text,claim,contacts,true FROM knowledge_waits
            CROSS JOIN generate_series(1,6) n""")
        knowledge_waits.revisit(conn.cursor(), OWNER)
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM knowledge_waits WHERE wake IS NOT NULL"
            ).fetchone()["n"]
            == 4
        )
        assert (
            conn.execute("SELECT wake FROM knowledge_waits WHERE review_until<=now()").fetchone()[
                "wake"
            ]
            is None
        )


def test_pending_review_keeps_competing_contacts_and_reports_model_wait(database, monkeypatch):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(database, body="They prefer quiet keyboards.", outgoing=False, forwarded=False)
    with database() as conn:
        conn.execute("""INSERT INTO contacts(contact_id, display_name)
            SELECT 'a'||i, 'Participant '||i FROM generate_series(1,55) i""")
        conn.execute("INSERT INTO contacts(contact_id,display_name) VALUES ('contact:z','Alex West')")
        conn.execute("UPDATE messaging_identities SET contact_id='alex' WHERE NOT is_self")
    batch = intelligence.next_batch(OWNER, FUTURE)
    row = batch[0]
    row["payload"]["confirmed_contact_ids"] = [f"a{i}" for i in range(1, 56)]
    row["pending_claim"] = deferred(row["ref"])["deferred_claims"][0]
    row["pending_claim"]["candidate_refs"] = ["contact:contact:z", "contact:a55"]

    def extract(body, **kwargs):
        payload = json.loads(body)
        supplied = {c["subject_ref"] for c in payload["context"]["contacts"]}
        assert {"contact:contact:z", "contact:a55", "contact:alex"} <= supplied
        return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    assert not items
    assert context["wait_review"] == {
        "decision": "waiting", "stage": "model", "visible_candidates": 2, "linked_sender": True,
    }
