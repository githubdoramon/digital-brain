from copy import deepcopy

import pytest

from project_brief_model import Change, Citation, Impact, apply

ARRIVAL = {
    "ref": "source:7",
    "kind": "chat",
    "source_id": 7,
    "entity_id": "turn-7",
    "passages": ["Use the printed map instead."],
}
TASK = {
    "ref": "task:map",
    "kind": "task",
    "title": "Send the digital map",
    "status": "pending",
    "editable": True,
    "passages": ["Send the digital map"],
}
PROJECT = {
    "baseline": [TASK],
    "items": {
        "item": {
            "id": "item",
            "state": "open",
            "pinned": True,
            "text": "My map note",
            "section": "current",
            "evidence": [],
        },
    },
    "drafts": {},
    "records": {},
}


def change(action, target=None, before=None, text="Send the printed map", citation=None):
    return Change(
        action=action,
        target=target,
        before=before,
        section=None,
        title="Map",
        text=text,
        evidence=[citation or Citation(ref="source:7", quote="Use the printed map instead.")],
    )


def impact(*changes):
    return Impact(project_id="map", relevant=True, reason="Map decision", changes=list(changes))


def test_preview_preserves_pinned_item_and_keeps_real_record_as_baseline():
    project, changes = apply(
        PROJECT,
        impact(change("revise_item", "item"), change("revise_task", "task:map", TASK["title"])),
        ARRIVAL,
        [],
    )
    assert project["items"]["item"]["text"] == "My map note"
    assert changes[0]["action"] == "kept_item"
    assert changes[1]["before"] == TASK["title"]
    assert project["records"]["task:map"]["description"] == "Send the printed map"
    assert project["baseline"][0]["title"] == "Send the digital map"
    assert not PROJECT["records"]


def test_later_preview_preserves_completed_task():
    project, _ = apply(PROJECT, impact(change("complete_task", "task:map")), ARRIVAL, [])
    updated, changes = apply(
        project, impact(change("revise_task", "task:map", TASK["title"])), ARRIVAL, []
    )
    assert updated["records"]["task:map"]["status"] == "completed"
    assert changes[0]["action"] == "kept_record"


def test_missing_authority_preserves_original_record_and_prepares_handoff():
    project = deepcopy(PROJECT)
    project["baseline"][0]["editable"] = False
    result, changes = apply(project, impact(change("complete_task", "task:map")), ARRIVAL, [])
    assert not result["records"]
    assert changes[0]["action"] == "handoff"


def test_rejects_assistant_quote_as_evidence():
    assistant = {
        "ref": "context:6",
        "kind": "assistant_context",
        "context_only": True,
        "passages": ["I suggest a printed map."],
    }
    proposal = change(
        "prepare_draft", citation=Citation(ref="context:6", quote="I suggest a printed map.")
    )
    with pytest.raises(ValueError, match="Context is not evidence"):
        apply(PROJECT, impact(proposal), ARRIVAL, [assistant])


def test_rejects_unverified_quotes():
    proposal = change(
        "prepare_draft", citation=Citation(ref="source:7", quote="I sent the printed map.")
    )
    with pytest.raises(ValueError, match="Invalid brief evidence"):
        apply(PROJECT, impact(proposal), ARRIVAL, [])


def test_trial_reviews_more_projects_than_one_model_request(monkeypatch):
    import project_brief_trials as worker
    from routes.project_brief_trials import StartTrial

    ids = [f"project-{index}" for index in range(7)]
    assert StartTrial(project_ids=ids).project_ids == ids
    projects = {ident: {"id": ident, "generated": True} for ident in ids}
    job = {"state": {"projects": projects}}
    batches = []
    saved = []
    arrival = {
        "arrival_id": 1,
        "in_baseline": False,
        "failure_reason": None,
        "replay": False,
        "superseded": False,
    }

    def review(projects, hints, packet, context, **kwargs):
        assert len(hints) <= worker.model.REVIEW_BATCH_SIZE
        assert packet is ARRIVAL
        batches.extend(hints)
        return {ident: {**projects[ident], "updated": True} for ident in hints}, hints

    monkeypatch.setattr(worker, "claim", lambda: job)
    monkeypatch.setattr(worker, "next_arrival", lambda *_args, **_kwargs: (True, arrival))
    monkeypatch.setattr(worker, "arrival_inputs", lambda *_: (ARRIVAL, []))
    monkeypatch.setattr(worker, "extend_lease", lambda _: True)
    monkeypatch.setattr(worker, "finish", lambda _, **kw: saved.append(kw))
    monkeypatch.setattr(worker.evidence, "candidates", lambda *_: {ident: {} for ident in ids})
    monkeypatch.setattr(worker.model, "review", review)

    assert worker.process_once()
    assert batches == ids
    assert len(saved) == 1
    assert list(saved[0]["review"]["projects"]) == ids
    assert all(project["updated"] for project in saved[0]["state"]["projects"].values())


@pytest.mark.parametrize(
    ("basis", "cite_task", "expected"),
    [
        ("scheduling_only", True, False),
        ("project_work", False, False),
        ("project_work", True, True),
    ],
)
def test_unlinked_event_needs_project_work_and_corroboration(
    monkeypatch, basis, cite_task, expected
):
    import project_brief_model as model

    event = {**ARRIVAL, "kind": "event"}
    evidence = [Citation(ref=event["ref"], quote=event["passages"][0])]
    if cite_task:
        evidence.append(Citation(ref=TASK["ref"], quote=TASK["title"]))
    draft = change("prepare_draft").model_dump() | {"evidence": evidence}

    def answer(schema, system, payload):
        return schema.model_validate(
            {
                "projects": [
                    {
                        "project_id": "map",
                        "relevant": True,
                        "reason": "Pilot meeting",
                        "work_connection": basis,
                        "project_evidence": {"ref": TASK["ref"], "quote": TASK["title"]}
                        if cite_task
                        else None,
                        "changes": [draft],
                    }
                ]
            }
        )

    monkeypatch.setattr(model, "ask_model", answer)
    result, reviews = model.review(
        {"map": {**PROJECT, "title": "Map pilot"}}, {"map": {"linked": False}}, event, []
    )
    assert bool(result["map"]["drafts"]) == expected
    assert bool(reviews["map"]["changes"]) == expected


def test_response_schema_matches_brief_text_limit_and_allows_long_drafts():
    from pydantic import ValidationError

    import project_brief_model as model

    proposal = change("add_item", text="x" * 501).model_dump()
    data = {"project_id": "map", "relevant": True, "reason": "Pilot", "changes": [proposal]}
    with pytest.raises(ValidationError) as err:
        model.Review.model_validate({"projects": [data]})
    detail = model.rejection_detail(err.value)
    assert "string_too_long" in detail and "text" in detail and "xxx" not in detail
    proposal["action"] = "prepare_draft"
    assert model.Review.model_validate({"projects": [data]}).projects[0].changes


def test_schema_diagnostics_do_not_export_unknown_keys_or_input_values():
    from pydantic import ValidationError

    import project_brief_model as model

    with pytest.raises(ValidationError) as err:
        model.Review.model_validate({"projects": [], "private-field": "private-value"})
    assert model.rejection_detail(err.value) == "Invalid response at root (extra_forbidden)"


def test_wire_schema_requires_an_assessment_for_every_candidate(monkeypatch):
    from jsonschema import Draft202012Validator

    import project_brief_model as model

    def capture(prompt, *, response_format, **kwargs):
        schema = response_format["json_schema"]["schema"]
        validator = Draft202012Validator(schema)
        quiet = {"project_id": "map", "relevant": False, "reason": "No connection", "changes": []}
        assert not validator.is_valid({"projects": []})
        assert not validator.is_valid({"projects": [quiet | {"project_id": "other"}]})
        assert validator.is_valid({"projects": [quiet]})
        return {"projects": [quiet]}

    monkeypatch.setattr(model, "request_limits", lambda: (100000, 6000))
    monkeypatch.setattr(model, "get_smart_model", lambda: "test")
    monkeypatch.setattr(model, "input_estimate", lambda *_: 100)
    monkeypatch.setattr(model, "call_llm_json", capture)
    model.review({"map": {**PROJECT, "title": "Map"}}, {"map": {}}, ARRIVAL, [])


def test_calendar_routing_uses_occurrence_links_and_independent_project_work():
    from project_brief_evidence import candidates

    projects = {
        ident: {
            "title": ident, "routing": [ident], "links": [], "items": {},
            "baseline": [{"kind": "task", "title": task}],
        }
        for ident, task in (("aurora", "Prepare tester onboarding"), ("atlas", "Approve invoices"))
    }
    event = {"kind": "event", "entity_id": "occurrence", "title": "Booking",
             "passages": ["Booking", "Attendees: aurora@example.test"], "routing_text": "Booking",
             "linked_projects": []}
    # A previous calendar-only guess must not keep pulling unrelated events into a project.
    projects["atlas"]["items"]["noise"] = {
        "text": "Booking cancelled", "state": "open",
        "evidence": [{"kind": "event", "entity_id": "occurrence", "source_id": 5}],
    }
    assert not candidates(projects, event, [])
    event["routing_text"] = "Discuss tester onboarding"
    assert set(candidates(projects, event, [])) == {"aurora"}
    event["linked_projects"] = ["atlas"]
    assert set(candidates(projects, event, [])) == {"aurora", "atlas"}
    previous = {**event}
    event["routing_text"] = "Cancelled"
    assert set(candidates(projects, event, [previous])) == {"aurora", "atlas"}


def test_deferred_brief_keeps_turn_across_empty_retry_poll(monkeypatch):
    import project_brief_trials as worker

    gate = worker.llm_admission
    endpoint = "https://fixture.invalid"
    monkeypatch.setenv("LLM_BASE_URL", endpoint)
    monkeypatch.setattr(gate, "_STATES", {})
    job = {"state": {"projects": {"map": {"id": "map", "generated": False}}}}
    claims = iter([job, None, job])
    saved = []
    monkeypatch.setattr(worker, "claim", lambda: next(claims))
    monkeypatch.setattr(worker, "next_arrival", lambda *a, **kw: (True, None))
    monkeypatch.setattr(worker, "finish", lambda _, **kw: saved.append(kw))

    def generate(project):
        with gate.request_slot(endpoint):
            return {**project, "generated": True}

    monkeypatch.setattr(worker.model, "generate", generate)
    with gate.background_work("knowledge"), gate.request_slot(endpoint):
        assert worker.process_once()
        assert saved == [{"defer_seconds": 5}]
        assert not worker.process_once()
        with gate.background_work("summaries"):
            assert not gate.background_ready()
    assert gate.status()[0]["waiting_order"] == ["project_briefs", "summaries"]
    assert worker.process_once()
    assert saved[-1]["state"]["projects"]["map"]["generated"]
    assert gate.status()[0]["waiting_order"] == ["summaries"]


def test_model_selects_spans_and_controller_restores_exact_evidence(monkeypatch):
    import json

    from jsonschema import Draft202012Validator

    import project_brief_model as model

    original = "A" * 410 + " —  spaced   punctuation!"
    packet = {**ARRIVAL, "passages": [original]}
    prior = deepcopy(packet)

    def answer(prompt, *, response_format, **kwargs):
        wire = json.loads(prompt)
        spans = wire["arrival"]["spans"]
        assert len(spans) == 2 and "spans" not in wire["preceding_context"][0]
        validator = Draft202012Validator(response_format["json_schema"]["schema"])
        result = {"projects": [impact(change("ask")).model_dump()]}
        item = result["projects"][0]["changes"][0]
        assert not validator.is_valid(result)
        item["evidence"] = [spans[1]["span_id"]]
        assert validator.is_valid(result)
        return result

    monkeypatch.setattr(model, "request_limits", lambda: (100000, 6000))
    monkeypatch.setattr(model, "get_smart_model", lambda: "test")
    monkeypatch.setattr(model, "call_llm_json", answer)
    _, reviews = model.review({"map": {**PROJECT, "title": "Map"}}, {"map": {}}, packet,
                              [{**TASK, "context_only": True, "ref": "private"}])
    pin = reviews["map"]["changes"][0]["evidence"][0]
    assert pin["quote"] == original[400:] and pin["ref"] == packet["ref"]
    assert packet == prior


@pytest.mark.parametrize("index", [-1, True, 1, "0", {"ref": "made-up"}])
def test_span_selection_fails_closed(index):
    import project_brief_model as model

    with pytest.raises(model.BriefRejection, match="unknown span"):
        model._expand_brief_spans({"items": [{"evidence": [index]}]}, [{"ref": "source:7", "quote": "ok"}])


def test_generation_and_calendar_expand_selected_pins():
    import project_brief_model as model

    wire, citations = model._brief_spans({"evidence": [TASK]})
    assert wire["evidence"][0]["spans"][0]["text"] == TASK["passages"][0]
    assert model._expand_brief_spans({"items": [{"evidence": [0]}]}, citations)["items"][0]["evidence"] == citations
    wire, citations = model._brief_spans({"projects": [{"items": [{"evidence": citations}]}]})
    expanded = model._expand_brief_spans({"projects": [{"project_evidence": 0, "changes": []}]}, citations)
    assert expanded["projects"][0]["project_evidence"] == {"ref": TASK["ref"], "quote": TASK["passages"][0]}


@pytest.mark.parametrize(
    "connection,anchor,accepted",
    [
        ("different_project", "task:map", False),
        ("uncertain", "task:map", False),
        ("named_project", "source:7", False),
        ("specific_work", "task:map", True),
    ],
)
def test_message_requires_independent_project_evidence(monkeypatch, connection, anchor, accepted):
    import project_brief_model as model

    packet = {
        **ARRIVAL,
        "kind": "message",
        "alternatives": [{"project_id": "other", "title": "Other"}],
    }

    def respond(schema, system, payload):
        assert schema is model.MessageReview
        assert payload["other_ongoing_projects"] == packet["alternatives"]
        return schema(
            projects=[
                model.MessageImpact(
                    project_id="map",
                    connection=connection,
                    relevant=True,
                    reason="Review",
                    changes=[],
                    project_evidence=Citation(ref=anchor, quote=TASK["title"]),
                    message_evidence=Citation(ref=packet["ref"], quote=packet["passages"][0]),
                )
            ]
        )

    monkeypatch.setattr(model, "ask_model", respond)
    _, reviews = model.review(
        {"map": {**PROJECT, "title": "Map"}}, {"map": {"known_source": True}}, packet, []
    )
    assert reviews["map"]["relevant"] is accepted
    assert bool(reviews["map"].get("project_evidence")) is accepted


def test_generated_text_cannot_expand_its_own_message_routing():
    import project_brief_evidence as evidence

    message = {**ARRIVAL, "kind": "message", "title": "Notes", "container": "thread"}
    project = {
        **PROJECT,
        "routing": [],
        "links": [],
        "baseline": [],
        "items": {"guess": {"text": message["passages"][0], "evidence": [message]}},
    }
    assert evidence.candidates({"map": project}, message, []) == {}
