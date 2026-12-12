# Production hardening Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rejection memory, LLM retries with a circuit breaker, per-record isolation with quarantine expiry, and payload-free JSON logging for Aegis.

**Architecture:** Two new modules (`logs.py`, `agent/resilience.py`); everything else extends existing files (`store`, `healer`, `quarantine`, `pipeline`, `runlog`, CLI). The library only emits log records; the CLI owns handlers.

**Tech Stack:** Python 3.11+, pydantic 2, typer, langchain-anthropic, stdlib `logging`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-12-production-hardening-phase1-design.md`

## Global Constraints

- No new runtime dependencies.
- No payload value in logs, run log, pending files, rejection records or exception text written anywhere.
- The library never adds a real logging handler; only `NullHandler`.
- Exit codes 0/1/2 of `aegis check` keep their meaning; 3 = run error.
- Retry: base 5 s, 4 attempts, cap 30 s, deadline 180 s, full jitter. Breaker: 3 failures, 60 s cooldown.
- Quarantine: expire after 30 days, merge window 24 h, size warning at 10,000 records.
- Log file: `<root>/aegis.log`, 1 MB x 3, mode 0600; `aegis.log*` and `quarantine-expired/` gitignored in `<root>/.gitignore`.
- Never name a module `logging.py` or `types`-like stdlib names.
- Commit with `git commit -- <paths>`; never stage `evals/real_api/*` or `.ua/`.

## Review Focus

1. A caller passes a payload value as a log field (`log_event("x", email=...)`): it must be dropped, not written. (Task 1)
2. `Retry-After` larger than the 30 s cap: fail at once, no sleep. (Task 7)
3. Export of an expired batch fails (disk/permission): the batch must stay. (Task 10)
4. Pending files written before this change (no `rejection` key): still load, treated as `unspecified`. (Task 3)
5. Reviewer note with newlines/control characters or > 500 chars: stripped and truncated. (Task 3)

---

### Task 1: `logs.py`: JSON formatter, `log_event`, run context

**Files:** Create `src/aegis_healer/logs.py`; Modify `src/aegis_healer/__init__.py`, `src/aegis_healer/runlog.py`; Test `tests/test_logs.py`

**Interfaces — Produces:**
- `ALLOWED_FIELDS: frozenset[str]` (spec list)
- `log_event(event: str, level: int = logging.INFO, **fields) -> None` on logger `aegis_healer`, `extra={"aegis": fields}`, message = event
- `class JsonFormatter(logging.Formatter)`
- `current_run_id() -> str | None`; `@contextmanager run_context(run_id: str | None = None) -> Iterator[str]` (reuses an active id, else new `uuid4().hex[:12]`)
- `sig_hash(signature: tuple) -> str` (8 hex of sha256 of `repr(signature)`)
- `RunRecord.run_id: str | None = None`

- [ ] Step 1: tests `test_formatter_drops_unknown_fields` (`log_event("x", email="a@b.c", count=2)` → parsed JSON has `count == 2`, no `email`, `"a@b.c"` not in line), `test_formatter_exception_type_only` (log `ValueError("SECRET")` with `exc_info` → `error_type == "ValueError"`, `"where"` present, `"SECRET"` not in line), `test_run_context_reuses_active_id`, `test_line_has_run_id_inside_context`, `test_library_has_null_handler`, `test_runrecord_old_line_loads` (line without `run_id`).
- [ ] Step 2: run `pytest tests/test_logs.py -q` → FAIL (module missing).
- [ ] Step 3: implement; formatter output keys `ts, level, event, msg, run_id` + allowlisted fields; `__init__.py` adds `NullHandler`; `Healer._log_run` sets `run_id=current_run_id()`.
- [ ] Step 4: run tests → PASS; full `pytest -q` → PASS.
- [ ] Step 5: commit `feat(logs): JSON log formatter, run context, payload-free field allowlist`.

### Task 2: CLI logging handlers and run ids

**Files:** Modify `src/aegis_healer/logs.py`, `src/aegis_healer/cli/__init__.py`, `src/aegis_healer/cli/common.py`, `src/aegis_healer/healer.py`, `src/aegis_healer/pipeline.py`, `src/aegis_healer/quarantine.py`; Test `tests/test_logs.py`, `tests/test_cli.py`

**Interfaces — Produces:**
- `ensure_gitignore(root: Path, line: str) -> None` in `quarantine.py` (generalises `_ensure_gitignore`)
- `configure_stderr_logging(level: str | None = None) -> None`, `attach_file_log(root: Path) -> None` (idempotent; 0600; `RotatingFileHandler(maxBytes=1_000_000, backupCount=3)`; adds `aegis.log*` to gitignore)
- CLI global option `--no-log-file`; `get_store()` calls `attach_file_log(root)` unless disabled
- `Healer.validate` and `Pipeline.run` wrap their work in `run_context()`; `validate` emits `run_started`/`run_finished` (`model_key`, `status`, `count`)

- [ ] Step 1: tests `test_attach_file_log_creates_0600_and_gitignore` (POSIX-only skip on Windows), `test_attach_file_log_idempotent` (one handler after two calls), `test_cli_check_writes_aegis_log` (CliRunner check with `--db`; `aegis.log` exists, lines are JSON), `test_cli_no_log_file` (no file), `test_pipeline_shares_run_id` (run log line `run_id` equals ids in captured events).
- [ ] Step 2: run → FAIL.
- [ ] Step 3: implement. Remove CLI handlers in test fixtures via a helper `reset_cli_logging()` in `logs.py` so tests don't leak handlers.
- [ ] Step 4: run → PASS; full suite PASS.
- [ ] Step 5: commit `feat(cli): JSON logs to stderr and rotating .aegis/aegis.log`.

### Task 3: Rejection data and store

**Files:** Modify `src/aegis_healer/store/__init__.py`, `src/aegis_healer/store/files.py`; Test `tests/test_rejection_store.py`

**Interfaces — Produces:**
- `RejectReason = Literal["wrong-mapping", "wont-heal", "bad-data", "unsure", "unspecified"]`
- `class Rejection(BaseModel)`: `reason: RejectReason = "unspecified"`, `note: str = ""` (validator: strip control chars to spaces, truncate to 500), `rejected_at: datetime`, `cleared_at: datetime | None = None`
- `PendingPatch.rejection: Rejection | None = None`; `effective_rejection(item) -> Rejection | None` (rejected item without field → `Rejection(reason="unspecified", rejected_at=item.created_at)`)
- `resolve_pending(pending_id, approve, rejection: Rejection | None = None)`
- `list_rejected(model_key: str) -> list[PendingPatch]` (rejected, not cleared)
- `clear_rejection(pending_id: int) -> None` (ValueError if not rejected or already cleared)

- [ ] Step 1: tests `test_reject_default_unspecified`, `test_reject_with_reason_and_note`, `test_note_sanitised_and_capped` ("a\nb\x00" → "a b ", 600 chars → 500), `test_list_rejected_excludes_cleared`, `test_old_rejected_file_loads_as_unspecified` (delete key from JSON on disk), `test_clear_twice_raises`.
- [ ] Step 2: FAIL. Step 3: implement (protocol + FileStore). Step 4: PASS + suite.
- [ ] Step 5: commit `feat(store): record rejection reason and note; list and clear rejections`.

### Task 4: Healer suppression

**Files:** Modify `src/aegis_healer/healer.py`, `src/aegis_healer/runlog.py`; Test `tests/test_rejection_healer.py`

**Interfaces — Consumes:** Task 3. **Produces:** `run_message` codes `suppressed`; HealResult message prefix `Suppressed by rejection #`.

- [ ] Step 1: tests (fixtures `User`, `V1`, `V2`, `FakeProposer(v2_agent_patch(0.8))`): `test_wont_heal_skips_agent` (reject first pending with `wont-heal`; second run: proposer not called, status `failed`, message starts `Suppressed by rejection #1`, records quarantined, run log message `suppressed`); `test_wrong_mapping_blocks_same_mapping` (proposer returning the same patch → `failed`, `AgentError` text contains `rejected by a reviewer`); `test_wrong_mapping_allows_different_mapping` (FakeProposer returning a different valid patch → new pending); `test_bad_data_does_not_suppress`; `test_cleared_rejection_does_not_suppress`; `test_signature_change_lifts_rejection` (payload drifting differently → agent called); `test_fix_suppressed_event_logged` (caplog record with `aegis["rejection_id"] == 1`).
- [ ] Step 2: FAIL.
- [ ] Step 3: in `_run`, per group: `sig = _signature(mask_report(report))`; matching rejections = `list_rejected(key)` with `_signature(item.report) == sig` (store errors → none). `wont-heal` → return failed result (`failed_records`, `records=valid`, `usage`). `wrong-mapping`/`unspecified` → wrap `check`: if `_mapping_sig([m for m in p.mappings])` equals `_mapping_sig([m for m in item.patch.mappings if m.origin == "agent"])` (compare with `origin` normalised to `"agent"`), return `PatchCheck(ok=False, errors=[f"mapping rejected by a reviewer (fix #{id}); propose a different one"])`. Emit `fix_suppressed`.
- [ ] Step 4: PASS + suite. Step 5: commit `feat(healer): honour rejections until the drift signature changes`.

### Task 5: `aegis review` reasons, notes, clear

**Files:** Modify `src/aegis_healer/cli/review_cmd.py`; Test `tests/test_cli.py`

- [ ] Step 1: tests `test_review_reject_with_reason_note` (`--reject 1 --reason wont-heal --note "dup"` → stored), `test_review_reason_requires_reject` (exit 2 / BadParameter), `test_review_invalid_reason` (BadParameter), `test_review_interactive_reason_key` (input `"r\n2\n"` → `wont-heal`; `"r\n\n"` → `unspecified`), `test_review_clear` (`--clear 1` → `cleared_at` set, output contains `Cleared rejection of fix #1`).
- [ ] Step 2: FAIL. Step 3: implement; `--note` help: "Why it was rejected. Do not paste data values: pending files are committed."; prompt text `Why? 1 wrong mapping  2 won't heal  3 bad data  4 unsure  [Enter] skip`. Step 4: PASS + suite.
- [ ] Step 5: commit `feat(cli): review --reason/--note/--clear and a one-key reason prompt`.

### Task 6: Raw-records-only contract

**Files:** Modify `src/aegis_healer/mapping.py` (docstrings only); Test `tests/test_raw_only.py`

- [ ] Step 1: tests with an in-place scale mapping saved as active (`FieldMapping(source="price", target="price", scale=0.01)` on a small model `Item(price: float, name: str)` defined in the test): `test_validate_twice_same_records`, `test_replay_twice_same_records` (quarantine raw records, replay with `remove=False` twice → equal `released`), `test_quarantine_holds_raw_records` (stored record == input dict).
- [ ] Step 2: run → PASS expected (pins current behaviour; a failure means a real bug: stop and report).
- [ ] Step 3: add the rule to the `mapping.py` module docstring and `apply_mappings` docstring.
- [ ] Step 4: commit `test: pin raw-records-only mapping contract`.

### Task 7: `agent/resilience.py`

**Files:** Create `src/aegis_healer/agent/resilience.py`; Modify `src/aegis_healer/agent/__init__.py`; Test `tests/test_resilience.py`

**Interfaces — Produces:**
- `class ProviderUnavailable(AgentError)` in `agent/__init__.py`
- `RetryPolicy` dataclass: `base_s=5.0, attempts=4, cap_s=30.0, deadline_s=180.0`
- `is_transient(exc) -> bool`: `httpx.TimeoutException`, `httpx.TransportError`, anthropic `APITimeoutError`/`APIConnectionError`, any exception with `status_code` (or `.response.status_code`) 429 or ≥ 500
- `retry_after_s(exc) -> float | None` from `exc.response.headers["retry-after"]` (seconds only)
- `retry_call(fn: Callable[[], T], policy=RetryPolicy(), *, sleep=time.sleep, rand=random.uniform, clock=time.monotonic) -> T` — raises the last exception when not transient; raises `ProviderUnavailable(["provider unavailable"])` when transient retries are exhausted, the deadline would pass, or `Retry-After > cap_s`
- `BreakerState` Protocol (`get_state() -> dict`, `set_state(dict) -> None`), `InMemoryBreakerState`
- `CircuitBreaker(threshold=3, cooldown_s=60.0, state=None, clock=time.monotonic)`: `allow() -> bool`, `record_success()`, `record_failure()`, property `state -> Literal["closed","open","half_open"]`; `default_breaker() -> CircuitBreaker` (process-wide)

- [ ] Step 1: tests with fake `sleep`/`rand`/`clock`: `test_retries_transient_then_succeeds` (delays drawn with upper bounds 5, 10), `test_non_transient_not_retried`, `test_exhausted_raises_provider_unavailable` (4 calls), `test_retry_after_within_cap_respected` (delay ≥ 12), `test_retry_after_over_cap_fails_without_sleep`, `test_deadline_stops_retries`, `test_breaker_opens_after_3`, `test_breaker_half_open_single_probe` (after 60 s one `allow()` True, second False), `test_breaker_probe_failure_reopens`, `test_breaker_success_closes`, `test_breaker_events_logged`.
- [ ] Step 2: FAIL. Step 3: implement (emit `llm_retry`, `breaker_opened`, `breaker_half_open`, `breaker_closed`). Step 4: PASS + suite.
- [ ] Step 5: commit `feat(agent): retry policy with jitter and an in-memory circuit breaker`.

### Task 8: Wire resilience into `AgentProposer`

**Files:** Modify `src/aegis_healer/agent/graph.py`, `src/aegis_healer/runlog.py`; Test `tests/test_agent.py`, `tests/test_runlog.py`

**Interfaces — Consumes:** Task 7. **Produces:** `AgentProposer(..., retry_policy: RetryPolicy | None = None, breaker: CircuitBreaker | None = None, sleep=time.sleep)`; `run_message` code `provider_unavailable`.

- [ ] Step 1: tests (FakeStructuredLLM variants raising a fake 429 error class with `status_code=429`): `test_transient_then_ok_counts_one_call` (`last_usage.calls == 1`, error text never in later prompts), `test_exhausted_raises_provider_unavailable` (propagates from `propose`), `test_breaker_open_skips_llm` (pre-opened breaker → `ProviderUnavailable`, LLM not called), `test_non_transient_api_error_raises_agent_error_no_retry` (status 401 → `AgentError`, 1 LLM call), `test_malformed_output_still_fed_back` (existing behaviour), `test_chatanthropic_max_retries_zero` (monkeypatch `ChatAnthropic` to capture kwargs), `test_run_message_provider_unavailable`.
- [ ] Step 2: FAIL. Step 3: implement; `HealResult` message for provider failure is `Agent could not produce a valid fix: provider unavailable`. Step 4: PASS + suite.
- [ ] Step 5: commit `feat(agent): retry transient LLM errors with backoff; fail fast when the breaker is open`.

### Task 9: Per-record isolation and the unexpected-error guard

**Files:** Modify `src/aegis_healer/healer.py`, `src/aegis_healer/quarantine.py`; Test `tests/test_isolation.py`

**Interfaces — Produces:** `class UnexpectedErrorRate(RuntimeError)` in `healer.py` (message `more than 50% of records hit an unexpected error`); `Healer._split` returns `(valid, failing, unexpected: int)`; all callers updated.

- [ ] Step 1: tests using a model whose `model_validator(mode="before")` raises `RuntimeError` for records with `"boom"`: `test_one_crashing_record_quarantined_rest_load` (3 records, 1 boom → 2 valid, no raise, `unexpected_record_error` event with `error_type == "RuntimeError"`), `test_majority_crash_raises_guard` (3 records, 2 boom → `UnexpectedErrorRate`), `test_full_drift_does_not_trip_guard` (all records fail validation → status not raised), `test_replay_guard`.
- [ ] Step 2: FAIL. Step 3: implement; expected set `(ValidationError, ValueError, KeyError, TypeError)` (confirm `paths.set_path` raises only these on bad shapes); guard checked once per `validate()` (first split) and per `replay()`. Step 4: PASS + suite.
- [ ] Step 5: commit `feat(healer): isolate unexpected per-record errors with a 50% abort guard`.

### Task 10: Quarantine expiry, merge window, size warning

**Files:** Modify `src/aegis_healer/quarantine.py`, `src/aegis_healer/pipeline.py`, `src/aegis_healer/healer.py`, `src/aegis_healer/cli/replay_cmd.py`; Test `tests/test_quarantine_expiry.py`

**Interfaces — Produces:**
- `EXPIRED_DIR = "quarantine-expired"`, `MERGE_WINDOW = timedelta(hours=24)`, `SIZE_WARNING = 10_000`
- `class ExpireResult(BaseModel)`: `expired: list[str]`, `records: int`, `failed: list[str]`
- `Quarantine.expire(max_age_days: int = 30, now: datetime | None = None) -> ExpireResult`
- `Pipeline(..., quarantine_max_age_days: int | None = 30)`; `aegis replay --expire-days N` (default 30, 0 disables)

- [ ] Step 1: tests (write batches with old `created_at` via `QuarantineBatch` + `_write`): `test_expire_exports_then_removes` (export file exists, mode 0600 on POSIX, batch gone, `.gitignore` has `quarantine-expired/`), `test_expire_keeps_young_batches`, `test_export_failure_keeps_batch` (monkeypatch `atomic_write` to raise for the export path → batch kept, id in `failed`), `test_merge_window_starts_new_batch` (existing batch 2 days old with same key → new batch created), `test_merge_dedupes_across_batches`, `test_pipeline_expires_before_replay`, `test_replay_cli_expire_days_zero_disables`, `test_size_warning_event` (monkeypatch `SIZE_WARNING` to 2).
- [ ] Step 2: FAIL. Step 3: implement; export JSON = batch dump; CLI prints `Exported N expired record(s) to <dir>`. Step 4: PASS + suite.
- [ ] Step 5: commit `feat(quarantine): 30-day expiry with export, 24h merge window, size warning`.

### Task 11: Exit code 3 and docs

**Files:** Modify `src/aegis_healer/cli/check_cmd.py`, `CHANGELOG.md`, `README.md`; Test `tests/test_cli.py`

- [ ] Step 1: tests `test_check_fetch_error_exits_3`, `test_check_unreadable_records_exits_3`, `test_check_guard_exits_3` (monkeypatch `Healer.validate` to raise `UnexpectedErrorRate`), `test_check_unexpected_exception_exits_3_type_only` (raise `RuntimeError("SECRET")` → output has `RuntimeError`, not `SECRET`). Update existing tests that expect 2 for fetch/read errors.
- [ ] Step 2: FAIL. Step 3: implement; docstring `Exit 0 ok/healed, 1 pending review, 2 failed, 3 run error.`; emit `run_aborted` with `exit_code`. CHANGELOG `Unreleased` section lists all Phase 1 changes and the 2→3 change; README documents logs, rejection reasons, expiry, exit codes.
- [ ] Step 4: `ruff check .` and full `pytest -q` → clean.
- [ ] Step 5: commit `feat(cli): exit 3 for run errors; docs for Phase 1`.
