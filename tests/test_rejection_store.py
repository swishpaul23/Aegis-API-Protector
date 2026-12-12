import json
from datetime import UTC, datetime

import pytest

from aegis_healer.store import Rejection, effective_rejection
from aegis_healer.store.files import FileStore
from aegis_healer.types import DriftReport, FieldMapping, MappingPatch

KEY = "app.User"


def add(store, key=KEY):
    patch = MappingPatch(mappings=[FieldMapping(source="id", target="user_id", origin="agent")])
    return store.add_pending(key, patch, DriftReport(missing=["user_id"], unexpected=["id"]))


@pytest.fixture
def store(tmp_path):
    return FileStore(tmp_path / ".aegis")


def test_reject_default_unspecified(store):
    pid = add(store)
    store.resolve_pending(pid, approve=False)
    item = store.get_pending(pid)
    assert item.status == "rejected"
    assert item.rejection.reason == "unspecified"


def test_reject_with_reason_and_note(store):
    pid = add(store)
    rej = Rejection(reason="wont-heal", note="vendor bug", rejected_at=datetime.now(UTC))
    store.resolve_pending(pid, approve=False, rejection=rej)
    item = store.get_pending(pid)
    assert item.rejection.reason == "wont-heal"
    assert item.rejection.note == "vendor bug"


def test_note_sanitised_and_capped():
    now = datetime.now(UTC)
    assert Rejection(note="a\nb\x00", rejected_at=now).note == "a b "
    assert len(Rejection(note="x" * 600, rejected_at=now).note) == 500


def test_invalid_reason_rejected():
    with pytest.raises(ValueError):
        Rejection(reason="nope", rejected_at=datetime.now(UTC))


def test_list_rejected_excludes_cleared_and_other_models(store):
    a, b, c = add(store), add(store), add(store, key="other.M")
    for pid in (a, b, c):
        store.resolve_pending(pid, approve=False)
    store.clear_rejection(b)
    assert [i.id for i in store.list_rejected(KEY)] == [a]


def test_approved_not_listed_as_rejected(store):
    pid = add(store)
    store.resolve_pending(pid, approve=True)
    assert store.list_rejected(KEY) == []


def test_old_rejected_file_loads_as_unspecified(store):
    pid = add(store)
    store.resolve_pending(pid, approve=False)
    path = store.root / "pending" / f"{pid:04d}.json"
    data = json.loads(path.read_text())
    data.pop("rejection")
    path.write_text(json.dumps(data))
    item = store.list_rejected(KEY)[0]
    assert item.rejection is None
    assert effective_rejection(item).reason == "unspecified"


def test_clear_twice_raises(store):
    pid = add(store)
    store.resolve_pending(pid, approve=False)
    store.clear_rejection(pid)
    assert store.get_pending(pid).rejection.cleared_at is not None
    with pytest.raises(ValueError):
        store.clear_rejection(pid)


def test_clear_not_rejected_raises(store):
    with pytest.raises(ValueError):
        store.clear_rejection(add(store))
