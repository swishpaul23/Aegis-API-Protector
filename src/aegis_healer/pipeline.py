"""Pipeline: fetch -> heal -> load valid -> quarantine blocked -> release after approval."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from aegis_healer.healer import Healer, HealResult, Status
from aegis_healer.logs import run_context
from aegis_healer.paths import model_key
from aegis_healer.quarantine import MAX_AGE_DAYS, Quarantine, apply_replay, replay


class PipelineRun(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    status: Status
    loaded: int  # records sunk this run, including released ones
    quarantined: int  # records waiting in quarantine for this model after the run
    pending_id: int | None = None
    result: HealResult


class Pipeline:
    def __init__(
        self,
        fetch: Callable[[], Any],
        model: type[BaseModel],
        sink: Callable[[list[BaseModel]], None],
        healer: Healer | None = None,
        records_path: str | None = None,
        quarantine_max_age_days: int | None = MAX_AGE_DAYS,
    ) -> None:
        self.fetch = fetch
        self.model = model
        self.sink = sink
        self.healer = healer or Healer()
        self.records_path = records_path
        self.quarantine_max_age_days = quarantine_max_age_days  # None or 0: never expire

    def run(self) -> PipelineRun:
        """Fetch, heal, load, then release approved quarantined records.

        If the sink raises, the exception propagates: the healer's own writes (mappings,
        pending fixes, quarantine, run log) are already done, and quarantined batches are
        kept. Records sunk before the failure will be sunk again on the next fetch, so sinks
        must be idempotent (upsert by key).
        """
        with run_context():
            return self._run()

    def _run(self) -> PipelineRun:
        payload = self.fetch()  # errors propagate: the caller's scheduler retries
        result = self.healer.validate(payload, self.model, self.records_path)
        loaded = 0
        if result.records:
            self.sink(result.records)
            loaded += len(result.records)
        sunk = {r.model_dump_json() for r in result.records}

        root = getattr(self.healer.store, "root", None) if self.healer.persist else None
        remaining = 0
        if root is not None:
            quarantine = Quarantine(Path(root))
            if self.quarantine_max_age_days:
                # Expire first: an expired record is exported for a human, never replayed.
                quarantine.expire(self.quarantine_max_age_days, model_key(self.model))
            released = replay(quarantine, self.healer, self.model, remove=False)
            if released.released:
                # Records the fetch re-served were already delivered this run.
                fresh = []
                for r in released.released:
                    dump = r.model_dump_json()
                    if dump not in sunk:
                        sunk.add(dump)
                        fresh.append(r)
                if fresh:
                    self.sink(fresh)  # change quarantine only after the sink accepted them
                    loaded += len(fresh)
                apply_replay(quarantine, released)  # logs a warning per failed batch
            key = model_key(self.model)
            dead = set(released.dead_batches)
            remaining = sum(len(b.records) for b in quarantine.list(key) if b.id not in dead)
        return PipelineRun(
            status=result.status,
            loaded=loaded,
            quarantined=remaining,
            pending_id=result.pending_id,
            result=result,
        )
