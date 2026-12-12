import logging
from datetime import UTC, datetime

import pytest
from fakes import FakeProposer, m, v2_agent_patch
from fixtures.models import User
from fixtures.payloads import V1, V2

from aegis_healer import Healer
from aegis_healer.agent import AgentError, Usage
from aegis_healer.quarantine import Quarantine
from aegis_healer.runlog import read_runs
from aegis_healer.store import Rejection
from aegis_healer.store.files import FileStore
from aegis_healer.types import MappingPatch


class CheckingProposer:
    """Like the real agent loop: tries patches in order, returns the first that passes."""

    def __init__(self, *patches):
        self.patches = patches
        self.requests = []
        self.last_usage = Usage()

    def propose(self, request, check, budget=None):
        self.requests.append(request)
        self.last_usage = Usage(calls=1)
        errors = []
        for patch in self.patches:
            result = check(patch)
            if result.ok:
                return patch
            errors = result.errors
        raise AgentError(errors)


ALT = MappingPatch(  # a different (still valid) mapping for the same drift
    mappings=[
        m("id", "user_id", "to_float", 0.8),
        m("registered", "signup_date", "none", 0.8),
        m("address.zip", "address.postal_code", "none", 0.8),
    ]
)


@pytest.fixture
def store(tmp_path):
    return FileStore(tmp_path / ".aegis")


def reject_first(store, reason):
    first = Healer(store=store, proposer=FakeProposer(v2_agent_patch(0.8))).validate([V1, V2], User)
    assert first.status == "pending"
    store.resolve_pending(
        first.pending_id, False, Rejection(reason=reason, rejected_at=datetime.now(UTC))
    )
    return first.pending_id


def test_wont_heal_skips_agent(store):
    pid = reject_first(store, "wont-heal")
    fake = FakeProposer(v2_agent_patch(0.8))
    result = Healer(store=store, proposer=fake).validate([V1, V2], User)
    assert fake.requests == []
    assert result.status == "failed"
    assert result.message.startswith(f"Suppressed by rejection #{pid}")
    assert len(result.records) == 1
    new = [b for b in Quarantine(store.root).list() if b.id == result.quarantine_id]
    assert new and new[0].reason == "failed" and new[0].records == [V2]
    assert read_runs(store.root)[0].message == "suppressed"
    assert store.list_pending() == []


def test_wrong_mapping_blocks_same_mapping(store):
    reject_first(store, "wrong-mapping")
    result = Healer(store=store, proposer=CheckingProposer(v2_agent_patch(0.8))).validate(
        [V1, V2], User
    )
    assert result.status == "failed"
    assert "rejected by a reviewer" in result.message
    assert store.list_pending() == []


def test_unspecified_behaves_like_wrong_mapping(store):
    reject_first(store, "unspecified")
    result = Healer(store=store, proposer=CheckingProposer(v2_agent_patch(0.8))).validate(
        [V1, V2], User
    )
    assert "rejected by a reviewer" in result.message


def test_wrong_mapping_allows_different_mapping(store):
    reject_first(store, "wrong-mapping")
    fake = CheckingProposer(v2_agent_patch(0.8), ALT)
    result = Healer(store=store, proposer=fake).validate([V1, V2], User)
    assert len(fake.requests) == 1
    assert result.status == "pending"
    assert len(store.list_pending()) == 1


@pytest.mark.parametrize("reason", ["bad-data", "unsure"])
def test_audit_only_reasons_do_not_suppress(store, reason):
    reject_first(store, reason)
    fake = CheckingProposer(v2_agent_patch(0.8))
    result = Healer(store=store, proposer=fake).validate([V1, V2], User)
    assert result.status == "pending"


def test_cleared_rejection_does_not_suppress(store):
    pid = reject_first(store, "wont-heal")
    store.clear_rejection(pid)
    fake = FakeProposer(v2_agent_patch(0.8))
    assert Healer(store=store, proposer=fake).validate([V1, V2], User).status == "pending"
    assert len(fake.requests) == 1


def test_signature_change_lifts_rejection(store):
    reject_first(store, "wont-heal")
    other = {k: v for k, v in V2.items() if k != "registered"}
    other["joined"] = V2["registered"]
    patch = MappingPatch(
        mappings=[
            m("id", "user_id", "to_int", 0.8),
            m("joined", "signup_date", "parse_datetime", 0.8),
            m("address.zip", "address.postal_code", "none", 0.8),
        ]
    )
    fake = FakeProposer(patch)
    Healer(store=store, proposer=fake).validate([V1, other], User)
    assert len(fake.requests) == 1


def test_fix_suppressed_event_logged(store, caplog):
    pid = reject_first(store, "wont-heal")
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        Healer(store=store, proposer=FakeProposer(v2_agent_patch(0.8))).validate([V1, V2], User)
    events = [r.aegis for r in caplog.records if hasattr(r, "aegis")]
    hit = [e for e in events if e["event"] == "fix_suppressed"]
    assert hit and hit[0]["rejection_id"] == pid and hit[0]["reason_code"] == "wont-heal"
