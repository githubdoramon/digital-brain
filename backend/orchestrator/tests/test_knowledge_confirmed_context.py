# ruff: noqa: F811
"""Exercise confirmed reviews with synthetic sources and scripted model replies."""

import json
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

import intelligence_model
import knowledge
import knowledge_jobs as jobs
import knowledge_mentions as mentions
import knowledge_question_admission as admission
import knowledge_support as support
import knowledge_waits as waits
from tests.test_intelligence import OWNER, database, finding  # noqa: F401
from tests.test_knowledge_review import URL, review  # noqa: F401
from tests.test_knowledge_waits import chat, check_current_commitment

pytestmark = pytest.mark.usefixtures("unidentified_reference")
TRACE = {"expression": "Alex", "usage": "plain", "role": "named_person", "span_index": 0}
MIGRATION = (Path(__file__).parents[1] / "db_migrations/0152_confirmed_context.sql").read_text()


def confirm(client):
    q = client.get(URL).json()["question"]
    assert client.post(URL, json={**q, "action": "confirm", "contact_id": "alex",
                                  "display_name": "Alex Carter"}).status_code == 200


def preference(ref, *more):
    return {
        **finding({"ref": ref, "text": "fixture"}), "subject_ref": "contact:alex",
        "predicate": "preference", "statement": "Alex likes quiet keyboards.",
        "evidence": [{"ref": r, "span_index": 0, "quote": None} for r in (ref, *more)],
    }


@pytest.mark.parametrize("case", ["original", "unsupported_addition", "primary_swap", "negative"])
def test_secondary_person_cannot_change_primary_or_smuggle_in_contact(review, database, monkeypatch, case):
    client, _, ref = review
    confirm(client)
    calls = []

    def extract(body, **kwargs):
        data = json.loads(body)
        calls.append(data)
        item = preference(ref)
        if "candidates" not in data:
            return {"fact_support": "supported", "findings": [item]}
        if case == "primary_swap":
            item["subject_ref"] = "contact:two"
        elif len(calls) == 2 or case == "unsupported_addition":
            item["related_subjects"] = ["contact:two"]
        elif case == "negative":
            return {"review_verdict": "unsupported", "findings": []}
        return {"review_verdict": "supported", "findings": [item]}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert len(calls) == (2 if case == "primary_swap" else 3)
    if len(calls) == 3:
        assert not calls[-1]["candidates"][0].get("related_subjects")
    assert len(knowledge.list_items(OWNER)) == (case == "original")
    assert not client.get(URL).json()["active"]
    if case == "original":
        check_current_commitment(database, monkeypatch, True)


def test_independent_addition_requires_same_cited_full_name_and_live_uniqueness(database, monkeypatch):
    from knowledge_review_people import context_current

    ref = "1:0"
    batch = [{"ref": ref, "text": "Alex designed the stage with Taylor West."}]
    context = {"contacts": [{"contact_id": "t", "display_name": "Taylor West"}]}
    item = {**preference(ref), "statement": batch[0]["text"]}
    revised = {**item, "related_subjects": ["contact:t"]}
    result = {"review_verdict": "supported", "findings": [revised]}
    scoped = {"primary_refs": [ref], "confirmed_wait_ref": "contact:alex",
              "sources": [{"ref": ref, "text_spans": [batch[0]["text"]], "exact_quotes": []}],
              "candidates": [item]}
    monkeypatch.setattr(intelligence_model, "_ask", lambda *a, **k: result)
    checked = intelligence_model._addition_review(result, scoped, context, batch)
    intelligence_model._check_review_identity(checked, item, context, scoped["sources"])
    assert checked["findings"] == [revised] and context["additional_person"] == ("taylor west", "t")
    with database() as conn:
        for i in ("t", "rival"):
            conn.execute("INSERT INTO contacts(contact_id,display_name,owner_email) VALUES (%s,'Taylor West',%s)",
                         (i, OWNER))
            assert context_current(conn.cursor(), OWNER, {}, context) == (i == "t")


@pytest.mark.parametrize("case", ["cited", "uncited", "revoked", "no_context", "migration"])
def test_incomplete_uses_new_original_evidence_once(review, database, monkeypatch, case):
    client, _, ref = review
    confirm(client)
    with database() as conn:
        sid = chat(conn, "different", "Alex Carter confirmed a preference for quiet keyboards.")
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (sid,))
        if case == "migration":
            conn.execute("UPDATE knowledge_learning SET status='deferred' WHERE source_id<>%s", (sid,))
            conn.execute("UPDATE knowledge_review_answers SET last_review_stage='model',last_review_outcome='waiting'")
            conn.execute("UPDATE knowledge_waits SET wake=NULL")
            conn.execute(MIGRATION[MIGRATION.index("-- Preserve"):])
            assert waits.refill(conn.cursor(), OWNER, maintenance=True) == 1
    links = {} if case == "no_context" else {(sid, 0): ("claim", 7, 1)}

    def expand(owner, primary, batch):
        with database() as conn:
            return support.discover(conn.cursor(), owner, primary, {s["source_id"] for s in batch})

    monkeypatch.setattr(support, "expand", expand)
    monkeypatch.setattr(support, "_links", lambda *a: links)
    calls = []

    def extract(body, **kwargs):
        data = json.loads(body)
        calls.append(data)
        if not data.get("additional_refs"):
            return {"fact_support": "incomplete", "findings": []}
        assert data["additional_refs"] == [f"{sid}:0"]
        assert data["primary_refs"] == [ref]
        item = preference(ref) if case == "uncited" else preference(ref, f"{sid}:0")
        if "candidates" in data:
            if case == "revoked":
                links.clear()
            return {"review_verdict": "supported", "findings": [item]}
        return {"fact_support": "supported", "findings": [item]}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert len(calls) == {"migration": 2, "no_context": 1}.get(case, 3)
    assert len(knowledge.list_items(OWNER)) == int(case in ("cited", "migration"))
    assert not client.get(URL).json()["active"]
    if case == "cited":
        check_current_commitment(database, monkeypatch, True)


@pytest.mark.parametrize("case", ["exact", "legacy", "revoked", "conflict"])
def test_one_answer_two_claims_separate_review_without_second_label(review, database, monkeypatch, case):
    client, _, ref = review
    with database() as conn:
        conn.execute("""UPDATE knowledge_waits SET question_state='action',question_name='alex',
             question_refs='{contact:alex,contact:two}',review_trace=%s""",
                     (None if case == "legacy" else Jsonb(TRACE),))
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,
                       question_name,question_refs,review_trace,question_state)
            SELECT user_email,source_id,part,'sibling',claim || '{"statement":"Alex prefers low noise."}',
                   contacts,question_name,question_refs,%s,'optional' FROM knowledge_waits""", (Jsonb(TRACE),))
    confirm(client)
    monkeypatch.setattr(intelligence_model, "call_llm_json",
                        lambda *a, **k: {"fact_support": "incomplete", "findings": []})
    assert jobs.process_once([OWNER])
    monkeypatch.setattr(admission.focus, "enabled", lambda: True)
    monkeypatch.setattr(admission.focus, "locate", lambda *a: TRACE)
    monkeypatch.setattr(admission, "evaluate", lambda *a: pytest.fail("unnecessary question"))
    assert admission.process(OWNER)
    with database() as conn:
        sibling = conn.execute("SELECT * FROM knowledge_waits WHERE claim_key='sibling'").fetchone()
        assert sibling["reuse_key"] and not sibling["answer_contact"] and sibling["evidence_only"]
        # A different candidate's activity must not reopen an identified occurrence.
        with conn.cursor() as cur:
            waits.signal(cur, OWNER, ["contact:two"], [{"source_id": 99001}])
        assert conn.execute("SELECT wake FROM knowledge_waits WHERE claim_key='sibling'").fetchone()["wake"] == sibling["wake"]
        if case == "revoked":
            conn.execute("DELETE FROM knowledge_review_answers")
    assert not client.get(URL).json()["active"]
    if case == "revoked":
        assert not jobs.process_once([OWNER])
        with database() as conn:
            assert conn.execute("SELECT question_state FROM knowledge_waits WHERE claim_key='sibling'").fetchone()["question_state"] == "pending"
        return

    def extract(body, **kwargs):
        payload = json.loads(body)
        assert payload["confirmed_wait_ref"] == "contact:alex"
        assert payload["pending_claim"]["statement"] == "Alex prefers low noise."
        item = preference(ref)
        if "candidates" in payload:
            if case == "conflict":
                with database() as conn:
                    conn.execute("UPDATE knowledge_review_answers SET contact_id='two'")
            return {"review_verdict": "supported", "findings": [item]}
        return {"fact_support": "supported", "findings": [item]}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert len(knowledge.list_items(OWNER)) == int(case != "conflict")
    with database() as conn:
        answers = conn.execute("SELECT review_count FROM knowledge_review_answers").fetchall()
        assert answers == [{"review_count": 1}]


def test_no_implicit_alias_or_cross_occurrence_reuse():
    primary = {"kind": "message", "text": "Alex joined.", "payload": {"forwarded": False}}
    answer = {"contact_id": "alex", "mention": TRACE}
    refs = ["contact:alex", "contact:two"]
    assert mentions.match(primary, TRACE, refs, [answer]) == answer
    for changed in ({"usage": "quoted"}, {"span_index": 1}, {"role": "mentioned_person"}):
        assert not mentions.match(primary, {**TRACE, **changed}, refs, [answer])
    assert not mentions.match({**primary, "text": "Alex asked Alex."}, TRACE, refs, [answer])
    assert not mentions.match({**primary, "payload": {"forwarded": True}}, TRACE, refs, [answer])
    assert not mentions.match(primary, TRACE, refs, [answer, {**answer, "contact_id": "two"}])
    assert not mentions.match(primary, TRACE, refs[1:], [answer])


def test_outcome_cohorts_are_scoped_and_do_not_leak_payloads(database):
    from scripts.proactive_outcomes import outcomes
    from tests.test_intelligence import OTHER, setup_owner

    setup_owner(database)
    with database() as conn:
        for i, (user, status, age) in enumerate([
            (OWNER, "accepted", 2), (OWNER, "dismissed", 5), (OWNER, "pending", 45),
            (OWNER, "accepted", 31), (OTHER, "accepted", 3),
        ]):
            conn.execute(
                """INSERT INTO intelligence_proposals
                   (proposal_id,user_email,kind,status,dedupe_key,payload,evidence,reason,created_at)
                   VALUES (%s,%s,'task',%s,%s,%s,'[]','private',now()-%s*interval '1 day')""",
                (str(i), user, status, str(i), Jsonb({"work_basis": "owner_task", "statement": "private"}), age),
            )
        conn.execute("INSERT INTO todos(todo_id,analysis_owner,status) VALUES ('task-one',%s,'completed')", (OWNER,))
        conn.execute("UPDATE intelligence_proposals SET accepted_id='task-one' WHERE proposal_id='0'")
        assert outcomes(conn.cursor(), OWNER) == {
            "created_last_30_days": {"task": {"accepted": 1, "dismissed": 1}},
            "pending_over_7_days": {"task": 1}, "accepted_tasks_now_completed": 1,
            "tasks_by_review": {"owner_task": {"accepted": 1, "dismissed": 1}},
            "tasks_by_assignee": {"unknown": {"accepted": 1, "dismissed": 1}},
            "tasks_with_completion_evidence_last_30_days": 0,
        }
