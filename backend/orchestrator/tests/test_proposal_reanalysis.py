# ruff: noqa: F811
"""Reconcile synthetic proposals through the worker's PostgreSQL transactions."""

from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

import contact_learning
import intelligence as store
import intelligence_reanalysis as reanalysis
from tests.test_intelligence import OTHER, OWNER, database, run, setup_owner  # noqa: F401


@pytest.fixture
def case(database, monkeypatch):
    setup_owner(database)
    migration = Path(__file__).resolve().parents[1] / "db_migrations/0141_proposal_reanalysis.sql"
    with database() as conn:
        conn.execute(migration.read_text().replace("brain.", ""))
        conn.execute("""
            CREATE TABLE graph_node_origins(relation text, row_key jsonb, node_id bigint);
            CREATE TABLE graph_nodes(node_id bigint, erased_at timestamptz, retired_at timestamptz,
                current_eligible boolean NOT NULL DEFAULT true);
            CREATE TABLE graph_proposal_decisions(proposal_node bigint, decision_node bigint, role text,
                replaced_at timestamptz);
            CREATE TABLE graph_record_citations(record_id bigint, source_id bigint);
            CREATE FUNCTION graph_can_read_nodes(bigint[]) RETURNS boolean LANGUAGE sql
            AS $$ SELECT NOT (101=ANY($1)) $$;
            INSERT INTO graph_node_origins VALUES
                ('intelligence_proposals','["old"]',100),
                ('intelligence_sources','["11"]',101),
                ('intelligence_sources','["12"]',102);
            INSERT INTO graph_nodes VALUES (100,NULL,NULL),(101,NULL,NULL),(102,NULL,NULL);
            UPDATE graph_nodes SET current_eligible=false WHERE node_id=101;
            INSERT INTO graph_proposal_decisions VALUES (100,103,'evidence',NULL);
            INSERT INTO graph_record_citations VALUES (103,101);
        """)
        conn.execute("""
            INSERT INTO intelligence_sources(source_id,kind,entity_id,owner_email,fingerprint,payload)
            VALUES (11,'event','fixture',%s,'first','{"text":"Invitation"}'),
                   (12,'event','fixture',%s,'second','{"text":"Updated recap"}'),
                   (13,'event','fixture',%s,'unrelated','{"text":"Private to another account"}')
        """, (OWNER, OWNER, OTHER))
        conn.execute("""
            INSERT INTO intelligence_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
            VALUES ('old',%s,'contact_change','same','{"statement":"Add a contact"}',
                    '[{"source_id":11}]','Original evidence')
        """, (OWNER,))
    active = run(database)
    # This fixture models graph visibility with an explicit denied revision.
    # The native source freshness checks are exercised separately in test_intelligence.
    monkeypatch.setattr(store, "_current", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(reanalysis.llm_admission, "background_ready", lambda **_: None)
    return database, active


@pytest.mark.parametrize("outcome", ["same", "changed", "unsupported"])
def test_stale_contact_reconciles_using_current_evidence(case, monkeypatch, outcome):
    database, active = case
    captured = []

    def analyze(owner, batch):
        assert owner == OWNER
        [row] = batch
        assert row["actionable"]
        captured.append(row["text"])
        return {}, [] if outcome == "unsupported" else [{
            "kind": "contact_change", "statement": "Review updated contact",
            "contact_changes": {"people": [], "relationships": []},
            "evidence": [{"source_id": row["source_id"], "quote": row["text"]}],
        }]

    monkeypatch.setattr(reanalysis.intelligence_model, "analyze", analyze)
    monkeypatch.setattr(reanalysis, "call_llm_json", lambda *_args, **_kwargs: {"candidate": 0})
    monkeypatch.setattr(contact_learning, "_dedupe", lambda _: "updated" if outcome == "changed" else "same")
    monkeypatch.setattr(contact_learning, "_plan", lambda *_: {"review_reasons": [], "has_changes": True})
    monkeypatch.setattr(contact_learning, "_apply", lambda *_: pytest.fail("replacement must require review"))
    assert reanalysis.review_next(active)
    assert not reanalysis.review_next(active)
    assert captured == ["Updated recap"]
    with database() as conn:
        items = conn.execute("SELECT * FROM intelligence_proposals ORDER BY created_at").fetchall()
        old = items[0]
        assert old["status"] == "expired" and old["evidence"] == [{"source_id": 11}]
        assert len(items) == (1 if outcome == "unsupported" else 2)
        if outcome != "unsupported":
            assert items[1]["status"] == "pending"
            assert items[1]["dedupe_key"] == ("same" if outcome == "same" else "updated")
            assert items[1]["evidence"][0]["source_id"] == 12


def test_failed_analysis_retries_without_expiring_original(case, monkeypatch):
    database, active = case

    def fail(*_args):
        raise TimeoutError

    monkeypatch.setattr(reanalysis, "_analyze", fail)
    assert reanalysis.review_next(active)
    assert not reanalysis.review_next(active)
    with database() as conn:
        record = conn.execute(
            "SELECT status,reanalysis_attempts,reanalysis_after>now() AS delayed FROM intelligence_proposals"
        ).fetchone()
        assert record == {"status": "pending", "reanalysis_attempts": 1, "delayed": True}
        conn.execute("UPDATE intelligence_proposals SET reanalysis_after=now()")
    monkeypatch.setattr(reanalysis, "_analyze", lambda *_: (None, {}))
    assert reanalysis.review_next(active)
    with database() as conn:
        assert conn.execute("SELECT status FROM intelligence_proposals").fetchone()["status"] == "expired"


def test_reanalysis_preserves_an_existing_dismissal(case, monkeypatch):
    database, active = case
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_proposals
               (proposal_id,user_email,kind,dedupe_key,status,payload,evidence,reason)
               VALUES ('dismissed',%s,'contact_change','updated','dismissed','{}','[]','Handled')""",
            (OWNER,),
        )
    finding = {"kind": "contact_change", "evidence": [{"source_id": 12}]}
    monkeypatch.setattr(reanalysis, "_analyze", lambda _, __, heads: (finding, heads))
    monkeypatch.setattr(contact_learning, "_dedupe", lambda _: "updated")
    monkeypatch.setattr(contact_learning, "_plan", lambda *_: pytest.fail("must honor dismissal"))
    assert reanalysis.review_next(active)
    with database() as conn:
        assert conn.execute(
            "SELECT status FROM intelligence_proposals ORDER BY proposal_id"
        ).fetchall() == [{"status": "dismissed"}, {"status": "expired"}]


def test_retry_can_wake_completed_run(case):
    database, active = case
    with database() as conn:
        conn.execute("UPDATE intelligence_proposals SET reanalysis_after=now()+interval '1 minute'")
        query = f"""SELECT EXISTS({reanalysis.DUE_RETRY}) AS due FROM intelligence_runs r
            WHERE r.run_id=%s"""
        assert not conn.execute(query, (active["run_id"],)).fetchone()["due"]
        conn.execute("UPDATE intelligence_proposals SET reanalysis_after=now()")
        assert conn.execute(query, (active["run_id"],)).fetchone()["due"]


def test_reanalysis_does_not_commit_after_evidence_changes(case, monkeypatch):
    database, active = case

    def change(*_args):
        with database() as conn:
            conn.execute("""
                INSERT INTO graph_node_origins VALUES ('intelligence_sources','["14"]',104);
                INSERT INTO graph_nodes VALUES (104,NULL,NULL)
            """)
            conn.execute("""
                INSERT INTO intelligence_sources(source_id,kind,entity_id,owner_email,fingerprint,payload)
                VALUES (14,'event','fixture',%s,'third',%s)
            """, (OWNER, Jsonb({"text": "Newer recap"})))
        return None, {}

    monkeypatch.setattr(reanalysis, "_analyze", change)
    assert reanalysis.review_next(active)
    with database() as conn:
        assert conn.execute("SELECT status FROM intelligence_proposals").fetchone()["status"] == "pending"


def test_erased_evidence_is_not_sent_for_reanalysis(case, monkeypatch):
    database, active = case
    with database() as conn:
        conn.execute("UPDATE graph_nodes SET erased_at=now() WHERE node_id=101")
    monkeypatch.setattr(reanalysis, "_analyze", lambda *_: pytest.fail("must not use erased evidence"))
    assert reanalysis.review_next(active)
    with database() as conn:
        assert conn.execute("SELECT status FROM intelligence_proposals").fetchone()["status"] == "expired"
