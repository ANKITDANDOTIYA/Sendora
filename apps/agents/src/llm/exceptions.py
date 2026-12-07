"""Error classification and custom exceptions for centralized AI provider fallback."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any


class AIErrorKind(str, Enum):
    """Normalized classification for LLM provider failures."""

    RATE_LIMIT = "rate_limit"
    QUOTA_EXHAUSTED = "quota_exhausted"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    CONNECTION_ERROR = "connection_error"
    AUTH_ERROR = "auth_error"
    PERMISSION_ERROR = "permission_error"
    BAD_REQUEST = "bad_request"
    MODEL_NOT_FOUND = "model_not_found"
    CONFIGURATION_ERROR = "configuration_error"
    PROGRAMMING_ERROR = "programming_error"
    UNKNOWN_ERROR = "unknown_error"


RETRYABLE_ERROR_KINDS = frozenset(
    {
        AIErrorKind.RATE_LIMIT,
        AIErrorKind.QUOTA_EXHAUSTED,
        AIErrorKind.TIMEOUT,
        AIErrorKind.SERVER_ERROR,
        AIErrorKind.CONNECTION_ERROR,
    }
)

RETRYABLE_HTTP_STATUSES = frozenset({402, 408, 429, 500, 502, 503, 504, 529})

_QUOTA_MARKERS = (
    "quota",
    "resource_exhausted",
    "resource has been exhausted",
    "insufficient_quota",
    "daily limit",
    "exceeded your current quota",
    "billing",
)

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "read operation timed out",
    "deadline exceeded",
)

_CONNECTION_MARKERS = (
    "connection error",
    "connection refused",
    "connection reset",
    "connection aborted",
    "failed to establish a new connection",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname",
    "network is unreachable",
    "connecterror",
    "apiconnectionerror",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
)


class AIConfigurationError(RuntimeError):
    """Raised when required AI provider configuration or credentials are invalid/missing."""


class AIProvidersUnavailableError(RuntimeError):
    """Raised when both primary and fallback AI providers fail for an operation."""

    def __init__(
        self,
        message: str,
        *,
        primary_provider: str,
        primary_error: ClassifiedProviderError | None = None,
        fallback_provider: str | None = None,
        fallback_error: ClassifiedProviderError | None = None,
    ) -> None:
        super().__init__(message)
        self.primary_provider = primary_provider
        self.primary_error = primary_error
        self.fallback_provider = fallback_provider
        self.fallback_error = fallback_error


@dataclass(frozen=True)
class ClassifiedProviderError:
    """Result of classifying an exception raised by an AI provider call."""

    kind: AIErrorKind
    retryable: bool
    status_code: int | None
    message: str
    retry_after_seconds: float | None = None


def _sanitize_error_message(raw: str) -> str:
    """Strip anything that looks like an API key or bearer token from logs/errors."""
    sanitized = re.sub(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", "Bearer [REDACTED]", raw)
    key_pattern = r"(AIza[0-9A-Za-z\-_]{10,}|gsk_[0-9A-Za-z]{10,}|sk-[0-9A-Za-z\-_]{10,})"
    sanitized = re.sub(key_pattern, "[REDACTED]", sanitized)
    return sanitized[:500]


def _iter_exception_chain(exc: BaseException, max_depth: int = 5):
    """Yield exc and its __cause__ / __context__ chain without cycles."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    depth = 0
    while cur is not None and id(cur) not in seen and depth < max_depth:
        seen.add(id(cur))
        yield cur
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        depth += 1


def _extract_status_code(exc: BaseException) -> int | None:
    for item in _iter_exception_chain(exc):
        for attr in ("status_code", "status"):
            val = getattr(item, attr, None)
            if isinstance(val, int):
                return val
        resp = getattr(item, "response", None)
        if resp is not None:
            resp_status = getattr(resp, "status_code", None)
            if isinstance(resp_status, int):
                return resp_status
        body = getattr(item, "body", None)
        if isinstance(body, dict):
            code = body.get("code") or (body.get("error") or {}).get("code")
            if isinstance(code, int):
                return code
    return None


def _extract_retry_after(exc: BaseException) -> float | None:
    for item in _iter_exception_chain(exc):
        resp = getattr(item, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
        if headers is not None and hasattr(headers, "get"):
            raw_ra = headers.get("retry-after") or headers.get("Retry-After")
            if raw_ra is not None:
                try:
                    val = float(str(raw_ra).strip())
                    if val > 0:
                        return min(val, 600.0)
                except ValueError:
                    pass
        msg = str(item)
        if msg:
            m_sec = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s", msg, re.IGNORECASE)
            if m_sec:
                return min(float(m_sec.group(1)), 600.0)
            m_ms = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*ms", msg, re.IGNORECASE)
            if m_ms:
                return min(float(m_ms.group(1)) / 1000.0, 600.0)
    return None


def _collect_error_text(exc: BaseException) -> str:
    parts: list[str] = []
    for item in _iter_exception_chain(exc):
        parts.append(type(item).__name__)
        msg = str(item)
        if msg:
            parts.append(msg)
        body = getattr(item, "body", None)
        if body is not None:
            parts.append(str(body))
    return " | ".join(parts)


def _is_programming_exception(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            TypeError,
            AttributeError,
            KeyError,
            NameError,
            IndexError,
            ZeroDivisionError,
            AssertionError,
            NotImplementedError,
            SyntaxError,
        ),
    )


def classify_provider_error(exc: BaseException) -> ClassifiedProviderError:
    """Classify an exception to decide whether Groq fallback is appropriate."""
    status_code = _extract_status_code(exc)
    retry_after = _extract_retry_after(exc)
    raw_text = _collect_error_text(exc)
    lowered = raw_text.lower()
    message = _sanitize_error_message(str(exc) or type(exc).__name__)

    if isinstance(exc, AIConfigurationError):
        return ClassifiedProviderError(
            kind=AIErrorKind.CONFIGURATION_ERROR,
            retryable=False,
            status_code=status_code,
            message=message,
        )

    # Non-retryable HTTP statuses take precedence over generic checks
    if status_code == 401:
        return ClassifiedProviderError(
            kind=AIErrorKind.AUTH_ERROR,
            retryable=False,
            status_code=401,
            message=message,
        )
    if status_code == 403:
        return ClassifiedProviderError(
            kind=AIErrorKind.PERMISSION_ERROR,
            retryable=False,
            status_code=403,
            message=message,
        )
    if status_code in (400, 422):
        return ClassifiedProviderError(
            kind=AIErrorKind.BAD_REQUEST,
            retryable=False,
            status_code=status_code,
            message=message,
        )
    if status_code == 404:
        return ClassifiedProviderError(
            kind=AIErrorKind.MODEL_NOT_FOUND,
            retryable=False,
            status_code=404,
            message=message,
        )

    # Retryable HTTP statuses
    if status_code == 402:
        return ClassifiedProviderError(
            kind=AIErrorKind.QUOTA_EXHAUSTED,
            retryable=True,
            status_code=402,
            message=message,
            retry_after_seconds=retry_after,
        )

    if status_code == 413 and any(
        marker in lowered for marker in ("tokens per minute", "tpm", "rate limit", "too large")
    ):
        return ClassifiedProviderError(
            kind=AIErrorKind.RATE_LIMIT,
            retryable=True,
            status_code=413,
            message=message,
            retry_after_seconds=retry_after,
        )

    if status_code == 429:
        kind = (
            AIErrorKind.QUOTA_EXHAUSTED
            if any(marker in lowered for marker in _QUOTA_MARKERS)
            else AIErrorKind.RATE_LIMIT
        )
        return ClassifiedProviderError(
            kind=kind,
            retryable=True,
            status_code=429,
            message=message,
            retry_after_seconds=retry_after,
        )

    if status_code == 408:
        return ClassifiedProviderError(
            kind=AIErrorKind.TIMEOUT,
            retryable=True,
            status_code=408,
            message=message,
            retry_after_seconds=retry_after,
        )

    if status_code is not None and status_code in RETRYABLE_HTTP_STATUSES:
        return ClassifiedProviderError(
            kind=AIErrorKind.SERVER_ERROR,
            retryable=True,
            status_code=status_code,
            message=message,
            retry_after_seconds=retry_after,
        )

    # Check explicit programming/value bugs before transport heuristics
    if _is_programming_exception(exc):
        return ClassifiedProviderError(
            kind=AIErrorKind.PROGRAMMING_ERROR,
            retryable=False,
            status_code=status_code,
            message=message,
        )

    # Inspect exception chain for transport / SDK timeout and connection failures
    for item in _iter_exception_chain(exc):
        cls_name = type(item).__name__.lower()
        if isinstance(item, (TimeoutError,)) or "timeout" in cls_name:
            return ClassifiedProviderError(
                kind=AIErrorKind.TIMEOUT,
                retryable=True,
                status_code=status_code or 408,
                message=message,
                retry_after_seconds=retry_after,
            )
        if "ratelimit" in cls_name:
            kind = (
                AIErrorKind.QUOTA_EXHAUSTED
                if any(marker in lowered for marker in _QUOTA_MARKERS)
                else AIErrorKind.RATE_LIMIT
            )
            return ClassifiedProviderError(
                kind=kind,
                retryable=True,
                status_code=status_code or 429,
                message=message,
                retry_after_seconds=retry_after,
            )
        if (
            isinstance(item, (ConnectionError,))
            or "apiconnectionerror" in cls_name
            or "connecterror" in cls_name
            or "networkerror" in cls_name
            or "internalservererror" in cls_name
            or "serviceunavailable" in cls_name
        ):
            kind = (
                AIErrorKind.SERVER_ERROR
                if ("internalservererror" in cls_name or "serviceunavailable" in cls_name)
                else AIErrorKind.CONNECTION_ERROR
            )
            return ClassifiedProviderError(
                kind=kind,
                retryable=True,
                status_code=status_code,
                message=message,
                retry_after_seconds=retry_after,
            )
        if "authenticationerror" in cls_name:
            return ClassifiedProviderError(
                kind=AIErrorKind.AUTH_ERROR,
                retryable=False,
                status_code=status_code or 401,
                message=message,
            )
        if "permissiondenied" in cls_name:
            return ClassifiedProviderError(
                kind=AIErrorKind.PERMISSION_ERROR,
                retryable=False,
                status_code=status_code or 403,
                message=message,
            )
        if "badrequesterror" in cls_name or "unprocessableentity" in cls_name:
            return ClassifiedProviderError(
                kind=AIErrorKind.BAD_REQUEST,
                retryable=False,
                status_code=status_code or 400,
                message=message,
            )

    if any(marker in lowered for marker in _TIMEOUT_MARKERS):
        return ClassifiedProviderError(
            kind=AIErrorKind.TIMEOUT,
            retryable=True,
            status_code=status_code or 408,
            message=message,
            retry_after_seconds=retry_after,
        )

    if any(marker in lowered for marker in _CONNECTION_MARKERS):
        return ClassifiedProviderError(
            kind=AIErrorKind.CONNECTION_ERROR,
            retryable=True,
            status_code=status_code,
            message=message,
            retry_after_seconds=retry_after,
        )

    if any(marker in lowered for marker in _QUOTA_MARKERS):
        return ClassifiedProviderError(
            kind=AIErrorKind.QUOTA_EXHAUSTED,
            retryable=True,
            status_code=status_code or 429,
            message=message,
            retry_after_seconds=retry_after,
        )

    if "rate limit" in lowered or "too many requests" in lowered:
        return ClassifiedProviderError(
            kind=AIErrorKind.RATE_LIMIT,
            retryable=True,
            status_code=status_code or 429,
            message=message,
            retry_after_seconds=retry_after,
        )

    # Check status code text hints like "Error code: 503" when no numeric attribute was set
    status_match: Any = re.search(
        r"\b(400|401|402|403|404|408|413|429|500|502|503|504)\b", raw_text
    )
    if status_match:
        inferred = int(status_match.group(1))
        if inferred == 402:
            return ClassifiedProviderError(
                kind=AIErrorKind.QUOTA_EXHAUSTED,
                retryable=True,
                status_code=402,
                message=message,
                retry_after_seconds=retry_after,
            )
        if inferred in RETRYABLE_HTTP_STATUSES:
            kind = AIErrorKind.RATE_LIMIT if inferred == 429 else (
                AIErrorKind.TIMEOUT if inferred == 408 else AIErrorKind.SERVER_ERROR
            )
            return ClassifiedProviderError(
                kind=kind,
                retryable=True,
                status_code=inferred,
                message=message,
                retry_after_seconds=retry_after,
            )
        if inferred == 401:
            return ClassifiedProviderError(
                kind=AIErrorKind.AUTH_ERROR,
                retryable=False,
                status_code=401,
                message=message,
            )
        if inferred == 403:
            return ClassifiedProviderError(
                kind=AIErrorKind.PERMISSION_ERROR,
                retryable=False,
                status_code=403,
                message=message,
            )
        if inferred == 400:
            return ClassifiedProviderError(
                kind=AIErrorKind.BAD_REQUEST,
                retryable=False,
                status_code=400,
                message=message,
            )

    return ClassifiedProviderError(
        kind=AIErrorKind.UNKNOWN_ERROR,
        retryable=False,
        status_code=status_code,
        message=message,
    )


def is_fallback_eligible(exc: BaseException) -> bool:
    """Return True if exc warrants falling back to the secondary AI provider."""
    return classify_provider_error(exc).retryable
