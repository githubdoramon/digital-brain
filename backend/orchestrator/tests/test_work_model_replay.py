"""Opt-in state-based replay through the configured smart model and a disposable database."""

import os
from datetime import datetime, timedelta, timezone

import pytest

import intelligence
import intelligence_model
from tests.test_intelligence import FUTURE, OWNER, database, ingest, run, setup_owner  # noqa: F401

DAY = datetime(2026, 2, 3, 10, tzinfo=timezone.utc)

# Each step is ingested only after the previous checkpoint has been scored.
CASES = {
    "already_delivered": [
        ([(False, "Could you send the updated rehearsal list?"),
          (True, "I sent you the updated rehearsal list this morning.")], []),
    ],
    "delegation_acknowledged": [
        ([(True, "Can you check the stage lights?"), (False, "I'll check them tonight.")], []),
    ],
    "owner_still_owes_delivery": [
        ([(True, "I'll send you the final drawings."),
          (True, "The draft is almost ready. I haven't sent the drawings yet.")], ["task"]),
    ],
    "owner_followup": [
        ([(False, "I'll check the stage lights."),
          (True, "I'll call the studio tomorrow to confirm the inspection date.")], ["task"]),
    ],
    "delegated": [([(True, "Pede à tua equipa para imprimir os cartazes da oficina.")], [])],
    "owner": [
        ([(True, "I will send the final rehearsal schedule to the conductor tomorrow.")], ["task"])
    ],
    "attendance": [
        (
            [
                (False, "Queres vir à mostra de cerâmica no sábado às duas da tarde?"),
                (True, "Sim, vou contigo à mostra no sábado às duas."),
            ],
            ["event"],
        )
    ],
    "resolved": [
        ([(False, "Please send the costume measurements to the tailor tomorrow.")], ["task"]),
        ([(True, "I sent the costume measurements to the tailor.")], []),
    ],
    "dependency": [
        (
            [
                (False, "I will deliver the kiln diagrams on Friday."),
                (True, "Please do. I need your diagrams before I can finish my inspection."),
            ],
            ["task"],
        )
    ],
}


pytestmark = pytest.mark.skipif(
    not os.getenv("WORK_REPLAY_MODEL"), reason="opt-in live smart-model replay"
)


@pytest.fixture(autouse=True)
def configured_replay(monkeypatch):
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", os.environ["WORK_REPLAY_MODEL"])
    monkeypatch.setenv("LLM_BASE_URL", os.environ["WORK_REPLAY_BASE_URL"])
    monkeypatch.setenv("LLM_DIAGNOSTICS_ENABLED", "false")
    monkeypatch.setattr(intelligence, "utcnow", lambda: DAY + timedelta(hours=2))
    if os.getenv("WORK_REPLAY_TRACE") == "1":
        ask = intelligence_model._ask

        def trace_findings(payload, *, phase):
            if feedback := payload.get("validation_feedback"):
                print("replay repair", feedback, flush=True)
            result = ask(payload, phase=phase)
            print(
                "replay phase",
                phase.split()[0],
                [
                    (
                        f["kind"],
                        f["statement"],
                        f.get("subject_ref"),
                        f.get("assignee_kind"),
                        f.get("assignee_ref"),
                    )
                    for f in result["findings"]
                ],
                flush=True,
            )
            return result

        monkeypatch.setattr(intelligence_model, "_ask", trace_findings)
        if hasattr(intelligence_model, "intelligence_work"):
            work = intelligence_model.intelligence_work
            decide = work.call_llm_json

            def trace_decision(*args, **kwargs):
                result = decide(*args, **kwargs)
                print("replay decision", result, flush=True)
                return result

            monkeypatch.setattr(work, "call_llm_json", trace_decision)


@pytest.mark.parametrize("case", list(CASES))
def test_timeline(case, database):  # noqa: F811
    setup_owner(database)
    turn = 0
    misses = []
    for messages, expected in CASES[case]:
        for outgoing, body in messages:
            turn += 1
            ingest(
                database,
                ident=str(turn),
                body=body,
                outgoing=outgoing,
                sent=(DAY + timedelta(minutes=turn)).isoformat(),
            )
        batch = intelligence.next_batch(OWNER, FUTURE)
        try:
            ctx, fs = intelligence_model.analyze(OWNER, batch)
        except intelligence_model.InvalidModelOutput as exc:
            if os.getenv("WORK_REPLAY_TRACE") == "1":
                print("replay rejected", exc.code, exc.details, flush=True)
            raise
        intelligence.apply_batch(OWNER, run(database), batch, ctx, fs)
        proposals = [
            p for p in intelligence.list_proposals(OWNER) if p["kind"] in {"task", "event"}
        ]
        kinds = sorted(p["kind"] for p in proposals)
        actors = [p["payload"]["assignee_kind"] for p in proposals if p["kind"] == "task"]
        print(
            "work_replay",
            case,
            turn,
            "expected",
            expected,
            "actual",
            kinds,
            "actors",
            actors,
            flush=True,
        )
        if kinds != expected or (actors and case != "dependency" and actors != ["user"]):
            misses.append(turn)
        if case == "attendance" and any(
            (p["payload"].get("event_date"), p["payload"].get("event_time"))
            != ("2026-02-07", "14:00")
            for p in proposals
            if p["kind"] == "event"
        ):
            misses.append(turn)
        if case == "dependency" and not any(a in {"contact", "identity"} for a in actors):
            misses.append(turn)
    assert not misses, f"Failed checkpoints: {misses}"


def test_linked_document_closure(database):  # noqa: F811
    """A later independent record is the only evidence that resolves the original request."""
    import intelligence_pending
    from tests.test_work_lifecycle import candidate, legacy

    setup_owner(database)
    ingest(
        database,
        ident="sign",
        outgoing=True,
        body="I'll sign the studio agreement.",
        sent=DAY.isoformat(),
    )
    request = intelligence.next_batch(OWNER, FUTURE)
    legacy(database, candidate(request, intelligence.context_for(OWNER, request)))
    assert len(intelligence.list_proposals(OWNER)) == 1
    with database() as conn:
        conn.execute(
            """INSERT INTO intelligence_projects(project_id,user_email,title,description,evidence)
            VALUES('studio',%s,'Studio refurbishment','','[]')""",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO documents(document_id,title,content,document_date) VALUES('instrument','Executed studio agreement','Final execution record. The studio agreement has been signed by both parties.',%s)",
            (DAY + timedelta(hours=1),),
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,document_id) VALUES('studio','instrument')"
        )
        conn.execute(
            "INSERT INTO project_record_links(project_id,conversation_id) VALUES('studio',%s)",
            (request[0]["payload"]["conversation_id"],),
        )
    assert intelligence_pending.review_next(run(database))
    with database() as conn:
        row = conn.execute(
            "SELECT status,resolution_evidence FROM intelligence_proposals WHERE proposal_id='intel_old'"
        ).fetchone()
        print("work_replay linked_document expected expired actual", row["status"], flush=True)
        assert row["status"] == "expired"
        assert row["resolution_evidence"][0]["entity_id"] == "instrument"


@pytest.mark.parametrize("accepted", [False, True], ids=["suggested", "accepted"])
@pytest.mark.parametrize(
    "outgoing,reply,done",
    [
        (True, "I sent the costume measurements to the tailor.", True),
        (False, "I sent the costume measurements to the tailor.", False),
        (True, "I sent half the measurements. The rest are pending.", False),
        (True, "I'll send the costume measurements to the tailor tomorrow.", False),
        (
            True,
            "Is ‘I sent the costume measurements to the tailor’ a good example? I haven't sent them.",
            False,
        ),
    ],
    ids=["delivery", "requester", "partial", "plan", "quotation"],
)
def test_live_followup(database, accepted, outgoing, reply, done):  # noqa: F811
    """Isolate follow-up decisions from variation in initial extraction."""
    import intelligence_pending
    from tests.test_intelligence import reviewed_task
    from tests.test_work_followup import ready
    from tests.test_work_lifecycle import candidate

    setup_owner(database)
    ingest(
        database,
        ident="request",
        outgoing=False,
        sent=DAY.isoformat(),
        body="Please send the costume measurements to the tailor tomorrow.",
    )
    batch = intelligence.next_batch(OWNER, FUTURE)
    context = intelligence.context_for(OWNER, batch)
    finding = reviewed_task(candidate(batch, context))
    finding["statement"] = "Send the costume measurements to the tailor"
    intelligence.apply_batch(OWNER, run(database), batch, context, [finding])
    with database() as conn:
        conn.execute("UPDATE intelligence_runs SET lease_until=NULL")
    [proposal] = intelligence.list_proposals(OWNER)
    if accepted:
        assert intelligence.resolve_proposal(OWNER, proposal["proposal_id"], accept=True)[
            "accepted"
        ]
        with database() as conn:
            conn.execute("UPDATE todos SET created_at=%s", (DAY + timedelta(minutes=1),))
    ingest(
        database,
        ident="reply",
        outgoing=outgoing,
        body=reply,
        sent=(DAY + timedelta(minutes=2)).isoformat(),
    )
    assert intelligence_pending.review_next(ready(database), targeted=True)
    with database() as conn:
        if accepted:
            row = conn.execute("SELECT status FROM todos").fetchone()
            assert row["status"] == ("completed" if done else "pending")
        else:
            row = conn.execute("SELECT status FROM intelligence_proposals").fetchone()
            assert row["status"] == ("expired" if done else "pending")
