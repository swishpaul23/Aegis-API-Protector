"""Mappings always apply to raw API records, never to mapped output.

An in-place scale mapping (price -> price, x0.01) would corrupt data if any path fed an
already-mapped record back through the mappings. These tests pin that no path does.
"""

import pytest
from pydantic import BaseModel

from aegis_healer import Healer
from aegis_healer.paths import model_key
from aegis_healer.quarantine import Quarantine, replay
from aegis_healer.store.files import FileStore
from aegis_healer.types import FieldMapping


class Item(BaseModel):
    price: float
    name: str


SCALE = FieldMapping(source="price", target="price", scale=0.01)


@pytest.fixture
def healer(tmp_path):
    store = FileStore(tmp_path / ".aegis")
    store.save_active(model_key(Item), [SCALE], "cents to dollars")
    return Healer(store=store, proposer=None)


def test_validate_twice_same_records(healer):
    payload = [{"price": 3480, "name": "a"}]
    first = healer.validate(payload, Item)
    second = healer.validate(payload, Item)
    assert [r.price for r in first.records] == [34.8]
    assert first.records == second.records
    assert payload == [{"price": 3480, "name": "a"}]  # input untouched


def test_replay_twice_same_records(healer):
    q = Quarantine(healer.store.root)
    q.add(model_key(Item), [{"price": 3480, "name": "a"}], "failed", None)
    one = replay(q, healer, Item, remove=False)
    two = replay(q, healer, Item, remove=False)
    assert [r.price for r in one.released] == [34.8]
    assert one.released == two.released


def test_quarantine_holds_raw_records(healer):
    raw = {"price": 3480}  # missing name: fails, no agent, quarantined
    result = healer.validate([raw], Item)
    assert result.status == "failed"
    stored = Quarantine(healer.store.root).list(model_key(Item))[0].records
    assert stored == [raw]
