# ruff: noqa: F811
"""Exercise the real extractor, controller, worker and durable wait receipts."""

import json

import pytest

import intelligence_model
import knowledge
import knowledge_jobs as jobs
import knowledge_screen
import knowledge_waits
import learning_progress
from tests.test_intelligence import (  # noqa: F401
    OTHER,
    OWNER,
    database,
    deferred,
    finding,
    setup_owner,
)

pytestmark = pytest.mark.usefixtures("unidentified_reference")


def chat(conn, thread, text, when="now"):
    conn.execute(
        "INSERT INTO conversation_threads VALUES(%s,%s) ON CONFLICT DO NOTHING", (thread, OWNER)
    )
    conn.execute(
        """INSERT INTO conversation_messages(thread_id,role,content,created_at)
        VALUES(%s,'user',%s,%s::timestamptz)""",
        (thread, text, when),
    )
    return conn.execute("SELECT max(source_id) AS id FROM intelligence_sources").fetchone()["id"]


def test_review_retains_only_current_support_for_the_same_question(database):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "primary", "Alex likes quiet keyboards.")
        support = f"{chat(conn, 'context', 'Alex works at the workshop.')}:0"
        ref = f"{original}:0"
        claim = deferred(ref)["deferred_claims"][0]
        job = {"user_email": OWNER, "source_id": original, "part": 0, "started_at": "2026-01-03T11:00:00Z"}
        cur = conn.cursor()
        knowledge_waits.register(cur, job, [claim], [ref])
        wait = conn.execute("SELECT claim_key,claim FROM knowledge_waits WHERE source_id=%s", (original,)).fetchone()
        job["wait"] = {**wait, "wake": {"contact": "identity_review"}}
        suggested = {**claim, "supporting_refs": [ref, support, support, "999:0"]}
        for update, expected in (({**suggested, "statement": "Other fact."}, []), (suggested, [support])):
            knowledge_waits.finish(cur, job, "waiting", [ref, support], [update])
            saved = conn.execute("SELECT claim FROM knowledge_waits WHERE source_id=%s", (original,)).fetchone()
            assert saved["claim"]["supporting_refs"] == expected


def check_current_commitment(database, monkeypatch, resolved):
    """Only a new, actionable commitment can turn learned context into proposed work."""
    import intelligence
    from tests.test_intelligence import FUTURE, ingest, run

    assert not intelligence.list_proposals(OWNER)
    ingest(database, body="I'll choose a keyboard for Alex Carter this week.")
    batch = intelligence.next_batch(OWNER, FUTURE)
    fresh = next(r for r in batch if r["kind"] == "message" and r["actionable"])
    calls = []

    def propose(body, **kwargs):
        payload = json.loads(body)
        facts = payload["context"]["knowledge"]
        preference = any(k["subject_ref"] == "contact:alex" and k["predicate"] == "preference"
                         for k in facts)
        calls.append(preference)
        title = "Choose a quiet keyboard for Alex Carter" if preference else "Choose a keyboard for Alex Carter"
        task = {**finding(fresh, kind="task"), "statement": title, "reason": "Owner committed to choosing."}
        return {"findings": [task]}

    def review(body, *, response_format, **kwargs):
        if response_format["json_schema"]["name"] == "attendance_review":
            return {"confirmed_attendance": False, "open_owner_work": True, "title": "", "date": None, "local_time": None, "evidence": []}
        return {
            "decision": "owner_task", "reason": "The owner committed to choosing a keyboard.",
            "title": "", "date": None, "local_time": None,
            "evidence": [{"ref": fresh["ref"], "quote": fresh["text"]}],
        }

    monkeypatch.setattr(intelligence_model, "call_llm_json", propose)
    monkeypatch.setattr(intelligence_model.intelligence_work, "call_llm_json", review)
    ctx, findings = intelligence_model.analyze(OWNER, batch)
    assert calls == [resolved, resolved]
    intelligence.apply_batch(OWNER, run(database), batch, ctx, findings)
    proposal, = intelligence.list_proposals(OWNER)
    assert proposal["kind"] == "task"
    assert ("quiet" in proposal["payload"]["statement"]) == resolved
    assert {e["source_id"] for e in proposal["source_evidence"]} == {fresh["source_id"]}
    assert not intelligence.list_proposals(OTHER)


@pytest.mark.parametrize("watch_only", [True, False])
@pytest.mark.parametrize("cite_trigger", [True, False])
def test_cross_thread_claim_resolution_preserves_sibling_and_requires_real_citations(
    database, monkeypatch, cite_trigger, watch_only
):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "one", "Alex likes quiet keyboards. Sam has a dog.")
    ref = f"{original}:0"
    blocked = deferred(ref)["deferred_claims"][0]
    blocked["candidate_refs"] = [] if watch_only else ["contact:alex"]
    sibling = {
        **blocked,
        "statement": "Sam has a dog.",
        "missing": "Which Sam?",
        "candidate_refs": [],
    }

    def extract(body, **kwargs):
        payload = json.loads(body)
        if payload["primary_refs"] == [ref] and "pending_claim" not in payload:
            return {"findings": [], "deferred_claims": [blocked, sibling]}
        if "pending_claim" in payload:
            assert payload["pending_claim"] == blocked
            if "candidates" not in payload:
                assert payload["clarification_refs"] == [other]
                assert {s["ref"] for s in payload["sources"]} == {ref, other}
            citations = [ref, other] if cite_trigger else [ref]
        else:
            citations = [other]
        item = {
            **finding({"ref": ref, "text": "fixture"}),
            "subject_ref": "contact:alex",
            "statement": "Alex Carter likes quiet keyboards."
            if "pending_claim" in payload
            else "Alex Carter works in Paris.",
            "predicate": "preference" if "pending_claim" in payload else "office",
            "evidence": [{"ref": r, "span_index": 0, "quote": None} for r in citations],
        }
        result = {"findings": [item], "deferred_claims": []}
        if "pending_claim" in payload and "candidates" not in payload:
            result["wait_outcome"] = "resolved"
        return result

    monkeypatch.setattr(knowledge_screen, "call_llm_json", lambda *a, **k: {"0": "review"})
    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    assert learning_progress.snapshot(OWNER)["knowledge_waits"]["ambiguous_person"]["total"] == 2
    with database() as conn:
        if watch_only:
            row = conn.execute(
                "SELECT claim_key,claim,checked_at FROM knowledge_waits WHERE claim->>'statement'=%s",
                (blocked["statement"],),
            ).fetchone()
            trace = {"route": "muse", "suggested": "contact:alex"}
            job = {"user_email": OWNER, "source_id": original, "part": 0, "started_at": row["checked_at"],
                   "wait": {**row, "wake": {"contact": "initial_review"}, "review_trace": trace}}
            knowledge_waits.finish(conn.cursor(), job, "waiting", [ref], [])
        other = f"{chat(conn, 'two', 'The keyboard fan is Alex Carter, who works in Paris.')}:0"
        knowledge_waits.signal(
            conn.cursor(),
            OTHER,
            ["contact:alex"],
            [{"source_id": int(other.split(":")[0]), "part": 0}],
        )
        assert not conn.execute("SELECT 1 FROM knowledge_waits WHERE wake IS NOT NULL").fetchone()
    assert jobs.process_once([OWNER])
    jobs.initialize_owner(OWNER)
    assert jobs.process_once([OWNER])
    with database() as conn:
        if not cite_trigger:
            assert conn.execute("SELECT count(*) AS n FROM knowledge_waits").fetchone()["n"] == 2
            assert not any(k["predicate"] == "preference" for k in knowledge.list_items(OWNER))
            check_current_commitment(database, monkeypatch, False)
            return
        assert conn.execute("SELECT claim FROM knowledge_waits").fetchall() == [{"claim": sibling}]
        assert (
            conn.execute(
                "SELECT status FROM knowledge_learning WHERE source_id=%s", (original,)
            ).fetchone()["status"]
            == "deferred"
        )
    fact = next(k for k in knowledge.list_items(OWNER) if k["predicate"] == "preference")
    assert {e["source_id"] for e in fact["evidence"]} == {original, int(other.split(":")[0])}
    check_current_commitment(database, monkeypatch, True)


def test_suggestion_only_subscribes_to_future_independent_evidence(database):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "primary", "The instructor likes quiet keyboards.")
        claim = deferred(f"{original}:0")["deferred_claims"][0]
        cur = conn.cursor()
        job = {"user_email": OWNER, "source_id": original, "part": 0, "started_at": "2026-01-03T11:00:00Z"}
        knowledge_waits.register(cur, job, [claim], [claim["ref"]])
        row = conn.execute("SELECT claim_key,claim FROM knowledge_waits").fetchone()
        job["wait"] = {**row, "wake": {"contact": "initial_review"},
                       "review_trace": {"route": "muse", "suggested": "contact:alex"}}
        knowledge_waits.finish(cur, job, "waiting", [claim["ref"]], [])
        current = conn.execute("SELECT * FROM knowledge_waits").fetchone()
        assert not current["answer_contact"] and not current["wake"] and current["claim"] == claim
        evidence = [{"source_id": chat(conn, "different", "Alex Carter is the instructor.")}]
        knowledge_waits.signal(cur, OTHER, ["contact:alex"], evidence)
        knowledge_waits.signal(cur, OWNER, ["contact:else"], evidence)
        assert not conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"]
        knowledge_waits.signal(cur, OWNER, ["contact:alex"], evidence)
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {
            f"{evidence[0]['source_id']}:0": "contact_evidence"
        }


def test_waiting_again_deduplicates_signal_and_unrelated_distant_chat(database, monkeypatch):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "one", "Alex likes quiet keyboards.", "2026-01-01")
    ref = f"{original}:0"
    claim = deferred(ref)["deferred_claims"][0]
    claim["candidate_refs"] = ["contact:alex"]

    def extract(body, **kwargs):
        if "pending_claim" in json.loads(body):
            return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting"}
        return {"findings": [], "deferred_claims": [claim]}

    monkeypatch.setattr(knowledge_screen, "call_llm_json", lambda *a, **k: {"0": "review"})
    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    with database() as conn:
        update = chat(conn, "one", "Alex Carter works in Paris.", "2026-02-01")
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (update,))
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0
        evidence = [{"source_id": update, "part": 0}]
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], evidence)
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
    assert jobs.process_once([OWNER])
    with database() as conn:
        knowledge_waits.signal(conn.cursor(), OWNER, ["contact:alex"], evidence)
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] is None
    assert not jobs.process_once([OWNER])


def test_neighbor_time_includes_offsets_and_reverse_import(database):
    with database() as conn:
        ids = [
            chat(conn, "time", f"Message {i}", f"2026-10-01T{i:02}:00:00Z")
            for i in [8, 7, 6, 5, 4, 3, 2, 1]
        ]
        anchor = chat(conn, "time", "Time anchor", "2026-10-01T10:30:00+05:00")
    batch = jobs.source_batch({"user_email": OWNER, "source_id": anchor, "part": 0})
    assert [r["source_id"] for r in batch] == [anchor, *ids[3:6], *reversed(ids[:3])]


@pytest.mark.parametrize(
    "change",
    [{"ref": "999:0"}, {"candidate_refs": ["contact:foreign"]}, {"supporting_refs": ["999:0"]}],
)
def test_unbound_waits_rejected(change, monkeypatch):
    claim = {**deferred("1:0")["deferred_claims"][0], **change}
    monkeypatch.setattr(
        intelligence_model,
        "call_llm_json",
        lambda *a, **k: {"findings": [], "deferred_claims": [claim]},
    )
    with pytest.raises(intelligence_model.InvalidModelOutput, match="invalid_evidence"):
        intelligence_model._ask_validated(
            {
                "primary_refs": ["1:0"],
                "sources": [{"ref": "1:0", "text_spans": ["A statement"]}],
                "context": {},
                "knowledge_only": True,
            },
            phase="Extract",
        )


def test_replay_discards_only_explicitly_unsupported_claim(database, monkeypatch):
    monkeypatch.setattr(
        "knowledge_review_focus.locate",
        lambda *args: {"role": "named_person", "expression": "Alex", "span_index": 0,
                       "usage": "plain", "quality": "not_asserted"},
    )
    from knowledge_review_decisions import Proposition

    monkeypatch.setattr(
        "knowledge_review_decisions.assess",
        lambda *args: Proposition("contradicted", "durable"),
    )
    monkeypatch.setattr(
        "knowledge_review_focus.small_check",
        lambda *args: {"assessment": "contradicted", "could_identity_help": False, "span_index": 0},
    )
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "one", "Alex likes quiet keyboards.")
    ref = f"{original}:0"
    claim = deferred(ref)["deferred_claims"][0]

    def extract(body, **kwargs):
        if "pending_claim" in json.loads(body):
            return {
                "findings": [], "deferred_claims": [], "wait_outcome": "unsupported",
                "identity_basis": "no_durable_fact",
            }
        return {"findings": [], "deferred_claims": [claim]}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    assert jobs.process_once([OWNER])
    with database() as conn:
        answer = chat(conn, "one", "That was a hypothetical example.")
        # A nearby turn takes precedence over an earlier weak contact match.
        conn.execute(
            "UPDATE knowledge_waits SET wake=jsonb_build_object(%s::text,'unrelated')",
            (f"{answer}:0",),
        )
    jobs.initialize_owner(OWNER)
    assert jobs.process_once([OWNER])
    with database() as conn:
        assert not conn.execute("SELECT 1 FROM knowledge_waits").fetchall()
        assert (
            conn.execute(
                "SELECT status FROM knowledge_learning WHERE source_id=%s", (original,)
            ).fetchone()["status"]
            == "done"
        )
    assert knowledge.list_items(OWNER) == []


def test_one_contact_screen_seven_waits_only_possible_match_gets_extraction(database, monkeypatch):
    setup_owner(database)
    with database() as conn:
        ids = [chat(conn, f"thread{i}", f"Alex likes hobby {i}.") for i in range(7)]
        for idx, source in enumerate(ids):
            claim = deferred(f"{source}:0")["deferred_claims"][0]
            claim.update(statement=f"Alex likes hobby {idx}.", candidate_refs=["contact:alex"])
            conn.execute(
                "UPDATE knowledge_learning SET status='deferred' WHERE source_id=%s", (source,)
            )
            knowledge_waits.register(
                conn.cursor(), {"user_email": OWNER, "source_id": source, "part": 0}, [claim], []
            )
        update = chat(conn, "different", "Alex Carter is the fan of hobby 3.")
        conn.execute("UPDATE knowledge_learning SET status='done' WHERE source_id=%s", (update,))
        knowledge_waits.signal(
            conn.cursor(), OWNER, ["contact:alex"], [{"source_id": update, "part": 0}]
        )
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 7
    screens = []
    extractions = []

    def screen(body, **kwargs):
        request = json.loads(body)
        screens.append(request)
        assert kwargs["reasoning_effort"] == "none"
        assert kwargs["sensitive_payload"]
        assert list(request["sources"]) == [f"{update}:0"]
        return {
            key: ("review" if q["statement"] == "Alex likes hobby 3." else "unrelated")
            for key, q in request["questions"].items()
        }

    def extract(body, **kwargs):
        extractions.append(json.loads(body)["primary_refs"])
        return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting"}

    monkeypatch.setattr(knowledge_screen, "call_llm_json", screen)
    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    for _ in ids:
        assert jobs.process_once([OWNER])
    assert len(screens) == 1 and len(screens[0]["questions"]) == 7
    assert extractions == [[f"{ids[3]}:0"]]
    with database() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM knowledge_waits WHERE wake IS NULL").fetchone()[
                "n"
            ]
            == 7
        )
        knowledge_waits.signal(
            conn.cursor(), OWNER, ["contact:alex"], [{"source_id": update, "part": 0}]
        )
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0


@pytest.mark.parametrize("bad", [{}, {"0": "unrelated", "1": "review"}, {"0": "unknown"}])
def test_bad_screen_cannot_suppress_review(database, monkeypatch, bad):
    claim = deferred("1:0")["deferred_claims"][0]
    wait = {"claim_key": "test", "claim": claim, "wake": {"2:0": "contact_evidence"}}
    job = {"source_id": 1, "part": 0, "user_email": OWNER, "wait": wait}
    monkeypatch.setattr(knowledge_screen, "call_llm_json", lambda *args, **kw: bad)
    assert not knowledge_screen.assess(job, [{"ref": "2:0", "text": "Evidence."}], database)
    assert wait["wake"] == {"2:0": "contact_evidence"}


def test_knowledge_exhaustion_retry_reduces_reasoning_and_logs_counts(monkeypatch, caplog):
    efforts = []

    def ask(prompt, **kw):
        efforts.append(kw["reasoning_effort"])
        if len(efforts) == 1:
            raise intelligence_model.LLMOutputExhaustedError(
                details={"visible_chars": 12, "reasoning_tokens": 973}
            )
        return {"findings": [], "deferred_claims": []}

    monkeypatch.setattr(intelligence_model, "call_llm_json", ask)
    with caplog.at_level("INFO"):
        intelligence_model._ask_validated(
            {
                "primary_refs": ["1:0"],
                "sources": [{"ref": "1:0", "text_spans": ["Synthetic statement"]}],
                "context": {},
                "knowledge_only": True,
            },
            phase="Extract",
        )
    assert efforts == ["low", "none"]
    assert "visible_chars=12" in caplog.text and "reasoning_tokens=973" in caplog.text


def test_reply_probe_only_signals_new_visible_owner_revisions(database, monkeypatch):
    setup_owner(database)
    monkeypatch.setattr(knowledge_waits.archive, "ENABLED", True)
    with database() as conn:
        conn.execute("""
            CREATE TEMP TABLE graph_node_origins(node_id int, relation text, row_key jsonb);
            CREATE TEMP TABLE graph_structure(object_id int, predicate text, basis_id int);
            INSERT INTO graph_node_origins VALUES (1,'messaging_messages','["root"]'),
              (2,'messaging_messages','["reply"]'),(3,'messaging_messages','["hidden"]');
            INSERT INTO graph_structure VALUES (1,'REPLY_TO',2),(1,'REPLY_TO',3);
            CREATE FUNCTION graph_can_read_nodes(int[]) RETURNS boolean LANGUAGE sql AS
              'SELECT $1 = ARRAY[1,2]';
        """)

        def message(key, fingerprint, owner=OWNER):
            return conn.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                   VALUES ('message',%s,%s,%s,'{"text":"Synthetic evidence"}') RETURNING source_id""",
                (key, owner, fingerprint),
            ).fetchone()["source_id"]

        root = message("root", "first")
        message("reply", "foreign", OTHER)
        message("hidden", "private")
        old = message("reply", "old")
        conn.execute("UPDATE intelligence_sources SET observed_at=now()-interval '2 days' WHERE source_id=%s", (old,))
        conn.execute("""INSERT INTO knowledge_learning(user_email,source_id,part,historical,status)
                     VALUES (%s,%s,0,true,'deferred')""", (OWNER, root))
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,checked_at)
                     VALUES (%s,%s,0,'claim','{}','{}',now()-interval '1 day')""", (OWNER, root))
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 0
        revisions = [message("reply", name) for name in ("answer", "edited")]
        assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {
            f"{key}:0": "reply" for key in revisions
        }


def test_missing_identity_removes_stale_suggestions(database):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "primary", "Alex likes quiet keyboards.")
        ref = f"{original}:0"
        claim = {**deferred(ref)["deferred_claims"][0], "candidate_refs": ["contact:alex"]}
        job = {
            "user_email": OWNER,
            "source_id": original,
            "part": 0,
            "started_at": "2026-01-03T11:00:00Z",
        }
        cur = conn.cursor()
        knowledge_waits.register(cur, job, [claim], [ref])
        wait = conn.execute(
            "SELECT claim_key,claim FROM knowledge_waits WHERE source_id=%s", (original,)
        ).fetchone()
        job["wait"] = {**wait, "wake": {"contact": "identity_review"}, "clear_candidates": True}
        unresolved = {**claim, "reason": "missing_identity", "candidate_refs": []}
        knowledge_waits.finish(cur, job, "waiting", [ref], [unresolved])
        saved = conn.execute(
            "SELECT claim,contacts FROM knowledge_waits WHERE source_id=%s", (original,)
        ).fetchone()
        assert saved["claim"]["reason"] == "missing_identity"
        assert not saved["claim"]["candidate_refs"] and not saved["contacts"]


@pytest.mark.parametrize("agree", [True, False])
def test_automatic_intake_review_runs_once_and_keeps_original_claim(database, monkeypatch, agree):
    import knowledge_review_decisions as decisions

    setup_owner(database)
    monkeypatch.setenv("KNOWLEDGE_INTAKE_REVIEW", "true")
    with database() as conn:
        original = chat(conn, "one", "Can Alex bring a napkin?")
    ref = f"{original}:0"
    claim = {**deferred(ref)["deferred_claims"][0], "statement": "Alex was asked to bring a napkin.",
             "candidate_refs": ["contact:alex"]}
    calls = []

    def extract(body, **kwargs):
        p = json.loads(body)
        calls.append("pending_claim" in p)
        if "pending_claim" in p:
            return {"findings": [], "deferred_claims": [], "wait_outcome": "waiting", "identity_basis": "missing_context"}
        assert p["sources"][0]["metadata"]["original_speaker_ref"] == "self"
        return {"findings": [], "deferred_claims": [claim]}

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    monkeypatch.setattr(decisions, "assess", lambda *a: decisions.Proposition("partial", "routine"))
    monkeypatch.setattr(decisions, "second_opinion", lambda *a: decisions.Proposition("supported", "routine" if agree else "durable"))
    assert jobs.process_once([OWNER])
    with database() as conn:
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {"contact":"initial_review"}
    assert jobs.process_once([OWNER])
    with database() as conn:
        saved = conn.execute("SELECT * FROM knowledge_waits").fetchone()
        assert saved["wake"] is None and saved["claim"] == claim
        assert saved["evidence_only"] == agree and saved["answer_contact"] is None
        assert not conn.execute("SELECT FROM knowledge_review_answers").fetchall()
        assert conn.execute("SELECT status FROM knowledge_learning WHERE source_id=%s", (original,)).fetchone()["status"] == "deferred"
        knowledge_waits.register(conn.cursor(), {"user_email":OWNER,"source_id":original,"part":0}, [claim], [ref])
        assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] is None
    assert calls == ([False] if agree else [False, True])
