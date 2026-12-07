"""Centralized AI provider management, health tracking, and Gemini -> Groq fallback."""

from src.llm.exceptions import (
    AIConfigurationError,
    AIErrorKind,
    AIProvidersUnavailableError,
    ClassifiedProviderError,
    classify_provider_error,
    is_fallback_eligible,
)
from src.llm.provider_manager import AIProviderManager, get_provider_manager

__all__ = [
    "AIConfigurationError",
    "AIErrorKind",
    "AIProviderManager",
    "AIProvidersUnavailableError",
    "ClassifiedProviderError",
    "classify_provider_error",
    "get_provider_manager",
    "is_fallback_eligible",
]
