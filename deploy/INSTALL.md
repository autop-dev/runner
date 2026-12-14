# Installing the Autop runner

Already have a runner on this machine? Follow
[Install another runner on the same machine](../docs/multiple-runners.md)
to keep the additional instance's credentials, clones, and container identity
separate. A different `--home` alone does not isolate every credential.

The runner dials **out** to `https://api.autop.dev` (HTTPS only; nothing
listens), claims jobs for your workspace, and runs them with the coding-agent
CLI you already use. Two install modes:

| Mode | When | Confinement |
|---|---|---|
| **Container** (default, FR-026) | always, unless you have a reason not to | the agent sees only the directories you mount |
| **Direct host** (opt-in) | a machine where containers are not possible | only Autop's hooks and command guards; the agent can read whatever your user can |

Agents run with permission prompts skipped (as in the Autopilot core,
`--dangerously-skip-permissions`, guarded by hooks and PATH shims). Provider
terms expect such runs to be sandboxed, which is why the container is the
default and `autop runner run` refuses to start unless `AUTOP_EXECUTION` is
declared (`container` in the image; `direct-host` only by your explicit
choice).

What never happens in either mode: the runner never reads, copies, or proxies
your agent login (D34); no GitHub token, App key or provider key is baked into
an image or written to the runner's config; publishing uses a short-lived
per-job token fetched from Autop under the job's lease (D-A).

## Security boundary

Container mode is the isolated option. Setup and the checked-in example compose
file use separate OS accounts for the
runner process and agent CLIs. The runner account owns the runner credential
and private process state; the agent account reaches only the shared-group job
socket, clones, and worktrees. The credential lives in a host-only environment
file kept off bind mounts.

Direct-host mode uses a shared account. Agent CLIs have everything the host
user can read, and Autop's hooks and command guards are not an OS account
boundary. Docker Desktop bind-mounted directories do not enforce per-account
permissions, so they are not used for the private side of the container
boundary: the runner credential and private state remain off bind mounts.

## 1. Install

```sh
curl -fsSL https://autop.dev/install.sh | sh
```

The script only checks the machine is plausible (macOS or Linux, arm64 or
x86_64, not root, `curl` present), installs the `autop-runner` package from
PyPI (`uv tool install` → `pipx install` → a private `~/.autop/venv` with a
shim at `~/.local/bin/autop`), and hands off to `autop runner setup --url
https://api.autop.dev`, which does everything else. If you would rather read
it first: `curl -fsSL https://autop.dev/install.sh | less`, then run the same
line, or download and `sh install.sh`.

The wizard (`autop runner setup`) asks only what it cannot answer for itself,
in this order:

1. **Preflight** — platform, not root, and either Docker with Compose ≥ 2.24
   and a reachable daemon (container mode) or `git`/`gh` (direct host). In
   container mode the `Checked:` line names the engine `docker` talks to
   (`DOCKER_HOST`, else the current context, plus `docker info`): Docker
   Desktop *version*, Colima (profile *name*), OrbStack, Rancher Desktop or
   Docker Engine (rootless / snap), and says when `DOCKER_HOST` overrides the
   context. Podman's Docker emulation is refused, and a socket that refuses
   your user names the fix (`sudo usermod -aG docker $USER`, then log in
   again). A missing prerequisite exits **3** before anything is written; an
   existing install turns the run into a reconfigure. When no engine answers,
   the wizard offers (at a terminal, or with `--yes --install-engine`; never
   under `--yes` alone, which exits 3 naming the flag): on macOS with Docker
   Desktop installed, to start it (`open -a Docker`, waiting up to 120 s); on
   macOS with Homebrew, to install Colima (open source, installed with
   Homebrew) — `brew install colima docker docker-compose`, a link of
   `$(brew --prefix)/opt/docker-compose/bin/docker-compose` into
   `~/.docker/cli-plugins/`, and `colima start -p default --mount <home>:w`
   with `--cpu`/`--memory` for one job (resized later on consent) and
   `--vm-type vz --mount-type virtiofs` on macOS 13+ (an existing Colima
   profile keeps its mounts and VM type, adds the root and is never sized
   smaller; one whose `colima.yaml` setup cannot read exactly is left
   untouched, with the commands to finish printed) — then checks again and
   continues (the login autostart is offered at the end). Without Homebrew, or
   on Linux, it prints the exact commands (Docker's apt repository on
   Debian/Ubuntu, `dnf` on Fedora/RHEL, then `sudo usermod -aG docker $USER`,
   `sudo systemctl enable --now docker` and a re-login) and exits 3: the
   wizard never runs `sudo`. A failed install step prints its cause and the
   commands to finish by hand, and exits 3.
2. **Clones directory** (container mode; default `<home>/repos`, i.e.
   `~/autop/repos`), written to `runner.json` as `repos_dir`; the wizard
   creates it, empty, if it does not exist yet. Nothing is cloned here: once
   the runner registers, the plane queues a `prepare_repo` job for every
   policy repository it lacks and the runner clones it into that directory
   under the job's own token. Watch *Jobs* in the console; a failed clone
   shows its reason there. (Direct host asks this after step 4.)
3. **The image, then the root probe** (container mode) — the image is pulled
   (or built with `--build`) and pinned, then a throwaway container of that
   image (`docker run --rm --pull never`, as your uid with group 0, only
   `<home>/runner` and the clones directory mounted, no token, no
   environment) reads a random 0600 marker the wizard placed in each
   directory and writes a file back that the wizard then finds on the host
   owned by you. Every marker is removed afterwards. If the engine
   cannot see, read or write a directory the run exits **3** naming the
   directory, the engine and its fix — Docker Desktop: add it under Settings
   → Resources → File sharing, or `--home` under `/Users`; Colima:
   `colima start --mount <home>:w` (keeping the profile's other mounts) or
   `--home` inside a writable mount, plus `colima ssh -- sudo rm -rf <path>`
   for a phantom directory an earlier failed bind left in the VM — only after
   `colima ssh -- ls -la <path>` shows it root-owned and without your files
   (printed, never run); Rancher Desktop: its shared directories; snap
   Docker: its home confinement. Until the probe passes, no configuration
   file is written and the token is not asked for; only the root's
   directories exist.
4. **Enrollment token** at a hidden prompt (console → Runners → *Create
   runner* → Enroll; single-use, expires in 24 h). `AUTOP_ENROLL_TOKEN` or
   `--token-stdin` work non-interactively. Then the runner's identity — name,
   allowed repositories, runtimes, jobs at a time — is read from the plane
   with that token (the token is not consumed by this read). Against an
   older plane that has no such route, it falls back to asking for name,
   repositories and runtimes by hand.
5. **Agent environment** — keeps an existing `~/.config/autop/agent.env`
   (checking its file mode and variable *names* only) or creates it empty,
   0600. Setup makes no provider API calls and asks for no provider sign-in.
   A missing login or exhausted subscription does not block installation or
   upgrades. The running worker reports provider availability; use
   `autop agent auth <provider>` when sign-in is needed or `autop agent status`
   to request a live check explicitly (below).
6. **Execution mode** — container unless you pass `--execution direct-host`,
   which prints the FR-026 warning above and makes you type the mode name to
   continue.

It then drains a running runner (`--upgrade`), writes the config and the
compose file (container mode) or renders the service unit (direct host),
enrolls (the token goes to the container on
**stdin**, never argv, never the environment), starts the runner, and waits
up to 90 s for its own `registered: repos=[…] runtimes=[…]` line, which it
echoes back. Finally it does what it can toward boot persistence without
`sudo` (`brew services start colima`, `systemctl --user enable`) and prints a
checklist for what it cannot (Docker Desktop's "Start when you sign in",
`sudo systemctl enable docker`, `sudo loginctl enable-linger $USER`, automatic
login on a headless Mac mini), then a summary of every path written, the
runner's name and ready capabilities, the console URL, and the drain /
upgrade / remove commands. It never prints the token or the credential.
Every question is answered on the same line it is asked, hidden prompts turn terminal echo
off, and each long step (pull, build, drain, enroll, start, registration)
shows its progress and ends on a ✓/✗ line with the elapsed time — plain
start/finish lines when output is not a terminal. A failure ends with the
exact `autop runner setup --url …` command that resumes it (an in-container
`config file not found` adds that the engine no longer sees `<home>/runner`
and that a re-run probes again); on an enrolled
machine a bare `autop runner setup` reuses the URL in the existing credential.

What it writes — container: everything the engine must see lives under one
directory, `--home` (default `~/autop`): `~/autop/runner/runner.json`, a
generated `~/autop/runner-host/compose.yml` pinned to the image digest, a
host-owned `~/autop/runner/agent-home/` and `~/autop/runner/codex-home/`, and
the credential file, with the clones in `~/autop/repos` by default. The
compose file binds only the state directory, the agent CLIs' homes and the
clones directory — never `~` and nothing of your git configuration. A
`~/autop/runner/gitconfig` rendered by an earlier release is removed, with
one line saying so. An install made before `--home` existed
(`~/.autop/container`) is identified by Docker’s runtime bind mount, drained, and moved to
`<home>/runner` and restarted on the next run, credential included, so no new
token is needed; if both exist the new one is used and the old one is named
as left over. Direct host: `~/.autop/runner.json`, the credential, and a
launchd LaunchAgent or systemd user unit. The two locations are always kept
separate, so a re-run in one mode can never see the other's files.

The runner helper — container installs only. Once the runner has started,
every run (first install, re-run, `--upgrade`, `--yes` included) installs the
host helper as your user, never with `sudo`: on macOS a LaunchAgent
`dev.autop.helper` (`~/Library/LaunchAgents/dev.autop.helper.plist`) running
`autop runner helper --home <home>` at login, kept alive, logging to
`~/Library/Logs/autop-helper.log`; on Linux a systemd user unit
`autop-helper.service` (`~/.config/systemd/user/`), enabled now and at login,
logging to the user journal (`journalctl --user -u autop-helper`). It records
the installer that owns the `autop` command (`uv`, `pipx`, `venv` or
`unknown`), the command's path and version in `<home>/runner-host/helper.json`
(0600); a re-run rewrites it with the current command. The summary names the
unit and the log. The runner container cannot stop or recreate itself; the
helper does it on the host when the console asks. A direct-host install gets
no helper.

Host execution records, locks and rollback backups live in `<home>/runner-host`,
which is never mounted into the worker. The shared `runner/helper.json` contains
installer discovery information only. On the first upgrade from the older
shared-compose layout, setup discovers the `autop-runner` / `runner` container,
verifies its runtime bind mount matches this installation’s canonical state
path, then drains it with the existing 65-minute grace before probes or writes.
Missing old files do not bypass discovery. Ambiguous containers or another
installation’s mount refuse the upgrade; old compose and helper metadata are
never executed or promoted into host execution records.

Flags: `--execution container|direct-host`, `--build` (build the image
locally instead of pulling the published one), `--upgrade` (upgrade the
`autop` command, then drain, re-pin to the new digest, pull, restart; see §2),
`--to-version VERSION` (with `--upgrade`: install exactly this `autop-runner`
version), `--no-self-update` (with `--upgrade`: keep the installed `autop`
command; re-pin and restart only), `--yes` (non-interactive: take every default;
a question with no default becomes an error instead of a hang), `--home`
(the directory the container engine is given access to, default `~/autop`:
`runner/` holds the state, `repos/` the clones), `--repos-dir`, `--image`.

Environment: `AUTOP_URL` (the plane to install against; the one-liner already
passes `--url https://api.autop.dev`, so you only need this if you run
`autop runner setup` yourself against a different plane); `AUTOP_ENROLL_TOKEN`
as the scripted alternative to the hidden prompt — only use it where the
environment itself is trusted, since it puts the token where a process
listing or a badly configured CI log could see it.

Exit codes:

| Code | Meaning | Action |
|---|---|---|
| 0 | drained / stopped cleanly | — |
| 1 | local configuration | fix, then run again |
| 2 | usage | check the flags |
| 3 | a prerequisite is missing (new) | the message names it; install/start it, then run again |
| 4 | credential rejected (revoked or re-enrolled elsewhere) | new token in the console, run again |
| 5 | protocol incompatible with Autop | upgrade the runner |

### Mobile runner (macOS)

A mobile runner is a direct-host macOS runner. Before setup, the owner installs
Homebrew and Xcode from the App Store, accepts Xcode's licence, installs an iOS
simulator runtime in Xcode Settings → Platforms, and enables automatic login so
simulators can boot after a restart. Autop never installs Xcode, accepts a
licence, or changes login settings for the owner.

Run:

```sh
autop runner setup --profile mobile --execution direct-host
```

Setup prints the complete Homebrew, Android SDK and Flutter plan and asks once
before running it. Allow substantial free disk space for Xcode, simulator and
Android emulator images, Flutter SDKs, build caches and repository checkouts;
100 GB free is a practical starting point for one Android and one iOS runtime.
Use `--flutter N.N.N` to choose the default Flutter release. The runner may
build and test debug or unsigned apps, including simulator/emulator UI tests,
but it holds no signing identity or store credential and never uploads to an
app store. Signed release builds and deployment remain in repository CI.

After `autop runner doctor` reports the required capabilities and the runner is
online, set the project configuration last, for example:

```json
{"runner_requires": {"org/flutter-app": ["mobile-android", "mobile-ios"]}}
```

Setting `runner_requires` earlier intentionally leaves that repository's jobs
waiting until a runner reports every named capability.

## 2. After it finishes

Every 30 seconds, a protocol-21-or-newer runner reports only numeric machine
load visible to its process: the one-minute load average and CPU count,
available and total memory, and available and total space for the container
engine (container mode only), runner state, and clones filesystems. Disk names
are fixed labels; the report never includes a hostname, username, filesystem
path, environment value, token, file name, or file contents. An unreadable
memory or disk source is reported as unavailable or omitted and never delays
job claims.

The host helper reports its separate host-visible sample: host CPU and memory,
the fixed `home`, `repos`, and container-engine disk labels, and aggregate
Docker storage totals. It follows the same privacy rule—labels and numbers,
never machine identity, paths, credentials, environment values, or contents.

The host helper removes only Autop-owned Docker leftovers: old
`ghcr.io/autop-dev/runner` images other than the current and previous image,
labelled dangling layers from that image, and exited containers from the
`autop-runner` Compose project. It runs at helper startup, daily, before and
after upgrades or rollback, and at most hourly when the engine has less than
10 GiB free. It never prunes volumes, networks, build cache, or another
project's resources. Preview the same pass with `autop runner clean --dry-run`
(add `--home DIR` for a non-default install), or apply it with
`autop runner clean`.

- **Drain** (finish the current job, stop claiming, exit 0): container
  `docker compose -f ~/autop/runner-host/compose.yml stop`; direct host
  macOS `launchctl kill SIGTERM gui/$(id -u)/dev.autop.runner`, Linux
  `systemctl --user stop autop-runner` (or, unmanaged, `autop runner drain`).
- **Upgrade**: `autop runner setup --upgrade` — upgrades the installed
  package and then the image: first, before preflight, it finds the installer
  that owns the running `autop` (listed by `uv tool list` or `pipx list
  --short` *and* running from that installer's venv, or the private
  `~/.autop/venv` that `install.sh` falls back to) and runs its upgrade
  (`uv tool install --force --refresh`, `pipx install --force`, or
  `~/.autop/venv/bin/pip install --upgrade --no-cache-dir`). `--refresh` and
  `--no-cache-dir` are deliberate: uv's cached package index once reinstalled
  the old version. It then re-executes the `autop` on `PATH` with the same
  arguments plus `--no-self-update`, and the new command re-renders the
  config at the newly resolved image digest, drains, pulls, and restarts.
  `--to-version X` installs exactly `autop-runner==X` (and the matching image);
  if the re-executed command is not `X` it stops with exit 1 before draining
  or writing anything. When `X` is already installed it says so in one line
  and goes straight to the drain. `--no-self-update` skips the package step
  (today's re-pin and restart only). When no installer owns the package (a
  developer checkout) it prints the three upgrade commands —
  `uv tool install --force --refresh autop-runner`,
  `pipx install --force autop-runner`,
  `~/.autop/venv/bin/pip install --upgrade --no-cache-dir autop-runner` —
  and continues with the image only (a `--to-version` is then not enforced:
  nothing installed it). If the installer fails, the step's ✗
  line, the installer's last output line and the command to run by hand are
  printed and setup exits 3 without draining the runner. A direct-host
  runner's jobs run from the package itself, so while its service is running
  (or its state cannot be read) the installer does not run: setup prints the
  drain command and exits 3; drain it, then run `--upgrade` again. Every flag (`--yes`,
  `--url`, `--home`, …) and `AUTOP_URL` carry through the re-execution; no
  token is involved and nothing runs under `sudo`.
  There is no auto-update; this is the only upgrade path.
  A runner configured before `repos_dir` existed gets one from the clones
  directory the upgrade asks for. The plane does not know whether a runner
  has `repos_dir`: until it is set, each clone job the plane sends fails
  cleanly (the console's *Jobs* names `repos_dir`) and is offered again at
  every later trigger.
- **Restart from the console**: with the helper installed, *Restart* on the
  Runners page is enough. The helper checks `~/autop/runner` for the
  runner's `control-request.json` every 15 s and asks Autop every 30 s with
  the runner credential already on the machine; it reports `started` and
  acts only once Autop answers that the request is running (for the
  runner's own marker, also after a minute without any answer). *Safe* waits
  until the runner has finished its jobs and is idle, then runs `docker
  compose -f ~/autop/runner-host/compose.yml stop` and `up -d`; *force* runs
  `stop -t 10` instead, so a hung runner is killed after 10 s and its jobs
  are failed by the plane. Either way the helper waits up to 90 s for the
  runner to register and reports `succeeded`, or `failed` with the reason;
  nothing is rolled back, because nothing but the container's process
  changed.
- **Update from the console**: with the helper installed, *Update* (safe)
  or *Force update* is enough. After reporting `started`, the helper copies
  `~/autop/runner-host/compose.yml` to `compose.yml.previous` (and `helper.json`
  to `helper.json.previous`), (force only) runs
  `docker compose -f ~/autop/runner-host/compose.yml stop -t 10`, and runs
  `autop runner setup --upgrade --yes --to-version <v> --home ~/autop`
  unattended, its output captured, for up to 30 minutes. When that exits 0
  (the new runner registered with working agent logins) it reports
  `succeeded`, records the previous version and the previous pinned image as
  `previous` in `~/autop/runner-host/helper.json` — that image is kept for a later
  rollback — removes the backup and restarts itself as the new package. When
  it fails, times out or cannot start, the helper reinstalls the previous
  version through the same installer (`uv`, `pipx` or `~/.autop/venv`),
  restores both backups, runs `up -d`, waits up
  to 90 s for `registered:` and reports `failed` with the wizard's last
  `setup:` line (or `timed out after 30 minutes`, or the start error) and
  either "the previous version <v> is running again" or "rollback failed:
  <cause>; the runner is stopped" — in that case the backup is kept; restore
  it by hand and `up -d`. A helper that was killed mid-upgrade finds the
  backup when it starts again: a registered runner only loses the backup,
  otherwise it rolls back and reports `failed` ("the helper was interrupted
  during the upgrade").
- **Remove**: container `docker compose -f ~/autop/runner-host/compose.yml
  down` (keeps `~/autop/runner`); direct host, stop and disable the
  LaunchAgent or systemd unit. Either way, also revoke the runner in the
  console — removing the local install does not revoke its credential.
- **Logs**: container `docker compose -f ~/autop/runner-host/compose.yml logs
  -f runner`; direct host `~/Library/Logs/autop-runner.log` on macOS or
  `journalctl --user -u autop-runner` on Linux.

## Optional: a test PostgreSQL for jobs

Repositories whose store tests need a database (atc reads
`ATC_TEST_DATABASE_URL` and otherwise skips them) can have those tests run on
the runner before a push, rather than only in CI:

```sh
autop runner setup --test-postgres ATC_TEST_DATABASE_URL   # any other flags as before
```

The choice is saved in `runner.json` (`"test_postgres": {"env": ...}`) and
kept by every later `setup` and upgrade; `--no-test-postgres` removes it.

- **Container:** setup writes a `test-postgres` service into the generated
  compose file, on an internal network that only the runner joins (no
  published port, no outbound route), and sets the variable on the runner.
- **Direct host:** `runner run` keeps an `autop-test-postgres` container up
  through the host's Docker (port `127.0.0.1:54329`) and exports the variable
  to its jobs. Without a working Docker it logs a warning and runs on, and the
  store tests skip as before. A value you set yourself is never replaced.

Storage is tmpfs and the credentials are fixed and non-secret: never point
the variable at a database holding real data, because test suites drop and
rebuild their schema.

## Appendix: manual install

The one-liner does all of this; this appendix is the manual path. Follow it
by hand to audit the steps, on an air-gapped host, or when the wizard fails
and names the step.

### A.1 Common preparation

1. **A directory for Autop's clones**, e.g. `~/autop/repos`. It may start
   empty — the plane clones each policy repository into it once the runner
   registers — but create it yourself first, with `mkdir -p ~/autop/repos`:
   otherwise the container's first `docker compose up` creates the bind mount
   as root, and the non-root runner inside the container cannot then clone
   into it. The runner creates worktrees *next to* each clone
   (`<clone>--<branch>`), so the whole directory is what gets mounted.
2. **Runner config** (non-secret) — for the container at
   `~/autop/runner/runner.json`, for direct host at `~/.autop/runner.json`
   (the wizard generates this file for you from the plane's answer to
   `GET /api/runner/v1/enrollment`; against an older plane, or by hand, it
   looks like this):

   ```json
   {
     "schema_version": 1,
     "name": "macmini-1",
     "labels": [],
     "max_concurrent_jobs": 1,
     "repos": {},
     "repos_dir": "/Users/me/autop/repos",
     "runtimes": ["claude"]
   }
   ```

   Paths are absolute **host** paths; the container mounts the clones at the
   same path, so one file is valid on both sides. Leave `repos` empty: the
   runner finds each clone under `repos_dir` by its `origin`, and an entry
   such as `"acme/app": { "workspace": "/abs/path" }` is only an override for
   a clone kept elsewhere, trusted without that check.
3. **An enrollment token**: console → Runners → Create runner → Enroll. It is
   single-use and expires in 24 h.

### A.2 Container install (default)

Requirements: Docker Engine or Docker Desktop with Compose v2.24+ (Linux,
macOS), or on macOS Colima with Homebrew's `docker` and `docker-compose`
(`brew install colima docker docker-compose`, the plugin linked into
`~/.docker/cli-plugins/docker-compose`; `autop runner setup` does this on
consent or with `--install-engine`). On macOS with **Colima**, the VM only sees the directories listed
under `mounts:` in `~/.colima/default/colima.yaml`; mount `~/autop`
writable — not `~` — which covers the state and the default clones directory
(a `--repos-dir` outside it needs its own writable mount), then
`colima stop -p <profile>` and `colima start -p <profile> --mount <each existing
mount> --mount ~/autop:w` (a `--mount` list replaces the profile's, so repeat
every mount it already has). Or put the root inside a writable mount you
already have, e.g. `--home ~/autop-alt`. Lima cannot mount a path with a
space in it. When the probe fails at a terminal, the wizard lists the profile's
mounts and offers exactly this: add the root and restart (asking again when
other containers would stop), or `--home` inside a writable mount. It also
offers `--cpu`/`--memory` for the jobs at a time the plane assigned and to
start a stopped profile, and does none of it without your consent or under
`--yes`. Docker Desktop shares `/Users` by default.

#### A.2.1 Agent login (yours, provided read-only at run time)

On an installed runner, `autop agent auth` does all of this and checks it:

```sh
autop agent auth claude     # subscription: shows `claude setup-token`, you paste the token
autop agent auth claude --method api-key
autop agent auth codex      # ChatGPT sign-in (device code) or --method api-key
autop agent auth gemini     # GEMINI_API_KEY
autop agent status          # which logins exist (names only) and a check of each runtime
```

Every value is pasted at a hidden prompt and refused unless it has the
provider's shape (no quotes, spaces or terminal control codes). After a
one-call check passes, the runner is restarted on a new container — it finishes
its current job first (`--no-restart` prints the command instead). A login that
fails its check is put back as it was. Codex keeps its login in its own home,
`~/autop/runner/codex-home`, mounted writable at `~/.codex`. Its ChatGPT
sign-in uses a device code, which ChatGPT refuses until you allow it:
chatgpt.com → Settings → Security and login → *Enable device code sign-in for
Codex, Excel, PowerPoint, and Word* (a Business or Enterprise workspace admin
may have to allow it).

By hand: create `~/.config/autop/agent.env`, readable only by you. Docker reads it and
sets the variables in the container; the runner process inherits them and
passes them to the agent CLI untouched. It is never copied into the image.

```sh
mkdir -p ~/.config/autop && touch ~/.config/autop/agent.env && chmod 600 ~/.config/autop/agent.env
claude setup-token          # on your host, once: prints a long-lived token for headless use
${EDITOR:-vi} ~/.config/autop/agent.env
```

```sh
# ~/.config/autop/agent.env — pick what your runtimes need
CLAUDE_CODE_OAUTH_TOKEN=<the token from `claude setup-token`>   # or: ANTHROPIC_API_KEY=…
# codex: not here — `autop agent auth codex` signs it in to its mounted home
# GEMINI_API_KEY=…          # gemini
```

Why not mount your host login directory: on macOS Claude Code keeps its login
in the Keychain, which a Linux container cannot read, and OAuth logins refresh
by rewriting their file, which a read-only mount forbids. The long-lived token
is Claude Code's documented headless login.

#### A.2.2 Enroll and run

No clone of the runner repository is needed — the `autop-runner` package
carries `compose.yml` and the service units as package data, and the wizard
(or, by hand, `autop runner setup`) renders them into place. To do it by hand
without the wizard, once the package is installed (`pipx install autop-runner`
or `uv tool install autop-runner`):

```sh
mkdir -p ~/autop/runner ~/autop/runner-host && chmod 700 ~/autop/runner ~/autop/runner-host
cp /path/to/runner.json ~/autop/runner/runner.json
# render or copy deploy/compose.yml into ~/autop/runner-host/compose.yml,
# pinned to a resolved image digest for ghcr.io/autop-dev/runner
autop runner enroll --config ~/autop/runner/runner.json \
  --credential-file ~/autop/runner-host/runner-credential.json \
  --runner-env-file ~/autop/runner-host/runner.env --url https://api.autop.dev
#   paste the token at the hidden prompt on the host; both credential files
#   are 0600 in runner-host/, outside every container bind mount
docker compose -f ~/autop/runner-host/compose.yml run --rm runner runner status
docker compose -f ~/autop/runner-host/compose.yml up -d
docker compose -f ~/autop/runner-host/compose.yml logs -f runner      # "registered: repos=[…] runtimes=[…]"
```

Enroll on the host before running any Compose command (including `status`):
the required `runner.env` is created by enrollment. Docker reads it after
the agent env file, and the runner consumes and removes the token from its
process environment before starting children. Never mount `runner-host/` or
place either credential file under `runner/` or the clones directory. For a
custom location, set `AUTOP_RUNNER_ENV_FILE` to the host-only `runner.env`.
For an existing manual install with a credential in mounted state, stop it
and run `autop runner setup --home ~/autop` to migrate that credential before
starting it again; setup removes the mounted copy.

Building the image locally (`autop runner setup --build`, or by hand from a
checkout of this repository) still honours `AUTOP_UID`, `AUTOP_GID` and
`AGENT_CLIS` build arguments; the published image does not take them — it
ships all three agent CLIs and runs as the invoking uid. A version bump merged to
`main` publishes the wheel to PyPI and the image to
`ghcr.io/autop-dev/runner:<version>` automatically and tags `v<version>`.

Commit identity: Autop names it with each job (spec 027) — the one set on the
project's settings page in the console (*Commit identity*), or the Autop
Coder bot (`autop-coder[bot]`) by default — and the runner commits as it,
whatever any gitconfig says. Nothing of your git configuration reaches the
container, so a macOS credential helper or an SSH `url.…insteadOf` rewrite on
the host cannot break a push; the runner supplies its per-job credential
helper for github.com.

#### A.2.3 Reboots (FR-045)

`restart: unless-stopped` brings the runner back whenever Docker starts. Make
Docker itself start at boot: Linux `sudo systemctl enable docker`; Docker
Desktop "Start when you sign in" (plus automatic login on a headless Mac
mini); Colima `brew services start colima` (the wizard offers to run it at a
terminal when Colima came from Homebrew and is not a started service; under
`--yes` it only prints it).

#### A.2.4 Drain, upgrade, remove

```sh
docker compose -f ~/autop/runner-host/compose.yml stop        # drain: SIGTERM, finishes the current job (≤ 65 min), exit 0
autop runner setup --upgrade                                 # upgrades autop-runner via its installer, re-runs itself, re-pins compose.yml, pulls, restarts
autop runner setup --upgrade --to-version 0.2.3              # the same, pinned to one release
autop runner setup --upgrade --no-self-update                # keep the installed command: re-pin, pull, restart only
docker compose -f ~/autop/runner-host/compose.yml down         # remove (keeps ~/autop/runner)
```

By hand, the command's own upgrade is one of
`uv tool install --force --refresh autop-runner`, `pipx install --force autop-runner`
or `~/.autop/venv/bin/pip install --upgrade --no-cache-dir autop-runner`
(append `==X` to pin), followed by `autop runner setup --upgrade --no-self-update`.

`stop` is remembered: the runner stays stopped across reboots until `up`/`start`.

The runner helper `autop runner setup` installs performs the console's
restarts with the same commands (`stop`, or `stop -t 10` for a forced one,
then `up -d`). To remove it as well: macOS `launchctl bootout
gui/$(id -u)/dev.autop.helper` and delete
`~/Library/LaunchAgents/dev.autop.helper.plist`; Linux `systemctl --user
disable --now autop-helper` and delete
`~/.config/systemd/user/autop-helper.service`; then `rm
~/autop/runner-host/helper.json`. One helper pass by hand: `autop runner helper
--once` (exit 1 when the pass failed).

### A.3 Direct-host install (opt-in)

Read the warning at the top. Requirements: Python 3.13, git, `gh` 2.48 or newer (`gh api --slurp`;
Debian/Ubuntu archive packages are often older), and your
agent CLI logged in as you.

```sh
pipx install autop-runner     # or: uv tool install autop-runner
autop runner status
autop runner enroll --url https://api.autop.dev               # hidden prompt for the token
AUTOP_EXECUTION=direct-host autop runner run --once           # smoke: one job, then exit
```

`autop runner status` says whether the runner process is running. Any SIGTERM is
a drain, and a drained runner exits 0 and is not restarted, so a stray `pkill`
leaves it down: status then prints `process STOPPED` and the command to start it.

As a service:

- **macOS** (LaunchAgent in your login session, where the Keychain login is):
  `deploy/dev.autop.runner.plist` — install commands are in its header.
  Drain: `launchctl kill SIGTERM gui/$(id -u)/dev.autop.runner`. Upgrade:
  drain, `pipx install --force autop-runner` (or `uv tool install --force --refresh autop-runner`),
  `launchctl kickstart -k gui/$(id -u)/dev.autop.runner`. After the drain,
  `autop runner setup --upgrade --execution direct-host` does the rest for you;
  it never upgrades the package (its jobs run from it) while the runner runs.
  Logs: `~/Library/Logs/autop-runner.log`.
- **Linux** (systemd user unit): `deploy/autop-runner.service` — install
  commands in its header, including `loginctl enable-linger` for boot start.
  Drain: `systemctl --user stop autop-runner`. Upgrade: drain,
  `pipx install --force autop-runner` (or `uv tool install --force --refresh autop-runner`),
  `systemctl --user start autop-runner`; after the drain,
  `autop runner setup --upgrade --execution direct-host` runs the rest for you.
  Logs: `journalctl --user -u autop-runner`.

### A.4 Exit codes

See the table in §1 above; it applies to the manual path unchanged.

## Optional authoring skills

Run `autop skills install` on the host where you author backlog work. It
clones or fast-forward-pulls the public Apache-2.0 repository
https://github.com/autop-dev/skills into `~/.autop/skills` and copies each skill
into `~/.claude/skills/` and `~/.agents/skills/`. Pin with
`autop skills install --ref <tag-or-commit>`; list installed managed copies with
`autop skills list`. Only `.autop-bundled` marked directories are refreshed;
unmarked directories are preserved. Marked legacy `add-autop-issue` copies
are removed in favor of `autop-add-issue`. No skills ship in the runner package
or are downloaded while executing jobs; prompts come from ATC.
