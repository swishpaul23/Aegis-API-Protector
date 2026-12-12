# Changelog

## Unreleased

- **Exit codes:** `aegis check` exits `3` for run errors (fetch failed, unreadable records,
  unexpected crash). These used to exit `2`, which now only means "failed: needs a human".
- **Rejections are remembered** until the drift signature changes: `aegis review --reject ID
  --reason wrong-mapping|wont-heal|bad-data|unsure [--note TEXT]`, a one-key reason prompt
  in interactive review, and `aegis review --clear ID`. Pressing Ctrl-C (or ending input) at
  that prompt now cancels instead of rejecting: scripts that pipe `r` must add a newline.
- **LLM retries:** transient errors (timeouts, 429, 5xx) are retried with jittered backoff
  (base 5 s, 4 attempts, 30 s cap, 180 s per call); a circuit breaker stops calls for 60 s
  after 3 failed calls. The Anthropic SDK's own retries are turned off. Transient retries
  no longer use up the LLM call budget or the agent's attempts.
- **Per-record isolation:** a record that crashes the model is quarantined and the run goes
  on; more than 50% crashing records abort the run (`UnexpectedErrorRate`).
- **Quarantine expiry:** batches older than 30 days are exported to
  `.aegis/quarantine-expired/` and then removed (`Pipeline(quarantine_max_age_days=)`,
  `aegis replay --expire-days`). Batches merge new records for 24 hours only. A size
  warning is logged at 10,000 records.
- **Structured logs:** JSON lines on stderr and in `.aegis/aegis.log` (rotated, owner-only,
  gitignored), with a `run_id`; `--no-log-file` and `AEGIS_LOG_LEVEL`. Run log lines gain
  `run_id`. The library adds only a `NullHandler`.

## 0.1.2 (2026-11-22)

- Rule matcher no longer auto-applies a same-name move when the field's parent object
  changed (found by the real-API eval); those now go to the agent and the review threshold.

## 0.1.1 (2026-11-21)

- Package metadata links to the GitHub repository.
- Source package no longer includes demo output (`released.jsonl`, `.aegis/`).
- README and GitHub Actions template point at the published package.

## 0.1.0 (2026-11-21)

First release: schema drift healing (rules first, then a LangGraph agent on Claude Haiku),
confidence threshold with human review, quarantine and replay, `Pipeline`, meaning drift
(scale, timezone, category), privacy masking, LLM call budget, run log, notifications.
