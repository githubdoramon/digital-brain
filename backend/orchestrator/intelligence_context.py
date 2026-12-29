"""Small phase-specific prompt projections and a complete input/output budget."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

import knowledge_review_context
from knowledge_references import contact_ref
from llm_config import get_smart_model
from llm_context import estimate_input, request_budget
from llm_policy import LLMRequestRejected, model_constraints

FIELDS = {
    "people": ("identity_id", "contact_id", "display_name", "is_self", "mention_tokens"),
    "contacts": (
        "contact_id",
        "display_name",
        "aliases",
        "is_owner",
        "birthday",
        "birthday_month",
        "birthday_day",
    ),
    "contact_relationships": (
        "relationship_id",
        "from_contact_id",
        "to_contact_id",
        "relationship_type",
        "reciprocal_type",
    ),
    "entities": ("entity_ref", "kind", "label"),
    "knowledge": (
        "knowledge_id",
        "statement",
        "subject_ref",
        "predicate",
        "status",
        "applicable_at",
        "valid_from",
        "valid_until",
        "inferred",
        "manual",
        "deleted_at",
        "updated_at",
    ),
    "tasks": (
        "todo_id",
        "description",
        "status",
        "due_date",
        "assignee_kind",
        "assignee_ref",
        "project_id",
        "created_at",
        "updated_at",
        "intelligence_manual_at",
        "is_proposal",
        "requested_at",
        "request_evidence",
        "graph_link",
    ),
    "proposals": ("proposal_id", "kind", "status", "payload"),
    "projects": (
        "project_id",
        "title",
        "goal",
        "description",
        "status",
        "archived",
        "linked_source",
        "linked_refs",
    ),
    "lookback": (
        "message_id",
        "body",
        "sent_at",
        "sender_identity_id",
        "outgoing",
        "conversation_id",
        "anchor_ref",
        "direction",
        "reply_id",
        "forwarded",
        "external_id",
    ),
    "related": ("kind", "id", "title", "record_date", "text"),
}
IDENTITY_SECTIONS = {"people", "contacts", "contact_relationships", "entities"}
REFERENCE_FIELDS = (
    "identity_id",
    "contact_id",
    "from_contact_id",
    "to_contact_id",
    "knowledge_id",
    "todo_id",
    "proposal_id",
    "project_id",
    "entity_ref",
)


def json_for(value):
    return json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))


def input_estimate(payload, system, response_format):
    # UTF-8 wire bytes are deliberately conservative for text tokenizers. Include
    # the message envelope and schema, not only the user-source character count.
    envelope = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json_for(payload)},
        ],
        "response_format": response_format,
    }
    return estimate_input(envelope)


def request_limits():
    limits = model_constraints(get_smart_model())
    window = min(
        int(os.getenv("KNOWLEDGE_CONTEXT_WINDOW_TOKENS", "65536")),
        limits.get("context_limit", 10000000),
    )
    output = min(int(os.getenv("KNOWLEDGE_MAX_OUTPUT_TOKENS", "20000")), window // 3)
    margin = int(os.getenv("KNOWLEDGE_CONTEXT_MARGIN_TOKENS", "4096"))
    budget = request_budget(get_smart_model(), output=output, window=window, margin=margin)
    return budget.input_limit, budget.output_limit


def source_pins(sources, people, relationships):
    pinned = set()
    source_text = " ".join(
        str(s.get("text") or "") + " ".join(span or "" for span in s.get("text_spans", []))
        for s in sources
    )
    mentions = set(re.findall(r'(?<![\w@])@[1-9][0-9]{5,19}(?![\w@])', source_text))
    for source in sources:
        metadata = source.get("metadata") or source.get("payload") or {}
        pinned.update(
            value for key in ("identity_id", "contact_id") if (value := metadata.get(key))
        )
        pinned.update(metadata.get("confirmed_contact_ids") or [])
        pinned.update(m["subject_ref"].removeprefix("contact:")
                      for m in metadata.get("direct_mentions", []) if m["subject_ref"] != "self")
        pinned.update(c["contact_ref"].removeprefix("contact:")
                      for c in metadata.get("participant_context", []))
        if answer := source.get("confirmed_wait_ref"):
            pinned.add(answer.removeprefix("contact:"))
    for person in people:
        if mentions.intersection(person.get("mention_tokens", [])):
            pinned.add(person["identity_id"])
        if person.get("identity_id") in pinned and person.get("contact_id"):
            pinned.add(person["contact_id"])
    direct = set(pinned)
    for relation in relationships:
        pair = {relation.get("from_contact_id"), relation.get("to_contact_id")} - {None}
        if pair & direct:
            pinned.update(pair)
    return pinned


def compact_context(context, *, extraction=False, query="", anchors=(), work_graph=False):
    words = set(re.findall(r"[^\W_]{3,}", query.casefold()))
    name_words = set(re.findall(r"[^\W_]+", query.casefold()))
    pinned = source_pins(
        context.get("source_context", []),
        context.get("people", []),
        context.get("contact_relationships", []),
    ) | set(anchors)
    pending = any(s.get("pending_claim") for s in context.get("source_context", []))
    anchors = set(anchors)
    for role in context.get("source_roles", []):
        anchors.update(m["subject_ref"] for m in role["mentions"])
        anchors.update(c["contact_ref"] for c in role["actors"])
    focus = set()
    if pending:
        # A participant and a relative of a participant are not equally relevant.
        # Rank the actual contact endpoints before expanding the neighborhood.
        focus = source_pins(context["source_context"], context.get("people", []), [])
        focus.update(ref.removeprefix("contact:") for ref in anchors if ref.startswith("contact:"))
        # Keep the owner and the endpoints of direct owner relationships
        # through extraction even if the primary text uses a role only.
        owners = {c["contact_id"] for c in context.get("contacts", []) if c.get("is_owner")}
        for edge in context.get("contact_relationships", []):
            pair = {edge["from_contact_id"], edge["to_contact_id"]}
            if owners & pair:
                pinned.update(pair)
    pinned |= {ref.partition(":")[2] for ref in tuple(pinned) if isinstance(ref, str)}
    # Relationship rows use opaque endpoint IDs. A named contact can match
    # the source even when neither ID nor the relationship label appears in it.
    named_contacts = {
        row["contact_id"] for row in context.get("contacts", [])
        if any(name_words & set(re.findall(r"[^\W_]+", str(name).casefold()))
               for name in (row.get("display_name", ""), *(row.get("aliases") or [])))
    }
    related_contacts = {
        endpoint
        for row in context.get("contact_relationships", [])
        for endpoint, other in (
            (row["from_contact_id"], row["to_contact_id"]),
            (row["to_contact_id"], row["from_contact_id"]),
        )
        if other in named_contacts
    }

    def compact(value):
        if isinstance(value, str):
            return value[:1200]
        if isinstance(value, list):
            return [compact(v) for v in value[:8]]
        return value

    result = {}
    visible_contacts = set()
    for section, fields in FIELDS.items():
        result[section] = []
        if extraction and section not in IDENTITY_SECTIONS | {"lookback", "projects"} and not work_graph:
            continue
        rows = []
        for row in context.get(section, []):
            item = {key: compact(row[key]) for key in fields if key in row}
            if section == "related" and not work_graph:
                item.pop("text", None)
            if section == "contacts":
                item["subject_ref"] = contact_ref(row["contact_id"])
            elif section == "projects":
                item["entity_ref"] = "project:" + row["project_id"]
            elif section == "people":
                item["subject_ref"] = "identity:" + row["identity_id"]
            elif section == "contact_relationships":
                if pending and not {row["from_contact_id"], row["to_contact_id"]} <= visible_contacts:
                    continue
                item["from_ref"] = contact_ref(row["from_contact_id"])
                item["to_ref"] = contact_ref(row["to_contact_id"])
            if section == "proposals" and isinstance(item.get("payload"), dict):
                item["payload"] = {
                    key: compact(value)
                    for key, value in item["payload"].items()
                    if key
                    in {
                        "statement",
                        "reason",
                        "existing_id",
                        "assignee_kind",
                        "assignee_ref",
                        "project_id",
                        "due_date",
                        "requested_status",
                    }
                }
            score = len(words & set(re.findall(r"[^\W_]{3,}", json_for(item).casefold())))
            if section == "contact_relationships":
                endpoints = {row["from_contact_id"], row["to_contact_id"]}
                score += 2000 * len(focus & endpoints)
                score += 10 * len(named_contacts.intersection(
                    (row["from_contact_id"], row["to_contact_id"])
                ))
            if section == "contacts":
                # Explicit review candidates must survive the section byte budget.
                score += 2000 * (item["subject_ref"] in anchors or bool(item.get("is_owner")))
                score += 500 * (row["contact_id"] in focus)
                score += 20 * (row["contact_id"] in named_contacts)
                score += 10 * (row["contact_id"] in related_contacts)
            if row.get("graph_link") or row.get("is_proposal") or (section == "projects" and row.get("linked_source")):
                score += 100
            if section in {"contacts", "people"}:
                names = [row.get("display_name", ""), *(row.get("aliases") or [])]
                if any(
                    name_words & set(re.findall(r"[^\W_]+", str(name).casefold())) for name in names
                ):
                    score += 1
            if any(item.get(key) in pinned for key in REFERENCE_FIELDS if item.get(key)):
                score += 1000
            # Extraction needs source identities and literal name/alias matches,
            # including every ambiguous match, rather than unrelated profiles.
            if section == "lookback":
                # A short 'Done' reply has no lexical overlap with its request.
                # Preserve the retrieval order and its before/after quotas.
                score = -len(rows)
            if extraction and query and score == 0 and section != "lookback":
                continue
            rows.append((score, item))
        rows.sort(key=lambda row: row[0], reverse=True)
        # No embeddings, evidence histories, raw metadata or source snapshots.
        budget = 12000 if section == "lookback" else 6000 if section in IDENTITY_SECTIONS else 8000
        for _, item in rows[:40]:
            size = len(json_for(item).encode("utf-8"))
            if size <= budget:
                result[section].append(item)
                budget -= size
                if section == "contacts":
                    visible_contacts.add(item["contact_id"])
    if pending and extraction:
        if earlier := context.get("review_prior_turns"):
            import knowledge_investigation

            result["earlier_in_same_conversation"] = knowledge_investigation.earlier_context(earlier)
        hints = knowledge_review_context.background(context, anchors, result, words, datetime.now(timezone.utc))
        if hints:
            result["candidate_background"] = hints
    return result


def fit_payload(payload, budget, system, response_format):
    context = {key: list(rows) for key, rows in payload.get("context", {}).items()}
    fitted = {**payload, "context": context}
    # Evidence stays intact. Primary sources are split before sacrificing the
    # identity map required to interpret them; optional background goes first.
    removable = ("earlier_in_same_conversation", "candidate_background", "related", "lookback", "projects", "entities", "proposals", "tasks", "knowledge")
    pinned = source_pins(
        payload.get("sources", []),
        context.get("people", []),
        context.get("contact_relationships", []),
    )
    pinned.update(ref.removeprefix("contact:") for ref in
                  payload.get("pending_claim", {}).get("candidate_refs", []))
    pinned.update(ref.removeprefix("contact:") for ref in payload.get("exchange_contacts", []))
    if answer := payload.get("confirmed_wait_ref"):
        pinned.add(answer.removeprefix("contact:"))
    for candidate in payload.get("candidates", []):
        for field in ("existing_id", "project_id", "assignee_ref", "subject_ref"):
            if value := candidate.get(field):
                pinned.update((value, value.partition(":")[2]))
        for person in (candidate.get("contact_changes") or {}).get("people", []):
            if person["ref"].startswith("contact:"):
                pinned.add(person["ref"].removeprefix("contact:"))
    # Names present in evidence retain all matching candidates, including ambiguous
    # first names. Removing unrelated group members must not select an identity.
    source_words = set(re.findall(r"[^\W_]{3,}", json_for(payload.get("sources", [])).casefold()))
    for section in ("people", "contacts"):
        for row in context.get(section, []):
            if source_words & set(
                re.findall(r"[^\W_]{3,}", str(row.get("display_name", "")).casefold())
            ):
                pinned.update(
                    value for key in ("identity_id", "contact_id") if (value := row.get(key))
                )
    while input_estimate(fitted, system, response_format) > budget:
        removed = False
        for section in (*removable, "contact_relationships", "contacts", "people"):
            for index in range(len(context.get(section, [])) - 1, -1, -1):
                row = context[section][index]
                if not any(row.get(key) in pinned for key in REFERENCE_FIELDS if row.get(key)):
                    context[section].pop(index)
                    if section == "contacts" and payload.get("pending_claim"):
                        context["contact_relationships"] = [
                            edge for edge in context.get("contact_relationships", [])
                            if row["contact_id"] not in (edge["from_contact_id"], edge["to_contact_id"])
                        ]
                    removed = True
                    break
            if removed:
                break
        if not removed:
            raise LLMRequestRejected("context_length_exceeded")
    return fitted
