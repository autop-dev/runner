"""The executor: everything that runs where the clone is.

Extracted from the Autopilot core's `dispatcher.py` (example-org/autopilot-core@48839d0),
split by the dependency map recorded as D33:

* `settings`  — the core's `config.*` runtime constants, as `AUTOP_*` env
* `outcome`   — `RunOutcome` / `PublicationVerification` (the typed result the
                plane receives instead of `jobs.finish`)
* `telemetry` — stream-json projection (`_track_event` and friends) onto an
                `EventSink` instead of the core's `jobs.update`/`add_activity`
* `transport` — prompt hand-off, stdin feeding, the pytest-gate watchdog
* `runtime`   — `run_agent` (Claude Code) and its guards/hooks wiring

Semantics are the core's unless a DECISIONS.md entry says otherwise.
"""
