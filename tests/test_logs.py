import json
import logging

import pytest

from aegis_healer.logs import JsonFormatter, current_run_id, log_event, run_context
from aegis_healer.runlog import RunRecord


@pytest.fixture
def captured():
    logger = logging.getLogger("aegis_healer")
    records = []

    class _H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = _H()
    logger.addHandler(h)
    old = logger.level
    logger.setLevel(logging.DEBUG)
    yield records
    logger.removeHandler(h)
    logger.setLevel(old)


def fmt(record):
    return JsonFormatter().format(record)


def test_formatter_drops_unknown_fields(captured):
    log_event("x", email="a@b.c", count=2)
    line = fmt(captured[-1])
    data = json.loads(line)
    assert data["event"] == "x"
    assert data["count"] == 2
    assert "email" not in data
    assert "a@b.c" not in line


def test_formatter_exception_type_only(captured):
    try:
        raise ValueError("SECRET")
    except ValueError:
        logging.getLogger("aegis_healer").exception("boom")
    line = fmt(captured[-1])
    data = json.loads(line)
    assert data["error_type"] == "ValueError"
    assert "where" in data
    assert "SECRET" not in line


def test_plain_warning_still_formats(captured):
    logging.getLogger("aegis_healer").warning("could not do %s", "thing")
    data = json.loads(fmt(captured[-1]))
    assert data["msg"] == "could not do thing"
    assert data["level"] == "WARNING"


def test_run_context_reuses_active_id():
    assert current_run_id() is None
    with run_context() as outer:
        assert len(outer) == 12
        with run_context() as inner:
            assert inner == outer
    assert current_run_id() is None


def test_line_has_run_id_inside_context(captured):
    with run_context("abc123") as rid:
        log_event("y")
    assert json.loads(fmt(captured[-1]))["run_id"] == rid == "abc123"


def test_library_has_null_handler():
    import aegis_healer  # noqa: F401

    handlers = logging.getLogger("aegis_healer").handlers
    assert any(isinstance(h, logging.NullHandler) for h in handlers)


def test_runrecord_old_line_loads():
    line = '{"at":"2026-01-01T00:00:00Z","model_key":"m","status":"ok","records":1,'
    line += '"healed_or_valid":1,"failed_records":0}'
    assert RunRecord.model_validate_json(line).run_id is None
