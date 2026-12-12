"""Autop runner — the customer-side executor (installs the `autop` command).

It dials out to the control plane, claims leased jobs, and runs every
LLM-backed Autopilot flow locally with the customer's own clones, worktrees,
and coding-agent CLI. It never holds a GitHub App key and never reads the
provider credential the CLI uses.

Modules:

- `cli`          — `autop runner enroll | run | status | drain`
- `config`       — local, non-secret runner config (schema v1)
- `protocol`     — protocol version range and message constants
- `client`       — register/claim/heartbeat/events/complete/fail/abandon (phase 2)
- `executor/`    — extracted from the Autopilot core's `dispatcher.py` (phase 3)
- `credentials/` — git credential helper + gh wrapper fetching per-job tokens (phase 3)
- `hooks/`       — Claude Code hooks ported from the core (phase 3)
"""

__version__ = "0.2.68"
