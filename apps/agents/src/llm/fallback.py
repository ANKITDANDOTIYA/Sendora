"""LangChain/LangGraph-compatible fallback chat and structured-output wrappers."""

from __future__ import annotations

import logging
import os
import uuid
from contextvars import ContextVar
from typing import Any, AsyncIterator, Callable, Iterator, Sequence

from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableBinding, RunnableConfig
from pydantic import BaseModel, ConfigDict, PrivateAttr

from src.llm.exceptions import (
    AIConfigurationError,
    AIProvidersUnavailableError,
    ClassifiedProviderError,
    classify_provider_error,
)
from src.llm.health import ExecutionSlot, ProviderHealthManager
from src.llm.providers import (
    ProviderConfig,
    ProviderRegistry,
    resolve_groq_fallback_model,
    resolve_groq_model,
)

logger = logging.getLogger("sendora.llm.fallback")

_correlation_id_var: ContextVar[str | None] = ContextVar("sendora_llm_correlation_id", default=None)


def _resolve_correlation_id(config: RunnableConfig | None = None) -> str:
    if config and isinstance(config, dict):
        cfg = config.get("configurable") or {}
        cid = cfg.get("correlation_id") or cfg.get("thread_id")
        if cid:
            return str(cid)
    current = _correlation_id_var.get()
    if current:
        return current
    return uuid.uuid4().hex[:12]


def _unwrap_bound_model(bound_or_model: Any) -> tuple[Any, dict[str, Any]]:
    """Split a RunnableBinding(bound=model, kwargs={...}) into (model, bound_kwargs)."""
    if isinstance(bound_or_model, RunnableBinding):
        return bound_or_model.bound, dict(bound_or_model.kwargs or {})
    return bound_or_model, {}


def _has_meaningful_content(chunk: ChatGenerationChunk) -> bool:
    msg = getattr(chunk, "message", None)
    if msg is None:
        return False
    content = getattr(msg, "content", "")
    if isinstance(content, str) and content != "":
        return True
    if isinstance(content, list) and len(content) > 0:
        return True
    if getattr(msg, "tool_call_chunks", None) or getattr(msg, "tool_calls", None):
        return True
    return False


class ResilientStructuredRunnable(Runnable):
    """Runnable wrapping `.with_structured_output()` with Gemini -> Groq fallback."""

    def __init__(
        self,
        chat_model: "ResilientChatModel",
        schema: dict[str, Any] | type[BaseModel],
        *,
        method: str | None = None,
        include_raw: bool = False,
        strict: bool | None = None,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> None:
        self._chat_model = chat_model
        self._schema = schema
        self._method = method
        self._include_raw = include_raw
        self._strict = strict
        self._extra_kwargs = dict(extra_kwargs or {})

    def _build_for_provider(
        self, provider: str, *, model_override: str | None = None
    ) -> Runnable:
        model = self._chat_model._get_raw_provider_model(
            provider, model_override=model_override
        )
        call_kwargs: dict[str, Any] = {
            "include_raw": self._include_raw,
            **self._extra_kwargs,
        }
        chosen_method = self._method
        chosen_strict = self._strict

        if provider == "groq":
            active_model = model_override or resolve_groq_model()
            supports_strict = ProviderRegistry.groq_supports_strict_json_schema(
                active_model
            )
            if chosen_method == "json_schema" and not supports_strict:
                logger.info(
                    "Adapting Groq structured output method from json_schema to json_mode model=%s",
                    active_model,
                )
                chosen_method = "json_mode"
                chosen_strict = None
            elif chosen_method == "json_schema" and chosen_strict is True and not supports_strict:
                chosen_strict = False

        if chosen_method is not None:
            call_kwargs["method"] = chosen_method
        if chosen_strict is not None:
            call_kwargs["strict"] = chosen_strict

        return model.with_structured_output(self._schema, **call_kwargs)

    def invoke(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        **kwargs: Any,
    ) -> Any:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            return self._chat_model._execute_with_fallback_sync(
                operation=f"{self._chat_model.operation_name}:structured_output",
                correlation_id=cid,
                fn=lambda provider, model_override=None: self._build_for_provider(
                    provider, model_override=model_override
                ).invoke(input, config=config, **kwargs),
            )
        finally:
            _correlation_id_var.reset(token)

    async def ainvoke(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        **kwargs: Any,
    ) -> Any:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            return await self._chat_model._execute_with_fallback_async(
                operation=f"{self._chat_model.operation_name}:structured_output",
                correlation_id=cid,
                fn=lambda provider, model_override=None: self._build_for_provider(
                    provider, model_override=model_override
                ).ainvoke(input, config=config, **kwargs),
            )
        finally:
            _correlation_id_var.reset(token)


class ResilientChatModel(BaseChatModel):
    """BaseChatModel wrapper routing primary Gemini requests with automatic Groq fallback."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    primary_provider: str = "gemini"
    fallback_provider: str = "groq"
    fallback_enabled: bool = True
    temperature: float = 0.0
    operation_name: str = "chat"

    _registry: ProviderRegistry = PrivateAttr()
    _health: ProviderHealthManager = PrivateAttr()
    _gemini_factory: Callable[..., Any] | None = PrivateAttr(default=None)
    _groq_factory: Callable[..., Any] | None = PrivateAttr(default=None)
    _bound_tools: Sequence[Any] | None = PrivateAttr(default=None)
    _bound_tool_choice: Any = PrivateAttr(default=None)
    _bound_tool_kwargs: dict[str, Any] = PrivateAttr(default_factory=dict)

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        health: ProviderHealthManager,
        primary_provider: str = "gemini",
        fallback_provider: str = "groq",
        fallback_enabled: bool = True,
        temperature: float = 0.0,
        operation_name: str = "chat",
        gemini_factory: Callable[..., Any] | None = None,
        groq_factory: Callable[..., Any] | None = None,
        bound_tools: Sequence[Any] | None = None,
        bound_tool_choice: Any = None,
        bound_tool_kwargs: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            primary_provider=primary_provider,
            fallback_provider=fallback_provider,
            fallback_enabled=fallback_enabled,
            temperature=temperature,
            operation_name=operation_name,
            **kwargs,
        )
        self._registry = registry
        self._health = health
        self._gemini_factory = gemini_factory
        self._groq_factory = groq_factory
        self._bound_tools = bound_tools
        self._bound_tool_choice = bound_tool_choice
        self._bound_tool_kwargs = dict(bound_tool_kwargs or {})

    @property
    def _llm_type(self) -> str:
        return "sendora-resilient-chat"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        cfg = ProviderConfig.from_env()
        return {
            "primary_provider": self.primary_provider,
            "fallback_provider": self.fallback_provider,
            "fallback_enabled": self.fallback_enabled,
            "gemini_model": cfg.gemini_model,
            "groq_model": cfg.groq_model,
            "operation_name": self.operation_name,
        }

    def _get_raw_provider_model(
        self, provider: str, *, model_override: str | None = None
    ) -> Any:
        return self._registry.get_model(
            provider,
            temperature=self.temperature,
            model_override=model_override,
            gemini_factory=self._gemini_factory,
            groq_factory=self._groq_factory,
        )

    def _get_provider_runnable(
        self, provider: str, *, model_override: str | None = None
    ) -> tuple[Any, dict[str, Any]]:
        raw = self._get_raw_provider_model(provider, model_override=model_override)
        if self._bound_tools is None:
            return raw, {}

        bind_kwargs = dict(self._bound_tool_kwargs)
        if self._bound_tool_choice is not None:
            bind_kwargs["tool_choice"] = self._bound_tool_choice
        bound = raw.bind_tools(self._bound_tools, **bind_kwargs)
        return _unwrap_bound_model(bound)

    def _secondary_groq_model(self) -> str | None:
        if self.fallback_provider != "groq":
            return None
        # Skip automatic secondary Groq attempt when a single test mock factory is injected.
        if self._groq_factory is not None or self._registry._groq_factory is not None:
            return None
        return resolve_groq_fallback_model()

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable | Any],
        *,
        tool_choice: dict | str | bool | None = None,
        **kwargs: Any,
    ) -> "ResilientChatModel":
        """Bind tools onto a cloned ResilientChatModel without losing fallback protection."""
        return ResilientChatModel(
            registry=self._registry,
            health=self._health,
            primary_provider=self.primary_provider,
            fallback_provider=self.fallback_provider,
            fallback_enabled=self.fallback_enabled,
            temperature=self.temperature,
            operation_name=self.operation_name,
            gemini_factory=self._gemini_factory,
            groq_factory=self._groq_factory,
            bound_tools=list(tools),
            bound_tool_choice=tool_choice,
            bound_tool_kwargs=kwargs,
        )

    def with_structured_output(
        self,
        schema: dict[str, Any] | type[BaseModel],
        *,
        method: str | None = None,
        include_raw: bool = False,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> ResilientStructuredRunnable:
        """Return a structured-output Runnable protected by Gemini -> Groq fallback."""
        return ResilientStructuredRunnable(
            self,
            schema,
            method=method,
            include_raw=include_raw,
            strict=strict,
            extra_kwargs=kwargs,
        )

    def invoke(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AIMessage:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            return super().invoke(input, config=config, stop=stop, **kwargs)
        finally:
            _correlation_id_var.reset(token)

    async def ainvoke(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AIMessage:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            return await super().ainvoke(input, config=config, stop=stop, **kwargs)
        finally:
            _correlation_id_var.reset(token)

    def stream(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> Iterator[AIMessageChunk]:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            yield from super().stream(input, config=config, stop=stop, **kwargs)
        finally:
            _correlation_id_var.reset(token)

    async def astream(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[AIMessageChunk]:
        cid = _resolve_correlation_id(config)
        token = _correlation_id_var.set(cid)
        try:
            async for chunk in super().astream(input, config=config, stop=stop, **kwargs):
                yield chunk
        finally:
            _correlation_id_var.reset(token)

    def _can_fallback(self) -> bool:
        if not self.fallback_enabled or not self.fallback_provider:
            return False
        if self.fallback_provider == "groq" and self._groq_factory is None:
            if not os.getenv("GROQ_API_KEY", "").strip():
                return False
        return True

    def _plan_execution(
        self, operation: str, correlation_id: str
    ) -> tuple[str, ExecutionSlot, bool]:
        """Select initial provider based on circuit breaker and half-open probe state."""
        slot = self._health.acquire_execution_slot(self.primary_provider)
        if slot.allowed:
            logger.info(
                "ai_provider_selected provider=%s slot=%s operation=%s correlation_id=%s",
                self.primary_provider,
                slot.reason,
                operation,
                correlation_id,
            )
            return self.primary_provider, slot, False

        if self._can_fallback():
            logger.warning(
                "ai_fallback_activated reason=%s primary=%s fallback=%s "
                "operation=%s correlation_id=%s",
                slot.reason,
                self.primary_provider,
                self.fallback_provider,
                operation,
                correlation_id,
            )
            return self.fallback_provider, slot, True

        logger.info(
            "ai_provider_selected provider=%s slot=fallback_unavailable "
            "operation=%s correlation_id=%s",
            self.primary_provider,
            operation,
            correlation_id,
        )
        return (
            self.primary_provider,
            ExecutionSlot(allowed=True, reason="fallback_unavailable"),
            False,
        )

    def _handle_primary_exception(
        self,
        exc: BaseException,
        *,
        slot: ExecutionSlot,
        operation: str,
        correlation_id: str,
    ) -> ClassifiedProviderError:
        classified = classify_provider_error(exc)

        if not classified.retryable:
            self._health.release_probe(self.primary_provider, slot.probe_token)
            logger.error(
                "ai_primary_non_retryable_error provider=%s error_kind=%s "
                "status=%s operation=%s correlation_id=%s",
                self.primary_provider,
                classified.kind.value,
                classified.status_code,
                operation,
                correlation_id,
            )
            raise exc

        logger.warning(
            "ai_primary_failure provider=%s error_kind=%s status=%s operation=%s correlation_id=%s",
            self.primary_provider,
            classified.kind.value,
            classified.status_code,
            operation,
            correlation_id,
        )
        self._health.record_failure(
            self.primary_provider,
            classified,
            is_probe=slot.is_probe,
            probe_token=slot.probe_token,
            correlation_id=correlation_id,
        )

        if not self._can_fallback():
            raise exc

        logger.warning(
            "ai_fallback_activated reason=%s primary=%s fallback=%s operation=%s correlation_id=%s",
            classified.kind.value,
            self.primary_provider,
            self.fallback_provider,
            operation,
            correlation_id,
        )
        return classified

    def _is_primary_config_error(self, exc: BaseException) -> bool:
        return (
            isinstance(exc, AIConfigurationError)
            and self.primary_provider in str(exc).upper()
        )

    def _invoke_provider_generate(
        self,
        provider: str,
        messages: list[BaseMessage],
        *,
        stop: list[str] | None,
        run_manager: CallbackManagerForLLMRun | None,
        model_override: str | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        model, bound_kwargs = self._get_provider_runnable(
            provider, model_override=model_override
        )
        merged_kwargs = {**bound_kwargs, **kwargs}
        if hasattr(model, "_generate"):
            return model._generate(messages, stop=stop, run_manager=run_manager, **merged_kwargs)
        result = model.invoke(messages, **merged_kwargs)
        if isinstance(result, ChatResult):
            return result
        if isinstance(result, AIMessage):
            return ChatResult(generations=[ChatGeneration(message=result)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(result)))])

    async def _invoke_provider_agenerate(
        self,
        provider: str,
        messages: list[BaseMessage],
        *,
        stop: list[str] | None,
        run_manager: AsyncCallbackManagerForLLMRun | None,
        model_override: str | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        model, bound_kwargs = self._get_provider_runnable(
            provider, model_override=model_override
        )
        merged_kwargs = {**bound_kwargs, **kwargs}
        if hasattr(model, "_agenerate"):
            return await model._agenerate(
                messages, stop=stop, run_manager=run_manager, **merged_kwargs
            )
        if hasattr(model, "ainvoke"):
            result = await model.ainvoke(messages, **merged_kwargs)
        else:
            result = model.invoke(messages, **merged_kwargs)
        if isinstance(result, ChatResult):
            return result
        if isinstance(result, AIMessage):
            return ChatResult(generations=[ChatGeneration(message=result)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(result)))])

    def _call_fallback_sync(
        self,
        fn: Callable[..., Any],
        *,
        operation: str,
        correlation_id: str,
    ) -> Any:
        try:
            return fn(self.fallback_provider, None)
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            alt_model = self._secondary_groq_model()
            if fb_classified.retryable and alt_model:
                logger.warning(
                    "ai_groq_model_fallback from=%s to=%s reason=%s "
                    "operation=%s correlation_id=%s",
                    resolve_groq_model(),
                    alt_model,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                return fn(self.fallback_provider, alt_model)
            raise

    async def _call_fallback_async(
        self,
        fn: Callable[..., Any],
        *,
        operation: str,
        correlation_id: str,
    ) -> Any:
        try:
            return await fn(self.fallback_provider, None)
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            alt_model = self._secondary_groq_model()
            if fb_classified.retryable and alt_model:
                logger.warning(
                    "ai_groq_model_fallback from=%s to=%s reason=%s "
                    "operation=%s correlation_id=%s",
                    resolve_groq_model(),
                    alt_model,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                return await fn(self.fallback_provider, alt_model)
            raise

    def _execute_with_fallback_sync(
        self,
        *,
        operation: str,
        correlation_id: str,
        fn: Callable[..., Any],
    ) -> Any:
        selected, slot, skipped_primary = self._plan_execution(operation, correlation_id)

        if skipped_primary:
            try:
                res = self._call_fallback_sync(
                    fn, operation=operation, correlation_id=correlation_id
                )
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    correlation_id,
                )
                return res
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                raise AIProvidersUnavailableError(
                    f"AI request failed: {self.primary_provider} is in cooldown and "
                    f"{self.fallback_provider} failed ({fb_classified.kind.value}).",
                    primary_provider=self.primary_provider,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

        try:
            res = fn(selected, None)
            self._health.record_success(
                selected,
                is_probe=slot.is_probe,
                probe_token=slot.probe_token,
                correlation_id=correlation_id,
            )
            return res
        except Exception as primary_exc:
            if self._is_primary_config_error(primary_exc):
                self._health.release_probe(self.primary_provider, slot.probe_token)
                raise

            primary_classified = self._handle_primary_exception(
                primary_exc,
                slot=slot,
                operation=operation,
                correlation_id=correlation_id,
            )

            try:
                res = self._call_fallback_sync(
                    fn, operation=operation, correlation_id=correlation_id
                )
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    correlation_id,
                )
                return res
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                raise AIProvidersUnavailableError(
                    f"Both {self.primary_provider} ({primary_classified.kind.value}) and "
                    f"{self.fallback_provider} ({fb_classified.kind.value}) failed.",
                    primary_provider=self.primary_provider,
                    primary_error=primary_classified,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

    async def _execute_with_fallback_async(
        self,
        *,
        operation: str,
        correlation_id: str,
        fn: Callable[..., Any],
    ) -> Any:
        selected, slot, skipped_primary = self._plan_execution(operation, correlation_id)

        if skipped_primary:
            try:
                res = await self._call_fallback_async(
                    fn, operation=operation, correlation_id=correlation_id
                )
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    correlation_id,
                )
                return res
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                raise AIProvidersUnavailableError(
                    f"AI request failed: {self.primary_provider} is in cooldown and "
                    f"{self.fallback_provider} failed ({fb_classified.kind.value}).",
                    primary_provider=self.primary_provider,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

        try:
            res = await fn(selected, None)
            self._health.record_success(
                selected,
                is_probe=slot.is_probe,
                probe_token=slot.probe_token,
                correlation_id=correlation_id,
            )
            return res
        except Exception as primary_exc:
            if self._is_primary_config_error(primary_exc):
                self._health.release_probe(self.primary_provider, slot.probe_token)
                raise

            primary_classified = self._handle_primary_exception(
                primary_exc,
                slot=slot,
                operation=operation,
                correlation_id=correlation_id,
            )

            try:
                res = await self._call_fallback_async(
                    fn, operation=operation, correlation_id=correlation_id
                )
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    correlation_id,
                )
                return res
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                raise AIProvidersUnavailableError(
                    f"Both {self.primary_provider} ({primary_classified.kind.value}) and "
                    f"{self.fallback_provider} ({fb_classified.kind.value}) failed.",
                    primary_provider=self.primary_provider,
                    primary_error=primary_classified,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        cid = _resolve_correlation_id()
        return self._execute_with_fallback_sync(
            operation=self.operation_name,
            correlation_id=cid,
            fn=lambda provider, model_override=None: self._invoke_provider_generate(
                provider,
                messages,
                stop=stop,
                run_manager=run_manager,
                model_override=model_override,
                **kwargs,
            ),
        )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        cid = _resolve_correlation_id()
        return await self._execute_with_fallback_async(
            operation=self.operation_name,
            correlation_id=cid,
            fn=lambda provider, model_override=None: self._invoke_provider_agenerate(
                provider,
                messages,
                stop=stop,
                run_manager=run_manager,
                model_override=model_override,
                **kwargs,
            ),
        )

    def _stream_provider_sync(
        self,
        provider: str,
        messages: list[BaseMessage],
        stop: list[str] | None,
        *,
        model_override: str | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        model, bound_kwargs = self._get_provider_runnable(
            provider, model_override=model_override
        )
        merged_kwargs = {**bound_kwargs, **kwargs}
        if hasattr(model, "_stream"):
            yield from model._stream(messages, stop=stop, run_manager=None, **merged_kwargs)
            return

        if hasattr(model, "stream"):
            for msg_chunk in model.stream(messages, **merged_kwargs):
                if isinstance(msg_chunk, ChatGenerationChunk):
                    yield msg_chunk
                elif isinstance(msg_chunk, AIMessageChunk):
                    yield ChatGenerationChunk(message=msg_chunk)
                elif isinstance(msg_chunk, AIMessage):
                    yield ChatGenerationChunk(
                        message=AIMessageChunk(
                            content=msg_chunk.content,
                            tool_calls=getattr(msg_chunk, "tool_calls", []),
                        )
                    )
            return

        res = model._generate(messages, stop=stop, **merged_kwargs)
        for gen in res.generations:
            msg = gen.message
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=msg.content,
                    tool_calls=getattr(msg, "tool_calls", []),
                )
            )

    async def _stream_provider_async(
        self,
        provider: str,
        messages: list[BaseMessage],
        stop: list[str] | None,
        *,
        model_override: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        model, bound_kwargs = self._get_provider_runnable(
            provider, model_override=model_override
        )
        merged_kwargs = {**bound_kwargs, **kwargs}
        if hasattr(model, "_astream"):
            async for chunk in model._astream(
                messages, stop=stop, run_manager=None, **merged_kwargs
            ):
                yield chunk
            return

        if hasattr(model, "astream"):
            async for msg_chunk in model.astream(messages, **merged_kwargs):
                if isinstance(msg_chunk, ChatGenerationChunk):
                    yield msg_chunk
                elif isinstance(msg_chunk, AIMessageChunk):
                    yield ChatGenerationChunk(message=msg_chunk)
                elif isinstance(msg_chunk, AIMessage):
                    yield ChatGenerationChunk(
                        message=AIMessageChunk(
                            content=msg_chunk.content,
                            tool_calls=getattr(msg_chunk, "tool_calls", []),
                        )
                    )
            return

        res = await model._agenerate(messages, stop=stop, **merged_kwargs)
        for gen in res.generations:
            msg = gen.message
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=msg.content,
                    tool_calls=getattr(msg, "tool_calls", []),
                )
            )

    def _stream_fallback_sync(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None,
        *,
        operation: str,
        correlation_id: str,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yielded_fb = False
        buffered_empty: list[ChatGenerationChunk] = []
        try:
            for chunk in self._stream_provider_sync(
                self.fallback_provider, messages, stop, **kwargs
            ):
                if not yielded_fb and not _has_meaningful_content(chunk):
                    buffered_empty.append(chunk)
                    continue
                if buffered_empty:
                    for b in buffered_empty:
                        yield b
                    buffered_empty.clear()
                yielded_fb = True
                yield chunk
            for b in buffered_empty:
                yield b
            return
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            alt_model = self._secondary_groq_model()
            if not yielded_fb and fb_classified.retryable and alt_model:
                logger.warning(
                    "ai_groq_model_fallback from=%s to=%s reason=%s "
                    "operation=%s correlation_id=%s",
                    resolve_groq_model(),
                    alt_model,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                yield from self._stream_provider_sync(
                    self.fallback_provider,
                    messages,
                    stop,
                    model_override=alt_model,
                    **kwargs,
                )
                return
            raise

    async def _stream_fallback_async(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None,
        *,
        operation: str,
        correlation_id: str,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        yielded_fb = False
        buffered_empty: list[ChatGenerationChunk] = []
        try:
            async for chunk in self._stream_provider_async(
                self.fallback_provider, messages, stop, **kwargs
            ):
                if not yielded_fb and not _has_meaningful_content(chunk):
                    buffered_empty.append(chunk)
                    continue
                if buffered_empty:
                    for b in buffered_empty:
                        yield b
                    buffered_empty.clear()
                yielded_fb = True
                yield chunk
            for b in buffered_empty:
                yield b
            return
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            alt_model = self._secondary_groq_model()
            if not yielded_fb and fb_classified.retryable and alt_model:
                logger.warning(
                    "ai_groq_model_fallback from=%s to=%s reason=%s "
                    "operation=%s correlation_id=%s",
                    resolve_groq_model(),
                    alt_model,
                    fb_classified.kind.value,
                    operation,
                    correlation_id,
                )
                async for chunk in self._stream_provider_async(
                    self.fallback_provider,
                    messages,
                    stop,
                    model_override=alt_model,
                    **kwargs,
                ):
                    yield chunk
                return
            raise

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        """Stream chunks while guaranteeing never to mix Gemini and Groq output."""
        cid = _resolve_correlation_id()
        operation = f"{self.operation_name}:stream"
        selected, slot, skipped_primary = self._plan_execution(operation, cid)

        if skipped_primary:
            try:
                yield from self._stream_fallback_sync(
                    messages,
                    stop,
                    operation=operation,
                    correlation_id=cid,
                    **kwargs,
                )
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    cid,
                )
                return
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    cid,
                )
                raise AIProvidersUnavailableError(
                    f"Streaming failed: {self.primary_provider} is in cooldown and "
                    f"{self.fallback_provider} failed ({fb_classified.kind.value}).",
                    primary_provider=self.primary_provider,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

        yielded_any = False
        buffered_empty: list[ChatGenerationChunk] = []
        try:
            for chunk in self._stream_provider_sync(selected, messages, stop, **kwargs):
                if not yielded_any and not _has_meaningful_content(chunk):
                    buffered_empty.append(chunk)
                    continue
                if buffered_empty:
                    for b in buffered_empty:
                        yield b
                    buffered_empty.clear()
                yielded_any = True
                yield chunk

            if buffered_empty:
                for b in buffered_empty:
                    yield b
                buffered_empty.clear()

            self._health.record_success(
                selected,
                is_probe=slot.is_probe,
                probe_token=slot.probe_token,
                correlation_id=cid,
            )
            return
        except Exception as primary_exc:
            if yielded_any:
                classified = classify_provider_error(primary_exc)
                if classified.retryable:
                    self._health.record_failure(
                        selected,
                        classified,
                        is_probe=slot.is_probe,
                        probe_token=slot.probe_token,
                        correlation_id=cid,
                    )
                else:
                    self._health.release_probe(selected, slot.probe_token)
                logger.error(
                    "ai_mid_stream_failure provider=%s error_kind=%s correlation_id=%s",
                    selected,
                    classified.kind.value,
                    cid,
                )
                raise

            primary_classified = self._handle_primary_exception(
                primary_exc,
                slot=slot,
                operation=operation,
                correlation_id=cid,
            )

        try:
            yield from self._stream_fallback_sync(
                messages,
                stop,
                operation=operation,
                correlation_id=cid,
                **kwargs,
            )
            logger.info(
                "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                self.fallback_provider,
                operation,
                cid,
            )
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            logger.error(
                "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                self.fallback_provider,
                fb_classified.kind.value,
                operation,
                cid,
            )
            raise AIProvidersUnavailableError(
                f"Both {self.primary_provider} ({primary_classified.kind.value}) and "
                f"{self.fallback_provider} ({fb_classified.kind.value}) failed during stream.",
                primary_provider=self.primary_provider,
                primary_error=primary_classified,
                fallback_provider=self.fallback_provider,
                fallback_error=fb_classified,
            ) from fb_exc

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Async stream chunks while guaranteeing never to mix Gemini and Groq output."""
        cid = _resolve_correlation_id()
        operation = f"{self.operation_name}:astream"
        selected, slot, skipped_primary = self._plan_execution(operation, cid)

        if skipped_primary:
            try:
                async for chunk in self._stream_fallback_async(
                    messages,
                    stop,
                    operation=operation,
                    correlation_id=cid,
                    **kwargs,
                ):
                    yield chunk
                logger.info(
                    "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    operation,
                    cid,
                )
                return
            except Exception as fb_exc:
                fb_classified = classify_provider_error(fb_exc)
                logger.error(
                    "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                    self.fallback_provider,
                    fb_classified.kind.value,
                    operation,
                    cid,
                )
                raise AIProvidersUnavailableError(
                    f"Streaming failed: {self.primary_provider} is in cooldown and "
                    f"{self.fallback_provider} failed ({fb_classified.kind.value}).",
                    primary_provider=self.primary_provider,
                    fallback_provider=self.fallback_provider,
                    fallback_error=fb_classified,
                ) from fb_exc

        yielded_any = False
        buffered_empty: list[ChatGenerationChunk] = []
        try:
            async for chunk in self._stream_provider_async(
                selected, messages, stop, **kwargs
            ):
                if not yielded_any and not _has_meaningful_content(chunk):
                    buffered_empty.append(chunk)
                    continue
                if buffered_empty:
                    for b in buffered_empty:
                        yield b
                    buffered_empty.clear()
                yielded_any = True
                yield chunk

            if buffered_empty:
                for b in buffered_empty:
                    yield b
                buffered_empty.clear()

            self._health.record_success(
                selected,
                is_probe=slot.is_probe,
                probe_token=slot.probe_token,
                correlation_id=cid,
            )
            return
        except Exception as primary_exc:
            if yielded_any:
                classified = classify_provider_error(primary_exc)
                if classified.retryable:
                    self._health.record_failure(
                        selected,
                        classified,
                        is_probe=slot.is_probe,
                        probe_token=slot.probe_token,
                        correlation_id=cid,
                    )
                else:
                    self._health.release_probe(selected, slot.probe_token)
                logger.error(
                    "ai_mid_stream_failure provider=%s error_kind=%s correlation_id=%s",
                    selected,
                    classified.kind.value,
                    cid,
                )
                raise

            primary_classified = self._handle_primary_exception(
                primary_exc,
                slot=slot,
                operation=operation,
                correlation_id=cid,
            )

        try:
            async for chunk in self._stream_fallback_async(
                messages,
                stop,
                operation=operation,
                correlation_id=cid,
                **kwargs,
            ):
                yield chunk
            logger.info(
                "ai_fallback_success provider=%s operation=%s correlation_id=%s",
                self.fallback_provider,
                operation,
                cid,
            )
        except Exception as fb_exc:
            fb_classified = classify_provider_error(fb_exc)
            logger.error(
                "ai_fallback_failure provider=%s error_kind=%s operation=%s correlation_id=%s",
                self.fallback_provider,
                fb_classified.kind.value,
                operation,
                cid,
            )
            raise AIProvidersUnavailableError(
                f"Both {self.primary_provider} ({primary_classified.kind.value}) and "
                f"{self.fallback_provider} ({fb_classified.kind.value}) failed during stream.",
                primary_provider=self.primary_provider,
                primary_error=primary_classified,
                fallback_provider=self.fallback_provider,
                fallback_error=fb_classified,
            ) from fb_exc
