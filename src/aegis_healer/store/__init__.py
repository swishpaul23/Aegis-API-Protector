"""Where mappings, their history, and pending fixes live."""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field, field_validator

from aegis_healer.types import DriftReport, FieldMapping, MappingPatch, MeaningFinding


class MappingVersion(BaseModel):
    version: int
    mappings: list[FieldMapping]
    reason: str
    created_at: datetime


RejectReason = Literal["wrong-mapping", "wont-heal", "bad-data", "unsure", "unspecified"]
REJECT_REASONS: tuple[str, ...] = ("wrong-mapping", "wont-heal", "bad-data", "unsure")
MAX_NOTE = 500
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class Rejection(BaseModel):
    """Why a reviewer rejected a fix. Lives inside the (committed) pending file."""

    reason: RejectReason = "unspecified"
    note: str = ""  # reviewer text: never logged; must not hold data values
    rejected_at: datetime
    cleared_at: datetime | None = None  # set by `review --clear`: no longer suppresses

    @field_validator("note")
    @classmethod
    def _clean_note(cls, v: str) -> str:
        return _CONTROL.sub(" ", v)[:MAX_NOTE]


class PendingPatch(BaseModel):
    id: int
    model_key: str
    patch: MappingPatch
    report: DriftReport
    samples: list[dict] = Field(default_factory=list)
    base_version: int
    status: Literal["pending", "approved", "rejected", "kept", "superseded"] = "pending"
    kind: Literal["schema", "meaning"] = "schema"
    findings: list[MeaningFinding] = Field(default_factory=list)
    superseded_by: int | None = None  # the newer meaning fix that replaced this one
    rejection: Rejection | None = None  # set when rejected; absent on older files
    created_at: datetime


def effective_rejection(item: PendingPatch) -> Rejection | None:
    """The rejection of a rejected fix; files from before reasons existed are unspecified."""
    if item.status != "rejected":
        return None
    return item.rejection or Rejection(reason="unspecified", rejected_at=item.created_at)


def not_open(item: PendingPatch) -> str:
    """Why a fix can't be resolved any more (value-free)."""
    if item.status == "superseded" and item.superseded_by is not None:
        return f"fix #{item.id} was superseded by #{item.superseded_by}"
    return f"fix #{item.id} is already {item.status}"


class StalePatchError(Exception):
    """The mappings changed after this pending fix was proposed."""


class MappingStore(Protocol):
    root: Path | None  # optional: where the run log lives; absent means no run log

    def get_active(self, model_key: str) -> list[FieldMapping]: ...
    def active_version(self, model_key: str) -> int: ...
    def save_active(self, model_key: str, mappings: list[FieldMapping], reason: str) -> int: ...
    def history(self, model_key: str) -> list[MappingVersion]: ...
    def rollback(self, model_key: str, version: int) -> int: ...
    def add_pending(
        self,
        model_key: str,
        patch: MappingPatch,
        report: DriftReport,
        samples: list[dict] | None = None,
        kind: Literal["schema", "meaning"] = "schema",
        findings: list[MeaningFinding] | None = None,
    ) -> int: ...
    def get_pending(self, pending_id: int) -> PendingPatch: ...
    def list_pending(self, model_key: str | None = None) -> list[PendingPatch]: ...
    def resolve_pending(
        self, pending_id: int, approve: bool, rejection: Rejection | None = None
    ) -> int | None: ...
    def list_rejected(self, model_key: str) -> list[PendingPatch]: ...
    def clear_rejection(self, pending_id: int) -> None: ...


def merge(active: list[FieldMapping], new: list[FieldMapping]) -> list[FieldMapping]:
    """New mappings replace active ones with the same target."""
    targets = {m.target for m in new}
    return [m for m in active if m.target not in targets] + list(new)


def default_store() -> MappingStore:
    from aegis_healer.store.files import FileStore

    return FileStore(os.environ.get("AEGIS_DIR", ".aegis"))


__all__ = [
    "MappingStore",
    "MappingVersion",
    "PendingPatch",
    "REJECT_REASONS",
    "RejectReason",
    "Rejection",
    "StalePatchError",
    "default_store",
    "effective_rejection",
    "merge",
    "not_open",
]
