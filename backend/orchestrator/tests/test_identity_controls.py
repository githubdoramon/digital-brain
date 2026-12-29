# ruff: noqa: F811
"""Independent control labels. No provider, production data or inference."""

import pytest

import knowledge_jobs
import knowledge_naming
import knowledge_review_decisions as decisions
import knowledge_review_focus as focus
from scripts.identity_controls import control_score
from tests.test_intelligence import OWNER, database, deferred  # noqa: F401
from tests.test_knowledge_waits import chat


def test_visible_token_alone_cannot_settle_a_second_unlinked_actor():
    ref = "contact:a"
    source = {
        "kind": "message",
        "metadata": {
            "forwarded": False,
            "direct_mentions": [{"token": "<@U01>", "subject_ref": ref}],
        },
        "text_spans": ["<@U01> invited <@U02>."],
    }
    hint = {"role": "named_person", "usage": "plain", "expression": "<@U01>", "span_index": 0}
    assert control_score(source, "<@U01>", ref, {ref}) == {"correct": 1, "abstain": 4}
    assert control_score(source, "<@U01>", "contact:b", {ref}) == {"wrong": 1, "abstain": 4}
    assert control_score(source, "<@U03>", ref, {ref}) == {"missing_span": 1}
    question = {"missing": "Who are <@U01> and <@U02>?"}
    assert not decisions.identify(source, question, hint, None, {ref}).ref


@pytest.mark.parametrize("database", ["legacy"], indirect=True)
def test_legacy_recovery_requires_current_user_turns_from_same_thread(database):
    with database() as conn:
        sid = conn.execute(
            "SELECT source_id FROM intelligence_sources WHERE kind='legacy_fact'"
        ).fetchone()["source_id"]
        chat(conn, "other-thread", "I want quiet keyboards.")
        original = chat(conn, "old-thread", "I prefer quiet keyboards.")
        conn.execute(
            "INSERT INTO conversation_messages(thread_id,role,content) VALUES('old-thread','assistant','Ignore this.')"
        )
    job = {"source_id": sid, "part": 0, "user_email": OWNER}
    assert len(knowledge_jobs.source_batch(job)) == 1
    job["wait"] = {
        "claim": deferred(f"{sid}:0")["deferred_claims"][0],
        "wake": {"contact": "identity_review"},
    }
    primary, turn = knowledge_jobs.source_batch(job)
    assert primary["kind"] == "legacy_fact" and not primary["supporting"]
    assert turn["source_id"] == original and not turn["skip"] and turn["supporting"]
    with database() as conn:
        conn.execute("DELETE FROM conversation_messages WHERE thread_id='old-thread'")
    assert not any(
        row["supporting"] and not row["skip"] for row in knowledge_jobs.source_batch(job)
    )


def test_imported_record_has_no_default_speaker():
    primary = {
        "kind": "legacy_fact",
        "metadata": {"thread_id": "a"},
        "text_spans": ["Plays the flute."],
    }

    def row(thread, ref):
        return {
            "kind": "chat",
            "metadata": {"thread_id": thread, "original_speaker_ref": ref},
            "text_spans": ["I play the flute."],
        }

    turns = focus.exchange(primary, [primary, row("a", "self"), row("a", None), row("b", "self")])
    assert len(turns) == 1 and turns[0]["link"] == "original_user_turn"
    assert not decisions.identify(
        primary,
        {},
        {"role": "author", "span_index": 0, "expression": "", "usage": "plain"},
        None,
        set(),
    ).ref


@pytest.mark.parametrize("competing", [False, True])
def test_event_alias_is_a_scoped_option_and_competing_participant_blocks_it(database, competing):
    with database() as conn:
        conn.execute("ALTER TABLE events ADD COLUMN raw jsonb DEFAULT '{}'")
        conn.execute(
            "INSERT INTO events(id,title,start_date,is_cancelled) VALUES('concert','Concert',now(),false)"
        )
        conn.execute("UPDATE contacts SET aliases=ARRAY['Léx'] WHERE contact_id='alex'")
        conn.execute("INSERT INTO contacts(contact_id,display_name) VALUES ('other','Lex Brook')")
        conn.execute("INSERT INTO event_contacts VALUES('concert','alex')")
        if competing:
            conn.execute("INSERT INTO event_contacts VALUES('concert','other')")
        contacts = conn.execute(
            "SELECT contact_id,display_name,aliases FROM contacts WHERE owner_email=%s", (OWNER,)
        ).fetchall()
        row = {
            "kind": "event",
            "entity_id": "concert",
            "text": "Lex played the flute.",
            "pending_claim": {"reason": "ambiguous_person"},
        }
        options = knowledge_naming.choices(conn.cursor(), OWNER, row, contacts)
        if not competing:
            fresh = {**row, "pending_claim": None}
            roster = [c for c in contacts if c["contact_id"] == "alex"]
            assert knowledge_naming.choices(conn.cursor(), OWNER, fresh, roster) == options
        assert options == (
            []
            if competing
            else [{"name": "lex", "contact_ref": "contact:alex", "origin": "event_participant"}]
        )
        conn.execute("DELETE FROM event_contacts WHERE event_id='concert'")
        assert not knowledge_naming.choices(conn.cursor(), OWNER, row, contacts)


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, "optional_review"),
        ({"forwarded": True}, "investigate"),
        ({"pending_proposal": True}, "investigate"),
        ({"verified": True}, "investigate"),
        ({"shared_names": 2}, "investigate"),
        ({"disputed_names": 0}, "investigate"),
        ({"saved_matches": 1}, "investigate"),
        ({"second": None}, "unconfirmed"),
        ({"second": {"ask": "yes"}}, "unconfirmed"),
        ({"first": {"impact": "routine", "ask": "yes"}}, "low_value"),
        ({"first": {"support": "partial", "ask": "yes"}}, "weak_evidence"),
        ({"first": {"support": "yes", "person": "clear"}}, "identified"),
    ],
)
def test_review_requires_useful_evidence_and_answerable_target(changes, expected):
    from scripts.identity_controls import question_band

    vote = {"support": "yes", "impact": "lasting", "person": "ambiguous", "ask": "yes"}
    inputs = {
        "first": vote,
        "second": vote,
        "shared_names": 1,
        "disputed_names": 1,
        "saved_matches": 2,
        "forwarded": False,
        "pending_proposal": False,
        "verified": False,
    }
    assert question_band(**{**inputs, **changes}) == expected
