"""Redis-backed (with in-memory fallback) provider health tracking and circuit breaker."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from src.llm.exceptions import AIErrorKind, ClassifiedProviderError

logger = logging.getLogger("sendora.llm.health")


def _iso_from_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        val = int(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


@dataclass
class ProviderHealthState:
    """Circuit breaker state for a single AI provider."""

    provider: str
    state: str = "closed"  # "closed" | "open" | "half_open"
    cooldown_until: float = 0.0
    cooldown_reason: str | None = None
    failure_count: int = 0
    last_failure_at: float | None = None
    last_success_at: float | None = None
    last_error_kind: str | None = None

    def to_public_dict(self, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else now
        remaining = max(0.0, self.cooldown_until - current) if self.state == "open" else 0.0
        effective_state = self.state
        if self.state == "open" and current >= self.cooldown_until:
            effective_state = "half_open"
        return {
            "provider": self.provider,
            "state": effective_state,
            "cooldown_remaining_seconds": round(remaining, 2),
            "cooldown_reason": self.cooldown_reason,
            "failure_count": self.failure_count,
            "last_error_kind": self.last_error_kind,
            "last_failure_at": _iso_from_ts(self.last_failure_at),
            "last_success_at": _iso_from_ts(self.last_success_at),
        }


@dataclass(frozen=True)
class ExecutionSlot:
    """Decision returned before dispatching a request to a provider."""

    allowed: bool
    is_probe: bool = False
    probe_token: str | None = None
    reason: str = "healthy"


def _build_redis_client(redis_url: str | None = None) -> Any | None:
    """Connect to Sendora's existing Redis instance if configured."""
    url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
    host = os.getenv("REDIS_HOST", "").strip()
    port = _parse_int_env("REDIS_PORT", 6379)
    password = os.getenv("REDIS_PASSWORD", "").strip() or None

    if not url and not host:
        return None

    try:
        import redis  # type: ignore

        if url:
            client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                retry_on_timeout=False,
            )
        else:
            client = redis.Redis(
                host=host,
                port=port,
                password=password,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                retry_on_timeout=False,
            )
        return client
    except Exception as exc:  # pragma: no cover - defensive import/init guard
        logger.warning("Redis client initialization failed, using in-memory health state: %s", exc)
        return None


class ProviderHealthManager:
    """Circuit breaker with rate-limit/quota cooldowns and half-open probe locks."""

    KEY_PREFIX = "sendora:ai:health"

    def __init__(
        self,
        *,
        redis_client: Any | None = None,
        redis_url: str | None = None,
        rate_limit_cooldown_s: int | None = None,
        transient_cooldown_s: int | None = None,
        quota_cooldown_s: int | None = None,
        probe_ttl_s: int | None = None,
        time_fn: Any = None,
    ) -> None:
        self._lock = threading.Lock()
        self._memory_states: dict[str, ProviderHealthState] = {}
        self._memory_probes: dict[str, tuple[str, float]] = {}

        self._redis = redis_client if redis_client is not None else _build_redis_client(redis_url)
        self._redis_disabled = False

        self.rate_limit_cooldown_s = (
            rate_limit_cooldown_s
            if rate_limit_cooldown_s is not None
            else _parse_int_env("AI_COOLDOWN_RATE_LIMIT_SECONDS", 30)
        )
        self.transient_cooldown_s = (
            transient_cooldown_s
            if transient_cooldown_s is not None
            else _parse_int_env("AI_COOLDOWN_TRANSIENT_SECONDS", 45)
        )
        self.quota_cooldown_s = (
            quota_cooldown_s
            if quota_cooldown_s is not None
            else _parse_int_env("AI_COOLDOWN_QUOTA_SECONDS", 300)
        )
        self.probe_ttl_s = (
            probe_ttl_s if probe_ttl_s is not None else _parse_int_env("AI_PROBE_TTL_SECONDS", 30)
        )
        self._time_fn = time_fn or time.time

    @property
    def backend_mode(self) -> str:
        return "redis" if (self._redis is not None and not self._redis_disabled) else "memory"

    def _state_key(self, provider: str) -> str:
        return f"{self.KEY_PREFIX}:{provider}:state"

    def _probe_key(self, provider: str) -> str:
        return f"{self.KEY_PREFIX}:{provider}:probe_lock"

    def _now(self) -> float:
        return float(self._time_fn())

    def _load_state_unlocked(self, provider: str) -> ProviderHealthState:
        if self._redis is not None and not self._redis_disabled:
            try:
                raw = self._redis.get(self._state_key(provider))
                if raw:
                    data = json.loads(raw)
                    state = ProviderHealthState(**data)
                    self._memory_states[provider] = state
                    return state
            except Exception as exc:
                logger.warning(
                    "Redis read failed for %s health state, falling back to memory: %s",
                    provider,
                    exc,
                )

        if provider not in self._memory_states:
            self._memory_states[provider] = ProviderHealthState(provider=provider)
        return self._memory_states[provider]

    def _save_state_unlocked(self, state: ProviderHealthState) -> None:
        self._memory_states[state.provider] = state
        if self._redis is not None and not self._redis_disabled:
            try:
                ttl = max(self.quota_cooldown_s * 4, 3600)
                self._redis.set(self._state_key(state.provider), json.dumps(asdict(state)), ex=ttl)
            except Exception as exc:
                logger.warning("Redis write failed for %s health state: %s", state.provider, exc)

    def _acquire_probe_lock_unlocked(self, provider: str, now: float) -> str | None:
        token = uuid.uuid4().hex
        if self._redis is not None and not self._redis_disabled:
            try:
                acquired = self._redis.set(
                    self._probe_key(provider), token, ex=self.probe_ttl_s, nx=True
                )
                return token if acquired else None
            except Exception as exc:
                logger.warning(
                    "Redis probe lock failed for %s, falling back to memory lock: %s",
                    provider,
                    exc,
                )

        existing = self._memory_probes.get(provider)
        if existing is not None:
            _, expires_at = existing
            if now < expires_at:
                return None
        self._memory_probes[provider] = (token, now + self.probe_ttl_s)
        return token

    def _release_probe_lock_unlocked(self, provider: str, token: str | None) -> None:
        if not token:
            return
        if self._redis is not None and not self._redis_disabled:
            try:
                current = self._redis.get(self._probe_key(provider))
                if current == token:
                    self._redis.delete(self._probe_key(provider))
            except Exception as exc:
                logger.warning("Redis probe lock release failed for %s: %s", provider, exc)

        existing = self._memory_probes.get(provider)
        if existing is not None and existing[0] == token:
            self._memory_probes.pop(provider, None)

    def _compute_cooldown_seconds(self, error: ClassifiedProviderError) -> int:
        if error.kind == AIErrorKind.QUOTA_EXHAUSTED:
            base = self.quota_cooldown_s
        elif error.kind == AIErrorKind.RATE_LIMIT:
            base = self.rate_limit_cooldown_s
        else:
            base = self.transient_cooldown_s

        if error.retry_after_seconds is not None:
            return max(base, int(round(error.retry_after_seconds)))
        return base

    def acquire_execution_slot(self, provider: str) -> ExecutionSlot:
        """Determine whether a request can call `provider` right now."""
        now = self._now()
        with self._lock:
            state = self._load_state_unlocked(provider)

            if state.state == "closed":
                return ExecutionSlot(allowed=True, is_probe=False, reason="closed")

            if state.state == "open" and now < state.cooldown_until:
                return ExecutionSlot(allowed=False, is_probe=False, reason="cooldown_active")

            # Cooldown expired (or already half_open): allow at most one concurrent recovery probe.
            token = self._acquire_probe_lock_unlocked(provider, now)
            if token is None:
                return ExecutionSlot(allowed=False, is_probe=False, reason="probe_in_flight")

            state.state = "half_open"
            self._save_state_unlocked(state)
            return ExecutionSlot(
                allowed=True, is_probe=True, probe_token=token, reason="half_open_probe"
            )

    def record_success(
        self,
        provider: str,
        *,
        is_probe: bool = False,
        probe_token: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        now = self._now()
        with self._lock:
            state = self._load_state_unlocked(provider)
            was_degraded = state.state != "closed" or state.failure_count > 0
            state.state = "closed"
            state.cooldown_until = 0.0
            state.cooldown_reason = None
            state.failure_count = 0
            state.last_success_at = now
            state.last_error_kind = None
            self._save_state_unlocked(state)
            if is_probe or probe_token:
                self._release_probe_lock_unlocked(provider, probe_token)

        if was_degraded:
            logger.info(
                "ai_provider_recovered provider=%s correlation_id=%s",
                provider,
                correlation_id or "-",
            )

    def record_failure(
        self,
        provider: str,
        error: ClassifiedProviderError,
        *,
        is_probe: bool = False,
        probe_token: str | None = None,
        correlation_id: str | None = None,
    ) -> int:
        """Open cooldown circuit for retryable failures and return cooldown seconds."""
        now = self._now()
        cooldown_s = self._compute_cooldown_seconds(error)
        with self._lock:
            state = self._load_state_unlocked(provider)
            state.state = "open"
            state.cooldown_until = now + cooldown_s
            state.cooldown_reason = error.kind.value
            state.failure_count += 1
            state.last_failure_at = now
            state.last_error_kind = error.kind.value
            self._save_state_unlocked(state)
            if is_probe or probe_token:
                self._release_probe_lock_unlocked(provider, probe_token)

        logger.warning(
            "ai_provider_cooldown_opened provider=%s error_kind=%s "
            "cooldown_s=%d failure_count=%d correlation_id=%s",
            provider,
            error.kind.value,
            cooldown_s,
            state.failure_count,
            correlation_id or "-",
        )
        return cooldown_s

    def release_probe(self, provider: str, probe_token: str | None) -> None:
        """Release an acquired probe lock cleanly (e.g. on non-retryable error or cancellation)."""
        if not probe_token:
            return
        with self._lock:
            self._release_probe_lock_unlocked(provider, probe_token)

    def get_snapshot(self, providers: tuple[str, ...] = ("gemini", "groq")) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            states = {p: self._load_state_unlocked(p).to_public_dict(now=now) for p in providers}
        return {
            "backend": self.backend_mode,
            "providers": states,
        }

    def reset(self) -> None:
        with self._lock:
            for provider in list(self._memory_states.keys()) + ["gemini", "groq"]:
                if self._redis is not None and not self._redis_disabled:
                    try:
                        self._redis.delete(self._state_key(provider), self._probe_key(provider))
                    except Exception:
                        pass
            self._memory_states.clear()
            self._memory_probes.clear()
