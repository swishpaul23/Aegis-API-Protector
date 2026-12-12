import pytest
from typer.testing import CliRunner

from aegis_healer.cli import app
from aegis_healer.store.files import FileStore
from aegis_healer.types import DriftReport, FieldMapping, MappingPatch

runner = CliRunner(env={"COLUMNS": "200"})


@pytest.fixture
def store(tmp_path):
    s = FileStore(tmp_path / ".aegis")
    patch = MappingPatch(mappings=[FieldMapping(source="id", target="user_id", origin="agent")])
    s.add_pending("app.User", patch, DriftReport(missing=["user_id"], unexpected=["id"]))
    return s


def run(store, *args, input=None):
    return runner.invoke(app, ["review", *args, "--db", str(store.root)], input=input)


def test_review_reject_with_reason_note(store):
    r = run(store, "--reject", "1", "--reason", "wont-heal", "--note", "dup")
    assert r.exit_code == 0, r.output
    rej = store.get_pending(1).rejection
    assert (rej.reason, rej.note) == ("wont-heal", "dup")


def test_review_reject_plain_is_unspecified(store):
    assert run(store, "--reject", "1").exit_code == 0
    assert store.get_pending(1).rejection.reason == "unspecified"


def test_review_reason_requires_reject(store):
    r = run(store, "--reason", "wont-heal")
    assert r.exit_code == 2
    assert store.get_pending(1).status == "pending"


def test_review_invalid_reason(store):
    r = run(store, "--reject", "1", "--reason", "nope")
    assert r.exit_code == 2
    assert store.get_pending(1).status == "pending"


@pytest.mark.parametrize(
    ("keys", "reason"),
    [("r\n2\n", "wont-heal"), ("r\n1\n", "wrong-mapping"), ("r\n\n", "unspecified")],
)
def test_review_interactive_reason_key(store, keys, reason):
    r = run(store, input=keys)
    assert r.exit_code == 0, r.output
    assert "Why? 1 wrong mapping  2 won't heal  3 bad data  4 unsure  [Enter] skip" in r.output
    assert store.get_pending(1).rejection.reason == reason


def test_review_clear(store):
    run(store, "--reject", "1", "--reason", "wont-heal")
    r = run(store, "--clear", "1")
    assert r.exit_code == 0, r.output
    assert "Cleared rejection of fix #1" in r.output
    assert store.get_pending(1).rejection.cleared_at is not None


def test_review_clear_not_rejected_exits_1(store):
    assert run(store, "--clear", "1").exit_code == 1


def test_review_abort_at_reason_prompt_does_not_reject(store):
    r = run(store, input="r\n")  # end of input (or Ctrl-C) at the reason prompt
    assert r.exit_code != 0
    assert store.get_pending(1).status == "pending"
