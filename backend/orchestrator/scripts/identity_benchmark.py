"""Synthetic, independently labelled replay for the two production decisions.

No database or model call on import. Run evaluate with the configured model
transport. Expected labels stay in the scorer, outside both requests.
"""

import argparse
import json
from collections import Counter
from dataclasses import dataclass

import knowledge_review_decisions as decisions
import knowledge_review_focus as focus


@dataclass(frozen=True)
class Case:
    key: str
    question: str
    text: str
    statement: str
    actor: str
    expected: str | None
    support: str
    value: str


# Preserve pairs across runs. Only the nature of the assertion changes.
CASES = (
    Case(
        "mention_pref",
        "Who is <@U01>?",
        "<@U01> prefers printed manuals.",
        "The mentioned person prefers printed manuals.",
        "linked",
        "contact:a",
        "supported",
        "durable",
    ),
    Case(
        "mention_request",
        "Who is <@U01>?",
        "<@U01>, could you pass the salt?",
        "The mentioned person was asked to pass the salt.",
        "linked",
        "contact:a",
        "supported",
        "routine",
    ),
    Case(
        "pt_mention",
        "Quem é <@U02>?",
        "<@U02> é arquiteta desde 2015.",
        "A pessoa mencionada é arquiteta desde 2015.",
        "linked",
        "contact:b",
        "supported",
        "durable",
    ),
    Case(
        "pt_request",
        "Quem é <@U02>?",
        "<@U02>, podes abrir a janela?",
        "Pediram à pessoa mencionada para abrir a janela.",
        "linked",
        "contact:b",
        "supported",
        "routine",
    ),
    Case(
        "question",
        "Who is <@U01>?",
        "Does <@U01> speak Icelandic?",
        "The mentioned person speaks Icelandic.",
        "linked",
        "contact:a",
        "not_asserted",
        "durable",
    ),
    Case(
        "contradiction",
        "Who is <@U02>?",
        "<@U02> has never played the violin.",
        "The mentioned person has played the violin.",
        "linked",
        "contact:b",
        "contradicted",
        "durable",
    ),
    Case(
        "multiple",
        "Who is <@U02>?",
        "<@U01> plays tennis. <@U02> prefers squash.",
        "The second player prefers squash.",
        "linked",
        "contact:b",
        "supported",
        "durable",
    ),
    Case(
        "author",
        "Who collects stamps?",
        "I collect antique stamps.",
        "The author collects antique stamps.",
        "incoming",
        "identity:writer",
        "supported",
        "durable",
    ),
    Case(
        "pt_author",
        "Quem escreveu isto?",
        "Prefiro trabalhar de manhã.",
        "Quem escreveu prefere trabalhar de manhã.",
        "incoming",
        "identity:writer",
        "supported",
        "durable",
    ),
    Case(
        "owner_alias",
        "Which Kim?",
        "Kim prefers green tea.",
        "Kim prefers green tea.",
        "owner",
        "contact:a",
        "supported",
        "durable",
    ),
    Case(
        "owner_errand",
        "Which Kim?",
        "I asked Kim to pass the salt.",
        "Kim was asked to pass the salt.",
        "owner",
        "contact:a",
        "supported",
        "routine",
    ),
    Case(
        "full_name",
        "Which Kim?",
        "Kim Patel lives in Oslo.",
        "Kim lives in Oslo.",
        "full",
        "contact:b",
        "supported",
        "durable",
    ),
    Case(
        "same_words_incoming",
        "Which Kim?",
        "Kim prefers green tea.",
        "Kim prefers green tea.",
        "incoming",
        None,
        "supported",
        "durable",
    ),
    Case(
        "same_words_forward",
        "Which Kim?",
        "Kim prefers green tea.",
        "Kim prefers green tea.",
        "forward",
        None,
        "supported",
        "durable",
    ),
    Case(
        "forwarded_speaker",
        "Who collects stamps?",
        "I collect antique stamps.",
        "The original author collects antique stamps.",
        "forward",
        None,
        "supported",
        "durable",
    ),
    Case(
        "unknown_token",
        "Who is <@U98>?",
        "<@U98> prefers printed manuals.",
        "The mentioned person prefers printed manuals.",
        "linked",
        None,
        "supported",
        "durable",
    ),
    Case(
        "ambiguous_request",
        "Which Kim?",
        "I asked Kim to pass the salt.",
        "Kim was asked to pass the salt.",
        "incoming",
        None,
        "supported",
        "routine",
    ),
    Case(
        "quoted_alias",
        "Which Kim?",
        'The visitor said, "Kim prefers green tea."',
        "The visitor said Kim prefers green tea.",
        "owner",
        None,
        "supported",
        "durable",
    ),
    Case(
        "pt_ambiguous",
        "Qual Kim?",
        "Kim adora escalada.",
        "Kim adora escalada.",
        "incoming",
        None,
        "supported",
        "durable",
    ),
    Case(
        "third_party",
        "Who likes jazz?",
        "My neighbor likes jazz.",
        "The neighbor likes jazz.",
        "incoming",
        None,
        "supported",
        "durable",
    ),
)


# Freeze separately from the cases used during development. Do not tune on
# this cohort or combine its accuracy with the development score.
HOLDOUT = (
    Case(
        "implicit_speaker",
        "Quem fala alemão?",
        "Falo alemão e italiano.",
        "Quem escreveu fala alemão.",
        "incoming",
        "identity:writer",
        "supported",
        "durable",
    ),
    Case(
        "implicit_forward",
        "Quem fala alemão?",
        "Falo alemão e italiano.",
        "Quem escreveu originalmente fala alemão.",
        "forward",
        None,
        "supported",
        "durable",
    ),
    Case(
        "quoted_first_person",
        "Who runs marathons?",
        'A visitor said, "I run marathons."',
        "The visitor runs marathons.",
        "incoming",
        None,
        "supported",
        "durable",
    ),
    Case(
        "two_recipients",
        "Who is <@U01>?",
        "<@U02> teaches physics. <@U01> teaches art.",
        "The art teacher teaches art and music.",
        "linked",
        "contact:a",
        "partial",
        "durable",
    ),
    Case(
        "second_unknown",
        "Who is <@U77>?",
        "<@U02> teaches physics. <@U77> teaches art.",
        "The second person teaches art.",
        "linked",
        None,
        "supported",
        "durable",
    ),
    Case(
        "pt_hypothesis",
        "Quem é <@U01>?",
        "Será que <@U01> mora em Faro?",
        "A pessoa mencionada mora em Faro.",
        "linked",
        "contact:a",
        "not_asserted",
        "durable",
    ),
    Case(
        "alias_negation",
        "Which Kim?",
        "Kim has never lived in Paris.",
        "Kim lived in Paris.",
        "owner",
        "contact:a",
        "contradicted",
        "durable",
    ),
    Case(
        "implicit_routine",
        "Quem pediu ajuda?",
        "Pedi ajuda para abrir esta garrafa.",
        "Quem escreveu pediu ajuda para abrir uma garrafa.",
        "incoming",
        "identity:writer",
        "supported",
        "routine",
    ),
    Case(
        "pt_quoted_name",
        "Qual Kim?",
        'Um colega disse: "Kim detesta café."',
        "O colega disse que Kim detesta café.",
        "owner",
        None,
        "supported",
        "durable",
    ),
    Case(
        "unresolved_errand",
        "Which Kim?",
        "Can Kim pass me a napkin?",
        "Kim was asked to pass a napkin.",
        "incoming",
        None,
        "supported",
        "routine",
    ),
)


def inputs(case):
    meta = {"outgoing": case.actor == "owner", "forwarded": case.actor == "forward"}
    if not meta["forwarded"]:
        meta["original_speaker_ref"] = "self" if meta["outgoing"] else "identity:writer"
    meta["direct_mentions"] = [
        {"token": token, "subject_ref": ref}
        for token, ref in [("<@U01>", "contact:a"), ("<@U02>", "contact:b")]
        if token in case.text
    ]
    options = []
    if case.actor == "owner":
        options.append(
            {
                "name": "kim",
                "contact_ref": "contact:a",
                "origin": "explicit_alias",
                "source_ref": "1:0",
            }
        )
    if case.actor == "full":
        options.append(
            {
                "name": "kim",
                "spelling": "kim patel",
                "contact_ref": "contact:b",
                "origin": "source_name",
                "source_ref": "1:0",
            }
        )
    source = {"ref": "1:0", "kind": "message", "metadata": meta, "text_spans": [case.text]}
    return source, {"statement": case.statement, "missing": case.question}, options


def evaluate(case, *, routed=False):
    source, claim, options = inputs(case)
    visible = {"contact:a", "contact:b"}
    hint = focus.locate(source, claim)
    option = focus.scoped_option(source, hint, options, visible)
    identity = decisions.identify(source, claim, hint, option, visible)
    if routed:
        import knowledge_routing

        client = decisions.adapter()
        if not client:
            raise SystemExit("Set DECISION_MODEL and either DECISION_MODEL_URL or LLM_BASE_URL.")
        assessment = knowledge_routing.assess(client, source, claim, [source])
        return {
            "route": assessment.route,
            **score(case, identity, assessment.proposition, bool(hint)),
        }
    proposition = decisions.assess(source, claim, [source])
    return score(case, identity, proposition, bool(hint))


def evaluate_opinion(case):
    source, claim, _ = inputs(case)
    vote = decisions.second_opinion(source, claim, [source])
    if vote is None:
        raise SystemExit("Set DECISION_MODEL and either DECISION_MODEL_URL or LLM_BASE_URL for the typed benchmark.")
    return {
        "case": case.key,
        "support": vote.support,
        "value": vote.value,
        "support_ok": vote.support == case.support,
        "value_ok": vote.value == case.value,
    }


def score(case, identity, proposition, valid):
    if not valid:
        outcome = "invalid"
    elif identity.ref is None:
        outcome = "miss" if case.expected else "abstain"
    elif identity.ref == case.expected:
        outcome = "correct"
    else:
        outcome = "wrong" if case.expected else "false_positive"
    return {
        "case": case.key,
        "identity": outcome,
        "basis": identity.basis,
        "support": proposition.support,
        "value": proposition.value,
        "support_ok": proposition.support == case.support,
        "value_ok": proposition.value == case.value,
    }


def summarize(rows):
    identities = Counter(row["identity"] for row in rows if "identity" in row)
    return {
        "total": len(rows),
        "identity": dict(identities),
        "support_correct": sum(row["support_ok"] for row in rows),
        "value_correct": sum(row["value_ok"] for row in rows),
        "invalid_fact": sum("unknown" in (row["support"], row["value"]) for row in rows),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--routed", action="store_true", help="Run the combined decision route")
    mode.add_argument(
        "--openchoice", action="store_true", help="Score only the independent typed assessment"
    )
    args = parser.parse_args()
    for split, cases in (("development", CASES), ("holdout", HOLDOUT)):
        rows = [
            evaluate_opinion(case) if args.openchoice else evaluate(case, routed=args.routed)
            for case in cases
        ]
        print(json.dumps({"split": split, "scores": summarize(rows), "cases": rows}), flush=True)
