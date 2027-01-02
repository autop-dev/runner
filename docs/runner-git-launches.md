# Runner Git launch inventory (spec 095 US4)

Reviewed for PR #2 / instruction 7439846544. Paths below are relative to
`autop_runner/`. FR-010–FR-012 cover runner-owned Git; the spec explicitly
exempts the agent's own Git, including its hooks. An inherited environment
is sufficient only for a child of an already inspected, hardened runner Git
command, never for a new runner entry point.

## Runner-owned entry points

| Launch site | Inspection and hardening |
| --- | --- |
| `executor/gitops.py:sh` | All executor reads, fetches, worktree operations, preservation, commits, publication and reaping pass through `runner_repository_env`. Resolve omitted cwd and successive `-C` paths; refuse other global arguments that could replace binding or command-scope policy. Absolute Git executable paths receive the same check. |
| `forge/solo.py:_git` | Solo commit diffs, live PR heads and branch lookups use the explicit Git directory from the job envelope. `runner_forge_env` applies the existing config allowlist and binds the inspected metadata with `GIT_DIR` and `GIT_COMMON_DIR`. Git runs in bare mode with lazy fetch and object replacement disabled. Record refs are matched under `refs/heads/`, and full PR diffs use the resolved base and head commits. Diffs disable external commands and text conversion. |
| `config.py:_origin_name` | Inspect and bind the exact `-C` checkout; unsafe discovery candidates are skipped. `git_read_env` alone is not inspection and does not launch a process. |
| `executor/prepare.py:_subprocess_run` | Existing-checkout commands inspect and bind cwd. A fresh clone has no repository to inspect and receives `runner_git_env`; it is cloned into a new temporary sibling, then inspected before subsequent Git. |
| `executor/read_repos.py:_run` | Inspect and bind cwd for every read-repository fetch, reference check, worktree addition/removal and sweep. Audit checkout preparation uses the inspected `prepare._subprocess_run` callback. |
| `executor/ci_verdict.py:tracked` | Inspect and bind before the `ls-files` read. |
| `executor/audit_codex.py:AuditTools._execute` | After the audit guard admits Git, resolve its optional `-C` under scratch, inspect and bind that checkout. The shared Claude/Codex guard admits only exact per-subcommand options and validated value forms for `log`, `show` and `ls-files` (R070). Unknown flags, abbreviations and bundles refuse before launch; no admitted option enables submodule traversal, configured programs or repository selection. R069’s deleted-gitlink marker coverage and R070’s sparse-child fetch marker coverage protect this boundary. `self.run` is a runner-owned dynamic tool, not agent Git. The handed-over R067 fix and its regressions are retained. |
| `skills.py:_git` | `-C` commands inspect and bind the skills clone (including the status submodule check). Only the initial clone uses hardening without checkout inspection. |
| `mobile/flutter_sdk.py:ensure` | Fresh official HTTPS clone receives `runner_git_env`. Inspect a reused SDK and the newly cloned SDK before invoking Flutter. Its trusted bootstrap/version subprocess inherits hardening; no arbitrary project command is run here. |
| `credentials/env.py:_exec_path` | Hardened `git --exec-path` probe; no checkout operation or local config is needed. |
| `gitenv.py:_optional_config` | The inspection bootstrap: hardened Git lists an explicit config file, includes disabled, NUL output, cwd in the private config directory. It cannot recursively require inspection of the file it is inspecting. Failures refuse. The private gitconfig is verified before every launch. If a /tmp cleaner deleted it, it is rewritten in a new private directory with the same `safe.directory` root; one that is present but not private is refused as a runner fault, not a repository one. |
| `gitenv.py:_refuse_populated_submodules` | `ls-files --stage` receives the already inspected and bound parent environment, before a status command. |

`gitops.sh` callers include address-review, credential preflight/recovery,
epic, fixes, gate declaration, implementation/reuse/recovery/publication,
issue comment/mention, pre-review, publication/remote proof, reap/inspection,
review/diff/worktree/preflight/completion, setup and suggestion. They do not
start another Git process themselves. `prepare._prepare`, `read_repos` and
`audit` inject callbacks for tests; production defaults end at the entry
points above. These callers are also covered when they contain Git argv or
process API references. `review_checkout.head_checkout` performs the PR-head
and optional PR-base fetches under the clone's repository lock through
`gitops.sh`; the detached review worktree remains runner-owned and read-only.
Shared forge host constants only centralize the existing clone URL, origin
matcher, credential URL and PR-head ref; they do not change process argv,
environment hardening, repository locking or launch ownership.

Spec 106 US7 adds solo clone and review paths. Enrollment uses the startup
profile for discovery. Config inspection allows the exact `autop.repo` key
in solo, and discovery reads the local marker through the same bound Git
environment as the origin read. Preparation validates the plane-named Git
directory, clones with file transport, and writes the marker through the
inspected checkout before exposing a new clone for discovery.
`flowkit.clone_for` reads the origin through `gitops.sh` and verifies that it
resolves to the directory in the job envelope. Review validates the branch
ref and fetches it from that directory through `gitops.sh` under the clone
lock. Setup and authoring use the verified control clone in solo. Project
audit and read-repository checkouts refuse in solo because the envelope
supplies one directory.
If the solo clone is missing, review and built-in pre-review return the
effect-free abandonment before any checkout Git or reviewer runs.

Spec 106 US6 sets the profile from `RuntimeSettings` at runner startup.
`runner_git_env` keeps the cloud HTTPS/SSH allowlist and selects file-only
transport for solo. Repository inspection, binding, and the other hardening
entries apply in both profiles. Enrollment and the worker use the operator's
profile to check registration. The worker stops on a mismatch before claiming
at startup or when it detects a mismatch during refresh.

## Mixed-account shims and agent-owned commands

| Launch site | Scope and reason |
| --- | --- |
| `credentials/env.py:job_env` generated PATH/exec-path `git` shell shims | Runner invocations inherit the inspected/bound environment from the entry points above. Agent invocations deliberately retain their own Git settings. Builtin passthrough and Python wrapper both preserve that distinction. The forge Git directory exported from a solo claim is removed before provider preparation and version probes. |
| `credentials/git_wrapper.py:_runner.git`, `_push_urls`, `_literal_push_urls`, `_resolved`, `_alias.lookup`, `main` | All eight subprocess/exec sites inherit their caller's environment. Runner callers are already inspected/hardened and the child keeps command-scope policy and metadata binding. Agent callers are exempt; hardening these unconditionally would change agent Git. Publication allowance/lease guards remain in place. |
| `executor/external.py:_guard` generated Git guard; `executor/push_scope.py:main` | Installed for Codex/Gemini agent shells only. Git passthrough and URL probes are the agent's own Git, explicitly exempt under spec 095. Runner Git does not use this external-runtime PATH guard. |
| `hooks/publish_guard.sh` | Claude agent Stop hook: rev-parse, status, rev-list, symbolic-ref, alternate-index add/write-tree, commit-tree and update-ref all run as the agent. Preserve its hooks/configuration and snapshot index. |
| `hooks/pre_pr_review_guard.sh` | Agent PreToolUse hook. Embedded Python parses commands; it never starts Git. |
| `tools/tool_output.py:_run_command`, `tools/dependency_guard.py:main/run_install`, generated launchers in `executor/runtime_prep.py` | Tools executed by the agent's shell inherit the agent account. Arbitrary argv (including Git under the output wrapper) belongs to that agent. No runner executor uses these to launch its own Git. |
| `executor/setup.py:_verify_one` | Agent-authored verification shell commands now run with `Isolation.child_kwargs` through `popen_registered_session`; any Git they start is agent-owned. Session registration precedes execution and cleanup signals as the agent and forgets the session. In explicitly shared/direct-host mode these remain agent commands, as do the agent CLI's shell tools. |
| `executor/runtime.py`, `runtime_prep.py:popen_registered_session`, `external.py`, `retro_codex.py`, `agentprobe.py` | Provider processes and their own children are agent execution. Claude effort, the Codex `max` clamp and native `codex review --base` mode only alter provider argv/environment; they add no runner Git launch. The native review runs without prompt transport, keeps the read-only sandbox and command guards, and captures plain stdout inside the existing supervised process boundary. Codex's audit tool callbacks execute separately in the runner host and therefore use the hardened audit entry point above. |
| `executor/pre_review.py:_provider_cli_version`, `executor/pre_review_builtin.py:run_builtin`, `run_codex_builtin` | The bounded `<configured provider> --version` probe and Claude/Codex built-in review turns are agent execution through the existing runtime boundary. They inherit the job environment, use agent isolation, and never read or re-project provider credentials. Built-in turns run only in the detached checkout prepared by `review_checkout`; Claude adds the review guard and Codex uses the read-only sandbox plus guarded PATH. Runner Git still delegates to inspected `gitops`/`read_repos` entry points. Refused jobs attach engine metadata without launching a provider. |

Spec 106 US10 gives the four Solo job kinds a broker-held Git directory and
branch allowance. The Git shim checks every resolved push destination
before the dry run, restricts the transport to file, and checks the broker
again before execution. Draft creation and comments go through the
runner-only lease-bound forge channel.

Spec 107 US9 gives a Solo job with a recorded GitHub repository a `gh` shim
bound to the job's broker. The shim checks its read allowlist and repository
selectors before invoking the real binary with the operator's local login.
Codex and Gemini delegate to this job shim and Claude permits it through
its tool rules. Jobs without a recorded repository retain the refusing
shim and Claude's explicit denial.

Spec 106 US11 reads the implement task through that channel and publishes a
draft after proving the agent-pushed head. Its ancestry and status checks use
`gitops.sh` in the inspected implement worktree. The status check for draft
publication omits Git-ignored entries. Solo skips receiver pushes,
including during resume and timeout recovery. The Stop hook gives Solo
completion instructions with the same agent-owned Git commands.

Spec 106 US12 reads conversations through the existing Solo forge adapter
and uses the inspected `ci_verdict.tracked` Git read for the reply scratch
path. The runner checks the live head through `forge/solo.py:_git` before a
reply and posts through the existing lease-bound comment operation. Custom
and built-in reviewer prompt changes keep the existing provider launches and
read-only review guards.

## Other subprocess and shell surfaces

The pre-review's handling of resolved prior findings (atc#71) only reads and
rewrites verdict text: a re-review's `FIXED` or `DECLINE ACCEPTED` report of a
prior finding no longer starts a repair run. It adds no process launch, Git
operation, environment change or provider boundary.

Issue #22's final-review blast-radius instructions and result record handling
only compose and inspect review text. They add no process launch, Git operation,
environment change or provider boundary; existing review execution continues to
delegate to the runtime and inspected Git entry points above (R073).

PR #18's rollout repair strips the legacy cheap tier only at pre-review's
executor boundary. Its staged-spec sharing uses filesystem ownership/mode
operations only, granting the isolated agent group read/traverse access to
the runner-owned temporary tree without write access (R072). Neither change
adds a process launch or alters runner Git inspection or provider isolation.

PR #17's US4 S1 repair uses Codex native review's supported `-c` overrides
for the model, read-only sandbox and disabled approvals; exec-only flags are
removed. Sandbox/approval and login-shell/snapshot restrictions follow route
overrides. The existing guarded PATH, isolation, supervised provider process
and runner Git entry points are unchanged (R071).

PR #16's FR-009 review repair validates the prepared verdict before parsing
or repair and reconciles the verdict after excluding findings. These changes
only inspect review text; provider argv, inherited environments, isolation,
review guards and runner Git entry points are unchanged.

`setup/isolation_migrate.py:_OWNERSHIP_SCRIPT` is a one-off **root** migration
in a disposable container before runner jobs start. It writes
`core.sharedRepository` on host clones. It is outside FR-010's runner-account
scope, not an agent-Git exemption. The container receives no runner/provider credential environment and no
runner credential mount. Agent home mounts are present for ownership updates;
this is not a runner job publication path.
Its entire script and caller remain in the inventory so this exception cannot
silently expand. Root migration policy is unchanged by this repair.

`setup/mobile.py:plan` contains a display-only Git clone argv. Execution skips
that planned entry and delegates the clone to `flutter_sdk.ensure` above.
`setup/preflight.py` only locates Git with `shutil.which`; it does not launch
Git. `executor/toolchain.py` runs the trusted mise binary with isolated mise
configuration; mobile probes/devices run trusted SDK/device commands. These
are not runner Git launchers on writable job checkouts.

Other inventoried process wrappers invoke Docker, service managers, package
installers, provider login/status, `ps`, `id`, signals, or `gh` API/issue
operations. Setup container probe scripts only test filesystem access.
`forge/calls.py` owns the executor's cloud `gh` argument lists and delegates
their launch to the existing `gitops.sh` process boundary. Its decorators
route Solo operations to the local entry point above or return a named
failure before any process starts. Publication and remote proof continue to
classify the subprocess-shaped results at their existing call sites.
Service/Compose templates start the runner or agent; they contain no Git
launch. `testdb.py` runs fixed `docker inspect/run/start/exec` argv for the
direct-host test PostgreSQL (control C99), and the compose template can add
that database as a service; neither launches Git. The JSON inventory records a reason for each module/template,
including conservative matches that do not launch processes today.
`autop runner status` (`cli.py:cmd_status`) asks `setup/service.py:_supervisor`
whether the direct-host runner process is alive, with the same fixed
`launchctl print` / `systemctl --user is-active` argv `stopped` already used;
the start command it prints is display-only. Neither launches Git.
PR #23's unusable-PID repair catches decoding and integer-overflow failures
before status or the upgrade guard can consult the supervisor. It changes no
process argv, environment, or Git launch boundary.
The issue CLI's assignee flags only change the validated arguments passed to
the person's existing `gh issue create` process in `issues.py`; `cli.py` still
only parses and dispatches that command, and neither module launches Git.
Explicit `@me` is preserved for `gh` to resolve; login validation still runs
before dispatch and removes at most one leading `@`.
PR #38's per-result resolved-recap classification only transforms reviewer
text already held in memory, including the skipped-file filter's unparsed
severity guard; it adds no process or Git launch boundary.

## Enforced review boundary

`tests/test_git_launch_inventory.py` discovers process-capable Python modules
by process-module imports (including aliases), process API references,
injectable `run`/exec callbacks, existing command-wrapper names (including
aliased imports), Git argv literals and generated shebangs.
It also inventories every shell script, template and shebang file under
`autop_runner`. The checked-in JSON pins the complete AST of each Python
module and the bytes of scripts/templates, with a classification reason.
Changes to command construction, imports, default callbacks, environment
preparation, or existing non-Git wrappers therefore require review, even when
the launch uses variable argv. There is no blanket file/path exemption and
no automatic snapshot-update command in the test.

To update an entry, review the changed module and its callers, route new
runner Git through inspection/hardening or document the spec exemption here,
add behavior coverage, then update its digest and reason. New launch-site
mutations (direct subprocess, aliases, exec, injected wrappers, async shell,
embedded scripts and new shell files) and removal of inspection are tested.
This is deliberately conservative and will require review for some non-Git
changes. It is a source-change tripwire, not a proof against deliberately
obfuscated Python, dynamically imported native code or arbitrary agent code.
The behavior/marker suites remain the evidence that the approved paths work.
