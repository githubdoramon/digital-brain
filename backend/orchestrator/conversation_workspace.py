"""Bounded working context derived from an owner's committed chat messages."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from llm_context import estimate_input

RECENT_MESSAGES = 12
HISTORY_TOKENS = 3600
MAX_MESSAGE_CHARS = 6000
MAX_NOTES = 8
MAX_REFERENCES = 12


def explicit_relation(question: str) -> str | None:
    if re.match(
        r"\s*(?:quick (?:aside|detour)|side question|unrelated (?:question|aside))\b",
        question,
        re.I,
    ):
        return "side"
    if re.match(
        r"\s*(?:new (?:topic|task)|switch topics|forget the previous task)\b",
        question,
        re.I,
    ):
        return "replace"
    if re.match(
        r"\s*(?:back to|resume|continue) (?:the |our |my )?(?:original|main)\b",
        question,
        re.I,
    ):
        return "continue"
    return None


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " […]"


def recent_dialogue(rows: list[dict]) -> list[dict]:
    """Take a bounded tail, marking any excerpt with an address for exact rereads."""
    remaining = HISTORY_TOKENS
    history = []
    for row in rows:  # Newest first.
        clock = row.get("clock") or {}
        sent_at = str(clock.get("sent_at") or row["created_at"])
        zone = str(clock.get("timezone") or "UTC")
        message_id = row["message_id"]
        header = f"[Message sent at {sent_at}; timezone: {zone}; message_id: {message_id}]\n"
        content = row["content"]
        limit = min(remaining, 1000)
        while content:
            suffix = " […]" if len(content) < row["content_length"] else ""
            message = {"role": row["role"], "content": header + content + suffix}
            cost = estimate_input({"messages": [message]})
            if cost <= limit:
                history.append(
                    {**message, "message_id": message_id, "sent_at": sent_at, "timezone": zone}
                )
                remaining -= cost
                break
            content = content[: len(content) // 2]
        if remaining < 100:
            break
    return list(reversed(history))


def hydrate(saved: dict, sources: dict[int, dict], recent: list[dict]) -> dict:
    """Read goal/notes from attributed user messages. Older chats seed on first use."""
    goal = sources.get(saved.get("goal_message_id"))
    if not saved and not goal:
        for row in recent:
            body = row["content"].strip()
            if (
                row["role"] == "user"
                and len(body) >= 12
                and not row.get("learning_owner")
                and not body.startswith("/")
                and explicit_relation(body) not in {"side", "continue"}
                and not re.match(
                    r"^(?:ok(?:ay)?|yes|no|continue|go on|do it|thanks|back to|what about|and then)\b",
                    body,
                    re.I,
                )
            ):
                goal = row
                break
    state = {"version": saved.get("version", 0)}
    if not goal:
        return state
    clock = goal.get("clock") or {}
    notes = []
    for note in saved.get("notes", []):
        source = sources.get(note["message_id"])
        if source:
            note_clock = source.get("clock") or {}
            text = _excerpt(source["content"], 420)
            selection = source.get("selection")
            offset = 0
            if selection and hashlib.sha256(selection.encode()).hexdigest() == note.get("digest"):
                text, offset = selection, note["offset"]
            notes.append(
                {
                    "kind": note["kind"],
                    "message_id": note["message_id"],
                    "text": text,
                    "offset": offset,
                    "sent_at": str(note_clock.get("sent_at") or source["created_at"]),
                    "timezone": note_clock.get("timezone") or "UTC",
                }
            )
    return {
        **state,
        "goal": _excerpt(goal["content"], 1100),
        "goal_message_id": goal["message_id"],
        "goal_sent_at": str(clock.get("sent_at") or goal["created_at"]),
        "timezone": clock.get("timezone") or "UTC",
        "notes": notes,
        "references": saved.get("references", []),
        "pending": saved.get("pending", []),
    }


def _references(items):
    unique = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("entity_type")
        identifier = str(item.get("entity_id") or "")
        if (
            kind
            not in {
                "contact",
                "event",
                "document",
                "project",
                "place",
                "conversation",
                "message",
                "todo",
                "knowledge",
            }
            or not 0 < len(identifier) <= 256
        ):
            continue
        ref = {
            "entity_type": kind,
            "entity_id": identifier,
            "label": str(item.get("label") or item.get("title") or "")[:120],
        }
        if isinstance(item.get("message_id"), int):
            ref["message_id"] = item["message_id"]
        if type(item.get("offset")) is int and item["offset"] >= 0:
            ref["offset"] = item["offset"]
        passage = item.get("passage")
        if (isinstance(passage, dict) and "offset" in ref and kind in {"message", "event", "document", "project"}
                and isinstance(passage.get("field"), str) and 0 < len(passage["field"]) <= 64
                and type(passage.get("length")) is int and 0 < passage["length"] <= 420
                and re.fullmatch(r"[a-f0-9]{64}", str(passage.get("digest", "")))):
            ref["passage"] = {k: passage[k] for k in ("field", "length", "digest")}
            ref["passage"]["selected"] = passage.get("selected") is True
        key = (kind, identifier, ref.get("message_id"),
               (ref["passage"]["field"], ref["offset"]) if "passage" in ref else None)
        unique.pop(key, None)
        unique[key] = ref
    return list(unique.values())[-MAX_REFERENCES:]


def split_research_draft(saved):
    if "research_draft" not in saved:
        return saved, {}
    committed = dict(saved)
    draft = dict(committed.pop("research_draft"))
    refs = committed.pop("references", [])
    draft["references"] = [ref for ref in refs if ref.get("in_progress") and ref.get("entity_id")]
    if committed:
        committed["references"] = [ref for ref in refs if not ref.get("in_progress")]
    return committed, draft


def stage_research(saved, *, version, started_at, question_digest, relation, references, source_gaps=()):
    """Use the graph-managed reference slots for both live and committed source addresses."""
    committed, previous = split_research_draft(saved)
    if (committed.get("version", 0) != version or started_at < committed.get("last_started_at", "")
            or started_at < previous.get("started_at", "")):
        return None
    return {**committed, "research_draft": {"started_at": started_at, "question_digest": question_digest,
                                            "relation": relation, "source_gaps": list(source_gaps)[:6]},
            "references": [*committed.get("references", []),
                           *[dict(ref, in_progress=True) for ref in _references(references)]]}


def advance(
    saved: dict, change: dict[str, Any], user_message_id: int, user_message: str
) -> dict | None:
    """Called under the thread row lock. A stale completion cannot undo a newer turn."""
    saved, draft = split_research_draft(saved)
    relation = change["relation"]
    version = saved.get("version", 0)
    base_goal = change.get("goal_message_id")
    late = False
    if version != change["version"]:
        late = change["started_at"] <= saved.get("last_started_at", "")
        same_goal = base_goal is not None and saved.get("goal_message_id") == base_goal
        if not (relation == "continue" and same_goal) and (late or relation != "replace"):
            return None
    if relation == "side" and (saved or not base_goal):
        return None
    replace = relation == "replace" or not base_goal
    goal_id = user_message_id if replace else base_goal
    notes = [] if replace else list(saved.get("notes", []))
    if relation == "continue" and user_message_id != goal_id:
        note = {
            "kind": change["note_kind"],
            "message_id": user_message_id,
            "started_at": change["started_at"],
        }
        quote = change.get("note_quote")
        if isinstance(quote, str) and 0 < len(quote) <= 420 and quote in user_message:
            note.update(
                offset=user_message.index(quote),
                length=len(quote),
                digest=hashlib.sha256(quote.encode()).hexdigest(),
            )
        notes.append(note)
        notes.sort(key=lambda item: (item.get("started_at", ""), item["message_id"]))
        # Keep explicit constraints through low-value follow-ups, in chronological order.
        important = [n for n in notes if n["kind"] in {"instruction", "correction"}][-6:]
        other = [n for n in notes if n not in important]
        keep = important + other[-(MAX_NOTES - len(important)) :]
        notes = [n for n in notes if n in keep]
    refs = [] if replace else saved.get("references", [])
    pending = list(saved.get("pending", [])) if not replace else []
    # Original user instructions can arrive out of order. Only the newest
    # run may change derived progress or remove an outstanding question.
    if relation != "side" and not late:
        refs = _references([*refs, *change["references"]])
        resolved = change.get("resolved_pending") or []
        added = [_excerpt(s, 200) for s in change["pending"] if isinstance(s, str) and s.strip()]
        pending = list(
            dict.fromkeys([*added, *(item for item in pending if item not in resolved)])
        )[:4]
    updated = {
        "version": version + 1,
        "goal_message_id": goal_id,
        "notes": notes,
        "references": refs,
        "pending": pending,
        "last_started_at": saved["last_started_at"] if late else change["started_at"],
        "last_user_message_id": saved["last_user_message_id"] if late else user_message_id,
    }
    if draft and draft["started_at"] > change["started_at"] and not replace:
        updated["research_draft"] = {k: v for k, v in draft.items() if k != "references"}
        updated["references"].extend(draft["references"])
    return updated
