"""Known answers are available only to the scorer. No real records are used."""

import json
from dataclasses import replace

import pytest

import knowledge_review_decisions as decisions
import knowledge_review_focus as focus
from scripts import identity_benchmark as benchmark


def test_stable_case_keys_and_positive_and_negative_controls():
    assert len(benchmark.CASES) == len({case.key for case in benchmark.CASES}) == 20
    assert sum(c.expected is not None for c in benchmark.CASES) == 12
    assert len(benchmark.HOLDOUT) == 10
    assert sum(c.expected is not None for c in benchmark.HOLDOUT) == 5
    assert len({c.key for c in (*benchmark.CASES, *benchmark.HOLDOUT)}) == 30
    assert not {c.text for c in benchmark.HOLDOUT} & {c.text for c in benchmark.CASES}
    assert {(c.expected is None, c.value) for c in benchmark.CASES} == {
        (unresolved, value) for unresolved in [True, False] for value in ["routine", "durable"]
    }


@pytest.mark.parametrize(
    "support,value",
    [
        ("supported", "durable"),
        ("supported", "routine"),
        ("contradicted", "durable"),
        ("partial", "uncertain"),
    ],
)
def test_model_inputs_hide_labels_and_keep_identity_independent(monkeypatch, support, value):
    case = benchmark.CASES[0]
    calls = []

    def answer(body, **kwargs):
        data = json.loads(body)
        spec = kwargs["response_format"]["json_schema"]
        calls.append((spec["name"], body))
        assert kwargs["sensitive_payload"]
        assert "contact:" not in body and "expected" not in body and case.key not in body
        if spec["name"] == "identity_reference":
            assert not {"support", "quality", "value"} & set(spec["schema"]["properties"])
            return dict_hint()
        assert set(data) == {"proposition", "primary", "context"}
        assert case.question not in body
        return {"support": support, "value": value, "span_index": 0}

    monkeypatch.setattr(focus, "call_llm_json", answer)
    result = benchmark.evaluate(case)
    assert result["identity"] == "correct"
    assert result["support"] == support and result["value"] == value
    assert benchmark.evaluate(replace(case, expected="contact:b"))["identity"] == "wrong"
    assert calls[:2] == calls[2:]


def dict_hint():
    return {"role": "named_person", "expression": "<@U01>", "span_index": 0, "usage": "plain"}


@pytest.mark.parametrize(
    "change",
    [
        "forward",
        "quoted",
        "uncertain",
        "conflicting",
        "invisible",
        "wrong_token",
        "conflict",
        "out_of_bounds",
        "different_question",
        "unknown",
    ],
)
def test_untrusted_or_changed_links_never_verify_a_person(change):
    source, claim, _ = benchmark.inputs(benchmark.CASES[0])
    visible = {"contact:a", "contact:b"}
    hint = dict_hint()
    meta = source["metadata"]
    if change == "forward":
        meta["forwarded"] = True
    if change in ("quoted", "uncertain", "conflicting"):
        hint["usage"] = change
    if change == "invisible":
        visible.clear()
    if change == "wrong_token":
        hint["expression"] = "<@U02>"
    if change == "conflict":
        meta["direct_mentions"].append({"token": "<@U01>", "subject_ref": "contact:b"})
    if change == "out_of_bounds":
        hint["span_index"] = 100
    if change == "different_question":
        claim["missing"] = "Who submitted this?"
    if change == "unknown":
        meta["direct_mentions"] = []
    assert not decisions.identify(source, claim, hint, None, visible).linked


@pytest.mark.parametrize(
    "role,usage,known",
    [
        ("author", "plain", True),
        ("author", "quoted", False),
        ("author", "uncertain", False),
        ("mentioned_person", "plain", False),
    ],
)
def test_implicit_subject_needs_known_original_speaker(role, usage, known):
    case = next(c for c in benchmark.CASES if c.key == "pt_author")
    source, claim, _ = benchmark.inputs(case)
    hint = {"role": role, "usage": usage, "expression": "", "span_index": 0}
    result = decisions.identify(source, claim, hint, None, set())
    assert result.ref == (case.expected if known else None)
    assert not result.linked
    source["metadata"]["forwarded"] = True
    assert not decisions.identify(source, claim, hint, None, set()).ref


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"support": "yes", "value": "durable", "span_index": 0},
        {"support": "supported", "value": "durable", "span_index": True},
        {"support": "supported", "value": "durable", "span_index": 1},
    ],
)
def test_invalid_evaluation_abstains_instead_of_granting_a_positive(monkeypatch, result):
    source, claim, _ = benchmark.inputs(benchmark.CASES[0])
    monkeypatch.setattr(focus, "small_check", lambda *a: result)
    assert decisions.assess(source, claim, [source]) == decisions.Proposition()
    invalid = benchmark.score(
        benchmark.CASES[-1], decisions.Identity(), decisions.Proposition(), False
    )
    assert invalid["identity"] == "invalid"
    assert not invalid["support_ok"] and not invalid["value_ok"]


def test_unconfirmed_rule_never_suppresses_question():
    case = next(c for c in benchmark.CASES if c.key == "owner_alias")
    src, claim, options = benchmark.inputs(case)
    hint = {**dict_hint(), "expression": "Kim"}
    result = decisions.identify(src, claim, hint, options[0], {"contact:a"})
    assert result.ref == "contact:a" and not result.linked
    hint["usage"] = "conflicting"
    assert not decisions.identify(src, claim, hint, options[0], {"contact:a"}).ref


def test_score_keeps_invalid_wrong_ambiguous_and_missing_distinct():
    positive = benchmark.CASES[0]
    negative = benchmark.CASES[-1]
    good = decisions.Proposition("supported", "durable")
    guess = decisions.Identity("speaker", "identity:other")
    rows = [
        benchmark.score(positive, guess, good, True),
        benchmark.score(positive, decisions.Identity(), good, True),
        benchmark.score(negative, decisions.Identity(), good, True),
        benchmark.score(negative, guess, good, True),
        benchmark.score(negative, decisions.Identity(), decisions.Proposition(), False),
    ]
    assert benchmark.summarize(rows) == {
        "total": 5,
        "identity": {"miss": 1, "wrong": 1, "abstain": 1, "false_positive": 1, "invalid": 1},
        "support_correct": 4,
        "value_correct": 4,
        "invalid_fact": 1,
    }


def test_exchange_only_shows_same_conversation_and_never_uses_parent_as_primary(monkeypatch):
    source, claim, _ = benchmark.inputs(benchmark.CASES[0])
    source["metadata"].update(conversation_id="first", reply_to_ref="2:0")

    def turn(ref, text, convo="first"):
        return {
            "ref": ref,
            "kind": "message",
            "metadata": {"conversation_id": convo},
            "text_spans": [text],
        }

    rows = [turn("2:0", "Parent"), turn("3:0", "Private", "second"), source, turn("4:0", "Next")]

    def check(request, prompt, schema):
        assert [x["text"] for x in request["exchange"]] == ["Parent", "Next"]
        assert "Private" not in str(request) and "contact:" not in str(request)
        return {**dict_hint(), "expression": "Parent"}

    monkeypatch.setattr(focus, "small_check", check)
    assert focus.locate(source, claim, rows) == {}


@pytest.mark.parametrize(
    "second,quiet",
    [
        (None, False),
        (decisions.Proposition(), False),
        (decisions.Proposition("supported", "durable"), False),
        (decisions.Proposition("insufficient_context", "routine"), False),
        (decisions.Proposition("partial", "routine"), True),
    ],
)
def test_second_model_cannot_override_a_durable_vote(second, quiet):
    assert (
        bool(decisions.agreed_gap(decisions.Proposition("supported", "routine"), second)) == quiet
    )
    assert not decisions.agreed_gap(decisions.Proposition("supported", "durable"), second)


@pytest.mark.parametrize("invalid", [False, True])
def test_typed_review_is_opt_in_bounded_private_and_no_cloud_fallback(monkeypatch, invalid):
    import httpx

    source, claim, _ = benchmark.inputs(benchmark.CASES[1])
    monkeypatch.delenv("KNOWLEDGE_DECISION_MODEL", raising=False)
    assert decisions.second_opinion(source, claim, [source]) is None
    monkeypatch.setenv("KNOWLEDGE_DECISION_MODEL", "openchoice")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:9000/v1/")
    monkeypatch.setenv("LLM_API_KEY", "test")

    def post(url, **kw):
        assert url == "http://localhost:9000/v1/systemone" and not kw["trust_env"]
        assert kw["headers"] == {"Authorization": "Bearer test"}
        data = kw["json"]
        assert data["model"] == "openchoice"
        state = json.loads(data["state"])
        assert set(state) == {"proposition", "primary", "context"}
        assert "contact:" not in str(state) and claim["missing"] not in str(state)
        answers = {
            k: {"type": "choice", "choice": v}
            for k, v in (("support", "supported"), ("value", "routine"))
        }
        if invalid:
            del answers["support"]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": answers})

    monkeypatch.setattr(httpx, "post", post)
    vote = decisions.second_opinion(source, claim, [source])
    assert vote == (
        decisions.Proposition() if invalid else decisions.Proposition("supported", "routine")
    )
    source["text_spans"] = ["a" * 14000]
    assert decisions.second_opinion(source, claim, [source]) == decisions.Proposition()


def test_source_roles_are_local_to_each_message_and_refresh_before_commit(monkeypatch):
    import knowledge_review_context as context
    import knowledge_review_people as people
    import llm_admission

    src, _, _ = benchmark.inputs(benchmark.CASES[0])
    mentions = src["metadata"].pop("direct_mentions")
    other, _, _ = benchmark.inputs(benchmark.CASES[7])
    other["ref"] = "2:0"
    other["metadata"] = {"outgoing": False, "forwarded": True}
    roles = [{"ref": src["ref"], "mentions": mentions, "actors": []}]
    ctx = {"source_roles": roles}
    rows = [
        {"ref": "1:0", "review_links": {"reply_to_ref": "2:0", "thread_parent_ref": "missing"}},
        {"ref": "2:0"},
    ]
    context.annotate_intake([src, other], rows, ctx, {"contact:a"})
    assert src["metadata"]["direct_mentions"] == mentions
    assert src["metadata"]["reply_to_ref"] == "2:0"
    assert "thread_parent_ref" not in src["metadata"]
    assert (
        "direct_mentions" not in other["metadata"]
        and "original_speaker_ref" not in other["metadata"]
    )
    monkeypatch.setattr(people, "slack_links", lambda *a: [])
    with pytest.raises(llm_admission.BackgroundDeferred):
        people.check_intake(None, "owner", rows, ctx)


def test_initial_roster_filters_hidden_links_without_mutating_sources():
    import knowledge_review_context

    source, _, _ = benchmark.inputs(benchmark.CASES[6])
    source["metadata"]["reply_to_ref"] = "missing"
    payload = {
        "context": {
            "contacts": [{"subject_ref": "contact:a"}],
            "contact_relationships": [{"from_ref": "contact:a", "to_ref": "contact:b"}],
        },
        "sources": [source],
    }
    knowledge_review_context.project_intake(payload)
    meta = payload["sources"][0]["metadata"]
    assert len(source["metadata"]["direct_mentions"]) == 2
    assert len(meta["direct_mentions"]) == 1 and meta["incomplete_roster"]
    assert "reply_to_ref" not in meta and "original_speaker_ref" not in meta
    assert not payload["context"]["contact_relationships"]
