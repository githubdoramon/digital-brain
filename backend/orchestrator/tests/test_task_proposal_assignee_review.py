from unittest.mock import Mock

import pytest

import graph_tasks


def test_explicit_assignee_confirmation_allows_review_without_forging_model_review(monkeypatch):
    cur = Mock()
    row = {
        "kind": "task",
        "proposal_id": "proposal",
        "payload": {"statement": "Send the photo", "assignee_kind": "contact", "assignee_ref": "person"},
        "evidence": [{"source_id": "source"}],
        "work_reviewed_at": None,
    }
    monkeypatch.setattr(graph_tasks, "begin", lambda *args: (1, "digest", None, None, None))
    monkeypatch.setattr(graph_tasks, "native_node", lambda *args: 10)
    monkeypatch.setattr(graph_tasks, "readable", lambda *args: True)
    monkeypatch.setattr(graph_tasks, "target_node", lambda *args: 20)
    monkeypatch.setattr(graph_tasks, "new_task", lambda *args: 30)
    assign = Mock(return_value={})
    monkeypatch.setattr(graph_tasks, "assign", assign)
    monkeypatch.setattr(graph_tasks, "finish", Mock())

    with pytest.raises(graph_tasks.TaskConflict, match="assignee_requires_review"):
        graph_tasks.accept_proposal(cur, "owner", row, "task")
    graph_tasks.accept_proposal(cur, "owner", row, "task", assignee_confirmed=True)
    assign.assert_called_once_with(cur, 30, 20, None, "proposal", row["evidence"])
    assert "work_basis" not in row["payload"]


def test_confirmation_does_not_allow_missing_evidence():
    with pytest.raises(graph_tasks.TaskConflict, match="source_changed"):
        graph_tasks.accept_proposal(
            Mock(), "owner", {"kind": "task", "payload": {}, "evidence": []}, "task",
            assignee_confirmed=True,
        )
