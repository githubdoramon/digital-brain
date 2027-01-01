"""The typed model can allocate effort. Only the normal review can write."""

from types import SimpleNamespace

import pytest

import knowledge_investigation as investigation
import knowledge_review_decisions as decisions
import knowledge_review_focus as focus
import knowledge_review_people as people
import knowledge_routing as routing
from decision_adapter import InvalidDecision, _parse_openchoice
from scripts.identity_benchmark import CASES, inputs


def test_separate_yes_scores_and_selected_choice_probability():
    questions = {
        "A": {"type": "noul", "instructions": "first"},
        "B": {"type": "noul", "instructions": "second"},
        "C": {"type": "choice", "criteria": {"x": "one", "y": "two"}},
    }
    answers = {
        "A": {"type": "noul", "noul": 0.03},
        "B": {"type": "noul", "noul": 0.99},
        "C": {"type": "choice", "choice": "y", "probabilities": {"x": 0.2, "y": 0.8}},
    }
    result = _parse_openchoice({"answers": answers}, questions, "C")
    assert result.answers == {"A": False, "B": True, "C": "y"}
    assert result.scores == {"A": 0.03, "B": 0.99, "C": 0.8}
    assert result.confidence == 0.8
    for invalid in (None, float("nan"), True, -1, 1.01):
        answers["A"]["noul"] = invalid
        with pytest.raises(InvalidDecision):
            _parse_openchoice({"answers": answers}, questions, None)


@pytest.mark.parametrize(
    "support,value,score,fast",
    [
        ("supported", "durable", 0.80, True),
        ("supported", "durable", 0.799, False),
        ("supported", "routine", 1, False),
        ("partial", "durable", 1, False),
        ("insufficient_context", "uncertain", 1, False),
        ("supported", "durable", None, False),
    ],
)
def test_only_confident_positive_can_skip_preliminary_review(
    monkeypatch, caplog, support, value, score, fast
):
    caplog.set_level("INFO", logger=routing.__name__)
    source, claim, _ = inputs(CASES[0])
    calls = []

    def vote(*args):
        return SimpleNamespace(
            answers={"support": support, "value": value},
            scores={"support": 1, **({"value": score} if score else {})},
        )

    monkeypatch.setattr(decisions, "typed", vote)

    def ask(*args):
        calls.append(args)
        return decisions.Proposition("supported", "durable")

    monkeypatch.setattr(decisions, "assess", ask)
    result = routing.assess(object(), source, claim, [source])
    assert (result.route == "openchoice") == fast
    assert len(calls) == int(not fast)
    assert result.proposition.quality == "durable"
    assert not decisions.agreed_gap(result.proposition, result.independent)
    if not score:
        expected = "unscored_or_zero"
    elif support != "supported" or value != "durable":
        expected = "needs_confirmation"
    else:
        expected = "pass" if fast else "low_score"
    assert f"proposition_gate reason={expected} " in caplog.text


def test_identity_diagnostics_only_contain_score_bands(monkeypatch, caplog):
    caplog.set_level("INFO", logger=routing.__name__)
    scores = iter([{"A": 0.9573, "B": 0.10}, {"B": 0.9573, "A": 0.10}])
    monkeypatch.setattr(
        decisions, "typed", lambda *args: SimpleNamespace(scores=next(scores))
    )
    profiles = {"contact:a": {"name": "Alex Gray"}, "contact:b": {"name": "Alex Lee"}}
    result = routing.compare(object(), {"source": ["Synthetic statement"]}, profiles)
    assert result.route == "openchoice"
    assert routing.calibration({"route": result.route, "suggested": result.ref,
                                "ballot": result.ballot}, "contact:a") == {
        "route": "openchoice", "matched": True, "leader_matched": True,
        "stable": True, "top": "ge95", "rival": "le10",
        "top_bin": 95, "gap_bin": 85,
    }
    assert caplog.text.count("identity_ballot choices=2 top=ge95 rival=le10") == 2
    assert "identity_reorder agreed=True" in caplog.text
    for private in ("contact:", "Alex", "Synthetic statement", "0.9573"):
        assert private not in caplog.text


@pytest.mark.parametrize("top,rival,expected", [(0.8, 0.75, 5), (0.75, 0.75, 0), (1, 0, 100), (0.49, 0.2, 25)])
def test_score_gap_boundaries(top, rival, expected):
    assert routing._bin(top, rival) == expected


@pytest.mark.parametrize(
    "votes,winner",
    [
        ([(0.96, 0.02), (0.01, 0.98)], True),
        ([(0.96, 0.02), (0.96, 0.02)], False),
        ([(0.99, 0.11)], False),
        ([(0.6, 0.01)], False),
        ([(0.99, 0.01), (0.01, 0.94)], False),
        ([None], False),
    ],
)
def test_reverse_order_and_rival_gate(monkeypatch, votes, winner):
    profiles = {"contact:a": {"name": "Blair Lane"}, "contact:b": {"name": "Blair Green"}}

    def typed(client, request, questions):
        if questions is routing.CONFLICT:
            return None
        scores = votes.pop(0)
        if scores:
            assert list(request["options"]) == ["A", "B"]
            return SimpleNamespace(scores=dict(zip(questions, scores, strict=True)))

    monkeypatch.setattr(decisions, "typed", typed)

    def review(request, *args):
        assert not winner
        assert set(request) == {"source", "question", "options"}
        key = next(k for k, v in request["options"].items() if v["name"] == "Blair Green")
        return {"person": key, "phrase": "Blair Green"}

    monkeypatch.setattr(focus, "small_check", review)
    decision = routing.compare(
        object(), {"source": ["Blair Green spoke."], "question": "Who?"}, profiles
    )
    assert not votes
    assert decision == (
        routing.Suggestion("openchoice", "contact:a")
        if winner
        else routing.Suggestion("muse", "contact:b")
    )


@pytest.mark.parametrize("person,phrase", [("A", "invented"), ("B", "Kim"), ("A", ""), ([], "Kim")])
def test_no_singleton_shortcut_and_no_invalid_choice(monkeypatch, person, phrase):
    monkeypatch.setattr(routing, "ballot", lambda *a: "contact:a")
    monkeypatch.setattr(focus, "small_check", lambda *a: {"person": person, "phrase": phrase})
    assert not routing.compare(object(), {"source": ["Kim"]}, {"contact:a": {"name": "Kim"}}).ref


def test_visible_speaker_and_linked_reply_supply_relationships_but_bystanders_do_not():
    context = {
        "contacts": [{"contact_id": key, "display_name": key} for key in ("speaker", "child", "parent", "nearby")],
        "review_candidates": [
            {"contact_ref": "contact:parent", "reasons": ["reply_author"]},
            {"contact_ref": "contact:nearby", "reasons": ["nearby_speaker"]},
        ],
        "contact_relationships": [
            {"from_contact_id": ref, "to_contact_id": "child", "reciprocal_type": "child"}
            for ref in ("speaker", "parent", "nearby")
        ],
    }
    profiles = investigation.neighborhood(
        context, {"metadata": {"sender_contact_ref": "contact:speaker"}}, ["contact:child"]
    )
    assert profiles["contact:child"]["relationships"] == [
        {"role": "child", "relative_to": "speaker"}, {"role": "child", "relative_to": "parent"}
    ]


@pytest.mark.parametrize("social", [True, False])
def test_both_comparisons_see_direct_and_indirect_roles_without_attendance(monkeypatch, social):
    from contextlib import nullcontext
    from datetime import datetime, timezone

    text = "Did Jules go to the barbecue?" if social else "Jules reviewed the release for our team."
    primary = {"kind": "message", "source_id": 1, "text": text,
               "pending_claim": {"missing": "Which Jules?"}}
    source = {"kind": "message", "text_spans": [text], "metadata": {
        "outgoing": True, "forwarded": False, "original_speaker_ref": "self",
    }}
    context = {
        "contacts": [{"contact_id": k, "display_name": n, "is_owner": k == "self"}
                     for k, n in {"self": "Jean", "w": "Jules North", "s": "Jules Lake",
                                  "f": "Rory", "peer": "Lee"}.items()],
        "review_candidates": [{"contact_ref": "contact:peer", "reasons": ["direct_peer"]}],
        "source_context": [primary],
        "contact_relationships": [
            {"from_contact_id": "w", "to_contact_id": "self", "relationship_type": "colleague"},
            {"from_contact_id": "f", "to_contact_id": "self", "relationship_type": "friend"},
            {"from_contact_id": "f", "to_contact_id": "s", "relationship_type": "spouse" if social else "parent",
             "reciprocal_type": "spouse" if social else "child"},
            {"from_contact_id": "s", "to_contact_id": "hidden", "relationship_type": "parent"},
        ],
    }

    def events(cur, owner, sid, endpoints):
        assert owner == "owner" and sid == 1 and endpoints == {"contact:f", "contact:peer"}
        return [{"participants": ["f", "peer"] if social else ["f", "other"],
                 "start_date": datetime(2026, 8, 1, tzinfo=timezone.utc), "title": "Barbecue"}]

    monkeypatch.setattr(investigation.relationships, "shared_events", events)
    monkeypatch.setattr(investigation.graph_tasks, "enabled", lambda: True)
    monkeypatch.setattr(investigation.graph_tasks, "bind", lambda *a: None)
    monkeypatch.setattr(investigation.db, "get_conn", lambda: nullcontext(SimpleNamespace(cursor=nullcontext)))
    monkeypatch.setattr(routing, "probe", lambda *a: "relationship")
    seen = []
    monkeypatch.setattr(decisions, "typed", lambda client, request, questions: seen.append(request))
    monkeypatch.setattr(focus, "small_check", lambda request, *_: seen.append(request) or {"person": "unknown"})
    hint = {"role": "named_person", "expression": "Jules", "usage": "plain"}
    refs = ["contact:w", "contact:s"]
    result = investigation.investigate(object(), "owner", primary, source, [source], context, hint, refs)
    assert len(seen) == 2 and seen[0] == seen[1] and seen[0]["account_owner"] == "Jean"
    work, family = seen[0]["options"].values()
    assert work["relationships"] == [{"role": "colleague", "relative_to": "Jean"}]
    assert family["relationship_paths"] == [{
        "role": "spouse" if social else "child", "relative_to": "Rory", "who_is": "friend", "of": "Jean",
    }]
    assert result.shared_events == int(social) and result.paths == 1
    if social:
        assert family["shared_events"][0]["conversation_peer"] == "Lee"
        assert family["shared_events"][0]["linked_with_peer"] == "Rory"
    assert result.suggestion.ref is None
    projected = {}
    result.apply(projected)
    assert projected == {}
    source["metadata"]["forwarded"] = True
    assert investigation.investigate(object(), "owner", primary, source, [source], context, hint, refs).probe == "blocked"
    assert len(seen) == 2


def test_graph_direction_includes_only_known_actors(monkeypatch):
    context = {
        "contacts": [
            {"contact_id": "a", "display_name": "Sam", "is_owner": True},
            {"contact_id": "b", "display_name": "Kim"},
            {"contact_id": "c", "display_name": "Other"},
        ],
        "contact_relationships": [
            {
                "from_contact_id": x,
                "to_contact_id": "b",
                "relationship_type": "parent",
                "reciprocal_type": "child",
            }
            for x in ("a", "c", "hidden")
        ],
    }
    source = {
        "metadata": {"original_speaker_ref": "self"},
        "text_spans": ["My child joined the team."],
    }
    context["source_context"] = []
    primary = {"pending_claim": {"missing": "Which child?"}, "text": source["text_spans"][0]}
    monkeypatch.setattr(routing, "probe", lambda *a: "relationship")
    monkeypatch.setattr(decisions, "typed", lambda *a: None)
    monkeypatch.setattr(investigation.graph_tasks, "enabled", lambda: False)

    def compare(client, request, profiles):
        assert profiles == {
            "contact:b": {"name": "Kim", "relationships": [{"role": "child", "relative_to": "Sam"}]}
        }
        return routing.Suggestion("muse", "contact:b")

    monkeypatch.setattr(routing, "compare", compare)
    hint = {"role": "mentioned_person", "expression": "child", "usage": "plain"}
    monkeypatch.setattr(focus, "exchange", lambda *a: [])
    search = investigation.investigate(
        object(), "owner", primary, source, [source], context, hint, []
    )
    assert search.signals == 1
    before = dict(context)
    search.apply(context)
    assert context == before


def test_changed_history_cannot_be_committed(monkeypatch):
    item = {"subject_ref": "contact:a", "assertion_id": 123, "graph_version": 4}
    context = {}
    extra = investigation.Investigation(
        "history",
        routing.Suggestion("muse", "contact:a"),
        history=[item],
        search=(["contact:a"], "climbing"),
    )
    extra.apply(context)
    assert "suggestion" not in context
    current = [item]
    monkeypatch.setattr(
        people,
        "candidate_history",
        lambda cur, owner, refs, query=None: current if query == "climbing" else [],
    )
    assert people.context_current(None, "owner", {}, context)
    current[0] = {**item, "graph_version": 5}
    assert not people.context_current(None, "owner", {}, context)


def test_old_exchange_drops_stale_forwarded_and_foreign_turns(monkeypatch):
    import intelligence

    source = {
        "source_id": 1,
        "entity_id": "one",
        "kind": "message",
        "payload": {"conversation_id": "safe"},
    }

    def row(i, **kwargs):
        return {
            "entity_id": str(i),
            "source_id": i,
            "payload": {"text": str(i), "forwarded": False, "conversation_id": "safe", **kwargs},
        }

    cur = SimpleNamespace(
        fetchall=lambda: [row(2, conversation_id="other"), row(3, forwarded=True), row(4), row(5)]
    )
    monkeypatch.setattr(investigation.learning_activity, "execute", lambda *args: None)
    monkeypatch.setattr(
        intelligence, "_current", lambda cur, row, owner, lock: row["source_id"] != 4
    )
    turns = investigation.prior_turns(cur, "owner", source, "Kim", {1})
    assert investigation.earlier_context(turns) == [{"text": "5", "outgoing": None}]
    context = {"review_prior_turns": turns}
    monkeypatch.setattr(intelligence, "_current", lambda *a: False)
    assert not people.context_current(cur, "owner", {}, context)


def test_explicit_contradiction_can_veto_but_cannot_replace_muse(monkeypatch):
    monkeypatch.setattr(routing, "ballot", lambda *a: None)
    monkeypatch.setattr(focus, "small_check", lambda *a: {"person": "A", "phrase": "Kim West"})

    def typed(client, request, questions):
        assert request["candidate"] == "Kim West"
        assert set(request) == {"source", "question", "candidate"}
        return SimpleNamespace(answers={"conflict": "conflict"}, scores={"conflict": 0.94})

    monkeypatch.setattr(decisions, "typed", typed)
    decision = routing.compare(
        object(),
        {"source": ["A different Kim West."], "question": "Which Kim?"},
        {"a": {"name": "Kim West"}, "b": {"name": "Kim Wong"}},
    )
    assert decision == routing.Suggestion("conflict")


@pytest.mark.parametrize(
    "reason", ["unique", "tie", "uncertain", "reversed", "truncated", "quote", "missing"]
)
def test_openchoice_role_needs_unique_visible_edge_and_independent_speaker_check(
    monkeypatch, reason
):
    ctx = {
        "contacts": [{"contact_id": str(i)} for i in range(3)],
        "contact_relationships": [
            {"from_contact_id": "1", "to_contact_id": "0", "relationship_type": "sibling"},
        ],
    }
    if reason == "tie":
        ctx["contact_relationships"].append(
            {"from_contact_id": "2", "to_contact_id": "0", "relationship_type": "sibling"}
        )
    if reason == "truncated":
        ctx["contact_relationships"] *= 100

    def ask(client, request, questions):
        if "relationship" in questions:
            assert request["roles"] == {"role0": "sibling"}
            return SimpleNamespace(
                answers={"relationship": "role0"},
                scores={"relationship": 0.90 if reason == "uncertain" else 0.99},
            )
        assert set(request) == {"question", "role", "source"}
        if reason == "missing":
            return None
        return SimpleNamespace(scores={"verified": 0.3 if reason == "reversed" else 0.96})

    monkeypatch.setattr(decisions, "typed", ask)
    matches, winner = investigation.relatives(
        object(),
        {"source": ["My sibling left."], "question": "Who?"},
        ctx,
        {"contact:0"},
        plain=reason != "quote",
    )
    assert "contact:1" in matches
    assert winner == ("contact:1" if reason == "unique" else None)


def test_synthetic_graph_fixture_never_exposes_labels(monkeypatch):
    from scripts import identity_graph_benchmark as benchmark

    monkeypatch.setattr(investigation.graph_tasks, "enabled", lambda: False)
    requests = []

    def ask(client, request, questions):
        requests.append(request)
        if "probe" in questions:
            return SimpleNamespace(answers={"probe": "relationship"}, scores={"probe": 0.99})
        if "relationship" in questions:
            key = next(k for k, v in request["roles"].items() if v == "sister")
            return SimpleNamespace(answers={"relationship": key}, scores={"relationship": 0.98})
        return SimpleNamespace(scores={"verified": 0.98})

    monkeypatch.setattr(decisions, "typed", ask)
    case = benchmark.CASES[0]
    assert benchmark.evaluate(object(), case, links=False)["outcome"] == "miss"
    requests.clear()
    assert benchmark.evaluate(object(), case, links=True)["outcome"] == "correct"
    n = len(requests)
    assert benchmark.evaluate(object(), (*case[:3], 1), links=True)["outcome"] == "wrong"
    assert requests[:n] == requests[n:]


def test_empty_typed_response_never_counts_as_an_independent_negative(monkeypatch):
    src, claim, _ = inputs(CASES[0])
    monkeypatch.setattr(decisions, "typed", lambda *a: None)
    monkeypatch.setattr(
        decisions, "assess", lambda *a: decisions.Proposition("supported", "routine")
    )
    result = routing.assess(object(), src, claim, [src])
    assert result.route == "fallback" and result.independent is None


@pytest.mark.parametrize("repeat", ["A", "unknown"])
def test_muse_must_survive_blind_reordering(monkeypatch, repeat):
    monkeypatch.setattr(routing, "ballot", lambda *a: None)
    monkeypatch.setattr(routing, "contradicted", lambda *a: False)
    votes = iter(["A", repeat])

    def choose(request, *args):
        assert set(request) == {"question", "source", "options"}
        return {"person": next(votes), "phrase": "Alex"}

    monkeypatch.setattr(focus, "small_check", choose)
    suggestion = routing.compare(
        object(),
        {"source": ["Alex stopped by."], "question": "Who stopped by?"},
        {"a": {"name": "Alex West"}, "b": {"name": "Alex Lee"}},
    )
    assert suggestion == routing.Suggestion("unstable")


@pytest.mark.parametrize("probe", ["relationship", "exchange"])
def test_empty_graph_probe_recovers_independent_history(monkeypatch, probe):
    from contextlib import nullcontext

    primary = {"kind": "message", "source_id": 1, "text": "Kim plays cello.",
               "pending_claim": {"missing": "Which Kim?"}}
    source = {"kind": "message", "text_spans": [primary["text"]], "metadata": {}}
    context = {"contacts": [{"contact_id": "k", "display_name": "Kim Ellis"}],
               "source_context": [primary]}
    monkeypatch.setattr(investigation.graph_tasks, "enabled", lambda: True)
    monkeypatch.setattr(investigation.graph_tasks, "bind", lambda *a: None)
    monkeypatch.setattr(investigation.db, "get_conn", lambda: nullcontext(SimpleNamespace(cursor=nullcontext)))
    monkeypatch.setattr(investigation, "prior_turns", lambda *a: [])
    monkeypatch.setattr(routing, "probe", lambda *a: probe)

    def history(cur, owner, refs, query):
        assert owner == "owner" and refs == ["contact:k"] and "cello" in query
        return [{"subject_ref": refs[0], "assertion_id": i, "statement": f"Music lesson {i}",
                 "status": "current", "evidence": [{"source_id": i}]} for i in [1, 2]]

    def compare(_, request, profiles):
        assert profiles["contact:k"]["background"] == ["Music lesson 2"]
        return routing.Suggestion("abstained")

    monkeypatch.setattr(people, "candidate_history", history)
    monkeypatch.setattr(routing, "compare", compare)
    hint = {"role": "named_person", "expression": "Kim", "usage": "plain"}
    result = investigation.investigate(object(), "owner", primary, source, [source], context, hint, ["contact:k"])
    assert result.signals == 1 and not result.suggestion.ref


def test_search_can_find_spelling_before_directory_has_a_match(monkeypatch):
    from contextlib import nullcontext

    primary = {
        "source_id": 10,
        "kind": "message",
        "text": "Kim joined us.",
        "pending_claim": {"missing": "Which Kim?"},
    }
    source = {"metadata": {}, "kind": "message", "text_spans": [primary["text"]]}
    context = {"contacts": [], "source_context": [primary]}
    hint = {"role": "named_person", "expression": "Kim", "usage": "plain"}

    def prior(cur, owner, row, expression, excluded):
        assert owner == "owner" and row is primary and expression == "Kim" and excluded == {10}
        return [{"source_id": 4, "payload": {"text": "Kim West joined us.", "outgoing": False}}]

    monkeypatch.setattr(investigation, "prior_turns", prior)
    monkeypatch.setattr(investigation.graph_tasks, "enabled", lambda: True)
    monkeypatch.setattr(investigation.graph_tasks, "bind", lambda *a: None)
    monkeypatch.setattr(
        investigation.db, "get_conn", lambda: nullcontext(SimpleNamespace(cursor=nullcontext))
    )
    monkeypatch.setattr(routing, "probe", lambda *a: "history")
    monkeypatch.setattr(routing, "compare", lambda *a: pytest.fail("no profiles"))
    result = investigation.investigate(
        object(), "owner", primary, source, [source], context, hint, []
    )
    result.apply(context)
    assert result.suggestion == routing.Suggestion("no_roster")
    assert result.signals == 1 and context["review_prior_turns"][0]["source_id"] == 4


def test_muse_routing_uses_primary_gateway_and_respects_overrides(monkeypatch):
    for key in ("KNOWLEDGE_INTAKE_REVIEW", "KNOWLEDGE_DECISION_ROUTING", "DECISION_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "other")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:9000/v1/")
    monkeypatch.setenv("LLM_API_KEY", "synthetic")
    assert not routing.enabled() and not focus.intake_enabled() and decisions.adapter() is None
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "gateway/muse-glimmer")
    assert focus.intake_enabled() and not routing.configuration()["decision_routing"]
    monkeypatch.setenv("DECISION_MODEL", "compact")
    assert all(routing.configuration().values())
    client = decisions.adapter()
    assert client.endpoint == "http://localhost:9000/v1/systemone"
    assert client.model == "compact" and client.api_key == "synthetic"
    monkeypatch.setenv("KNOWLEDGE_DECISION_ROUTING", "false")
    assert not routing.enabled() and focus.intake_enabled()
    monkeypatch.setenv("KNOWLEDGE_INTAKE_REVIEW", "false")
    assert not focus.intake_enabled() and decisions.adapter() == client
    monkeypatch.setenv("KNOWLEDGE_INTAKE_REVIEW", "true")
    monkeypatch.setenv("KNOWLEDGE_DECISION_ROUTING", "true")
    monkeypatch.setenv("DECISION_MODEL", "")
    assert not routing.configuration()["decision_routing"] and decisions.adapter() is None
    monkeypatch.setenv("DECISION_MODEL", "openchoice")
    monkeypatch.delenv("LLM_BASE_URL")
    assert not routing.configuration()["decision_routing"] and decisions.adapter() is None
