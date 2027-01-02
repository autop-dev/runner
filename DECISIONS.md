# Runner decisions

Repo-local decisions and spec deviations. The design record lives in
`control` (`specs/`); an entry here is proposed upstream in its PR.

### 2026-12-03 — R056: container isolation support is decided by an agent-account mount probe (#268)

Container setup supports Docker Engine and Docker Desktop when a disposable
bind mount is readable and writable by the separate agent uid/gid. Colima is
supported under the same observable rule; its virtiofs mode is refused when it
maps the bind to unusable `0:0`, rather than silently falling back to the
shared-account boundary or draining an installed runner first. The probe uses
the already pinned runner image, no credentials or provider environment, and
runs before legacy migration and every other runner drain. Direct-host mode is
the explicit shared-account fallback and now takes precedence over stale
container state in both status and agent-auth commands. The clones ownership
walk remains necessary for the separate account, but a vanished entry is not
an ownership failure; permission errors on entries that still exist remain
fatal.

### 2026-12-03 — R055: a registered agent's descendants retain broker access across sessions (#266)

The job's required `gh issue view 266 --repo autop-dev/runner --comments`
could not be completed: the broker returned `no publishing token: no answer
from the runner`, and the linked GitHub connector returned 404 for the private
repository. Local process evidence identifies the failure: Codex is the
registered session leader, but every shell tool starts a descendant in a new
session, which `TokenBroker._handle` rejects before the shim can read the issue
or publish the branch. With no staged `Spec:` artifacts, implementation follows
the narrow observed requirement: a peer remains authorized when its live PPID
chain reaches a currently registered agent root. Runner descendants are not
admitted by ancestry because the runner also parents other tenants' jobs; the
existing runner-session allowance remains unchanged. Unidentifiable or
unreadable ancestry fails closed, and unregistering the agent removes the
root. This is a local credential-boundary repair with no protocol change.

### 2026-11-22 — R048: a reviewer never hunts for the spec (control C90)

shop-web#344's final review failed twice on runner `macmini-1` (0.2.35,
direct host). The reviewer had the SPEC anchor in its prompt but went looking
for the full spec: `gh api` on the control repo (the job token cannot read
it), then `find ~ -maxdepth 4|6 … 2>/dev/null | head` across the Mac's home
directory. The crawl printed nothing; Claude's per-command limit was the whole
job budget, so only the 300 s shell-phase watchdog stopped it, killing the
reviewer (`phase_stall`, rc=-9) and failing the review.

Three changes, all on read-only reviewer runs (`review_only`):

- **Protocol 32:** a `pr_review` packet may carry the closing issue's pinned
  `spec` (implement's shape). It is staged read-only under a per-job
  `autop-review-spec-*/.autop/spec/` beside the checkout, never inside it, and
  the prompt names that path. Staging is best-effort like the plane's anchor:
  a missing or invalid spec logs one activity line and reviews from the
  excerpt. Every reviewer prompt now says the control repo is unreadable and a
  machine search is not a way to find the spec; a gap is a finding.
- **Per-command limit:** `BASH_DEFAULT_TIMEOUT_MS`/`BASH_MAX_TIMEOUT_MS` are
  the stall window minus 60 s (240 s by default) instead of the job budget, so
  Claude stops a silent command and the reviewer continues. Rejected: keeping
  the job budget and relying on the watchdog — its kill ends the whole review.
  A reviewer's suite longer than four minutes is cut; reviews verify, they do
  not own long gates. Implement and repair runs keep the job budget (C20, R042).
- **`tools/review_bash_guard.py`:** a PreToolUse hook refuses filesystem
  crawls rooted at `/`, the home directory or an ancestor, any `locate` or
  `mdfind`, and `gh` reads naming another repository. It fails open on
  unparsable input, as `verification_guard` does. Rejected: a fail-closed
  allowlist like the audit's, which would stop reviewers running the tests
  they verify with.

Codex reviews get the prompt and the staged files but neither Claude hook nor
Claude's per-command limit; the stall watchdog remains their bound.

### 2026-11-21 — R045: review checkout uses the audit-shaped local helper

Control spec 083 allows the runner story to reuse spec 079's `read_repos`
checkout helper if it is present, or to copy the established audit checkout
shape otherwise. This branch does not contain `read_repos`, so
`executor/review_checkout.py` owns the job-repository fetch, detached
worktree, live-job busy mark, orphan sweep and best-effort cleanup. It uses the
same repository lock and job credential environment as the audit flow; a
later spec 079 merge can adopt this helper's call shape without changing the
review contract.

### 2026-10-07 — R001: only a non-default approval gate lowers a chunk's `APPROVE` (spec 018 US2)

`contracts/protocol.md` (control@6ed3012) says an `APPROVE` chunk becomes
`REQUEST_CHANGES` when `rubric.has_gated(body, gate)`, for every gate. Read
literally, the default `blocking` gate would then lower an approving chunk that
carries a `[BLOCKING]` line — for example a round-2 scoped re-review reporting
`- [BLOCKING] a.py:1 — FIXED` — which today approves. That breaks FR-012
(identical verdicts without the key) and would loop review rounds on a
reported-fixed blocker. The plane made the same call in atc G004. The runner
therefore applies the per-chunk downgrade only when the gate is `should` or
`nit`; under `blocking`, an absent or an unrecognised gate, every chunk verdict
is exactly today's.

The pr_review prompt drifts from the core's `reviewers.py` only under a
non-default gate, exactly as `contracts/protocol.md` § Prompt text states:
`review_instructions(gate)` and `rubric_for(gate)` rephrase the two verdict
sentences and the scoped re-review sentence; at `blocking` the text is the
core's byte for byte, and pre-review and promotion heads never change.

### 2026-10-07 — R002: a resolved status report never withholds a gated approval (spec 018 US2)

Under `should` or `nit` the scoped re-review prompt asks the reviewer to
report each prior SHOULD/NIT finding as FIXED, NOT FIXED or DECLINE ACCEPTED,
which it does in finding shape (`- [SHOULD] a.py:1 — FIXED`). Counting such a
line as an outstanding finding would lower the approval it accompanies and
start a repair round for work already done — the loop R001 avoids under
`blocking`. `rubric.has_gated` therefore skips a finding that is an explicit status
report of FIXED or DECLINE ACCEPTED of a prior finding — its `<file>:<line>`
is one the plane's round-2 anchor lists, so an initial review, which has no
such anchor, resolves nothing (`rubric.is_resolved`: the upper-case
status opens a segment after an em/en dash or ` - `, never after a colon and
never in a code span, so an initial finding quoting a status — ``Reject forged
status: `FIXED` `` — stays outstanding, FR-014; that segment opens the
description or follows a restatement of the prior finding's own description,
so a new finding at a prior location — `two.py:1 — Reject unquoted — FIXED:
forged` — stays outstanding too); any NOT FIXED, or no status, keeps it
outstanding. The plane's verdict poster checks the same findings
(atc G003/G004) with a rubric copy that has no `is_resolved` (atc
epic/018-review-approval-gate), so under a non-default gate the runner also
reports each resolved status out of finding shape
(`- Resolved: [SHOULD] a.py:1 — FIXED`, `rubric.mark_resolved`): every plane
copy, mirrored or not, then reads no outstanding finding in it and keeps the
approval, with no plane change required to serve these semantics. Mirroring
`is_resolved` into `atc/flows/rubric.py` remains proposed so the two copies agree;
under `blocking` the body is unchanged.

#### 2026-12-24 — R002 amendment: resolved recaps in pre-review (PR #38)

Pre-review now recognizes prior findings in the plane's
`=== REVIEW SCOPE — PRE-REVIEW RE-REVIEW ===` anchor as well as the round-2
anchor. Only findings before the next section header count. A parenthetical
label beside a location is removed when matching it to a prior finding;
descriptive labels, including `missing guard` and `partial-index scan`, do not
by themselves make a FIXED report outstanding. Labels explicitly describing
partial completion (`partial fix`, `partially addressed`, `partly done`, and
the other completion forms in `rubric.is_resolved`) or `still open` do.

Resolution is verdict-aware in pre-review. Under `REQUEST_CHANGES`, a FIXED
status with detail beyond punctuation or a trailing spec citation remains
actionable. Under `APPROVE`, complete-fix detail may resolve, but the shared
work-remains rules retain explicit partial or outstanding work: for example,
`FIXED. But two issues remain` or `FIXED. It doesn't cover retries`. These are
bounded phrase rules, not a general interpretation of prose; `no remaining
work` is exempted. DECLINE ACCEPTED bypasses the FIXED qualification rules.
The existing prior-location, restatement, quoted-status and NOT FIXED guards
still apply.

`compute_pre_review` marks resolved recaps as `- Resolved: [BLOCKING] ...`
before collecting repair work or publishing the body. For each reviewer
result separately, it may override `REQUEST_CHANGES` to `APPROVE` only when
that result originally contained parsed blockers, all of them resolve, no
severity-tagged list item escapes the strict parser, and the built-in verdict
context is not truncated. Normalizing before aggregation keeps one chunk's
resolved recap from overriding another chunk's `REQUEST_CHANGES`. Truncated
context always retains `REQUEST_CHANGES`. Built-in skipped-file filtering
also preserves the original verdict whenever the kept text has an unparsed
severity line, so it cannot preempt that guard by approving early.

The grammar is shared with final review: `has_gated` and `mark_resolved` use
the default `APPROVE` interpretation, including the work-remains and label
rules, for the existing `should` and `nit` gates. Qualified FIXED reports can
therefore still withhold a gated approval, while complete recaps are marked
resolved. Final review's default `blocking` gate keeps R001's existing verdict
and body behavior. This is an intentional local change to the ported flow's
outcome semantics; no prompt or wire-protocol change is required. No pinned
story was supplied for this repair; the PR's stated recap behavior and the
review findings define its scope.

### 2026-10-08 — R003: the approval gate is protocol 14, not 13 (spec 018 US2-S5)

Spec 018 and atc epic/018-review-approval-gate name protocol 13 for
`approval_gate` on pr_review. Main took 13 first for C39 (atc#54, runner
868ef7f): pre_review and the PR repair jobs stage the closing issue's pinned
spec, and that plane and runner are already deployed. A runner built from main
negotiates 13 but ignores the gate, so a gated pr_review offered at
`min_protocol: 13` would reach it and approve past a gated finding. The runner
therefore keeps `REPAIR_SPEC = 13`, adds `APPROVAL_GATE = 14` and raises
`PROTOCOL_MAX` to 14, the same move spec 005 made when 11 was taken by spec
012. The plane's epic/018 integration made the same move (atc e25ec8b, G005:
`PROTOCOL_MAX = 14`, `REPAIR_SPEC = 13`, `APPROVAL_GATE = 14`), so the peers
agree. The runner reads the gate from the packet at any negotiated version, so
it serves a gated job correctly whichever side deploys first.

### 2026-10-08 — R004: the hidden prompt flushes typed-ahead input (spec 022 US1-S1)

Spec 022 plan §US1.1 clears `termios.ECHO` with `TCSADRAIN`. The `getpass` it
replaces uses `TCSAFLUSH`, which discards anything typed before the prompt
appeared; with `TCSADRAIN` an Enter pressed while an earlier step looked slow
would be read as an empty token and abort setup. `Prompter.secret` therefore
turns echo off with `TCSAFLUSH` (core `getpass` semantics) and restores the
saved attributes with `TCSADRAIN`, as specified. The URL reuse of S1.9 checks
the credential of the `--execution` mode first (container first by default, as
specified), so `--execution direct-host` prefers its own credential's plane. The
question is printed after echo is off, as `getpass` does.

### 2026-10-08 — R005: the legacy path follows `--root`, the identity is read before any write (spec 022 US2)

Plan §US2.3 names `LEGACY_STATE / "runner.json"` as the migration trigger. The
wizard derives the legacy directory as `Answers.root / "container"`, which is
`LEGACY_STATE` for every real run (`root` defaults to `ROOT`); reading the
module constant would let a test that supplies `root=<tmp>` drain and move the
developer's own `~/.autop/container`. `cli._enrolled_url` uses `LEGACY_STATE`
itself, after the new container path. The identity is resolved in step 3 of
`_steps` (before the clones directory and every write, so S2.5's `--yes`
abort leaves nothing behind) and written by `_write` on every run, before the
compose render. In container mode `_write` now makes `<home>/runner` 0700
instead of `~/.autop`, so a container install no longer creates `~/.autop` at
all; direct host still makes its root private. The parser keeps a quoted
value up to its closing quote (`"A # B"` stays intact) and drops a `#`/`;`
inline comment after an unquoted one; subsections such as `[user "x"]` are
not `[user]`. The container summary also prints the rendered identity path.
Self-review added two things the plan does not name: `identity_text` quotes
and escapes a value git would cut or unescape (`#`, `;`, `"`, `\`, edge
spaces); and an existing `<state>/gitconfig` is rewritten in place, because a
single-file bind mount keeps the old inode after `os.replace` and the running
container would never see a changed identity. The previously rendered file is
not an identity source: FR-015 requires `--yes` to abort when the host files
lack a key, so an answer typed interactively is asked again on a later run.
With those and the move-failure `Abort` the story counts about 160 production
lines against the plan's 146 upper bound.

### 2026-10-08 — R006: the probe's identity, phantom line and refused socket (spec 022 US3)

Plan §US3.4 writes `<state>/gitconfig` before the probe, and FR-021 says no
configuration file exists until the probe passes. Both hold: the identity is
rendered for the probe and removed again when the probe fails, provided this
run created it. An installed runner whose compose file exists keeps its mounted
identity until the drain, so a running job never sees it change in place. The
probe checks the file that is already there and re-renders it after the drain.
The Colima `colima ssh -- sudo rm -rf <path>` line (FR-024) is printed only
for a directory whose marker was not seen, and it is gated on
`colima ssh -- ls -la <path>` showing a root-owned directory without the
operator's files. A shared mount whose cache lagged behind the marker would
otherwise send `rm -rf` through to the host's real state. A gitconfig the
container cannot read reports `UNREADABLE state`, not an empty
`IDENTITY-SIZE`. The `docker` group remedy (FR-019) is given on Linux only,
since macOS has no `usermod`. Every remedy names a clones directory outside
the root. The Docker Desktop text says "`--home` under a shared directory
(/Users on macOS)" because Docker Desktop also runs on Linux. With the typed
probe failures, the host-side ownership check and the live-identity deferral,
the story counts about 590 production lines against the plan's 263 upper
bound.
A second review pass made five more changes. The identity is rendered after the
image pull, and it is removed in a `finally` whenever the probe did not pass,
so a failed pull also leaves no gitconfig behind. Docker's trailing
`See 'docker run --help'.` line no longer hides the `Mounts denied` cause. A
Podman socket in the endpoint identifies Podman, because its compat API
reports a distro platform name. `wait_registered` stops on an in-container
`config file not found` line, so FR-026's explanation also reaches the start
path. A gitconfig path that cannot be written aborts with a remedy instead of
a traceback.

### 2026-10-08 — R007: Colima alignment with consent (spec 022 US4)

The Colima remedy now reads the profile's `colima.yaml` beside the socket the
engine answers on (`<home>/.colima/<profile>/colima.yaml`; `~` in it is that
home). It lists the mounts and proposes (a) `--home <first writable
mount>/autop` and (b) the exact `colima stop -p <p>` / `colima start -p <p>`
lines with every existing mount plus the root (and an outside clones
directory). The stop/start lines always carry `-p <profile>`, so the US3 text
`colima start --mount <home>:w` changed to that form. An empty or absent
`mounts:` list is Colima's implicit `~` and `/tmp/colima` (`/tmp/colima-<p>`
for a named profile): a restart with additions repeats both as `--mount ...:w`
(a `--mount` list replaces the profile's), which preserves existing mounts
rather than proposing `~`; a restart without additions passes no `--mount`. A read-only mount covering the root does not
count as covering it. A root at or above `~` is never proposed. A path with a
space is refused naming Lima; at a terminal, when the root itself has the
space, the wizard asks for a root without spaces (again until it has none;
empty stops with exit 3) and re-enters the root steps under it.

T033 says "remember the choice for a consented restart", but the plan is only
known after the token, and the only other restart (the probe-failure choice)
runs before it. Accepting the resize therefore performs that consented restart
there and then, with the same second confirmation when containers are running
and every existing mount kept (plus the root if the parse missed its cover).
Under `--yes` it is a note only. That restart is followed by a fresh probe;
one that fails exits 3 before any write or enrollment, the identity put back.
The resource comparison reads the profile's own `colima list --json` entry
(`docker info` when the list lacks it). A stopped Colima is offered a start
only when `colima list --json` shows the profile (from `DOCKER_HOST`, else a
`colima-<p>` context, else `default` for the `default`, `colima` or no
context) and it is not `Running`. "Colima from
Homebrew" means `colima` and `brew` resolve in the same directory. With the
proposal text, the choice flow, the resize, the stopped-profile start and the
autostart, the story counts about 640 production lines (added + deleted,
docstrings included) against the plan's 265 upper bound. A review pass made the
restart conditional on an exactly parsed `colima.yaml`: a missing file, a
flow-style `mounts:` list or a `mountPoint` cannot be repeated exactly, so the
remedy prints no `--mount` line (which would replace entries it could not
rebuild) but `colima stop` then `colima start --edit` with the additions to
add under `mounts:`, and no restart is offered. An accepted resize never shrinks
the larger dimension. `DOCKER_HOST` beats the context when choosing the
stopped profile, and another engine's context is not Colima's to start.
`brew services start colima` is offered only for the default profile, the
only one it starts.

### 2026-10-09 — R008: engine install or start (spec 022 US5)

`engine_install` keeps the facts and argvs; `wizard._engine_missing` decides,
called only when preflight's `docker` check failed with the no-engine detail
(`preflight.no_engine`): a socket that refuses the user is installed and
running, and keeps its group remedy. Signatures differ slightly from T038:
`situation(*, which, run)` has no `system` (the answer does not depend on
it) and `macos_plan(*, home, cpu, memory, macos_major)` has no `prefix` (the
argvs are `brew …` and `colima …`; only the Python plugin link consumes the
prefix, read from `brew --prefix` after consent). `colima.start_argv` gains a
`mount_type` keyword instead of a `vm` tuple, so US4's callers are unchanged.
The plan's `--cpu`/`--memory` are `colima.recommend` for one job, because the
plane's job count is known only after the token; `_colima_resources` offers
the resize later, as for an existing profile (no `sysctl` answer → Colima's
defaults). Docker Desktop installed wins over Homebrew (start, not install).
Under `--yes`, `--install-engine` also allows starting Docker Desktop
("install or start"). A declined consent prints the unmet message and, for
Colima, the manual commands. The login autostart is US4's offer in the
summary, not a second one here. An existing Colima `default` profile is
not created again: it is restarted with every mount its `colima.yaml`
already has plus the root as a writable mount (`--mount` replaces the list,
so each one is repeated), never smaller than it is, on the VM type it was
created with; a running VM is stopped first, because Colima ignores
`colima start` flags on a running VM. A profile whose `colima.yaml` is
missing or not read exactly (a flow-style `mounts:` list or a `mountPoint`)
cannot be restarted without dropping a mount: setup installs nothing,
exits 3 and prints the commands to finish by hand (stop, `colima start
--edit`, the root to add). At a terminal — where US4's offer already asked —
the unmet message stands. A set `DOCKER_HOST` exits 3 without installing on
either platform (the CLI would not talk to a local engine), and a root with
a space exits 3 naming Lima before anything is installed; under `--yes`
without `--install-engine` both exits also say the flag does not apply
there (FR-042). On Linux with the `docker` CLI present (a stopped daemon)
only the group, enable and re-login lines are printed. The Compose plugin
link is its own progress step: a missing, dangling or older link is
replaced, an older plugin file is moved aside to
`~/.docker/docker-compose.old` (earlier backups kept), and a plugin at or
above preflight's minimum is left alone.

### 2026-10-09 — R009: agent logins are pasted, shape-checked and proven by one call

Runner 0.1.2's setup captured `claude setup-token`'s stdout and wrote its last
line as `CLAUDE_CODE_OAUTH_TOKEN`. The command is an interactive screen, so the
line was 33 bytes of terminal control codes; every Claude job then ended in
`API Error: 400 status code (no body)` after 0 tokens (atc#82, atc#83), and
setup had reported success.

Now no token is read from a child's output: `claude setup-token` and
`codex login --device-auth` run on the operator's terminal, and the token is
pasted at a hidden prompt and refused unless it has the variable's shape
(`agentenv.problem`: prefix, length, no quotes, spaces or control codes).
`autop agent auth [claude|codex|gemini]` signs one provider in on an installed
container runner; `autop agent status` lists login *names* and checks each
offered runtime. Every login, new or found by `autop runner setup`, must pass
one tiny call through the installed container (`docker compose run --rm -T
--entrypoint <cli> runner …`: `claude -p --model haiku --max-turns 1`,
`codex exec --ephemeral --sandbox read-only`, `gemini -p`) before a runner
starts with it; setup offers the sign-in at a terminal and stops under
`--yes`. A login that fails its check is put back as it was. A changed env file
restarts the runner with `up -d --force-recreate` (a drain: the grace period
lets the current job finish), on consent.

Codex keeps its login in its own home: the rendered compose file binds
`<state>/codex-home` (0700) writable at `/home/autop/.codex`, because a ChatGPT
login refreshes by rewriting `auth.json`; the API-key path is `codex login
--with-api-key` with the key on stdin. Claude Code prefers `ANTHROPIC_API_KEY`
over `CLAUDE_CODE_OAUTH_TOKEN`, so choosing one Claude method removes the other.

D34 is kept for the runner process. The setup commands that write the env file
now carry its other lines through when replacing one variable, and hold the
previous text in memory only to restore it after a failed check; nothing is
logged, printed or put in argv, and a check's failure line is redacted.
Rejected: stripping ANSI codes from the captured output (still depends on a
screen's layout); trusting an existing file by its variable names (what let
0.1.2's bad token through); env-file `OPENAI_API_KEY` for Codex (`codex login
--with-api-key` puts both Codex methods in one place, Codex's own home).

### 2026-10-09 — R010: the image pins its agent CLIs exactly

`deploy/Dockerfile` installed `@anthropic-ai/claude-code`, `@openai/codex` and
`@google/gemini-cli` at `latest`, so every image build could change the CLI
every customer job runs, with no commit to point at. 0.1.2's rebuild moved
Claude Code to 2.1.295 at the same time as its setup wrote a broken login
(R009), and the version could not be ruled out until both were tested apart.
The build args now default to the exact versions in the published 0.1.2
image (Claude Code 2.1.295, Codex 0.162.0, Gemini CLI 0.63.0), so the next
build changes nothing; `tests/test_dockerfile.py` refuses a non-exact default.
A bump is its own commit, after a job of that runtime passes on the new
version. Rejected: semver ranges (`^2.1`: still moves on a rebuild); a lock
file for the global install (npm has none for `-g`, and three exact versions
say the same).

### 2026-10-09 — R011: a release is cut from the Actions tab

*Superseded in part by control C80 (2026-10-22): main no longer runs CI;
see the note under R012.*

Releasing meant hand-editing `autop_runner/__init__.py` and pushing
"chore: release x.y.z" to `main` (C40). The operator asked for a button.
`.github/workflows/cut-release.yml` ("Cut a release", `workflow_dispatch` on
`main`, one run at a time) raises the version with `scripts/bump_version.py`
(patch, minor or major; a non-x.y.z version is refused), commits it to `main`
as `github-actions[bot]`, and dispatches CI for `main`. A push made with
`GITHUB_TOKEN` starts no workflow, so without that dispatch the commit would
never be tested or released; `release.yml`'s `prepare` therefore admits a
successful CI run on `main` whose event is `workflow_dispatch` as well as
`push`. Everything else in C40 is unchanged: the button publishes nothing
itself, `release.yml` still publishes only what CI passed on `main`, and a
hand-pushed bump keeps working.
Rejected: publishing on a GitHub release created in the UI (moves the version
authority from the code to a tag, which C40 rejected as today's broken
state); a PAT or App token so the push triggers CI (a stored credential for
a convenience); running the test suite inside the button (a second CI to keep
in step with `ci.yml`).

### 2026-10-09 — R012: the release button dispatches the release itself (amends R011)

R011 assumed that a CI run dispatched by the button would set off
`release.yml` through `workflow_run` when it passed. It does not: GitHub
starts no workflow for any event `GITHUB_TOKEN` causes, including the
completion of a run it dispatched; `workflow_dispatch` is the only exception.
The first real cut (0.1.4, commit `edab92c`) committed and passed CI, and no
release ran. A manual Release dispatch then failed closed, because its CI
lookup required `event=push`.

`cut-release.yml` now finds its CI run by commit, waits for it
(`gh run watch --exit-status`), and dispatches `release.yml` on `main`. The
dispatch path's CI lookup admits a successful run on `main` whose event is
`push` or `workflow_dispatch`, and still fails closed otherwise. R011's
`workflow_run` admission of dispatched CI stays: a CI run a person dispatches
does set off `workflow_run`.
Rejected: a stored PAT or App token so the push itself triggers CI (R011).

*Superseded by control C80 (2026-10-22).* CI now runs on pull requests (and
dispatch) only, so nothing waits for CI on `main`: `release.yml` triggers on
a push to `main` that touches the version or release files, its CI lookup is
gone, and `cut-release.yml` commits the bump and dispatches `release.yml`
directly. The tag-exists idempotency, the release turnstile and the
image → wheel → tag → verify order are unchanged.

### 2026-10-10 — R013: login screens read the terminal by device name, never `/dev/tty`

`autop runner setup` on a Mac with a host `claude` died at "Run `claude
setup-token` now?" with `EINVAL: invalid argument, kqueue` from Bun (0.1.5).
The prompter is bound to `/dev/tty` (D67, so piped installs keep a terminal),
and `_setup_token` handed that same file to the child as its stdin. On macOS
kqueue cannot watch the `/dev/tty` cloning device, and Claude Code registers
its stdin with kqueue at startup. Verified in a pseudo-terminal: stdin on
`/dev/tty` fails, stdin on the device itself (`os.ttyname`) or inherited
works. Docker's CLI tolerates it, which is why the in-container screens
never showed it.

`Prompter.open` now records the terminal's device name from the first
standard descriptor that is one, and `Prompter.screen()` opens that device
for the child's lifetime; both login screens (`claude setup-token`,
`codex login --device-auth`) use it. The `/dev/tty` reader stays for the
wizard's own questions and the hidden paste.
Rejected: inheriting stdin (`stdin=None`), which breaks piped installs whose
stdin is the script; capturing the token from the child's output (0.1.2's
mistake, R009).

### 2026-10-10 — R014: the worker proves each provider login and advertises what passes (spec 029 US2)

Control spec 029 (`autop-dev/control@50670ec`, US2; atc owns the matching
plane change, US1). Before its first registration, every healthy interval
(`AUTOP_AGENT_PROBE_INTERVAL_SECONDS`, 3600) and every failed interval
(`AUTOP_AGENT_PROBE_FAILED_INTERVAL_SECONDS`, 300; both capped at 24 h, and a
value below 60 s falls back to the default, as tasks.md T012 specifies)
the worker runs each configured runtime's `autop agent status` probe
(`agentauth.PROBES`, 180 s) with the configured binary, its own environment
scrubbed as `credentials.env.job_env` scrubs a job's (no runner or GitHub
credential, no git override) and a throwaway cwd (`executor/agentprobe.py`). The answer is classified by
`executor/provider_auth.classify_probe` into `ok`, `failed` (Claude error
result, a login-shaped line, missing binary, timeout) or `inconclusive` (any
other non-zero exit) and reduced to one `SECRETISH`-redacted line of ≤ 300
characters inside the probe. `runtimes_ready` keeps only runtimes whose last
conclusive probe passed (never probed counts as passed); `runtime_auth` carries
every state; the worker registers again only when a conclusive state changes.
An inconclusive answer never re-registers. Protocol 18, the value the spec
names in both repositories; a plane below 18 drops the unknown field.

Recorded drift: `agentauth.check` now cuts its failure line with
`redacted_line`, the same function the probe uses. For every single-line cause
(the last meaningful stderr/stdout line, `exit N`) the result is identical; a
multi-line Claude error result is now reported as its first login-shaped (else
first non-empty) line instead of the whole text with newlines.

### 2026-10-10 — R015: a job refused for want of a login is a `provider_auth_fault` (spec 029 US3)

Control spec 029 (`autop-dev/control@50670ec`, US3; atc settles the fault in
US4). After each attempt `run_flow_agent` computes the exhaustion reason, then
`provider_auth.reclassify` turns a failed run whose runtime-owned evidence
(`runtime_error_excerpt`: terminal reason, error events, stderr — never the
agent's `result`) matches `AUTH_PATTERNS` into `provider_auth_fault`, with
`provider` and one redacted line as `terminal_reason`. An exhaustion match,
`ok`, and the self-describing endings in `NEVER_RECLASSIFIED` are left alone.
A fault returns at once: no `provider_exhausted` report, no fallback. Pre-review
fails open with `result: provider_auth_fault`; every terminal detail carries
`runner_name`; after the terminal report the worker re-probes the faulted
runtime and re-registers when its state changed, before its next claim.

Recorded choices beyond the task text:

- A fault from a cheap tier is not escalated to the full tier either (the
  spec's "no fallback"; the full tier is the same login more often than not).
- `review_runtime.reported_run` drops the run's `result` for a
  `provider_auth_fault`, as it already did for `error_during_execution`: the
  reclassified run would otherwise send an echoed prompt the core withheld.
- A fault is no longer `error_during_execution`, so the 10 s startup retry
  (`retry_startup`) does not spend its one retry on a refused login; the rule
  itself is unchanged.
- `runner_name` is the `name` of the last registration body; the worker keeps
  it instead of re-evaluating the report, which would clear the prober's
  `changed` flag and swallow an owed re-registration.
- Deviation from T022's evidence list: for a Claude run, when the excerpt
  carries no login line, `reclassify` also reads Claude Code's own `is_error`
  terminal result event from the stream tail (`claude_error_result`, the
  probe's parser). Claude reports `API Error: 400 status code (no body)` and
  `Invalid API key` there, not as a terminal reason, error event or stderr, so
  without it acceptance scenario 1's Claude case never fires. That event is
  the CLI's, not agent prose: plain stdout text never counts.
- A re-probe or re-registration error is logged, never holding the terminal
  report. A refused re-registration is owed, as `probe_due` owes one, and a
  failed re-probe logs the same remedy line; the claim loop sends nothing
  until the owed registration lands (`Worker._settle_owed`, retried with the
  outage backoff), so the plane never offers a withdrawn runtime again
  (FR-013, SC-001). `Unauthorized`/`Incompatible` there stops the runner.
- The runs made with `run_agent` outside `run_flow_agent` that a fault can
  end — the implement session resume, the pre-review one-turn repair
  continuation, the retro analyst and address_review's resumed
  review-completion turn — are reclassified the same way
  (`routing.reclassified`). A resumed turn's fault is no failed continuation:
  no hand-off, no marker reply, the feedback stays unconsumed.
- A login fault in any pre-review chunk reports `reviewer_healthy: false`,
  even after an earlier chunk returned a verdict (FR-012).
- A fault keeps its subtype through implement's deferred local pre-review
  gate (reviewer or repair) instead of collapsing to `pre_review_failed`, and
  `fault_runtime` also reads the pre-review repair's `pre_review.fix.run`, so
  both re-probe at once (FR-013). The plane's settle reads only `run` and
  `pre_review.run` (spec); a repair fault there settles as today.
- The prober records and takes a registration snapshot (`snapshot`: ready
  list, states, `changed` cleared) under one lock, and the worker sends each
  registration body under another, so a claim thread's re-probe and the probe
  thread cannot lose a change or land a stale body last (SC-001).

### 2026-10-09 — R016: a job commits as the plane's identity; protocol floor 16 (spec 027 US2)

Every job subprocess runs with `job_env`, which now sets `GIT_AUTHOR_NAME`,
`GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` from the
claim reply's `git_identity` (the configured pair or the Autop Coder bot);
git's environment precedence makes them win over every gitconfig. `gitenv.scrub`
drops inherited `GIT_AUTHOR_*`/`GIT_COMMITTER_*` (including `*_DATE`), so the
machine's identity never reaches a job. A claim reply without a non-empty
string `name` and `email` is abandoned effect-free with reason
`no git identity` before the executor runs. Nothing logs the identity.
git keeps the original author of a commit reused by `git commit --amend`,
`-C` or `-c` over `GIT_AUTHOR_*`, and `--author` overrides it, so the job's
PATH also carries a `git` shim (`credentials.git_wrapper`) that drops every
`--author` (and `--no-reset-author`) from a commit, adds `--reset-author` to
exactly those reusing commits, and execs the real `git` unchanged otherwise.
Long options match as git's parse-options matches them (a unique prefix:
`--reuse=HEAD`, `--reedit`), and a non-shell alias (`-c alias.ci=commit`, a
repository alias) is expanded before the check. git starts a hook, a `!`
alias and its own `git` subprocesses (`pull --rebase`) with its exec path
ahead of PATH, so `GIT_EXEC_PATH` is a per-job directory linking every entry
of the real exec path except `git`, which is the same shim. `am`,
`cherry-pick` and `rebase` keep a source commit's author (a patch's `From:`)
over `GIT_AUTHOR_*` with no option to reset it, as does a `git commit` that
concludes a conflicted cherry-pick: after one of them, or any commit, finishes
(not while paused), the shim rewrites every commit only HEAD reaches (no
other ref) whose committer is the job's identity and author someone else to
name the job's identity as author, keeping tree, message and author date,
and moves HEAD with the old value checked. A replay rebased onto commits
other refs reach leaves those commits and their SHAs alone. The shim execs
the real `git` without Python for the common builtins other than `commit` and
those replays, which git runs ahead of any alias.
A replaced commit stays in the object store under its source author, and a
cherry-pick prints its SHA, so the rewrite first appends each commit it
replaces to `autop-superseded` in the git dir (failing, guard kept, when it
cannot), and a push is refused while HEAD, a local ref outside
`refs/remotes/` or a commit any of its arguments names reaches one; every
local ref counts so `--all`, `--mirror` and configured refspecs are covered
without parsing them.

Release note: `PROTOCOL_MIN` is 16 (`PROTOCOL_MAX` is 18, spec 029's R014). A plane older
than 16 cannot name the identity, so this runner gets 426 and drains instead
of claiming jobs it would refuse one by one; roll out the plane (atc US1)
first, then this runner (0.2.0, a minor bump for the retired versions). Tests
that exercised negotiation below 16 now assert the drain, except the ci_fix
pre-classification path: no attempt negotiates below 15 any more, but the
executors are out of this story's scope, so its test emulates the pre-027 range
and the branch stays until a cleanup retires the 12–15 gates. A 426 from a
plane older than the runner's floor now says to upgrade the plane, not the
runner.

### 2026-10-10 — R017: setup no longer reads or mounts a host git identity (spec 027 US3)

With R016 the identity comes from the plane with each job, so the container
install drops the host identity entirely: no `Spot.gitconfig`, no identity
read or prompt (`--yes` on a machine without `user.name` installs), no
`/home/autop/.gitconfig` bind in the rendered or the repository compose file,
and no identity check in the root probe (it still places and removes both
markers). The causes `identity-not-file`, `identity-size` and
`host-identity-not-file` are gone with their remedies.

A `<state>/gitconfig` an earlier release rendered is removed with one line
(`_drop_legacy_identity`). Deviation from plan §US3.5, which calls it right
after `_migrate`: it runs once `_start` has recreated the container from the
rewritten compose file instead. Until then an installed runner's container
still binds that file (`create_host_path: false`), and Docker refuses to
restart a container whose bind source is gone: removed earlier, a run that
then fails (probe, token, plan, login check, `compose up`) would leave that
runner down after the next reboot, and FR-021 keeps a failed probe from
changing anything but the root's directories. FR-015 ("removed on the next
setup run with one printed line") holds for every run that completes; a failed
run leaves the file for the next. An unlink error fails the run (exit 3) with
the path and "remove it yourself and re-run": setup does not report success
while the file is left behind. A phantom `gitconfig` directory or a symlink is left alone
(only a regular file was ever rendered).

### 2026-10-09 — R018: `epic_human_followups` registration and result shape (spec 023 US3)

T016 asks to register the kind in `executor/runtime.py`. That module keeps no
kind registry: its only flow list is `PUBLISHING_FLOWS`, the Stop-hook push
guard, and this read-only analyst must stay out of it. The kind is therefore
registered in `protocol.FLOWS` and `executor/registry.py`, and `runtime.py`
is unchanged. The protocol is 17 (`HUMAN_FOLLOWUPS`), atc US2's value on main. The branch
first took 16, which spec 027 (the git-identity floor, R016) had claimed on
main first; 18 is spec 029's (R014). Renumbered at the epic release, with
`PROTOCOL_MIN..MAX` now 16..18.

The packet carries no `allowed_repos` (US2 ships only `epic`, `bundle`,
`route` and `min_protocol`). A proposal's `repo` must be a repository the
bundle covers: a release PR's repository or the epic's own, and the report
uses the bundle's spelling of it. Sources and quotes are compared after the
runner's own redaction, which the plane already applied when it froze the
bundle. A quote must be an exact substring of its cited source. An exact repeat (same normalized
title and repository) is collapsed rather than rejected. `steps` is one
string of at most 1,200 characters. A success reports
`{run, proposals, empty, digest}`, where `digest` is the bundle's. The run's
`result` tail is blanked, so the outcome never carries the raw answer. A
failure reports only runtime diagnostics, never the answer. The activity feed
is unchanged: as for every flow (retro included), it carries the redacted
160-character excerpt per assistant message. A quote that redaction would
alter is rejected, because the plane re-checks quotes verbatim. The
retro analyst's run was lifted into `retro.run_analyst` and is shared
unchanged.

### 2026-10-10 — R019: how the runner reads the findings contract (control spec 035 US3)

`audit_findings.validate` implements `contracts/findings.schema.json`
(control@1a0a1ff) by hand, with these readings where the spec is loose or
contradicts itself:

- **Severity keeps its upper case.** S3.1 and the schema's description say
  category, severity and confidence are lower-cased, but the schema's own
  enumeration is `S1`–`S4`, the outcome's `counts` are keyed `S1`…`S4`, and
  the plane re-checks `severity` against that enumeration. The runner
  matches all three case-insensitively and normalises category and
  confidence to lower case and severity to upper case (`s2` → `S2`).
- **Bounds that S3.1 calls "bounded" cut instead of rejecting.** An
  excerpt (`evidence`) is masked then cut to 200 characters and a
  recommendation to 1,000, each ending in `…`; more than 200 findings are
  capped (S3.1 and the spec's edge case). Every other bound rejects: the
  summary over 2,000 characters, a title outside 8–120, a recommendation
  under 8, a path over 512, a rule over 64. Unknown keys reject
  (`additionalProperties: false`); a model-supplied `fingerprint` is
  accepted and overwritten.
- **A shared fingerprint keeps both findings.** The spec's edge case says
  the second "is dropped before filing; the report lists both", and the
  report is rendered from the validated findings (S3.5, FR-017), so
  `validate` keeps both (each takes a slot of the 200) and the plane's
  settlement re-check drops the second before filing (the audit-packet
  contract: "a duplicate fingerprint keeps the first"; the severity sort
  makes the first the more severe). `dropped` counts the findings past the
  cap, the number the report shows.
- **Every free-text string is redacted at the source** (FR-016, FR-023):
  `path` through `redact_text`, then any run of 20 or more characters
  from `[A-Za-z0-9_+=-]` within a segment → `…` (after the bounds, so
  `config/<opaque>.env` ships as `config/….env`); `summary`, `title`,
  `evidence` and `recommendation` through `mask` (`redact_text`, then any
  run of 20 or more characters from `[A-Za-z0-9_+/=-]` → `…`, then the
  cut), so a value the model quotes in a path, a title or the summary never
  reaches the outcome or the report. An `id` or `rule` that
  `redact_text` would change is rejected rather than rewritten, so the
  fingerprint never covers a redaction mark of a rule. `repo` is normalised
  to the packet's spelling (case-insensitive match); the fingerprint is
  sha256 over the JSON array of lower-cased repo, category and rule and the
  normalised path (backslashes to slashes, repeated slashes collapsed, a
  trailing slash dropped), taken before the path is redacted so two files
  named by different credentials stay two findings (only the redacted path
  is returned). Length bounds are checked after redaction, so a credential
  redacted into a longer mark never breaks them; the recommendation's
  minimum of 8 and the title's bounds are the schema's, checked before
  masking, so one that masking shortens (to `…` for a single opaque run)
  is accepted. A lone surrogate
  (a JSON `\udXXX` escape) in a free-text string becomes U+FFFD before
  redaction, so the report always encodes as UTF-8.
- **The report cut keeps every table, the summary and the floor line.**
  Every category gets its table, a header-only one when empty (S3.5). When
  the report would pass 64 KiB, the six table headers, the summary, a line
  saying it was cut and, last, the floor line are reserved first; the rows
  are then kept in the findings' order (highest severity first) while they
  fit, so the cut drops whole rows from the least severe end; the outcome
  still carries every validated finding.
- Errors name `document` or `findings[<0-based index>]` (plus the model's
  `id` only when it is itself valid) and the constraint, never the offending
  value; unknown keys are named only when key-shaped, else counted. The
  report keeps every model path inside a code span, whatever backticks it
  carries. `validate` also accepts the document's JSON text, for US4.

### 2026-10-10 — R020: how the runner runs the audit (control spec 035 US4)

`executor/audit.py` follows plan §US4; where the plan is silent:

- **The broker lives only for the fetches.** `job_env` (the per-job helper)
  serves `git fetch -q --prune origin` and `git rev-parse --verify` under
  `gitops.repo_lock`; it is closed before the agent starts. `worktree add`,
  `worktree remove --force` and `worktree prune` run with `analyst_env`, the
  agent's own credential-free environment. A fetch failure is retryable only
  when git's words are transient (`prepare.is_transient`); a worktree that
  cannot be added is retryable (read-only, the plane caps attempts). The
  fetch prunes, so a default branch deleted on origin is `branch_missing`,
  never its stale cached remote-tracking ref.
- **The checkout directory is the bare repository name**; a second
  repository with the same bare name gets `<owner>-<name>`, so two checkouts
  never share a directory (then `<owner>-<name>-2`, …). The prompt names each as `./<dir>/`, relative to
  the scratch directory the agent runs in, so no machine path enters it.
- **The Claude allowlist is enforced, not advisory.** `run_agent` always
  passes `--dangerously-skip-permissions`, under which `--allowedTools` does
  not restrict anything; a prompt injected through repository text could
  otherwise write the shared clone's `.git/config` or hooks (the worktree's
  git directory lives there) or send a file off the machine. The Claude run
  therefore also gets `--tools Read,Grep,Glob,Bash` and a PreToolUse hook
  (`tools/audit_bash_guard.py`, runner-native, matcher
  `Bash|Read|Grep|Glob|mcp__.*`) that admits one plain
  `git [-C <dir>] -c core.fsmonitor=false -c log.showSignature=false
  -c format.pretty=medium -c log.diffMerges=separate log|show
  --no-textconv …` or
  `git [-C <dir>] -c core.fsmonitor=false ls-files …` with no shell
  operator, expansion, glob, `--output`, `--ext-diff`, `--textconv`,
  `--show-signature`, `--remerge-diff`, `--diff-merges`,
  `--indexed-objects` or `--alternate-refs` (nor
  any prefix of one: Git's option parser may take an unambiguous
  abbreviation such as `--out=`, so `--text` is refused too; `-a` remains), keeps
  Read, Grep, Glob and `git -C` inside the scratch directory (symlinks
  resolved), and denies everything else, an unreadable payload included.
  Git runs a configured textconv filter for `log -p` and `show` by default
  and the fsmonitor hook for `ls-files`, so the hook cannot rewrite the
  command and instead requires the switch-off right after the subcommand,
  where no option can consume it as its value; the prompt names these
  forms. A configured `log.showSignature` or a `format.pretty` holding a
  `%G` placeholder (or a `pretty.<name>` alias) runs the GPG program, and
  a re-merge (`--remerge-diff`, a `--diff-merges` choice, or `-m` under a
  `log.diffMerges=remerge` default) runs configured merge drivers, so
  `log` and `show` also require those three defaults pinned on the command
  line, which outranks every configuration file. Any index read runs the
  fsmonitor hook (`--indexed-objects`, a `:<path>` revision), so `log` and
  `show` pin `core.fsmonitor=false` as well, and `--indexed-objects` is
  refused besides; `--alternate-refs` runs `core.alternateRefsCommand` and
  is refused. `-C` is admitted once: Git resolves successive `-C` arguments
  cumulatively, so `-C api -C api` could leave the scratch directory
  through a symlink each check alone passes. The spec's allowed and
  disallowed lists are still passed as written. The run also gets
  `--setting-sources user` (after the route's own arguments): no project or
  local settings, so no repository-supplied hooks, load from the scratch
  directory (a checkout named `.claude` is refused anyway, as an invalid
  repository name).
- **Codex runs as retro's app-server analyst with the runner's tools**:
  Codex has no tool allowlist or hook, and its read-only sandbox reads the
  whole machine (other repositories, credential files). So
  `executor/audit_codex.py` starts `codex app-server` exactly as retro's
  analyst (C11: no shell tool, no environment, inherited MCP servers
  disabled and acknowledged, approvals refused, any unexpected item or
  server request aborts) and offers four dynamic tools the runner executes
  itself, `read_file`, `grep`, `glob` and `git`, each passed through the
  same `audit_bash_guard.denial` first. The code-mode host stays on: Codex
  routes dynamic tools through it, and it executes no shell (checked
  against Codex 0.162). A route with Codex extra arguments is refused
  final (`unsupported_runtime`): the app-server takes none. The route's
  `max_turns` holds per prompt as Claude's `--max-turns` does: each tool
  call is one turn and one must remain for the answer, so the call that
  would leave none ends the run `error_max_turns` (retryable, effect-free).
- **Timeouts and fencing.** `worktree add` and `worktree remove` get the
  clone timeout (a large checkout can pass a minute); the broker gets
  `on_stale=session.lose`, so a fenced token refusal ends the job as lost.
  An `OSError` from the agent phase is a retryable `spawn_failed`, one from
  the checkouts (git missing) a final `git_failed`.
- **No tool-output evidence key.** The `autop-tool-output` wrapper is a Bash
  command the audit's allowlist does not admit, so the run gets no
  `AUTOP_TOOL_OUTPUT_*` variables; the only `AUTOP_*` the agent sees are the
  ones `run_agent` sets for every run (the deadline, the pytest progress
  path).
- **The run facts drop the final message.** `run.result` and
  `run.agent_terminal_message` are emptied: the final message is the
  document, which may quote repository contents and leaves only validated.
  Live telemetry withholds what the agent says (its text activity lines)
  and masks runs of 20+ opaque characters in tool lines and `last_action`,
  so an agent's `git log -S <value>` does not carry the value off the
  machine. The run facts that
  can quote a file (stderr tail, completion detail, stall command and
  output, pytest node, terminal reason, errors) are masked the same way;
  runner labels (`subtype`, `headline`) stay readable.
- **The strict retry stays in the same session** (FR-022), with the reminder
  alone as the prompt: Claude resumes the session its init event reported
  (`--resume <id>`), or, without an id, `--continue`s the newest
  conversation of the scratch directory, which only this job used; Codex
  gets a second turn of the same thread. The reminder names the validation
  error, which never echoes model text (R019).
- **Lease loss.** A lost heartbeat or a fenced token sets the session's
  abort: the agent is killed (`run_agent`'s cancel, the analyst's
  `watch_cancel`), a fetch that failed because the helper's token was fenced
  ends abandoned before any worktree, and the worker reports nothing for
  the lost attempt; the worktrees are removed on every path.
- **The report's project name** is `packet.project_name` when the plane
  sends one, else the control repository's full name: the packet contract
  carries no project name. Its date is the runner's UTC date.
- **Pre-agent failures** carry `{"run", "note"}` like agent failures (the
  contract's failed shape), with subtypes `unsupported_runtime`,
  `invalid_packet`, `clone_missing`, `fetch_failed`, `branch_missing`,
  `worktree_failed`, `git_failed`.

### 2026-10-11 — R021: `project_audit` is protocol 19, not 16 (control spec 035)

The epic registered `project_audit` at 16 and wrote it into `PROJECT_AUDIT`.
Before the epic released, main gave 16 to spec 027's git identity (R016, now
also the floor), 17 to `epic_human_followups` (R018) and 18 to spec 029's
runtime_auth (R014). Protocol numbers add up, so the kind takes the next free
number. `PROTOCOL_MAX` and `PROJECT_AUDIT` are now 19, renumbered at the epic
release. atc's `PROJECT_AUDIT` must carry the same value. A plane whose
maximum is 18 or lower never offers the kind, so this runner can ship before
or after the plane.

### 2026-10-11 — R023: `setup --upgrade` self-update edge paths (control spec 028 US5)

The plan names the installer's `DockerFailed` as the only failure of the
self-update step. Two more are handled the same way, so neither ends in a
traceback. An installer that will not start (`OSError`) exits 3 with the
command to run by hand. A failed `execv` of the new command also exits 3 and
names `… --upgrade --no-self-update` to finish. Before `execv`, `reexec`
flushes stdout and stderr. Otherwise lines the operator was shown would be
lost when stdout is a pipe, as it is under the host helper. Detection checks
that `uv` or `pipx` is on `PATH` before running it (the `which` parameter).
A list that fails, cannot start or takes more than 60 s means "not this
installer".
`installed_version` is the US6/US7 seam and the wizard does not call it.
"Already installed" compares only `--to-version` with the running version,
as the plan says: an unpinned `--upgrade` always runs the installer.

### 2026-10-11 — R022: the worker drains into an idle wait on a control request (control spec 028 US2)

- **US1 has not landed on the epic.** US2 builds on four US1 runner symbols.
  This PR adds exactly those four, with the names and bodies US1's T006/T007
  give: `CONTROL_NON_TERMINAL` in `protocol.py`, `PlaneClient.control_report`,
  `MARKER_FILE` in `cli.py`, and the fake plane's `POST /control`. That way
  whichever PR merges second sees identical lines. This PR leaves out the
  protocol bump to 20, `control_state`, `HELPER_FILE`/`helper_installed` and
  the register keys. Those are US1's wire change. A plane below 20 never
  sends `control_requested`, so nothing here runs until US1 ships on both
  sides.
- **`MARKER_FILE` is imported lazily** inside `_await_control`. The plan
  keeps it in `cli.py`, and `cli` imports `worker` at module level.
- **The idle wait honours an injected sleep**, like `Backoff.wait`. A real
  `time.sleep` worker waits on `signalled`, so SIGTERM wakes it at once. A
  test's fake sleep returns at once, and the loop then checks `signalled`.
- **Two exits the plan does not name:**
  - `Unauthorized`/`Incompatible` from a `waiting` report exit 4/5, the same
    as a claim, instead of raising out of `run`.
  - A run that already holds a non-zero exit code (another slot's 401/426)
    returns that code instead of waiting.
  - Any other `PlaneError` from a report (a 404 or 422) is logged, and the
    runner stays idle until the next interval.
- **The marker is written to `.control-request.json.part` (0600) and then
  renamed with `os.replace`.** The plan writes the file in place. The rename
  means the helper never reads a half-written record, and an old marker
  never keeps its old mode.
- **A worker built without `state_dir`** (an embedded or test worker) writes
  no marker, because no helper would read it. It still reports `waiting`.
- **Both log lines name `upgrade to <version>` or the bare action**, and
  nothing else.
- **The signal handler sets `signalled` from a short-lived thread.** An
  `Event`'s lock is not reentrant. If the handler ran `set()` while the main
  thread held that lock inside `signalled.wait`, the runner would hang until
  it was killed.
- **Only `succeeded`, `failed`, `cancelled` or `{"state": null}` ends the
  wait.** Any other body (`{}`, JSON `null`, an unknown state) is unreadable:
  the marker stays and `waiting` is reported again next interval. This
  replaces the earlier reading of a JSON `null` body as "no record" (FR-011
  names only a terminal record or `{"state": null}`).
- **A set `signalled` is checked before any reply is read.** SIGTERM that
  lands while a report is in flight keeps the marker even when the reply is
  terminal, so the helper stopping the runner still finds it.

### 2026-10-11 — R023: the host helper and its two missing seams (control spec 028 US6)

The helper (`autop_runner/setup/helper.py`) depends on two pieces other
stories own that were not on `epic/028-runner-console-upgrade` when US6 was
implemented:

- **`PlaneClient.control_state()`** (US1, T006): added here verbatim as the
  plan states it (`_get_json("/control") or {"state": None}`), because the
  helper's 30 s poll cannot exist without it. `control_report` was already on
  the epic (US2). US1's runner PR should find the method present and leave it.
- **`selfupdate.detect`** (US5, PR #91, since merged into the epic and
  from there into this branch): the wizard's `_installer_kind` records
  exactly what `--upgrade` would upgrade through (`uv`, `pipx`, `venv`), or
  `unknown` for a developer checkout; `helper.json` is rewritten on every
  setup run.

Two readings of the plan's text:

- **Only `restart` is a known action in US6.** An upgrade marker or an
  actionable upgrade record is refused like any unknown action (marker
  removed, `failed` "invalid control request: unknown action 'upgrade'"),
  since a helper that cannot upgrade must not leave the record `running`;
  US7 adds `upgrade` to `helper.ACTIONS`. The console offers an upgrade only
  to runners reporting `helper: true`, which needs a known installer.
- **The helper's local log names failures by type**, while the `failed`
  report carries the wizard-style reason the spec quotes (`… docker compose
  -f <compose> logs shows why`, or the command's last meaningful line); the
  plane redacts and bounds that reason. A credential never reaches either.

### 2026-10-12 — R024: the helper's host sample and the US8 seams it needs (control spec 028 US9)

The helper's 30 s `host` sample (`autop_runner/setup/helper.py`,
`autop_runner/load.py`) consumes two pieces of US8's runner half, which is
not on `epic/028-runner-console-upgrade`: the atc job that delivered US8's
plane half could not publish here (atc `DECISIONS.md` F028-US8e), and no
runner issue carries it yet.

- **Added here, as plan §US8.9 states them:** `load.sample(disks, *,
  meminfo, loadavg, cpu_count, disk_usage)` (with `linux_mem` reading
  `/proc/meminfo`) and `PlaneClient.load(source, sample)` posting `/load`.
  `_post` accepts the plane's `204` as an empty reply for `/load` only, and
  `tests/fakeplane.py` records `/load` bodies. `sample` takes one keyword the
  plan does not name, `mem`, so the helper can use `host_mem` (`vm_stat` on
  macOS) without reading `/proc/meminfo` first.
- **Left to US8's runner half:** the protocol 21 bump, `runner_disks`, the
  worker's `_loads` thread, `cli.py`'s `repos_dir` pass-through, their tests
  and `INSTALL.md` §2. Until it lands the helper still posts. A plane below 21
  answers 404; that is logged as `posting the host sample failed
  (PlaneError)` and the helper carries on.

Readings of the plan:

- **A sample only goes out when the plane answered the poll and asked for
  nothing.** A pass that acts on a request does not sample, and neither does
  one whose poll failed. A host sample must never delay a restart, and a
  plane that just failed to answer gets no second request in the same pass.
- **The 10-minute `docker system df` cache counts attempts, not successes.**
  A failed or slow read (20 s timeout) is `docker: null` until the next read
  ten minutes later, and is never replaced by the previous answer. Retrying
  it every 30 s could hold each pass for 20 s.
- **T069's "25 minutes of fake time → two calls"** does not fit
  `DF_SECONDS = 600` with a read on the first pass: the reads fall at
  minutes 0, 10 and 20. The test asserts at most one read per ten minutes
  (one before minute 10, two before minute 20, three by minute 25).
- **`exec … df -Pk /` is bounded at 10 s** (`ENGINE_DF_SECONDS`), and
  `sysctl`/`vm_stat` at 5 s each. The plan bounds only `docker system df`.
  The sample runs inside the pass, so a hung engine can still delay the next
  marker check by these bounds: 10 s on most passes, plus 20 s once every ten
  minutes. Moving the sample off the pass is a follow-up.
- **`_post` reads a 204 as `{}` only for `/load`.** Every other route still
  treats a 204 as an error, so a proxy's empty answer is never read as a live
  heartbeat.
- **No protocol bump here.** `/load` is protocol 21 and belongs to US8's
  runner half, which cannot skip 20 (US1's runner half). The helper does not
  negotiate a protocol: it already uses `/control` the same way (R023).
- **Size: 202 changed production lines** (code only; `load.py` 119,
  `helper.py` 75, `client.py` 8), above the plan's 60–95 estimate and inside
  the issue's 300 upper bound. About 40 of them are US8's `linux_mem`,
  `sample` and `client.load`. The rest is the formatter's one-name-per-line
  `except` tuples and the bounded subprocess calls.

### 2026-10-12 — R025: the helper's unattended upgrade and rollback (control spec 028 US7)

`helper.ACTIONS` gains `upgrade`; the rest follows plan.md §US7. Readings of
the plan's text:

- **The plane's `running` record supplies the target** as it supplies action
  and mode (US6): a stale marker never names the version. An upgrade with no
  version is refused (`invalid control request: an upgrade names no version`).
- **A failed `docker compose stop -t 10`** (force) is a failed upgrade and
  rolls back like the others (nothing is upgraded yet, so the rollback only
  reinstalls the same version and starts the same image).
- **An `unknown` installer** (a developer checkout) is not reinstalled on
  rollback: `--upgrade` upgraded no package for it either. The console only
  offers an upgrade to `helper: true` runners, which have a known one.
- **`helper.json` is backed up too** (`helper.json.previous`, next to
  `compose.yml.previous`, removed with it): the wizard rewrites `helper.json`
  to the new version once the new runner registered, so a wizard that fails
  or times out after that point, or a helper killed after it, would otherwise
  roll back to the *new* version. The rollback restores it and `recover()`
  reads the installer and version from it.
- **A backup that cannot be written** fails the upgrade before anything runs
  (`could not back up compose.yml and helper.json (<type>)`), so a rollback
  always has one.
- **The reason quotes the wizard's whole last `setup: ` line** (prefix
  included), else `the upgrade exited <n>`; a non-zero exit with no such line
  still rolls back. The wizard's stderr is merged into its stdout as it is
  written, so "last" is the last one printed on either stream: an
  informational stdout line never stands in for a later stderr failure.
- **The wizard writes its own pid into `upgrade.lock`** before it runs
  (`/bin/sh -c 'printf %s "$$" 1<>/dev/fd/<n> && exec "$@"'`, the pid kept
  by `exec`), not the helper after the spawn: a helper killed right after
  `Popen` still leaves the pid a later start signals. Recovery reads the pid
  again while it waits, and a wizard it could not stop yet is retried at
  each pass, not only at the next start (FR-033).
- **`recover()` takes the pass lock** (`helper.lock`): an upgrade in progress
  by a `helper --once` also has a backup and no marker, and must not be
  rolled back by a service that just started.
- **A pass that is skipped** (terminal or absent `started` reply) removes a
  left-over backup, as S7.5 states.
- **The wizard the helper runs does not reload the helper's service.** On
  macOS `setup`'s `Install the runner helper` step runs `launchctl bootout`
  on `dev.autop.helper` — the very process running the unattended upgrade,
  whose process group (the wizard) launchd kills with it, possibly before the
  `bootstrap` that reloads it. The helper therefore runs the wizard with
  `AUTOP_HELPER_UPGRADE=1` in its environment (the rest of the environment
  unchanged), and on macOS `service.install_helper(load=False)` then only
  writes the plist and `helper.json` (the new plist is loaded at the next
  login or setup run); the helper re-executes itself as the new package.
  systemd's `daemon-reload` + `enable --now` leaves a running unit alone and
  still runs. This is the one addition to the plan's `run(...)` keywords.

### 2026-10-11 — R022: `review_arbitration` is protocol 22; 20 and 21 stay spec 028's (control spec 045)

Control spec 045 (FR-015) pins the kind at 22 on both sides, and atc's
`REVIEW_ARBITRATION` is 22. Protocols 20 and 21 belong to spec 028 (runner
control and load samples), which this branch does not implement. Because the
plane negotiates the highest common version, this runner must not be released
to main ahead of spec 028's runner half while a plane at 20 or 21 is live.
Otherwise the plane would negotiate 20 or 21 and expect behaviour the runner
lacks. The epic release orders this (C44, atc → runner). If spec 028 has not
landed by then, the release renumbers the way R021 did.

### 2026-10-11 — R023: the authoring turn result's rule names, derived from the spec (spec 042 US5)

`contracts/turn-result.md` and `contracts/protocol-19.md` (control@77ee733)
were not staged with this job and the pinned commit was not readable from this
runner's token scope, so `executor/authoring_turn.py` derives the contract from
spec.md S4.1, S5.2 and S5.3 and plan.md US5. If the contract names differ,
this module follows it in a follow-up; the plane (US3/US4) must agree on:

- Top-level rules: `no_terminal_block`, `total_too_large` (> 512 KiB, the raw
  block and the normalised result), `invalid_json`, `not_an_object`,
  `unknown_kind`, `reply_empty`, `reply_too_large` (> 64 KiB, the store's
  message cap), `choices_invalid`, `choices_too_many` (> 6),
  `provider_session_invalid`, `proposal_invalid` (empty, not a list or > 200
  items), `spec_invalid`, `spec_sha`, `spec_path` (not `specs/` plus two or more
  components, none empty or starting with a dot), `spec_missing` (an item has `spec_anchor` and there is no
  `spec`: the no-spec fallback requires every anchor null),
  `blocked_by_cycle`, `redaction_would_alter`.
- Item rules, reported `items[i]: <rule>`: `not_an_object`, `index` (must
  equal the position), `kind`, `repo_outside_project`, `title` (1–200),
  `body`, `body_too_large` (> 60 KiB), `priority`, `spec_anchor`
  (`user-story-N` or null), `parent` (a story needs one, and it names an
  `epic` item; nothing else has one), `blocked_by` (an in-proposal index
  other than itself, or `owner/repo#N`), `integration_branch` (`epic/…`),
  `human` (boolean), `size_upper_bound` (a positive integer, required on
  stories), `size_over_300`, `verification_minutes` (a non-negative integer
  or null, stories), `children_count` (an epic with < 2 or > 100 stories).
- The reply is the Markdown around the last fenced `json` block (prose after
  it is kept, not lost); a block's own `reply` is used only when there is no
  prose, which is what the block-only correction turn sends. Unknown keys are
  dropped and reported as `dropped unknown key <where><key>` (at most 50) for
  the executor's event (US6). A `null` `blocked_by` or a non-story's `null`
  `size_upper_bound` means absent. Repositories match case-insensitively and
  take the packet's spelling.
  A story's `integration_branch` equals its parent epic's. `parse(…, extra)`
  takes the exact secrets the redaction knows (the runner token) so they too
  reject the result rather than being masked; an empty `control` allows
  nothing.
- `authoring_prompt.render(packet, *, worktree, clones)`: the clone paths are
  this runner's, not the packet's, so the executor passes them. The packet
  keys read are `org`, `board`, `control` and `repositories` (objects with
  `full_name` or `repo`, `default_branch`, `private`), `authoring_branch`,
  `prompt_append`, `transcript` (`role`, `content`), `transcript_truncated`,
  `discarded_proposal`, `session_id` (the branch falls back to
  `authoring/<session_id>`; neither → `ValueError`); a trailing `plane` "proposal discarded" message also
  triggers the discarded-proposal instruction (S5.5).
- `CORRECTION` is a template with `{rule}`; `correction(rule)` fills it.

### 2026-10-11 — R024: the `authoring_turn` executor and its no-filing guards (spec 042 US6)

- `executor/authoring.py` resolves the control clone through the job's `repo`
  (`flowkit.clone_for`, the plane sets `repo_id` to the control repository);
  a missing clone is an effect-free abandon whose `reason` and `note` are
  "control repository not prepared on this runner". An authoring branch that
  is not `authoring/<session_id>` fails before any worktree or token is
  touched. Every run passes through `routing.reclassified`, so a refused
  login is a `provider_auth_fault` (spec 029), never read as a refused resume.
  The outcome's `run` drops the result, stderr and stalled-command text.
- A refused `--resume` is recognised by the CLI's own words ("No
  conversation found", "session … not found", "invalid session") or by a
  failed run that started no session and no turn; either is retried once
  without `--resume`; a timeout, stall, cancel or a run with turns is never
  read as a refusal, and only stderr and the CLI's errors are searched, never
  agent text. A packet `provider_session` that is not a plain id is not
  resumed. The
  correction turn resumes the session the first run
  reported when Claude reported one (it then gets only `CORRECTION`); Codex
  and a session-less Claude rerun the whole prompt plus `CORRECTION`, as does
  a correction whose resume is refused.
- `turn.provider_session` is always the id the CLI reported
  (`RunOutcome.session_id`); a model-written value is dropped. The success
  outcome's `run.result` is blanked so the reply travels once (in `turn`).
- Dropped keys are emitted as a `detail` event `authoring_dropped_keys`.
- A cancel reports `failed` with `note: cancelled` (the plane settles a failed
  report on a cancel-requested job as cancelled, as for implement); the
  worktree is never removed.
- `AUTOP_PUSH_REFS` (whitespace- or comma-separated, `credentials/push_refs.py`)
  is stricter than T064's "bare name → `refs/heads/<name>`": git maps a
  source-only refspec through `remote.<name>.push` and resolves an
  unqualified `dst` against the remote's refs first (an existing remote tag
  `authoring/s1` turns `HEAD:authoring/s1` into `refs/tags/authoring/s1`), so
  only `src:dst` with a fully qualified `dst` under `refs/` counts. No
  refspec, a source-only refspec, `--all`/`--branches`/`--mirror`/`--tags` and
  patterns are refused, as are `--follow-tags` and any abbreviation git
  accepts for a bulk flag (`--tag`); the shim runs the push with
  `-c push.followTags=false -c push.recurseSubmodules=no` after the caller's
  own `-c`s, and refuses `--recurse-submodules` other than `no`/`check`. The repository is always the first positional
  (git's `push.c` reads `--repo` only when there is none). The prompt's
  `git push origin HEAD:refs/heads/<authoring_branch>` passes.
- The authoring branch is also the job broker's `push_refs` (a `push` socket
  request, no token minted), as `gh_mode` is: the `git` shim enforces the
  broker's allowance as well as `AUTOP_PUSH_REFS`, and the shim script sets
  `AUTOP_TOKEN_SOCKET` itself, so `env -u AUTOP_PUSH_REFS` (or `-u
  AUTOP_TOKEN_SOCKET`) skips nothing and a replaced value widens nothing
  (FR-038). A broker that does not answer refuses the push.
- `AUTOP_GH_MODE=authoring` is an allowlist rather than T063's denylist: reads
  of `issue`, `pr`, `repo`, `label`, `project`, `release`, `run`, `workflow`,
  `search`, `status`, plus `api` through `_deferred_api_allowed` (reads and
  the `blocked_by` POST). Everything else (`project item-add`, `label
  create`, `alias set`, an alias, `api graphql` even read-only) exits 2 with
  the T063 message before any token request: the plane is the only filer.
- The run holds `gitops.busy(worktree)` so the reaper and an overlapping turn
  of the same session see it in use (an overlapping turn abandons
  effect-free).
- `RunOutcome.result` already held the full final text; `result_text` is a
  read-only view of it and `telemetry.py` already captured `session_id`, so
  only `runtime.py`/`outcome.py` changed for T062.
- S6.6 sets `PROTOCOL_MAX = 19` with `AUTHORING_TURN = 19` and
  `"authoring_turn"` in `FLOWS` (T017's runner constants, pulled forward so
  the pinned story holds); a `16–19` plane negotiates 19, a `16–18` plane
  still accepts the runner at 18 and holds the job back (`min_protocol`).
  R025 moves both to 23.

### 2026-10-12 — R025: `authoring_turn` is protocol 23, not 19; R023/R024 renumbered (spec 042)

The epic's merge with main renames its R019 and R020 to R023 and R024,
because main had already given R019 to R022 to specs 035 and 045. While the
epic was open, main also took protocol 19 (`project_audit`, R021) and 22
(`review_arbitration`, R022), and it reserved 20 and 21 for spec 028. A
runner at 19 to 22 has no `authoring_turn` executor. The merge therefore sets
`PROTOCOL_MAX = 23` and `AUTHORING_TURN = 23`, which mirrors atc's
`AUTHORING = 23` (atc DECISIONS R042-17, epic/042-issue-authoring-chat).
Every "19" of R024 and S6.6 reads "23", and every "16–18" reads "16–22". The
ranges still overlap (`16–22` / `16–23`): a protocol-22 plane accepts this
runner at 22 and never offers it a turn, and a protocol-23 plane offers a
turn only to a claim negotiated at 23.

US12's runner half (T018, T020: `kinds` on `claim()` and the extra
interactive claim loop, atc R042-6) has no runner story and is not on this
branch. So this runner claims a turn only through its regular loop, when a
regular slot is free. The atc plane allows that (R042-5): an unfiltered claim
may take a turn, and a turn never counts against the cap. The interactive
slot that lets a turn go past `max_concurrent_jobs` waits for that follow-up.

### 2026-10-12 — R026: the turn result follows the pinned contract and the plane's validator (spec 042)

R023 derived the item rules from spec.md because `contracts/turn-result.md`
(control@77ee733) could not be read, and said a follow-up would bring them
in line. The epic's finalize read both that contract and atc's
`atc/flows/authoring_validate.py` (epic/042-issue-authoring-chat). They agree
with each other, and the runner was looser in ways that would make the plane
reject a proposal the runner had accepted. The prompt also told the agent to
write such proposals. Following the contract:

- When `spec` is present, every item names `spec_anchor` (`items[i]:
  anchor_missing`), and an anchor is `user-story-N` with N ≥ 1. The spec-kit
  template writes no `<a id="user-story-N">` tags, so the prompt now asks the
  agent to add one before each `### User Story N` heading. Whether a given
  anchor exists in spec.md stays the plane's check, because the parser reads
  no file.
- Stories and standalone items both carry `size_upper_bound`, and the body's
  `## Size budget` section states the same number as `upper bound <= N`. The
  section is read with the plane's own reading. A missing value or a mismatch
  is `items[i]: size_budget_missing`. `verification_minutes` goes on
  standalone items too.
- An epic needs `integration_branch` `epic/NNN-<slug>`. With a spec it is
  `epic/<spec directory>`. A story may leave the branch out, as the contract's
  own example does (and a `human` story skips it, FR-062). When a story names
  one, it must still equal its epic's.
- `spec.sha` is 40 lowercase hex characters, and `spec.path` is
  `specs/<dir>/spec.md` with no `..`. Titles are a single line. An
  `owner/repo#N` blocker has N ≥ 1, and its owner must be the packet's `org`
  (`parse(…, org=…)`). A packet with an empty `org` allows no reference, as on
  the plane; `None` skips the check (unit callers only).
- A proposal holds 1–101 items (it was 200). The 512 KiB total is measured
  with `json.dumps`' default separators, the way the plane measures it, and
  with room for a 256-character `provider_session`, because the executor
  sets that after `parse`.
- A `correction` may change spec.md only to add a missing anchor, which it
  then commits and pushes, naming the new commit as `spec.sha`. Everything
  else stays block-only.
- An epic's `size_upper_bound` and `verification_minutes` are dropped
  unchecked, because the plane ignores them. A NUL anywhere in the result is
  `invalid_json`, because the plane refuses one. The prompt tells the agent
  that an epic names its first story's anchor and that any heading ends the
  `## Size budget` section, which matches the plane's reading. The CLI's
  session id goes out only when it is a plain id (`_SESSION`, 128 characters
  at most).

The other rule names stay as R023 lists them. They appear only in the
runner's correction prompt and in the failure note, never on the wire. The
plane re-validates and words its own `plane` message.

### 2026-10-18 — R027: setup verification owns the child process; the setup boundary is credential absence (spec 044 US4)

T037 prescribes `subprocess.run(..., start_new_session=True)` and also requires
the executor to kill that command's process group on timeout or lease cancel.
Python's `subprocess.run` does not expose the child PID, including on its
`TimeoutExpired`, so both requirements cannot be implemented together. The
setup executor uses `subprocess.Popen` with the otherwise identical argv,
cwd, scrubbed environment, new-session and discarded-output contract, then
waits against the 300-second command ceiling, the 900-second turn budget and
the lease abort event, and ends the whole group once the wait is over, so a
background job a finished command left behind dies with it. This gives the
runner the PID needed for `killpg` and preserves FR-023 while making FR-025
effective for a running verification.

The existing `prepare_worktree` always fetches or pulls. Its new `fetch=False`
mode is limited to disposable setup worktrees after the caller verifies the
local `origin/<default_branch>` commit. Setup uses that mode, so FR-020's
no-fetch boundary is enforced without duplicating the worktree locking and
stale-registration recovery. A `worktree add` that fails part-way (a hook, a
full disk) removes the tree and branch it left before the turn fails
retryable. The control repository's proposed commands also run in a throwaway
`setup/<sid>` worktree cut from the control clone's local `origin/<default>`
(FR-023 runs every command in "its repository's throwaway worktree"); the
agent still reads the control repository from the prepared clone.

`run_agent` normally injects runner-owned `AUTOP_*` progress and evidence
variables after its caller supplies an environment. Its setup-only opt-out
keeps cancellation, runtime preparation and dependency guards but suppresses
those late additions (and the tool-output hook that needs them), so FR-021's
literal no-`AUTOP_*` agent environment holds for Claude and Codex. Every
existing caller retains the injection by default.

Nothing beyond the scrub confines the agent or the verification commands: no
`git`/`gh` shim, no shell-command parsing, no Landlock/seccomp launcher.
Control spec 044 research §4 and plan §US4 define the boundary as the
analyst scrub plus no broker, with the CLI's own login kept (D34); on a
direct-host runner the person's persisted Git or `gh` login is theirs on
every flow. The review-and-repair rounds of PR #116 (2026-10-18) that added
such guards were reverted on 2026-10-20; the rejected alternatives and the
accepted residue are recorded in control
`specs/044-setup-project-chat/DECISIONS.md` (2026-10-20).

### 2026-10-21 — R028: set-up statements before the output wrapper keep its progress evidence

Core 8197c16 attributes `autop-tool-output` progress only to a shell script
that *is* one wrapped argv (after env assignments); any chain keeps the plain
five-minute deadline. Codex emits no intermediate `command_execution` output
and yields long execs while it keeps working, so the marker is the only proof a
quiet gate is alive. Job d491c2a0 (example-mail/mail-web#1362,
2026-10-20) ran `source test.env` on one line and the wrapped `pnpm ac` on the
next; the watchdog saw no marker for it and killed a healthy aggregate after
300 s (`phase_stall`, reported as "agent error").

The runner now splits the script into top-level statements (`;`, `&&`, or an
unquoted newline) and accepts sequential set-up statements before the wrapper
when the wrapper is the last statement. A set-up statement holding a pipe,
redirection, subshell, background `&`, `||`, command substitution or an
`AUTOP_TOOL_OUTPUT_DIR=` assignment keeps the plain deadline, as does any
statement after the wrapper. Set-up statements finish before the wrapper
starts, so a marker version published after the tool began is still that
tool's own evidence; overlap ambiguity and the leftover-version rule are
unchanged. Known limit: the lexer cannot tell a quoted `;` from a real one, so
`echo ';' autop-tool-output X` is read as two statements; the cost is only
that a concurrent wrapper of the identical argv could re-arm it, the exposure
the exact-argv rule already accepts. Core 4c48a4a's descendant CPU/PID
activity is not ported here, and would not have saved this run: Codex started
sibling commands during the yielded gate, which voids that heuristic.

### 2026-10-21 — R029: an address_review round's recovery commit never lands on the PR head

Core `_preserve_incomplete_review_work` reuses `preserve_unpublished_work`,
which pushes the `chore(wip)` recovery commit to the branch itself. For
implement that branch has no PR; for address_review it is the open PR's head.
Job d491c2a0 (example-mail/mail-web#1362, 2026-10-20) therefore moved the
PR to an unverified draft (b99146a), reported `pushed`, and the reviewer
approved that head at 18:17:57Z.

The runner now pushes that commit, never forced, to
`attempt-preserve/<branch>-<sha12>` (the reaper's namespace, spec 306), named
after the recovery commit exists. The outcome keeps `pushed` false and
`pushed_sha` empty, so the plane sees an unchanged PR and no review is
dispatched; `result` and `completion_detail` name the ref for the hand-off.
`preserved_ref` is local only (dropped from `to_wire`, no protocol change) and
lets the review teardown reset the checkout, as it does after a pushed round.

### 2026-10-21 — R030: a Codex command yielded beside live work is not a stall

The core watchdog gives every shell its own inactivity deadline and lets no
other tool's output re-arm it (8197c16). That is right for Claude, whose
tools block the turn. Codex yields a long-running command and keeps acting
beside it, so a silent sibling is not a blocked agent. Job ea8c3dc6
(example-mail/mail-web#1381, 2026-10-21, runner 0.2.17) started a
silent test-database helper (`node …/server.cjs`), then ran `pnpm test:fns`
against it; the helper's own deadline stopped the whole run as
`needs_human` while the agent was working. The same shape contributed to
job d491c2a0 (#1362).

With `concurrent_commands` (Codex only) the deadline of a silent command
re-arms for another window when the runtime itself acted *after* that command
started and within the last window: any Codex `item.started`/`item.completed`
(a new command, a finished one, an agent message) is runtime activity; a
command's own updates and `turn.completed` are not. A Codex that goes quiet
together with its command still stalls after one window (the #502 case), and
the job wall clock bounds a helper nobody stops. Rejected: letting any
command's output re-arm every deadline (masks a hung gate behind a chatty
one), and a fixed multiplier on the deadline (still kills a legitimate
job-long helper).

### 2026-10-21 — R031: a finalize gate that only cannot read a sibling repository is CI's

A job's Coder token covers exactly the job's repository (atc D-A). Admin's
`db-types-sync` gate reads web's `db.d.ts`, so inside an `epic_finalize`
job it can only fail (`Repository not found`), while CI runs it with its own
`WEB_TYPES_TOKEN`. The prompt's "if a gate cannot go green, stop" burned
both finalize attempts of example-mail/mail-admin#93 (2026-10-21, jobs
f2e0a3a7 and 18a0730e) without a PR, and the plane's cap could not say why
because the no-PR outcome replaced the agent's explanation.

The finalize prompt now treats a gate blocked only by the job credential's
inability to read another repository as not run locally: the agent opens
the PR and names the gate, command and error under `Gates not run locally`.
Any other result of that gate (drift, a real failure) still stops the run.
The epic PR is always human-reviewed and its CI enforces the gate. A no-PR
outcome now keeps the agent's own bounded explanation after the
publication message. Rejected: widening job tokens to sibling repositories
(a credential-scope change, left to the operator), and a per-repository
local-clone fallback (fixes one gate, not the class).

### 2026-10-22 — R032: the runner image carries Node 22 and pnpm

The image took `nodejs npm` from Debian trixie: Node 20, corepack disabled,
no pnpm. The product repositories need Node >=22.12 and the pnpm pinned in
`packageManager`, so their gates could not start in the container. Agents
worked around it by enabling corepack and `pnpm env` under `/tmp` and
`~/.local`, which lived only as long as the container did. The 0.2.19
upgrade recreated it, and both finalize attempts of
example-mail/mail-web#1380 (2026-10-22, jobs 047b2f32 and 8890f28a)
then stopped on `FileNotFoundError: 'pnpm'` without a PR.

Node now comes from nodejs.org at a pinned `NODE_VERSION`, checked against
its `SHASUMS256.txt` like gh, and `corepack enable pnpm` puts a shim on PATH
that fetches each repository's pinned pnpm on first use, without a prompt.
Rejected: a pinned global pnpm (repositories pin their own version), and
NodeSource's apt repository (another signing key and repository to trust
for one binary).

### 2026-10-22 — R033: each repository's toolchain is installed per job

R032 put one Node in the image, which only moves the problem: the next
repository pins Node 24, Node 18, a Python or a Go the image does not carry,
and its gates fail the same way. One image cannot carry every version, and a
multi-gigabyte image would still miss the next pin.

Before an agent spawns, `executor/toolchain.py` reads what the worktree
declares (`mise.toml` `[tools]`, then `.tool-versions`, then `.nvmrc` /
`.node-version` / `package.json` `engines.node`, `.python-version`, `go.mod`
`toolchain` or `go`), installs each with the image's checksum-pinned `mise`
into `<state>/toolchains`, and prepends their `bin` directories to the job's
PATH. The state directory is the mounted volume, so a container recreate
keeps the installs and later jobs reuse them. Node's own corepack is enabled
for the `packageManager` pnpm or yarn. An `engines.node` range takes its upper
bound's major (`>=22.12 <23` is 22); a lower bound alone installs nothing.

The runner parses the declarations itself and passes `mise` only core tools
(node, python, go) at strictly-shaped versions, from the toolchain directory
with `mise`'s config isolated there: the repository's `mise.toml` cannot
reach a plugin, backend, env, hook or task through it. Installs are serialized
by a lock in that directory. Without `mise` (a direct host lacking it), with
nothing declared, or for the setup turn's literal environment (FR-021), PATH
is unchanged; a failed install is logged and the job continues on the image's
tools, where the gate's own error names what is missing. codex and gemini are
`#!/usr/bin/env node` scripts, so the image pins their shebangs to its own
Node; claude is a native binary. Rejected: baking several Node majors and
Pythons into the image (size, and still not every pin), letting `mise` read
the repository's config directly (`mise trust` on agent-controlled files),
and per-job installs under `/tmp` (lost on every recreate, as R032 found).

### 2026-10-22 — R034: analyst faults name their cause; the image carries bubblewrap

Codex 0.162 emits a `configWarning` when its Linux sandbox is unusable, and
the analyst runtime treats any configuration warning as broken isolation. In
the container every Codex analyst run — `epic_human_followups` and retro —
therefore failed `analyst_isolation_failed` before sending evidence:
example-mail/mail-web#1380's follow-ups (job 8ae2acac, 2026-10-22)
did, and the plane could say only "The agent reported
analyst_isolation_failed", because the headline dropped the runtime's
message and the warning text was never kept.

The fault now carries Codex's bounded warning summary, and
`analyst_isolation_failed` headlines return that runtime-owned message. The
image installs Debian's `bubblewrap`, which clears the first warning
("bubblewrap not on PATH"); the second remains: "Codex's Linux sandbox uses
bubblewrap and needs access to create user namespaces", which Docker's
default seccomp profile denies. Granting the container user namespaces, or
accepting that warning where the container itself is the boundary, is a
security decision left to the operator. Rejected: allow-listing warnings by
their prose.

### 2026-10-22 — R035: the container accepts Codex's user-namespace sandbox warning

After R034, the one warning left in the container was Codex's "Linux sandbox
uses bubblewrap and needs access to create user namespaces": Docker's default
seccomp profile denies them, so no image change clears it. The operator chose
(2026-10-22) to accept that warning only where `AUTOP_EXECUTION=container`:
the container is already the isolation boundary, and the analyst stays
tool-free, with every tool request or tool item still aborting the run. The
summary must match exactly and carry no details. Any other warning, and this
one on a direct host, still fails `analyst_isolation_failed`. The accepted
warning is recorded as job activity. Rejected: granting the container user
namespaces (a seccomp change that widens every job, not only the analyst).

### 2026-10-22 — R036: epic finalize always keeps its local run log

A run log (`runs/<cwd>-<ts>.log`) was written only when the agent exited
non-zero, but epic finalize is judged after the run, by the PR lookup. A
finalize that exited 0 without opening a PR left no local trace:
example-mail/mail-web#1351's attempts (2026-10-22) could be diagnosed
only from scattered tool-output captures (Testcontainers found no container
runtime). Finalize now passes `capture_run_dump=True`, like pre-review
(23baf41), and its no-PR outcome names the log.

### 2026-10-22 — R037: a finalize gate that only lacks a container runtime is CI's

The runner container has no container runtime, so a Testcontainers lane
cannot start there (`Could not find a working container runtime strategy`).
Web's `pnpm ac` runs its lanes with `--kill-others-on-fail`, so that one lane
stopped the whole aggregate, and both finalize attempts of
example-mail/mail-web#1351 (2026-10-22, jobs 9096141c and ae706a30)
ended without a PR. The operator approved (2026-10-22) extending R031 to
this case: the agent records such a gate under `Gates not run locally`
(gate, command, error and the CI job that runs it), but only when the
repository's CI workflow runs that gate, and only after the aggregate's
other lanes pass on their own. A test that fails after its containers
started, or a gate CI does not run, still stops the run. The epic PR is
always human-reviewed. This is a stopgap: the general fix (runner-declared
capabilities, a typed `capability_missing` outcome, and a provide-or-leave-
to-CI policy) is proposed in the control repository for review first.
Rejected for now: mounting the host Docker socket (root-equivalent control
of the Colima VM for every job).

### 2026-10-22 — R038: the image carries jq

Web's `bin/setup_functions_vpc.sh` recognizes already-attached services with
`jq`; the image had none, so three VPC setup tests failed in every job and
web#1351's finalize stopped (example-mail/mail-web#1456, job 05761d4a).
`jq` is a staple of repository scripts, so the image installs Debian's. The
same run's other stop, `pnpm build`'s `cpSync` EACCES (web#1455), is Node
22's native recursive-copy path failing on the Colima virtiofs bind mount
(reproduced in the container: a plain recursive `cpSync` fails at the second
directory level, passes with any `filter`, and passes under `/tmp`); it is a
repository-side workaround, recorded on that issue.

### 2026-10-22 — R039: an unpinned self-upgrade never installs an older command

`autop runner setup --upgrade` without `--to-version` upgraded the command
with `uv tool install --force --refresh autop-runner`, unpinned. Right after
a release PyPI's CDN can still serve a simple index without the new version
(seen twice on 2026-10-22), so that command reinstalled 0.2.22 over 0.2.23,
re-executed as 0.2.22 and pinned 0.2.22's image — a silent downgrade the
operator only noticed because `jq` was still missing. The unpinned spec is
now floored at the running version (`autop-runner>=<running>`), and when the
index offers nothing at or above it the upgrade keeps the running command
and continues with its image instead of stopping. A pinned `--to-version`
behaves as before.

### 2026-10-24 — R040: the authoring prompt states the inputs.json shape

Step 6 of the authoring sequence said only "declare every extra file a task
binds to in `inputs.json`". An authoring turn for spec 994 (web#1463–#1467)
invented `{"files": ["research.md", …]}` — no version, bare names and
root-level documents — and every filed story's implement job refused it
(web#1464, `inputs.json must be an object of version and files`). The step
now gives the exact manifest the implement check accepts, the
`contracts/`/`inputs/` placement rule, the hash and size limits, and says to
write no manifest when nothing beyond the three documents is bound. A test
parses the prompt's example with `spec_inputs.parse_manifest`, so the two
cannot drift. The plane now also refuses such a proposal before filing (atc,
same incident).

### 2026-10-28 — R041: a human-only browser check never stops finalize

example-mail/mail-web#1494's third finalize attempt (2026-10-28, job
0b853652) passed lint, typecheck, every test file, the full build and both
Chromium gates, then stopped on the signed-in browser smoke:
`spawnSync docker ENOENT`. That smoke needs the web dev stack (Postgres via
Docker, the auth emulator) and a browser session; the runner container has
no container runtime and no screen, and CI does not run it, so R037's "a
gate CI does not run still stops the run" applied and the plane capped the
epic. The repository's own instructions already say a headless job never
runs the browser smoke or screenshots and records them as pending human;
they named only the implement job, and the finalize prompt said nothing.
The operator approved (2026-10-28) a prompt clause: such a check is listed
under `Pending human verification` (check and command) on the PR, which is
always human-reviewed, and the agent must not start a dev server or stub
sign-in to attempt it. Unit, integration and build gates stay outside the
clause. Stopgap until the declared-gates epic (spec 059) lets a repository
mark such a check human-only.


### 2026-11-04 — R042: a silent wait on a busy background gate is not a stall

example-shop/shop-api#429 (2026-11-03, job 94b31d2e, runner 0.2.26):
Codex started the repository's pytest suite (272–297 s on this runner) in
the background and blocked on it with `tail --pid=76309 -f /dev/null`. The
wait prints nothing by design, so its 300 s shell deadline expired just as
the suite finished, and the run ended as a `phase_stall` hand-off with
`needs-human`. The same shape stopped web#190 (2026-10-19). R030 does not
cover it: Codex itself is idle, blocked on the wait.

A command that is exactly `tail --pid=N -f /dev/null` (either flag order,
`--pid N` too) or `while kill -0 N [2>/dev/null]; do sleep S; done`, alone
or inside a known shell launcher, names process N. At its deadline the
watchdog reads `ps -axo pid=,ppid=,time=` and re-arms for another window
when N's process tree has used more CPU than at the previous deadline (the
first deadline, with no baseline, needs only a live tree that has run). A
hung gate stops using CPU and stalls one window later; a vanished N stalls
at once; the job wall clock bounds everything. N is only read, never
signalled, so it need not be in the agent's process group. Rejected:
exempting such waits from the deadline (a hung gate would hold the worker
for the whole wall clock, the #502 case), re-arming on any progress marker
in the job's output directory (another wrapped command's output would mask
this one, against 8197c16), and a longer stall setting for shop-api (the
next suite to grow past it fails the same way).


### 2026-11-05 — R043: a failing suite's own seam is in scope, and CI verifies a gate the runner cannot run

example-shop/shop-web#316 (2026-11-04, three `ci_fix` attempts, runner
0.2.27): story US32 moved the product's manual Verify.ge fallback onto the
identity API, which the repository's real-stack E2E stack runs flags-off. The
Playwright login setup still drove that fallback, so the setup project failed
and every authenticated spec was skipped. The agent read the trace correctly
(native emulator send 200, then `POST /identity/v1/phone/challenges` 404) and
then stopped as "code/integration failure; repair blocked": it listed server
configuration, weakened assertions, an auth bypass and the legacy endpoint as
its only options, ruled each out, and never considered repairing the suite's
own seam. A person fixed it in seven test files, reading the emulator-issued
code from the Auth emulator's `verificationCodes` endpoint; lint, typecheck
and vitest ran locally and the pushed commit's own E2E check verified it.

Two prompt changes in `ci_fix`. The failing check's own test code is in
scope: when an automated suite drives a path the PR intentionally changed or
retired, repairing the suite through the seams its own environment provides
(stubs, emulators, fixtures) is the fix, with every assertion still proving
the same acceptance criterion through the product's real path, and never by
deleting or skipping the check, weakening an assertion, bypassing auth,
faking a sign-in or reconfiguring the stack around the failure. And a failing
gate the runner cannot execute (container stack, browser, services, missing
credential, or declared CI-only) that no declaration names local is not a
reason to stop without a repair: make every runnable gate green, push, and
let the PR's own check verify; the plane dispatches another repair if it
stays red. The shared contract's human-verification clause now says its bans
are on stand-ins for that step, so an agent no longer reads "no alternative
server configuration" as a ban on touching a suite's environment at all.

Rejected: enabling the identity stack in the E2E override (on the API's
integration branch the identity app is created without its phone services,
so the route would answer 503 regardless); teaching `ci_fix` to re-run the
failing gate locally (the runner has no container runtime or browser, R037
and R041); and a repository-specific prompt append (the next retired test
path in another repository would stop the same way). A declared-gates
`where = "ci"` entry (spec 059) remains the precise long-term statement for
such a gate; this clause covers repositories without a declaration.

### 2026-11-06 — R044: finalize reports reproduced defects instead of fixing them

Control spec 060 records the operator's decision that epic finalize never
fixes a reproduced code defect. Resolving conflicts introduced by merging the
default branch remains finalize work; a defect in this repository or another
repository in the declared release set is written to `.autop/findings.json`
and returned as a validated, redacted, bounded and fingerprinted
`epic_findings` outcome. An environmental stop remains prose and follows the
existing failure path. The runner publishes no release PR for a findings
outcome and preserves local work under the existing attempt-preservation rule.

Rejected: letting finalize repair defects directly (the repair would bypass an
implement/review story), and treating reproduced defects as ordinary no-PR
publication failures (the plane would lose structured evidence and charge the
finalize retry cap).

### 2026-11-10 — R045: external telemetry compares from the initial state (spec 064 US2)

Spec 064 T202 initializes `last_row` to `None` and compares the projected row
after every valid stream event, while S2.3 requires Gemini's leading assistant
`message` to emit no telemetry before its `result`. Those requirements cannot
both hold: the message changes only the result text, so a literal comparison
against `None` would emit an unchanged zero-counter telemetry row and produce
three sink updates instead of the required two.

The loop still declares `last_row` as `None`, but establishes the initial
seven-key state as its comparison baseline immediately before projecting the
first valid dict event. Thus a Codex `thread.started` or Gemini `result` emits
the first real change, ordinary message/command events do not, and a malformed
line still sends nothing. Rejected: literal comparison with `None`, because it
violates S2.3 and the story's “only when it changed” goal; counting the
pre-stream `{model}` update as the baseline, because the spec explicitly keeps
that partial row separate from the loop's full-row comparison.

### 2026-11-10 — R046: undeclared finalize records environment limits (spec 071 US1)

For a repository without declared gates, epic finalize records a gate that
cannot start in this runner under `Gates not run locally` and continues to the
reviewed release PR when a named job in `.github/workflows` runs that gate. The
rule covers a missing tool or interpreter, an unreachable service or database,
no working container runtime, and a credential scope this job lacks. Aggregate
lanes that can run still run separately, and service-dependent skipped tests are
recorded with their count and CI job.

A gate no workflow runs still stops. Any failure after a gate starts—including
assertion, lint, type, drift, or non-zero results on repository files—remains a
finding or stop. Declared-gate prompts and all other flows remain unchanged.
This supersedes the separate R031/R037 exceptions and the undeclared part of
C88; rejected: stopping on every environment limit, because that repeatedly
spends the finalize cap before the reviewed PR and its CI exist.

Spec deviation: T106 and FR-007 say `tests/test_prompts.py` passes unmodified,
but that file freezes the legacy `epic_finalize` prompt by SHA-256 while T101
and T102 require changing that exact prompt. The test's one `epic_finalize`
digest is updated to the new intentional text; the other six prompt digests are
unchanged, preserving the requirement that no other flow's prompt changes.

### 2026-11-16 — R047: spec 077 runner story targets its assigned epic branch

Spec deviation: the pinned plan and tasks describe
`epic/077-pre-review-oversized-files` as a release-set key only and say the
runner story targets `main`. Issue #171, its checked-out tracking ref, and the
job's explicit publication contract instead assign that existing epic branch
as the PR base. This story therefore targets
`epic/077-pre-review-oversized-files`; its US2 implementation scope and wire
contract are otherwise unchanged.

### 2026-11-25 — R048: external guards allow only run-owned scratch pushes

Codex and Gemini command guards keep the existing force-push and
`push origin main` denials unless every push URL Git resolves is a local real
path under the scratch root fixed when the run starts. External runs create a
private scratch directory; authoring reuses the token broker's existing one.
The scope check fails closed on malformed arguments, resolution errors,
non-local URLs, mixed destinations and paths that escape through symlinks.

Rejected: trusting the child process's `TMPDIR`, because the agent can replace
it; allowing every local path, because that would expose repositories outside
the job; and weakening the credential shim, Claude restrictions or `gh` guard,
because none of those prevents test fixtures from reaching their own scratch.

### 2026-11-24 — R049: read repositories require protocol 33

Protocol 32 is already released by v0.2.38 for pinned review specs. Although
the spec 079 integration branch initially reused 32 for `read_repos`, that
would allow a released runner with neither sibling checkout preparation nor
read-repository token routing to claim the new packets. The runner therefore
keeps protocol 32's released meaning and allocates 33 to `READ_REPOS`; the plane
must require 33 for every packet carrying that field (autop-dev/atc#393).

Rejected: raising `PROTOCOL_MIN`, because ordinary older packet shapes remain
compatible; treating checkout code presence as sufficient, because leasing is
decided from the advertised protocol before executor code sees the packet.


### 2026-11-27 — R050: publishing jobs receive their leased mobile devices

Spec 087 US4 intentionally appends its fixed mobile-device paragraph only to
publishing-flow agent runs on a configured mobile runner. The paragraph names
the slot-owned variables and confines the agent to headless background boots,
debug or unsigned artefacts, and no signing or store upload. Review-only flows,
plain runners and all other prompt text remain unchanged. Device preparation
failures remove that platform's variables and become local activity; cleanup
failures are logged without replacing the agent outcome.

Hands-on simulator and emulator verification requires a real configured Mac
and is therefore left as `Visual verification: pending human`; the automated
tests use faked device commands and OS file locks as required by the design.

### 2026-11-29 — R051: the image moves Codex to 0.172.0

Codex 0.162.0 cannot run `gpt-6.2-sol` or `gpt-6.2-astra`: the service
answers `model_not_in_accessible_catalog` for a ChatGPT login, and 0.164.0
does the same. 0.172.0 runs both, so `CODEX_VERSION` moves to it (R010: an
exact pin, in its own commit).

Checked in the 0.2.48 container with 0.172.0 installed beside the pinned
CLI, before the bump:

- `codex exec` with the runner's own arguments, bypass and read-only: the
  `--json` stream carries the same event and item types and the same
  `command_execution` and `usage` keys as 0.162.0.
- `run_codex_analyst` on the app-server, with and without a dynamic tool:
  both complete on `gpt-6.2-astra`, and the tolerated bubblewrap warning
  (R034/R035) is still worded as the runner matches it.
- The read-only shell still cannot start under Docker's default seccomp
  profile, exactly as on 0.162.0; nothing changed there.

Claude Code and Gemini CLI stay where they are. No full Autop job ran on the
new CLI before the release; the first Codex job after the upgrade is that
check.

### 2026-12-01 — R052: content-safety refusal is Codex-specific and not exhaustion

A failed Codex run is classified as `provider_refusal` only when its parsed
terminal `turn.failed` event's own message contains the stable phrase `content
was flagged for possible cybersecurity risk`. Its reportable result and
diagnostics become a fixed single-line explanation; the raw stream remains only
in the local run dump. No Claude or Gemini matcher is inferred without a
demonstrated stable structured signal.

Routing may continue once through configured fallback routes after this
failure, but does not emit `provider_exhausted` or open a quota circuit. A
cheap-tier refusal without a configured fallback returns immediately rather
than spending the full tier. Publishing evidence still fails closed before
fallback. Rejected: matching broad words such as `safety`, `policy`, or
`flagged`, because ordinary runtime diagnostics could produce false fallback;
and treating the refusal as provider exhaustion, because it is not a capacity
condition.

### 2026-12-02 — R053: gate hangs reuse bounded phase-stall evidence

A pytest gate is observed by both independent deadlines: the gate watchdog
keeps the absolute gate cap, while the phase watchdog stops an
`autop-tool-output` invocation after one configured window without progress.
Before an absolute gate-timeout kill, the gate watchdog synchronously asks the
phase watchdog to snapshot the matching wrapper log. The snapshot reuses the
existing `phase_stall_*` and `pytest_test` outcome fields, their redaction, and
their wire bounds; no protocol field or range changes.

The runner includes that receiver-owned diagnostic in the failed pre-review
report. A gate timeout or silent-gate stall also gets one immediate same-flow
repair retry whose prompt contains the diagnostic. This keeps the evidence and
retry on the current fenced lease and works for every configured repair
runtime. Rejected: runner-local memory for a later queued job, because that job
can lease to another runner and tenant-scoped durable orchestration belongs to
the plane.

Gate cleanup walks the receiver-snapshotted PPID tree before killing the agent
process group. A gate descendant remains in scope even after `setsid()` or
`setpgid()`; an unrelated process is absent from that tree and is never
signalled. The group kill remains the fallback when `ps` is unavailable.

### 2026-12-02 — R054: isolated broker parents are not group-writable

Use `2750` for the isolated broker directory and keep `2770` only on its
scratch child. This corrects spec 094 plan §2's `2770` parent mode to preserve
constitution II's credential and execution separation: shared-group agents
can read and traverse the broker and use its `0660` socket, but cannot rename
or replace runner-owned `bin` and `git-core` directories. Rejected: relying
on the shim directories' `0750` modes beneath a group-writable parent,
because replacement permission is controlled by that parent. Shared-account
modes remain unchanged.

### 2026-12-05 — R055: trusted Git configuration stays outside state mounts

For spec 095 US4 / FR-010, replace the plan's state-directory global Git
config with a fresh runner-owned 0700 directory under verified root-owned
`/tmp`, containing a 0600 config. Ignore `TMPDIR` and verify ownership, type
and permissions before using the file. The documented Docker Desktop state
bind mount does not enforce the account boundary, so tightening permissions
on that mount is insufficient. Trust the configured repository root and its
descendants for mounted clones and sibling worktrees, without a global `*`
ownership exception. Refuse `remote.*.uploadpack` and `receivepack` as
executable transport overrides under constitution II, alongside FR-012's
listed executable keys. These are runner-side changes; agent Git semantics
and the wire protocol are unchanged.

### 2026-12-05 — R056: repository refusals survive executor fallbacks

Spec 095 US4 S15 requires a terminal refusal naming the unsafe key, including
when setup inspects a secondary clone. Propagate `UnsafeRepositoryConfig`
through worktree preparation, credential preflight, review, recovery,
preservation, reaping and cleanup to the worker's fixed refusal outcome.
Generic fallback handlers retain their existing behavior for other failures.
A refusal from a live agent's publication callback stops and reaps the child
and returns the existing unsafe-repository run outcome with the detected key,
including when the callback inspected a different checkout. Rejected:
reporting a retryable setup/runtime failure, silently failing open, or only
logging the key, because none fulfills the job outcome contract. No wire
fields, protocol range, provider credential handling or agent Git settings
change.

### 2026-12-05 — R057: comments end before Git continuations; setup scrubs re-exec tokens

For spec 095 FR-012, strip unquoted Git config comments before joining
continuations, preserving quoted comment characters and escaped quotes.
A comment's trailing backslash must never hide the next executable key.
For FR-013, setup discards the self-update credential's environment copy at
entry, before installer detection or preflight. Its existing credential file
remains the enrollment record, and the CLI has already captured an enrollment
token in `Answers`. Rejected: treating an ambient runner token as evidence of
enrollment, or waiting for the later file-only enrollment check to scrub it,
because those respectively bypass setup's artifact contract or leak the token
to Docker children.

### 2026-12-05 — R058: config inspection follows Git line and subsection rules

For spec 095 US4 S15 / FR-012 and constitution II, preserve physical newlines
when decoding repository config and split only on LF, normalizing CRLF as
Git does. Bare CR, vertical tab and Unicode separators cannot introduce a
section boundary. Decode subsection escapes by removing the backslash and
preserving the following character literally, including trailing whitespace;
value escape decoding remains separate. This matches Git's `get_next_char`
and `get_extended_base_var` rules. Rejected: Python's universal newlines,
`splitlines()` and value decoding for subsection names, because each can
conceal an executable key or an external transport from pre-Git inspection.

### 2026-12-05 — R059: Git reads repository configuration for inspection

Follow spec 095 plan §4 and the instruction on runner PR #2, comment
7426924490: replace the handwritten config parser with Git's own reader.
List each existing common/local and worktree config with explicit `--file`,
`--no-includes`, `--null` and `--list`, under `runner_git_env`, from the
runner-private config directory outside the checkout. Capture bytes so value
newlines remain intact; split only Git's NUL record and first LF key/value
delimiters. Keep the unsafe-key policy and exact standard LFS allowance.
Unlistable files, timeouts, invalid output and decode failures refuse with
the fixed inspection-failed reason, without exposing Git's error output.

This supersedes the parser implementations recorded in R057/R058, retaining
their comment, physical-newline and subsection-escape refusal regressions
against the Git reader. S15's no-Git assertion now excludes only this hardened
read-only listing; the requested repository command must never start after
a refusal. Existing offline Git fixtures exercise actual parsing, as required
by this review; subprocess fakes cover the command/environment contract,
listing failures and executor refusal propagation. No network or provider
CLI is involved. Rejected: continuing to duplicate Git's syntax in Python,
or using implicit config scopes that could follow untrusted includes.

### 2026-12-05 — R060: inspect exact metadata paths; keep manual credentials off mounts

For spec 095 FR-012, metadata pointers trim only trailing CR/LF, matching
Git's `read_gitfile_raw` and `get_common_dir_noenv` in
[setup.c](https://github.com/git/git/blob/master/setup.c). The exact `gitdir: `
prefix is required; spaces and tabs in either pointer remain path characters.
Refuse paths without a `.git` marker as unsupported rather than letting Git
discover an uninspected ancestor or bare repository. Missing config files
inside supported metadata remain allowed as the spec requires. Rejected:
whitespace normalization or treating absent metadata as safe. Runtime sessions
remember whether their cwd was a checkout before the agent starts, so removing
its marker still refuses. Analyst/setup sessions that start in non-repository
scratch keep their existing outcomes; a newly created checkout is inspected,
and any subsequent runner Git command still requires strict inspection.
Existing flow integration tests and a scratch-versus-Git regression cover
this distinction.

For FR-015, manual enrollment runs on the host and accepts `--runner-env-file`
to use setup's private environment-file writer. Both the JSON credential and
Docker env file live in `runner-host/`, outside bind mounts; checked-in Compose
requires the latter after the agent env file. The manual installation guide
includes setup's migration path for existing mounted credentials. Rejected:
container enrollment into mounted state, because Docker Desktop's bind mounts
do not enforce the distinct accounts' file permissions. Regression coverage
checks enrollment, file modes, Compose wiring and runtime token consumption
with fake plane calls; no live enrollment or account switch is performed.

### 2026-12-05 — R061: require discoverable metadata and contain runner Git to its checkout

For spec 095 US4 / FR-012, accepting inspected config also requires the
metadata signatures used by Git's `is_git_directory` / `validate_headref`:
searchable common `objects` and `refs` directories and a valid worktree HEAD.
Read HEAD as bounded bytes; accept symbolic refs, detached object ids and
legacy refs/ symlinks. Invalid or empty metadata refuses before the requested
repository command, including a decoy `.git` inside a bare repository or
below an ancestor checkout. Missing config remains allowed in valid metadata.
Rejected: treating a directory's existence as sufficient, because Git can
skip it and discover configuration that was never inspected. See
[Git discovery](https://github.com/git/git/blob/master/setup.c).

Runner command-scope config disables `submodule.recurse`,
`fetch.recurseSubmodules` and `push.recurseSubmodules`; parent inspection
cannot vouch for populated submodules. Git fetch's recursion-off state skips
the submodule fetch phase, including per-submodule settings and multi-remote
fetches. Rejected: recursively inspecting every submodule, which would expand
the runner's checkout scope and require traversing another mutable graph.
See [Git fetch](https://git-scm.com/docs/git-fetch).

Refuse `gpg.ssh.defaultKeyCommand` in both local and worktree config under
constitution II / US4's execution boundary, just like the existing signing
program overrides. It executes when SSH signing has no explicit signing key.
See [Git signing configuration](https://git-scm.com/docs/git-config#Documentation/git-config.txt-gpgsshdefaultKeyCommand).
The new offline Git regressions use disposable repositories and marker
programs, cover invalid discovery signatures and valid missing-config layouts,
and prove recursive fetch and SSH key lookup cannot execute through runner
entry points. Existing synthetic checkout fixtures now carry valid discovery
signatures; they still stub repository commands. No network or provider CLI
is used by these regressions, following R059's real-Git testing exception.

### 2026-12-05 — R062: bind runner Git to inspected metadata and disable signing

For spec 095 US4 / FR-010–FR-012 and PR #2 comment 7429513263, append
`commit.gpgSign=false`, `tag.gpgSign=false` and
`tag.forceSignAnnotated=false` at command scope alongside R061's recursion
overrides (`submodule.recurse`, `fetch.recurseSubmodules`,
`push.recurseSubmodules`). Runner preservation and publication do not need
signing or recursive submodule operations. Retain executable-key inspection,
including `gpg.ssh.defaultKeyCommand`, but do not depend on its completeness
to disable these features. Ordinary agent Git retains its configuration.

Repository inspection now returns the canonical common and worktree Git
directories it inspected. `runner_repository_env` binds the subsequent
runner command to those exact directories and the requested checkout with
absolute `GIT_COMMON_DIR`, `GIT_DIR` and `GIT_WORK_TREE`. Invalid layouts
still receive the fixed inspection refusal. Explicit locations also prevent
Git from falling back to bare/ancestor discovery if a discovery signature
check misses a case; changed pointer files cannot select another repository,
and `core.worktree` cannot redirect the command. These command environments
are neither cached nor passed through the scrub again. Apply this at the
Git subprocess boundaries for job Git, prepare, read repositories, discovery,
verdict inspection and skills; repository-free clone commands keep their
hardened unbound environment.

Rejected: resolving `.git` again after checking, trusting only handwritten
discovery-signature checks, or adding signing keys to the denylist one at a
time. This pins repository selection, not an immutable filesystem snapshot;
it does not claim to lock every config file against concurrent writes.
Offline regressions retain all three R061 findings and cover signing despite
bypassed inspection, changed gitdir/commondir/symlink pointers, work-tree
config redirection, linked-worktree lifecycle, each runner entry point and
the unchanged agent environment. No network or provider CLI is involved.

### 2026-12-05 — R063: refuse helper overrides, LFS programs and populated status submodules

For spec 095 US4 / FR-012 and PR #2 review 6199942897, reject every
`remote.*.vcs` override: it selects a helper executable, including relative
paths, and is not needed for the runner's ordinary Git remotes. Reject
`lfs.extension.*.clean`, `lfs.extension.*.smudge`,
`lfs.customtransfer.*.path` and `lfs.standalonetransferagent` in local and
worktree config. Standard `filter.lfs.*` entries remain allowed (S16);
their exception does not extend to checkout-selected extension or transfer
programs. See [Git helper selection](https://git-scm.com/docs/git-config#Documentation/git-config.txt-remotenamevcs)
and [Git LFS configuration](https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-config.adoc).

Before runner status calls, enumerate gitlinks with `git ls-files --stage -z`
using the already inspected, bound parent environment. This index-only read
does not enter children or run content filters. Refuse any gitlink whose
directory is populated (or a symlink) with the fixed unsafe-configuration
reason `populated submodule`; a failed index inspection also refuses. Cover
job Git, prepare/read-repository wrappers and skill-install status. Do not rely on `.gitmodules`, which
can be removed while the index still contains gitlinks. Unpopulated gitlinks
and ordinary parent dirty detection continue to work.

This deliberately refuses even clean populated submodules until recursive
inspection can bind every child Git would enter. Rejected: changing status
to ignore submodules, which would hide dirty work before reuse or cleanup;
R061's recursion defaults do not override explicit status inspection. See
[Git status semantics](https://git-scm.com/docs/git-status#Documentation/git-status.txt---ignore-submoduleswhen).
Offline regressions demonstrate helper and child-filter markers before the
fix boundary and their absence through runner entry points, test LFS refusal
before Git starts without depending on an installed LFS binary, and retain
dirty-worktree and standard-LFS coverage. No agent environment, protocol or
deployment change; no core flow is ported by this revision.

### 2026-12-05 — R064: refuse checkout-configured alternate-ref commands

For spec 095 US4 / constitution II and PR #2 review 6202740365, refuse
`core.alternateRefsCommand` in local and worktree configuration. Fetch can
execute this command when an object alternate is present, even with all
runner command-scope hardening overrides. Use the existing refusal before
repository commands, reporting only the key. Rejected: relying on the
environment overrides alone, which do not disable alternate-ref commands.
See [Git alternate-ref configuration](https://git-scm.com/docs/git-config#Documentation/git-config.txt-corealternateRefsCommand).

Offline fetch and dry-run fetch regressions cover both config files: the
marker executes without inspection, then the runner refuses before fetch
starts and leaves the marker absent. No core flow is ported by this revision.

### 2026-12-05 — R065: refuse configured hooks and local transports; keep submodule diffs short

For spec 095 US4 / constitution II / FR-010 and PR #2 review 6203015973,
refuse `hook.*.command` and `gc.recentObjectsHook` in local and worktree
config before runner repository commands. Configured hooks do not depend on
`core.hooksPath`, and fetch's automatic maintenance can execute the recent
objects hook while collecting unreachable objects. Refusals name only the
key. See [Git hook configuration](https://git-scm.com/docs/git-config#Documentation/git-config.txt-hookfriendly-namecommand)
and [recent-object hooks](https://git-scm.com/docs/git-config#Documentation/git-config.txt-gcrecentObjectsHook).

Set `protocol.file.allow=never` at runner command scope. Git refuses local
paths and file URLs after remote/push-URL selection and URL rewriting, and
also refuses explicit local command destinations. Its local transport
launcher otherwise drops command-scope config before executing receive-pack,
allowing destination hooks to run as the runner. Rejected: inspecting every
local destination and its mutable hooks/config; runner publication targets
network remotes. This intentionally disallows runner-local clone/fetch/push,
including local skill sources; ordinary agent Git remains unchanged.
See [Git transport launcher](https://github.com/git/git/blob/v2.47.3/connect.c#L1373).

Set `diff.submodule=short` at runner command scope. An inline submodule diff
starts child Git without the parent's `--no-ext-diff --no-textconv` flags.
The child can survive in an ignored directory after its gitlink is deleted,
so the current-index status guard is insufficient. Short diffs retain the
gitlink change and object ids without entering the child. Rejected: expanding
status's index inspection into traversal of every historical child checkout.
See [Git submodule diff](https://github.com/git/git/blob/master/submodule.c#L632).

Offline marker tests cover both config scopes, pre-commit/post-checkout
configured hooks, fetch-triggered collection, local push transports including
rewrites, and deleted gitlinks with external/textconv child programs. Older
Git versions without configured hooks still test unconditional key refusal.
Existing local Git fixtures testing flows, skills, recursion and metadata
binding explicitly opt into disposable local transports only in those tests.
Their protocol whitelist survives credential-shim children and excludes
network transports; new transport regressions exercise the unmodified
runner policy. No network,
provider CLI, agent-environment or protocol change. No core flow is ported.

### 2026-12-05 — R066: allowlist runner repository config and network transports

For spec 095 US4 / FR-010–FR-012 and PR #2 comment 7438042631, supersede
R065's incremental refused-key list with an explicit allowlist. FR-012 is a
minimum; unknown keys, including unknown variables in otherwise accepted
sections, refuse with only the key and never its value. Continue using Git's
explicit-file, no-includes, NUL-delimited reader for both local and worktree
config. Subsection names may contain dots; only their final variable is
matched. Exact standard LFS filter values remain the sole executable-config
exception. All aliases, includes, URL rewrites and protocol settings refuse.

Accepted keys (case insensitive, as in the previous inspection):

- Repository layout and inert core preferences: `core.repositoryformatversion`,
  `core.filemode`, `core.bare`, `core.logallrefupdates`, `core.ignorecase`,
  `core.precomposeunicode`, `core.symlinks`, `core.worktree`,
  `core.sharedrepository`, `core.autocrlf`, `core.eol`, `core.safecrlf`,
  `core.quotepath`, `core.whitespace`, `core.abbrev`, `core.compression`,
  `core.bigfilethreshold`, `core.untrackedcache`, `core.sparsecheckout`,
  `core.sparsecheckoutcone`, `core.description`; `extensions.worktreeconfig`,
  `extensions.objectformat`, `extensions.refstorage`, `extensions.partialclone`.
- Identity and branch preferences: `user.name`, `user.email`, `user.useconfigonly`,
  `user.signingkey`, `init.defaultbranch`, `branch.autosetupmerge`,
  `branch.autosetuprebase`, `branch.sort`; `branch.<name>.{remote,merge,pushremote,
  rebase,description}`.
- Remotes: `remote.<name>.{url,pushurl,fetch,push,mirror,tagopt,prune,prunetags,
  promisor,partialclonefilter}`. Helper-form URL values (`<helper>::...`) refuse,
  including helper names that match an allowed protocol. URL values otherwise
  pass inspection; Git enforces transport policy when connecting.
- Fetch/pull/push: `remote.pushdefault`, `fetch.prune`, `fetch.prunetags`, `fetch.recursesubmodules`,
  `pull.rebase`, `pull.ff`, `push.default`, `push.autosetupremote`,
  `push.recursesubmodules`.
- Signing and cleanup preferences: `commit.gpgsign`, `commit.cleanup`,
  `tag.gpgsign`, `tag.forcesignannotated`, `gpg.format`. Runner command-scope
  overrides keep signing disabled regardless of these values.
- Diff/status/color: `diff.submodule`, `diff.ignoresubmodules`, `diff.algorithm`,
  `diff.renames`, `diff.renamelimit`, `diff.context`, `diff.mnemonicprefix`,
  `diff.noprefix`, `diff.colormoved`, `status.showuntrackedfiles`, `status.branch`,
  `status.short`, `status.relativepaths`, `color.ui`, `color.diff`, `color.status`,
  `color.branch`.
- Submodules: `submodule.recurse`, `submodule.active`,
  `submodule.<name>.{url,active,fetchrecursesubmodules,ignore}`. Recursion remains
  disabled at command scope; populated submodules still refuse before status.
- Maintenance preferences: `gc.auto`, `gc.autopacklimit`, `gc.autodetach`,
  `gc.cruftpacks`, `maintenance.auto`, `maintenance.autodetach`,
  `maintenance.strategy`, `maintenance.gc.enabled`. Automatic maintenance is
  disabled at command scope, including older auto-gc paths.
- LFS: `lfs.repositoryformatversion`; `filter.lfs.clean=git-lfs clean -- %f`,
  `filter.lfs.smudge=git-lfs smudge -- %f`,
  `filter.lfs.process=git-lfs filter-process`, `filter.lfs.required=true`.

Set `GIT_ALLOW_PROTOCOL=https:ssh` in every runner Git environment, replacing
inherited values. Git enforces this after URL rewriting and for explicit
command destinations. No production local-transport exception is needed;
tests of unrelated behavior retain their test-only offline environment patch.
Transport regressions use the unchanged production rule. See
[Git's protocol allowlist](https://git-scm.com/docs/git#Documentation/git.txt-GITALLOWPROTOCOL).

Keep `diff.submodule=short` and add `diff.ignoreSubmodules=dirty` at command
scope: ignore child worktree dirt without hiding committed/staged gitlink
changes. This also covers retained, ignored child checkouts after the gitlink
has been removed from the index. Status's explicit inspection and refusal
remain intact. See [Git diff submodule settings](https://git-scm.com/docs/git-config#Documentation/git-config.txt-diffignoreSubmodules).

Set `maintenance.auto=false` and `gc.auto=0` at command scope so runner fetch
cannot launch automatic collection even when inspection is bypassed. The
existing recent-objects-hook regression now proves both pre-command refusal
and maintenance suppression before re-enabling collection for its positive
marker probe. See [Git automatic maintenance](https://git-scm.com/docs/git-config#Documentation/git-config.txt-maintenanceauto).

Rejected: adding individual executable keys as reviews discover them, a
configurable production file-transport exemption for tests, and ignoring all
submodule changes (which would lose review evidence). Retain every earlier
regression; add unknown-key/subsection refusal, fresh clone + tracking worktree
compatibility with/without standard LFS config, explicit forbidden transports,
helper-form URLs, and dirty-child diff marker tests. LFS compatibility uses
standard written config without requiring an installed binary or network.
No core flow is ported, agent configuration changed, or wire protocol changed.

### 2026-12-05 — R067: harden Codex audit dynamic Git reads

For spec 095 US4 / FR-010–FR-012 and PR #2 review 6203692249, route the
runner-owned Codex audit Git subprocess through `runner_repository_env`.
After the existing read-only guard admits a command, resolve its optional
leading `-C` relative to the audit scratch (or use scratch when omitted),
inspect that checkout, and bind Git to the inspected metadata. Preserve the
private global configuration, system-config suppression, credential scrub,
transport policy and all command-scope hardening. Non-Git audit reads and the
analyst environment remain unchanged.

Let unsafe-repository refusals propagate to the worker's fixed key-only job
outcome. Rejected: relying only on the command guard's fsmonitor/log overrides
or inspecting the scratch directory when `-C` selects a different checkout.
Regression coverage includes relative, absolute, quoted, symlink and omitted
`-C` paths; ordinary and linked checkouts; local/worktree config refusals;
missing metadata; and propagation through the Codex tool call to job failure.
Retain the earlier executable-marker probes for the Claude command guard
alongside the stricter runner-account refusal assertions. No core flow is
ported and no protocol or provider credential handling changes.

### 2026-12-05 — R068: inventory and guard every Git launch surface

For spec 095 US4 and PR #2 instruction 7439846544, retain R067's audit-tool
fix and record all direct Git entry points, callbacks, mixed-account shims,
agent tools/hooks and generated shell in `docs/runner-git-launches.md`.
Runner Git uses inspection and binding; fresh clones and the explicit-file
inspection/exec-path bootstrap use hardened environments without recursive
checkout inspection. Agent-owned Git retains its spec exemption. The
one-off root ownership migration is explicitly outside runner-account job
scope, and is pinned in the inventory rather than silently omitted.

Close the shared `gitops.sh` fallback: omitted cwd must still inspect the
current checkout; resolve successive `-C` paths before inspection, recognize
absolute Git executables, and refuse unsupported global options which could
replace the inspected paths or hardening. Existing executor callers use no
other global options. Rejecting them is preferable to partially parsing
Git's global option/config surface.

The inventory also found setup's agent-authored verification shell running
under the runner account. Start it through the existing registered agent
session helper with `Isolation.child_kwargs`, and signal/clean up as that
account. Its own Git is then agent Git, as intended by the spec; shared mode
retains the existing explicit shared/direct-host semantics. Session admission
precedes shell execution and the broker forgets the session after cleanup.
Rejected: trying to recognize/sanitize Git inside arbitrary shell commands,
or globally hardening agent Git and changing its hooks/configuration.

A closed source inventory pins whole ASTs of process-capable modules and
shell/template bytes, with a reason per entry. New aliases, injected
callbacks, exec paths, scripts and changes to existing dynamic wrappers fail
until reviewed; mutation regressions prove the detector and behavior tests
cover cwd selection/refusal and shell ownership/cleanup. This conservative
tripwire intentionally requires review of some non-Git edits. It is not a
static proof against obfuscated/dynamically loaded code. Rejected: a grep
for literal subprocess Git argv or a blanket exemption of hook/tool files,
which would miss the audit-tools class again. No core function is ported,
protocol changes or agent Git configuration changes are introduced.

### 2026-12-05 — R069: refuse audit inline-submodule overrides

For spec 095 US4 / FR-012 and PR #2 review 6203993569, the shared audit
command guard refuses `--submodule` and every abbreviation using its existing
long-option refusal policy. An inline diff overrides `diff.submodule=short`
and can enter an uninspected child checkout even after its gitlink was deleted;
the parent's `--no-ext-diff --no-textconv` do not protect child diff programs.
Reject all explicit submodule-format options, including bare/separate-value
forms, rather than duplicating Git's option/value parser or recursively
inspecting children. Ordinary audit patches retain short gitlink evidence.

Marker regressions through `AuditTools` cover `show` and `log -p`, child local
and worktree config, and external-diff/textconv programs. Positive probes
demonstrate execution with the override; guarded calls refuse before launch,
and admitted patches preserve the deleted gitlink's object ID without running
the marker. Update the reviewed guard fingerprint and launch inventory.
No core flow is ported and no protocol or provider credential handling changes.

### 2026-12-05 — R070: explicit audit Git option grammars

For instruction 7441022921 on PR #2, spec 095 US4 / FR-012, replace the
shared Claude/Codex audit guard's option denylist with an explicit allowlist
per admitted subcommand (`log`, `show`, `ls-files`). The last two reviews
showed that individual refusals leave other ways to enter uninspected child
repositories. Unknown options now fail closed with the existing fixed
`REASON` response, without echoing their values. Git never gets to resolve an
abbreviation, short-option bundle or newly introduced option. No permitted
option recurses into submodules, selects another repository, writes a file,
or enables a configured program. Keep the existing pinned defaults and
scratch-confined, single leading `-C` grammar. The runner's inspection and
metadata binding remain unchanged.

The explicit tables in `tools/audit_bash_guard.py` are the supported grammar:

- History flags cover patches, raw/stat/name output, ordinary merge diffs,
  inert formatting switches and explicit protection-preserving switches.
  `log` additionally allows reference/history traversal and search flags;
  `show` does not inherit those log-only flags.
- Long value options require `--name=value`: numeric max-count, skip, context
  and abbreviation; diff-filter letters; enumerated date modes; named builtin
  pretty formats or an explicit inert-placeholder grammar. Unknown format
  placeholders and configured pretty aliases refuse. Log alone admits
  author/committer/grep and since/until/after/before text values.
- Short value options require `-n <count>`, `-U <context>`, `-S <text>` or
  `-G <pattern>`. Numeric `-<count>`, `-n<count>` and `-U<context>` are explicit
  single-value forms, not bundles. Values cannot consume a following flag.
- `ls-files` admits cached/stage/deleted/other/ignored/unmerged/killed
  listings, status tags, NUL/eol/full-name output, error-unmatch,
  deduplication, standard exclusions and numeric `--abbrev=<n>` only.
- Revisions, ranges and revision:path operands remain available. After an
  explicit `--`, arguments are pathspecs, including filenames starting with
  `-`; they cannot become options. Existing shell-operator and glob refusal
  remains in force.

Reject other harmless spellings too, including combined flags, alternate
value forms and unused optional-value variants. Add future options only after
reviewing their behavior; do not broaden the parser to mirror Git. This
intentional compatibility restriction replaces the open-ended option policy
in R020/R069 while preserving the audit's normal reads.

Offline marker regressions exercise the reported recursive listing path:
an uninspected child's sparse index references a missing tree, and its local
or worktree SSH command is an executable marker that exits without networking.
The unguarded positive probe runs the marker under the parent's hardened
environment; all recursive option prefixes and value forms refuse through
`AuditTools` before launch. Admitted parent listings retain gitlink evidence
without touching the marker. Unknown-option and malformed-value regressions
also assert the fixed refusal and no launch; positive real-Git tests retain
listing, patch, revision, pickaxe and format behavior. Earlier child-diff and
configured-program marker regressions remain intact. Refresh the reviewed
guard fingerprint and launch inventory. No core flow is ported; no protocol,
provider credential or deployment behavior changes.

### 2026-12-12 — R071: use Codex's native review argument grammar

For spec 101 US4 S1 / FR-010 and FR-012, and PR #17 review 6309237490,
build native `codex review --base` with supported `-c` overrides for the
model, reasoning effort, `sandbox_mode="read-only"` and
`approval_policy="never"`. Codex CLI 0.174.0's `review --help` has no
`--sandbox`, `--model`, `--color` or `--ignore-user-config` options. The
[CLI reference](https://developers.openai.com/codex/cli/reference/#codex-review)
also separates review and exec options. The unsupported flags caused an
argument error before reviewing and silently selected the custom fallback.

Read-only mode, disabled approvals, disabled login shells and disabled shell
snapshots are appended after route overrides so those settings cannot replace
the review guards. Native review loads the CLI's normal configuration;
there is no supported ignore-user-config flag for it. The runner neither
reads nor rewrites that configuration or any provider credential. Reject
dropping the sandbox restriction or moving unsupported flags before `review`.
Keep the existing guarded PATH, detached checkout and supervised process
boundary. Other flows' argv and fallback behavior are unchanged.

The fake Codex CLI now rejects unsupported review arguments, parses TOML
overrides and checks the effective isolation settings. The US4 S1 regression
also runs that fake through the executor and verifies `two_run` and findings
in the custom review, for medium and max-to-xhigh effort. Refresh only the
reviewed external-runtime inventory entry. Flag this provider execution
change for givip in the PR. No core function is ported or protocol changed.

### 2026-12-12 — R072: accept legacy pre-review packets during runner-first rollout

For spec 101 FR-005 / US1 S6 and PR #18 review 6309524177, discard the
pre-review route's cheap tier at the executor boundary, including when the
built-in is disabled. ATC main at
`4a5c3d4f3177e4ae71fcaa3eeefa6435be2f0ad9` still sends that tier until the
plane releases. Keep the full tier and fallback chain unchanged; otherwise a
successful cheap run is absent from the built-in engine-selection chain and
raises ValueError. Other flows and the repair route keep their routing.

For the same review and FR-009 / FR-012, expose the freshly staged pre-review
spec to the separate agent account through the shared isolation group:
directories are 0750 and files 0640, owned by the runner. Include the
TemporaryDirectory root and `.autop` ancestors, opening the root last. The
agent can read and traverse but cannot write, replace or delete spec inputs;
the runner retains cleanup access. Shared-account permissions, common spec
installation and `pr_review` are unchanged. Regression coverage checks full
and fallback engine selection with legacy packets, the emergency switch,
nested spec permissions and cleanup. No core function is ported or protocol
changed.

### 2026-12-14 — R073: final feature review adds a blast-radius pass

For spec 102 US1 and issue #22, intentionally diverge the final feature-review
prompt from the Autopilot core: after its spec check, the reviewer independently
searches other writers, readers and callers, grades production hazards even when
the spec mandates them, judges Notes and self-review claims, and records the pass
on `BLAST-RADIUS:` lines. Scoped re-reviews apply that pass to the meaning changed
by the reviewed range. Feature results retain every chunk's record and add a
not-recorded line when the reviewer supplied none without changing the verdict.

The final-review prompt diverges because this is the review stage that has the
checkout and declared read-only repositories needed to trace changed meanings
through every consumer, and a spec-only review could otherwise approve a
production hazard mandated by the spec. Reject keeping the core prompt unchanged
and relying on its spec check or the coder's Notes: neither requires an explicit
correctness conclusion for each other writer, reader and caller or records unread
consumers for the published review.

Pre-review, promotion review and the shared rubric remain byte-identical. No
provider credential, protocol or version behavior changes.

### 2026-12-31 — R074: bound solo clone access to the job's repository

For spec 106 US7, allow the inert `autop.repo` key in the solo Git config
inspection allowlist (R066). Discovery reads the local key for inventory.
Jobs verify the absolute origin path against `repo.git_dir` before using the
clone. The marker alone can survive a change to the origin. A solo project
audit or read-repository checkout needs a plane-named directory for each clone,
so those paths refuse under this story's single-directory envelope. Setup and
authoring use the verified control clone and omit secondary clones in solo.

### 2026-12-31 — Solo implement hands publication to the runner (spec 106 US11)

- The agent reads the task and conversation in the evidence block or in an
  excluded scratch file named there when they exceed the prompt budget. It records
  assumptions in `DECISIONS.md` and puts spec deviations, open questions, and
  external prerequisites in the draft description. Issue comments, human-task filing,
  dependency and label edits, and an operator reply channel are outside US11.
  The runner still checks existing holds before publishing.
- After an agent run, the runner requires a clean checkout and confirms its
  HEAD on the remote task branch before opening or accepting a draft. Solo skips
  the cloud receiver's automatic push, timeout draft and preservation push so an
  unpushed run cannot become published work. The local checkout remains available
  for recovery.
- The description parser keeps the bounded scratch-file read and checks for the
  assigned task's closing reference. Solo preserves a valid description whose
  summary exceeds 2,048 bytes so deviations and open questions reach the draft.
  For missing or invalid scratch input the runner uses the task title and a plain
  closing line.

### 2027-01-02 — R075: accept the key Git writes into shared clones

Allow the inert `receive.denynonfastforwards` key in the Git config inspection
allowlist (R066). With a separate agent account the runner clones under
`core.sharedRepository=group`, and Git then records
`receive.denyNonFastforwards=true` in the new repository. The runner refused
its own clone, so `prepare_repo` could not finish. The key only makes a
repository refuse non-fast-forward pushes it receives; it names no program,
path or URL.
