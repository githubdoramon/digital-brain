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


@pytest.mark.parametrize("cite_trigger", [True, False])
def test_cross_thread_claim_resolution_preserves_sibling_and_requires_real_citations(
    database, monkeypatch, cite_trigger
):
    setup_owner(database)
    with database() as conn:
        original = chat(conn, "one", "Alex likes quiet keyboards. Sam has a dog.")
    ref = f"{original}:0"
    blocked = deferred(ref)["deferred_claims"][0]
    blocked["candidate_refs"] = ["contact:alex"]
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
