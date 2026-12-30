# ruff: noqa: F811
"""Cross-record evidence, review pagination, and state transitions with a real database."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

import intelligence as store
import intelligence_events
import intelligence_model as model
import intelligence_pending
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

DAY = datetime(2026, 2, 4, 12, tzinfo=timezone.utc)


def source(database, message, *, ident="request", outgoing=True, minutes=0):
    ingest(
        database,
        ident=ident,
        body=message,
        outgoing=outgoing,
        sent=(DAY + timedelta(minutes=minutes)).isoformat(),
    )


def candidate(batch, ctx, kind="task"):
    f = finding(batch[0], kind=kind)
    f["statement"] = "Sign the studio agreement"
    return store.validate_findings({"findings": [f]}, batch, ctx)[0]


def legacy(database, f):
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
            VALUES('intel_old',%s,'task','legacy',%s,%s,'Previous suggestion')""",
            (OWNER, Jsonb({k: v for k, v in f.items() if k != "evidence"}), Jsonb(f["evidence"])),
        )


def answer(outcome, records, **kw):
    return {
        "decision": outcome,
        "reason": "The cited exchange establishes the outcome.",
        "title": "Studio open day",
        "local_time": None,
        "date": None,
        "evidence": [{"ref": r["ref"], "quote": r["text"]} for r in records],
        **kw,
    }


@pytest.mark.parametrize("linked, classified_open", [(True, False), (False, False), (True, True)])
def test_project_document_can_retire_existing_proposal_without_creating_task(
    database, monkeypatch, linked, classified_open
):
    setup_owner(database)
    source(database, "I will sign the studio agreement.")
    batch = store.next_batch(OWNER, FUTURE)
    f = candidate(batch, store.context_for(OWNER, batch))
    legacy(database, f)
    with database() as conn:
        conn.execute(
            "INSERT INTO documents(document_id,title,content,document_date) VALUES('signed','Executed instrument','Signed by both parties.',%s)",
            (DAY + timedelta(hours=1),),
        )
        conn.execute(
            "INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence) VALUES('studio',%s,'Studio','','[]')",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,document_id) VALUES('studio','signed')"
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,conversation_id) VALUES('studio',%s)",
            (batch[0]["payload"]["conversation_id"],),
        )

    def decide(prompt, **kwargs):
        payload = json.loads(prompt)
        if "action" in payload:
            return {
                "confirmed_attendance": False,
                "open_owner_work": True,
                "title": "",
                "date": None,
                "local_time": None,
                "evidence": [],
            }
        if "request" in payload:
            [doc] = payload["context"]["related"]
            return {
                "completed": True,
                "citation": {"ref": doc["ref"], "quote": "Signed by both parties."},
            }
        if classified_open:
            request = next(r for r in payload["context"]["lookback"] if r["kind"] == "message")
            return answer("owner_task", [request])
        sources = json.loads(prompt)["context"]["lookback"]
        signed = next(r for r in sources if r["kind"] == "document")
        assert "Signed by both parties" in signed["text"]
        if not linked:
            with database() as conn:
                conn.execute("DELETE FROM project_record_links WHERE document_id='signed'")
        return answer("resolved", [signed])

    monkeypatch.setattr(work, "call_llm_json", decide)
    assert intelligence_pending.review_next(run(database))
    with database() as conn:
        row = conn.execute(
            "SELECT status,resolution_evidence FROM intelligence_proposals"
        ).fetchone()
        if linked:
            assert (
                row["status"] == "expired"
                and row["resolution_evidence"][0]["entity_id"] == "signed"
            )
        else:
            assert row["status"] == "pending"
        assert not conn.execute("SELECT 1 FROM todos").fetchone()


def test_completion_check_runs_after_empty_extraction(database, monkeypatch):
    setup_owner(database)
    source(database, "Please sign the studio agreement.", outgoing=False)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    legacy(database, candidate(batch, ctx))
    store.apply_batch(OWNER, run(database), batch, ctx, [])
    source(database, "Signed.", ident="answer", minutes=4)
    batch = store.next_batch(OWNER, FUTURE)

    def ask(payload, *, phase):
        assert phase.startswith("Extract")
        return {"findings": []}

    def check(prompt, *, response_format, **kwargs):
        if response_format["json_schema"]["name"] == "open_work_completion":
            assert any(t["todo_id"] == "intel_old" for t in json.loads(prompt)["context"]["tasks"])
            return {"matches": [{"todo_id": "intel_old", "ref": batch[0]["ref"], "span_index": 0}]}
        return {"completed": True}

    monkeypatch.setattr(model, "_ask_validated", ask)
    monkeypatch.setattr(model, "call_llm_json", check)
    ctx, findings = model.analyze(OWNER, batch)
    assert store.apply_batch(OWNER, run(database), batch, ctx, findings)["proposals_expired"] == 1


def test_unreviewed_task_and_unsupported_stake_never_create_work(database, monkeypatch):
    setup_owner(database)
    source(database, "Please wave to the stage manager.", outgoing=False)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    f = candidate(batch, ctx)
    assert store.apply_batch(OWNER, run(database), batch, ctx, [f])["findings_skipped"] == 1
    monkeypatch.setattr(work, "call_llm_json", lambda *a, **k: answer("tracked_dependency", batch))
    assert work.review(f, batch, ctx, now=DAY, owner=OWNER)[0] == "uncertain"
    monkeypatch.setattr(work, "call_llm_json", lambda *a, **k: answer("event", batch))
    assert work.review(f, batch, ctx, now=DAY, owner=OWNER)[0] == "uncertain"


def test_reclassify_accept_and_deduplicate_attendance(database, monkeypatch):
    setup_owner(database)
    source(database, "Would you come to the open day next week?", outgoing=False)
    source(database, "Yes, I will come to the studio open day.", ident="yes", minutes=2)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    legacy(database, candidate(batch, ctx))
    monkeypatch.setattr(store, "utcnow", lambda: DAY + timedelta(hours=2))

    def decide(payload, **kw):
        sources = json.loads(payload)["context"]["lookback"]
        if "action" in json.loads(payload):
            return {
                "confirmed_attendance": True,
                "open_owner_work": False,
                "title": "Studio open day",
                "date": "2026-02-11",
                "local_time": None,
                "evidence": [{"ref": r["ref"], "quote": r["text"]} for r in sources],
            }
        return answer("owner_task", sources)

    monkeypatch.setattr(work, "call_llm_json", decide)
    assert intelligence_pending.review_next(run(database))
    [event] = store.list_proposals(OWNER)
    assert event["kind"] == "event" and event["payload"]["event_time"] is None
    assert len({e["entity_id"] for e in event["source_evidence"]}) == 2
    assert store.resolve_proposal(OTHER, event["proposal_id"], accept=True) is None
    assert (
        store.resolve_proposal(OWNER, event["proposal_id"], accept=True)["reason"]
        == "event_details_required"
    )
    with database() as conn:
        conn.execute(
            "ALTER TABLE events ADD end_date timestamptz, ADD raw jsonb, ADD types text[], ADD tags text[], ADD place_id text"
        )
    import events

    monkeypatch.setattr(events, "_enqueue_event_tag_enrichment", lambda ident: None)
    edits = intelligence_events.EventEdits(
        title=event["suggested_value"], start="2026-02-11T13:00", contact_ids=["alex"]
    )
    result = store.resolve_proposal(OWNER, event["proposal_id"], accept=True, event_edits=edits)
    assert result["accepted"]
    assert (
        store.resolve_proposal(OWNER, event["proposal_id"], accept=True, event_edits=edits)["id"]
        == result["id"]
    )
    with database() as conn, conn.cursor() as cur:
        assert (
            intelligence_events.matching_event(cur, edits.title, edits.start.date())["id"]
            == result["id"]
        )
        assert (
            cur.execute(
                "SELECT contact_id FROM event_contacts WHERE event_id=%s", (result["id"],)
            ).fetchone()["contact_id"]
            == "alex"
        )


def test_normal_review_pages_past_twelve_without_reprocessing_first_page(database):
    setup_owner(database)
    for i in range(17):
        source(database, f"Independent source number {i}.", ident=str(i), minutes=i)
    cutoff = store.utcnow()
    job = run(database)
    first = store.next_batch(OWNER, cutoff, review=True)
    store.apply_batch(OWNER, job, first, {}, [], review=True, advance_review=True)
    with database() as conn:
        progress = conn.execute(
            "SELECT reviewed,review_cursor FROM intelligence_runs WHERE run_id=%s", (job["run_id"],)
        ).fetchone()
    assert not progress["reviewed"]
    second = store.next_batch(OWNER, cutoff, review=True, after_source=progress["review_cursor"])
    assert len(first) == 12 and len(second) == 5
    assert not {r["ref"] for r in first} & {r["ref"] for r in second}


def test_document_completion_compares_state_before_enabling_writes(database, monkeypatch):
    setup_owner(database)
    with database() as conn:
        conn.execute(
            "INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence) VALUES('studio',%s,'Studio','','[]')",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO todos(todo_id,description,project_id,created_at) VALUES('sign','Sign the studio agreement','studio',%s)",
            (DAY,),
        )
        conn.execute(
            "INSERT INTO documents(document_id,title,content,document_date) VALUES('signed','Studio agreement','Executed on behalf of the studio.',%s)",
            (DAY + timedelta(days=1),),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,document_id) VALUES('studio','signed')"
        )
    batch = store.next_batch(OWNER, FUTURE)
    check = {**finding(batch[0], kind="complete"), "existing_id": "sign"}
    monkeypatch.setattr(model, "_ask_validated", lambda *a, **kw: {"findings": [check]})
    monkeypatch.setattr(model, "call_llm_json", lambda *a, **kw: {"completed": True})
    ctx, findings = model.analyze(OWNER, batch)
    monkeypatch.delenv("INTELLIGENCE_DOCUMENT_COMPLETION_MODE", raising=False)
    assert (
        store.apply_batch(OWNER, run(database), batch, ctx, findings)[
            "document_completions_observed"
        ]
        == 1
    )
    with database() as conn:
        assert conn.execute("SELECT status FROM todos").fetchone()["status"] == "pending"
    monkeypatch.setenv("INTELLIGENCE_DOCUMENT_COMPLETION_MODE", "apply")
    assert store.apply_batch(OWNER, run(database), batch, ctx, findings)["tasks_completed"] == 1


def test_cross_account_graph_and_generated_documents_excluded(database):
    setup_owner(database)
    source(database, "The exhibition is moving forward.")
    ingest(database, owner=OTHER, body="Private other-account project", ident="other")
    batch = store.next_batch(OWNER, FUTURE)
    with database() as conn:
        conn.execute(
            "INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence) VALUES('studio',%s,'Exhibition','','[]')",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,conversation_id) SELECT 'studio',conversation_id FROM messaging_conversations"
        )
        conn.execute(
            "INSERT INTO documents(document_id,title,content,raw_metadata) VALUES('generated','Exhibition','Assistant-generated agenda.',%s)",
            (Jsonb({"evidence_origin": "app_generated"}),),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,document_id) VALUES('studio','generated')"
        )
    ctx = store.context_for(OWNER, batch, work_graph=True)
    assert not any(
        "other-account" in r["text"] or r["entity_id"] == "generated" for r in ctx["graph_sources"]
    )
    assert not any(r["id"] == "generated" for r in ctx["related"])


def test_late_deleted_resolution_cannot_retire_pending_proposal(database, monkeypatch):
    setup_owner(database)
    source(database, "I will sign the studio agreement.")
    batch = store.next_batch(OWNER, FUTURE)
    legacy(database, candidate(batch, store.context_for(OWNER, batch)))
    source(database, "The studio agreement is signed.", ident="done", minutes=4)

    def change_after_review(prompt, **kw):
        sources = json.loads(prompt)["context"]["lookback"]
        proof = next(r for r in sources if "is signed" in r["text"])
        with database() as conn:
            conn.execute("UPDATE messaging_messages SET deleted=TRUE WHERE external_id='done'")
        return answer("resolved", [proof])

    monkeypatch.setattr(work, "call_llm_json", change_after_review)
    assert intelligence_pending.review_next(run(database))
    assert len(store.list_proposals(OWNER)) == 1


def test_direct_reply_wins_over_due_tasks_and_a_similar_neighbor():
    sources = [{"text_spans": ["Done."], "metadata": {"conversation_id": "chat", "reply_id": "42"}}]
    tasks = [
        {"todo_id": str(i), "description": "Unrelated due task", "status": "pending"}
        for i in range(25)
    ]
    for msg in ("other", "original"):
        tasks.append(
            {
                "todo_id": msg,
                "description": "Send the form",
                "status": "pending",
                "request_evidence": [{"kind": "message", "entity_id": msg}],
            }
        )
    ctx = {
        "tasks": tasks,
        "lookback": [
            {"message_id": "other", "external_id": "41", "conversation_id": "chat"},
            {"message_id": "original", "external_id": "42", "conversation_id": "chat"},
        ],
    }
    assert [t["todo_id"] for t in model._completion_targets(sources, ctx, set())] == [
        "original",
        "other",
    ]


def test_unrelated_actor_cannot_close_pending_work(database, monkeypatch):
    setup_owner(database)
    source(database, "I will sign the studio agreement.")
    batch = store.next_batch(OWNER, FUTURE)
    legacy(database, candidate(batch, store.context_for(OWNER, batch)))
    source(
        database, "I signed the studio agreement.", outgoing=False, ident="other-actor", minutes=5
    )

    def wrong_actor(prompt, **kwargs):
        support = next(r for r in json.loads(prompt)["context"]["lookback"] if not r["outgoing"])
        return answer("resolved", [support])

    monkeypatch.setattr(work, "call_llm_json", wrong_actor)
    assert intelligence_pending.review_next(run(database))
    assert [p["proposal_id"] for p in store.list_proposals(OWNER)] == ["intel_old"]


def test_attendance_has_no_task_assignee_and_exact_messenger_ids_stay_resolvable(database):
    setup_owner(database)
    source(database, "Please come to the open day.", outgoing=False)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch)
    person = next(p for p in ctx["people"] if not p["is_self"])
    raw = {
        **finding(batch[0], kind="event"),
        "assignee_kind": "contact",
        "assignee_ref": person["identity_id"],
    }
    [event] = store.validate_findings({"findings": [raw]}, batch, ctx)
    assert (event["subject_ref"], event["assignee_kind"], event["assignee_ref"]) == (
        "self",
        "user",
        None,
    )
    [other] = store.validate_findings({"findings": [{**raw, "kind": "task"}]}, batch, ctx)
    assert (other["assignee_kind"], other["assignee_ref"]) == ("identity", person["identity_id"])
    with pytest.raises(ValueError, match="invalid_assignee"):
        store.validate_findings(
            {"findings": [{**raw, "kind": "task", "assignee_ref": "unseen-identity"}]}, batch, ctx
        )


@pytest.mark.parametrize(
    "first,include_stake,expected",
    [
        ("tracked_dependency", False, "uncertain"),
        ("tracked_dependency", True, "tracked_dependency"),
        ("irrelevant", True, "tracked_dependency"),
        ("irrelevant", False, "irrelevant"),
    ],
)
def test_third_party_work_requires_the_owners_own_stake(
    database, monkeypatch, first, include_stake, expected
):
    setup_owner(database)
    source(database, "I will deliver the diagrams on Monday.", outgoing=False)
    source(database, "I need those diagrams to finish my inspection.", ident="stake", minutes=2)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch, work_graph=True)
    performer = batch[0]["payload"]["identity_id"]
    raw = {
        **finding(batch[0], kind="task"),
        "assignee_kind": "identity",
        "assignee_ref": performer,
        "statement": "Deliver inspection diagrams",
    }
    [f] = store.validate_findings({"findings": [raw]}, batch, ctx)

    def verify(prompt, *, response_format, **kwargs):
        records = json.loads(prompt)["context"]["lookback"]
        if response_format["json_schema"]["name"] == "dependency_stake":
            payload = json.loads(prompt)
            [performer] = payload["performer_messages"]
            [owner] = payload["owner_messages"]

            def cite(r):
                return {"ref": r["ref"], "quote": r["text"]}

            return {
                "outstanding_dependency": True,
                "performer_commitment": cite(performer),
                "owner_stake": cite(owner if include_stake else performer),
            }
        options = response_format["json_schema"]["schema"]["properties"]["decision"]["enum"]
        assert "owner_task" not in options
        assert {r["speaker_role"] for r in records} == {
            "account_owner",
            "proposed_third_party_assignee",
        }
        return answer(
            first,
            records
            if include_stake
            else [r for r in records if r["speaker_role"] != "account_owner"],
        )

    monkeypatch.setattr(work, "call_llm_json", verify)
    outcome, _ = work.review(f, batch, ctx, now=DAY, owner=OWNER)
    assert outcome == expected


def test_reconciliation_preserves_exact_source_bound_performer():
    evidence = [{"ref": "1:0", "span_index": 0, "quote": None}]
    candidate = {
        "kind": "task",
        "assignee_kind": "identity",
        "assignee_ref": "performer",
        "subject_ref": "general",
        "statement": "Deliver inspection diagrams",
        "reason": "The technician committed to delivery.",
        "evidence": evidence,
    }
    rewritten = {
        **candidate,
        "assignee_kind": "user",
        "assignee_ref": None,
        "statement": "Owner to deliver diagrams",
    }
    batch = [
        {
            "kind": "message",
            "ref": "1:0",
            "payload": {"outgoing": False, "forwarded": False, "identity_id": "performer"},
        }
    ]
    model._restore_speaker_binding([candidate], [rewritten], batch, {})
    assert rewritten == candidate


@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("assignee_kind", ["user", "unknown"])
def test_incoming_speech_alone_requires_a_direct_request(
    database, monkeypatch, requested, assignee_kind
):
    setup_owner(database)
    body = "Can you send the diagrams?" if requested else "I will send the diagrams."
    source(database, body, outgoing=False)
    batch = store.next_batch(OWNER, FUTURE)
    ctx = store.context_for(OWNER, batch, work_graph=True)
    f = candidate(batch, ctx)
    f.update(statement="Send the diagrams", assignee_kind=assignee_kind)

    def review(prompt, *, response_format, **kwargs):
        if response_format["json_schema"]["name"] == "direct_owner_request":
            assert json.loads(prompt)["proof"][0]["quote"] == body
            return {"asks_owner_to_do_this": requested}
        return answer("owner_task", batch)

    monkeypatch.setattr(work, "call_llm_json", review)
    outcome, decision = work.review(f, batch, ctx, now=DAY, owner=OWNER)
    assert outcome == ("owner_task" if requested else "irrelevant")
    if requested:
        assert decision["assignee_kind"] == "user"
