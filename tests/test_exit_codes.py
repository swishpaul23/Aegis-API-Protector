import json

import httpx
import pytest
from fixtures.payloads import V1
from typer.testing import CliRunner

import aegis_healer.cli.check_cmd as check_mod
from aegis_healer.cli import app
from aegis_healer.healer import Healer, UnexpectedErrorRate
from aegis_healer.store.files import FileStore

runner = CliRunner(env={"COLUMNS": "200"})
MODEL = "fixtures.models:User"


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = FileStore(tmp_path / ".aegis")
    monkeypatch.setattr(check_mod, "fetch_json", lambda url, headers: [V1])
    monkeypatch.setattr(
        check_mod,
        "build_healer",
        lambda threshold, db, persist=True, **kw: Healer(store=store, proposer=None, **kw),
    )
    return store


def check():
    return runner.invoke(app, ["check", "http://x", "--model", MODEL])


def test_check_fetch_error_exits_3(store, monkeypatch):
    def boom(url, headers):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(check_mod, "fetch_json", boom)
    assert check().exit_code == 3


def test_check_unreadable_records_exits_3(store, monkeypatch):
    monkeypatch.setattr(check_mod, "fetch_json", lambda url, headers: "not records")
    r = check()
    assert r.exit_code == 3, r.output
    assert "Could not read records" in r.output


def test_check_guard_exits_3(store, monkeypatch):
    def guard(self, *a, **kw):
        raise UnexpectedErrorRate()

    monkeypatch.setattr(Healer, "validate", guard)
    r = check()
    assert r.exit_code == 3
    assert "more than 50% of records hit an unexpected error" in r.output


def test_check_unexpected_exception_exits_3_type_only(store, monkeypatch):
    def crash(self, *a, **kw):
        raise RuntimeError("SECRET")

    monkeypatch.setattr(Healer, "validate", crash)
    r = check()
    assert r.exit_code == 3
    assert "RuntimeError" in r.output and "SECRET" not in r.output
    assert "Traceback" not in r.output


def test_run_aborted_logged_with_exit_code(store, monkeypatch):
    def crash(self, *a, **kw):
        raise RuntimeError("SECRET")

    monkeypatch.setattr(Healer, "validate", crash)
    check()
    lines = [json.loads(x) for x in (store.root / "aegis.log").read_text().splitlines()]
    aborted = [x for x in lines if x["event"] == "run_aborted"]
    assert aborted and aborted[-1]["exit_code"] == 3 and aborted[-1]["error_type"] == "RuntimeError"


def test_ok_still_exits_0(store):
    assert check().exit_code == 0
