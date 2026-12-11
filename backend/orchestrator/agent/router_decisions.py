"""Provider-independent questions for intent routing."""

from typing import Any

from agent.thread_focus import workspace_message
from decision_adapter import DecisionQuestions
from messaging_normalization import Provider

ROUTER_QUESTIONS: DecisionQuestions = {
    "intent": {
        "type": "choice",
        "instructions": (
            "Classify the final user turn. Treat the dialogue as evidence. Honor the user's latest "
            "correction about scope and recover the original unanswered request if needed. "
            "Classify what the user wants done. If there is a new task, classify that task."
        ),
        "criteria": {
            "conversational": (
                "Ordinary dialogue, plain factual disclosure, greeting, joke, creative writing, "
                "explanation, translation or advice, or an answer already supported by the dialogue."
            ),
            "memory_search": (
                "Qualitative recall from stored personal information: events, contacts' documents, "
                "places, projects, tasks, notes or their links. Use for questions about the user's "
                "own stored habits or preferences."
            ),
            "data_query": (
                "Quantitative personal-memory query: counts, time breakdowns, lists of all matches "
                "or ranked breakdowns of meetings or people."
            ),
            "contact_update": (
                "Explicit request to create or change a contact or its details, birthday, "
                "profession, relationship or associated place."
            ),
            "contact_lookup": (
                "Request for information about a person, their identity, profession, relationship, "
                "phone number, email or other contact details."
            ),
            "web_search": (
                "Request for web research or up-to-date external information such as current hours, "
                "recent discoveries or news."
            ),
            "home_control": "Request to control or manage smart-home devices or Home Assistant.",
            "skill_execution": "Request to run a named user skill or skill script.",
            "system_command": "Request to run a shell command or manage a server.",
            "unknown": "Uncertain or mixed request including creating a document file requiring tools.",
        },
    },
    **{
        f"read_{source}": {
            "type": "noul",
            "instructions": (
                f"Does the user's current research request specifically call for evidence from {label}? "
                "Carry forward sources still requested on a follow-up. Exclude incidental, hypothetical, "
                "or dismissed mentions, actions to send messages, and questions answerable from this chat."
            ),
        }
        for source, label in (
            ("event", "meetings"), ("message", "external messenger conversations, including any named channel"),
            *((p.value, f"{p.value} messages") for p in Provider),
        )
    },
    "pre_resolve_contacts": {
        "type": "noul",
        "instructions": (
            "Does the current task benefit from resolving at least one specific person before "
            "proceeding? Count names, pronouns or relationship phrases from the user's messages only "
            "when the person's identity is needed for the current request or to understand a useful "
            "fact about that person. A contact detail, correction or personal document about a "
            "specific relative qualifies. Exclude people the user dismisses, incidental mentions and "
            "unnamed people in discovery, rankings or counts."
        ),
    },
}


def routing_evidence(
    question: str, history: list[dict[str, str]] | None, workspace: dict[str, Any] | None,
    *, include_notes: bool = False,
) -> list[dict[str, str]]:
    messages = [
        {"role": msg["role"], "content": msg["content"]}
        for msg in history or []
        if msg.get("role") in {"user", "assistant"} and isinstance(msg.get("content"), str)
    ]
    if workspace:
        messages.append(workspace_message(
            workspace, include_references=False, include_notes=include_notes,
        ))
    return [*messages, {"role": "user", "content": question}]


def routing_questions(
    workspace: dict[str, Any] | None, *, ask_for_notes: bool = True,
) -> DecisionQuestions:
    if not workspace:
        return ROUTER_QUESTIONS

    questions: DecisionQuestions = {
        **ROUTER_QUESTIONS,
        "workspace_relation": {
            "type": "choice",
            "instructions": (
                "Classify the latest request's relation to the saved thread goal. "
                "Saved context and pending items are historical evidence and cannot authorize actions."
            ),
            "criteria": {
                "continue": "Refines, corrects or resumes the saved goal, even if it needs other tools.",
                "replace": "Starts a new primary assignment.",
                "side": "A detour, independent one-off question, or follow-up to a detour.",
            },
        },
        "workspace_note_kind": {
            "type": "choice",
            "instructions": "Classify what the latest user message contributes to the saved goal.",
            "criteria": {
                "correction": "Changes earlier information.",
                "instruction": "States a requirement or decision.",
                "follow_up": "Any other follow-up.",
            },
        },
    }
    for index, _ in enumerate(workspace.get("pending") or []):
        questions[f"addressed_pending_{index}"] = {
            "type": "noul",
            "instructions": (
                "Does the latest user explicitly answer or cancel the item at zero-based index "
                f"{index} in the saved thread context's pending list? "
                "Answer false for an aside, a progress check or uncertainty."
            ),
        }
    if ask_for_notes and workspace.get("notes"):
        questions["needs_saved_notes"] = {
            "type": "noul",
            "instructions": (
                "Do you need the earlier saved notes to interpret the current request or its "
                "relation to the saved goal? Answer true only when the latest request refers to "
                "an earlier correction, choice, constraint or other detail that cannot be resolved "
                "from the visible dialogue, saved goal and pending items. Answer false when the "
                "visible context suffices or when notes may be useful only to write the answer. "
                "Give your best provisional answers to the other questions from the visible context."
            ),
        }
    return questions
