"""Provider initialization and registry for Gemini (primary) and Groq (fallback)."""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable

from langchain_groq import ChatGroq
from langchain_openai import ChatOpenAI

from src.llm.exceptions import AIConfigurationError

logger = logging.getLogger("sendora.llm.providers")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_GROQ_FALLBACK_MODEL = "openai/gpt-oss-20b"
RETIRED_GEMINI_MODELS = frozenset({"gemini-2.0-flash", "gemini-2.0-flash-exp"})

# Models on Groq that do not reliably support OpenAI-style strict json_schema mode.
GROQ_NO_STRICT_JSON_SCHEMA_PREFIXES = (
    "llama-3.1",
    "llama3-",
    "mixtral",
    "gemma",
)


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


def resolve_gemini_model() -> str:
    """Resolve Gemini model from environment, filtering retired models."""
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    if model in RETIRED_GEMINI_MODELS:
        return DEFAULT_GEMINI_MODEL
    return model


def resolve_groq_model() -> str:
    """Resolve Groq model ID from environment."""
    return os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL


def resolve_groq_fallback_model() -> str | None:
    """Resolve secondary Groq model ID for TPM/rate-limit bursts (None if disabled)."""
    raw = os.getenv("GROQ_FALLBACK_MODEL")
    model = (raw.strip() if raw is not None else DEFAULT_GROQ_FALLBACK_MODEL) or None
    if model and model == resolve_groq_model():
        return None
    return model


@dataclass(frozen=True)
class ProviderConfig:
    """Snapshot of active AI provider configuration (free of secret values)."""

    primary_provider: str
    fallback_provider: str
    fallback_enabled: bool
    gemini_model: str
    groq_model: str
    gemini_configured: bool
    groq_configured: bool
    request_timeout_seconds: float

    @classmethod
    def from_env(cls) -> "ProviderConfig":
        primary = (os.getenv("AI_PRIMARY_PROVIDER", "gemini").strip() or "gemini").lower()
        fallback = (os.getenv("AI_FALLBACK_PROVIDER", "groq").strip() or "groq").lower()
        return cls(
            primary_provider=primary,
            fallback_provider=fallback,
            fallback_enabled=_bool_env("AI_FALLBACK_ENABLED", True),
            gemini_model=resolve_gemini_model(),
            groq_model=resolve_groq_model(),
            gemini_configured=bool(os.getenv("GEMINI_API_KEY", "").strip()),
            groq_configured=bool(os.getenv("GROQ_API_KEY", "").strip()),
            request_timeout_seconds=_float_env("AI_REQUEST_TIMEOUT_SECONDS", 30.0),
        )


def _key_fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


class ProviderRegistry:
    """Lazily initializes and caches LangChain chat models for Gemini and Groq."""

    def __init__(
        self,
        *,
        gemini_factory: Callable[..., Any] | None = None,
        groq_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._lock = Lock()
        self._cache: dict[tuple[Any, ...], Any] = {}
        self._gemini_factory = gemini_factory
        self._groq_factory = groq_factory

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def build_gemini_model(
        self,
        *,
        temperature: float = 0.0,
        streaming: bool = True,
        model_override: str | None = None,
        factory: Callable[..., Any] | None = None,
    ) -> Any:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise AIConfigurationError("GEMINI_API_KEY is not configured")

        model_name = model_override or resolve_gemini_model()
        timeout = _float_env("AI_REQUEST_TIMEOUT_SECONDS", 30.0)
        builder = factory or self._gemini_factory or ChatOpenAI

        # Only cache when using the default unpatched factory so test mocks always take effect.
        use_cache = factory is None and self._gemini_factory is None and builder is ChatOpenAI
        cache_key = (
            "gemini",
            model_name,
            _key_fingerprint(api_key),
            temperature,
            streaming,
            timeout,
        )

        if use_cache:
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    return cached

        instance = builder(
            model=model_name,
            api_key=api_key,
            base_url=os.getenv("GEMINI_BASE_URL", GEMINI_BASE_URL).strip() or GEMINI_BASE_URL,
            temperature=temperature,
            timeout=timeout,
            max_retries=0,
        )

        if use_cache:
            with self._lock:
                self._cache[cache_key] = instance
        return instance

    def build_groq_model(
        self,
        *,
        temperature: float = 0.0,
        streaming: bool = True,
        model_override: str | None = None,
        factory: Callable[..., Any] | None = None,
    ) -> Any:
        api_key = os.getenv("GROQ_API_KEY", "").strip()
        if not api_key:
            raise AIConfigurationError("GROQ_API_KEY is not configured")

        model_name = model_override or resolve_groq_model()
        timeout = _float_env("AI_REQUEST_TIMEOUT_SECONDS", 30.0)
        builder = factory or self._groq_factory or ChatGroq

        use_cache = factory is None and self._groq_factory is None and builder is ChatGroq
        cache_key = ("groq", model_name, _key_fingerprint(api_key), temperature, streaming, timeout)

        if use_cache:
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    return cached

        instance = builder(
            model=model_name,
            api_key=api_key,
            temperature=temperature,
            timeout=timeout,
            max_retries=0,
        )

        if use_cache:
            with self._lock:
                self._cache[cache_key] = instance
        return instance

    def get_model(
        self,
        provider: str,
        *,
        temperature: float = 0.0,
        streaming: bool = True,
        model_override: str | None = None,
        gemini_factory: Callable[..., Any] | None = None,
        groq_factory: Callable[..., Any] | None = None,
    ) -> Any:
        normalized = provider.strip().lower()
        if normalized == "gemini":
            return self.build_gemini_model(
                temperature=temperature,
                streaming=streaming,
                model_override=model_override,
                factory=gemini_factory,
            )
        if normalized == "groq":
            return self.build_groq_model(
                temperature=temperature,
                streaming=streaming,
                model_override=model_override,
                factory=groq_factory,
            )
        raise AIConfigurationError(f"Unsupported AI provider '{provider}'")

    @staticmethod
    def groq_supports_strict_json_schema(model_name: str | None = None) -> bool:
        model = (model_name or resolve_groq_model()).strip().lower()
        return not model.startswith(GROQ_NO_STRICT_JSON_SCHEMA_PREFIXES)
