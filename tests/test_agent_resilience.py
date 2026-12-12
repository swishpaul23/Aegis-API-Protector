import httpx
import pytest
from fakes import m

from aegis_healer.agent import AgentError, ProposalRequest, ProviderUnavailable
from aegis_healer.agent.graph import AgentProposer
from aegis_healer.agent.resilience import CircuitBreaker, RetryPolicy
from aegis_healer.runlog import run_message
from aegis_healer.types import MappingPatch, PatchCheck

REQ = ProposalRequest(
    model_name="User",
    model_schema={"user_id": "int"},
    unresolved=["user_id"],
    candidates={"id": "str"},
    samples=[{"id": "1"}],
)
GOOD = MappingPatch(mappings=[m("id", "user_id", "to_int")])


def ok(p):
    return PatchCheck(ok=True)


class StatusError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status} SECRET-BODY")
        self.status_code = status
        self.response = httpx.Response(status)


class Script:
    """LLM stand-in: raises or returns each scripted item in turn."""

    def __init__(self, *items):
        self.items = list(items)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        item = self.items[min(len(self.calls) - 1, len(self.items) - 1)]
        if isinstance(item, Exception):
            raise item
        return item


def proposer(llm, breaker=None, **kw):
    return AgentProposer(
        structured_llm=llm,
        breaker=breaker or CircuitBreaker(),
        retry_policy=RetryPolicy(),
        sleep=lambda s: None,
        **kw,
    )


def test_transient_then_ok_counts_one_call():
    llm = Script(StatusError(503), GOOD)
    p = proposer(llm)
    out = p.propose(REQ, ok)
    assert out.mappings[0].source == "id"
    assert len(llm.calls) == 2
    assert p.last_usage.calls == 1
    assert all("SECRET-BODY" not in msg.content for call in llm.calls for msg in call)


def test_exhausted_raises_provider_unavailable():
    breaker = CircuitBreaker()
    llm = Script(StatusError(503))
    with pytest.raises(ProviderUnavailable):
        proposer(llm, breaker).propose(REQ, ok)
    assert len(llm.calls) == 4
    assert breaker._get()["failures"] == 1


def test_breaker_open_skips_llm():
    breaker = CircuitBreaker()
    for _ in range(3):
        breaker.record_failure()
    llm = Script(GOOD)
    with pytest.raises(ProviderUnavailable):
        proposer(llm, breaker).propose(REQ, ok)
    assert llm.calls == []


def test_success_records_success():
    breaker = CircuitBreaker()
    breaker.record_failure()
    proposer(Script(GOOD), breaker).propose(REQ, ok)
    assert breaker._get()["failures"] == 0


def test_non_transient_api_error_raises_agent_error_no_retry():
    llm = Script(StatusError(401))
    with pytest.raises(AgentError) as ei:
        proposer(llm).propose(REQ, ok)
    assert not isinstance(ei.value, ProviderUnavailable)
    assert len(llm.calls) == 1
    assert "SECRET-BODY" not in str(ei.value)


def test_chatanthropic_max_retries_zero(monkeypatch):
    import langchain_anthropic

    seen = {}

    class Spy(langchain_anthropic.ChatAnthropic):
        def __init__(self, **kw):
            seen.update(kw)
            super().__init__(**kw)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", Spy)
    AgentProposer()
    assert seen["max_retries"] == 0


def test_run_message_provider_unavailable():
    msg = "Agent could not produce a valid fix: provider unavailable"
    assert run_message("failed", msg, "redacted") == "provider_unavailable"
