# ruff: noqa: F811
"""Clarification answers never replace source evidence or another account's answer."""

import json
from pathlib import Path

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
from tests.test_knowledge_waits import chat, check_current_commitment

pytestmark = pytest.mark.usefixtures("unidentified_reference")


@pytest.fixture
def review(database, monkeypatch):
    setup_owner(database)
    monkeypatch.setattr(db, "get_conn", database)
    with database() as conn:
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
    # These API and answer tests start with a previously surfaced question.
    with database() as conn:
        conn.execute("UPDATE knowledge_waits SET question_state='restored'")
    app = FastAPI()
    app.include_router(create_knowledge_router())
    user = {"email": OWNER}
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app), user, ref


URL = "/mobile/knowledge/questions"


@pytest.mark.parametrize("lock", [False, True])
def test_message_revision_survives_timezone_change_only(database, lock):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(database, sent="2026-01-03T12:00:00+00:00", forwarded=True)
    row = intelligence.next_batch(OWNER, FUTURE)[0]
    with database() as conn:
        conn.execute("SET LOCAL TIME ZONE 'Asia/Kathmandu'")
        assert intelligence._current(conn.cursor(), row, OWNER, lock=lock)
        for field, value in (
            ("sent_at", "2026-01-03T12:00:00.000001+00:00"),
            ("effective_at", "2026-01-03T12:00:00"),
            ("effective_at", "invalid"),
            ("text", "Changed content"),
            ("forwarded", False),
            ("identity_id", "someone-else"),
        ):
            changed = {**row, "payload": {**row["payload"], field: value}}
            assert not intelligence._current(conn.cursor(), changed, OWNER, lock=lock)


def test_review_prioritizes_candidate_edges_and_keeps_only_visible_pairs():
    from intelligence_context import compact_context

    context = {
        "source_context": [{"pending_claim": {"reason": "ambiguous_person"}, "payload": {}}],
        "contacts": [
            {"contact_id": "owner", "display_name": "Owner", "is_owner": True},
            *[{"contact_id": str(i), "display_name": "Person " + str(i)} for i in range(80)],
        ],
        "contact_relationships": [
            {"relationship_id": str(i), "from_contact_id": str(i), "to_contact_id": "owner",
             "relationship_type": "Friend", "reciprocal_type": "Friend"}
            for i in range(80)
        ],
    }
    result = compact_context(context, extraction=True, query="Person", anchors={"contact:79"})
    visible = {r["contact_id"] for r in result["contacts"]}
    links = result["contact_relationships"]
    assert links[0]["from_ref"] == "contact:79"
    assert all({r["from_contact_id"], r["to_contact_id"]} <= visible for r in links)
    assert len(visible) < len(context["contacts"])


@pytest.mark.parametrize("match", [True, False])
def test_answer_requires_same_contact_and_validated_evidence(review, database, monkeypatch, match):
    client, user, ref = review
    monkeypatch.setattr(
        "knowledge_review_focus.locate",
        lambda *args: pytest.fail("Confirmed answers must skip reference discovery"),
    )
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
            return {"fact_support": "supported", "findings": [item]}
        return result

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert seen == ["contact:alex"] * (2 if match else 1)
    assert len(knowledge.list_items(OWNER)) == int(match)
    assert client.get(URL).json()["active"] == 0
    if not match:
        assert client.post(URL, json=answer).status_code == 409
        with database() as conn:
            row = conn.execute("SELECT * FROM knowledge_waits").fetchone()
            assert row["answer_contact"] == "alex" and row["evidence_only"]
            assert row["contacts"] == ["contact:alex"] and not row["wake"]
        jobs.initialize_owner(OWNER)
        with database() as conn:
            row = conn.execute("""SELECT status,wake FROM knowledge_learning
                JOIN knowledge_waits USING(user_email,source_id,part)""").fetchone()
            assert row == {"status": "deferred", "wake": None}


@pytest.mark.parametrize("support", ["supported", "different_person", "incomplete", "routine", "not_asserted", "revoked"])
def test_recover_confirmed_preference_for_future_work(review, database, monkeypatch, support):
    client, _, ref = review
    q = client.get(URL).json()["question"]
    answer = {**q, "action": "confirm", "contact_id": "alex", "display_name": "Alex Carter"}
    assert client.post(URL, json=answer).status_code == 200
    assert client.get(URL).json()["active"] == 0
    sql = (Path(__file__).parents[1] / "db_migrations/0151_confirmed_identity_review.sql").read_text().split(";", 2)[2]
    with database() as conn:
        conn.execute("""UPDATE knowledge_waits SET question_state='optional',evidence_only=false,wake=NULL""")
        conn.execute("UPDATE knowledge_learning SET status='deferred'")
        conn.execute("UPDATE knowledge_review_answers SET fingerprint='stale'")
        assert conn.execute(sql).rowcount == 0
        conn.execute("UPDATE knowledge_review_answers a SET fingerprint=s.fingerprint FROM intelligence_sources s WHERE s.source_id=a.source_id")
        assert conn.execute(sql).rowcount == 1
        assert conn.execute(sql).rowcount == 0
        assert knowledge_waits.refill(conn.cursor(), OWNER, maintenance=True) == 1

    def extract(body, **kwargs):
        payload = json.loads(body)
        assert payload["confirmed_wait_ref"] == "contact:alex"
        assert payload["pending_claim"]["candidate_refs"] == ["contact:alex"]
        assert "candidate_context" not in payload and "naming_options" not in payload
        assert "The owner has already identified" in kwargs["system_prompt"]
        assert "Recheck the named person" not in kwargs["system_prompt"]
        item = {
            **finding({"ref": ref, "text": "fixture"}), "subject_ref": "contact:alex",
            "predicate": "preference", "statement": "Alex likes quiet keyboards.",
            "evidence": [{"ref": ref, "span_index": 0, "quote": None}],
        }
        result = {"findings": [item], "deferred_claims": []}
        if "candidates" in payload:
            if support == "revoked":
                with database() as conn:
                    conn.execute("DELETE FROM knowledge_review_answers")
            return {**result, "review_verdict": "supported"}
        fields = kwargs["response_format"]["json_schema"]["schema"]["properties"]
        assert set(fields) == {"fact_support", "findings"}
        assert "wait_outcome" not in kwargs["system_prompt"]
        if support in ("supported", "revoked"):
            return {"fact_support": "supported", "findings": [item]}
        # A conflicting attribution must block even a contradictory positive finding.
        return {"fact_support": support, "findings": [item] if support == "different_person" else []}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    resolved = support == "supported"
    assert len(knowledge.list_items(OWNER)) == int(resolved)
    assert client.get(URL).json()["active"] == client.get(URL).json()["archived"] == 0
    with database() as conn:
        assert conn.execute(sql).rowcount == 0
        assert knowledge_waits.refill(conn.cursor(), OWNER, maintenance=True) == 0
        receipt = conn.execute("SELECT * FROM knowledge_review_answers").fetchone()
        if support == "revoked":
            assert receipt is None
        else:
            assert receipt["review_count"] == 1 and receipt["last_review_cause"] == "answer_recovery"
            expected = "unsupported" if support in ("routine", "not_asserted") else "waiting"
            assert receipt["last_review_outcome"] == ("resolved" if resolved else expected)
            assert receipt["last_review_stage"] == ("validated" if resolved else "model")
            waiting = conn.execute("SELECT count(*) AS n FROM knowledge_waits").fetchone()["n"]
            assert waiting == int(support in ("different_person", "incomplete"))
    check_current_commitment(database, monkeypatch, resolved)


def test_confirmed_wait_checks_only_new_evidence_about_selected_person(review, database, monkeypatch):
    import knowledge_screen

    client, _, _ = review
    q = client.get(URL).json()["question"]
    answer = {**q, "action": "confirm", "contact_id": "alex", "display_name": "Alex Carter"}
    assert client.post(URL, json=answer).status_code == 200
    monkeypatch.setattr(intelligence_model, "call_llm_json", lambda *a, **k: {
        "findings": [], "fact_support": "incomplete",
    })
    assert jobs.process_once([OWNER])
    with database() as conn:
        sid = chat(conn, "other", "Alex Carter plays chess.")
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (sid,))
        cur = conn.cursor()
        knowledge_waits.signal(cur, OWNER, ["contact:two"], [{"source_id": sid}])
        assert knowledge_waits.refill(cur, OWNER, maintenance=True) == 0
        knowledge_waits.signal(cur, OWNER, ["contact:alex"], [{"source_id": sid}])
        assert knowledge_waits.refill(cur, OWNER, maintenance=True) == 1

    def screen(body, **kwargs):
        question = json.loads(body)["questions"]["0"]
        assert "person is settled" in question["missing"] and "Which Alex" not in body
        return {"0": "unrelated"}

    monkeypatch.setattr(knowledge_screen, "call_llm_json", screen)
    monkeypatch.setattr(intelligence_model, "call_llm_json", lambda *a, **k: pytest.fail("unrelated"))
    assert jobs.process_once([OWNER])
    with database() as conn:
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], [{"source_id": sid}])
        assert knowledge_waits.refill(conn.cursor(), OWNER, maintenance=True) == 0
        assert conn.execute("SELECT last_review_outcome FROM knowledge_review_answers").fetchone()["last_review_outcome"] == "skipped"
    assert not knowledge.list_items(OWNER) and client.get(URL).json()["active"] == 0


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
            return {"fact_support": "supported", "findings": [item]}
        return result

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    expected = not (outgoing or forwarded)
    assert calls == (["contact:alex"] * 2 if expected else [None])
    assert bool(items) == expected
    assert context["wait_review"]["decision"] == ("resolved" if expected else "waiting")
    assert context["wait_review"]["linked_sender"] is expected
    assert context["wait_review"]["stage"] == ("validated" if expected else "basis_mismatch")
    assert context["wait_outcome"] == ("resolved" if expected else "waiting")


def test_sibling_questions_share_navigation_but_keep_independent_answers(review, database):
    client, _, _ = review
    with database() as conn:
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,question_state)
            SELECT user_email,source_id,part,'sibling',claim || '{"statement":"Sam likes puzzles.","missing":"Which Sam?","candidate_refs":[]}', '{}','restored'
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


@pytest.mark.parametrize("proposals", [None, [], ["accepted"], ["pending"]])
@pytest.mark.parametrize("has_reply", [False, True])
def test_review_deferral_choices_follow_available_evidence(monkeypatch, proposals, has_reply):
    sources = [{"ref": "1:0", "metadata": {}, "text_spans": ["They enjoy chess."]}]
    if has_reply:
        sources.append({"ref": "2:0", "metadata": {}, "text_spans": ["Which club?"]})
    payload = {
        "knowledge_only": True, "pending_claim": deferred("1:0", "pending_contact")["deferred_claims"][0],
        "primary_refs": ["1:0"], "sources": sources, "context": {},
    }
    if proposals is not None:
        payload["contact_proposals"] = proposals
    payload["pending_claim"]["supporting_refs"] = ["1:0", "2:0", "2:0", "3:0"]

    def extract(body, **kwargs):
        assert json.loads(body)["pending_claim"]["supporting_refs"] == (["2:0"] if has_reply else [])
        fields = kwargs["response_format"]["json_schema"]["schema"]["$defs"]["DeferredClaim"]["properties"]
        assert ("pending_contact" in fields["reason"]["enum"]) == (proposals is None or "pending" in proposals)
        if has_reply:
            assert fields["supporting_refs"]["items"]["enum"] == ["2:0"]
        else:
            assert fields["supporting_refs"]["maxItems"] == 0
        return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    intelligence_model._ask_validated(payload, phase="Extract one pending claim")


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
    expected = {
        "decision": "waiting", "stage": "model", "visible_candidates": 2, "linked_sender": True,
    }
    if intelligence_model.knowledge_review_focus.enabled():
        expected.update(reference_basis="unresolved", fact_support="unknown", fact_value="unknown")
    assert context["wait_review"] == expected


@pytest.mark.parametrize("origin", ["explicit_alias", "preference", "disagree", "imported", "conflict", "other", "revoked",
                                    "participant", "imported_link", "two_participants", "unlinked", "other_event", "discussed",
                                    "corroborated", "empty_retry", "different_link", "conflicting_rules"])
def test_shared_name_in_personal_event_uses_scoped_naming_context(database, monkeypatch, origin):
    setup_owner(database)
    with database() as conn:
        conn.execute("ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}'")
        conn.execute("""INSERT INTO events(id,title,summary,start_date,is_cancelled)
            VALUES('outing','Hike','Alex and I hiked up the hill.',now(),false)""")
        if origin == "imported":
            conn.execute("""UPDATE events SET raw='{"calendarProvider":"google"}'""")
        conn.execute("UPDATE contacts SET display_name='Alex Robin Carter' WHERE contact_id='alex'")
        conn.execute("""INSERT INTO contacts(contact_id,display_name) VALUES ('other','Alex Lake'),('me','Taylor')""")
        conn.execute("UPDATE contacts SET emails=ARRAY[%s] WHERE contact_id='me'", (OWNER,))
        conn.execute("INSERT INTO contact_relationships VALUES('marriage','alex','me','Spouse','Spouse')")
        anchored = origin in {"corroborated", "empty_retry", "different_link", "conflicting_rules"}
        if anchored:
            conn.execute("""INSERT INTO user_facts(fact_id,user_email,fact_mode,rule_type,rule_payload)
                VALUES('rule',%s,'hard_rule','entity_alias','{"alias_text":"Alex","target_text":"Alex Carter"}')""",
                         (OWNER,))
        if anchored or origin in {"participant", "imported_link", "two_participants", "unlinked", "other_event", "discussed"}:
            conn.execute("""UPDATE events SET raw='{"source":"proposed_events"}'""")
            if origin == "imported_link":
                conn.execute("ALTER TABLE events ADD COLUMN external_id text")
                conn.execute("""UPDATE events SET external_id='remote',
                    raw='{"calendarProvider":"google","attendees":["someone"]}'""")
            conn.execute("INSERT INTO event_contacts VALUES('outing','me')")
            if origin == "other_event":
                conn.execute("INSERT INTO events(id,title,start_date,is_cancelled) VALUES('elsewhere','Elsewhere',now(),false)")
                conn.execute("INSERT INTO event_contacts VALUES('elsewhere','alex')")
            else:
                conn.execute("INSERT INTO event_contacts VALUES('outing',%s)",
                             ("other" if origin == "different_link" else "alex",))
            if origin == "two_participants":
                conn.execute("INSERT INTO event_contacts VALUES('outing','other')")
        elif origin == "preference":
            conn.execute("""INSERT INTO intelligence_knowledge
                (knowledge_id,user_email,subject_ref,predicate,statement,status,context,evidence,category)
                VALUES('pref',%s,'self','nickname','By Alex I mean Alex Carter.','current','personal','[]','preference')""",
                         (OWNER,))
        else:
            conn.execute("""INSERT INTO user_facts(fact_id,user_email,fact_mode,rule_type,rule_payload)
                VALUES('rule',%s,'hard_rule','entity_alias','{"alias_text":"Alex","target_text":"Alex Carter"}')""",
                         (OTHER if origin == "other" else OWNER,))
        if origin in {"conflict", "conflicting_rules"}:
            conn.execute("""INSERT INTO user_facts(fact_id,user_email,fact_mode,rule_type,rule_payload)
                VALUES('second',%s,'hard_rule','entity_alias','{"alias_text":"Alex","target_text":"Alex Lake"}')""",
                         (OWNER,))
    row = {"kind": "event", "entity_id": "outing", "source_id": 1, "part": 0, "ref": "1:0",
           "text": "Alex and I hiked up the hill.", "payload": {}, "actionable": False}
    if origin == "discussed":
        row["text"] = "We discussed Alex who stayed home."
    row["pending_claim"] = {**deferred(row["ref"])["deferred_claims"][0],
                            "candidate_refs": ["contact:alex", "contact:other"]}
    calls = []

    def extract(body, **kwargs):
        payload = json.loads(body)
        checking = "candidates" in payload
        calls.append(checking)
        assert ("wait_outcome" in kwargs["system_prompt"]) == (not checking)
        assert any(c.get("is_owner") for c in payload["context"]["contacts"])
        assert payload["context"]["contact_relationships"]
        result = {"findings": [{**finding(row), "subject_ref": "contact:alex",
                                "statement": "Alex hiked up the hill.",
                                "evidence": [{"ref": row["ref"], "span_index": 0, "quote": None}]}],
                  "deferred_claims": []}
        if not checking:
            result["wait_outcome"] = "resolved"
        if origin in ("imported", "conflict", "other", "two_participants", "other_event", "different_link", "conflicting_rules"):
            assert "naming_options" not in payload
        else:
            option, = payload["naming_options"]
            assert option["contact_ref"] == "contact:alex"
            result["naming_choice"] = 0 if checking and origin == "disagree" else 1
            if anchored:
                assert option["origin"] == "explicit_alias" and option["event_participant"]
                if checking:
                    result["naming_choice"] = 0
                    if origin == "empty_retry" and len(calls) == 2:
                        result["findings"] = []
            if origin in {"participant", "imported_link", "unlinked", "discussed"}:
                assert option["origin"] == "event_participant"
            if origin == "discussed":
                result["naming_choice"] = 0
            if checking and origin == "unlinked":
                with database() as conn:
                    conn.execute("DELETE FROM event_contacts WHERE contact_id='alex'")
            if checking and origin == "revoked":
                with database() as conn:
                    conn.execute("DELETE FROM user_facts WHERE fact_id='rule'")
        return result

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, [row], knowledge_only=True)
    assert calls == ([False, True, True] if origin == "empty_retry" else [False, True])
    assert bool(items) == (origin in ("explicit_alias", "preference", "participant", "imported_link", "corroborated", "empty_retry"))
    assert context["wait_outcome"] == ("resolved" if items else "waiting")


@pytest.mark.parametrize("second_stage", ["retained", "empty", "deferred"])
def test_repair_reextracts_invalid_wait_decision_before_reconciliation(database, monkeypatch, second_stage):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(database, body="Alex Carter received the quote.")
    row = intelligence.next_batch(OWNER, FUTURE)[0]
    row["pending_claim"] = deferred(row["ref"])["deferred_claims"][0]
    calls = []

    def extract(body, **kwargs):
        payload = json.loads(body)
        calls.append("candidates" in payload)
        if len(calls) == 1:
            return {"findings": [finding(row)]}
        if "candidates" not in payload:
            assert payload["validation_feedback"]["details"]["reason"] == "missing_wait_decision"
            return {"findings": [finding(row)], "wait_outcome": "resolved"}
        if second_stage == "deferred":
            return deferred(row["ref"]) | {"findings": []}
        return {"findings": [finding(row)] if second_stage == "retained" else []}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    ctx, items = intelligence_model.analyze(OWNER, [row], knowledge_only=True)
    assert calls == ([False, False, True, True] if second_stage == "empty" else [False, False, True])
    assert bool(items) == (second_stage == "retained")
    assert ctx["wait_review"]["stage"] == ("validated" if items else "reconciliation_" + second_stage)


def test_saved_naming_default_does_not_transfer_to_other_speakers_or_competing_names():
    import knowledge_naming

    contacts = [{"contact_id": "a", "display_name": "Alex Carter"},
                {"contact_id": "b", "display_name": "Alex Lake"}]
    for outgoing, forwarded in [(True, True), (False, False), (True, None)]:
        row = {"kind": "message", "text": "Alex called today.",
               "payload": {"outgoing": outgoing, "forwarded": forwarded}}
        assert not knowledge_naming.choices(None, OWNER, row, contacts)
    binding = {"name": "alex", "contact_ref": "contact:a", "source_ref": "1:0"}
    evidence = [{"source_id": 1, "part": 0, "quote": "Alex Lake called today."}]
    assert not knowledge_naming.applies(binding, "contact:a", "Alex", evidence, contacts)
    evidence = [{"source_id": 2, "part": 0, "quote": "Alex called today."}]
    assert not knowledge_naming.applies(binding, "contact:a", "Alex", evidence, contacts)


def test_abbreviated_name_requires_same_cited_surname_and_unique_contact():
    import knowledge_naming

    contacts = [
        {"contact_id": "a", "display_name": "Alex Robin Carter"},
        {"contact_id": "b", "display_name": "Alex Lake"},
    ]
    row = {"kind": "message", "text": "Alex Carter called.", "payload": {"outgoing": False}}
    [option] = knowledge_naming.choices(None, OWNER, row, contacts)
    assert option["origin"] == "source_name"
    binding = {**option, "source_ref": "1:0"}
    for quote, expected in [
        ("Alex called.", False),
        ("Alex Carter called.", True),
        ("Alex Carterton called.", False),
    ]:
        evidence = [{"source_id": 1, "part": 0, "quote": quote}]
        assert (
            knowledge_naming.applies(binding, "contact:a", "Alex", evidence, contacts) == expected
        )
    contacts.append({"contact_id": "c", "display_name": "Alex Carter"})
    assert not knowledge_naming.choices(None, OWNER, row, contacts)


def test_empty_saved_list_surfaces_current_owner_suggestions(review, database, monkeypatch):
    client, _, _ = review
    with database() as conn:
        conn.execute("""UPDATE knowledge_waits SET contacts='{}',
            claim=claim || '{"candidate_refs":[],"statement":"Alex likes quiet keyboards."}'::jsonb""")
        conn.execute("CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql AS 'SELECT $1'")
    monkeypatch.setattr(db, "GRAPH_TASK_SCHEMA", "brain_graph")
    page = client.get(URL).json()
    assert {c["contact_id"] for c in page["question"]["contacts"]} == {"alex", "two"}


def test_name_parts_can_be_omitted_but_never_mixed_across_people_or_aliases():
    import contact_names

    person = {
        "contact_id": "a",
        "display_name": "Alex Robin Taylor Carter",
        "aliases": ["Alec Riley Green"],
    }
    people = [person, {"contact_id": "b", "display_name": "Alex Lake"}]
    for spelling in (
        "Alex Robin",
        "Álex Taylor",
        "Alex Carter",
        "Alex Robin Carter",
        "Alex Taylor Carter",
        "Alex Robin Taylor",
        "Alec Riley",
    ):
        assert contact_names.unique_target(people, spelling) == person
    for spelling in (
        "Alex",
        "Robin Taylor",
        "Alex Tay",
        "Alex Taylor Robin",
        "Alex Taylor Lake",
        "Alex Riley",
        "Alex Robin Green",
        "Alex Robin Robin",
    ):
        assert contact_names.unique_target(people, spelling) is None


def test_middle_name_can_identify_a_contact_but_a_shared_prefix_cannot():
    import knowledge
    import knowledge_naming

    contacts = [
        {"contact_id": "a", "display_name": "Alex Robin Carter"},
        {"contact_id": "b", "display_name": "Alex Lake"},
    ]
    row = {"kind": "message", "text": "Alex Robin called.", "payload": {"outgoing": False}}
    [option] = knowledge_naming.choices(None, OWNER, row, contacts)
    assert option["contact_ref"] == "contact:a" and option["spelling"] == "alex robin"
    binding = {**option, "source_ref": "1:0"}
    hint = {"source_id": 1, "part": 0}
    assert knowledge_naming.applies(
        binding, "contact:a", "Alex", [{**hint, "quote": row["text"]}], contacts
    )
    assert not knowledge_naming.applies(
        binding, "contact:a", "Alex", [{**hint, "quote": "Alex, Robin called."}], contacts
    )
    contacts.append({"contact_id": "c", "display_name": "Alex Robin"})
    assert not knowledge_naming.choices(None, OWNER, row, contacts)
    assert knowledge.ambiguous_candidates(
        {"subject_ref": "contact:c"}, {"contacts": contacts}, [{**hint, "quote": row["text"]}]
    )
    row["text"] = "Alex Robin Carter called."
    [option] = knowledge_naming.choices(None, OWNER, row, contacts)
    assert option["contact_ref"] == "contact:a" and option["spelling"] == "alex robin carter"


@pytest.mark.parametrize("already_pending", [False, True])
def test_review_survives_source_history_cutoff(review, database, already_pending):
    import learning_progress

    with database() as conn:
        conn.execute("""UPDATE intelligence_sources SET payload=payload ||
            jsonb_build_object('sent_at',now()-interval '7 months')""")
        conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
        if already_pending:
            conn.execute("UPDATE knowledge_learning SET status='pending'")
            conn.execute("""UPDATE knowledge_waits SET wake='{"contact":"identity_change"}'""")
        else:
            assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    progress = learning_progress.snapshot(OWNER)["learning"]
    assert sum(progress[lane]["ready"] for lane in ("ongoing", "history")) == 1
    job = jobs.claim([OWNER])
    assert job["wait"]["wake"] and not job["on_demand"]


def test_expired_signal_returns_to_archive(review, database):
    client, _, _ = review
    with database() as conn:
        conn.execute("UPDATE knowledge_learning SET status='pending'")
        conn.execute("""UPDATE knowledge_waits SET wake='{"contact":"identity_review"}',
            review_until=now()-interval '1 minute'""")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0
    assert jobs.claim([OWNER]) is None
    assert client.get(URL + "?archived=true").json()["archived"] == 1


@pytest.mark.parametrize("origin", ["claim", "source", "participant"])
def test_discovery_does_not_require_a_shared_name_token(review, database, monkeypatch, origin):
    import knowledge_naming

    monkeypatch.setattr(db, "GRAPH_TASK_SCHEMA", "brain_graph")
    with database() as conn:
        conn.execute("CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql AS 'SELECT $1'")
        monkeypatch.setattr(
            knowledge_naming,
            "event_people",
            lambda *_: [{"contact_id": "alex", "display_name": "Alex Carter"}],
        )
        row = {
            "kind": "event" if origin == "participant" else "chat",
            "text": "Alex prefers blue." if origin == "source" else "They prefer blue.",
            "pending_claim": {
                "reason": "ambiguous_person",
                "statement": "Alex likes blue." if origin == "claim" else "Likes blue.",
            },
        }
        people = knowledge_naming.review_contacts(conn.cursor(), OWNER, row)
        assert {c["contact_id"] for c in people} == (
            {"alex"} if origin == "participant" else {"alex", "two"}
        )
        assert people[0]["reasons"] == [
            "event_participant" if origin == "participant" else origin + "_name"
        ]


@pytest.mark.parametrize(
    "verdict", ["supported", "existing", "ambiguous", "unsupported", "different"]
)
def test_graph_roles_survive_both_passes_and_do_not_override_disagreement(
    database, monkeypatch, verdict
):
    import intelligence
    import knowledge_review_people
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    monkeypatch.setattr(
        "knowledge_review_focus.call_llm_json",
        lambda *a, **kw: {"role": "author", "span_index": 0, "expression": "I"},
    )
    ingest(database, body="I enjoy puzzles.", outgoing=False, forwarded=False)
    with database() as conn:
        conn.execute("UPDATE messaging_identities SET contact_id='alex' WHERE NOT is_self")
    monkeypatch.setattr(
        knowledge_review_people,
        "message_people",
        lambda *_: [
            {"contact_id": "alex", "display_name": "Alex Carter", "role": "sender"},
        ],
    )
    batch = intelligence.next_batch(OWNER, FUTURE)
    row = batch[0]
    row["pending_claim"] = {
        **deferred(row["ref"])["deferred_claims"][0],
        "candidate_refs": [],
        "statement": "Enjoys puzzles.",
    }
    calls = []

    def extract(body, **kwargs):
        payload = json.loads(body)
        calls.append("candidates" in payload)
        assert payload["candidate_context"] == [
            {"contact_ref": "contact:alex", "reasons": ["sender"]}
        ]
        assert "contact:alex" in payload["pending_claim"]["candidate_refs"]
        item = {
            **finding(row),
            "subject_ref": "contact:alex",
            "statement": "The author enjoys puzzles.",
            "evidence": [{"ref": row["ref"], "span_index": 0, "quote": None}],
        }
        if not calls[-1]:
            return {"findings": [item], "wait_outcome": "resolved"}
        if verdict == "different":
            return {"findings": [{**item, "subject_ref": "self"}], "review_verdict": "supported"}
        return {"findings": [item], "review_verdict": verdict}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    ctx, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    assert calls == [False, True]
    assert bool(items) == (verdict == "supported")
    assert ctx["wait_outcome"] == ("resolved" if items else "waiting")
    assert (
        ctx["wait_review"]["stage"]
        == {
            "supported": "validated",
            "existing": "reconciliation_missing_existing_id",
            "different": "reconciliation_identity_changed",
            "ambiguous": "reconciliation_ambiguous",
            "unsupported": "reconciliation_unsupported",
        }[verdict]
    )


def test_lost_candidate_at_commit_keeps_question_open(review, database, monkeypatch, caplog):
    import knowledge_naming

    client, _, ref = review
    with database() as conn:
        # Avoid an earlier, independent shared-first-name rejection.
        conn.execute("UPDATE contacts SET display_name='Sam Grey' WHERE contact_id='two'")
        conn.execute("UPDATE contacts SET display_name='Taylor Stone' WHERE contact_id='private'")
        conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    caplog.set_level("INFO")
    candidates = [{"contact_id": "alex", "reasons": ["sender"]}]
    monkeypatch.setattr(knowledge_naming, "review_contacts", lambda *_: list(candidates))

    def extract(body, **kwargs):
        payload = json.loads(body)
        item = {
            **finding({"ref": ref, "text": "fixture"}),
            "subject_ref": "contact:alex",
            "statement": "Alex likes quiet keyboards.",
            "evidence": [{"ref": ref, "span_index": 0, "quote": None}],
        }
        if "candidates" not in payload:
            return {"findings": [item], "wait_outcome": "resolved"}
        candidates.clear()
        return {"findings": [item], "review_verdict": "supported"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert not candidates
    assert "identity_context_changed" in caplog.text
    assert not knowledge.list_items(OWNER)
    assert client.get(URL).json()["active"] == 1
    with database() as conn:
        assert (
            conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "deferred"
        )


def test_expiry_between_sweep_and_claim_prevents_fresh_extraction(review, database):
    with database() as conn:
        conn.execute("UPDATE knowledge_learning SET status='pending'")
        conn.execute("""UPDATE knowledge_waits SET wake='{"contact":"identity_review"}',
            review_until=now()-interval '1 minute'""")
    assert jobs.claim([OWNER]) is None
    with database() as conn:
        assert (
            conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "deferred"
        )
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0
    assert review[0].get(URL).json()["archived"] == 1


def test_idle_refill_bounded_across_reason_types_and_respects_pause(review, database, monkeypatch):
    with database() as conn:
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,recheck_identity)
            SELECT user_email,source_id,part,n::text,claim || jsonb_build_object(
                'reason',case when n%2=0 then 'pending_contact' else 'missing_identity' end),'{}',true
            FROM knowledge_waits CROSS JOIN generate_series(1,6) n""")
    monkeypatch.setattr(jobs.llm_admission, "provider_paused", lambda: True)
    assert not jobs._refill_reviews([OWNER])
    monkeypatch.setattr(jobs.llm_admission, "provider_paused", lambda: False)
    assert not jobs._refill_reviews([OTHER])
    assert jobs._refill_reviews([OWNER])
    assert not jobs._refill_reviews([OWNER])
    with database() as conn:
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge_waits WHERE wake IS NOT NULL"
            ).fetchone()["n"]
            == 4
        )
        conn.execute("UPDATE knowledge_learning SET status='deferred'")
        conn.execute("UPDATE knowledge_waits SET wake=NULL")
    assert jobs._refill_reviews([OWNER])
    with database() as conn:
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge_waits WHERE wake IS NOT NULL"
            ).fetchone()["n"]
            == 2
        )
        assert (
            conn.execute(
                "SELECT count(*) n FROM knowledge_waits WHERE recheck_identity"
            ).fetchone()["n"]
            == 0
        )


@pytest.mark.parametrize("reason", ["pending_contact", "missing_identity"])
def test_open_contact_questions_get_live_candidates(review, database, monkeypatch, reason):
    from psycopg.types.json import Jsonb

    with database() as conn:
        conn.execute("CREATE FUNCTION unaccent(text) RETURNS text LANGUAGE sql AS 'SELECT $1'")
        conn.execute(
            "UPDATE knowledge_waits SET contacts='{}', claim=claim || %s",
            (Jsonb({"reason": reason, "candidate_refs": []}),),
        )
    monkeypatch.setattr(db, "GRAPH_TASK_SCHEMA", "brain_graph")
    question = review[0].get(URL).json()["question"]
    assert {c["contact_id"] for c in question["contacts"]} == {"alex", "two"}


@pytest.mark.parametrize(
    "reason,body,forwarded,basis,decision,expected",
    [
        (
            "pending_contact",
            "I prefer silent switches.",
            False,
            "original_speaker",
            "resolved",
            True,
        ),
        (
            "missing_identity",
            "My preference is a silent switch.",
            False,
            "original_speaker",
            "resolved",
            True,
        ),
        (
            "missing_identity",
            "I prefer silent switches.",
            True,
            "original_speaker",
            "resolved",
            False,
        ),
        (
            "ambiguous_person",
            "She said she prefers silent switches.",
            False,
            "unclear_referent",
            "waiting",
            False,
        ),
        (
            "pending_contact",
            "A colleague prefers silent switches.",
            False,
            "no_matching_person",
            "unsupported",
            False,
        ),
        (
            "ambiguous_person",
            "Two colleagues prefer silent switches.",
            False,
            "competing_people",
            "resolved",
            False,
        ),
    ],
)
def test_review_speaker_and_indecision(
    database, monkeypatch, caplog, reason, body, forwarded, basis, decision, expected
):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(database, body=body, outgoing=False, forwarded=forwarded)
    batch = intelligence.next_batch(OWNER, FUTURE)
    row = batch[0]
    row["pending_claim"] = deferred(row["ref"], reason)["deferred_claims"][0]
    speaker = "identity:" + row["payload"]["identity_id"]
    calls = []

    def extract(text, **kwargs):
        payload = json.loads(text)
        second = "candidates" in payload
        calls.append(second)
        meta = payload["sources"][0]["metadata"]
        assert meta.get("original_speaker_ref") == (None if forwarded else speaker)
        assert "contact_change" not in kwargs["system_prompt"]
        assert "at most one finding" in kwargs["system_prompt"]
        item = {
            **finding(row),
            "subject_ref": speaker,
            "statement": "The author prefers silent switches.",
            "evidence": [{"ref": row["ref"], "span_index": 0, "quote": None}],
        }
        if second:
            return {"findings": [item], "review_verdict": "supported"}
        assert "identity_basis" in kwargs["response_format"]["json_schema"]["schema"]["required"]
        return {
            "findings": [item] if decision == "resolved" else [],
            "wait_outcome": decision,
            "identity_basis": basis,
        }

    caplog.set_level("INFO")
    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    assert calls == ([False, True] if expected else [False])
    assert bool(items) == expected
    assert context["wait_outcome"] == ("resolved" if expected else "waiting")
    import knowledge_review_focus

    if decision == "unsupported" and knowledge_review_focus.enabled():
        basis = "missing_context"
    assert f"reason={reason} kind=message basis={basis}" in caplog.text
    assert all(
        body not in line
        for line in caplog.text.splitlines()
        if "[learning] identity_review " in line
    )


def test_name_proof_requires_distinct_spelling_in_one_retained_span():
    import knowledge_review_context as proof

    people = [
        {"contact_id": "1", "display_name": "Alex Morgan Grey"},
        {"contact_id": "2", "display_name": "Alex Morgan Tan"},
    ]
    finding = {
        "subject_ref": "contact:1",
        "evidence": [{"quote": "Alex Morgan"}, {"quote": "Grey"}],
    }
    assert proof.cited_person(finding, people) is None
    finding["evidence"] = [{"quote": "Alex Gréy came to visit."}]
    assert proof.cited_person(finding, people) == ("alex grey", "1")


@pytest.mark.parametrize(
    "basis,expected",
    [("no_matching_person", "waiting"), (None, "waiting"), ("no_durable_fact", "unsupported")],
)
def test_model_cannot_discard_claim_just_for_missing_identity(basis, expected):
    import knowledge_review_context

    result = {"wait_outcome": "unsupported", "findings": [], "identity_basis": basis}
    knowledge_review_context.decision_basis(result, {})
    assert result["wait_outcome"] == expected


@pytest.mark.parametrize("cite_parent", [False, True])
def test_retained_reply_turn_is_required_to_resolve_a_clarification(
    database, monkeypatch, cite_parent
):
    import intelligence
    from tests.test_intelligence import FUTURE, ingest

    setup_owner(database)
    ingest(
        database, body="Alex Carter is the colleague I mentioned.", outgoing=False, forwarded=False
    )
    batch = intelligence.next_batch(OWNER, FUTURE)
    parent = {**batch[0], "supporting": True}
    primary = {
        **parent,
        "ref": "999900:0",
        "source_id": 999900,
        "entity_id": "later",
        "supporting": False,
        "text": "They collect maps from each city.",
        "pending_claim": deferred("999900:0", "missing_identity")["deferred_claims"][0],
        "review_links": {"reply_to_ref": parent["ref"]},
    }
    calls = []

    def extract(text, **kwargs):
        payload = json.loads(text)
        second = "candidates" in payload
        calls.append(second)
        source = next(s for s in payload["sources"] if s["ref"] == primary["ref"])
        assert source["metadata"]["reply_to_ref"] == parent["ref"]
        assert {s["ref"] for s in payload["sources"]} == {primary["ref"], parent["ref"]}
        cited = [primary] if second and not cite_parent else [primary, parent]
        item = {
            **finding(primary),
            "subject_ref": "contact:alex",
            "statement": "Alex Carter collects maps.",
            "evidence": [{"ref": s["ref"], "span_index": 0, "quote": None} for s in cited],
        }
        if second:
            return {"findings": [item], "review_verdict": "supported"}
        return {"findings": [item], "wait_outcome": "resolved", "identity_basis": "clarification"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    context, items = intelligence_model.analyze(OWNER, [parent, primary], knowledge_only=True)
    assert calls == [False, True]
    assert bool(items) == cite_parent
    assert context["wait_review"]["stage"] == (
        "validated" if cite_parent else "clarification_evidence"
    )


@pytest.mark.parametrize(
    "spelling,choice,accepted",
    [
        ("Alex Robin", 0, True),
        ("Alex Carter", 0, True),
        ("Alex Robin Carter", 1, True),
        ("Alex", 0, False),
        ("Alex, Robin", 0, False),
        ("Alex Carter and Alex Grey", 0, False),
    ],
)
def test_literal_name_without_option_number(
    review, database, monkeypatch, spelling, choice, accepted
):
    with database() as conn:
        conn.execute("UPDATE contacts SET display_name='Alex Robin Carter' WHERE contact_id='alex'")
    row = {
        "ref": "1:0",
        "kind": "message",
        "source_id": 1,
        "entity_id": "test_message",
        "part": 0,
        "text": f"{spelling} likes dark chocolate.",
        "actionable": False,
        "payload": {"outgoing": False, "forwarded": False},
        "pending_claim": {
            **deferred("1:0")["deferred_claims"][0],
            "candidate_refs": ["contact:alex", "contact:two"],
        },
    }

    def extract(body, **kwargs):
        request = json.loads(body)
        item = {
            **finding(row),
            "subject_ref": "contact:alex",
            "statement": "Alex likes dark chocolate.",
            "evidence": [{"ref": row["ref"], "span_index": 0, "quote": None}],
        }
        result = {"findings": [item]}
        if "naming_options" in request:
            result["naming_choice"] = choice
        if "candidates" not in request:
            assert kwargs["reasoning_effort"] == ("low" if "reference_focus" in request else "medium")
            bases = kwargs["response_format"]["json_schema"]["schema"]["properties"][
                "identity_basis"
            ]["enum"]
            assert not {
                "confirmed_link",
                "owner_answer",
                "clarification",
                "original_speaker",
            }.intersection(bases)
            return {**result, "wait_outcome": "resolved", "identity_basis": "explicit_name"}
        return {**result, "review_verdict": "supported"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    ctx, items = intelligence_model.analyze(OWNER, [row], knowledge_only=True)
    assert bool(items) == accepted
    assert ctx["wait_outcome"] == ("resolved" if accepted else "waiting")
    if accepted:
        assert ctx["review_name"] == (spelling.lower(), "alex")


def test_review_only_independent_background_for_candidates():
    from datetime import datetime, timedelta, timezone

    from intelligence_context import compact_context

    now = datetime.now(timezone.utc)
    fact = {
        "statement": "Enjoys painting.",
        "subject_ref": "contact:a",
        "status": "current",
        "evidence": [{"source_id": 91}],
    }
    excluded = [
        {"inferred": True},
        {"deleted_at": now},
        {"subject_ref": "contact:c"},
        {"evidence": [{"source_id": 1}]},
        {"evidence": []},
        {"status": "historical"},
        {"valid_until": now},
        {"valid_from": now + timedelta(hours=1)},
    ]
    context = {
        "contacts": [{"contact_id": k, "display_name": k} for k in ("a", "b", "c")],
        "people": [{"identity_id": "speaker", "contact_id": "b"}],
        "source_context": [
            {
                "source_id": 1,
                "pending_claim": {"reason": "pending_contact"},
                "payload": {"identity_id": "speaker"},
            }
        ],
        "review_background": [{**fact, "statement": "Excluded.", **change} for change in excluded]
        + [fact, {**fact, "subject_ref": "identity:speaker", "statement": "Collects maps."}],
    }
    opts = {"anchors": {"contact:a", "contact:b"}, "extraction": True, "query": "Painting"}
    result = compact_context(context, **opts)
    assert result["knowledge"] == []
    assert result["candidate_background"] == [
        {"contact_ref": "contact:a", "statement": "Enjoys painting."},
        {"contact_ref": "contact:b", "statement": "Collects maps."},
    ]
    context["source_context"][0].pop("pending_claim")
    assert "candidate_background" not in compact_context(context, **opts)


def test_identity_history_change_prevents_commit(monkeypatch):
    import knowledge_review_people as people

    old = {"subject_ref": "contact:a", "assertion_id": 12, "graph_version": 1}
    context = {"review_background": [old]}
    current = [old]
    monkeypatch.setattr(people, "candidate_history", lambda *args: current)
    assert people.context_current(None, OWNER, {}, context)
    current[0] = {**old, "graph_version": 2}
    assert not people.context_current(None, OWNER, {}, context)
    current.clear()
    assert not people.context_current(None, OWNER, {}, context)


@pytest.mark.parametrize("paused", [True, False])
def test_poll_after_work_preserves_pause(monkeypatch, paused):
    import threading

    import intelligence_jobs

    stop = threading.Event()
    calls = []
    polls = []
    monkeypatch.setattr(jobs, "_STOP", stop)
    monkeypatch.setattr(intelligence_jobs, "_owners", lambda: [OWNER])
    monkeypatch.setattr(jobs, "initialize_owner", lambda owner: 0)
    monkeypatch.setattr(jobs.db, "GRAPH_TASK_SCHEMA", "brain_graph")
    monkeypatch.setattr(jobs.llm_admission, "provider_paused", lambda: paused)
    monkeypatch.setattr(jobs, "_refill_reviews", lambda owners: False)
    monkeypatch.setattr(jobs.knowledge_question_admission, "process", lambda owner: False)

    def work(owners):
        calls.append(owners)
        if len(calls) > 2:
            stop.set()
            pytest.fail("worker did not use an idle poll")
        return len(calls) == 1

    def poll(event, lane, interval):
        polls.append((lane, interval))
        event.set()

    monkeypatch.setattr(jobs, "process_once", work)
    monkeypatch.setattr(jobs.llm_admission, "wait_for_poll", poll)
    jobs._loop()
    assert len(calls) == (1 if paused else 2)
    assert polls == [("knowledge", 10)]


@pytest.mark.parametrize("cite_token,routine", [(True, False), (False, False), (True, True)])
def test_direct_mention_needs_cited_primary_span(review, database, monkeypatch, cite_token, routine):
    import intelligence
    import knowledge_review_decisions as decisions
    import knowledge_review_people

    monkeypatch.setenv("KNOWLEDGE_FOCUSED_REVIEW", "true")
    vote = decisions.Proposition("partial", "routine") if routine else decisions.Proposition("supported", "durable")
    monkeypatch.setattr(decisions, "assess", lambda *args: vote)

    row = {
        "ref": "1:0",
        "kind": "message",
        "source_id": 1,
        "entity_id": "sample",
        "part": 0,
        "text": "The volunteer likes painting. <@UEXAMPLE> likes painting.",
        "payload": {"outgoing": False, "forwarded": False},
        "actionable": False,
        "pending_claim": {
            **deferred("1:0")["deferred_claims"][0],
            "candidate_refs": ["contact:alex"],
        },
    }
    link = {"token": "<@UEXAMPLE>", "subject_ref": "contact:alex"}
    monkeypatch.setattr(
        "knowledge_review_focus.locate",
        lambda *args: {
            "role": "named_person",
            "expression": link["token"],
            "span_index": 0,
            "usage": "plain",
        },
    )
    real = intelligence.context_for

    def with_links(*args, **kwargs):
        return {**real(*args, **kwargs), "review_mentions": [link]}

    monkeypatch.setattr(intelligence, "context_for", with_links)

    def extract(body, **kwargs):
        request = json.loads(body)
        assert request["sources"][0]["metadata"]["direct_mentions"] == [link]
        assert "review_identity" not in request["context"]
        item = {
            **finding(row),
            "subject_ref": "contact:alex",
            "statement": "Alex likes painting.",
            "evidence": [
                {
                    "ref": row["ref"],
                    "span_index": 0,
                    "quote": None if cite_token else "The volunteer likes painting.",
                }
            ],
        }
        if "candidates" not in request:
            if "reference_focus" in request:
                props = kwargs["response_format"]["json_schema"]["schema"]["properties"]
                assert "fact_support" in props and "wait_outcome" not in props
                assert kwargs["temperature"] == 0
                return {"findings": [item], "fact_support": "lasting_attribute" if routine else "supported"}
            assert (
                "direct_mention"
                in kwargs["response_format"]["json_schema"]["schema"]["properties"][
                    "identity_basis"
                ]["enum"]
            )
            return {
                "findings": [item],
                "wait_outcome": "resolved",
                "identity_basis": "direct_mention",
            }
        return {"findings": [item], "review_verdict": "supported"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    ctx, items = intelligence_model.analyze(OWNER, [row], knowledge_only=True)
    assert bool(items) == (cite_token and not routine)
    if routine:
        assert ctx["wait_outcome"] == "waiting"
        assert ctx["wait_review"]["stage"] == "fact_disagreement"
    else:
        assert ctx["wait_review"]["stage"] == ("validated" if cite_token else "missing_cited_mention")
    monkeypatch.setattr(knowledge_review_people, "slack_links", lambda *_: [])
    assert not knowledge_review_people.context_current(None, OWNER, row, ctx)


def test_private_control_uses_prior_question_and_excludes_revised_source(review, database):
    import knowledge_review

    client, _, ref = review
    q = client.get(URL).json()["question"]
    assert (
        client.post(
            URL, json={**q, "action": "confirm", "contact_id": "two", "display_name": "Alex Grey"}
        ).status_code
        == 200
    )
    with database() as conn:
        cur = conn.cursor()
        assert list(knowledge_review.regression_examples(cur, OTHER)) == []
        conn.execute("DELETE FROM knowledge_waits")
        ((job, label),) = knowledge_review.regression_examples(cur, OWNER)
        assert label == "contact:two"
        assert job["wait"]["claim"]["ref"] == ref
        assert job["wait"]["claim"]["candidate_refs"] == ["contact:alex", "contact:two"]
        assert set(job["wait"]) == {"claim", "wake"}
        conn.execute("UPDATE conversation_messages SET content='Revised source.'")
        assert list(knowledge_review.regression_examples(cur, OWNER)) == []
        conn.execute("DELETE FROM contacts WHERE contact_id='two'")
        assert conn.execute("SELECT count(*) n FROM knowledge_review_answers").fetchone()["n"] == 0


@pytest.mark.parametrize("case", ["valid", "quoted", "second_rejects", "wrong", "revoked"])
def test_scoped_name_rule_requires_consistent_evidence(review, database, monkeypatch, case):
    import knowledge_review_people

    _, _, ref = review
    monkeypatch.setenv("KNOWLEDGE_FOCUSED_REVIEW", "true")
    with database() as conn:
        conn.execute(
            """INSERT INTO user_facts(fact_id,user_email,fact_mode,rule_type,rule_payload)
            VALUES('rule',%s,'hard_rule','entity_alias','{"alias_text":"Alex","target_text":"Alex Carter"}')""",
            (OWNER,),
        )
        question = conn.execute("SELECT claim FROM knowledge_waits").fetchone()["claim"]
    job = {
        "user_email": OWNER,
        "source_id": int(ref.split(":")[0]),
        "part": 0,
        "wait": {"claim": question, "wake": {"contact": "identity_review"}},
    }
    batch = jobs.source_batch(job)
    monkeypatch.setattr(
        "knowledge_review_focus.call_llm_json",
        lambda *a, **k: {
            "role": "named_person",
            "expression": "Alex",
            "span_index": 0,
            "quality": "durable",
            "usage": "plain",
        },
    )

    def ask(body, **kwargs):
        p = json.loads(body)
        checking = "candidates" in p
        assert p["reference_binding"]["contact_ref"] == "contact:alex"
        assert p["pending_claim"]["candidate_refs"] == ["contact:alex"]
        assert "quality" not in p["reference_focus"]
        item = {
            **finding({"ref": ref, "text": "fixture"}),
            "subject_ref": "contact:two" if case == "wrong" else "contact:alex",
            "statement": "Alex likes quiet keyboards.",
            "evidence": [{"ref": ref, "span_index": 0, "quote": None}],
        }
        reject = case == "quoted" or (checking and case == "second_rejects")
        properties = kwargs["response_format"]["json_schema"]["schema"]["properties"]
        assert ("fact_support" in properties) != checking
        assert ("identity_basis" in properties) is False
        return {
            "findings": [item],
            "naming_choice": 0,
            "name_usage": "quotation" if reject else "ordinary_name",
            **(
                {"review_verdict": "supported", "deferred_claims": []}
                if checking
                else {"fact_support": "supported"}
            ),
        }

    monkeypatch.setattr(intelligence_model, "call_llm_json", ask)
    ctx, items = intelligence_model.analyze(OWNER, batch, knowledge_only=True)
    assert bool(items) == (case in {"valid", "revoked"})
    if items:
        with database() as conn:
            if case == "revoked":
                conn.execute("DELETE FROM user_facts WHERE fact_id='rule'")
            assert knowledge_review_people.context_current(conn.cursor(), OWNER, batch[0], ctx) == (
                case == "valid"
            )
    else:
        assert ctx["wait_outcome"] == "waiting"


def test_verified_mention_waits_for_evidence_without_requesting_contact_again(
    review, database, monkeypatch
):
    import knowledge_review_people
    from knowledge_review_decisions import Identity

    client, _, ref = review
    assert client.get(URL).json()["active"] == 1
    confirmed = [{"token": "<@UA>", "subject_ref": "contact:alex"}]
    current = list(confirmed)
    monkeypatch.setattr(knowledge_review_people, "slack_links", lambda *a: current)

    def analyze(*args, **kwargs):
        return {
            "review_identity": Identity("direct_mention", "contact:alex"),
            "review_mentions": confirmed,
            "wait_outcome": "waiting",
            "identity_basis": "missing_context",
            "wait_review": {
                "decision": "waiting",
                "stage": "model",
                "visible_candidates": 1,
                "linked_sender": False,
                "reference_basis": "direct_mention",
                "fact_support": "partial",
                "fact_value": "routine",
            },
        }, []

    monkeypatch.setattr(intelligence_model, "analyze", analyze)

    def recheck():
        with database() as conn:
            conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
            assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
        assert jobs.process_once([OWNER])

    recheck()
    page = client.get(URL).json()
    assert page["active"] == page["archived"] == 0 and page["question"] is None
    with database() as conn:
        wait = conn.execute("SELECT * FROM knowledge_waits").fetchone()
        assert wait["evidence_only"] and not wait["answer_contact"]
        assert wait["contacts"] == ["contact:alex"] and wait["claim"]["ref"] == ref
        assert not conn.execute("SELECT FROM knowledge_review_answers").fetchall()
        assert (
            conn.execute("SELECT status FROM knowledge_learning").fetchone()["status"] == "deferred"
        )
    current.clear()
    recheck()
    assert client.get(URL).json()["active"] == 1


@pytest.mark.parametrize("reason", ["routine", "incomplete"])
def test_optional_second_opinion_never_creates_a_manual_answer_and_allows_reopening(
    review, database, monkeypatch, reason
):
    import knowledge_review_decisions as decisions

    client, _, ref = review
    monkeypatch.setenv("KNOWLEDGE_INTAKE_REVIEW", "true")
    vote = (decisions.Proposition("partial", "routine") if reason == "routine"
            else decisions.Proposition("insufficient_context", "uncertain"))
    monkeypatch.setattr(decisions, "assess", lambda *a: vote)
    monkeypatch.setattr(decisions, "second_opinion", lambda *a: vote)

    def recheck():
        with database() as conn:
            conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
            assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
        assert jobs.process_once([OWNER])

    original = client.get(URL).json()["question"]
    assert original
    recheck()
    assert client.get(URL).json()["active"] == 0
    stale = {**original, "action": "confirm", "contact_id": "alex", "display_name": "Alex Carter"}
    assert client.post(URL, json=stale).status_code == 409
    with database() as conn:
        row = conn.execute("SELECT * FROM knowledge_waits").fetchone()
        assert row["evidence_only"] and not row["answer_contact"]
        assert row["claim"]["ref"] == ref and set(row["contacts"]) == {"contact:alex", "contact:two"}
        assert not conn.execute("SELECT FROM knowledge_review_answers").fetchall()

    monkeypatch.setattr(decisions, "assess", lambda *a: decisions.Proposition("supported", "durable"))
    monkeypatch.setattr(decisions, "second_opinion", lambda *a: pytest.fail("unnecessary vote"))
    monkeypatch.setattr(intelligence_model, "call_llm_json", lambda *a, **k: {
        "findings": [], "deferred_claims": [], "wait_outcome": "waiting", "identity_basis": "missing_context"
    })
    recheck()
    assert client.get(URL).json()["active"] == 1


def test_shadow_match_cannot_approve_or_hide_a_claim(review, database, monkeypatch):
    import knowledge_review_decisions as decisions
    import knowledge_review_focus as focus
    import knowledge_routing as routing

    client, _, ref = review
    monkeypatch.setenv("KNOWLEDGE_INTAKE_REVIEW", "true")
    monkeypatch.setenv("KNOWLEDGE_DECISION_ROUTING", "true")
    monkeypatch.setattr(decisions, "adapter", lambda: object())
    monkeypatch.setattr(decisions, "opinion", lambda *a: (decisions.Proposition("supported", "durable"), 0.99))
    monkeypatch.setattr(decisions, "assess", lambda *a: pytest.fail("unnecessary opinion"))
    monkeypatch.setattr(focus, "locate", lambda *a: {
        "expression": "Alex", "usage": "plain", "role": "named_person", "span_index": 0,
    })
    monkeypatch.setattr(routing, "probe", lambda *a: "relationship")
    comparisons = []

    def compare(_, request, profiles):
        comparisons.append(set(profiles))
        return routing.Suggestion("muse", "contact:alex", {
            "leader": "contact:two", "top": "ge80_lt95", "rival": "le10",
        })

    monkeypatch.setattr(routing, "compare", compare)

    def abstain(body, **kwargs):
        assert "suggestion" not in body and "openchoice" not in body
        return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting", "identity_basis": "missing_context"}

    monkeypatch.setattr(intelligence_model, "call_llm_json", abstain)
    with database() as conn:
        conn.execute("UPDATE knowledge_waits SET recheck_identity=true")
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    assert jobs.process_once([OWNER])
    assert comparisons == [{"contact:alex", "contact:two"}]
    assert client.get(URL).json()["active"] == 1
    with database() as conn:
        saved = conn.execute("SELECT * FROM knowledge_waits").fetchone()
        assert saved["claim"]["ref"] == ref and not saved["evidence_only"] and not saved["answer_contact"]
        assert not conn.execute("SELECT FROM knowledge_review_answers").fetchall()
        assert saved["review_trace"]["expression"] == "Alex"
        assert saved["review_trace"]["suggested"] == "contact:alex"
    q = client.get(URL).json()["question"]
    assert "suggested" not in str(q) and "ballot" not in str(q)
    assert client.post(URL, json={**q, "action": "confirm", "contact_id": "two",
                                  "display_name": "Alex Grey"}).status_code == 200
    with database() as conn:
        row = conn.execute("SELECT question, calibration FROM knowledge_review_answers").fetchone()
        assert row["question"] == saved["claim"]
        assert row["calibration"] == {
            "route": "muse", "matched": False, "leader_matched": True,
            "top": "ge80_lt95", "rival": "le10",
        }
