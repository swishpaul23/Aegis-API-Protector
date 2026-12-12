"""LangGraph repair loop: propose -> check -> (retry with errors | done)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any, Protocol, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph

from aegis_healer.agent import (
    AgentError,
    BudgetExceeded,
    ProposalRequest,
    ProviderUnavailable,
    Usage,
)
from aegis_healer.agent.prompts import SYSTEM_PROMPT, render_request
from aegis_healer.agent.resilience import (
    CircuitBreaker,
    RetryPolicy,
    default_breaker,
    retry_call,
    status_of,
)
from aegis_healer.types import MappingPatch, PatchCheck

DEFAULT_MODEL = "claude-haiku-5-5"


class StructuredLLM(Protocol):
    def invoke(self, messages: list[Any]) -> Any: ...


class _State(TypedDict):
    attempts: int
    patch: MappingPatch | None
    errors: list[str]
    ok: bool


def scope_errors(req: ProposalRequest, patch: MappingPatch) -> list[str]:
    """Reject anything outside what the agent was asked to touch."""
    errors = []
    for u in patch.unmappable:
        if u.target not in req.unresolved:
            errors.append(f"unmappable target '{u.target}' was not an unresolved field")
    for m in patch.mappings:
        if m.scale is not None:
            errors.append("scale is not allowed in agent proposals")
        if m.target not in req.unresolved:
            errors.append(f"target '{m.target}' was not an unresolved field")
        for s in m.sources:
            if s not in req.candidates:
                errors.append(f"source '{s}' was not a candidate source")
    return errors


class AgentProposer:
    def __init__(
        self,
        structured_llm: StructuredLLM | None = None,
        model: str | None = None,
        max_attempts: int = 3,
        retry_policy: RetryPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if structured_llm is None:
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise RuntimeError("ANTHROPIC_API_KEY not set")
            from langchain_anthropic import ChatAnthropic

            llm = ChatAnthropic(
                model=model or os.environ.get("AEGIS_MODEL", DEFAULT_MODEL),
                # No temperature: newer Claude models reject it (400).
                max_tokens=2048,
                timeout=60,
                max_retries=0,  # our retry policy (backoff, breaker, logging) is the only one
            )
            structured_llm = llm.with_structured_output(MappingPatch, include_raw=True)
        self.llm = structured_llm
        self.max_attempts = max_attempts
        self.retry_policy = retry_policy or RetryPolicy()
        self.breaker = breaker or default_breaker()
        self.sleep = sleep
        self.last_usage = Usage()

    def propose(
        self,
        request: ProposalRequest,
        check: Callable[[MappingPatch], PatchCheck],
        budget: int | None = None,
    ) -> MappingPatch:
        self.last_usage = Usage()

        def propose_node(state: _State) -> dict[str, Any]:
            messages = [
                SystemMessage(SYSTEM_PROMPT),
                HumanMessage(render_request(request, state["errors"] or None)),
            ]
            attempts = state["attempts"] + 1
            if budget is not None and self.last_usage.calls >= budget:
                raise BudgetExceeded(["LLM call budget exhausted"])
            self.last_usage.calls += 1
            if not self.breaker.allow():
                raise ProviderUnavailable(["provider unavailable (circuit open)"])
            try:
                result = retry_call(
                    lambda: self.llm.invoke(messages), self.retry_policy, sleep=self.sleep
                )
            except ProviderUnavailable:
                self.breaker.record_failure()
                raise
            except Exception as exc:
                self.breaker.record_success()  # the provider answered: it is reachable
                status = status_of(exc)
                if status is not None:  # 400/401/403...: retrying or re-prompting won't help
                    raise AgentError([f"provider rejected the request (HTTP {status})"]) from None
                return {"patch": None, "attempts": attempts, "errors": [_short(exc)], "ok": False}
            self.breaker.record_success()
            try:
                if isinstance(result, dict) and "parsed" in result:  # include_raw output
                    usage = getattr(result.get("raw"), "usage_metadata", None) or {}
                    self.last_usage.input_tokens += usage.get("input_tokens") or 0
                    self.last_usage.output_tokens += usage.get("output_tokens") or 0
                    if result.get("parsing_error") is not None:
                        raise result["parsing_error"]
                    result = result["parsed"]
                patch = (
                    result
                    if isinstance(result, MappingPatch)
                    else MappingPatch.model_validate(result)
                )
            except Exception as exc:  # malformed output: retry with the error
                return {"patch": None, "attempts": attempts, "errors": [_short(exc)], "ok": False}
            patch = MappingPatch(
                mappings=[m.model_copy(update={"origin": "agent"}) for m in patch.mappings],
                unmappable=patch.unmappable,
            )
            return {"patch": patch, "attempts": attempts}

        def check_node(state: _State) -> dict[str, Any]:
            if state["patch"] is None:
                return {"ok": False}
            errors = scope_errors(request, state["patch"])
            if not errors:
                errors = check(state["patch"]).errors
            return {"errors": errors, "ok": not errors}

        def route(state: _State) -> str:
            if state["ok"] or state["attempts"] >= self.max_attempts:
                return END
            return "propose"

        graph = StateGraph(_State)
        graph.add_node("propose", propose_node)
        graph.add_node("check", check_node)
        graph.set_entry_point("propose")
        graph.add_edge("propose", "check")
        graph.add_conditional_edges("check", route)
        final = graph.compile().invoke({"attempts": 0, "patch": None, "errors": [], "ok": False})
        if not final["ok"] or final["patch"] is None:
            # Never hand back a patch that failed its own checks.
            raise AgentError(final["errors"] or ["no valid proposal"])
        return final["patch"]


def _short(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 300 else text[:300] + "…"
