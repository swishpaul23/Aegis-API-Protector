"""Structured, payload-free logging.

The library only emits records on the ``aegis_healer`` logger (through ``log_event``);
it never installs handlers. The CLI installs ``JsonFormatter`` handlers.

Every line is one JSON object. Only allowlisted fields are written: anything else a
caller passes is dropped, so a payload value can never reach a log by accident.
Exceptions are written as their type and location only (messages embed values).
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

LOGGER = "aegis_healer"

ALLOWED_FIELDS = frozenset(
    {
        "run_id",
        "event",
        "model_key",
        "signature",
        "pending_id",
        "rejection_id",
        "reason_code",
        "batch_id",
        "count",
        "attempt",
        "delay_s",
        "status",
        "error_type",
        "calls",
        "input_tokens",
        "output_tokens",
        "est_cost_usd",
        "state",
        "version",
        "exit_code",
        "age_days",
    }
)

_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("aegis_run_id", default=None)


def current_run_id() -> str | None:
    return _RUN_ID.get()


@contextmanager
def run_context(run_id: str | None = None) -> Iterator[str]:
    """Bind a run id for the duration of the block; an active id is reused."""
    active = _RUN_ID.get()
    if active is not None:
        yield active
        return
    token = _RUN_ID.set(run_id or uuid.uuid4().hex[:12])
    try:
        yield _RUN_ID.get()  # type: ignore[misc]
    finally:
        _RUN_ID.reset(token)


def sig_hash(signature: tuple) -> str:
    """A short, value-free handle for a drift signature."""
    return hashlib.sha256(repr(signature).encode()).hexdigest()[:8]


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    logging.getLogger(LOGGER).log(
        level, event, extra={"aegis": {"event": event, "run_id": current_run_id(), **fields}}
    )


def _scalar(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "event": None,
            "msg": record.getMessage(),
            "run_id": current_run_id(),
        }
        fields = getattr(record, "aegis", None) or {}
        for key, value in fields.items():
            if key in ALLOWED_FIELDS:
                out[key] = _scalar(value)
        if record.exc_info and record.exc_info[0] is not None:
            out["error_type"] = record.exc_info[0].__name__
            tb = record.exc_info[2]
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            if tb is not None:
                out["where"] = f"{tb.tb_frame.f_globals.get('__name__', '?')}:{tb.tb_lineno}"
        return json.dumps(out, default=str)
