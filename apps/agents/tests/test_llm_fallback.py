"""Comprehensive unit & integration tests for centralized Gemini -> Groq fallback."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from pydantic import BaseModel

from src.llm.exceptions import (
    AIErrorKind,
    AIProvidersUnavailableError,
    classify_provider_error,
    is_fallback_eligible,
)
from src.llm.health import ProviderHealthManager
from src.llm.provider_manager import AIProviderManager, reset_provider_manager
from src.llm.providers import ProviderRegistry
from src.state import AgentState


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _FakeHTTPStatusError(Exception):
    def __init__(self, message: str, status_code: int, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status_code = status_code

        class _Resp:
            def __init__(self, code: int, hdrs: dict[str, str]):
                self.status_code = code
                self.headers = hdrs

        self.response = _Resp(status_code, headers or {})


class _FakeTimeoutError(TimeoutError):
    pass


class _FakeRedis:
    """Minimal in-memory Redis mock implementing get/set(ex, nx)/delete."""

    def __init__(self):
        self.store: dict[str, str] = {}

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def delete(self, *keys: str):
        removed = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                removed += 1
        return removed


class _FakeStructuredOutput:
    def __init__(self, schema: type[BaseModel], fn):
        self._schema = schema
        self._fn = fn

    def invoke(self, input_val: Any, config=None, **kwargs):
        data = self._fn(input_val)
        return self._schema(**data) if isinstance(data, dict) else data

    async def ainvoke(self, input_val: Any, config=None, **kwargs):
        return self.invoke(input_val, config=config, **kwargs)


class _ScriptedChatModel(BaseChatModel):
    """Scripted LangChain BaseChatModel supporting invoke, stream, tools, structured output."""

    name_tag: str = "fake"
    outcomes: list[Any] = []
    stream_outcomes: list[Any] = []
    structured_outcomes: list[Any] = []
    calls: list[list[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return f"fake-{self.name_tag}"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        def _run(input_val):
            msgs = (
                input_val
                if isinstance(input_val, list)
                else [HumanMessage(content=str(input_val))]
            )
            self.calls.append(msgs)
            outcome = self.structured_outcomes.pop(0) if self.structured_outcomes else {}
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return _FakeStructuredOutput(schema, _run)

    def _generate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs
    ) -> ChatResult:
        self.calls.append(messages)
        outcome = self.outcomes.pop(0) if self.outcomes else AIMessage(content="ok")
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, AIMessage):
            return ChatResult(generations=[ChatGeneration(message=outcome)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(outcome)))])

    def _stream(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs):
        self.calls.append(messages)
        script = self.stream_outcomes.pop(0) if self.stream_outcomes else ["hello"]
        for item in script:
            if isinstance(item, BaseException):
                raise item
            yield ChatGenerationChunk(message=AIMessageChunk(content=str(item)))


@pytest.fixture(autouse=True)
def _clean_env_and_manager(monkeypatch):
    reset_provider_manager()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("AI_FALLBACK_ENABLED", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_HOST", raising=False)
    yield
    reset_provider_manager()


# ---------------------------------------------------------------------------
# 1. Error classification tests
# ---------------------------------------------------------------------------


class TestErrorClassification:
    def test_retryable_errors_trigger_fallback(self):
        rate_err = classify_provider_error(_FakeHTTPStatusError("rate limited", 429))
        assert rate_err.kind == AIErrorKind.RATE_LIMIT
        quota_402 = classify_provider_error(_FakeHTTPStatusError("402 status code (no body)", 402))
        assert quota_402.kind == AIErrorKind.QUOTA_EXHAUSTED
        assert quota_402.retryable is True
        tpm_413 = classify_provider_error(
            _FakeHTTPStatusError("tokens per minute (TPM) exceeded", 413)
        )
        assert tpm_413.kind == AIErrorKind.RATE_LIMIT
        assert tpm_413.retryable is True
        quota_err = classify_provider_error(
            _FakeHTTPStatusError("You exceeded your current quota", 429)
        )
        assert quota_err.kind == AIErrorKind.QUOTA_EXHAUSTED
        assert is_fallback_eligible(_FakeHTTPStatusError("service unavailable", 503)) is True
        assert is_fallback_eligible(_FakeHTTPStatusError("bad gateway", 502)) is True
        assert is_fallback_eligible(_FakeHTTPStatusError("gateway timeout", 504)) is True
        assert is_fallback_eligible(_FakeHTTPStatusError("request timeout", 408)) is True
        assert is_fallback_eligible(_FakeTimeoutError("timed out")) is True
        assert is_fallback_eligible(ConnectionError("connection reset by peer")) is True

    def test_non_retryable_errors_do_not_trigger_fallback(self):
        assert is_fallback_eligible(_FakeHTTPStatusError("invalid api key", 401)) is False
        assert is_fallback_eligible(_FakeHTTPStatusError("forbidden", 403)) is False
        assert is_fallback_eligible(_FakeHTTPStatusError("bad request schema", 400)) is False
        assert is_fallback_eligible(_FakeHTTPStatusError("model not found", 404)) is False
        assert is_fallback_eligible(TypeError("unexpected bug")) is False


# ---------------------------------------------------------------------------
# 2. Centralized Provider Manager & Fallback scenarios
# ---------------------------------------------------------------------------


class TestFallbackBehavior:
    def _build_manager(self, gemini_model, groq_model, *, fake_now=None, redis_client=None):
        health = ProviderHealthManager(
            redis_client=redis_client,
            rate_limit_cooldown_s=30,
            quota_cooldown_s=300,
            transient_cooldown_s=45,
            time_fn=fake_now,
        )
        registry = ProviderRegistry(
            gemini_factory=lambda **_: gemini_model,
            groq_factory=lambda **_: groq_model,
        )
        return AIProviderManager(registry=registry, health=health)

    def test_gemini_success_does_not_invoke_groq(self):
        gemini = _ScriptedChatModel(name_tag="gemini", outcomes=[AIMessage(content="from-gemini")])
        groq = _ScriptedChatModel(name_tag="groq", outcomes=[AIMessage(content="from-groq")])
        mgr = self._build_manager(gemini, groq)

        res = mgr.get_chat_model().invoke([HumanMessage(content="hi")])
        assert res.content == "from-gemini"
        assert len(gemini.calls) == 1
        assert len(groq.calls) == 0

    def test_gemini_429_falls_back_to_groq(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeHTTPStatusError("Too many requests", 429)],
        )
        groq = _ScriptedChatModel(name_tag="groq", outcomes=[AIMessage(content="from-groq-429")])
        mgr = self._build_manager(gemini, groq)

        res = mgr.get_chat_model().invoke([HumanMessage(content="draft pitch")])
        assert res.content == "from-groq-429"
        assert len(gemini.calls) == 1
        assert len(groq.calls) == 1

    def test_groq_tpm_burst_falls_back_to_secondary_groq_model(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeHTTPStatusError("402 status code (no body)", 402)],
        )
        groq_primary = _ScriptedChatModel(
            name_tag="groq-120b",
            outcomes=[_FakeHTTPStatusError("Rate limit reached on tokens per minute (TPM)", 429)],
        )
        groq_secondary = _ScriptedChatModel(
            name_tag="groq-20b",
            outcomes=[AIMessage(content="from-groq-secondary-20b")],
        )

        class _MultiModelRegistry(ProviderRegistry):
            def get_model(
                self,
                provider: str,
                *,
                temperature: float = 0.0,
                streaming: bool = True,
                model_override: str | None = None,
                gemini_factory=None,
                groq_factory=None,
            ):
                if provider == "gemini":
                    return gemini
                return groq_secondary if model_override else groq_primary

        mgr = AIProviderManager(registry=_MultiModelRegistry(), health=ProviderHealthManager())
        res = mgr.get_chat_model().invoke([HumanMessage(content="hello")])
        assert res.content == "from-groq-secondary-20b"
        assert len(groq_primary.calls) == 1
        assert len(groq_secondary.calls) == 1

    def test_gemini_503_falls_back_to_groq(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeHTTPStatusError("Service unavailable", 503)],
        )
        groq = _ScriptedChatModel(name_tag="groq", outcomes=[AIMessage(content="from-groq-503")])
        mgr = self._build_manager(gemini, groq)

        res = mgr.get_chat_model().invoke([HumanMessage(content="hello")])
        assert res.content == "from-groq-503"
        assert len(groq.calls) == 1

    def test_gemini_timeout_falls_back_to_groq(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeTimeoutError("Gemini request timed out")],
        )
        groq = _ScriptedChatModel(
            name_tag="groq", outcomes=[AIMessage(content="from-groq-timeout")]
        )
        mgr = self._build_manager(gemini, groq)

        res = mgr.get_chat_model().invoke([HumanMessage(content="hello")])
        assert res.content == "from-groq-timeout"
        assert len(groq.calls) == 1

    def test_gemini_401_invalid_key_raises_without_groq_fallback(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeHTTPStatusError("Invalid API key", 401)],
        )
        groq = _ScriptedChatModel(name_tag="groq", outcomes=[AIMessage(content="should-not-run")])
        mgr = self._build_manager(gemini, groq)

        with pytest.raises(_FakeHTTPStatusError) as exc_info:
            mgr.get_chat_model().invoke([HumanMessage(content="hello")])
        assert exc_info.value.status_code == 401
        assert len(groq.calls) == 0

    def test_both_providers_unavailable_raises_controlled_error(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[_FakeHTTPStatusError("Rate limit", 429)],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            outcomes=[_FakeHTTPStatusError("Groq overloaded", 503)],
        )
        mgr = self._build_manager(gemini, groq)

        with pytest.raises(AIProvidersUnavailableError) as exc_info:
            mgr.get_chat_model().invoke([HumanMessage(content="hello")])
        assert exc_info.value.primary_provider == "gemini"
        assert exc_info.value.fallback_provider == "groq"

    def test_redis_circuit_breaker_cooldown_and_recovery(self):
        clock = [1000.0]
        fake_redis = _FakeRedis()
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[
                _FakeHTTPStatusError("Rate limit exceeded", 429),
                AIMessage(content="gemini-recovered"),
            ],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            outcomes=[
                AIMessage(content="groq-1"),
                AIMessage(content="groq-during-cooldown"),
            ],
        )
        mgr = self._build_manager(gemini, groq, fake_now=lambda: clock[0], redis_client=fake_redis)
        model = mgr.get_chat_model()

        # First call trips Gemini circuit breaker (30s cooldown) and uses Groq
        assert model.invoke([HumanMessage(content="q1")]).content == "groq-1"
        assert mgr.health.get_snapshot()["providers"]["gemini"]["state"] == "open"

        # Second call inside cooldown routes straight to Groq without calling Gemini again
        clock[0] = 1010.0
        assert model.invoke([HumanMessage(content="q2")]).content == "groq-during-cooldown"
        assert len(gemini.calls) == 1
        assert len(groq.calls) == 2

        # After cooldown expires, half-open probe succeeds and restores Gemini to closed
        clock[0] = 1035.0
        assert model.invoke([HumanMessage(content="q3")]).content == "gemini-recovered"
        assert len(gemini.calls) == 2
        assert mgr.health.get_snapshot()["providers"]["gemini"]["state"] == "closed"

    @pytest.mark.anyio
    async def test_half_open_concurrent_requests_send_only_one_probe(self):
        clock = [2000.0]
        fake_redis = _FakeRedis()
        health = ProviderHealthManager(
            redis_client=fake_redis,
            rate_limit_cooldown_s=10,
            time_fn=lambda: clock[0],
        )
        health.record_failure(
            "gemini",
            classify_provider_error(_FakeHTTPStatusError("429", 429)),
        )
        clock[0] = 2020.0

        probe_gate = asyncio.Event()
        release_probe = asyncio.Event()

        class _SlowProbeGemini(BaseChatModel):
            calls: int = 0

            @property
            def _llm_type(self) -> str:
                return "slow-probe"

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.calls += 1
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

            async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
                self.calls += 1
                probe_gate.set()
                await release_probe.wait()
                msg = AIMessage(content="gemini-probe-ok")
                return ChatResult(generations=[ChatGeneration(message=msg)])

        gemini = _SlowProbeGemini()
        groq = _ScriptedChatModel(
            name_tag="groq",
            outcomes=[AIMessage(content="groq-concurrent"), AIMessage(content="groq-concurrent-2")],
        )
        registry = ProviderRegistry(
            gemini_factory=lambda **_: gemini,
            groq_factory=lambda **_: groq,
        )
        mgr = AIProviderManager(registry=registry, health=health)
        model = mgr.get_chat_model()

        task1 = asyncio.create_task(model.ainvoke([HumanMessage(content="probe")]))
        await probe_gate.wait()

        # While task1 probes Gemini, concurrent task2 routes directly to Groq (no second probe)
        res2 = await model.ainvoke([HumanMessage(content="concurrent")])
        assert res2.content == "groq-concurrent"
        assert gemini.calls == 1

        release_probe.set()
        res1 = await task1
        assert res1.content == "gemini-probe-ok"
        assert health.get_snapshot()["providers"]["gemini"]["state"] == "closed"


# ---------------------------------------------------------------------------
# 3. Structured output, tool calling, LangGraph preservation, streaming
# ---------------------------------------------------------------------------


class _PitchSchema(BaseModel):
    subject: str
    body: str


class TestCapabilitiesAndLangGraph:
    def _build_manager(self, gemini, groq):
        return AIProviderManager(
            registry=ProviderRegistry(
                gemini_factory=lambda **_: gemini,
                groq_factory=lambda **_: groq,
            ),
            health=ProviderHealthManager(),
        )

    def test_structured_output_produces_valid_schema_on_fallback(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            structured_outcomes=[_FakeHTTPStatusError("429 quota", 429)],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            structured_outcomes=[{"subject": "Quick intro", "body": "Hi there"}],
        )
        mgr = self._build_manager(gemini, groq)

        structured = mgr.get_structured_model(_PitchSchema)
        result = structured.invoke([HumanMessage(content="Write a pitch")])
        assert isinstance(result, _PitchSchema)
        assert result.subject == "Quick intro"
        assert result.body == "Hi there"

    def test_langgraph_preserves_completed_tools_and_history_on_llm_fallback(self):
        tool_executions: list[str] = []

        @tool
        def fetch_campaigns_mock() -> str:
            """Return mock campaign list."""
            tool_executions.append("fetch_campaigns_mock")
            return json.dumps([{"id": "c1", "title": "Q4 SaaS"}])

        # Step 1: Gemini requests tool; Step 2 (after tool ran): Gemini hits 429 -> Groq answers
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            outcomes=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "fetch_campaigns_mock", "args": {}, "id": "call_1"}],
                ),
                _FakeHTTPStatusError("Quota exceeded", 429),
            ],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            outcomes=[
                AIMessage(content="You have 1 campaign: Q4 SaaS."),
                AIMessage(content="Its ID is c1."),
            ],
        )
        mgr = self._build_manager(gemini, groq)
        llm = mgr.get_chat_model(tools=[fetch_campaigns_mock])

        def reason_node(state: AgentState, config):
            resp = llm.invoke(state.messages, config=config)
            return {"messages": [resp]}

        def should_continue(state: AgentState):
            last = state.messages[-1]
            return "act" if getattr(last, "tool_calls", None) else END

        builder = StateGraph(AgentState)
        builder.add_node("reason", reason_node)
        builder.add_node("act", ToolNode([fetch_campaigns_mock]))
        builder.set_entry_point("reason")
        builder.add_conditional_edges("reason", should_continue, {"act": "act", END: END})
        builder.add_edge("act", "reason")
        graph = builder.compile(checkpointer=MemorySaver())

        cfg = {"configurable": {"thread_id": "thread-keep-history"}}
        out = graph.invoke(
            AgentState(messages=[HumanMessage(content="List campaigns")]), config=cfg
        )

        # Tool executed ONCE even though post-tool LLM call failed over from Gemini to Groq
        assert tool_executions == ["fetch_campaigns_mock"]
        assert out["messages"][-1].content == "You have 1 campaign: Q4 SaaS."

        # Follow-up turn during Gemini cooldown retains full conversation history via MemorySaver
        out2 = graph.invoke(
            AgentState(messages=[HumanMessage(content="What was its ID?")]),
            config=cfg,
        )
        assert out2["messages"][-1].content == "Its ID is c1."
        assert any(m.content == "List campaigns" for m in groq.calls[-1])

    @pytest.mark.anyio
    async def test_streaming_pre_chunk_failure_switches_cleanly_without_mixing(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            stream_outcomes=[[_FakeHTTPStatusError("429", 429)]],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            stream_outcomes=[["Groq ", "clean ", "stream"]],
        )
        mgr = self._build_manager(gemini, groq)
        model = mgr.get_chat_model()

        chunks = []
        async for chunk in model.astream([HumanMessage(content="stream test")]):
            if chunk.content:
                chunks.append(chunk.content)

        assert "".join(chunks) == "Groq clean stream"

    @pytest.mark.anyio
    async def test_streaming_mid_stream_failure_never_appends_groq_to_gemini(self):
        gemini = _ScriptedChatModel(
            name_tag="gemini",
            stream_outcomes=[["Partial ", _FakeHTTPStatusError("503 mid stream", 503)]],
        )
        groq = _ScriptedChatModel(
            name_tag="groq",
            stream_outcomes=[["SHOULD NOT APPEND"]],
        )
        mgr = self._build_manager(gemini, groq)
        model = mgr.get_chat_model()

        collected = []
        with pytest.raises(_FakeHTTPStatusError):
            async for chunk in model.astream([HumanMessage(content="stream test")]):
                if chunk.content:
                    collected.append(chunk.content)

        assert collected == ["Partial "]
        assert len(groq.calls) == 0


# ---------------------------------------------------------------------------
# 4. FastAPI & Agent wiring verification
# ---------------------------------------------------------------------------


class TestFastAPIAndWiring:
    def test_agent_get_llm_uses_centralized_provider_manager(self):
        import src.agent as agent_module

        with patch("src.agent.get_provider_manager") as mock_get_mgr:
            mock_mgr = mock_get_mgr.return_value
            agent_module._get_llm()
            mock_get_mgr.assert_called_once()
            mock_mgr.get_chat_model.assert_called_once()

    def test_llm_health_endpoint_exposes_provider_status_without_secrets(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-value")
        monkeypatch.setenv("GROQ_API_KEY", "secret-groq-value")

        from src.server import app

        client = TestClient(app)
        response = client.get("/health/llm")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["llm"]["primary_provider"] == "gemini"
        assert body["llm"]["fallback_provider"] == "groq"
        assert body["llm"]["configured"] == {"gemini": True, "groq": True}
        dumped = json.dumps(body)
        assert "secret-gemini-value" not in dumped
        assert "secret-groq-value" not in dumped
