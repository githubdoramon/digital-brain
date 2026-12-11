"""
LLM-based intent router for task classification.

The intent router:
1. Classifies the user's intent
2. Provides skill hints for the skill matcher

This is a separate, dedicated LLM call at the start of each request.
It can use a smaller/faster model for efficiency.
"""

import asyncio
import os
import re
import sys
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from time import perf_counter
from typing import Any, Optional

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.contact_resolution import FAMILY_RELATIONSHIP_PATTERN, THIRD_PARTY_REFERENCE_PATTERN
from agent.router_decisions import routing_evidence, routing_questions
from decision_adapter import DecisionAdapter
from memory_graph_terms import contains_personal_document_term
from observability import trace
from observability.instrumentation import timed_workflow_stage
from tools.registry import ALWAYS_AVAILABLE_GROUPS
from tools.registry import TOOL_GROUPS as REGISTRY_TOOL_GROUPS
from voice_context import voice_progress


class IntentType(str, Enum):
    """Classified intent types."""

    CONVERSATIONAL = "conversational"  # Answer from dialogue or general knowledge
    MEMORY_SEARCH = "memory_search"  # Semantic recall over memories, events, documents
    DATA_QUERY = "data_query"  # Structured counting/aggregation over the memory graph
    CONTACT_UPDATE = "contact_update"  # Explicit contact mutation, owned by preview workflow
    CONTACT_LOOKUP = "contact_lookup"  # People, relationships
    WEB_SEARCH = "web_search"  # External information
    HOME_CONTROL = "home_control"  # Home Assistant actions
    SKILL_EXECUTION = "skill_execution"  # Running skill scripts
    SYSTEM_COMMAND = "system_command"  # Bash commands
    UNKNOWN = "unknown"  # Fallback


class RouteSource(str, Enum):
    """Source of routing decision."""

    UNKNOWN = "unknown"
    FALLBACK = "fallback"
    RULE = "rule"
    LLM = "llm"
    LLM_ERROR = "llm_error"
    LLM_PARSE_ERROR = "llm_parse_error"
    OPENCHOICE = "openchoice"
    STRUCTURED_CHAT = "structured_chat"


@dataclass
class IntentClassification:
    """Result of intent classification."""

    intent: IntentType
    confidence: float
    allowed_tool_groups: list[str]
    constraints: list[str] = field(default_factory=list)
    pre_resolve_contacts: Optional[bool] = None
    reasoning: Optional[str] = None
    route_source: RouteSource = RouteSource.UNKNOWN
    should_generate_facts: Optional[bool] = None
    contact_references: list[str] | None = None
    workspace_relation: str | None = None
    workspace_note_kind: str = "follow_up"
    addressed_pending: list[int] = field(default_factory=list)
    discussion_sources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent.value,
            "confidence": self.confidence,
            "allowed_tool_groups": self.allowed_tool_groups,
            "constraints": self.constraints,
            "pre_resolve_contacts": self.pre_resolve_contacts,
            "contact_references": self.contact_references,
            "should_generate_facts": self.should_generate_facts,
            "reasoning": self.reasoning,
            "route_source": self.route_source.value,
        }


# Tool group mappings
# Keep this aligned with the canonical registry to avoid drift.
TOOL_GROUPS = dict(REGISTRY_TOOL_GROUPS)

# Intent to tool group mappings
INTENT_TOOL_MAP = {
    IntentType.CONVERSATIONAL: [],
    IntentType.MEMORY_SEARCH: ["memory", "resolution", "visual"],
    IntentType.DATA_QUERY: ["graph", "memory", "resolution"],
    IntentType.CONTACT_UPDATE: [],
    IntentType.CONTACT_LOOKUP: ["resolution", "memory", "visual"],
    IntentType.WEB_SEARCH: ["web", "visual"],
    IntentType.HOME_CONTROL: ["home"],
    IntentType.SKILL_EXECUTION: ["skills", "memory"],
    IntentType.SYSTEM_COMMAND: ["system"],
    IntentType.UNKNOWN: list(TOOL_GROUPS.keys()),  # All tools
}

# Intent-level fallback policy for contact pre-resolution. The LLM router is
# expected to decide per-query (see prompt below); these defaults only apply
# when the LLM omits the field or rule-based classification short-circuits.
# Conservative defaults: only pre-resolve when the intent itself is about a
# named person.
INTENT_PRE_RESOLVE_CONTACTS = {
    IntentType.CONVERSATIONAL: False,
    IntentType.MEMORY_SEARCH: False,
    IntentType.DATA_QUERY: False,
    IntentType.CONTACT_UPDATE: False,
    IntentType.CONTACT_LOOKUP: True,
    IntentType.WEB_SEARCH: False,
    IntentType.HOME_CONTROL: False,
    IntentType.SKILL_EXECUTION: False,
    IntentType.SYSTEM_COMMAND: False,
    IntentType.UNKNOWN: False,
}


class IntentRouter:
    """
    LLM-based intent router for task classification.

    Produces intent classification and hints via a separate LLM call.
    Tool visibility is controlled by the controller.
    """

    def __init__(
        self,
        llm_base_url: Optional[str] = None,
        llm_model: Optional[str] = None,
        llm_api_key: Optional[str] = None,
        llm_timeout: int = 20,
        enable_llm_routing: bool = True,
        llm_request_options: Optional[dict[str, Any]] = None,
    ):
        """
        Initialize the intent router.

        Args:
            llm_base_url: Base URL for LLM API (defaults to INTENT_ROUTER_BASE_URL or LLM_BASE_URL)
            llm_model: Model to use (defaults to INTENT_ROUTER_MODEL or LLM_CHAT_MODEL_FAST)
            llm_api_key: API key (defaults to INTENT_ROUTER_API_KEY or LLM_API_KEY)
            llm_timeout: Timeout for LLM calls (default 20s)
            enable_llm_routing: Whether to use LLM for classification (False = rule-based only)
        """
        self.llm_base_url = llm_base_url or os.getenv(
            "INTENT_ROUTER_BASE_URL", os.getenv("LLM_BASE_URL", "")
        )
        self.llm_model = llm_model or os.getenv(
            "INTENT_ROUTER_MODEL", os.getenv("LLM_CHAT_MODEL_FAST", "")
        )
        self.llm_api_key = llm_api_key or os.getenv(
            "INTENT_ROUTER_API_KEY", os.getenv("LLM_API_KEY", "")
        )
        self.llm_timeout = int(os.getenv("INTENT_ROUTER_TIMEOUT", str(llm_timeout)))
        self.enable_llm_routing = enable_llm_routing
        self.llm_request_options = {"reasoning_effort": "none"}
        self.llm_request_options.update(dict(llm_request_options or {}))
        self.rule_high_confidence_threshold = float(
            os.getenv("INTENT_ROUTER_RULE_HIGH_CONFIDENCE", "0.85")
        )
        decision_url = os.getenv("INTENT_ROUTER_DECISION_URL", "").strip()
        decision_model = os.getenv("INTENT_ROUTER_DECISION_MODEL", "").strip()
        self.decision_adapter = DecisionAdapter(
            endpoint=decision_url if decision_model else "",
            model=decision_model,
            timeout=float(os.getenv("INTENT_ROUTER_DECISION_TIMEOUT", "1.0")),
            api_key=os.getenv("INTENT_ROUTER_DECISION_API_KEY", ""),
        )

    def confidence_tier(self, confidence: float) -> str:
        """Map confidence into coarse routing tiers."""
        high = float(os.getenv("ROUTER_HIGH_CONFIDENCE_THRESHOLD", "0.80"))
        medium = float(os.getenv("ROUTER_MEDIUM_CONFIDENCE_THRESHOLD", "0.60"))
        if confidence >= high:
            return "high"
        if confidence >= medium:
            return "medium"
        return "low"

    @timed_workflow_stage("chat", "intent_routing")
    async def classify(
        self,
        question: str,
        conversation_history: Optional[list[dict[str, str]]] = None,
        *, workspace: dict[str, Any] | None = None,
    ) -> IntentClassification:
        """
        Classify the user's intent.

        Uses LLM-first classification, then rule-based fallback if LLM is
        disabled/unavailable or returns an error.

        Args:
            question: The user's question
            conversation_history: Optional conversation history for context

        Returns:
            IntentClassification with intent, tool groups, and constraints
        """
        start_time = trace.trace_router_start(question)

        # Conservative hybrid routing:
        # 1) high-precision deterministic match can short-circuit
        # 2) otherwise LLM handles open-ended language
        rule_result = self._rule_based_classify(question)
        strong_rule = rule_result and rule_result.confidence >= self.rule_high_confidence_threshold
        if strong_rule:
            # High-confidence deterministic routes are requests/commands, not
            # durable user assertions. Let the LLM router opt in for less
            # obvious personal statements.
            rule_result.should_generate_facts = False
        if strong_rule and not workspace:
            duration_ms = (perf_counter() - start_time) * 1000
            voice_progress("routing_complete", duration_ms=duration_ms)
            trace.trace_router_rule_match(
                rule_result.intent.value,
                rule_result.confidence,
                rule_result.reasoning or "",
                rule_result.allowed_tool_groups,
                duration_ms,
            )
            return rule_result

        if self.enable_llm_routing and (
            self.decision_adapter.endpoint or (self.llm_base_url and self.llm_model)
        ):
            trace.trace_router_llm_start()
            try:
                llm_start = perf_counter()
                kwargs = {"workspace": workspace} if workspace else {}
                llm_result = await asyncio.to_thread(
                    self._llm_classify, question, conversation_history, **kwargs,
                )
                llm_duration = (perf_counter() - llm_start) * 1000
                voice_progress("routing_complete", duration_ms=llm_duration, count=1)
                if strong_rule:
                    # Preserve deterministic command routing. Only use the
                    # classifier to relate this turn to the saved objective.
                    rule_result.workspace_relation = llm_result.workspace_relation
                    rule_result.workspace_note_kind = llm_result.workspace_note_kind
                    rule_result.addressed_pending = llm_result.addressed_pending
                    return rule_result
                trace.trace_router_llm_result(
                    llm_result.intent.value,
                    llm_result.confidence,
                    llm_result.reasoning,
                    llm_result.allowed_tool_groups,
                    llm_duration,
                )
                return llm_result
            except Exception as e:
                trace.trace_router_llm_error(type(e).__name__)

        # Fallback to rule-based result or unknown
        if rule_result:
            duration_ms = (perf_counter() - start_time) * 1000
            trace.trace_router_rule_match(
                rule_result.intent.value,
                rule_result.confidence,
                rule_result.reasoning or "",
                rule_result.allowed_tool_groups,
                duration_ms,
            )
            trace.trace_router_fallback(rule_result.intent.value, "Using rule-based result")
            return rule_result

        trace.trace_router_fallback(IntentType.UNKNOWN.value, "No classification match")
        return IntentClassification(
            intent=IntentType.UNKNOWN,
            confidence=0.5,
            allowed_tool_groups=list(TOOL_GROUPS.keys()),
            pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.UNKNOWN],
            reasoning="Fallback to all tools",
            route_source=RouteSource.FALLBACK,
        )

    def _rule_based_classify(self, question: str) -> Optional[IntentClassification]:
        """
        Simple rule-based classification using keywords.

        Returns None if confidence is too low for definitive classification.
        """
        q_lower = question.lower()

        # Only a complete, standalone request can bypass semantic routing.
        # Never swallow an appended retrieval request or device action.
        if re.fullmatch(
            r"\s*(?:(?:please|can you|could you|would you)\s+)*"
            r"(?:tell|give) me (?:(?:a|another|one|short|funny)\s+)*joke"
            r"(?:\s+please)?[.!?\s]*", q_lower,
        ):
            return IntentClassification(
                intent=IntentType.CONVERSATIONAL, confidence=0.98,
                allowed_tool_groups=[], pre_resolve_contacts=False,
                reasoning="Standalone conversational request", route_source=RouteSource.RULE,
            )

        # Home control patterns
        # Use word-aware regex matching and action-oriented phrases to avoid
        # substring and generic-term false positives.
        home_patterns = [
            r"\bturn\s+on\b",
            r"\bturn\s+off\b",
            r"\bswitch\s+(on|off)\b",
            r"\blights?\b",
            r"\blamps?\b",
            r"\bthermostat\b",
            r"\b(set|adjust|change)\s+(the\s+)?temperature\b",
            r"\bhome assistant\b",
            r"\bsmart home\b",
            r"\balexa\b",
            r"\bgoogle home\b",
            r"\bhvac\b",
            r"\ba/c\b",
            r"\bair conditioner\b",
            r"\bheater\b",
        ]
        home_action = re.match(
            r"\s*(?:(?:please|can you|could you|would you)\s+)*"
            r"(?:turn|switch|set|adjust|change|dim|brighten|open|close|lock|unlock)\b",
            q_lower,
        )
        if home_action and any(re.search(pattern, q_lower) for pattern in home_patterns):
            return IntentClassification(
                intent=IntentType.HOME_CONTROL,
                confidence=0.9,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.HOME_CONTROL],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.HOME_CONTROL],
                reasoning="Home control keywords detected",
                route_source=RouteSource.RULE,
            )

        # Web search patterns
        web_keywords = ["search the web", "look up online", "latest news", "news about"]
        if any(kw in q_lower for kw in web_keywords) or re.match(r"^\s*google\s+", q_lower):
            return IntentClassification(
                intent=IntentType.WEB_SEARCH,
                confidence=0.85,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.WEB_SEARCH],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.WEB_SEARCH],
                reasoning="Web search keywords detected",
                route_source=RouteSource.RULE,
            )

        pdf_keywords = [
            "create a pdf",
            "make a pdf",
            "give me a pdf",
            "generate a pdf",
            "pdf report",
            "downloadable pdf",
            "save as pdf",
        ]
        if any(kw in q_lower for kw in pdf_keywords):
            return IntentClassification(
                intent=IntentType.UNKNOWN,
                confidence=0.9,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.UNKNOWN],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.UNKNOWN],
                reasoning="PDF generation keywords detected",
                route_source=RouteSource.RULE,
            )

        if self._looks_like_personal_document_memory_query(question):
            return IntentClassification(
                intent=IntentType.MEMORY_SEARCH,
                confidence=0.93,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.MEMORY_SEARCH],
                pre_resolve_contacts=True,
                reasoning=(
                    "Personal document/memory query detected; likely needs memory graph "
                    "document retrieval with contact resolution"
                ),
                route_source=RouteSource.RULE,
            )

        # Contact/people patterns (high precision only)
        contact_patterns = [
            r"\bphone number\b",
            r"\bemail address\b",
            r"\bwho is\b",
            r"\bwho do i know\b",
            r"\brelationship[s]?\b",
            r"\bbirthday\b",
        ]
        if any(re.search(pattern, q_lower) for pattern in contact_patterns):
            return IntentClassification(
                intent=IntentType.CONTACT_LOOKUP,
                confidence=0.85,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.CONTACT_LOOKUP],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.CONTACT_LOOKUP],
                reasoning="Contact/people keywords detected",
                route_source=RouteSource.RULE,
            )

        # Memory search patterns (high precision only)
        memory_keywords = [
            "search memories",
            "find in memories",
            "look in my memories",
            "find my meetings",
            "meetings from",
            "last time i",
            "when did i",
        ]
        if any(kw in q_lower for kw in memory_keywords):
            return IntentClassification(
                intent=IntentType.MEMORY_SEARCH,
                confidence=0.8,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.MEMORY_SEARCH],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.MEMORY_SEARCH],
                reasoning="Memory search keywords detected",
                route_source=RouteSource.RULE,
            )

        # Data query/count patterns
        sql_keywords = [
            "how many",
            "count",
            "list all",
            "show all",
            "aggregate",
            "sum",
            "average",
            "total",
        ]
        archive_subject = re.search(
            r"\b(?:contacts?|meetings?|events?|documents?|notes?|todos?|tasks?|reminders?|"
            r"messages?|records?|my|our)\b", q_lower,
        )
        if archive_subject and (
            any(re.search(r"\b" + re.escape(kw) + r"\b", q_lower) for kw in sql_keywords)
            or re.search(r"\b(?:list|show)(?:\s+me)?\s+all\b", q_lower)
        ):
            return IntentClassification(
                intent=IntentType.DATA_QUERY,
                confidence=0.8,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.DATA_QUERY],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.DATA_QUERY],
                reasoning="Data query keywords detected",
                route_source=RouteSource.RULE,
            )

        # System command patterns
        system_keywords = [
            "run command",
            "execute",
            "bash",
            "shell",
            "curl",
            "script",
            "terminal",
        ]
        system_action = re.match(
            r"\s*(?:(?:please|can you|could you|would you)\s+)*"
            r"(?:run|execute|use|launch)\b", q_lower,
        )
        if system_action and any(re.search(r"\b" + re.escape(kw) + r"\b", q_lower) for kw in system_keywords):
            return IntentClassification(
                intent=IntentType.SYSTEM_COMMAND,
                confidence=0.85,
                allowed_tool_groups=INTENT_TOOL_MAP[IntentType.SYSTEM_COMMAND],
                pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.SYSTEM_COMMAND],
                reasoning="System command keywords detected",
                route_source=RouteSource.RULE,
            )

        # No clear match - return low confidence result
        return IntentClassification(
            intent=IntentType.UNKNOWN,
            confidence=0.4,
            allowed_tool_groups=list(TOOL_GROUPS.keys()),
            pre_resolve_contacts=INTENT_PRE_RESOLVE_CONTACTS[IntentType.UNKNOWN],
            reasoning="No clear keyword match",
            route_source=RouteSource.RULE,
        )

    def _llm_classify(
        self,
        question: str,
        conversation_history: Optional[list[dict[str, str]]] = None,
        *,
        workspace: dict[str, Any] | None = None,
    ) -> IntentClassification:
        from llm_context import CompactionPolicy
        from llm_helpers import call_llm_chat

        chat = partial(
            call_llm_chat,
            model=self.llm_model or None,
            timeout=self.llm_timeout,
            context_policy=CompactionPolicy(
                current_request=question, recent_dialogue_messages=12, target_input_tokens=12000,
            ),
            **self.llm_request_options,
        )
        result = self.decision_adapter.decide(
            routing_evidence(question, conversation_history, workspace),
            routing_questions(workspace),
            fallback_chat=chat,
            confidence_question="intent",
        )
        if result.answers.get("needs_saved_notes") is True and workspace and workspace.get("notes"):
            adapter = self.decision_adapter
            if result.provider == "structured_chat":
                adapter = replace(adapter, endpoint="")
            try:
                result = adapter.decide(
                    routing_evidence(question, conversation_history, workspace, include_notes=True),
                    routing_questions(workspace, ask_for_notes=False),
                    fallback_chat=chat,
                    confidence_question="intent",
                )
            except Exception as exc:
                trace.trace_router_llm_error(f"Routing with saved notes failed: {type(exc).__name__}")
        assert result.confidence is not None
        answers = result.answers
        intent = IntentType(answers["intent"])
        confidence = result.confidence
        pre_resolve = answers["pre_resolve_contacts"] is True
        if pre_resolve and self._looks_like_personal_document_memory_query(question, conversation_history):
            intent = IntentType.MEMORY_SEARCH
            confidence = max(confidence, 0.94)

        from messaging_normalization import Provider

        channels = tuple(p.value for p in Provider if answers.get(f"read_{p.value}"))
        messenger_sources = channels or (("message",) if answers.get("read_message") else ())
        discussion_sources = messenger_sources
        if messenger_sources and answers.get("read_event"):
            discussion_sources = ("event", *messenger_sources)
        return IntentClassification(
            intent=intent,
            confidence=confidence,
            discussion_sources=discussion_sources,
            allowed_tool_groups=INTENT_TOOL_MAP[intent],
            pre_resolve_contacts=pre_resolve,
            route_source=RouteSource(result.provider),
            workspace_relation=answers.get("workspace_relation"),
            workspace_note_kind=answers.get("workspace_note_kind", "follow_up"),
            addressed_pending=[
                index for index, _ in enumerate((workspace or {}).get("pending") or [])
                if answers.get(f"addressed_pending_{index}") is True
            ],
        )

    def _looks_like_personal_document_memory_query(
        self,
        question: str,
        conversation_history: Optional[list[dict[str, str]]] = None,
    ) -> bool:
        current = (question or "").strip().lower()
        if not current:
            return False

        history_text = " ".join(
            str(message.get("content") or "") for message in (conversation_history or [])[-4:]
        ).lower()
        combined = f"{history_text} {current}".strip()

        has_doc_term = contains_personal_document_term(combined)
        if not has_doc_term:
            return False

        has_family_reference = bool(FAMILY_RELATIONSHIP_PATTERN.search(combined))
        has_third_party_reference = bool(THIRD_PARTY_REFERENCE_PATTERN.search(current))
        has_possessive_reference = bool(re.search(r"\b(my|our)\b", current))
        has_memory_artifact_hint = any(
            phrase in current
            for phrase in (
                "we have a doc",
                "we have a document",
                "in my docs",
                "in my documents",
                "find the doc",
                "find the document",
            )
        )

        return bool(
            has_family_reference
            or (has_third_party_reference and history_text)
            or has_possessive_reference
            or has_memory_artifact_hint
        )

    def get_allowed_tools(self, classification: IntentClassification) -> list[str]:
        """Get flat list of allowed tool names from classification."""
        tools = []
        for group in [*classification.allowed_tool_groups, *ALWAYS_AVAILABLE_GROUPS]:
            tools.extend(TOOL_GROUPS.get(group, []))
        return list(set(tools))  # Deduplicate

    def get_all_tools(self) -> list[str]:
        """Get all available tools across all groups."""
        tools = []
        for group_tools in TOOL_GROUPS.values():
            tools.extend(group_tools)
        return list(set(tools))
