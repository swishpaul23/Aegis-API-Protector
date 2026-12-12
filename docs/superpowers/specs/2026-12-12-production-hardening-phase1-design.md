# Production hardening, Phase 1: design

Date: 2026-12-12. Branch: `feat/production-hardening-phase1`.
Covers features 4 (structured logging), 1 (idempotency), 2 (retries and circuit
breaker), 3 (fail-open failure recovery), in that build order. Features 5 to 9 are
designed separately (5, OpenTelemetry, is parked; 6, benchmarks, has an open question).

## Intent

Aegis heals API schema drift with rules first and an LLM agent second, and runs as a
per-run CLI (`aegis check`, usually on a scheduler) or as a library (`Healer`,
`Pipeline`). Phase 1 makes it safe to run unattended: a rejected fix is not proposed
again, LLM outages are survived instead of retried blindly, one bad record never stops
a run, old quarantined data does not pile up, and every run leaves a machine-readable,
payload-free trail.

## Goals, non-goals, anti-goals

Goals
- A human rejection stops the same drift from producing the same fix again.
- Transient LLM failures are retried with backoff; a provider outage stops LLM calls
  fast and quarantines records instead of crashing or looping.
- Healthy records always flow; invalid records never reach the sink.
- Quarantine is bounded in age and never deletes silently.
- JSON Lines logs with a `run_id`, readable by `jq` and CI.

Non-goals
- Dashboards (parked as feature 10), OpenTelemetry (feature 5, parked), concurrency
  control between simultaneous runs (feature 7), benchmarks, CI/CD, new test styles.
- Changing the meaning of exit codes 0, 1 and 2.

Anti-goals (failure even if it "works")
- Any payload value in logs, run log, pending files, rejection records, or exception
  text written anywhere committed.
- A suppression, expiry or retry that happens without a log event.
- The library installing log handlers or otherwise configuring the host's logging.

## What already exists (do not rebuild)

- Dry-run gate for proposals: `check` -> `validate_patch` on raw samples, `scope_errors`,
  and a final `validate_patch` (`healer._run`). Structured output (`MappingPatch`).
- Fingerprint reuse: `_signature`, `_pending_for`, `_reusable_pending`.
- Atomic writes, `StalePatchError` on stale approvals.
- Quarantine of failing records and replay of the quarantine on every `Pipeline.run`;
  `aegis replay`.
- Run log `runs.jsonl` (one line per `validate()`), including LLM usage and estimated
  cost (`runlog.py`, `agent.Usage`).
- Exit codes in `aegis check`: 0 ok/healed, 1 pending, 2 failed.

## Approaches considered

Idempotency
- A. Fingerprint-and-reuse plus rejection memory (chosen). Builds on `_signature` and the
  existing pending files; the only new storage is a `rejection` field.
- B. Applied-marker envelope (`applied_fix_ids`) with a ban on in-place mappings as
  fallback. Dropped after reading the code: every path applies mappings to raw records,
  so double-apply cannot happen, and banning source == target would break meaning-drift
  scale fixes, which are in place by design.
- C. Contract only. Kept for double-apply (see "Raw records only").

Retries
- A. Retry the LLM call only (chosen). B. Also storage writes. C. Everything. Only the
  LLM call fails transiently; retrying local, deterministic code hides real bugs.

Breaker state
- In-memory behind an interface (chosen). Persisted state file was rejected for now:
  per-run CLI loses at most 3 failed calls per run to rediscover an outage, and a file
  adds races (feature 7) and stale state.

Failure handling
- Quarantine and continue (chosen) vs pass-through raw (integrity risk) vs halt.
- Recovery: auto-replay each run plus manual command (chosen; already exists).
- Expiry: age cap with export (chosen) vs size cap (drops data) vs warn only (PII grows).

Logging
- JSON Lines only (chosen) vs logfmt vs both.
- Destinations: stderr plus files (chosen); SQLite rejected (dashboard creep).

## Design

### F4. Structured logging

New module `src/aegis_healer/logs.py` (never name it `logging.py`: it would shadow the
stdlib).

- `log_event(event: str, level=logging.INFO, **fields)`: emits on logger `aegis_healer`
  with `extra={"aegis": fields}`. All new log calls go through it.
- `JsonFormatter`: one JSON object per line with `ts` (UTC ISO), `level`, `event`,
  `msg`, `run_id`, plus allowlisted fields. Unknown fields are dropped, not written.
  Exceptions are written as `error_type` and `where` (`module:line`) only; no traceback
  text, no exception message (they embed values).
- Allowlist: `run_id, event, model_key, signature, pending_id, rejection_id,
  reason_code, batch_id, count, attempt, delay_s, status, error_type, calls,
  input_tokens, output_tokens, est_cost_usd, state, version, exit_code, age_days`.
- `signature` in logs is an 8-hex sha256 of the masked drift signature, never the raw
  tuple.
- Run id: a `contextvars.ContextVar`. `run_context()` sets one (uuid4 hex, 12 chars) if
  none is set. The CLI sets it once per invocation; `Pipeline.run` sets it so its
  `validate()` and replay share one; `Healer.validate` sets one only if none is active.
- `RunRecord` gains `run_id: str | None = None` (old lines still load).
- Library behavior: `aegis_healer/__init__.py` adds a `NullHandler` to `aegis_healer`.
  The library never adds real handlers. Existing `logging.getLogger("aegis_healer")`
  warnings keep working (their messages are already value-free).
- CLI behavior: the app callback installs a stderr handler with `JsonFormatter`, level
  from `AEGIS_LOG_LEVEL` (default INFO). The file handler is attached once the store root
  is known (in the shared `get_store()` helper; idempotent):
  `<root>/aegis.log`, `RotatingFileHandler`, 1 MB x 3 backups. `--no-log-file` (global
  option) disables it. File mode 0600 on POSIX (best effort on Windows).
  `aegis.log*` is added to `<root>/.gitignore` with the same helper quarantine uses.
- Stdout stays for command output (Rich tables); logs never go to stdout.

Events (initial set): `run_started, run_finished, fix_proposed, fix_reused,
fix_suppressed, llm_retry, llm_failed, breaker_opened, breaker_half_open,
breaker_closed, records_quarantined, quarantine_released, quarantine_expired,
quarantine_size_warning, unexpected_record_error, run_aborted`.

### F1. Idempotency: rejection memory

Data
- `PendingPatch.rejection: Rejection | None`, with
  `reason: Literal["wrong-mapping", "wont-heal", "bad-data", "unsure", "unspecified"]`,
  `note: str = ""` (max 500 chars, control characters stripped), `rejected_at`,
  `cleared_at: datetime | None`.
- No new files: the rejection lives in the existing `pending/NNNN.json`.
- Old rejected files with no `rejection` field load as `unspecified`.

Store (`MappingStore` protocol and `FileStore`)
- `resolve_pending(pending_id, approve, rejection: Rejection | None = None)`; rejecting
  without one stores `unspecified`.
- `list_rejected(model_key) -> list[PendingPatch]`: status `rejected`, not cleared.
- `clear_rejection(pending_id)`: sets `cleared_at`; the fix stays rejected for audit.

Lookup rule ("until the drift signature changes")
- For each drift group in `Healer._run`, compute `sig = _signature(mask_report(report))`.
- A rejection matches when `_signature(item.report)` equals `sig` (pending reports are
  stored masked, so both sides compare masked signatures). A changed drift shape, or new
  active mappings that change what still drifts, produces a different signature and the
  rejection no longer applies.
- Known limit: a pending file stores only the first group's report, so a rejection of a
  multi-group fix only matches the first group's shape.

Per-code effect
- `wont-heal`: no agent call for that group. The run returns `failed` with message
  `Suppressed by rejection #N (wont-heal)`; failing records are quarantined as today.
  Run log code `suppressed`.
- `wrong-mapping` and `unspecified`: the agent may run, but the group's `check` rejects a
  proposal whose agent mappings equal (`_mapping_sig`) the agent-origin mappings of the
  rejected fix, with the error `mapping rejected by a reviewer (fix #N); propose a
  different one`. The existing propose/check loop then retries with that feedback.
- `bad-data`, `unsure`: recorded for audit, no suppression.
- Every suppression emits `fix_suppressed` with `rejection_id` and `reason_code`.
  Suppression is never silent: records still quarantine.

CLI (`aegis review`)
- `--reject N` (reason `unspecified`), `--reject N --reason CODE --note TEXT`.
- Interactive: after `r`, one prompt `Why? 1 wrong mapping  2 won't heal  3 bad data
  4 unsure  [Enter] skip`.
- `--clear N`: clears the rejection, prints what was cleared.
- `--note` help text warns not to paste data values (pending files are committed). The
  note is shown with `safe()` and never logged.

Raw records only (double-apply)
- Rule, written in `mapping.py`'s module docstring and on `apply_mappings`: mappings are
  always applied to raw API records, never to mapped output. Quarantine stores raw
  records; replay and validation start from raw.
- Regression tests: with an in-place scale mapping active (`price -> price`), running
  `validate()` twice on the same payload, and replaying the same quarantine twice, give
  identical records; quarantined records are byte-identical to the raw input.

Already covered, no work: dry-run gate, structured output, one LLM call per signature.

### F2. Retries and circuit breaker

New module `src/aegis_healer/agent/resilience.py`.

- `RetryPolicy(base_s=5, attempts=4, cap_s=30, deadline_s=180)`.
- `is_transient(exc)`: timeout, connection error, HTTP 429, HTTP 5xx. Everything else
  (400, 401, 403, other 4xx) is not transient.
- `retry_call(fn, policy, *, sleep, rand, clock)`: full jitter,
  `delay = rand(0, min(cap, base * 2 ** (n - 1)))`. A `Retry-After` header up to the cap
  sets the delay to at least that value; above the cap the call fails at once without
  waiting. Stops early when the deadline would be passed. Emits `llm_retry` per wait
  (`attempt`, `delay_s`, `error_type`). Injectable `sleep`, `rand`, `clock` for tests.
- `CircuitBreaker(threshold=3, cooldown_s=60, state=InMemoryBreakerState(), clock)`.
  Counts consecutive calls that failed after retries were exhausted. States closed ->
  open (after 3) -> half-open (after 60 s, one probe) -> closed on success or open on
  failure. `BreakerState` protocol (`get_state`/`set_state`) so a persisted store can be
  added later. One process-wide default breaker; injectable.
- `ProviderUnavailable(AgentError)`: raised when the breaker is open or retries are
  exhausted on transient errors.

Wiring in `AgentProposer`
- `ChatAnthropic(max_retries=0)`: the SDK must not retry underneath us.
- `propose_node` calls `breaker` then `retry_call(self.llm.invoke)`.
  - Transient failures: retried with backoff; they do not count against the LLM call
    budget and their error text is not sent to the LLM.
  - Retries exhausted or breaker open: `ProviderUnavailable` propagates out of the graph
    (like `BudgetExceeded` today).
  - Non-transient API errors (400/401/403): `AgentError` at once, no retry.
  - Malformed model output: unchanged (fed back to the LLM within `max_attempts`).
- `Usage.calls` counts one per proposal attempt, not per transient retry.
- `run_message` maps provider failures to the code `provider_unavailable`.
- Logs: signature and attempt number only; never the request (it holds samples).

Already covered: `ProviderUnavailable` is an `AgentError`, so the run returns `failed`
and failing records are quarantined by the existing path.

### F3. Fail-open recovery

Principle: fail-open for the pipeline, fail-closed for the data.

Per-record isolation
- In `Healer._split`, errors caused by bad data (`ValidationError`, `ValueError`,
  `KeyError`, plus whatever `paths.get_path` raises on unexpected shapes: the builder
  verifies the list) mark the record failing, as today.
- Any other exception also marks the record failing, increments an `unexpected` count,
  and emits `unexpected_record_error` with `error_type` only.
- Guard: if more than 50% of a `validate()` call's records (or a replay's records) hit
  an unexpected exception, raise `UnexpectedErrorRate` (value-free message). Expected
  drift failures never count toward the guard, since real drift can fail 100%.

Quarantine expiry
- `Quarantine.expire(max_age_days=30) -> ExpireResult`: for each batch whose `created_at`
  is older than the cutoff, write `<root>/quarantine-expired/<batch_id>.json`
  (atomic, 0600), then remove the batch only if the export succeeded. Emits
  `quarantine_expired` (`count`, `batch_id`, `model_key`, `age_days`).
- `quarantine-expired/` is added to `<root>/.gitignore` (it holds raw payloads). Exports
  are never deleted by Aegis; the CLI prints their folder path, never their contents.
- Merge window (builder's call made here): `add_or_merge` only merges into a batch
  created in the last 24 hours, otherwise it starts a new batch, and it deduplicates
  against all open batches with the same merge key. Without this, a batch that keeps
  receiving merges would expire records the moment they arrive.
- Runs: `Pipeline.run` and `aegis replay` expire before replaying.
  `Pipeline(quarantine_max_age_days=30)`, `aegis replay --expire-days N`
  (`0` disables).
- Soft size warning: after quarantining, if a model's quarantine holds 10,000 or more
  records, emit `quarantine_size_warning`. No hard cap.

Exit codes (`aegis check`)
- 0 ok/healed, 1 pending, 2 failed: unchanged.
- New: 3 run error (fetch error, unreadable records, `UnexpectedErrorRate`, any other
  unhandled exception; the CLI prints the error type only). Fetch and read errors move
  from 2 to 3. CHANGELOG and README note the change. Other commands keep their codes.

## Security summary

- Field allowlist in the formatter; exception text never logged.
- Log files and exports 0600; `aegis.log*` and `quarantine-expired/` gitignored.
- Reviewer notes capped, sanitised, never logged; help text warns against values.
- No request bodies in retry logs.
- SDK retries disabled so our policy (and its logging rules) is the only one.

## Left to the builder

- Exact `paths.get_path` exception types for the expected set.
- Event emission points beyond the listed events.
- Whether the half-open probe needs its own log line beyond `breaker_half_open`.
- Test file layout (follow existing `tests/test_<module>.py`).

## Build order

F4 -> F1 -> F2 -> F3. F3 depends on F1 (suppression reaches quarantine), F2 (provider
failures reach quarantine) and F4 (events, exit codes).
