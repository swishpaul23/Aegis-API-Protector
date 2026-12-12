"""Retries with backoff and a circuit breaker, for the LLM call only.

Only transient provider failures are retried (timeouts, connection errors, HTTP 429 and
5xx). Everything else fails at once. Retries never log the request: it holds samples.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar

import httpx

from aegis_healer.agent import ProviderUnavailable
from aegis_healer.logs import log_event

T = TypeVar("T")
BreakerStatus = Literal["closed", "open", "half_open"]


@dataclass(frozen=True)
class RetryPolicy:
    base_s: float = 5.0
    attempts: int = 4
    cap_s: float = 30.0  # longest single wait, provider-requested waits included
    deadline_s: float = 180.0  # total time budget for one call, retries included


def status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):  # timeouts and connection errors
        return True
    try:
        import anthropic
    except ImportError:  # pragma: no cover - a dependency of langchain-anthropic
        anthropic = None  # type: ignore[assignment]
    if anthropic is not None and isinstance(
        exc, anthropic.APITimeoutError | anthropic.APIConnectionError
    ):
        return True
    status = status_of(exc)
    return status is not None and (status == 429 or status >= 500)


def retry_after_s(exc: BaseException) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("retry-after")
        return float(value) if value is not None else None
    except (TypeError, ValueError):  # an HTTP date or junk: ignore, use our backoff
        return None


def retry_call(
    fn: Callable[[], T],
    policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen dataclass
    *,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[float, float], float] = random.uniform,
    clock: Callable[[], float] = time.monotonic,
) -> T:
    """Call `fn`, retrying transient failures with full-jitter exponential backoff.

    Non-transient errors are re-raised unchanged. When transient failures exhaust the
    attempts or the deadline, or the provider asks to wait longer than the cap,
    raises ProviderUnavailable.
    """
    start = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn()
        except Exception as exc:
            if not is_transient(exc):
                raise
            error_type = type(exc).__name__
            if attempt >= policy.attempts:
                raise ProviderUnavailable(["provider unavailable"]) from None
            delay = rand(0.0, min(policy.cap_s, policy.base_s * 2 ** (attempt - 1)))
            wanted = retry_after_s(exc)
            if wanted is not None:
                if wanted > policy.cap_s:
                    raise ProviderUnavailable(["provider unavailable"]) from None
                delay = max(delay, wanted)
            if clock() - start + delay > policy.deadline_s:
                raise ProviderUnavailable(["provider unavailable"]) from None
            log_event(
                "llm_retry",
                logging.WARNING,
                attempt=attempt,
                delay_s=round(delay, 2),
                error_type=error_type,
            )
            sleep(delay)


class BreakerState(Protocol):
    """Where the breaker keeps its state; swap in a persisted one without touching callers."""

    def get_state(self) -> dict[str, Any]: ...
    def set_state(self, state: dict[str, Any]) -> None: ...


class InMemoryBreakerState:
    def __init__(self) -> None:
        self._state: dict[str, Any] = {}

    def get_state(self) -> dict[str, Any]:
        return dict(self._state)

    def set_state(self, state: dict[str, Any]) -> None:
        self._state = dict(state)


class CircuitBreaker:
    """Stops LLM calls after `threshold` consecutive failed calls, for `cooldown_s`.

    A failed call is one whose retries were exhausted. After the cooldown one probe
    call is let through (half-open): success closes the breaker, failure reopens it.
    """

    def __init__(
        self,
        threshold: int = 3,
        cooldown_s: float = 60.0,
        state: BreakerState | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self.store = state or InMemoryBreakerState()
        self.clock = clock

    def _get(self) -> dict[str, Any]:
        s = self.store.get_state()
        s.setdefault("state", "closed")
        s.setdefault("failures", 0)
        s.setdefault("opened_at", None)
        s.setdefault("probing", False)
        return s

    @property
    def state(self) -> BreakerStatus:
        return self._get()["state"]

    def allow(self) -> bool:
        s = self._get()
        if s["state"] == "closed":
            return True
        if s["state"] == "open":
            if self.clock() - s["opened_at"] < self.cooldown_s:
                return False
            s.update(state="half_open", probing=True)
            self.store.set_state(s)
            log_event("breaker_half_open", state="half_open")
            return True
        return False  # half-open: the single probe is already in flight

    def record_success(self) -> None:
        s = self._get()
        was = s["state"]
        self.store.set_state(
            {"state": "closed", "failures": 0, "opened_at": None, "probing": False}
        )
        if was != "closed":
            log_event("breaker_closed", state="closed")

    def record_failure(self) -> None:
        s = self._get()
        failures = s["failures"] + 1
        if s["state"] == "half_open" or failures >= self.threshold:
            self.store.set_state(
                {"state": "open", "failures": failures, "opened_at": self.clock(), "probing": False}
            )
            log_event("breaker_opened", logging.WARNING, state="open", count=failures)
            return
        s["failures"] = failures
        self.store.set_state(s)


_DEFAULT: CircuitBreaker | None = None


def default_breaker() -> CircuitBreaker:
    """One breaker per process: every proposer in a run shares the outage knowledge."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = CircuitBreaker()
    return _DEFAULT
