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
    arrival = {"arrival_id": 1}

    def review(projects, hints, packet, context):
        assert len(hints) <= worker.model.REVIEW_BATCH_SIZE
        assert packet is ARRIVAL
        batches.extend(hints)
        return {ident: {**projects[ident], "updated": True} for ident in hints}, hints

    monkeypatch.setattr(worker, "claim", lambda: job)
    monkeypatch.setattr(
        worker, "next_arrival", lambda *_args, **_kwargs: (True, arrival, ARRIVAL, [])
    )
    monkeypatch.setattr(worker, "extend_lease", lambda _: True)
    monkeypatch.setattr(worker, "finish", lambda _, **kw: saved.append(kw))
    monkeypatch.setattr(worker.evidence, "candidates", lambda *_: {ident: {} for ident in ids})
    monkeypatch.setattr(worker.model, "review", review)

    assert worker.process_once()
    assert batches == ids
    assert len(saved) == 1
    assert list(saved[0]["review"]["projects"]) == ids
    assert all(project["updated"] for project in saved[0]["state"]["projects"].values())
