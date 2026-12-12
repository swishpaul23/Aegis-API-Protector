import logging

import pytest
from pydantic import BaseModel, model_validator

from aegis_healer import Healer
from aegis_healer.healer import UnexpectedErrorRate
from aegis_healer.paths import model_key
from aegis_healer.quarantine import Quarantine, replay
from aegis_healer.store.files import FileStore


class Fragile(BaseModel):
    """A user model whose own validator crashes (a bug, not bad data) on some records."""

    name: str

    @model_validator(mode="before")
    @classmethod
    def _explode(cls, data):
        if isinstance(data, dict) and data.get("boom"):
            raise RuntimeError("SECRET-VALUE")
        return data


@pytest.fixture
def healer(tmp_path):
    return Healer(store=FileStore(tmp_path / ".aegis"), proposer=None)


def test_one_crashing_record_quarantined_rest_load(healer, caplog):
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        result = healer.validate([{"name": "a"}, {"name": "b"}, {"name": "c", "boom": 1}], Fragile)
    assert len(result.records) == 2
    batches = Quarantine(healer.store.root).list(model_key(Fragile))
    assert [r for b in batches for r in b.records] == [{"name": "c", "boom": 1}]
    events = [r.aegis for r in caplog.records if hasattr(r, "aegis")]
    hit = [e for e in events if e["event"] == "unexpected_record_error"]
    assert hit and hit[0]["error_type"] == "RuntimeError" and hit[0]["count"] == 1
    assert "SECRET-VALUE" not in caplog.text


def test_majority_crash_raises_guard(healer):
    records = [{"name": "a"}, {"name": "b", "boom": 1}, {"name": "c", "boom": 1}]
    with pytest.raises(UnexpectedErrorRate) as ei:
        healer.validate(records, Fragile)
    assert "SECRET-VALUE" not in str(ei.value)
    assert not Quarantine(healer.store.root).list()  # nothing written on abort


def test_exactly_half_does_not_trip(healer):
    result = healer.validate([{"name": "a"}, {"name": "b", "boom": 1}], Fragile)
    assert len(result.records) == 1


def test_full_drift_does_not_trip_guard(healer):
    result = healer.validate([{"nom": "a"}, {"nom": "b"}], Fragile)
    assert result.status == "failed"
    assert len(result.records) == 0


def test_replay_guard(healer):
    q = Quarantine(healer.store.root)
    q.add(model_key(Fragile), [{"name": "a", "boom": 1}, {"name": "b", "boom": 1}], "failed", None)
    with pytest.raises(UnexpectedErrorRate):
        replay(q, healer, Fragile)
    assert len(q.list()) == 1  # batch untouched
