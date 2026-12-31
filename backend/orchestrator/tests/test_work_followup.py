# ruff: noqa: F811
"""Synthetic end-to-end decisions. All model calls are scripted."""

import json

import pytest

import intelligence as store
import intelligence_followup as follow
import intelligence_jobs as jobs
import intelligence_model as model
import intelligence_pending as pending
import intelligence_work as work
from tests.test_intelligence import (  # noqa: F401
    FUTURE,
    OTHER,
    OWNER,
    database,
    finding,
    ingest,
    run,
    setup_owner,
)
from tests.test_intelligence_conversation import completion, request, task
from tests.test_work_lifecycle import DAY, answer, candidate, source


def save(database):
    batch = request(database)
    context = store.context_for(OWNER, batch)
    f = task(batch, context)
    store.apply_batch(OWNER, run(database), batch, context, [f])
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET lease_until=NULL")
    return store.list_proposals(OWNER)[0]["proposal_id"]


def ready(database):
    assert follow.dispatch(OWNER)
    with database() as conn:
        conn.execute("UPDATE intelligence_work_watch SET ready_at=now() WHERE ready_at IS NOT NULL")
    assert not follow.claim([OTHER])
    job = follow.claim([OWNER])
    assert job and follow.renew(job)
    return job


def test_personal_delivery_filter_preserves_dependencies_and_counts(database):
    save(database)
    with database() as conn:
        cur = conn.cursor()
        cur.execute("""UPDATE intelligence_proposals SET payload=payload ||
                       '{"work_basis":"tracked_dependency","assignee_kind":"identity"}'""")
        cur.execute(
            "UPDATE intelligence_state SET owner_tasks_only=true WHERE user_email=%s", (OWNER,)
        )
        assert not store.pending_reviews(cur, OWNER, count_only=True)
    assert not store.list_proposals(OWNER)
    with database() as conn:
        conn.execute("UPDATE intelligence_state SET owner_tasks_only=false")
    assert len(store.list_proposals(OWNER)) == 1


def test_backfill_subscribes_existing_work_and_dismissal_stops_wakes(database):
    pid = save(database)
    with database() as conn:
        conn.execute("DELETE FROM intelligence_work_watch")
    follow.bootstrap(OWNER)
    follow.bootstrap(OWNER)
    with database() as conn:
        assert conn.execute("SELECT count(*) n FROM intelligence_work_watch").fetchone()["n"] == 1
    store.resolve_proposal(OWNER, pid, accept=False)
    completion(database)
    assert not follow.dispatch(OWNER)
    assert not follow.claim([OWNER])


def test_learned_contact_context_reaches_only_related_pending_work(database, monkeypatch):
    batch = request(database)
    ctx = store.context_for(OWNER, batch)
    proposed = {**task(batch, ctx), "related_subjects": ["contact:alex"]}
    store.apply_batch(OWNER, run(database), batch, ctx, [proposed])
    with database() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE intelligence_runs SET lease_until=NULL")
        follow.signal(cur, OWNER, ["self", "contact:unrelated"])
        follow.signal(cur, OTHER, ["contact:alex"])
        assert not cur.execute(
            "SELECT FROM intelligence_work_watch WHERE ready_at IS NOT NULL"
        ).fetchone()
        fact = {
            **finding(batch[0]),
            "subject_ref": "contact:alex",
            "predicate": "format",
            "statement": "Alex prefers an itemized quote.",
            "evidence": proposed["evidence"],
        }
        assert store._save_knowledge(cur, OWNER, fact) == "facts_created"
        cur.execute("UPDATE intelligence_work_watch SET ready_at=now() WHERE ready_at IS NOT NULL")

    def assess(prompt, **kwargs):
        body = json.loads(prompt)
        assert body["context"]["knowledge"][0]["statement"] == fact["statement"]
        return answer("uncertain", batch)

    monkeypatch.setattr(work, "call_llm_json", assess)
    job = follow.claim([OWNER])
    assert job and job["knowledge_ids"] and not job["arrivals"]
    assert pending.review_next(job, targeted=True)
    assert len(store.list_proposals(OWNER)) == 1
    with database() as conn:
        row = conn.execute("SELECT * FROM intelligence_work_watch").fetchone()
        assert row["outcome"] == "uncertain" and not row["knowledge_ids"]


@pytest.mark.parametrize(
    "body,open_work",
    [
        ("Please send the diagrams to the studio.", False),
        ("I sent the diagrams to the studio yesterday.", False),
        ("I'll send the diagrams to the studio.", True),
    ],
)
def test_second_pass_checks_outgoing_actor_and_remaining_work(
    database, monkeypatch, body, open_work
):
    setup_owner(database)
    source(database, body)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch, work_graph=True)
    f = {**candidate(batch, ctx), "statement": "Send the diagrams to the studio"}

    def assess(prompt, **kwargs):
        if "action" in json.loads(prompt):
            return {
                "open_owner_work": open_work,
                "confirmed_attendance": False,
                "date": None,
                "local_time": None,
                "title": "",
                "evidence": [],
            }
        return answer("owner_task", batch)

    monkeypatch.setattr(work, "call_llm_json", assess)
    result, _ = work.review(f, batch, ctx, now=DAY, owner=OWNER)
    assert (result == "owner_task") is open_work


def test_later_batch_turn_suppresses_already_delivered_work(database, monkeypatch):
    batch = request(database)
    ctx = store.context_for(OWNER, batch)
    f = task(batch, ctx)
    completion(database)
    batch = store.next_batch(OWNER, FUTURE)

    def verify(prompt, **kwargs):
        [later] = json.loads(prompt)["context"]["lookback"]
        assert later["speaker"] == "account_owner" and later["speaker_is_task_assignee"]
        return {"completed": True, "message_id": later["message_id"], "quote": later["body"]}

    monkeypatch.setattr(model, "call_llm_json", verify)
    model._review_resolved_request(f, batch, {**ctx, "lookback": []}, owner=OWNER)
    assert store.apply_batch(OWNER, run(database), batch, ctx, [f])["proposals_suppressed"] == 1


def test_worker_checks_later_delivery_when_primary_reviewer_abstains(database, monkeypatch):
    save(database)
    completion(database)
    assert follow.dispatch(OWNER)
    with database() as conn:
        conn.execute("UPDATE intelligence_work_watch SET ready_at=now()")

    def verify(prompt, **kwargs):
        later = json.loads(prompt)["context"]["lookback"][0]
        return {"completed": True, "message_id": later["message_id"], "quote": later["body"]}

    monkeypatch.setattr(work, "review", lambda candidate, *a, **k: ("uncertain", candidate))
    monkeypatch.setattr(model, "call_llm_json", verify)
    assert jobs.process_once([OWNER], prefer_followup=True)
    with database() as conn:
        p = conn.execute("SELECT status,resolution_evidence FROM intelligence_proposals").fetchone()
        assert p["status"] == "expired"
        assert p["resolution_evidence"][0]["quote"] == "Done, I sent the full quote to Alex."
        assert not conn.execute("SELECT FROM todos").fetchone()


def test_owner_is_serialized_and_followup_retries_are_bounded(database, monkeypatch):
    save(database)
    completion(database)
    job = ready(database)
    assert not jobs.claim_run([OWNER])
    with database() as conn:
        assert follow.finish(conn.cursor(), job, "deferred", delay=1)

    def unavailable(*a, **k):
        raise RuntimeError("synthetic outage")

    monkeypatch.setattr(work, "review", unavailable)
    for attempt in range(1, 4):
        with database() as conn:
            conn.execute(
                "UPDATE intelligence_work_watch SET ready_at=now() WHERE ready_at IS NOT NULL"
            )
        assert jobs.process_once([OWNER], prefer_followup=True)
        with database() as conn:
            row = conn.execute("SELECT * FROM intelligence_work_watch").fetchone()
            assert row["attempts"] == attempt
            assert bool(row["ready_at"]) == (attempt < 3)
            assert not row["lease_token"]
    assert len(store.list_proposals(OWNER)) == 1


@pytest.mark.parametrize("change", ["none", "dismissed", "new_signal", "forwarded"])
def test_new_arrival_revisits_only_open_matching_proposal(database, monkeypatch, change):
    pid = save(database)
    completion(database, forwarded=change == "forwarded")
    if change == "forwarded":
        assert not follow.dispatch(OWNER)
        return
    job = ready(database)
    assert not follow.claim([OWNER])

    def assess(prompt, **kwargs):
        rows = json.loads(prompt)["context"]["lookback"]
        later = next(r for r in rows if r["outgoing"])
        if change == "dismissed":
            store.resolve_proposal(OWNER, pid, accept=False)
        if change == "new_signal":
            with database() as conn:
                follow.signal(conn.cursor(), OWNER, job["subjects"])
        return answer("resolved", [later])

    monkeypatch.setattr(work, "call_llm_json", assess)
    assert pending.review_next(job, targeted=True)
    with database() as conn:
        p = conn.execute("SELECT status FROM intelligence_proposals").fetchone()
        assert (
            p["status"]
            == {"none": "expired", "dismissed": "dismissed", "new_signal": "pending"}[change]
        )
        watch = conn.execute("SELECT * FROM intelligence_work_watch").fetchone()
        assert (watch["ready_at"] is not None) == (change == "new_signal")
        assert watch["lease_until"] is None


@pytest.mark.parametrize("case", ["done", "partial", "manual_edit", "wrong_actor"])
def test_accepted_task_closure_needs_independent_proof_and_live_version(
    database, monkeypatch, case
):
    pid = save(database)
    assert store.resolve_proposal(OWNER, pid, accept=True)["accepted"]
    with database() as conn:
        conn.execute("UPDATE todos SET created_at='2026-01-03T10:30:00Z'")
    completion(database, outgoing=case != "wrong_actor")
    job = ready(database)
    calls = []

    def assess(prompt, **kwargs):
        body = json.loads(prompt)
        calls.append(kwargs["response_format"]["json_schema"]["name"])
        if "sources" in body:
            return {
                "matches": [
                    {
                        "todo_id": body["context"]["tasks"][0]["todo_id"],
                        "ref": body["sources"][0]["ref"],
                        "span_index": 0,
                    }
                ]
            }
        if case == "manual_edit":
            with database() as conn:
                conn.execute("UPDATE todos SET description='Send a second quote'")
        [proof] = body["evidence"]
        assert proof["speaker"] == "account_owner" and proof["speaker_is_task_assignee"]
        return {"completed": case != "partial"}

    monkeypatch.setattr(model, "call_llm_json", assess)
    assert pending.review_next(job, targeted=True)
    with database() as conn:
        task_row = conn.execute("SELECT * FROM todos").fetchone()
        assert (task_row["status"] == "completed") == (case == "done")
        assert ("completion_review" in calls) == (case != "wrong_actor")
        if case == "wrong_actor":
            assert not calls
        assert len(conn.execute("SELECT * FROM intelligence_proposals").fetchall()) == 1


@pytest.mark.parametrize("targeted", [True, False])
@pytest.mark.parametrize(
    "verdict", ["irrelevant", "original_only", "cancelled", "withdrawn", "resolved"]
)
def test_requester_delivery_cannot_erase_owner_work(database, monkeypatch, targeted, verdict):
    save(database)
    withdrawn = verdict == "withdrawn"
    body = "I sent Alex the full quote just now."
    if withdrawn:
        body += " You no longer need to send your copy."
    ingest(database, ident="reply", outgoing=False, sent="2026-01-03T11:00:00Z", body=body)

    def assess(prompt, *, response_format, **kwargs):
        data = json.loads(prompt)
        name = response_format["json_schema"]["name"]
        if name == "work_withdrawal":
            assert data["later_message"] == body
            return {"explicit_withdrawal": withdrawn}
        records = data["context"]["lookback"]
        if name == "work_role_review":
            [request_row] = records
            assert request_row["text"] == "Please send the full quote to Alex."
            return {
                "actor": "owner",
                "citation": {"ref": request_row["ref"], "quote": request_row["text"]},
            }
        original = next(r for r in records if r["text"] != body)
        arrival = next(r for r in records if r["text"] == body)
        if verdict == "original_only":
            return answer("irrelevant", [original])
        return answer("cancelled" if withdrawn else verdict, [arrival, original])

    monkeypatch.setattr(work, "call_llm_json", assess)
    assert pending.review_next(ready(database) if targeted else run(database), targeted=targeted)
    with database() as conn:
        row = conn.execute("SELECT status FROM intelligence_proposals").fetchone()
        assert row["status"] == ("expired" if withdrawn else "pending")


@pytest.mark.parametrize("confirmed", [True, False])
def test_scheduled_disagreement_requires_independent_proof(database, monkeypatch, confirmed):
    """The inexpensive signal can trigger review but cannot close a task by itself."""
    save(database)
    completion(database)
    monkeypatch.setattr(work.roles, "opinion", lambda *_: None)
    monkeypatch.setattr(
        work.work_decisions, "inspect", lambda *_: {"axes": {"resolution": "settled"}}
    )
    monkeypatch.setattr(work, "call_llm_json", lambda *a, **k: answer("uncertain", []))
    checks = []

    def verify(prompt, **kwargs):
        later = json.loads(prompt)["context"]["lookback"][0]
        checks.append(later["message_id"])
        return {"completed": confirmed, "message_id": later["message_id"], "quote": later["body"]}

    monkeypatch.setattr(model, "call_llm_json", verify)
    assert pending.review_next(run(database))
    assert len(checks) == 1
    with database() as conn:
        row = conn.execute("SELECT status FROM intelligence_proposals").fetchone()
        assert row["status"] == ("expired" if confirmed else "pending")
