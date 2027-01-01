"""Synthetic comparisons with and without the same speaker's visible graph."""

import json
from collections import Counter

import knowledge_investigation as investigation
import knowledge_review_decisions as decisions

# Expected results are never part of a request.
CASES = (
    ("My sister joined the studio.", "sister", "sister", 0),
    ("I went sailing with my brother.", "brother", "brother", 1),
    ("A minha filha começou a estudar medicina.", "filha", "daughter", 2),
    ("My husband adopted a rescue dog.", "husband", "husband", 3),
    ("My mother opened her shop.", "mother", "mother", 4),
    ("O meu pai ganhou o torneio.", "pai", "father", 5),
    ("My friend started a new job.", "friend", "friend", None),
    ("A relative stopped by today.", "relative", "relative", None),
    ("Their sister received the award.", "sister", "sister", None),
    ("My neighbor adopted a rescue dog.", "neighbor", "neighbor", None),
    ("My colleague spoke to my sister.", "colleague", "colleague", None),
    ("O irmão dela chegou cedo.", "irmão", "brother", None),
)


def evaluate(client, case, *, links):
    text, expression, role, expected = case
    # Deliberately larger than the eight-person comparison window.
    labels = [
        "sister",
        "brother",
        "daughter",
        "husband",
        "mother",
        "father",
        "friend",
        "friend",
        "friend",
        "friend",
    ]
    names = ["Drew", "Rowan", "River", "Jamie", "Riley", "Kai", "Alex", "Blair", "Kim", "Taylor"]
    context = {
        "contacts": [{"contact_id": "owner", "display_name": "Sam", "is_owner": True}]
        + [{"contact_id": str(i), "display_name": n} for i, n in enumerate(names)],
        "contact_relationships": [
            {"from_contact_id": str(i), "to_contact_id": "owner", "relationship_type": label}
            for i, label in enumerate(labels)
        ]
        if links
        else [],
        "source_context": [],
    }
    source = {
        "kind": "chat",
        "ref": "1:0",
        "text_spans": [text],
        "metadata": {"original_speaker_ref": "self"},
    }
    primary = {
        "kind": "chat",
        "text": text,
        "pending_claim": {"missing": "Which person does " + expression + " refer to?"},
    }
    hint = {"role": "mentioned_person", "expression": expression, "usage": "plain"}
    search = investigation.investigate(
        client, "synthetic", primary, source, [source], context, hint, []
    )
    guess = search.suggestion.ref
    outcome = (
        ("correct" if guess == "contact:" + str(expected) else "wrong")
        if guess
        else ("abstain" if expected is None else "miss")
    )
    return {
        "role": role,
        "outcome": outcome,
        "route": search.suggestion.route,
        "probe": search.probe,
    }


if __name__ == "__main__":
    import graph_tasks

    if graph_tasks.enabled():
        raise SystemExit("Run synthetic fixtures without GRAPH_TASK_SCHEMA.")
    client = decisions.adapter()
    if not client:
        raise SystemExit("Set DECISION_MODEL and either DECISION_MODEL_URL or LLM_BASE_URL.")
    for links in (False, True):
        rows = [evaluate(client, c, links=links) for c in CASES]
        print(
            json.dumps(
                {"links": links, "scores": dict(Counter(r["outcome"] for r in rows)), "cases": rows}
            )
        )
