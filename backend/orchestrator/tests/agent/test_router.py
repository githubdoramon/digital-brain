"""
Tests for IntentRouter.
"""

import json

import httpx
import pytest

from agent.router import (
    INTENT_TOOL_MAP,
    TOOL_GROUPS,
    IntentClassification,
    IntentRouter,
    IntentType,
    RouteSource,
)
from agent.tool_visibility_policy import confidence_tier


def test_shared_decision_model_across_runtime_features(monkeypatch):
    import intelligence_work_roles
    import knowledge_review_decisions
    import work_decisions

    monkeypatch.setenv("DECISION_MODEL", "  served-choice  ")
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.test/v1/")
    monkeypatch.setenv("LLM_API_KEY", "synthetic")
    router = IntentRouter().decision_adapter
    reviews = [knowledge_review_decisions.adapter(), intelligence_work_roles.decisions.adapter(),
               work_decisions.adapter()]
    for client in [router, *reviews]:
        assert client.model == "served-choice"
        assert client.endpoint == "https://gateway.test/v1/systemone"
        assert client.api_key == "synthetic"
        assert client.timeout == 4

    monkeypatch.setenv("DECISION_MODEL_API_KEY", "decision-only")
    assert work_decisions.adapter().api_key == "decision-only"
    monkeypatch.setenv("DECISION_MODEL_URL", " https://choice.test/v1/systemone ")
    monkeypatch.setenv("DECISION_MODEL_TIMEOUT", "2.5")
    monkeypatch.delenv("LLM_BASE_URL")
    for client in (IntentRouter().decision_adapter, knowledge_review_decisions.adapter(),
                   intelligence_work_roles.decisions.adapter(), work_decisions.adapter()):
        assert client.model == "served-choice"
        assert client.endpoint == "https://choice.test/v1/systemone"
        assert client.api_key == "decision-only"
        assert client.timeout == 2.5

    monkeypatch.delenv("DECISION_MODEL_API_KEY")
    assert IntentRouter().decision_adapter.api_key == ""
    assert work_decisions.adapter().api_key == ""


@pytest.mark.parametrize("timeout", ["", "invalid", "0", "-1", "inf", "nan"])
def test_decision_timeout_stays_bounded(monkeypatch, timeout):
    monkeypatch.setenv("DECISION_MODEL", "compact")
    monkeypatch.setenv("DECISION_MODEL_TIMEOUT", timeout)
    assert IntentRouter().decision_adapter.timeout == 4


@pytest.mark.parametrize("model", [None, "", "   "])
def test_no_implicit_decision_model_even_for_muse(monkeypatch, model):
    import knowledge_review_decisions
    import work_decisions

    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "muse-glimmer")
    monkeypatch.setenv("DECISION_MODEL_URL", "https://router.test/v1/systemone")
    if model is not None:
        monkeypatch.setenv("DECISION_MODEL", model)
    assert not IntentRouter().decision_adapter.endpoint
    assert knowledge_review_decisions.adapter() is None
    assert work_decisions.adapter() is None


@pytest.fixture
def decision_router(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "http://openchoice.test/v1/systemone")
    monkeypatch.setenv("DECISION_MODEL", "compact")
    monkeypatch.setenv("DECISION_MODEL_API_KEY", "decision-only")
    monkeypatch.setenv("DECISION_MODEL_TIMEOUT", "1.5")
    return IntentRouter(llm_base_url="http://chat.test/v1", llm_model="qwen")


@pytest.mark.asyncio
@pytest.mark.parametrize("native_failure", [None, "timeout", "invalid", "busy"])
async def test_standalone_decision_uses_same_contract_on_fallback(
    decision_router, monkeypatch, native_failure,
):
    question = "What did Alex prefer for the offsite?"
    sent = {}

    def post(url, *, json, **kwargs):
        sent.update(json)
        assert json["model"] == "compact"
        assert url == "http://openchoice.test/v1/systemone"
        assert kwargs["headers"]["Authorization"] == "Bearer decision-only"
        assert kwargs["timeout"] == 1.5
        if native_failure == "timeout":
            raise httpx.ReadTimeout("unavailable")
        request = httpx.Request("POST", url)
        if native_failure == "busy":
            return httpx.Response(503, request=request)
        probability = "true" if native_failure == "invalid" else 0.8
        return httpx.Response(200, request=request, json={"answers": {
            "intent": {"type": "choice", "choice": "memory_search", "probabilities": {"memory_search": 0.82}},
            **{key: {"type": "noul", "noul": 0.1} for key in json["questions"] if key.startswith("read_")},
            "pre_resolve_contacts": {"type": "noul", "noul": probability},
        }})

    def chat(messages, **kwargs):
        assert native_failure
        assert kwargs["model"] == "qwen"
        assert kwargs["sensitive_payload"] is True
        assert messages[-1]["content"] == sent["state"] == question
        assert json.loads(messages[0]["content"].split("\n", 1)[1]) == sent["questions"]
        schema = kwargs["response_format"]["json_schema"]["schema"]
        assert schema["properties"]["intent"]["enum"] == list(sent["questions"]["intent"]["criteria"])
        assert schema["properties"]["pre_resolve_contacts"] == {"type": "boolean"}
        return {"choices": [{"message": {
            "content": json.dumps({"intent": "memory_search", "pre_resolve_contacts": True, "confidence": 0.55,
                                   **{key: False for key in sent["questions"] if key.startswith("read_")}}),
        }}]}

    monkeypatch.setattr("decision_adapter.httpx.post", post)
    monkeypatch.setattr("llm_helpers.call_llm_chat", chat)
    result = await decision_router.classify(question)

    assert result.route_source is (RouteSource.STRUCTURED_CHAT if native_failure else RouteSource.OPENCHOICE)
    assert result.intent is IntentType.MEMORY_SEARCH
    assert result.confidence == (0.55 if native_failure else 0.82)
    assert confidence_tier(
        result.confidence, high_threshold=0.8, medium_threshold=0.6,
    ).value == ("low" if native_failure else "high")
    assert result.pre_resolve_contacts is True
    assert result.contact_references is None
    assert result.should_generate_facts is None


@pytest.mark.asyncio
async def test_invalid_fallback_uses_rule_result(decision_router, monkeypatch):
    def post(url, **kwargs):
        raise httpx.ConnectError("unavailable")

    def chat(messages, **kwargs):
        return {"choices": [{"message": {
            "content": '{"intent":"memory_search","pre_resolve_contacts":"false","confidence":0.8}',
        }}]}

    monkeypatch.setattr("decision_adapter.httpx.post", post)
    monkeypatch.setattr("llm_helpers.call_llm_chat", chat)
    result = await decision_router.classify("What did Alex prefer for the offsite?")
    assert result.route_source is RouteSource.RULE
    assert result.intent is IntentType.UNKNOWN
    assert result.pre_resolve_contacts is False


@pytest.mark.asyncio
async def test_openchoice_routes_existing_conversations_and_preserves_strong_rules(decision_router, monkeypatch):
    calls = []

    def post(url, *, json: dict, **kwargs):
        calls.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": {
            "intent": {"type": "choice", "choice": "contact_lookup", "probabilities": {"contact_lookup": 0.72}},
            **{key: {"type": "noul", "noul": 0.1} for key in json["questions"] if key.startswith("read_")},
            "pre_resolve_contacts": {"type": "noul", "noul": 0.12},
            "workspace_relation": {"type": "choice", "choice": "continue"},
            "workspace_note_kind": {"type": "choice", "choice": "correction"},
            "addressed_pending_0": {"type": "noul", "noul": 0.98},
            "addressed_pending_1": {"type": "noul", "noul": 0.10},
        }})

    monkeypatch.setattr("decision_adapter.httpx.post", post)
    assert (await decision_router.classify("Tell me a joke")).route_source is RouteSource.RULE
    assert not calls

    history = [{"role": "user", "content": "What did Alex prefer?"}]
    workspace = {"goal": "Look up Alex", "pending": ["Which Alex?", "Which preference?"]}
    result = await decision_router.classify("I meant Alex Carter.", history, workspace=workspace)
    assert len(calls) == 1
    assert calls[0]["model"] == "compact"
    state = json.loads(calls[0]["state"])
    assert state["current_request"] == "I meant Alex Carter."
    assert state["conversation"][0] == history[0]
    assert "Which Alex?" in state["conversation"][-1]["content"]
    assert result.route_source is RouteSource.OPENCHOICE
    assert result.workspace_relation == "continue"
    assert result.workspace_note_kind == "correction"
    assert result.addressed_pending == [0]
    assert result.confidence == 0.72


class TestIntentType:
    """Tests for IntentType enum."""

    def test_all_intent_types_exist(self):
        """Test all expected intent types are defined."""
        expected = [
            "memory_search",
            "data_query",
            "contact_lookup",
            "web_search",
            "home_control",
            "skill_execution",
            "system_command",
            "unknown",
        ]

        for intent in expected:
            assert IntentType(intent) is not None

    def test_intent_string_value(self):
        """Test IntentType string values."""
        assert IntentType.MEMORY_SEARCH.value == "memory_search"
        assert IntentType.DATA_QUERY.value == "data_query"
        assert IntentType.UNKNOWN.value == "unknown"


class TestIntentClassification:
    """Tests for IntentClassification dataclass."""

    def test_initialization(self):
        """Test IntentClassification creation."""
        classification = IntentClassification(
            intent=IntentType.MEMORY_SEARCH,
            confidence=0.95,
            allowed_tool_groups=["memory", "resolution"],
            constraints=["read_only"],
            reasoning="Memory search keywords detected",
        )

        assert classification.intent == IntentType.MEMORY_SEARCH
        assert classification.confidence == 0.95
        assert classification.allowed_tool_groups == ["memory", "resolution"]
        assert classification.constraints == ["read_only"]

    def test_to_dict(self):
        """Test IntentClassification serialization."""
        classification = IntentClassification(
            intent=IntentType.DATA_QUERY,
            confidence=0.8,
            allowed_tool_groups=["memory", "resolution"],
        )

        data = classification.to_dict()

        assert data["intent"] == "data_query"
        assert data["confidence"] == 0.8
        assert data["allowed_tool_groups"] == ["memory", "resolution"]


class TestToolGroups:
    """Tests for tool group mappings."""

    def test_all_groups_defined(self):
        """Test all expected tool groups exist."""
        expected_groups = [
            "memory",
            "graph",
            "resolution",
            "web",
            "home",
            "skills",
            "ui",
            "system",
        ]

        for group in expected_groups:
            assert group in TOOL_GROUPS

    def test_memory_group_tools(self):
        """Test memory group contains expected tools."""
        assert "search_memories" in TOOL_GROUPS["memory"]
        assert "get_events" in TOOL_GROUPS["memory"]
        assert "get_document" in TOOL_GROUPS["memory"]


class TestIntentToolMap:
    """Tests for intent to tool group mappings."""

    def test_memory_search_tools(self):
        """Test MEMORY_SEARCH intent has correct tool groups."""
        groups = INTENT_TOOL_MAP[IntentType.MEMORY_SEARCH]
        assert "memory" in groups
        assert "resolution" in groups
        assert "graph" not in groups

    def test_data_query_routes_to_graph(self):
        """DATA_QUERY should prefer the structured graph tool."""
        groups = INTENT_TOOL_MAP[IntentType.DATA_QUERY]
        assert "graph" in groups
        # memory remains as a semantic fallback for hybrid quantitative + qualitative queries
        assert "memory" in groups

    def test_fallback_has_visual_web_pdf_and_ui_tools(self):
        """Test fallback route has visual, creation, web, and UI tools."""
        groups = INTENT_TOOL_MAP[IntentType.UNKNOWN]
        assert {"memory", "resolution", "web", "visual", "pdf", "ui"} <= set(groups)

    def test_unknown_has_all_tools(self):
        """UNKNOWN remains the catch-all that exposes every tool group."""
        groups = INTENT_TOOL_MAP[IntentType.UNKNOWN]
        assert set(groups) == set(TOOL_GROUPS.keys())


class TestRuleBasedClassification:
    """Tests for rule-based intent classification."""

    @pytest.fixture
    def router(self):
        """Create router with LLM routing disabled."""
        return IntentRouter(enable_llm_routing=False)

    def test_home_control_keywords(self, router):
        """Test home control intent detection via rule-based."""
        questions = [
            "Turn on the living room lights",
            "Switch off the bedroom lamp",
            "Set thermostat to 72 degrees",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.HOME_CONTROL

    def test_contacts_query_with_account_does_not_route_to_home(self, router):
        """Regression: avoid matching 'ac' inside 'account'."""
        result = router._rule_based_classify("list me all contacts with a gmail account")
        assert result is not None
        assert result.intent == IntentType.DATA_QUERY

    @pytest.mark.parametrize(
        "question",
        [
            "show account details for john",
            "what are office hours for support?",
            "i need an AC adapter recommendation for my laptop",
            "can you help me switch careers",
        ],
    )
    def test_non_home_queries_do_not_route_to_home_control(self, router, question):
        """Regression: avoid generic-term false positives in home routing."""
        result = router._rule_based_classify(question)
        assert result is not None
        assert result.intent != IntentType.HOME_CONTROL

    def test_web_search_keywords(self, router):
        """Test web search intent detection via rule-based."""
        questions = [
            "Search the web for Python tutorials",
            "What is the latest news about AI?",
            "Look up online the weather forecast",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.WEB_SEARCH

    def test_memory_search_keywords(self, router):
        """Test memory search intent detection via rule-based."""
        questions = [
            "Search memories for project planning notes",
            "Find in memories my latest doctor visit",
            "When did I last talk to John?",
            "What are the glasses specs for my daughter?",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.MEMORY_SEARCH

    def test_data_query_keywords(self, router):
        """Test data query intent detection via rule-based."""
        questions = [
            "How many todos are completed?",
            "Count all reminders created this week",
            "Show aggregate totals for completed tasks",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.DATA_QUERY

    def test_greetings_do_not_disable_tools(self, router):
        """Greetings use the general fallback without disabling retrieval."""
        questions = [
            "Hello there",
            "Thanks for your help",
            "Good morning everyone",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.UNKNOWN

    def test_system_command_keywords(self, router):
        """Test system command intent detection via rule-based."""
        questions = [
            "Run command to list files",
            "Execute bash to show users",
            "Use curl to ping the server",
        ]

        for question in questions:
            result = router._rule_based_classify(question)
            assert result is not None
            assert result.intent == IntentType.SYSTEM_COMMAND


class TestGetAllowedTools:
    """Tests for tool filtering methods."""

    @pytest.fixture
    def router(self):
        return IntentRouter(enable_llm_routing=False)

    def test_get_allowed_tools_single_group(self, router):
        """Test getting tools for single group."""
        classification = IntentClassification(
            intent=IntentType.HOME_CONTROL,
            confidence=0.9,
            allowed_tool_groups=["home"],
        )

        tools = router.get_allowed_tools(classification)

        assert "home_assistant" in tools

    def test_get_allowed_tools_multiple_groups(self, router):
        """Test getting tools for multiple groups."""
        classification = IntentClassification(
            intent=IntentType.MEMORY_SEARCH,
            confidence=0.85,
            allowed_tool_groups=["memory", "resolution"],
        )

        tools = router.get_allowed_tools(classification)

        assert "search_memories" in tools
        assert "get_events" in tools
        assert "resolve_contacts" in tools

    def test_get_allowed_tools_empty_groups(self, router):
        """Test getting tools for no groups."""
        classification = IntentClassification(
            intent=IntentType.UNKNOWN,
            confidence=0.9,
            allowed_tool_groups=[],
        )

        tools = router.get_allowed_tools(classification)

        assert {"search_memories", "get_events", "lookup_contact", "query_graph"} <= set(tools)

    def test_get_all_tools(self, router):
        """Test getting all available tools."""
        tools = router.get_all_tools()

        # Should include tools from all groups
        assert "search_memories" in tools
        assert "resolve_contacts" in tools
        assert "web_search" in tools
        assert "home_assistant" in tools


class TestClassificationConfidence:
    """Tests for confidence handling."""

    @pytest.fixture
    def router(self):
        return IntentRouter(enable_llm_routing=False)

    def test_high_confidence_home_control(self, router):
        """Test high confidence for clear home control."""
        result = router._rule_based_classify("Turn on the kitchen lights")
        assert result.confidence >= 0.8

    def test_lower_confidence_ambiguous(self, router):
        """Test lower confidence for ambiguous queries."""
        result = router._rule_based_classify("What about that thing we discussed?")
        assert result.confidence < 0.8


class TestClassificationFlow:
    """Tests for LLM-first routing behavior."""

    @pytest.mark.asyncio
    async def test_classify_prefers_llm_before_rule_fallback(self, monkeypatch):
        router = IntentRouter(
            llm_base_url="http://localhost:11434/v1",
            llm_model="test-model",
            enable_llm_routing=True,
        )

        llm_result = IntentClassification(
            intent=IntentType.WEB_SEARCH,
            confidence=0.91,
            allowed_tool_groups=["web"],
            reasoning="LLM-selected intent",
        )

        monkeypatch.setattr(router, "_llm_classify", lambda *_args, **_kwargs: llm_result)
        monkeypatch.setattr(
            router,
            "_rule_based_classify",
            lambda *_args, **_kwargs: IntentClassification(
                intent=IntentType.MEMORY_SEARCH,
                confidence=0.8,
                allowed_tool_groups=["memory"],
                reasoning="rule",
            ),
        )

        result = await router.classify("What happened last week?")
        assert result.intent == IntentType.WEB_SEARCH

    @pytest.mark.asyncio
    async def test_classify_falls_back_to_rule_when_llm_errors(self, monkeypatch):
        router = IntentRouter(
            llm_base_url="http://localhost:11434/v1",
            llm_model="test-model",
            enable_llm_routing=True,
        )

        monkeypatch.setattr(
            router,
            "_llm_classify",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        monkeypatch.setattr(
            router,
            "_rule_based_classify",
            lambda *_args, **_kwargs: IntentClassification(
                intent=IntentType.MEMORY_SEARCH,
                confidence=0.8,
                allowed_tool_groups=["memory"],
                reasoning="rule",
            ),
        )

        result = await router.classify("Find meetings")
        assert result.intent == IntentType.MEMORY_SEARCH
