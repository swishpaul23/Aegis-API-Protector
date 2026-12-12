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
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from aegis_healer.fsutil import ensure_gitignore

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


# ── CLI-only handler management ─────────────────────────────
LOG_FILE = "aegis.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3

_cli_handlers: list[logging.Handler] = []
_file_log_enabled = True


def _remove(file_handlers: bool) -> None:
    logger = logging.getLogger(LOGGER)
    for h in [h for h in _cli_handlers if isinstance(h, logging.FileHandler) == file_handlers]:
        logger.removeHandler(h)
        _cli_handlers.remove(h)
        h.close()


def configure_stderr_logging(level: str | None = None) -> None:
    """CLI only: JSON lines on stderr. Replaces a previous CLI stderr handler."""
    import os
    import sys

    _remove(file_handlers=False)
    name = (level or os.environ.get("AEGIS_LOG_LEVEL") or "INFO").upper()
    logger = logging.getLogger(LOGGER)
    logger.setLevel(getattr(logging, name, logging.INFO))
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    _cli_handlers.append(handler)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """Keeps every log file (including ones created on rollover) owner-only."""

    def _open(self):  # type: ignore[no-untyped-def]
        import os

        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


def bind_cli_run_id() -> str:
    """CLI only: a fresh run id for this invocation (one process, one command)."""
    run_id = uuid.uuid4().hex[:12]
    _RUN_ID.set(run_id)
    return run_id


def set_file_log_enabled(enabled: bool) -> None:
    global _file_log_enabled
    _file_log_enabled = enabled


def attach_file_log(root: str | Path) -> None:
    """CLI only: rotating JSON log at <root>/aegis.log (0600, gitignored). Idempotent."""
    if not _file_log_enabled:
        return
    import os

    root = Path(root)
    path = (root / LOG_FILE).resolve()
    for h in _cli_handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == path:
            return
    _remove(file_handlers=True)
    root.mkdir(parents=True, exist_ok=True)
    ensure_gitignore(root, LOG_FILE + "*")
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        os.close(fd)
    handler = _PrivateRotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger(LOGGER)
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    _cli_handlers.append(handler)


def reset_cli_logging() -> None:
    """Remove every handler the CLI installed and restore defaults (tests, embedding)."""
    logger = logging.getLogger(LOGGER)
    for h in list(_cli_handlers):
        logger.removeHandler(h)
        h.close()
    _cli_handlers.clear()
    logger.setLevel(logging.NOTSET)
    set_file_log_enabled(True)
    _RUN_ID.set(None)
