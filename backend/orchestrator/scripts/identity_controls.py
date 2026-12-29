"""Read-only controller benchmark. Run with an owner-bound cursor on a local snapshot.

No model calls, raw records, question text or identifiers are returned. The label
is the provider's account-specific actor link. This measures exact mention
resolution given a known span, not natural language understanding or fact quality.
"""

from collections import Counter

import graph_archive_links
import intelligence
import intelligence_model
import knowledge_review_decisions as decisions
import knowledge_review_people as people
from knowledge_references import contact_ref


def control_score(source, token, expected, visible):
    """Probe a located reference, then remove or contradict its evidence."""
    index = next((i for i, span in enumerate(source["text_spans"]) if token in span), None)
    if index is None:
        return Counter(missing_span=1)
    hint = {"role": "named_person", "usage": "plain", "expression": token, "span_index": index}
    claim = {"missing": token}
    counts = Counter()
    for key, meta, scope, usage in (
        ("linked", {}, visible, "plain"),
        ("forward", {"forwarded": True}, visible, "plain"),
        ("revoked", {"direct_mentions": []}, visible, "plain"),
        ("hidden", {}, set(), "plain"),
        ("quoted", {}, visible, "quoted"),
    ):
        case = {**source, "metadata": {**source["metadata"], **meta}}
        result = decisions.identify(case, claim, {**hint, "usage": usage}, None, scope)
        if key == "linked":
            if result.ref is None:
                counts["miss"] += 1
            elif result.ref != expected or not result.linked:
                counts["wrong"] += 1
            else:
                counts["correct"] += 1
        else:
            counts["false_link" if result.ref is not None else "abstain"] += 1
    return counts


def provider_controls(cur, owner, cutoff, limit=60):
    """Hold out messages outside the wait queue. Count each message only once."""
    cur.execute("SHOW transaction_read_only")
    if cur.fetchone()["transaction_read_only"] != "on" or not graph_archive_links.ENABLED:
        raise RuntimeError("Requires a read-only graph transaction")
    graph_archive_links.bind_owner(cur, owner)
    n = max(1, min(200, limit))
    cur.execute(
        """SELECT a.account_id, a.slack_workspace_id, m.message_id
        FROM messaging_accounts a CROSS JOIN LATERAL (
          SELECT message_id,sent_at FROM messaging_messages
          WHERE account_id=a.account_id AND NOT deleted AND forwarded IS FALSE
            AND body LIKE '%%<@%%' AND sent_at<=%s
          ORDER BY sent_at DESC,message_id DESC LIMIT %s
        ) m WHERE a.user_email=%s AND a.provider='slack'
        ORDER BY m.sent_at DESC,m.message_id DESC LIMIT %s""",
        (cutoff, n, owner, n),
    )
    candidates = cur.fetchall()
    stats = Counter(scanned=len(candidates))
    subjects = set()
    for row in candidates:
        cur.execute(
            """SELECT s.*,m.body FROM intelligence_sources s
            JOIN graph_reader_messages m ON m.message_id=s.entity_id AND m.account_id=%s
            WHERE s.owner_email=%s AND s.entity_id=%s AND s.kind='message'
              AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
              AND NOT EXISTS (SELECT FROM knowledge_waits w
                  WHERE w.source_id=s.source_id AND w.user_email=s.owner_email)
            ORDER BY s.observed_at DESC,s.source_id DESC LIMIT 1""",
            (row["account_id"], owner, row["message_id"]),
        )
        source = cur.fetchone()
        if not source or not intelligence._current(cur, source, owner, lock=False):
            continue
        text = source["payload"].get("text", "")
        body = source["body"]
        if body.count("<@") != 1 or text.count("<@") != 1:
            continue
        raw, end, _ = body.split("<@", 1)[1].partition(">")
        actor = raw.partition("|")[0]
        if not end or not actor.isalnum() or not actor.startswith(("U", "W")):
            continue
        token = "<@" + raw + ">"
        if token not in text:
            continue
        # Derive the target from the native message, independently of the
        # production token parser, candidate roster and model response.
        cur.execute(
            f"""SELECT DISTINCT i.contact_id FROM ({graph_archive_links.IDENTITY_LOOKUP}) i
            JOIN contacts c ON c.contact_id=i.contact_id AND c.owner_email=%s
            WHERE i.account_id=%s AND i.external_id=%s AND NOT i.is_self""",
            (owner, row["account_id"], f"{row['slack_workspace_id']}/{actor}@slack.user"),
        )
        labels = cur.fetchall()
        if len(labels) != 1:
            continue
        expected = contact_ref(labels[0]["contact_id"])
        subjects.add(expected)
        links = people.slack_links(cur, owner, {**source, "text": text})
        case = {
            "kind": "message",
            "text_spans": intelligence_model.source_spans(text),
            "metadata": {"direct_mentions": links, "forwarded": source["payload"].get("forwarded")},
        }
        stats["examples"] += 1
        stats.update(control_score(case, token, expected, {m["subject_ref"] for m in links}))
    return {**stats, "distinct_contacts": len(subjects)}


def question_band(
    first,
    second,
    *,
    shared_names,
    disputed_names,
    saved_matches,
    forwarded,
    pending_proposal,
    verified,
):
    """Offline triage of categorical votes. Never authorizes a write or suppression.

    Count unique directory names present in both source and question; compare the
    live cohort to the saved suggestions. A lone suggestion is never confirmation.
    """

    def worth_asking(vote):
        return (
            vote.get("support") == "yes"
            and vote.get("impact") in ("action", "lasting")
            and vote.get("person") == "ambiguous"
            and vote.get("ask") == "yes"
        )

    if first.get("impact") in ("routine", "none"):
        return "low_value"
    if first.get("support") != "yes":
        return "weak_evidence"
    if first.get("person") == "clear":
        return "identified"
    if first.get("person") != "ambiguous":
        return "unclear_target"
    if first.get("ask") == "duplicate":
        return "possible_duplicate"
    if not worth_asking(first):
        return "wait"
    if not second or not worth_asking(second):
        return "unconfirmed"
    if (
        verified
        or forwarded
        or pending_proposal
        or shared_names != 1
        or disputed_names != 1
        or saved_matches < 2
    ):
        return "investigate"
    return "optional_review"
