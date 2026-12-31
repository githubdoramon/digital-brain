"""Anonymous controller cases. No provider, account or browser needed."""

from unittest.mock import Mock

import pytest

import news_feeds
import proactive_model as model
import proactive_worker as worker
from project_brief_model import BriefRejection


def assessment(**args):
    return model.Assessment.model_validate(
        {
            "relevant": True,
            "note": "Updated",
            "reason": "New evidence",
            "opportunities": [],
            "review_hours": 12,
            "evidence": [0],
            **args,
        }
    )


@pytest.mark.parametrize(
    "vote,score,escalate",
    [
        ("quiet", 0.99, False),
        ("quiet", 0.6, True),
        ("review", 0.99, True),
        ("uncertain", 1, True),
        ("unresolved", 0, True),
    ],
)
def test_routing(monkeypatch, vote, score, escalate):
    monkeypatch.setattr(model, "quick", Mock(return_value={"vote": vote, "confidence": score}))
    smart = Mock(return_value=assessment())
    monkeypatch.setattr(model, "muse", smart)
    result = model.assess({"trigger": "clock", "evidence": [{"title": "Upcoming"}]})
    assert smart.called == escalate
    assert result["route"] == ("smart" if escalate else "decision")
    model.assess({"trigger": "manual", "evidence": [{}]}, True)
    assert smart.called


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


def test_screen_only_confident_quiet_rows(monkeypatch):
    from decision_adapter import DecisionResult

    monkeypatch.setattr(model.decisions, "adapter", lambda: object())
    monkeypatch.setattr(
        model.decisions,
        "typed",
        Mock(
            return_value=DecisionResult(
                answers={"0": "quiet", "1": "quiet", "2": "uncertain", "3": "review", "4": "quiet"},
                provider="openchoice",
                scores={"0": 0.97, "1": 0.75, "2": 0.99, "3": 0.99},
            )
        ),
    )
    assert model.screen([{}] * 5) == {0: 0.97}
