# AGENTS.md — runner

In-repo discipline for the ATC runner. Cross-repo rules, architecture
invariants, and the design record live in the workspace root `AGENTS.md` and
`specs/001-atc-platform/` on the operator's own machine.

**In an Autop job those files are not on the runner, by design.** Do not look
for them: never run `find ..`, `find ~` or any search outside this checkout
for another `AGENTS.md`, the workspace root or the design record (such a
search over the runner's worktrees stalls the job, runner#203, runner#210).
This file, the issue and the pinned spec staged with the job are everything
the work needs. When one of them seems to be missing, say so in the PR and
carry on.

## What this repo is

The executor installed on a customer's machine. It installs the `autop` command and dials out to
`api.autop.dev`, claims leased jobs for its workspace, and runs every
LLM-backed Autopilot flow locally: clones and worktrees, prompt transport,
hooks and command guards, the customer's unmodified `claude`/`codex`/`gemini`
CLI (D32; `kimi` is refused, D34), publication verification, structured outcomes. It publishes as the
Coder App using per-job tokens fetched from the plane; it never holds an App
key and never reads the provider credential the CLI uses.

Most of this code is *ported* from the Autopilot core. Port in modules of
≤ ~800 lines, bring the tests along, and name the source function in the
commit body.

## Layout

```
autop_runner/cli.py        autop runner enroll | run | status | drain | setup; issue; skills;
                           agent auth | status (setup/agentauth.py, R009)
autop_runner/config.py     local non-secret config, schema v1
autop_runner/protocol.py   protocol range and flow/runtime names
autop_runner/client.py     /api/runner/v1 client with typed failures
autop_runner/worker.py     register → claim loop → LeaseSession (heartbeat, events,
                           one terminal report); the built-in `noop` executor
autop_runner/credstore.py  runner credential file (0600) / AUTOP_RUNNER_TOKEN
autop_runner/redact.py     source-side redaction of events and outcomes
autop_runner/load.py       load samples: cpu, memory (/proc/meminfo or vm_stat),
                           disks, `docker system df` (control spec 028 US8/US9)
autop_runner/executor/     ported from dispatcher.py (D33): settings, outcome,
                           telemetry, transport, runtime (run_agent; its
                           hook/env/trust/dump helpers in runtime_prep;
                           phase_watchdog: shell-phase stall kill, core
                           a7a5bd3/8197c16), external
                           (codex/gemini), routing, gitops, publication (+
                           diagnostics, remote_proof, publication_push: the
                           runner's own post-run push, core b4c1b5d;
                           credential_check: the pre-agent credential
                           preflight, core 0471f06/f597b8d), prompts,
                           implement (+ implement_publish, implement_recovery,
                           implement_reuse, D39; implement_credential_recovery:
                           the no-agent exact-SHA republish of a kept
                           checkout, protocol 4, core 5885ecf / D78),
                           review + review_diff (pr_review verdicts, D36;
                           review_coverage: runtime-safe inputs, partial
                           coverage and abort reasons, core 307aa9d/d209ab4),
                           review_runtime (declared input ceilings, turn-cap
                           partial output, startup-fault retry, core
                           99ef7f8/3ad2da6),
                           pre_review (+ pre_review_outcome: repair
                           classifiers, DECLINE: contract, core ed6add5),
                           review_worktree (+ review_preflight:
                           typed resolve/reset, one repair + retry, core
                           0272b4b/e36f1fc), rubric, fixes (ci_fix,
                           conflict_fix), address_review (+ review_completion:
                           pushed head or marked NO_CHANGE reply, one resumed
                           Claude turn, core 2b3bc73/66ffb7a), suggestion, issue_comment
                           (D37), issue_mention (a trusted coder mention on a
                           plain issue, protocol 4, core f10f526 / D86), epic,
                           retro (D38), toolchain (the repository's pinned
                           Node/Python/Go on PATH, R033), reap + reap_inspect (the worktree
                           reaper: finished and stalled worktrees removed,
                           unpublished work preserved first, protocol 5,
                           spec 306 / D94), authoring_prompt +
                           authoring_turn (the authoring chat's prompt and
                           turn-result validation, spec 042 US5, R023),
                           flowkit; registry (kind → executor)
autop_runner/credentials/  per-job token broker, git credential helper, gh shim (D-A),
                           git shim (no `--author`; `--reset-author` on an amend;
                           replays re-authored; also the per-job exec path, R016)
autop_runner/hooks/        Claude Code hooks, copied from the core (D34 rename only)
autop_runner/tools/        tool_output.py, dependency_guard.py (copied from the core)
autop_runner/issues.py     autop issue add | link | subs | labels: file work as the
                           person's own gh login (core add-task.sh, D100)
autop_runner/skills.py     explicit clone/pull of public autop-dev/skills and
                           managed copies; no bundled skills or execution dependency
deploy/                        Dockerfile + compose.yml (container install, the
                           default, FR-026), dev.autop.runner.plist (launchd) and
                           autop-runner.service (systemd user unit) for the
                           direct-host opt-in, INSTALL.md
```

## Gates

```sh
python3.13 -m venv .venv && .venv/bin/pip install -q -e ".[dev]"
.venv/bin/pytest -v
.venv/bin/ruff format --check .
.venv/bin/ruff check .
for f in $(git ls-files '*.sh'); do bash -n "$f"; done; shellcheck -S warning $(git ls-files '*.sh')
plutil -lint deploy/dev.autop.runner.plist   # macOS; systemd-analyze --user verify on Linux
docker build -f deploy/Dockerfile -t autop/runner:local .   # when deploy/ changes
```

Repositories may split runner-local and CI-only checks with the base-branch
declaration documented in `docs/gates-declaration.md`; this repository's is
`.github/autop-gates.toml` (control C88).

`pytest`, `ruff format --check`, `ruff check` and `bash -n` are mandatory
everywhere. `shellcheck`, the unit-file verify (`plutil -lint` on macOS,
`systemd-analyze --user verify` on Linux) and `docker build` are
CI-authoritative (`shell` and `deploy` CI jobs): run them locally only when the
tool is installed, and a job that cannot run one records it as "CI-checked" in
the PR body instead of installing tools or stopping.

Tests monkeypatch subprocess and HTTP calls: assert decisions and argv,
never live I/O. The skill installer tests alone use real Git against disposable
local bare repositories to verify clone/pull/pinning; they never reach the
network or invoke provider CLIs.

## Code review focus

- Anything that reads, copies, or forwards a provider credential or
  `CLAUDE_CODE_OAUTH_TOKEN`; the runner's only relationship to them is *not
  touching them*.
- A publishing token written to disk, a prompt, an event, or a log line; a
  token fetched without the current lease epoch.
- A `git`/`gh` mutation outside the credential helper path, or one that can
  run after the lease was lost.
- A ported flow whose prompt, guard, hook, timeout, or outcome semantics drift
  from the core without a `DECISIONS.md` entry.
- Self-reported capabilities that could widen the plane's policy.
- A wire-message change without a protocol range bump mirrored in `atc`.
- Raw transcripts or worktree contents leaving the machine.

## Conventions

Trunk-based on `main` while pre-alpha. Conventional Commits, AI co-author
trailer. Environment variables are `AUTOP_*`. Config file is non-secret by
contract; secrets live only in the service environment.
