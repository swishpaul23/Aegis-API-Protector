import logging

import httpx
import pytest

from aegis_healer.agent import AgentError, ProviderUnavailable
from aegis_healer.agent.resilience import (
    CircuitBreaker,
    RetryPolicy,
    is_transient,
    retry_call,
)


class StatusError(Exception):
    def __init__(self, status, retry_after=None):
        super().__init__(f"status {status}")
        self.status_code = status
        headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
        self.response = httpx.Response(status, headers=headers)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Recorder:
    """Fake sleep and rand: records upper bounds, sleeps the upper bound on a fake clock."""

    def __init__(self, clock):
        self.clock = clock
        self.bounds = []
        self.slept = []

    def rand(self, lo, hi):
        self.bounds.append(hi)
        return hi

    def sleep(self, s):
        self.slept.append(s)
        self.clock.t += s


def flaky(errors, value="ok"):
    calls = []

    def fn():
        calls.append(1)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return value

    return fn, calls


def call(fn, policy=None, clock=None):
    clock = clock or Clock()
    rec = Recorder(clock)
    out = retry_call(fn, policy or RetryPolicy(), sleep=rec.sleep, rand=rec.rand, clock=clock)
    return out, rec


def test_policy_defaults():
    p = RetryPolicy()
    assert (p.base_s, p.attempts, p.cap_s, p.deadline_s) == (5.0, 4, 30.0, 180.0)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (StatusError(429), True),
        (StatusError(503), True),
        (StatusError(500), True),
        (StatusError(400), False),
        (StatusError(401), False),
        (StatusError(403), False),
        (httpx.ConnectError("x"), True),
        (httpx.ReadTimeout("x"), True),
        (ValueError("bad json"), False),
    ],
)
def test_is_transient(exc, expected):
    assert is_transient(exc) is expected


def test_retries_transient_then_succeeds():
    fn, calls = flaky([StatusError(503), StatusError(429)])
    out, rec = call(fn)
    assert out == "ok" and len(calls) == 3
    assert rec.bounds == [5.0, 10.0]


def test_non_transient_not_retried():
    fn, calls = flaky([StatusError(401)])
    with pytest.raises(StatusError):
        call(fn)
    assert len(calls) == 1


def test_exhausted_raises_provider_unavailable():
    fn, calls = flaky([StatusError(503)] * 10)
    with pytest.raises(ProviderUnavailable):
        call(fn)
    assert len(calls) == 4


def test_provider_unavailable_is_agent_error():
    assert issubclass(ProviderUnavailable, AgentError)


def test_backoff_capped():
    fn, _ = flaky([StatusError(503)] * 10)
    clock = Clock()
    rec = Recorder(clock)
    with pytest.raises(ProviderUnavailable):
        retry_call(
            fn,
            RetryPolicy(base_s=20, attempts=4, deadline_s=1000),
            sleep=rec.sleep,
            rand=rec.rand,
            clock=clock,
        )
    assert rec.bounds == [20.0, 30.0, 30.0]


def test_retry_after_within_cap_respected():
    fn, _ = flaky([StatusError(429, retry_after=12)])
    out, rec = call(fn)
    assert out == "ok" and rec.slept[0] >= 12


def test_retry_after_over_cap_fails_without_sleep():
    fn, calls = flaky([StatusError(429, retry_after=120)])
    with pytest.raises(ProviderUnavailable):
        _, rec = call(fn)
    assert len(calls) == 1


def test_deadline_stops_retries():
    fn, calls = flaky([StatusError(503)] * 10)
    with pytest.raises(ProviderUnavailable):
        call(fn, RetryPolicy(deadline_s=12))
    assert len(calls) == 2  # waited 5, next wait (10) would pass the 12 s deadline


def test_retry_logs_attempt_without_message(caplog):
    fn, _ = flaky([StatusError(503)])
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        call(fn)
    events = [r.aegis for r in caplog.records if hasattr(r, "aegis")]
    retry = [e for e in events if e["event"] == "llm_retry"][0]
    assert retry["attempt"] == 1 and retry["error_type"] == "StatusError"


# ── breaker ─────────────────────────────────────────────────
def test_breaker_opens_after_3():
    clock = Clock()
    b = CircuitBreaker(clock=clock)
    for _ in range(2):
        b.record_failure()
    assert b.state == "closed" and b.allow()
    b.record_failure()
    assert b.state == "open" and not b.allow()


def test_breaker_success_resets_count():
    b = CircuitBreaker(clock=Clock())
    b.record_failure()
    b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state == "closed"


def test_breaker_half_open_single_probe():
    clock = Clock()
    b = CircuitBreaker(clock=clock)
    for _ in range(3):
        b.record_failure()
    clock.t = 59
    assert not b.allow()
    clock.t = 60
    assert b.allow()
    assert b.state == "half_open"
    assert not b.allow()  # only one probe


def test_breaker_probe_failure_reopens():
    clock = Clock()
    b = CircuitBreaker(clock=clock)
    for _ in range(3):
        b.record_failure()
    clock.t = 60
    assert b.allow()
    b.record_failure()
    assert b.state == "open" and not b.allow()
    clock.t = 120
    assert b.allow()


def test_breaker_probe_success_closes():
    clock = Clock()
    b = CircuitBreaker(clock=clock)
    for _ in range(3):
        b.record_failure()
    clock.t = 60
    b.allow()
    b.record_success()
    assert b.state == "closed" and b.allow()


def test_breaker_events_logged(caplog):
    clock = Clock()
    b = CircuitBreaker(clock=clock)
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        for _ in range(3):
            b.record_failure()
        clock.t = 60
        b.allow()
        b.record_success()
    events = [r.aegis["event"] for r in caplog.records if hasattr(r, "aegis")]
    assert events == ["breaker_opened", "breaker_half_open", "breaker_closed"]
