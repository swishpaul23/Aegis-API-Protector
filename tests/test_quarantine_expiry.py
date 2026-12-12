import logging
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

import aegis_healer.quarantine as qmod
from aegis_healer import Healer, Pipeline
from aegis_healer.cli import app
from aegis_healer.paths import model_key
from aegis_healer.quarantine import EXPIRED_DIR, Quarantine, QuarantineBatch
from aegis_healer.store.files import FileStore


class Item(BaseModel):
    name: str


KEY = model_key(Item)


def old_batch(q, days, records=None, pending_id=None, reason="failed"):
    created = datetime.now(UTC) - timedelta(days=days)
    batch_id = f"{created:%Y%m%dT%H%M%SZ}-{os.urandom(3).hex()}"
    q._write(
        QuarantineBatch(
            id=batch_id,
            model_key=KEY,
            reason=reason,
            pending_id=pending_id,
            created_at=created,
            records=records or [{"nom": "x"}],
        )
    )
    return batch_id


@pytest.fixture
def q(tmp_path):
    return Quarantine(tmp_path / ".aegis")


def test_expire_exports_then_removes(q):
    bid = old_batch(q, 31)
    result = q.expire(30)
    assert result.expired == [bid] and result.records == 1 and result.failed == []
    export = q.root / EXPIRED_DIR / f"{bid}.json"
    assert export.exists()
    if sys.platform != "win32":
        assert oct(os.stat(export).st_mode & 0o777) == "0o600"
    assert q.list() == []
    assert "quarantine-expired/" in (q.root / ".gitignore").read_text().splitlines()


def test_expire_keeps_young_batches(q):
    old_batch(q, 29)
    assert q.expire(30).expired == []
    assert len(q.list()) == 1


def test_expire_filters_by_model(q):
    old_batch(q, 40)
    assert q.expire(30, model_key="other.Model").expired == []
    assert len(q.list()) == 1


def test_export_failure_keeps_batch(q, monkeypatch):
    bid = old_batch(q, 31)
    real = qmod.atomic_write

    def boom(path, text, mode=None):
        if EXPIRED_DIR in str(path):
            raise OSError("disk full")
        return real(path, text, mode)

    monkeypatch.setattr(qmod, "atomic_write", boom)
    result = q.expire(30)
    assert result.failed == [bid] and result.expired == []
    assert [b.id for b in q.list()] == [bid]


def test_expire_event_logged(q, caplog):
    bid = old_batch(q, 31)
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        q.expire(30)
    hit = [
        r.aegis
        for r in caplog.records
        if getattr(r, "aegis", {}).get("event") == "quarantine_expired"
    ]
    assert hit[0]["batch_id"] == bid and hit[0]["count"] == 1 and hit[0]["age_days"] == 31


def test_merge_window_starts_new_batch(q):
    old = old_batch(q, 2, records=[{"nom": "a"}])
    new = q.add_or_merge(KEY, [{"nom": "b"}], "failed", None)
    assert new != old
    assert {b.id: len(b.records) for b in q.list()} == {old: 1, new: 1}


def test_merge_within_window_merges(q):
    first = q.add_or_merge(KEY, [{"nom": "a"}], "failed", None)
    again = q.add_or_merge(KEY, [{"nom": "b"}], "failed", None)
    assert first == again


def test_merge_dedupes_across_batches(q):
    old = old_batch(q, 2, records=[{"nom": "a"}])
    assert q.add_or_merge(KEY, [{"nom": "a"}], "failed", None) == old
    assert len(q.list()) == 1


def test_pipeline_expires_before_replay(tmp_path):
    store = FileStore(tmp_path / ".aegis")
    q = Quarantine(store.root)
    old_batch(q, 31, records=[{"name": "ok"}])  # would be released if replayed
    sunk = []
    run = Pipeline(lambda: [], Item, sunk.extend, healer=Healer(store=store, proposer=None)).run()
    assert sunk == [] and run.quarantined == 0
    assert len(list((store.root / EXPIRED_DIR).glob("*.json"))) == 1


def test_pipeline_expiry_can_be_disabled(tmp_path):
    store = FileStore(tmp_path / ".aegis")
    old_batch(Quarantine(store.root), 31, records=[{"name": "ok"}])
    sunk = []
    Pipeline(
        lambda: [],
        Item,
        sunk.extend,
        healer=Healer(store=store, proposer=None),
        quarantine_max_age_days=None,
    ).run()
    assert len(sunk) == 1


def _cli(store, *args):
    return CliRunner().invoke(
        app,
        ["replay", "--model", "test_quarantine_expiry:Item", "--db", str(store.root), *args],
    )


def test_replay_cli_expires(tmp_path):
    store = FileStore(tmp_path / ".aegis")
    old_batch(Quarantine(store.root), 31)
    r = _cli(store)
    assert "Exported 1 expired record(s)" in r.output
    assert Quarantine(store.root).list() == []


def test_replay_cli_expire_days_zero_disables(tmp_path):
    store = FileStore(tmp_path / ".aegis")
    old_batch(Quarantine(store.root), 31)
    _cli(store, "--expire-days", "0")
    assert len(Quarantine(store.root).list()) == 1


def test_size_warning_event(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(qmod, "SIZE_WARNING", 2)
    healer = Healer(store=FileStore(tmp_path / ".aegis"), proposer=None)
    with caplog.at_level(logging.INFO, logger="aegis_healer"):
        healer.validate([{"nom": "a"}, {"nom": "b"}], Item)
    events = [getattr(r, "aegis", {}).get("event") for r in caplog.records]
    assert "quarantine_size_warning" in events
