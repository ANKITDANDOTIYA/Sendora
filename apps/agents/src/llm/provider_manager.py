"""Centralized AI provider manager coordinating Gemini (primary) and Groq (fallback)."""

from __future__ import annotations

from threading import Lock
from typing import Any, Callable, Sequence

from src.llm.fallback import ResilientChatModel
from src.llm.health import ProviderHealthManager
from src.llm.providers import ProviderConfig, ProviderRegistry

_manager_lock = Lock()
_default_manager: "AIProviderManager | None" = None


class AIProviderManager:
    """Single entry point for obtaining resilient LangChain/LangGraph models and health status."""

    def __init__(
        self,
        *,
        registry: ProviderRegistry | None = None,
        health: ProviderHealthManager | None = None,
    ) -> None:
        self.registry = registry or ProviderRegistry()
        self.health = health or ProviderHealthManager()

    def get_config(self) -> ProviderConfig:
        return ProviderConfig.from_env()

    def get_chat_model(
        self,
        *,
        tools: Sequence[Any] | None = None,
        tool_choice: dict | str | bool | None = None,
        temperature: float = 0.0,
        operation_name: str = "chat",
        gemini_factory: Callable[..., Any] | None = None,
        groq_factory: Callable[..., Any] | None = None,
        validate_primary_key: bool = True,
        **bind_kwargs: Any,
    ) -> ResilientChatModel:
        """Return a ResilientChatModel bound to optional tools with Gemini -> Groq fallback."""
        cfg = self.get_config()
        if validate_primary_key:
            # Eagerly validate primary credentials when creating the chat model.
            self.registry.get_model(
                cfg.primary_provider,
                temperature=temperature,
                gemini_factory=gemini_factory,
                groq_factory=groq_factory,
            )

        model = ResilientChatModel(
            registry=self.registry,
            health=self.health,
            primary_provider=cfg.primary_provider,
            fallback_provider=cfg.fallback_provider,
            fallback_enabled=cfg.fallback_enabled,
            temperature=temperature,
            operation_name=operation_name,
            gemini_factory=gemini_factory,
            groq_factory=groq_factory,
        )
        if tools is not None:
            return model.bind_tools(tools, tool_choice=tool_choice, **bind_kwargs)
        return model

    def get_structured_model(
        self,
        schema: Any,
        *,
        method: str | None = None,
        include_raw: bool = False,
        strict: bool | None = None,
        temperature: float = 0.0,
        operation_name: str = "structured_output",
        gemini_factory: Callable[..., Any] | None = None,
        groq_factory: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        chat_model = self.get_chat_model(
            temperature=temperature,
            operation_name=operation_name,
            gemini_factory=gemini_factory,
            groq_factory=groq_factory,
        )
        return chat_model.with_structured_output(
            schema,
            method=method,
            include_raw=include_raw,
            strict=strict,
            **kwargs,
        )

    def get_health_snapshot(self) -> dict[str, Any]:
        cfg = self.get_config()
        snapshot = self.health.get_snapshot((cfg.primary_provider, cfg.fallback_provider))
        snapshot.update(
            {
                "primary_provider": cfg.primary_provider,
                "fallback_provider": cfg.fallback_provider,
                "fallback_enabled": cfg.fallback_enabled,
                "models": {
                    "gemini": cfg.gemini_model,
                    "groq": cfg.groq_model,
                },
                "configured": {
                    "gemini": cfg.gemini_configured,
                    "groq": cfg.groq_configured,
                },
            }
        )
        return snapshot


def get_provider_manager() -> AIProviderManager:
    global _default_manager
    with _manager_lock:
        if _default_manager is None:
            _default_manager = AIProviderManager()
        return _default_manager


def reset_provider_manager() -> None:
    global _default_manager
    with _manager_lock:
        if _default_manager is not None:
            _default_manager.registry.clear_cache()
            _default_manager.health.reset()
        _default_manager = None
