"""Synthetic identity cases only. The first call never sees a directory or a graph."""

import json

import pytest

import intelligence_model
import knowledge_review_focus as focus


def source():
    return {
        "ref": "7:0",
        "kind": "message",
        "text_spans": ["Alex says I prefer silent keyboards.", "Please tell Sam."],
        "metadata": {"contact_id": "unseen", "forwarded": False, "outgoing": True},
    }


def claim():
    return {
        "ref": "7:0",
        "statement": "A person prefers silent keyboards.",
        "missing": "Which person?",
        "reason": "ambiguous_person",
        "candidate_refs": ["contact:a", "contact:b"],
        "supporting_refs": [],
    }


def graph():
    return {
        "contacts": [
            {"contact_id": ident, "display_name": label, "subject_ref": "contact:" + ident}
            for ident, label in [
                ("a", "Alex West"),
                ("b", "Alex North"),
                ("s", "Sam Moss"),
                ("p", "Eve Lake"),
            ]
        ],
        "review_candidates": [
            {"contact_ref": "contact:a", "reasons": ["source_name"]},
            {"contact_ref": "contact:b", "reasons": ["source_name", "event_participant"]},
            {"contact_ref": "contact:s", "reasons": ["direct_peer"]},
            {"contact_ref": "contact:p", "reasons": ["nearby_speaker"]},
        ],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"expression": "not in original"},
        {"role": "choose_first"},
        {"span_index": True},
        {"span_index": -1},
        {"span_index": 1},
        {"expression": ""},
        {"span_index": 2},
    ],
)
def test_location_is_grounded_before_contacts_are_offered(monkeypatch, change):
    def locate(body, **kw):
        assert json.loads(body) == {
            "question": {"statement": claim()["statement"], "missing": claim()["missing"]},
            "kind": "message",
            "direction": {"forwarded": False, "outgoing": True},
            "text_spans": source()["text_spans"],
        }
        assert "contact:" not in json.dumps(kw)
        assert kw["sensitive_payload"]
        return {"role": "named_person", "expression": "Alex", "span_index": 0, **change}

    monkeypatch.setattr(focus, "call_llm_json", locate)
    assert focus.locate(source(), claim()) == {}


@pytest.mark.parametrize(
    ("role", "expression", "expected"),
    [
        ("named_person", "Alex", ["contact:a", "contact:b"]),
        ("named_person", "Sam", ["contact:s"]),
        ("addressee", "you", ["contact:s"]),
        ("mentioned_person", "they", ["contact:a", "contact:b"]),
        ("unclear", "", ["contact:a", "contact:b"]),
    ],
)
def test_role_selection_separates_participants(role, expression, expected):
    ctx = graph()
    visible = {p["subject_ref"] for p in ctx["contacts"]}
    refs, matches, other = focus.partition(
        ctx, claim(), visible, {"role": role, "expression": expression}
    )
    assert refs == expected
    assert {m["contact_ref"] for m in matches} == set(expected)
    assert {m["contact_ref"] for m in other} == visible - set(expected)
    assert "contact:p" not in refs


def test_rank_only_visible_candidates_and_keep_ambiguous_names():
    ctx = graph()
    ctx["naming_options"] = [
        {"name": "alex", "contact_ref": "contact:b", "origin": "explicit_alias"}
    ]
    hint = {"role": "named_person", "expression": "Alex"}
    assert focus.partition(ctx, claim(), {"contact:a", "contact:b"}, hint)[0] == [
        "contact:b",
        "contact:a",
    ]
    assert focus.partition(ctx, claim(), {"contact:a"}, hint)[0] == ["contact:a"]


def test_unrelated_links_and_trimmed_participants_do_not_survive():
    ctx = graph()
    ctx["contacts"].pop()
    useful = {"from_ref": "contact:a", "to_ref": "contact:b"}
    ctx["contact_relationships"] = [useful, {"from_ref": "contact:s", "to_ref": "contact:s"}]
    request = {
        "context": ctx,
        "pending_claim": claim(),
        "reference_focus": {"role": "named_person"},
        "participant_context": [{"contact_ref": "contact:p", "reasons": ["nearby_speaker"]}],
    }
    focus.project(request)
    assert ctx["contact_relationships"] == [useful]
    assert request["participant_context"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"contact_ref": "contact:a"},
        {"contact_ref": "contact:invisible"},
        {"ref": "8:0"},
        {"span_index": False},
        {"span_index": -1},
        {"span_index": 2},
        {"connection": " "},
        None,
    ],
)
def test_competition_needs_distinct_people_citations_and_connections(monkeypatch, change):
    request = {
        "knowledge_only": True,
        "primary_refs": ["7:0"],
        "pending_claim": claim(),
        "sources": [source()],
        "context": graph(),
        "participant_context": [{"contact_ref": "contact:s", "reasons": ["direct_peer"]}],
        "reference_focus": {"role": "named_person", "expression": "Alex"},
    }
    one = {
        "contact_ref": "contact:a",
        "connection": "The cited first name fits this contact.",
        "ref": "7:0",
        "span_index": 0,
    }
    two = {
        **one,
        "contact_ref": "contact:b",
        "connection": "This participant shares the cited first name.",
        **(change or {}),
    }

    def extract(body, **kw):
        schema = kw["response_format"]["json_schema"]["schema"]
        assert "competing_matches" in schema["required"]
        assert schema["properties"]["competing_matches"]["maxItems"] == 2
        return {
            "findings": [],
            "wait_outcome": "waiting",
            "identity_basis": "competing_people",
            "competing_matches": [one, two],
            "deferred_claims": [{**claim(), "candidate_refs": ["contact:s"]}],
        }

    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    result = intelligence_model._ask_validated(request, phase="Extract pending fact")
    assert result["wait_outcome"] == "waiting"
    assert result["identity_basis"] == ("unclear_referent" if change else "competing_people")
    assert result["deferred_claims"][0]["candidate_refs"] == (
        [] if change else ["contact:a", "contact:b"]
    )
    assert "competing_matches" not in result


def test_primary_evidence_cannot_be_truncated_to_fit_hint(monkeypatch):
    monkeypatch.setattr(focus, "request_limits", lambda: (1, 2000))
    monkeypatch.setattr(
        focus, "call_llm_json", lambda *a, **k: pytest.fail("Oversize hint request")
    )
    assert focus.locate(source(), claim()) == {}


@pytest.mark.parametrize("routed", [False, True])
def test_hint_is_reused_on_repair(monkeypatch, routed):
    import intelligence
    from intelligence_context import FIELDS
    from tests.test_intelligence import OWNER

    monkeypatch.setenv("KNOWLEDGE_FOCUSED_REVIEW", "true")
    calls = []
    if routed:
        import knowledge_investigation
        import knowledge_review_decisions as decisions
        import knowledge_routing as routing

        monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "muse-glimmer")
        monkeypatch.setenv("DECISION_MODEL", "openchoice")
        for key in ("KNOWLEDGE_INTAKE_REVIEW", "KNOWLEDGE_DECISION_ROUTING"):
            monkeypatch.delenv(key, raising=False)
        assert routing.configuration()["decision_routing"]

        def opinion(client, *args):
            assert client.model == "openchoice"
            calls.append("typed")
            return decisions.Proposition("supported", "durable"), 0.9

        def investigate(*args):
            calls.append("search")
            return knowledge_investigation.Investigation(
                "exchange", routing.Suggestion("openchoice", "contact:b"),
                earlier=[{"source_id": 45, "payload": {"text": "Alex used to work here.", "outgoing": False}}],
            )

        monkeypatch.setattr(decisions,"opinion",opinion)
        monkeypatch.setattr(knowledge_investigation, "investigate", investigate)

    def locate(body, **kw):
        if kw["response_format"]["json_schema"]["name"] == "proposition_review":
            calls.append("value")
            return {"support":"supported", "value":"durable", "span_index":0}
        calls.append("hint")
        return {"role": "named_person", "expression": "Alex", "span_index": 0}

    def extract(body, **kw):
        request = json.loads(body)
        calls.append("review")
        if routed:
            assert request["context"]["earlier_in_same_conversation"] == [
                {"text":"Alex used to work here.", "outgoing": False}
            ]
            assert "openchoice" not in body
            assert {s["ref"] for s in request["sources"]} == {"7:0"}
        assert request["reference_focus"]["expression"] == "Alex"
        assert request["pending_claim"]["candidate_refs"] == ["contact:a", "contact:b"]
        assert {c["contact_ref"] for c in request["participant_context"]} == {
            "contact:s",
        }
        if "validation_feedback" not in request:
            raise intelligence_model.InvalidModelOutput(
                "invalid_evidence", {"reason": "incorrect_span"}
            )
        return {
            "findings": [],
            "wait_outcome": "waiting",
            "identity_basis": "unclear_referent",
            "competing_matches": [],
            "deferred_claims": [{**claim(), "candidate_refs": ["contact:s"]}],
        }

    row = {
        "source_id": 7,
        "part": 0,
        "ref": "7:0",
        "kind": "message",
        "entity_id": "7",
        "text": "Sam, Eve told me that Alex prefers silent keyboards.",
        "payload": {"outgoing": True, "forwarded": False},
        "actionable": False,
        "supporting": False,
        "pending_claim": claim(),
        "skip": False,
    }
    context = {**{key: [] for key in FIELDS}, **graph(), "source_context": [row]}
    monkeypatch.setattr(intelligence, "context_for", lambda *a, **k: context)
    monkeypatch.setattr(focus, "call_llm_json", locate)
    monkeypatch.setattr(intelligence_model, "call_llm_json", extract)
    ctx, items = intelligence_model.analyze(OWNER, [row], knowledge_only=True)
    assert not items
    assert ctx["wait_outcome"] == "waiting"
    assert ctx["deferred_claims"][0]["candidate_refs"] == []
    expected = ["typed", "hint", "search"] if routed else ["hint", "value"]
    assert calls == [*expected, "review", "review"]


def test_normal_review_uses_original_role_priority_by_default(monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_FOCUSED_REVIEW", raising=False)
    assert not focus.enabled()
    ctx = graph()
    ctx["review_contacts"] = [c["contact_ref"] for c in ctx["review_candidates"]]
    refs, matches, other = focus.partition(ctx, claim(), set(ctx["review_contacts"]), None)
    assert refs == ["contact:s", "contact:a", "contact:b", "contact:p"]
    assert matches == ctx["review_candidates"]
    assert not other


@pytest.mark.parametrize(
    ("vote", "expected"),
    [
        ({"assessment": "routine_only", "could_identity_help": False, "span_index": 0}, True),
        ({"assessment": "question_only", "could_identity_help": True, "span_index": 0}, False),
        ({"assessment": "question_only", "could_identity_help": False, "span_index": 0}, False),
        ({"assessment": "partial", "could_identity_help": False, "span_index": 0}, False),
        (
            {"assessment": "insufficient_context", "could_identity_help": False, "span_index": 0},
            False,
        ),
        ({"assessment": "contradicted", "could_identity_help": False, "span_index": 2}, False),
        ({}, False),
    ],
)
def test_negative_review_needs_independent_complete_evidence(monkeypatch, vote, expected):
    def answer(request, *args):
        assert "quality" not in request
        assert "candidate_refs" not in request
        return vote

    monkeypatch.setattr(focus, "small_check", answer)
    payload = {"primary_refs": ["7:0"], "pending_claim": claim(), "sources": [source()]}
    assert focus.unsupported_claim(payload, {"quality": "transient"}) == expected
    assert not focus.unsupported_claim(payload, {"quality": "incomplete"})
    payload["clarification_refs"] = ["8:0"]
    assert not focus.unsupported_claim(payload, {"quality": "transient"})


def test_wrong_speaker_cannot_resolve_named_person():
    result = {
        "wait_outcome": "resolved",
        "identity_basis": "original_speaker",
        "findings": [{"subject_ref": "self"}],
    }
    focus.restrict_decision(
        result,
        {
            "reference_focus": {"role": "named_person", "expression": "Alex"},
            "primary_refs": ["7:0"],
            "sources": [source()],
        },
    )
    assert result["wait_outcome"] == "waiting" and not result["findings"]


def test_unknown_name_does_not_inherit_candidates_for_another_person():
    visible = {"contact:a", "contact:b"}
    assert (
        focus.partition(graph(), claim(), visible, {"role": "named_person", "expression": "Zoe"})[0]
        == []
    )
    item = {
        "identity_basis": "no_matching_person",
        "wait_outcome": "waiting",
        "deferred_claims": [claim()],
    }
    focus.classify_wait(item, {}, False)
    assert item["deferred_claims"][0]["reason"] == "missing_identity"
    assert item["deferred_claims"][0]["candidate_refs"] == []


def test_preserve_other_linked_people_even_when_owner_is_the_focus():
    original = source()
    original["metadata"]["direct_mentions"] = [
        {"token": f"<@{i}>", "subject_ref": ref}
        for i, ref in enumerate(["self", "contact:a", "contact:b"])
    ]
    ctx = graph()
    pinned = focus.exchange_contacts([original], ctx, original["ref"])
    assert pinned == {"contact:a", "contact:b"}
    request = {
        "context": ctx,
        "pending_claim": {**claim(), "candidate_refs": []},
        "reference_focus": {"role": "named_person", "expression": "<@0>"},
        "primary_refs": [original["ref"]],
        "sources": [original],
        "exchange_contacts": sorted(pinned),
    }
    focus.project_evidence(request)
    assert {p["subject_ref"] for p in ctx["contacts"]} == pinned


def test_exchange_preserves_named_neighbors_only_as_context():
    primary = source()
    primary["metadata"]["sender_contact_ref"] = "contact:s"
    support = {**source(), "ref": "6:0", "text_spans": ["Eve spoke to Alex."]}
    ctx = graph()
    ctx["contact_relationships"] = [
        {"from_contact_id": "s", "to_contact_id": "a"},
        {"from_contact_id": "b", "to_contact_id": "s"},
    ]
    assert not focus.exchange_contacts([primary, support], ctx, primary["ref"])
    primary["metadata"]["reply_to_ref"] = support["ref"]
    assert focus.exchange_contacts([primary, support], ctx, primary["ref"]) == {
        "contact:a",
        "contact:b",
    }
    support["text_spans"] = ["Eve spoke to someone."]
    assert not focus.exchange_contacts([primary, support], ctx, primary["ref"])


@pytest.mark.parametrize(
    ("refs", "accepted"),
    [
        (["7:0", "6:0"], True),
        (["6:0"], False),
        (["7:0", "5:0"], False),
        (["7:0"], False),
    ],
)
def test_two_passes_must_share_clarification(refs, accepted):
    proposed = {"evidence": [{"ref": "7:0"}, {"ref": "6:0"}]}
    assert (
        focus.shared_support(proposed, {"evidence": [{"ref": r} for r in refs]}, "7:0") == accepted
    )


def test_disagreement_over_durability_preserves_the_question():
    result = {"wait_outcome": "unsupported", "identity_basis": "no_durable_fact"}
    focus.classify_wait(result, {}, False)
    assert result == {"wait_outcome": "waiting", "identity_basis": "missing_context"}


@pytest.mark.parametrize(
    "basis,person,accepted",
    [
        ("direct_mention", "contact:a", True),
        ("direct_mention", "contact:b", False),
        ("original_speaker", "self", False),
        ("explicit_name", "contact:a", False),
    ],
)
def test_linked_addressee_requires_the_exact_token(basis, person, accepted):
    primary = source()
    primary["metadata"]["direct_mentions"] = [
        {"token": "<@A>", "subject_ref": "contact:a"},
        {"token": "<@B>", "subject_ref": "contact:b"},
    ]
    item = {
        "findings": [{"subject_ref": person}],
        "wait_outcome": "resolved",
        "identity_basis": basis,
    }
    focus.restrict_decision(
        item,
        {
            "reference_focus": {"role": "addressee", "expression": "<@A>"},
            "sources": [primary],
            "primary_refs": [primary["ref"]],
        },
    )
    assert bool(item["findings"]) == accepted


@pytest.mark.parametrize(
    "support", ["routine", "not_asserted", "different_person", "incomplete", None]
)
def test_name_rule_cannot_establish_a_fact(support):
    result = {
        "name_usage": "ordinary_name",
        "fact_support": support,
        "findings": [{"subject_ref": "contact:a"}],
    }
    focus.fact_decision(result)
    assert result["wait_outcome"] == "waiting"
    assert not result["findings"]


def test_new_identity_evidence_must_match_the_disputed_reference():
    ctx = graph()
    ctx["review_mentions"] = [{"token": "<@A>", "subject_ref": "contact:a"}]
    hint = {"role": "addressee", "expression": "<@A>"}
    refs, _, other = focus.partition(
        ctx, claim(), {c["subject_ref"] for c in ctx["contacts"]}, hint
    )
    assert refs == ["contact:a"]
    assert any(p["contact_ref"] == "contact:s" for p in other)


@pytest.mark.parametrize(
    "classification",
    [
        *focus.SUPPORTED_FACTS,
        "routine",
        "incomplete",
        "not_asserted",
        "different_person",
        "supported",
    ],
)
def test_linked_reference_needing_context_requires_specific_support(monkeypatch, classification):
    original = source()
    original["text_spans"] = ["<@A> could you check?"]
    original["metadata"]["direct_mentions"] = [{"token": "<@A>", "subject_ref": "contact:a"}]
    payload = {
        "knowledge_only": True,
        "context": graph(),
        "sources": [original],
        "primary_refs": ["7:0"],
        "pending_claim": claim(),
        "reference_focus": {"role": "addressee", "expression": "<@A>"},
        "check_durability": True,
        "analysis_time": "omit",
    }

    def verify(body, **kwargs):
        data = json.loads(body)
        assert "analysis_time" not in data and "check_durability" not in data
        schema = kwargs["response_format"]["json_schema"]["schema"]["properties"]
        allowed = schema["fact_support"]["enum"]
        assert set(focus.SUPPORTED_FACTS) <= set(allowed) and "supported" not in allowed
        return {"fact_support": classification, "findings": []}

    monkeypatch.setattr(intelligence_model, "call_llm_json", verify)
    assert (
        intelligence_model._ask_validated(payload, phase="Extract pending fact")["wait_outcome"]
        == "waiting"
    )
    result = {"fact_support": classification, "findings": [{"subject_ref": "contact:a"}]}
    focus.fact_decision(result, "direct_mention", check_durability=True)
    assert bool(result["findings"]) == (classification in focus.SUPPORTED_FACTS)


@pytest.mark.parametrize(
    ("assessment", "index", "helpful", "retire"),
    [
        ("routine_only", 0, False, True),
        ("routine_only", 1, False, False),
        ("routine_only", 0, True, False),
        ("contradicted", 0, False, False),
        ("partial", 0, False, False),
    ],
)
def test_routine_mention_requires_matching_independent_vote(
    monkeypatch, assessment, index, helpful, retire
):
    primary = source()
    primary["text_spans"][0] = "<@A> could you check?"
    primary["metadata"]["direct_mentions"] = [{"token": "<@A>", "subject_ref": "contact:a"}]
    hint = {"role": "addressee", "expression": "<@A>", "quality": "incomplete", "span_index": 0}
    payload = {
        "primary_refs": ["7:0"],
        "sources": [primary],
        "pending_claim": claim(),
        "reference_focus": hint,
    }

    def assess(body, *args):
        assert set(body) == {"proposition", "primary", "context"}
        return {"assessment": assessment, "could_identity_help": helpful, "span_index": index}

    monkeypatch.setattr(focus, "small_check", assess)
    assert focus.unsupported_claim(payload, hint, routine_mention=True) == retire
    assert not focus.unsupported_claim(
        payload, {**hint, "quality": "durable"}, routine_mention=True
    )
    primary["metadata"]["direct_mentions"] = []
    assert not focus.unsupported_claim(payload, hint, routine_mention=True)
