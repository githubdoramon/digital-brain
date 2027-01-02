"""Anonymous controller cases. No provider, account or browser needed."""

from contextlib import nullcontext
from unittest.mock import Mock, call

import pytest

import news_feeds
import proactive_model as model
import proactive_worker as worker
from project_brief_model import BriefRejection


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(model.routing, "adapter", lambda: None)


def assessment(**args):
    return model.Assessment.model_validate(
        {
            "owner": "owner",
            "value": "useful",
            "resolution": "unchanged",
            "request_index": None,
            "proof_index": None,
            "relevant": True,
            "note": "Updated",
            "reason": "New evidence",
            "opportunities": [],
            "review_hours": 12,
            "evidence": [0],
            **args,
        }
    )


def intake_vote(label="skip", score=0.99):
    return {"vote": label, "confidence": score, "route_reason": label,
            "axes": {"routing": label}, "scores": {"routing": score}}


@pytest.mark.parametrize(
    "vote,score,threshold,escalate",
    [
        ("skip", 0.99, "", True),
        ("skip", 0.95, ".95", False),
        ("skip", 0.94999, ".95", True),
        ("review", 0.99, ".7", True),
        ("uncertain", 1, ".7", True),
        ("unresolved", 0, ".7", True),
    ],
)
def test_routing(monkeypatch, vote, score, threshold, escalate):
    monkeypatch.setenv("DECISION_MODEL_INTAKE_SKIP_THRESHOLD", threshold)
    quick = Mock(return_value=intake_vote(vote, score))
    monkeypatch.setattr(model, "quick", quick)
    smart = Mock(return_value=assessment())
    monkeypatch.setattr(model, "muse", smart)
    result = model.assess({"trigger": "clock", "evidence": [{"title": "Upcoming"}]})
    assert smart.called == escalate
    assert result["route"] == ("smart" if escalate else "decision")
    forced = model.assess({"trigger": "manual", "evidence": [{}]}, True)
    assert smart.called and "intake_threshold" not in forced
    quick.assert_called_once()


@pytest.mark.parametrize(
    "trigger,pins",
    [
        ("arrival", [{"subject": "task"}]),
        ("clock", [{"context_only": True}]),
        ("discovery", [{"url": "https://example.invalid"}]),
        ("discovery", [{"subject": "task"}]),
        ("clock", []),
    ],
)
def test_untrusted_basis(monkeypatch, trigger, pins):
    monkeypatch.setattr(model, "muse", Mock(return_value=assessment()))
    with pytest.raises(BriefRejection):
        model.assess({"trigger": trigger, "evidence": pins}, True)


@pytest.mark.parametrize("corrected", [True, False])
def test_discovery_requires_current_story_and_exact_subject(monkeypatch, caplog, corrected):
    caplog.set_level("INFO")
    evidence = [
        {"subject": "topic:1"},
        {"subject": "topic:2"},
        {"url": "https://example.invalid/old"},
        {"discovery": True, "url": "https://example.invalid/PRIVATE-NEWS"},
    ]
    review = Mock(side_effect=[
        assessment(evidence=[1, 2]),
        assessment(evidence=[0, 3] if corrected else [0, 2]),
    ])
    monkeypatch.setattr(model, "muse", review)
    result = model.assess({"trigger": "discovery", "subject": "topic:1", "evidence": evidence}, True)
    assert review.call_count == 2
    correction = review.call_args.args[1]
    assert "both citations" in correction and "[3]" in correction and "[0]" in correction
    assert "missing_news=True missing_subject=True" in caplog.text
    assert "PRIVATE-NEWS" not in caplog.text
    if corrected:
        assert result["basis"] == [evidence[0], evidence[3]]
    else:
        assert result["skip"] and result["outcome"] == "uncited_discovery"
        assert "note" not in result and "actions" not in result


def test_irrelevant_discovery_needs_no_correction(monkeypatch):
    review = Mock(return_value=assessment(relevant=False, evidence=[]))
    monkeypatch.setattr(model, "muse", review)
    model.assess({
        "trigger": "discovery", "subject": "topic:1",
        "evidence": [{"subject": "topic:1"}, {"discovery": True, "url": "https://example.invalid"}],
    }, True)
    review.assert_called_once()


@pytest.mark.parametrize("denial", [None, "input", "subject"])
def test_feed_uses_snapshot_and_rechecks_denials_under_lock(monkeypatch, denial):
    store = worker.store
    snapshot, locked = Mock(), Mock()
    session = Mock(side_effect=[nullcontext(snapshot), nullcontext(locked)])
    trial = Mock(side_effect=[{"version": 1}, {"version": 2}])
    scope, recover = Mock(), Mock()
    page = Mock(return_value="checked")
    if denial == "subject":
        page.side_effect = [store.SubjectUnavailable({"topic:1"}), "checked"]
    monkeypatch.setattr(store, "session", session)
    monkeypatch.setattr(store, "trial", trial)
    monkeypatch.setattr(store, "_page", page)
    monkeypatch.setattr(store.recovery, "check_scope", scope)
    monkeypatch.setattr(store.recovery, "unavailable", Mock(return_value=[{}] if denial == "input" else []))
    monkeypatch.setattr(store.recovery, "recover", recover)
    assert store.feed("owner", "trial") == "checked"
    scope.assert_called_once_with(snapshot, "feed")
    assert session.call_args_list[0] == call("owner", snapshot=True)
    assert trial.call_args_list[0] == call(snapshot, "owner", "trial", lock=False)
    if denial:
        assert session.call_args_list[1] == call("owner")
        assert trial.call_args_list[1] == call(locked, "owner", "trial")
        recover.assert_called_once_with(locked, "trial", "feed")
        assert page.call_args.args[:3] == (locked, "trial", {"version": 2})
    else:
        recover.assert_not_called()
        assert page.call_args.args[0] == snapshot


def test_page_failure_reports_safe_stage_and_status(caplog):
    store = worker.store
    with pytest.raises(store.HTTPException) as error, store.page_request("view"):
        raise store.errors.LockNotAvailable("PRIVATE-QUERY")
    assert error.value.status_code == 503 and error.value.headers["Retry-After"] == "3"
    assert "page_failed operation=view" in caplog.text and "LockNotAvailable" in caplog.text
    assert "PRIVATE-QUERY" not in caplog.text


@pytest.mark.parametrize("denied", [False, True])
def test_linked_previews_include_off_page_subjects_and_check_note_evidence(monkeypatch, denied):
    store = worker.store
    cur = Mock()
    cards = [
        {"ref": "project:one", "links": ["project:one", "task:two"]},
        {"ref": "task:two", "links": ["task:two", "project:one"]},
    ]
    previews = [
        {"ref": "project:one", "title": "Launch", "kind": "project", "basis": None},
        {"ref": "task:two", "title": "Review draft", "detail": "Check the dates",
         "worknote": "The release date changed.", "basis": [{"subject": "event:three"}]},
    ]
    # No Following results match the search. Both cards still share one lookup.
    cur.fetchall.side_effect = [[], cards, previews, []]
    check = Mock(side_effect=store.SubjectUnavailable({"event:three"}) if denied else None)
    monkeypatch.setattr(store, "visible", check)
    monkeypatch.setattr(store, "summary", Mock(return_value={}))
    args = (cur, "trial", {"state": {}, "working": False, "stopped_at": None}, None, None, 0, "missing")
    if denied:
        with pytest.raises(store.SubjectUnavailable):
            store._page(*args)
    else:
        page = store._page(*args)
        assert page["subjects"] == []
        assert page["linked_subjects"] == {
            "project:one": {"title": "Launch", "kind": "project"},
            "task:two": {"title": "Review draft", "detail": "Check the dates",
                         "worknote": "The release date changed."},
        }
    check.assert_called_once_with(cur, "trial", {"project:one", "task:two", "event:three"})
    assert cur.execute.call_args_list[2].args[1] == ("trial", ["project:one", "task:two"])


def test_single_subject_card_does_not_require_a_preview_query():
    cur = Mock()
    assert worker.store._linked_subjects(cur, "trial", [{"links": ["task:one"]}]) == []
    cur.execute.assert_not_called()


def test_basis_and_existing_work(monkeypatch):
    item = {"subject": "event:1"}
    incoming = {"incoming": True}
    op = {
        "action": "prepare",
        "title": "Checklist",
        "purpose": "Bring materials",
        "target": 0,
        "links": [0],
        "query": "",
        "evidence": [1],
    }
    monkeypatch.setattr(
        model, "muse", Mock(return_value=assessment(opportunities=[op], evidence=[0, 1]))
    )
    payload = {"trigger": "arrival", "evidence": [item, incoming], "work": [{"id": "draft"}]}
    action = model.assess(payload, True)["actions"][0]
    assert action["links"] == ["event:1"] and action["target"] == "draft"
    with pytest.raises(BriefRejection):
        model.assess({**payload, "work": []}, True)


def test_search_deduplicates_and_requires_http(monkeypatch):
    article = {
        "title": "New edition",
        "summary": "Updated rules",
        "url": "https://example.invalid/release",
    }
    search = Mock(return_value=[article, article, {**article, "url": "file:///local"}])
    monkeypatch.setattr(news_feeds, "trial_search", search)
    request = {"body": "public terms", "kind": "research", "seen": []}
    first = worker.discover(request)
    search.assert_called_once_with("public terms", monitor=False)
    assert len(first["stories"]) == 1
    assert not worker.discover({**request, "seen": first["keys"]})["stories"]


def test_research_private_query_rotation(monkeypatch, caplog):
    monkeypatch.setattr(news_feeds, "_tavily_keys", lambda: ["first", "second"])
    post = Mock(
        side_effect=[Mock(status_code=432), Mock(status_code=200, json=lambda: {"results": []})]
    )
    monkeypatch.setattr(news_feeds.requests, "post", post)
    assert news_feeds.trial_search("approved phrase", monitor=False) == []
    payloads = [c.kwargs["json"] for c in post.call_args_list]
    assert [p["api_key"] for p in payloads] == ["first", "second"]
    assert all(
        p["topic"] == "general" and p["query"] == "approved phrase" and "time_range" not in p
        for p in payloads
    )
    assert "approved phrase" not in caplog.text


def test_screen_applies_same_threshold_and_audit_to_each_row(monkeypatch):
    from decision_adapter import DecisionResult

    answers = {f"{i}_routing": "skip" for i in range(5)}
    answers["2_routing"] = "uncertain"
    scores = dict.fromkeys(answers, 0.98)
    scores["1_routing"] = 0.94999
    del scores["3_routing"]
    client = Mock()
    client.openchoice.return_value = DecisionResult(answers, "openchoice", scores=scores)
    monkeypatch.setattr(model.routing, "adapter", lambda: client)
    votes = model.screen([{}] * 5)
    rows = [{"id": i, "ref": f"topic:{i}", "screen_key": "test"} for i in range(16, 21)]
    monkeypatch.setattr(worker.store, "visible", Mock())
    for threshold, expected in [
        ("", ["shadow", "shadow", "uncertain", "missing_score", "shadow"]),
        (".95", ["low_score", "uncertain", "missing_score", "quiet_audit"]),
    ]:
        monkeypatch.setenv("DECISION_MODEL_INTAKE_SKIP_THRESHOLD", threshold)
        cur = Mock()
        cur.fetchone.return_value = {"n": len(rows)}
        worker.save_screen(cur, {"trial_id": 1}, {
            "screened": rows, "votes": votes, "model_calls": [], "input_refs": [],
        })
        queued = [c.args[1][0].obj["screen_vote"] for c in cur.execute.call_args_list
                  if "SET payload=" in c.args[0]]
        assert [r["route_reason"] for r in queued] == expected
        assert sum("SET finished_at=" in c.args[0] for c in cur.execute.call_args_list) == 5 - len(expected)


def candidate(**fields):
    return model.Artifact.model_validate(
        dict(
            {
                "form": "message",
                "title": "Confirm venue access",
                "summary": "Setup starts tomorrow. Confirm the access time.",
                "recipients": ["Alex"],
                "text": "Can I get in at nine tomorrow?",
                "evidence": [0],
            },
            **fields,
        )
    )


def verdict(**fields):
    return model.Review.model_validate(
        dict(
            {
                "actor": "owner",
                "audience": "other",
                "voice": "owner",
                "contribution": "usable_preparation",
                "outcome": "new",
                "existing": None,
                "evidence": [0],
            },
            **fields,
        )
    )


def writing(**fields):
    return dict(
        {
            "owner_names": ["Sample Owner", "Sam"],
            "evidence": [{"speaker": "owner", "text": "I need access"}],
            "work": [{"id": "earlier"}],
            "opportunity": {"target": None},
        },
        **fields,
    )


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"outcome": "already_handled"}, "already_handled"),
        ({"outcome": "duplicate", "existing": 0}, "duplicate"),
        ({"existing": 0}, "duplicate_or_wrong_target"),
        ({"outcome": "no_trigger"}, "no_trigger"),
        ({"actor": "other"}, "wrong_actor"),
        ({"actor": "uncertain"}, "wrong_actor"),
        ({"audience": "self"}, "wrong_audience"),
        ({"voice": "other"}, "wrong_voice"),
        ({"outcome": "unsupported"}, "unsupported"),
    ],
)
def test_review_withholds_work(monkeypatch, overrides, code):
    review = Mock(side_effect=[candidate(), verdict(**overrides)])
    monkeypatch.setattr(model, "muse", review)
    out = model.write(writing())
    assert out["saved"] is False and out["outcome"] == code
    assert "text" not in out
    assert out["writer_form"] == "message"
    assert out["reviewer"] == verdict(**overrides).model_dump(exclude={"evidence", "existing"})
    assert review.call_args.args[2]["candidate"]["text"] == candidate().text


@pytest.mark.parametrize(
    "fields,payload",
    [
        ({"recipients": ["Alex", " SAMPLE   OWNER "]}, {}),
        ({"recipients": ["sam"]}, {}),
        ({"recipients": []}, {}),
        ({"text": "a" * 501}, {}),
        ({}, {"owner_names": []}),
        ({}, {"requested_checklist": True}),
        ({"form": "brief", "recipients": ["Alex"]}, {}),
        ({"form": "quiet"}, {}),
    ],
)
def test_invalid_messages_never_reach_review(monkeypatch, fields, payload):
    writer = Mock(return_value=candidate(**fields))
    monkeypatch.setattr(model, "muse", writer)
    assert model.write(writing(**payload))["saved"] is False
    writer.assert_called_once()


def test_first_person_message_with_separate_evidence(monkeypatch):
    draft = candidate()
    monkeypatch.setattr(model, "muse", Mock(side_effect=[draft, verdict(evidence=[1])]))
    result = model.write(writing(evidence=[{"speaker": "owner"}, {"speaker": "other participant"}]))
    assert len(result["basis"]) == 2 and result["text"] == draft.text
    assert result["presentation"]["recipients"] == ["Alex"]
    assert result["presentation"]["summary"] == draft.summary


def test_private_advice_has_private_audience_and_voice(monkeypatch, caplog):
    caplog.set_level("INFO")
    draft = candidate(form="brief", text="Use B. It is the only one with access.", recipients=[], summary="Compare PRIVATE-OPTIONS.")
    review = verdict(audience="private", voice="private", contribution="usable_preparation")
    monkeypatch.setattr(model, "muse", Mock(side_effect=[draft, review]))
    result = model.write(writing())
    assert result["text"] == draft.text
    assert result["writer_form"] == "brief"
    assert result["reviewer"]["voice"] == "private"
    assert "stage=writer form=brief" in caplog.text
    assert "stage=review form=brief actor=owner audience=private voice=private" in caplog.text
    assert "PRIVATE-OPTIONS" not in caplog.text


def test_decline_records_no_fabricated_reviewer(monkeypatch):
    draft = candidate(form="quiet", decline_reason="insufficient_evidence")
    monkeypatch.setattr(model, "muse", Mock(return_value=draft))
    result = model.write(writing())
    assert result["decline_reason"] == "insufficient_evidence"
    assert result["writer_form"] == "quiet" and result["outcome"] == "writer_declined"
    assert "reviewer" not in result and "text" not in result


def test_update_must_match_exact_existing_item(monkeypatch):
    for target in ("earlier", "elsewhere", None):
        monkeypatch.setattr(
            model,
            "muse",
            Mock(side_effect=[candidate(), verdict(outcome="material_update", existing=0)]),
        )
        result = model.write(writing(opportunity={"target": target}))
        assert ("text" in result) == (target == "earlier")


def test_review_cannot_use_assistant_as_proof(monkeypatch):
    monkeypatch.setattr(model, "muse", Mock(side_effect=[candidate(), verdict(evidence=[1])]))
    with pytest.raises(BriefRejection):
        model.write(writing(evidence=[{}, {"context_only": True}]))


def test_turn_and_assignment_provenance():
    assert worker.sources(
        [{"ref": "source:33"}, {"citations": [{"source_id": 33}, {"source_id": 40}]}]
    ) == [33, 40]
    assert worker.excerpt({"kind": "chat", "passages": []})["speaker"] == "owner"
    assert "speaker" not in worker.excerpt({"kind": "chat", "context_only": True, "passages": []})
    for refs, actor in [(["self"], "owner"), (["contact:7"], "other"), (["project:3"], "unknown")]:
        assert (
            worker.record_pin({"id": "task:55", "kind": "task", "subjects": refs})["assignee"]
            == actor
        )


def test_uncited_arrival_does_not_update_subject_or_retry(monkeypatch):
    arg = {"trigger": "arrival", "evidence": [{"subject": "task:1"}, {"incoming": True}]}
    monkeypatch.setattr(worker, "load", lambda *_: (arg, [], []))
    monkeypatch.setattr(model, "quick", lambda *_: {"vote": "review", "confidence": 0.9})
    monkeypatch.setattr(model, "muse", Mock(return_value=assessment()))
    result = worker.run({}, {"trigger_kind": "arrival", "payload": {}})
    assert result["skip"] and result["outcome"] == "uncited_arrival" and "actions" not in result


def test_exact_outgoing_copy_blocked_before_semantic_review(monkeypatch):
    draft = candidate()
    writer = Mock(return_value=draft)
    monkeypatch.setattr(model, "muse", writer)
    outgoing = {"kind": "message", "speaker": "owner", "text": "  " + draft.text.upper()}
    assert model.write(writing(evidence=[outgoing]))["outcome"] == "already_sent"
    writer.assert_called_once()


@pytest.mark.parametrize("form", ["brief", "message"])
def test_same_content_as_citation_is_quiet_without_delivery_metadata(monkeypatch, form):
    body = "Which entrance is accessible?"
    draft = candidate(
        form=form,
        summary="Access details",
        recipients=[] if form == "brief" else ["Alex"],
        text=body,
    )
    writer = Mock(return_value=draft)
    monkeypatch.setattr(model, "muse", writer)
    source = {"kind": "knowledge", "citations": [{"quote": "  " + body.upper()}]}
    assert model.write(writing(evidence=[source]))["outcome"] == "restatement"
    writer.assert_called_once()


@pytest.mark.parametrize(
    "value,expected",
    [
        ("restatement", "restatement"),
        ("uncertain", "unclear_benefit"),
        ("usable_preparation", "new"),
    ],
)
def test_open_question_is_independent_of_added_value(monkeypatch, value, expected):
    source = {"state": "open question", "title": "Is entry permitted at 9am tomorrow?"}
    draft = (
        candidate()
        if value != "usable_preparation"
        else candidate(
            form="checklist",
            recipients=[],
            text="- Confirm access time\n- Collect passes at reception",
        )
    )
    reviewer = Mock(
        side_effect=[
            draft,
            verdict(
                contribution=value,
                voice="owner" if draft.recipients else "private",
                audience="other" if draft.recipients else "private",
            ),
        ]
    )
    monkeypatch.setattr(model, "muse", reviewer)
    result = model.write(
        writing(evidence=[source, {"text": "Pick up visitor passes at reception."}])
    )
    assert result["outcome"] == expected
    assert reviewer.call_args.args[2]["evidence"][0] == source


def test_quiet_audit_is_blind_and_can_recover_misses(monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setenv("DECISION_MODEL_INTAKE_SKIP_THRESHOLD", ".8")
    smart = Mock(return_value=assessment())
    monkeypatch.setattr(model, "muse", smart)
    monkeypatch.setattr(model, "quick", Mock(return_value=intake_vote()))
    payload = {"trigger": "initial", "evidence": [{"title": "Private evidence"}]}
    assert model.assess(payload)["route"] == "decision"
    smart.assert_not_called()
    result = model.assess(payload, audit=True)
    assert result["route_reason"] == "quiet_audit" and result["note"] == "Updated"
    assert smart.call_args.args[-1] == payload and "vote" not in payload
    model.routing.log_intake(result, "initial", True)
    assert "outcome=note" in caplog.text and "Private evidence" not in caplog.text
    legacy = {"vote": "quiet", "confidence": 1, "route_reason": "quiet"}
    assert model.assess(payload, screened=legacy)["route"] == "smart"


@pytest.mark.parametrize("changes,outcome", [
    ({"relevant": False}, "irrelevant"),
    ({"note": "", "review_hours": 0}, "quiet"),
    ({"note": "", "review_hours": 4}, "followup"),
    ({"resolution": "open"}, "resolution"),
    ({"note": "The original plan changed."}, "note"),
    ({"opportunities": [{
        "action": "prepare", "title": "Compare options", "purpose": "Prepare a comparison",
        "target": None, "links": [], "query": "", "evidence": [0],
    }]}, "proposed"),
])
def test_shadow_keeps_independent_result(monkeypatch, changes, outcome):
    monkeypatch.delenv("DECISION_MODEL_INTAKE_SKIP_THRESHOLD", raising=False)
    monkeypatch.setattr(model, "quick", Mock(return_value=intake_vote()))
    monkeypatch.setattr(model, "muse", Mock(return_value=assessment(**changes)))
    result = model.assess({"trigger": "clock", "evidence": [{"title": "Upcoming"}]})
    assert result["route_reason"] == "shadow" and result["routing_outcome"] == outcome
    if outcome == "proposed":
        assert result["actions"][0]["action"] == "prepare"


def test_duplicate_skip_is_reversible_and_auditable(monkeypatch):
    vote = {
        "vote": "review",
        "confidence": 0.99,
        "axes": {
            "resolution": "unchanged",
            "value": "repeat",
            "owner": "owner",
            "duplicate": "duplicate",
        },
    }
    monkeypatch.setattr(model.routing, "inspect", lambda *_: vote)
    smart = Mock(side_effect=[candidate(), candidate(), verdict(), candidate(), verdict()])
    monkeypatch.setattr(model, "muse", smart)
    assert model.write(writing())["route"] == "decision"
    assert smart.call_count == 1
    assert model.write(writing(), audit=True)["outcome"] == "new"
    assert model.write(writing(work=[]))["outcome"] == "new"
    assert not model.routing.suppress_duplicate(
        vote, has_match=True, updating=True, requested=False
    )
    assert not model.routing.suppress_duplicate(
        vote, has_match=True, updating=False, requested=True
    )


def retirement(monkeypatch, *, proof=None, source="source:1", resolution="settled", **kwargs):
    op = {
        "action": "retire",
        "target": 0,
        "title": "Previous question",
        "purpose": "Answer received",
        "links": [],
        "query": "",
        "evidence": [0, 1],
    }
    decision = assessment(
        resolution=resolution,
        request_index=0,
        proof_index=1,
        evidence=[0, 1],
        opportunities=[op],
        **kwargs,
    )
    monkeypatch.setattr(model, "muse", Mock(return_value=decision))
    request = {
        "ref": "source:1",
        "kind": "message",
        "occurred_at": "2026-01-02T10:00:00Z",
        "speaker": "owner",
        "forwarded": False,
        "entity_id": "request",
    }
    reply = {
        **request,
        "ref": "source:2",
        "entity_id": "response",
        "speaker": "other participant",
        "occurred_at": "2026-01-03T10:00:00Z",
        **(proof or {}),
    }
    return model.assess(
        {
            "trigger": "manual",
            "evidence": [request, reply],
            "now": "2026-01-04T10:00:00Z",
            "work": [{"id": "old", "sources": [source]}],
        },
        force=True,
    )


@pytest.mark.parametrize(
    "proof",
    [
        {"ref": "source:1"},
        {"entity_id": "request"},
        {"occurred_at": ""},
        {"forwarded": True},
        {"occurred_at": "2026-01-01T10:00:00Z"},
        {"occurred_at": "2026-01-05T10:00:00Z"},
        {"ref": "project:1"},
        {"speaker": None},
    ],
)
def test_unproved_resolution_does_not_change_note_or_retire(monkeypatch, proof):
    result = retirement(monkeypatch, proof=proof)
    assert result["outcome"] == "unsupported_resolution"
    assert not result.get("actions") and not result.get("note")


def test_retire_only_the_matching_card_not_the_whole_project(monkeypatch):
    result = retirement(monkeypatch, value="none", owner="none")
    assert result["resolution_refs"] == ["source:1", "source:2"]
    assert result["actions"][0]["target"] == "old"
    assert not retirement(monkeypatch, source="source:3")["actions"]
    assert not retirement(monkeypatch, resolution="reopened")["actions"]


@pytest.mark.parametrize(
    "fields", [{"value": "repeat"}, {"value": "none"}, {"owner": "other"}, {"owner": "uncertain"}]
)
def test_update_without_repeating_evidence_or_preparing_for_someone_else(monkeypatch, fields):
    op = {
        "action": "prepare",
        "target": None,
        "title": "Ask again",
        "purpose": "Request information",
        "links": [],
        "query": "",
        "evidence": [0],
    }
    monkeypatch.setattr(model, "muse", Mock(return_value=assessment(opportunities=[op], **fields)))
    result = model.assess(
        {"trigger": "manual", "evidence": [{"text": "How is it validated?"}]}, True
    )
    assert result["note"] and not result["actions"]


def test_smart_timing_keeps_both_inputs_and_outputs_private(monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(model, "get_smart_model", lambda: "offline")
    monkeypatch.setattr(model, "request_limits", lambda: (100000, 5000))
    offline = Mock(return_value=assessment(reason="PRIVATE-RESULT").model_dump())
    monkeypatch.setattr(model, "call_llm_json", offline)
    model.muse(model.Assessment, model.PLAN, {"evidence": [{"text": "PRIVATE-SOURCE"}]})
    assert offline.call_args.kwargs["sensitive_payload"]
    assert "stage=smart operation=Assessment evidence=1" in caplog.text
    assert "PRIVATE-" not in caplog.text


def test_recovery_tracks_context_and_nested_citations_without_text():
    assert worker.recovery.references(
        [
            {"subject": "task:one", "citations": [{"source_id": 41, "quote": "private"}]},
            {"ref": "source:41", "title": "private"},
            {"ref": "context:77", "context_only": True, "text": "private"},
            {"url": "https://example.invalid/", "text": "private"},
        ]
    ) == {"task:one", "source:41", "context:77"}


def test_missing_owner_scope_cannot_quarantine_or_expose_data(monkeypatch, caplog):
    from fastapi import HTTPException

    cur = Mock()
    cur.fetchone.return_value = {"ok": False}
    check = Mock()
    monkeypatch.setattr(worker.recovery, "unavailable", check)
    with pytest.raises(HTTPException) as exc:
        worker.recovery.recover(cur, "private-trial", "feed")
    assert exc.value.status_code == 409
    check.assert_not_called()
    cur.execute.assert_called_once()
    assert "reason=owner_scope" in caplog.text and "private-trial" not in caplog.text


def test_recovery_logs_denial_categories_without_identifiers(monkeypatch, caplog):
    cur = Mock()
    cur.fetchone.return_value = {"ok": True, "stopped_at": None}
    cur.fetchall.return_value = []
    cur.rowcount = 0
    denied = [
        {
            "node_id": 923456,
            "source_id": 856789,
            "dependency": 765432,
            "kind": "message",
            "reason": "merged_message",
            "dependency_kind": "message",
        }
    ]
    monkeypatch.setattr(worker.recovery, "unavailable", lambda *_: denied)
    assert worker.recovery.recover(cur, "private-trial", "load")
    assert "stage=load reason=merged_message kind=message" in caplog.text
    assert "evidence_recovery stage=load invalid_inputs=1" in caplog.text
    for secret in ("private-trial", "923456", "856789", "765432"):
        assert secret not in caplog.text


def test_screen_retains_related_context_for_each_subject(monkeypatch):
    cur = Mock()
    rows = [{"id": n, "ref": f"knowledge:{n}"} for n in (1, 2)]
    cur.fetchall.return_value = rows
    monkeypatch.setattr(worker.store, "session", lambda *_, **kw: nullcontext(cur))
    monkeypatch.setattr(worker.store, "visible", Mock())
    monkeypatch.setattr(worker, "current_job", lambda *_: True)

    def inputs(cur, t, j, s):
        return (
            {
                "subject": s["ref"],
                "evidence": [{"subject": s["ref"]}, {"ref": f"source:{s['id']}"}],
                "work": [{"title": "Existing", "status": "dismissed"}],
            },
            [{"node_id": s["id"]}],
            [],
        )

    monkeypatch.setattr(worker, "context", inputs)
    vote = Mock(return_value=[{"route_reason": "quiet"}, {"route_reason": "review"}])
    monkeypatch.setattr(model, "screen", vote)
    job = {**rows[0], "payload": {}, "attempts": 0, "trigger_kind": "initial"}
    t = {"trial_id": 1, "owner_email": "owner@example.invalid"}
    result = worker.screen(t, job)
    assert len(result["packets"]) == 2
    assert result["input_refs"] == ["knowledge:1", "knowledge:2", "source:1", "source:2"]
    first, second = vote.call_args.args[0]
    assert second["subject"] == rows[1]["ref"] and first["evidence"][1]["ref"] == "source:1"
    assert first["work"][0]["status"] == "dismissed"
    for override in [{"attempts": 1}, {"payload": {"replay": 1}}, {"trigger_kind": "arrival"}]:
        assert worker.screen(t, {**job, **override}) is None
    vote.assert_called_once()


@pytest.mark.parametrize("form", ["prompt", "brief"])
def test_writer_preserves_complete_long_content_and_keeps_controller_limits(monkeypatch, form):
    summary = "Choose the later slot. " + "This is a longer observation. " * 22 + "Confirm it."
    body = "An entire section. " * 300 + "The final sentence."
    draft = candidate(form=form, summary=summary, text=body, recipients=[])
    review = verdict(audience="private", voice="private", contribution="usable_preparation")
    offline = Mock(side_effect=[draft.model_dump(), review.model_dump()])
    monkeypatch.setattr(model, "call_llm_json", offline)
    monkeypatch.setattr(model, "get_smart_model", lambda: "offline")
    monkeypatch.setattr(model, "request_limits", lambda: (100000, 9000))
    result = model.write(writing())
    assert result["text"] == (body or summary)
    assert result["presentation"]["summary"] == summary
    opts = offline.call_args_list[0].kwargs
    properties = opts["response_format"]["json_schema"]["schema"]["properties"]
    assert all("maxLength" not in properties[k] for k in ("title", "text", "summary"))
    assert properties["recipients"]["maxItems"] == 8
    assert set(properties["form"]["enum"]) == {"quiet", "brief", "checklist", "message", "prompt"}
    assert opts["max_tokens"] == 8192
    assert opts["system_prompt"].startswith(model.WRITE)


@pytest.mark.parametrize("field,limit", [("summary", 1000), ("text", 8000), ("title", 180)])
def test_overlong_writer_output_is_never_sliced_or_sent_to_review(monkeypatch, field, limit):
    offline = Mock(return_value={**candidate().model_dump(), field: "x" * (limit + 1)})
    monkeypatch.setattr(model, "call_llm_json", offline)
    monkeypatch.setattr(model, "get_smart_model", lambda: "offline")
    monkeypatch.setattr(model, "request_limits", lambda: (100000, 4000))
    result = model.write(writing())
    assert result["outcome"] == "incomplete" and "text" not in result
    assert offline.call_count == 2
    assert all(c.kwargs["max_tokens"] == 4000 for c in offline.call_args_list)


def test_token_exhaustion_retries_writer_once_and_reviews_complete_answer(monkeypatch):
    offline = Mock(side_effect=[model.LLMOutputExhaustedError(), candidate(), verdict()])
    monkeypatch.setattr(model, "muse", offline)
    assert model.write(writing())["text"] == candidate().text
    assert [c.args[0] for c in offline.call_args_list] == [model.Artifact, model.Artifact, model.Review]


def test_worker_load_validates_snapshot_without_trial_lock(monkeypatch):
    cur = Mock()
    cur.fetchone.return_value = {"version": 1}
    session = Mock(return_value=nullcontext(cur))
    monkeypatch.setattr(worker.store, "session", session)
    monkeypatch.setattr(worker.recovery, "check_scope", Mock())
    monkeypatch.setattr(worker.recovery, "unavailable", Mock(return_value=[{"node_id": 2}]))
    trial = {"trial_id": 3, "owner_email": "owner", "lease_token": "lease", "version": 1}
    with pytest.raises(worker.InputsUnavailable):
        worker.load(trial, {"ref": "r", "trigger_kind": "initial", "payload": {}})
    session.assert_called_once_with("owner", snapshot=True)
    assert "UPDATE" not in cur.execute.call_args.args[0]
    worker.locked(cur, trial)
    sql = cur.execute.call_args.args[0]
    assert "FOR NO KEY UPDATE" in sql and "lease_token" in sql and "clock_timestamp()" in sql


def test_feedback_reads_do_not_lock_trial_and_controls_recheck_racing_changes(monkeypatch):
    store = worker.store
    cur = Mock()
    row = {"version": 1, "lease_token": None, "retry_at": 1}
    trial = Mock(return_value=row)
    recover = Mock()
    monkeypatch.setattr(store, "trial", trial)
    monkeypatch.setattr(store.recovery, "check_scope", Mock())
    monkeypatch.setattr(store.recovery, "unavailable", Mock(return_value=[]))
    monkeypatch.setattr(store.recovery, "recover", recover)
    store.check_trial(cur, "owner", "trial")
    trial.assert_called_once_with(cur, "owner", "trial", lock=False)
    store.check_trial(cur, "owner", "trial", mutation=True)
    recover.assert_not_called()
    trial.side_effect = [row, {**row, "retry_at": 2}]
    store.check_trial(cur, "owner", "trial", mutation=True)
    recover.assert_called_once_with(cur, "trial", "control")

def test_changed_batch_context_does_not_grade_a_stale_vote(monkeypatch):
    arg = {"trigger": "initial", "evidence": [{"subject": "topic:1", "kind": "topic"}], "work": []}
    vote = model.routing.intake_policy(intake_vote())
    payload = {"screened": True, "screen_vote": vote, "screen_key": worker.screen_key(arg)}
    job = {"id": 13, "trigger_kind": "initial", "ref": "topic:1", "payload": payload}
    monkeypatch.setattr(worker, "load", lambda *_: (arg, [], []))
    monkeypatch.setattr(model, "muse", Mock(return_value=assessment()))
    assert worker.run({}, job)["route_reason"] == "shadow"
    arg["work"].append({"title": "New preparation"})
    result = worker.run({}, job)
    assert result["route"] == "smart" and "intake_threshold" not in result


def work_request(action="prepare", **kw):
    return writing(opportunity={"action": action, "target": None, "purpose": "Produce a prompt"}, **kw)


def private_verdict(**kw):
    return verdict(voice="private", audience="private", contribution="usable_preparation", **kw)


def test_an_offer_is_repaired_into_copyable_work(monkeypatch, caplog):
    caplog.set_level("INFO")
    offer = candidate(form="offer_checklist", recipients=[], text="")
    ready = candidate(form="prompt", recipients=[], text="PRIVATE: compare A and B against the stated requirements.")
    smart = Mock(side_effect=[offer, ready, private_verdict()])
    monkeypatch.setattr(model, "muse", smart)
    result = model.write(work_request())
    assert result["text"] == ready.text
    assert result["attempt_history"] == [
        {"form": "offer_checklist", "outcome": "missing_deliverable"},
        {"form": "prompt", "outcome": "new"},
    ]
    assert "revision" in smart.call_args_list[1].args[2]
    assert "stage=repair" in caplog.text and "PRIVATE" not in caplog.text


def test_reviewer_does_not_pass_task_disguised_as_preparation(monkeypatch):
    draft = candidate(form="brief", recipients=[], text="Make a comparison.")
    review = verdict(audience="private", voice="private", contribution="new_step")
    smart = Mock(side_effect=[draft, review, draft, review])
    monkeypatch.setattr(model, "muse", smart)
    result = model.write(work_request())
    assert result["outcome"] == "missing_deliverable" and result["saved"] is False
    assert smart.call_count == 4


@pytest.mark.parametrize("action,form", [("task", "task_update"), ("decision", "decision")])
def test_private_task_or_decision_requires_a_complete_distinct_card(monkeypatch, action, form):
    draft = candidate(form=form, text="Use option B because it fits the approved size.", recipients=[])
    task = {"kind": "task", "subject": "task:x", "assignee": "owner"}
    monkeypatch.setattr(model, "muse", Mock(side_effect=[draft, private_verdict()]))
    result = model.write(work_request(action, evidence=[task]))
    assert result["presentation"]["form"] == form and result["basis"] == [task]
    if action == "task":
        task["assignee"] = "other"
        assert model.evaluate_draft(work_request(action, evidence=[task]), draft, False)["outcome"] == "wrong_task_target"


def search_arg(**kw):
    return {
        "body": "Public release changes", "owner_names": ["Sample Owner"],
        "purpose": "PRIVATE upgrade analysis", "correction": "", "now": "2027-01-03",
        "kind": "research", "seen": [], "packets": [], "investigation_counts": {},
        "evidence": [{"subject": "project:test"}], **kw,
    }


@pytest.mark.parametrize("query", [
    "private@example.invalid", "Sample Owner", "https://example.invalid/path?secret=123",
    "phone 1234567890", "＋12345678900", "city\naddress", "ＰＲＩＶＡＴＥ＠example.invalid",
])
def test_unsafe_queries_never_leave_the_controller(monkeypatch, query):
    monkeypatch.setattr(model, "muse", Mock(side_effect=AssertionError))
    monkeypatch.setattr(news_feeds, "trial_search", Mock(side_effect=AssertionError))
    result = worker.search_public({}, search_arg(body=query))
    assert result["guard"] == "private" and result["outcome"] == "blocked"


@pytest.mark.parametrize("reason", ["private", "unsupported_location", "uncertain", "inactive_dependency", "already_answered"])
def test_failed_disclosure_check_never_dispatches(monkeypatch, reason):
    monkeypatch.setattr(model, "muse", Mock(return_value=worker.research.SearchCheck(verdict=reason)))
    monkeypatch.setattr(news_feeds, "trial_search", Mock(side_effect=AssertionError))
    result = worker.search_public({}, search_arg())
    assert result["outcome"] == "blocked" and result["guard"] == reason


@pytest.mark.parametrize("mode", ["reserved", "cached", "budget", "changed"])
def test_search_validates_lease_reserves_and_releases_before_io(monkeypatch, mode, caplog):
    from contextlib import contextmanager

    caplog.set_level("INFO")
    open_db = False

    @contextmanager
    def session(owner):
        nonlocal open_db
        assert owner == "owner"
        open_db = True
        yield Mock()
        open_db = False

    def send(query, *, monitor):
        assert not open_db and not monitor and query == "Public release changes"
        return [{"url": "https://example.invalid", "title": "Release", "summary": "New",
                 "page": "Private marker " * 300}]

    monkeypatch.setattr(model, "muse", Mock(return_value=worker.research.SearchCheck(verdict="public_gap")))
    monkeypatch.setattr(worker.store, "session", session)
    monkeypatch.setattr(worker, "locked", Mock(return_value={"version": 1 if mode == "changed" else 2}))
    hit = {"url": "https://example.invalid", "title": "Release", "text": "New"}
    reserve = Mock(return_value=(mode, [hit] if mode == "cached" else None))
    monkeypatch.setattr(worker.research, "reserve", reserve)
    provider = Mock(side_effect=send)
    monkeypatch.setattr(news_feeds, "trial_search", provider)
    result = worker.search_public({"trial_id": 1, "version": 2, "owner_email": "owner"}, search_arg())
    assert result["outcome"] == {"reserved": "searched", "changed": "superseded"}.get(mode, mode)
    assert provider.call_count == (mode == "reserved")
    assert reserve.call_count == (mode != "changed")
    if mode == "reserved":
        assert len(result["stories"][0]["page"]) == 2600
    assert "PRIVATE" not in caplog.text and "Private marker" not in caplog.text


def test_monitor_web_tracks_changed_content_at_same_url(monkeypatch):
    article = {"title": "Stable", "url": "https://example.invalid", "page": "First", "summary": "Stable"}
    provider = Mock(return_value=[article])
    monkeypatch.setattr(news_feeds, "trial_search", provider)
    request = search_arg(kind="monitor", presentation={"channel": "web"})
    first = worker.discover(request)
    provider.assert_called_once_with(request["body"], monitor=False)
    request["seen"] = first["keys"]
    assert not worker.discover(request)["stories"]
    article["page"] = "Second"
    assert worker.discover(request)["found"] == 1


@pytest.mark.parametrize("internal", [False, True])
def test_findings_carry_the_goal_and_calls_without_chaining_searches(monkeypatch, internal):
    cur = Mock()
    row = {"kind": "research", "basis": [{"subject": "project:x"}], "presentation": {}}
    cur.fetchone.return_value = row
    job = {"trial_id": 1, "payload": {"id": "a", "version": 1}, "ref": "project:x",
           "input_refs": ["task:a"], "model_calls": [{"stage": "manual"}, {"stage": "search"}]}
    stories = [] if internal else [{"url": "https://example.invalid", "title": "Release"}]
    result = {"guard": "already_answered" if internal else "public_gap",
              "outcome": "blocked" if internal else "searched", "stories": stories,
              "purpose": "Compare options", "query": "release"}
    enqueue = Mock()
    monkeypatch.setattr(worker.store, "enqueue", enqueue)
    worker.save_search(cur, job, result)
    _, _, ref, kind, payload = enqueue.call_args.args
    assert payload["investigation"]["purpose"] == "Compare options"
    assert enqueue.call_args.kwargs == {"input_refs": ["task:a"], "calls": job["model_calls"]}
    assert kind == ("investigation" if internal else "discovery")
    evidence = [*row["basis"], *[dict(x, discovery=True) for x in stories]]
    actions = [
        model.Opportunity(action=action, title="analysis", purpose="produce brief",
                          target=None, links=[], evidence=[0], query=query)
        for action, query in [("monitor", "additional search"), ("prepare", "")]
    ]
    indexes = list(range(len(evidence)))
    plan = assessment(evidence=indexes, opportunities=actions)
    draft = candidate(form="brief", text="Use the new supported option.", recipients=[], evidence=indexes)
    monkeypatch.setattr(model, "muse", Mock(side_effect=[plan, draft, private_verdict()]))
    request = {"trigger": kind, "subject": ref, "work": [], "evidence": evidence}
    op, = model.assess(request, force=True)["actions"]
    assert op["action"] == "prepare" and op["basis"] == evidence
    assert model.write({**request, "opportunity": op})["text"] == draft.text


def test_no_public_claim_without_public_and_private_citations(monkeypatch):
    draft = candidate(form="brief", text="Adopt the new option.", recipients=[], evidence=[0])
    monkeypatch.setattr(model, "muse", Mock(return_value=draft))
    result = model.write(work_request(trigger="discovery", subject="project:x", evidence=[
        {"subject": "project:x"}, {"url": "https://example.invalid", "discovery": True},
    ]))
    assert result["outcome"] == "missing_research_basis" and not result["saved"]


def test_stopped_or_redirected_research_cannot_publish_a_stale_result(monkeypatch):
    cur, enqueue = Mock(), Mock()
    cur.fetchone.return_value = None
    monkeypatch.setattr(worker.store, "enqueue", enqueue)
    job = {"trial_id": 1, "payload": {"id": "a", "version": 1}, "ref": "project:x",
           "input_refs": [], "model_calls": []}
    result = worker.save_search(cur, job, {
        "guard": "public_gap", "outcome": "searched", "stories": [{"text": "old"}],
    })
    sql, args = cur.execute.call_args.args
    assert "AND version=%s AND status='approved' AND NOT withheld" in sql and args[-1] == 1
    assert result["outcome"] == "superseded"
    enqueue.assert_not_called()


@pytest.mark.parametrize("kind", ["discovery", "write"])
def test_query_change_invalidates_pending_discovery_and_derivative_writes(monkeypatch, kind):
    cur = Mock()
    cur.fetchone.side_effect = [{"active": True, "note": {}}, None]
    monkeypatch.setattr(worker.store, "session", Mock(return_value=nullcontext(cur)))
    monkeypatch.setattr(worker.store, "visible", Mock())
    monkeypatch.setattr(worker, "current_job", Mock(return_value=True))
    origin = {"investigation": {"id": "a", "generation": "2"}}
    payload = origin if kind == "discovery" else {"request": origin}
    trial = {"trial_id": 1, "owner_email": "owner"}
    job = {"ref": "project:x", "trigger_kind": kind, "payload": payload}
    assert worker.load(trial, job) is None
    sql, args = cur.execute.call_args.args
    assert "generation" in sql and args[-1] == "2"


def test_research_allowance_default_and_override(monkeypatch):
    monkeypatch.delenv("PROACTIVE_SEARCHES_PER_DAY", raising=False)
    assert worker.research.allowance() == 100
    monkeypatch.setenv("PROACTIVE_SEARCHES_PER_DAY", "20")
    assert worker.research.allowance() == 20


def test_research_allowance_fails_closed_and_hit_does_not_spend(monkeypatch):
    cur = Mock()
    cur.fetchone.return_value = {"stories": []}
    assert worker.research.reserve(cur, "trial", "key") == ("cached", [])
    cur.execute.assert_called_once()
    cur.fetchone.return_value = None
    cur.rowcount = 0
    monkeypatch.setenv("PROACTIVE_SEARCHES_PER_DAY", "oops")
    assert worker.research.reserve(cur, "trial", "key") == ("budget", None)
    assert cur.execute.call_args.args[1][-1] == 0


def test_private_search_reads_page_excerpts_without_forwarding_context(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    monkeypatch.setattr(news_feeds, "_tavily_keys", lambda: ["test"])
    result = {"title": "Release", "url": "https://example.invalid", "raw_content": "PRIVATE marker"}
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"results": [result]}))
    monkeypatch.setattr(news_feeds.requests, "post", post)
    response = worker.discover(search_arg())
    assert response["pages"] == 1 and response["stories"][0]["page"] == "PRIVATE marker"
    body = post.call_args.kwargs["json"]
    assert body["include_raw_content"] is True and "PRIVATE" not in str(body)
    assert "PRIVATE" not in caplog.text and "Public release changes" not in caplog.text
