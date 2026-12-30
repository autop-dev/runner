"""The ordered steps of `autop runner setup` (installer.md §"The wizard's steps").

This module decides; the modules it calls do. Every question is `prompts`,
every check is `preflight`, every file shape is `layout`, every `docker` call is
`container`, every service unit is `service` — so what is left here is the order
of the steps and what makes one skippable.

Three properties are the reason for that order:

* **State comes from artifacts, never a progress file.** The config file, the
  compose file and the credential file *are* the record of how far a previous
  attempt got. There is nothing to drift, and — because the enrollment token is
  single-use — once a credential exists the wizard never asks for a second one.
  A failure at "start" therefore costs a re-run, not a trip to the console.
* **Nothing is written until preflight passes.** Step 1 only reads, so a machine
  without Docker looks exactly as it did before the attempt, and exits 3.
* **No configuration file is written until the probe passes.** In container
  mode the clones directory and the image are settled first, then a throwaway
  container proves the engine sees and can write the root (the root's
  directories are created for it, and nothing else), all before the token is
  asked for — so an engine that cannot see the root costs no token.
* **The token stays out of everything.** It is read by `Prompter.secret` (or
  handed in by the caller from the environment) and reaches the container on
  stdin only. It is never put in argv, in an environment, in a log record, in
  a printed line, or in a file the wizard writes. `tests/test_setup_wizard.py`
  pins that.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import errno
import json
import math
import os
import pathlib
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence

from autop_runner import __version__, credstore
from autop_runner.client import PlaneClient, PlaneError
from autop_runner.config import (
    ConfigError,
    RunnerConfig,
    TestPostgres,
    parse_test_postgres,
)
from autop_runner.setup import (
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_PREREQ,
    agentenv,
    colima,
    container,
    engine_install,
    helper,
    isolation_migrate,
    preflight,
    selfupdate,
    service,
)
from autop_runner.setup import engine as engines
from autop_runner.setup import mobile as setup_mobile
from autop_runner.setup.layout import (
    HOME,
    LEGACY_GITCONFIG_NAME,
    ROOT,
    Spot,
    compose_yaml,
    layout,
    make_private,
    runner_json,
    write_private,
)
from autop_runner.setup.progress import Step
from autop_runner.setup.prompts import Abort, Prompter

# The published image (D68/D69); `--image` overrides it, `--build` replaces it.
DEFAULT_IMAGE = "ghcr.io/autop-dev/runner"
CONSOLE = "https://app.autop.dev/runners"
# What the runner says inside a container that does not see its state.
UNSEEN_STATE = container.UNSEEN
# Every failure says what failed, where the manual equivalent is, and how to
# resume — the three things installer.md requires of an error path.
MANUAL = (
    "The manual equivalent of every step is in deploy/INSTALL.md "
    "(in the autop-runner package)."
)


class HostUnwritable(Abort):
    """A root directory this user cannot create or write on the host. In
    container mode it is a probe failure with the engine's remedy (FR-023)."""

    def __init__(self, path: pathlib.Path, detail: str, message: str):
        super().__init__(message)
        self.path = path
        self.detail = detail


@dataclasses.dataclass(frozen=True)
class Answers:
    """Everything the wizard may be told instead of asking.

    `--yes` runs make this the whole input: a question with no answer here and
    no default is an `Abort`, because a hang in an installer is worse than a
    refusal (see `prompts`).
    """

    url: str
    mode: str = "container"
    token: str | None = None
    repos_dir: pathlib.Path | None = None
    agent_env: pathlib.Path | None = None
    root: pathlib.Path = ROOT
    home: pathlib.Path = HOME
    image: str | None = None
    build: bool = False
    upgrade: bool = False
    assume_yes: bool = False
    # `--install-engine`: under `--yes`, install or start an engine (FR-042).
    install_engine: bool = False
    # `--to-version` / `--no-self-update`: with `--upgrade` (spec 028 US5).
    to_version: str | None = None
    no_self_update: bool = False
    profile: str | None = None
    flutter: str | None = None
    # `--test-postgres NAME` / `--no-test-postgres` (control C99). Neither:
    # keep what the previous runner.json said, so an upgrade never drops it.
    test_postgres_env: str | None = None
    no_test_postgres: bool = False
    # Only reached against a plane older than protocol 2, which cannot tell the
    # wizard what the tenant configured (D70).
    name: str | None = None
    repos: Sequence[str] | None = None
    runtimes: Sequence[str] | None = None


@dataclasses.dataclass(frozen=True)
class Plan:
    """What is about to be installed, shown to the operator before any write."""

    name: str
    max_jobs: int
    repos: tuple[str, ...]
    runtimes: tuple[str, ...]


def _home_flag(answers: Answers) -> str:
    """Every printed `autop runner setup` must find the same state again."""
    return "" if answers.home == HOME else f" --home {shlex.quote(str(answers.home))}"


def _command(answers: Answers) -> str:
    """A command the operator can paste as is: without `--url` it fails."""
    command = f"autop runner setup --url {shlex.quote(answers.url)}"
    if answers.mode == "direct-host":
        command += " --execution direct-host"
    if answers.profile:
        command += f" --profile {shlex.quote(answers.profile)}"
    if answers.flutter:
        command += f" --flutter {shlex.quote(answers.flutter)}"
    return command + _home_flag(answers)


def _resume(answers: Answers) -> str:
    return (
        f"Nothing already done is lost: run `{_command(answers)}` again to resume. "
        "The enrollment token is only needed until a credential exists."
    )


def _client(url: str, token: str, *, profile: str = "cloud") -> PlaneClient:
    """Seam for tests (they substitute an in-process fake plane)."""
    return PlaneClient(url, token, profile=profile)


def run_setup(
    answers: Answers,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the steps; turn any failure into an exit code and a way forward."""
    # Self-update hands back a copy of the on-disk runner credential. Setup
    # uses that file as its enrollment record, so discard the environment copy
    # before installer detection or preflight can start children. The CLI has
    # already captured any enrollment token in Answers.
    os.environ.pop(credstore.ENV_TOKEN, None)
    os.environ.pop(credstore.ENV_ENROLL_TOKEN, None)
    ask = Prompter.open(assume_yes=answers.assume_yes)
    spot = layout(answers.mode, root=answers.root, home=answers.home)
    try:
        if answers.upgrade and not answers.no_self_update:
            if (installer := selfupdate.detect(run=run)) is None:
                _no_installer(answers, ask)
                # Nothing here installs the requested version, so this command
                # is not held to it: the image upgrade continues (FR-022).
                answers = dataclasses.replace(answers, to_version=None)
            else:
                code = _self_update(answers, installer, ask, run=run)
                if code is not None:
                    return code
        return _steps(answers, spot, ask, run=run, sleep=sleep)
    except Abort as exc:
        ask.say(f"setup: {exc}")
        ask.say(_resume(answers))
        return EXIT_CONFIG
    except (
        agentenv.LoginFailed,
        container.DockerFailed,
        container.NotRegistered,
        isolation_migrate.MigrationError,
        service.SupervisorFailed,
    ) as exc:
        ask.say(f"setup: {exc}")
        if answers.mode == "container" and UNSEEN_STATE.search(str(exc)):
            # An in-container path is no explanation on its own (FR-026).
            ask.say(
                f"The container does not see {spot.state}: the engine's mounts "
                f"changed since the probe passed — re-run `{_command(answers)}` "
                "to probe again."
            )
        ask.say(MANUAL)
        ask.say(_resume(answers))
        return EXIT_CONFIG
    except PlaneError as exc:
        # Includes Unauthorized (a used, expired or revoked token) — the message
        # already names it; no exception text here carries the token.
        ask.say(f"setup: {exc}")
        ask.say(_resume(answers))
        return EXIT_CONFIG
    except ValueError as exc:
        # A bad AUTOP_URL, a malformed config, an unpinnable image reference.
        ask.say(f"setup: {exc}")
        ask.say(_resume(answers))
        return EXIT_CONFIG


def _steps(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
) -> int:
    if answers.profile == "mobile":
        try:
            setup_mobile.validate_host(answers)
        except setup_mobile.MobilePrerequisite as exc:
            ask.say(f"setup: {exc}")
            return EXIT_PREREQ
    # 0. The re-executed command proves it is the version that was asked for.
    if answers.to_version and answers.to_version != __version__:
        raise Abort(
            f"autop {__version__} is running but version {answers.to_version} "
            "was requested; the upgrade did not install it"
        )
    # 1. Preflight — reads only. Nothing below writes until this passes.
    result = preflight.checks(answers.mode, run=run)
    result = _start_stopped_colima(result, answers, ask, run=run, sleep=sleep)
    if answers.mode == "container" and preflight.no_engine(result):
        code = _engine_missing(result, answers, ask, run=run, sleep=sleep)
        if code is not None:
            return code
        result = preflight.checks(answers.mode, run=run)
    if any(not check.ok for check in result):
        ask.say(preflight.unmet_message(result))
        return EXIT_PREREQ
    ask.say(preflight.met_message(result))
    # Also a read, and also before any write: `--build` from the wrong directory
    # must not cost an enrollment token or leave a half-written state directory.
    _build_context(answers)
    image_ref: str | None = None
    repos_dir: pathlib.Path | None = None
    engine: engines.Engine | None = None
    rehome: pathlib.Path | None = None
    if answers.mode == "direct-host":
        ask.say(_direct_host_warning())
    else:
        engine = preflight.engine_of(result) or engines.identify(
            run=run, env=os.environ
        )
        if engine.kind == "colima" and " " in str(answers.home):
            # Refused before any directory is made, even when a parent mount
            # would let the probe pass: Lima cannot mount it (S4.8). An install
            # under it is not asked: a new home would need a second token.
            ask.say(colima.LIMA_SPACES.format(path=answers.home) + ".")
            installed = _enrolled(spot) or bool(spot.compose and spot.compose.exists())
            chosen = (
                _home_without_spaces(ask) if ask.interactive and not installed else None
            )
            if chosen is None:
                ask.say(_resume(answers))
                return EXIT_PREREQ
            again = dataclasses.replace(answers, home=chosen)
            spot = layout(answers.mode, root=answers.root, home=chosen)
            return _steps(again, spot, ask, run=run, sleep=sleep)
        legacy_pending = (
            answers.root / "container" / "runner.json"
        ).exists() and not spot.state.exists()
        # Read the config that will be migrated without moving or draining
        # anything before the agent-account mount preflight.
        config_spot = (
            dataclasses.replace(spot, config=answers.root / "container" / "runner.json")
            if legacy_pending
            else spot
        )
        repos_dir = _repos_dir(answers, config_spot, ask)
        if not legacy_pending:
            try:
                _prepare_root(spot, repos_dir)
            except HostUnwritable as exc:
                failure = engines.ProbeFailure(exc.path, "host-unwritable", exc.detail)
                _say_remedy(engine, failure, answers, spot, repos_dir, ask)
                return EXIT_PREREQ

        image_ref = _image_ref(answers, ask, run=run)
        if not _agent_mount_preflight(engine, answers, image_ref, ask, run=run):
            return EXIT_PREREQ

        # Only after the separate account can use this engine's binds may an
        # installed runner be drained or moved.
        migrated = _migrate(answers, spot, ask, run=run)
        if not migrated and not spot.compose.exists():
            # Before probes, Colima resizing or config writes: the old compose
            # was worker-writable and must never be executed on the host.
            with Step(
                "Drain the running runner", writer=ask.writer, plain=not ask.interactive
            ):
                container.drain_shared_install(spot.state, run=run)
        # A legacy state move had to leave the destination absent until the
        # account preflight passed. Prepare that moved root now; every other
        # path was checked before the image pull.
        if legacy_pending:
            try:
                _prepare_root(spot, repos_dir)
            except HostUnwritable as exc:
                failure = engines.ProbeFailure(exc.path, "host-unwritable", exc.detail)
                _say_remedy(engine, failure, answers, spot, repos_dir, ask)
                return EXIT_PREREQ
        probed = _probe(engine, answers, spot, image_ref, repos_dir, ask, run=run)
        if not probed and engine.kind == "colima" and ask.interactive:
            chosen = _colima_choice(
                engine, answers, spot, repos_dir, ask, run=run, sleep=sleep
            )
            if chosen == "restarted":
                probed = _probe(
                    engine, answers, spot, image_ref, repos_dir, ask, run=run
                )
            elif isinstance(chosen, pathlib.Path):
                rehome = chosen
        if rehome is not None:
            # The root's steps again, under the new home: clones directory,
            # root, probe (S4.1).
            again = dataclasses.replace(answers, home=rehome)
            spot = layout(answers.mode, root=answers.root, home=rehome)
            return _steps(again, spot, ask, run=run, sleep=sleep)
        if not probed:
            return EXIT_PREREQ
        # Enrollment checks the new host-only path, so move an old credential
        # before deciding whether a one-time token is needed.
        isolation_migrate.migrate_credential(spot)

    mobile_profile = None
    if answers.profile == "mobile":
        try:
            mobile_profile = setup_mobile.run_mobile(answers, ask, run=run)
        except setup_mobile.MobilePrerequisite as exc:
            ask.say(f"setup: {exc}")
            return EXIT_PREREQ
        except setup_mobile.MobileRefused as exc:
            ask.say(f"setup: {exc}")
            return EXIT_CONFIG
        except setup_mobile.MobileSetupError as exc:
            raise Abort(str(exc)) from exc

    # 2. Token — but only if this machine is not already enrolled. The
    #    credential file is the state: with one present the wizard must not ask
    #    for a token it cannot use (enrollment is single-use), and must not read
    #    the enrollment endpoint either, since a spent token would 401 and turn
    #    a working re-run into a failure.
    token: str | None = None
    if _enrolled(spot):
        ask.say(f"Keeping the runner credential already in {spot.credential}.")
    else:
        # An enrolled machine changing execution mode looks unenrolled here,
        # because the layouts are separate (D64). Say why a token is being asked
        # for, or `--yes` reports only "token cannot be read without a terminal".
        _note_other_mode(answers, spot, ask)
        token = answers.token or ask.secret("Enrollment token")
        if not token.startswith("autop_enroll_"):
            raise Abort("that is not an Autop enrollment token (autop_enroll_…)")

    # 3. Plan, 4. clones, 5. agent login — all decided before any write.
    plan = _plan(answers, spot, ask, token)
    ask.say(
        f"Installing runner {plan.name}: "
        f"repos {', '.join(plan.repos) or '(none)'}, "
        f"runtimes {', '.join(plan.runtimes) or '(none)'}, "
        f"{plan.max_jobs} job(s) at a time."
    )
    if engine is not None and engine.kind == "colima":
        assert repos_dir is not None and image_ref is not None
        resized = _colima_resources(
            engine, answers, spot, repos_dir, plan, ask, run=run, sleep=sleep
        )
        # The restarted VM mounts again: probe it before anything is written.
        if resized and not _probe(
            engine, answers, spot, image_ref, repos_dir, ask, run=run
        ):
            return EXIT_PREREQ
    if repos_dir is None:
        repos_dir = _repos_dir(answers, spot, ask)
    _note_uncloned(plan, repos_dir, ask)
    agent_env = _agent_login(answers, ask)

    # The helper has already backed up compose for an unattended upgrade.
    # Drain before changing persistent ownership or re-pinning the image.
    if answers.upgrade and spot.compose is not None and spot.compose.exists():
        ask.say("The running runner finishes its current job first.")
        with Step(
            "Drain the running runner", writer=ask.writer, plain=not ask.interactive
        ):
            container.stop(spot, run=run)
    if answers.mode == "container":
        assert image_ref is not None
        isolation_migrate.migrate(
            spot,
            image_ref=image_ref,
            repos_dir=repos_dir,
            uid=os.getuid(),
            gid=os.getgid(),
            run=run,
        )

    # 6. Write.
    overrides = _overrides(spot, repos_dir)
    _write(
        answers,
        spot,
        ask,
        plan,
        agent_env,
        repos_dir,
        overrides,
        image_ref,
        mobile_profile=mobile_profile,
    )

    # 7. Enroll (skipped when step 2 found a credential).
    if token is not None:
        with Step("Enroll this machine", writer=ask.writer, plain=not ask.interactive):
            _enroll_here(answers, spot, token)
            if answers.mode == "container":
                isolation_migrate.write_runner_env(spot)
        ask.say(
            f"Enrolled. The credential is in {spot.credential} (0600, not printed)."
        )

    # C65: provider availability belongs to the worker's startup/periodic
    # probes. Installation must not require a paid model call or turn quota
    # exhaustion into a sign-in prompt. Explicit agent auth/status stay separate.
    # 8. Start, and wait for the runner's own proof that the plane accepted it.
    line = _start(answers, spot, ask, run=run, sleep=sleep)

    unit = None
    if answers.mode == "container":
        unit = _install_helper(answers, spot, ask, run=run)

    # 9. What was written, and what the operator cannot be done for them.
    _summary(answers, spot, ask, line, engine=engine, run=run, helper_unit=unit)
    return EXIT_OK


# ── steps ────────────────────────────────────────────────────────────────────


def _no_installer(answers: Answers, ask: Prompter) -> None:
    if answers.mode == "direct-host":
        # Its jobs run from this command: drained before it is replaced.
        ask.say(
            "No installer owns the autop command here, so it is not upgraded. "
            f"Drain the runner (`{_host_drain(platform.system())}`), then "
            "upgrade the command with one of:"
        )
    else:
        ask.say(
            "No installer owns the autop command here, so only the "
            "runner image is upgraded. Upgrade the command with one of:"
        )
    for command in selfupdate.MANUAL:
        ask.say(f"  {command}")


def _self_update(
    answers: Answers,
    installer: selfupdate.Installer,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> int | None:
    """Upgrade the package, then become the new command (never returns on
    success). `None` continues with this command: nothing to upgrade."""
    if answers.to_version == __version__:
        ask.say(f"autop {__version__} is already installed.")
        return None
    argv = selfupdate.upgrade_argv(installer, answers.to_version, floor=__version__)
    system = platform.system()
    if not service.stopped(
        system,
        home=pathlib.Path("~").expanduser(),
        state=layout("direct-host", root=answers.root).state,
        run=run,
    ):
        # A direct-host runner's jobs run from this very package, whichever
        # mode is being upgraded (the container's image is not the package):
        # it is never replaced under them, and this command does not drain
        # (FR-022).
        ask.say(
            "setup: the direct-host runner is running (or its state could not "
            "be read); its jobs run from the autop command, so it is not "
            "upgraded under them."
        )
        again = f"{_command(answers)} --upgrade"
        if answers.to_version:
            again += f" --to-version {shlex.quote(answers.to_version)}"
        ask.say(
            f"Drain it (`{_host_drain(system)}`, or `autop runner drain` if it "
            f"was started by hand), then run `{again}` again."
        )
        return EXIT_PREREQ
    try:
        with Step(
            f"Upgrade the autop command with {installer.label}",
            writer=ask.writer,
            plain=not ask.interactive,
        ):
            container.check(run, argv, what=f"{installer.label} upgrade")
    except (container.DockerFailed, OSError) as exc:
        if not answers.to_version:
            # R039: the floored spec found nothing at or above this command
            # (a stale index right after a release, or no network); keep it
            # rather than stop, and upgrade the image it pins.
            ask.say(
                f"setup: no autop newer than {__version__} could be installed "
                f"({exc}); continuing with this command."
            )
            return None
        ask.say(f"setup: {exc}")
        ask.say(f"Upgrade the command by hand: {shlex.join(argv)}")
        return EXIT_PREREQ
    try:
        spot = layout(answers.mode, root=answers.root, home=answers.home)
        credential = None
        with contextlib.suppress(
            credstore.CredentialError, OSError, ValueError, KeyError, TypeError
        ):
            credential = credstore.load(isolation_migrate.credential_path(spot), env={})
        selfupdate.reexec([*sys.argv[1:], "--no-self-update"], credential=credential)
    except OSError as exc:
        ask.say(f"setup: could not run the upgraded autop command: {exc}")
        ask.say(f"Run `{_command(answers)} --upgrade --no-self-update` to continue.")
        return EXIT_PREREQ


def _enrolled(spot: Spot) -> bool:
    """`env={}`: a developer's `AUTOP_RUNNER_TOKEN` must not make an unenrolled
    machine look enrolled — only the file on disk counts here."""
    try:
        credstore.load(spot.credential, env={})
    except credstore.CredentialError:
        return False
    return True


def _migrate(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> bool:
    """Move a container install made before `--home` (`~/.autop/container`)
    to `<home>/runner`, drained first by its Docker runtime mount record. The
    credential moves with it, so the re-run needs no token. Container mode
    only: the direct-host layout never moved."""
    legacy = answers.root / "container"
    if not (legacy / "runner.json").exists():
        return False
    if spot.state.exists():
        ask.say(f"{legacy} is an older install left in place; {spot.state} is used.")
        return False
    ask.say(f"Moving the runner state from {legacy} to {spot.state}.")
    with Step("Drain the running runner", writer=ask.writer, plain=not ask.interactive):
        container.drain_shared_install(legacy, run=run)
    # Another filesystem means a copy, and a copy can fail half-way. It goes
    # to a staging name and is renamed into place only once complete: a partial
    # `<home>/runner` would read as the active install on the next run, which
    # would then skip this migration. The staging directory is this run's own
    # (a fresh name, so nothing already there is touched) and 0700 before the
    # first byte of the credential is copied into it, whatever the umask.
    staging: pathlib.Path | None = None
    try:
        spot.state.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(legacy, spot.state)
            copied = False
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            staging = pathlib.Path(
                tempfile.mkdtemp(
                    prefix=spot.state.name + ".migrating-", dir=spot.state.parent
                )
            )
            _copy_into(legacy, staging)
            os.rename(staging, spot.state)
            copied = True
    except OSError as exc:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        raise Abort(
            f"cannot move {legacy} to {spot.state}: {exc}; move it yourself and re-run"
        ) from exc
    make_private(spot.state)
    if copied:
        # The old path must be gone for the move to be done (FR-016): one left
        # behind is a second credential copy and a second install to drain.
        try:
            shutil.rmtree(legacy)
        except OSError as exc:
            raise Abort(
                f"moved {legacy} to {spot.state} but cannot remove {legacy}: "
                f"{exc}; remove it yourself and re-run"
            ) from exc

    return True


def _copy_into(source: pathlib.Path, target: pathlib.Path) -> None:
    """`source`'s entries into the existing `target`, which keeps its own mode:
    `copytree(source, target)` would give it `source`'s."""
    for child in source.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.copytree(child, target / child.name, symlinks=True)
        else:
            shutil.copy2(child, target / child.name, follow_symlinks=False)


def _drop_legacy_identity(spot: Spot, ask: Prompter) -> None:
    """The `gitconfig` an earlier release rendered into the state directory:
    Autop names the identity with each job now (spec 027), so it goes, with
    one line. A file that cannot be removed fails the run (FR-015): setup is
    not done while it is left behind."""
    path = spot.state / LEGACY_GITCONFIG_NAME
    if path.is_symlink() or not path.is_file():
        return
    try:
        path.unlink()
    except OSError as exc:
        raise Abort(
            f"cannot remove {path}: {exc}; remove it yourself and re-run"
        ) from exc
    ask.say(f"Removed {path}: the commit identity now comes from Autop with each job.")


def _note_other_mode(answers: Answers, spot: Spot, ask: Prompter) -> None:
    """A credential belongs to one execution mode's layout, and the plane issues
    it once per enrollment token: switching modes is a new enrollment, not a
    move. Silence here reads as "the installer forgot"."""
    other = layout(
        "direct-host" if answers.mode == "container" else "container",
        root=answers.root,
        home=answers.home,
    )
    if not _enrolled(other):
        return
    ask.say(
        f"This machine is enrolled for {other.mode} execution "
        f"({other.credential}), but {answers.mode} execution reads "
        f"{spot.credential}. The runner credential is per execution mode, so "
        f"switching modes needs a new enrollment token from {CONSOLE}."
    )


def _plan(answers: Answers, spot: Spot, ask: Prompter, token: str | None) -> Plan:
    """What to install, from the best source available: the plane's own record
    of what the tenant configured, then flags, then the config a previous run
    wrote, then questions."""
    offer: dict | None = None
    if token is not None:
        client = _client(answers.url, token)
        try:
            offer = client.enrollment()  # a read; it does not consume the token (D70)
        finally:
            client.close()
    if offer is None and token is not None:
        ask.say("This Autop plane predates the enrollment read; asking instead.")
    offer = offer or {}
    policy = offer.get("policy") or {}
    old = _existing_config(spot)

    name = (
        offer.get("name")
        or answers.name
        or (old.name if old else None)
        or ask.ask("Runner name (lowercase letters, digits, hyphens)", default=None)
    )
    repos = policy.get("repos") or answers.repos
    if not repos and old is not None:
        # A re-run without a token has no offer, and the wizard writes no
        # mappings, so the old config's clones are the answer: its explicit
        # mappings (an operator override) plus whatever discovery finds under
        # its `repos_dir`. Informational only -- the plane's policy decides
        # what is prepared -- so an empty list is an answer, not a question.
        repos = sorted(
            {r.full_name for r in old.repos} | {r.full_name for r in old.ready_repos()}
        )
    elif not repos:
        repos = _ask_repos(ask)
    runtimes = (
        policy.get("runtimes")
        or answers.runtimes
        or (list(old.runtimes) if old and old.runtimes else None)
        # The policy leaving runtimes open is not a question for the operator:
        # `claude` is the default runtime (D32).
        or ["claude"]
    )
    max_jobs = offer.get("max_concurrent_jobs") or (
        old.max_concurrent_jobs if old else 1
    )
    return Plan(str(name), int(max_jobs), tuple(repos), tuple(runtimes))


def _existing_config(spot: Spot) -> RunnerConfig | None:
    """A previous run's config, which is what makes a re-run answer-free."""
    try:
        return RunnerConfig.load(spot.config)
    except ConfigError:
        return None


def _ask_repos(ask: Prompter) -> list[str]:
    answer = ask.ask(
        "Repositories this runner serves (owner/name, comma-separated)", default=None
    )
    return [part.strip() for part in answer.split(",") if part.strip()]


def _repos_dir(answers: Answers, spot: Spot, ask: Prompter) -> pathlib.Path:
    """The answer, else the `repos_dir` a previous run wrote, else one derived
    from a pre-`repos_dir` config's mappings, else the prompt (default
    `~/autop/repos`). The middle steps keep `--upgrade --yes` on an installed
    runner from silently moving its clones to the default."""
    if answers.repos_dir is not None:
        return answers.repos_dir.expanduser().resolve()
    old = _existing_config(spot)
    if old is not None and old.repos_dir is not None:
        return old.repos_dir
    if old is not None and old.repos:
        derived = _mappings_parent(old)
        if derived is not None:
            ask.say(f"Using {derived}, where the existing clones live, for clones.")
            return derived
        ask.say(
            "The existing repository mappings do not share one parent directory "
            f"({', '.join(sorted(str(r.workspace.parent) for r in old.repos))}), "
            "so the clones directory is asked for; mappings outside it are kept."
        )
    answer = ask.ask(
        "Directory holding your clones", default=str(answers.home / "repos")
    )
    return pathlib.Path(answer).expanduser().resolve()


def _mappings_parent(old: RunnerConfig) -> pathlib.Path | None:
    """The common parent of the mappings' parent directories, when at least
    one mapping sits directly in it (so `/x/repos/app` and
    `/x/repos/vendor/lib` give `/x/repos`); None when they only meet higher
    up (`/a/app` and `/b/api` share just `/`), which is not a clones
    directory anyone chose."""
    parents = {str(r.workspace.parent) for r in old.repos}
    try:
        common = os.path.commonpath(sorted(parents))
    except ValueError:
        return None
    return pathlib.Path(common) if common in parents else None


def _overrides(spot: Spot, repos_dir: pathlib.Path) -> dict[str, pathlib.Path]:
    """Old explicit mappings that discovery would not find: any whose
    workspace is not a direct child of `repos_dir`. Those stay operator
    overrides; the ones directly under it are dropped (discovery verifies
    them by origin). The wizard itself never generates a mapping."""
    old = _existing_config(spot)
    if old is None:
        return {}
    return {
        r.full_name: r.workspace for r in old.repos if r.workspace.parent != repos_dir
    }


def _note_uncloned(plan: Plan, repos_dir: pathlib.Path, ask: Prompter) -> None:
    """Say which repositories have nothing at `<repos_dir>/<name>` yet.
    Cloning is the plane's job now (prepare_repo, D74): once the runner
    registers, every policy repository without a clone is cloned under a
    per-job token, so the operator's git credentials are never needed here.
    Nothing is mapped either: the runner finds each clone under `repos_dir`
    by its verified `origin`, so a directory of the wrong repo that happens
    to share the name is never trusted."""
    missing = [
        name for name in plan.repos if not (repos_dir / name.split("/")[-1]).exists()
    ]
    if not plan.repos:
        # A token-less re-run with nothing cloned yet: the policy lives on
        # the plane, so there are no names to list, but the outcome is the same.
        ask.say(
            f"No clones in {repos_dir} yet; Autop clones the runner's policy "
            f"repositories into {repos_dir} after the runner registers."
        )
    elif missing:
        noun = "repository" if len(missing) == 1 else "repositories"
        ask.say(
            f"{len(missing)} {noun} not cloned yet ({', '.join(missing)}); "
            f"Autop clones them into {repos_dir} after the runner registers."
        )


def _agent_login(answers: Answers, ask: Prompter) -> pathlib.Path:
    """The env file Docker requires, without ever reading a value: `inspect`
    reports mode and variable *names*. Provider sign-in is an explicit
    `autop agent auth` operation, never a prerequisite for installation."""
    agent_env = (answers.agent_env or agentenv.DEFAULT_PATH).expanduser()
    existing = agentenv.inspect(agent_env)
    if existing is not None and not existing.usable:
        raise Abort(existing.problem)
    agentenv.ensure(agent_env)
    if existing is not None and existing.variables:
        ask.say(
            f"Using the agent login in {agent_env} "
            f"({', '.join(existing.variables)}); its values are not read."
        )
    return agent_env


def _write(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    plan: Plan,
    agent_env: pathlib.Path,
    repos_dir: pathlib.Path,
    overrides: dict[str, pathlib.Path],
    image_ref: str | None,
    *,
    mobile_profile: setup_mobile.MobileProfile | None = None,
) -> None:
    """The config, and in container mode the digest-pinned compose file."""
    if answers.mode != "container":
        _prepare_root(spot, repos_dir)
    old = _existing_config(spot)
    test_postgres = chosen_test_postgres(answers, old)
    write_private(
        spot.config,
        runner_json(
            name=plan.name,
            max_concurrent_jobs=plan.max_jobs,
            # Explicit mappings are an operator override (trusted without an
            # origin check); the wizard never generates one, and keeps only an
            # old one discovery under `repos_dir` would not find.
            repos=overrides,
            runtimes=plan.runtimes,
            repos_dir=repos_dir,
            mobile=mobile_profile or (old.mobile if old is not None else None),
            test_postgres=test_postgres,
        ),
    )
    ask.say(f"Wrote {spot.config} (0600).")
    if answers.mode != "container":
        return
    # container layout
    assert spot.agent_home is not None and spot.compose is not None
    assert image_ref is not None
    assert spot.codex_home is not None
    # isolation_migrate created these and assigned them to the agent account;
    # changing their modes here would either undo that or fail on the host.
    assert spot.agent_home.exists() and spot.codex_home.exists()
    write_private(
        spot.compose,
        compose_yaml(
            spot,
            image_ref=image_ref,
            repos_dir=repos_dir,
            uid=os.getuid(),
            gid=os.getgid(),
            agent_env=agent_env,
            test_postgres=test_postgres,
        ),
    )
    ask.say(f"Wrote {spot.compose}, pinned to {image_ref}.")


def chosen_test_postgres(
    answers: Answers, old: RunnerConfig | None
) -> TestPostgres | None:
    """The flag when given, else the previous config's choice (control C99)."""
    if answers.no_test_postgres:
        return None
    if answers.test_postgres_env is not None:
        return parse_test_postgres({"env": answers.test_postgres_env})
    return old.test_postgres if old is not None else None


def _prepare_root(spot: Spot, repos_dir: pathlib.Path) -> None:
    """The directories only — never a configuration file. 0700 before the
    first write: in container mode the state lives in `<home>/runner` and
    nothing is written under `~/.autop` any more."""
    try:
        make_private(spot.state)
    except PermissionError as exc:
        raise HostUnwritable(
            spot.state,
            exc.strerror or str(exc),
            f"cannot create {spot.state}: {exc}; make its parent writable for "
            "your user and re-run",
        ) from exc
    # `repos_dir` is the directory the operator named, not a clone — made here,
    # in both modes, so a container mount is never created by Docker itself
    # first: Docker would make it as root, and the non-root runner inside the
    # container could then not clone into it. The default mode after umask is
    # right because the container runs as the invoking uid/gid (compose_yaml
    # pins `user:`); in direct-host mode the mkdir is harmless, since whatever
    # the operator's own process creates it already owns.
    try:
        repos_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise HostUnwritable(
            repos_dir,
            exc.strerror or str(exc),
            f"cannot create {repos_dir}: {exc}; `mkdir -p {repos_dir}` yourself "
            "and re-run",
        ) from exc
    except OSError as exc:
        raise Abort(
            f"cannot create {repos_dir}: {exc}; clear whatever is in the way, or "
            f"`mkdir -p {repos_dir}` yourself and re-run"
        ) from exc
    if not os.access(repos_dir, os.W_OK):
        raise HostUnwritable(
            repos_dir,
            "read-only or owned by another user",
            f"{repos_dir} exists but is not writable — an earlier Docker run "
            f"likely created it as root; `sudo chown -R $(id -u):$(id -g) "
            f"{repos_dir}` and re-run",
        )


def _agent_mount_preflight(
    engine: engines.Engine,
    answers: Answers,
    image_ref: str,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> bool:
    """Prove the separate agent uid/gid can use a disposable bind.

    This deliberately runs before legacy migration or any other drain. The
    directory is beneath the requested home so the result describes the same
    engine mount boundary the installation will use.
    """
    home_created = not answers.home.exists()
    probe_dir: pathlib.Path | None = None
    detail = ""
    passed = False
    try:
        answers.home.mkdir(parents=True, exist_ok=True)
        probe_dir = pathlib.Path(
            tempfile.mkdtemp(prefix=".autop-agent-probe-", dir=answers.home)
        )
        probe_dir.chmod(0o770)
        marker = f".autop-probe-{os.urandom(8).hex()}"
        marker_path = probe_dir / marker
        marker_path.write_text("autop agent-account probe\n")
        marker_path.chmod(0o660)
        try:
            lines = container.agent_mount_probe(
                probe_dir,
                image_ref,
                uid=os.getuid(),
                gid=os.getgid(),
                marker=marker,
                run=run,
            )
        except container.DockerFailed as exc:
            detail = str(exc)
        else:
            written = marker_path.with_name(marker + ".w")
            if lines == ["OK agent"] and written.is_file():
                passed = True
            else:
                detail = f"probe returned {lines!r}"
    except OSError as exc:
        detail = f"cannot create the disposable probe under {answers.home}: {exc}"
    finally:
        if probe_dir is not None:
            try:
                shutil.rmtree(probe_dir)
            except OSError as exc:
                passed = False
                detail = f"cannot remove the disposable probe {probe_dir}: {exc}"
        if home_created:
            with contextlib.suppress(OSError):
                answers.home.rmdir()
    if passed:
        return True
    ask.say(
        f"{engine.label} cannot provide a bind mount usable by Autop's separate "
        f"agent account: {detail}. Container setup stopped before draining the "
        "runner. Use Docker Engine or Docker Desktop with compatible bind "
        "ownership, or re-run with `--execution direct-host`; direct-host uses "
        "this user's shared account instead of agent-account isolation."
    )
    return False


def _probe(
    engine: engines.Engine,
    answers: Answers,
    spot: Spot,
    image_ref: str,
    repos_dir: pathlib.Path,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> bool:
    """Prove the engine sees the real root, not a phantom: a random 0600
    marker in each directory read by the container, a file written back and
    found on the host owned by this user (FR-022). Every marker is removed on
    every path; one that cannot be (a file a badly mapped mount handed to
    another user, in a sticky directory) is named after the diagnosis, never
    instead of it. False after printing the remedy."""
    dirs = (spot.state, repos_dir)
    names = tuple(f".autop-probe-{os.urandom(8).hex()}" for _ in dirs)
    made: list[pathlib.Path] = []
    failure: engines.ProbeFailure | None = None
    try:
        for directory, name in zip(dirs, names, strict=True):
            try:
                fd = os.open(
                    directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                made.append(directory / name)
                with os.fdopen(fd, "w") as fh:
                    fh.write("autop root probe\n")
            except OSError as exc:
                # Refused on the host (created, written or closed: a full
                # disk), before any container ran.
                failure = engines.ProbeFailure(
                    directory, "host-unwritable", exc.strerror or str(exc)
                )
                break
        if failure is None:
            try:
                with Step(
                    f"Check that {engine.label} sees {answers.home}",
                    writer=ask.writer,
                    plain=not ask.interactive,
                ):
                    lines = container.probe(
                        spot,
                        image_ref,
                        repos_dir,
                        uid=os.getuid(),
                        gid=os.getgid(),
                        markers=(names[0], names[1]),
                        run=run,
                    )
            except container.DockerFailed as exc:
                text = str(exc)
                named = [d for d in dirs if str(d) in text]  # the longest is meant
                seen = max(named, key=lambda d: len(str(d)), default=spot.state)
                cause = "mounts-denied" if "Mounts denied" in text else "run-failed"
                failure = engines.ProbeFailure(seen, cause, text)
            else:
                failure = _probe_failure(lines, spot, repos_dir, names)
    finally:
        stuck: list[tuple[pathlib.Path, OSError]] = []
        for marker in made:
            for path in (marker, marker.with_name(marker.name + ".w")):
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    stuck.append((path, exc))
    if failure is None and stuck:
        path, exc = stuck[0]
        failure = engines.ProbeFailure(
            path.parent, "host-unwritable", f"cannot remove {path.name}: {exc}"
        )
    if failure is None:
        return True
    left = [
        f"The probe could not remove {path} ({exc.strerror or exc}); "
        f"remove it with `sudo rm -f {shlex.quote(str(path))}`."
        for path, exc in stuck
    ]
    _say_remedy(engine, failure, answers, spot, repos_dir, ask, left=left)
    return False


def _say_remedy(
    engine: engines.Engine,
    failure: engines.ProbeFailure,
    answers: Answers,
    spot: Spot,
    repos_dir: pathlib.Path,
    ask: Prompter,
    *,
    left: Sequence[str] = (),
) -> None:
    ask.say(
        engines.remedy(
            engine, failure, home=answers.home, state=spot.state, repos_dir=repos_dir
        )
    )
    for line in left:
        ask.say(line)
    ask.say(_resume(answers))


def _probe_failure(
    lines: Sequence[str],
    spot: Spot,
    repos_dir: pathlib.Path,
    names: Sequence[str],
) -> engines.ProbeFailure | None:
    """The first thing the probe's lines (and the host) say went wrong."""
    dirs = {"state": spot.state, "repos": repos_dir}
    causes = {"MISSING": "not-visible", "UNREADABLE": "unreadable"}
    for line in lines:
        word, _, rest = line.partition(" ")
        if word in causes and rest in dirs:
            return engines.ProbeFailure(dirs[rest], causes[word])
        if word == "UNWRITABLE" and rest in dirs:
            return engines.ProbeFailure(dirs[rest], "unwritable")
    expected = {"OK state", "OK-W state", "OK repos", "OK-W repos"}
    if not expected <= set(lines):
        return engines.ProbeFailure(
            spot.state, "run-failed", f"unexpected output {list(lines)!r}"
        )
    # Written inside, found outside, and owned by this user: an engine that
    # maps ids differently would hand the runner files it cannot later manage.
    for directory, name in zip(dirs.values(), names, strict=True):
        written = directory / f"{name}.w"
        try:
            owner = written.stat().st_uid
        except OSError:
            # Not "not-visible": the container read the marker, so this is
            # the host's own directory and must never get the rm -rf line.
            return engines.ProbeFailure(
                directory, "unwritable", "the file it wrote is not on the host"
            )
        if owner != os.getuid():
            return engines.ProbeFailure(
                directory, "unwritable", f"the file it wrote is owned by uid {owner}"
            )
    return None


def _image_ref(
    answers: Answers, ask: Prompter, *, run: Callable[..., subprocess.CompletedProcess]
) -> str:
    """Always immutable: the compose file pins what starts to what was resolved
    here, because a tag can be re-pointed under a running install. For the
    published image that is the registry digest; for `--build` it is the image
    ID, since a locally built image has no digest until it is pushed — and an ID
    names exact bytes on this machine, so it pins at least as tightly."""
    context = _build_context(answers)
    if context is not None:
        # `docker build` captures its output, so the operator would otherwise
        # watch an installer say nothing for minutes.
        with Step(
            f"Build the runner image from {context}",
            writer=ask.writer,
            plain=not ask.interactive,
        ):
            tag = container.build("autop/runner:local", context=context, run=run)
        return container.local_image_id(tag, run=run)
    image = answers.image or f"{DEFAULT_IMAGE}:{__version__}"
    # Docker draws its own pull progress on a terminal; the step only frames it.
    with Step(
        f"Pull {image}", writer=ask.writer, spin=False, plain=not ask.interactive
    ) as step:
        return container.resolve_digest(
            image, run=run, stream=ask.writer if step.live else None
        )


def _build_context(answers: Answers) -> pathlib.Path | None:
    """`--build`'s docker context is the working directory, so the flag quietly
    requires a runner checkout: `docker build -f <cwd>/deploy/Dockerfile <cwd>`
    from anywhere else fails with nothing an operator can act on. A read, so it
    runs alongside preflight as well as here — a wrong directory then costs
    neither an enrollment token nor a half-written state directory."""
    if not answers.build:
        return None
    context = pathlib.Path.cwd()
    dockerfile = context / "deploy" / "Dockerfile"
    if not dockerfile.exists():
        raise Abort(
            f"--build builds the image from the working directory and "
            f"{dockerfile} does not exist: run it from a clone of "
            "autop-dev/runner, or drop --build — the default install pulls the "
            "published image and needs no checkout at all"
        )
    return context


def _enroll_here(answers: Answers, spot: Spot, token: str) -> None:
    """The same exchange `autop runner enroll` performs, on the host, writing
    the credential 0600 before any later step can fail."""
    from autop_runner import cli  # deferred: cli imports this module
    from autop_runner.executor.settings import RuntimeSettings

    client = _client(answers.url, token, profile=RuntimeSettings.from_env().profile)
    try:
        reg = client.register(cli.report(RunnerConfig.load(spot.config)))
        if not reg.get("enrolled"):
            raise Abort(
                "Autop did not issue a credential for that token; create a new "
                "one in the console and run setup again"
            )
        credstore.save(
            spot.credential,
            credstore.Credential(
                url=client.url, runner_id=reg.get("runner_id"), token=client.token
            ),
        )
    finally:
        client.close()


def _start(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
    recreate: bool = False,
) -> str:
    if answers.mode == "container":
        with Step("Start the runner", writer=ask.writer, plain=not ask.interactive):
            container.up(spot, run=run, recreate=recreate)
        # Not before the container is recreated from the new compose file: an
        # installed runner's container binds it, and Docker would refuse to
        # restart that container after a reboot without it. Not after the
        # registration wait either: a runner that never registers is no reason
        # to keep the file (FR-015).
        _drop_legacy_identity(spot, ask)
        with Step(
            "Wait for the runner to register (up to 90s)",
            writer=ask.writer,
            plain=not ask.interactive,
        ):
            return container.wait_registered(spot, run=run, sleep=sleep)
    unit = service.install(
        spot,
        autop=_autop_path(),
        url=answers.url,
        system=platform.system(),
        home=pathlib.Path("~").expanduser(),
        run=run,
    )
    return f"installed and started {unit}"


def _summary(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    line: str,
    *,
    engine: engines.Engine | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    helper_unit: pathlib.Path | None = None,
) -> None:
    ask.say("")
    ask.say(line)
    for note in service.boot_notes(platform.system(), mode=answers.mode):
        ask.say(note)
    # `brew services` starts this user's default profile only.
    if (
        engine is not None
        and engine.colima_profile == "default"
        and _colima_local(engine)
    ):
        _colima_autostart(ask, run=run)
    ask.say("")
    ask.say(f"  config      {spot.config}")
    ask.say(f"  credential  {spot.credential} (0600, never printed)")
    if answers.mode == "container" and spot.compose is not None:
        ask.say(f"  home        {answers.home} (share this with the engine, not ~)")
        ask.say(f"  compose     {spot.compose}")
        if helper_unit is not None:
            log = service.helper_log(platform.system(), pathlib.Path("~").expanduser())
            ask.say(f"  helper      {helper_unit} · log {log}")
        ask.say(f"  providers   autop agent status{_home_flag(answers)}")
        ask.say(
            "  sign in     autop agent auth <provider>"
            f"{_home_flag(answers)} (when needed)"
        )
        ask.say(f"  drain       docker compose -f {spot.compose} stop")
        ask.say(f"  upgrade     autop runner setup --upgrade{_home_flag(answers)}")
        ask.say(
            f"  remove      docker compose -f {spot.compose} down, "
            "then revoke the runner in the console"
        )
    else:
        # The same three commands for the supervisor this platform uses: they
        # existed only in a comment inside a unit file the operator is told not
        # to hand-edit.
        for line in _host_lifecycle(platform.system()):
            ask.say(line)
    old = _existing_config(spot)
    if old is not None and old.mobile is not None:
        ask.say("")
        ask.say("Mobile doctor:")
        report = setup_mobile.mobile_probe.probe(
            old.mobile, flutter_root=spot.root / "toolchains", run=run
        )
        for doctor_line in setup_mobile.doctor_lines(report):
            ask.say(f"  {doctor_line}")
    ask.say(f"  console     {CONSOLE}")


def _install_helper(
    answers: Answers,
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> pathlib.Path:
    """The host helper that restarts the runner when the console asks (control
    spec 028 US6), reinstalled on every run so `helper.json` names the command
    and version now installed; the `previous` an upgrade left is kept."""
    path = spot.host_state / helper.HELPER
    try:
        previous = json.loads(path.read_text()).get("previous")
    except (OSError, ValueError, AttributeError):
        previous = None
    record = {
        "installer": _installer_kind(run),
        "autop": str(_autop_path()),
        "version": __version__,
        "installed_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "previous": previous,
    }
    with Step(
        "Install the runner helper", writer=ask.writer, plain=not ask.interactive
    ):
        write_private(path, json.dumps(record))
        # Discovery only: the host never reads this container-writable copy.
        write_private(
            spot.state / helper.HELPER, json.dumps({"installer": record["installer"]})
        )
        return service.install_helper(
            autop=_autop_path(),
            home=answers.home,
            system=platform.system(),
            user_home=pathlib.Path("~").expanduser(),
            docker=_docker_path(),
            run=run,
            # Under the helper's unattended upgrade (US7) launchd's reload
            # (`bootout`) would kill the helper running it; it re-executes
            # itself as the new package instead. systemd's `enable --now`
            # leaves a running unit alone.
            load=platform.system() != "Darwin"
            or os.environ.get(helper.UNATTENDED) != "1",
        )


def _docker_path() -> pathlib.Path | None:
    """The `docker` setup itself ran, resolved now: the helper's service
    environment has no shell `PATH` to find it in (`/snap/bin`, `~/.docker/bin`)."""
    found = shutil.which("docker")
    return pathlib.Path(found).absolute() if found else None


def _installer_kind(run: Callable[..., subprocess.CompletedProcess]) -> str:
    """`uv`, `pipx`, `venv` or `unknown`: the installer US5's `--upgrade`
    upgrades through, so the helper's rollback uses the same one (FR-025)."""
    found = selfupdate.detect(run=run)
    return found.kind if found else "unknown"


def _host_drain(system: str) -> str:
    if system == "Darwin":
        return f"launchctl kill SIGTERM gui/$(id -u)/{service.LAUNCHD_LABEL}"
    return f"systemctl --user stop {service.SYSTEMD_UNIT.removesuffix('.service')}"


def _host_lifecycle(system: str) -> list[str]:
    if system == "Darwin":
        gui = f"gui/$(id -u)/{service.LAUNCHD_LABEL}"
        return [
            f"  unit        ~/Library/LaunchAgents/{service.LAUNCHD_LABEL}.plist",
            f"  drain       {_host_drain(system)}",
            "  upgrade     autop runner setup --upgrade",
            f"  remove      launchctl bootout {gui} and delete that file, "
            "then revoke the runner in the console",
        ]
    unit = service.SYSTEMD_UNIT.removesuffix(".service")
    return [
        f"  unit        ~/.config/systemd/user/{service.SYSTEMD_UNIT}",
        f"  drain       {_host_drain(system)}",
        "  upgrade     autop runner setup --upgrade",
        f"  remove      systemctl --user disable --now {unit}, "
        "then revoke the runner in the console",
    ]


def _autop_path() -> pathlib.Path:
    """The command the service unit will exec; `which` first, because the
    wizard may be running from a venv shim that the supervisor cannot see."""
    return pathlib.Path(shutil.which("autop") or sys.argv[0]).resolve()


def _direct_host_warning() -> str:
    from autop_runner.cli import DIRECT_HOST_WARNING  # one wording, FR-026

    return DIRECT_HOST_WARNING


# ── Colima (US4): every `colima`/`brew` command runs only on consent ─────────


def _colima_config(engine: engines.Engine) -> colima.ColimaConfig:
    profile = engine.colima_profile or "default"
    return colima.read_config(colima.config_path(profile, endpoint=engine.endpoint))


def _colima_local(engine: engines.Engine) -> bool:
    """Whether the endpoint is this machine's own socket for the profile that
    `colima stop/start -p` would restart (FR-033): a daemon only named colima
    behind TCP or SSH is another machine's, and `docker ps` lists its
    containers, not the ones a local restart would stop."""
    return colima.local_profile(engine.endpoint) == (engine.colima_profile or "default")


def _colima_choice(
    engine: engines.Engine,
    answers: Answers,
    spot: Spot,
    repos_dir: pathlib.Path,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
) -> str | pathlib.Path | None:
    """After a failed probe on Colima, at a terminal: add the root and restart
    (`"restarted"`), a new `--home` inside a writable mount, or nothing."""
    config = _colima_config(engine)
    # Only from a parse that is exact, and never over an install under this
    # home: a restart would stop its runner before the drain, and a new home
    # would ask for a second token and leave the first runner undrained.
    installed = _enrolled(spot) or bool(spot.compose and spot.compose.exists())
    try:
        proposal = colima.propose(
            config, home=answers.home, state=spot.state, repos_dir=repos_dir
        )
    except ValueError:
        # The remedy already said Lima cannot mount it. A root with a space
        # was asked for again before the probe (S4.8); a clones directory is
        # the flag's to fix.
        return None
    usable = config.exact and not installed and _colima_local(engine)
    options: list[str] = []
    add = ""
    if usable:
        # With nothing to add (the parse says the root is covered, the probe
        # says it is not), a restart that repeats the mounts is still offered.
        named = " and ".join(str(p) for p in proposal.add_mounts)
        add = (
            f"Add {named} to Colima's mounts and restart it"
            if named
            else "Restart Colima so the VM picks up its mounts"
        )
        options.append(add)
    inside = (
        f"Use --home {proposal.home_inside}" if proposal.home_inside and usable else ""
    )
    if inside:
        options.append(inside)
    if not options:
        return None
    stop = "Stop here"
    choice = ask.choose("How do you want to proceed?", [*options, stop], default=stop)
    if choice == add:
        mounts = colima.restart_mounts(config, proposal)
        return (
            "restarted"
            if _colima_restart(engine, mounts, ask, run=run, sleep=sleep)
            else None
        )
    if choice == inside:
        return proposal.home_inside
    return None


def _home_without_spaces(ask: Prompter) -> pathlib.Path | None:
    """A new root for Colima, asked until it has no space; empty stops."""
    while True:
        typed = ask.ask("Root directory without spaces (empty to stop)", default="")
        if not typed:
            return None
        if " " not in typed:
            return pathlib.Path(typed).expanduser().absolute()
        ask.say(colima.LIMA_SPACES.format(path=typed) + ".")


def _colima_restart(
    engine: engines.Engine,
    mounts: list[colima.Mount],
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
    cpu: int | None = None,
    memory: int | None = None,
) -> bool:
    """Stop and start the profile with `mounts` (every existing one plus the
    additions), after a second consent when other containers would stop."""
    names = container.running(run)
    if names and not ask.confirm(
        f"Restarting Colima stops: {', '.join(names)}. Continue?", default=False
    ):
        return False
    profile = engine.colima_profile or "default"
    plain = not ask.interactive
    with Step(f"Stop Colima profile {profile}", writer=ask.writer, plain=plain):
        container.check(run, colima.stop_argv(profile), what="colima stop")
    start = colima.start_argv(profile, mounts, cpu=cpu, memory=memory)
    with Step(f"Start Colima profile {profile}", writer=ask.writer, plain=plain):
        container.check(run, start, what="colima start")
        if not container.wait_daemon(run, sleep):
            raise container.DockerFailed(
                f"Colima profile {profile} started, but Docker did not answer "
                "within 120 s"
            )
    return True


def _host_mem_gib(run: Callable[..., subprocess.CompletedProcess]) -> int | None:
    if platform.system() == "Darwin":
        done = run(
            ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=False
        )
        out = (done.stdout or "").strip()
        return int(out) // 2**30 if done.returncode == 0 and out.isdigit() else None
    try:
        meminfo = pathlib.Path("/proc/meminfo").read_text()
    except OSError:
        return None
    for row in meminfo.splitlines():
        if row.startswith("MemTotal:") and row.split()[1].isdigit():
            return int(row.split()[1]) // 2**20  # kB
    return None


def _colima_resources(
    engine: engines.Engine,
    answers: Answers,
    spot: Spot,
    repos_dir: pathlib.Path,
    plan: Plan,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
) -> bool:
    """A note when the profile is smaller than the plan's jobs need; resized
    only at a restart the operator consents to, never on its own (FR-031).
    True when it restarted Colima."""
    host_mem = _host_mem_gib(run)
    profile = engine.colima_profile or "default"
    # The profile's own `colima list --json` entry (S4.5); `docker info` when
    # the list does not show it.
    entry = next((p for p in colima.profiles(run) if p.name == profile), None)
    have_cpu = (entry.cpus if entry else None) or engine.ncpu
    have_bytes = (entry.memory if entry else None) or engine.mem_bytes
    if have_cpu is None or have_bytes is None or host_mem is None:
        return False
    cpu, mem = colima.recommend(
        plan.max_jobs, host_cpus=os.cpu_count() or 1, host_mem_gib=host_mem
    )
    if have_cpu >= cpu and have_bytes >= mem * 2**30:
        return False
    # Never shrink either: whole GiB for `--memory`, rounded up from the bytes.
    cpu, mem = max(cpu, have_cpu), max(mem, math.ceil(have_bytes / 2**30))
    # Floored to 0.01 GiB, so a shortfall never prints as the recommendation.
    have_mem = f"{math.floor(have_bytes / 2**30 * 100) / 100:g}"
    ask.say(
        f"Colima profile {profile} has {have_cpu} CPUs / {have_mem} GiB; "
        f"{plan.max_jobs} job(s) at a time: recommended {cpu} CPUs / {mem} GiB"
    )
    config = _colima_config(engine)
    # A restart here would stop an installed runner before step 6's drain.
    installed = spot.compose is not None and spot.compose.exists()
    if installed:
        ask.say("Apply it at a Colima restart after the runner drains.")
    if (
        installed
        or not ask.interactive
        or not config.exact
        or not _colima_local(engine)
        or not ask.confirm(
            f"Restart Colima profile {profile} now with {cpu} CPUs / {mem} GiB, "
            "keeping its mounts?",
            default=False,
        )
    ):
        return False
    # No later restart happens in this run: the consented one is now. It keeps
    # every mount and adds the root should the parse have missed its cover
    # (the probe, not the parse, said it is visible).
    try:
        proposal = colima.propose(
            config, home=answers.home, state=spot.state, repos_dir=repos_dir
        )
    except ValueError:
        proposal = None
    mounts = colima.restart_mounts(config, proposal)
    return _colima_restart(
        engine, mounts, ask, run=run, sleep=sleep, cpu=cpu, memory=mem
    )


def _start_stopped_colima(
    result: list[preflight.Check],
    answers: Answers,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
) -> list[preflight.Check]:
    """No daemon, Colima installed and its profile stopped: start it on consent
    and check again (FR-034). Under `--yes` the unmet message stands. Without
    the Docker CLI nothing would answer: the install path adds it (FR-036)."""
    docker = next((c for c in result if c.name == "docker"), None)
    if (
        answers.mode != "container"
        or docker is None
        or docker.ok
        or not ask.interactive
        or not colima.installed(shutil.which)
        or not preflight.docker_cli(shutil.which)
    ):
        return result
    profile = _context_profile(run)
    if profile is None:
        return result
    stopped = [
        p for p in colima.profiles(run) if p.name == profile and p.status != "Running"
    ]
    if not stopped or not ask.confirm(
        f"Colima is installed but not running. Start profile {profile} now?",
        default=True,
    ):
        return result
    with Step(
        f"Start Colima profile {profile}", writer=ask.writer, plain=not ask.interactive
    ):
        container.check(run, colima.start_argv(profile), what="colima start")
        container.wait_daemon(run, sleep)
    return preflight.checks(answers.mode, run=run)


def _context_profile(run: Callable[..., subprocess.CompletedProcess]) -> str | None:
    """The Colima profile `docker` talks to. DOCKER_HOST beats the context,
    as for `docker` itself; the default profile unless the context names
    another (S4.6); another engine's context (Docker Desktop stopped) is not
    Colima's to start. A host that is not this user's own socket (TCP, SSH,
    another user's `.colima`) is not one `colima start -p` would bring up
    (FR-033)."""
    host = os.environ.get("DOCKER_HOST", "")
    if host:
        return colima.local_profile(host)
    context = (preflight._command(run, ["docker", "context", "show"]) or "").strip()
    if context in {"", "default", "colima"}:
        return "default"
    return context.removeprefix("colima-") if context.startswith("colima-") else None


def _colima_autostart(
    ask: Prompter, *, run: Callable[..., subprocess.CompletedProcess]
) -> None:
    """Boot persistence on macOS with Colima from Homebrew (FR-032)."""
    brew, binary = shutil.which("brew"), shutil.which("colima")
    if (
        platform.system() != "Darwin"
        or not ask.interactive
        or brew is None
        or binary is None
        or pathlib.Path(binary).parent != pathlib.Path(brew).parent
        or colima.brew_service_started(run)
    ):
        return
    if ask.confirm(
        "Start Colima at login with `brew services start colima`?", default=True
    ):
        try:
            container.check(run, colima.autostart_argv(), what="brew services start")
        except container.DockerFailed as exc:
            ask.say(f"setup: {exc}")


def _engine_missing(
    result: list[preflight.Check],
    answers: Answers,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
) -> int | None:
    """No engine answers: start Docker Desktop or install Colima with consent
    (`--install-engine` under `--yes`), else print the commands and exit 3.
    None when an engine now runs and preflight should run again (FR-036 to FR-043)."""
    unmet = preflight.unmet_message(result)
    if os.environ.get("DOCKER_HOST"):
        # `docker` talks to that host, not to an engine started here.
        ask.say(unmet)
        ask.say(f"DOCKER_HOST={os.environ['DOCKER_HOST']} does not answer.")
        if not ask.interactive and not answers.install_engine:
            ask.say("--install-engine does not apply while DOCKER_HOST is set")
        return EXIT_PREREQ
    if platform.system() != "Darwin":
        try:
            release = engine_install.OS_RELEASE.read_text()
        except OSError:
            release = ""
        installed = engine_install.engine_installed(shutil.which)
        ask.say(unmet)
        ask.say("Set up Docker Engine yourself (setup never runs sudo):")
        for line in engine_install.linux_commands(release, installed=installed):
            ask.say(f"  {line}")
        if not ask.interactive and not answers.install_engine:
            ask.say("--install-engine does not apply on Linux: setup never runs sudo")
        return EXIT_PREREQ
    plain = not ask.interactive
    if engine_install.docker_desktop_installed():
        if not _consented(
            answers,
            ask,
            "Docker Desktop is installed but not running. Start it?",
            unmet,
            "pass --install-engine to let setup start Docker Desktop",
        ):
            return EXIT_PREREQ
        try:
            with Step("Start Docker Desktop", writer=ask.writer, plain=plain):
                container.check(
                    run,
                    engine_install.launch_docker_desktop_argv(),
                    what="open -a Docker",
                )
                if not container.wait_daemon(run, sleep):
                    raise container.DockerFailed(
                        "Docker Desktop did not answer within 120 s"
                    )
        except container.DockerFailed as exc:
            ask.say(f"setup: {exc}")
            ask.say("Start Docker Desktop, wait for it, then run the installer again.")
            return EXIT_PREREQ
        return None
    cpu = memory = None
    host_mem = _host_mem_gib(run)
    if host_mem is not None:
        cpu, memory = colima.recommend(
            1, host_cpus=os.cpu_count() or 1, host_mem_gib=host_mem
        )
    macos_major = engine_install.macos_major(platform.mac_ver)
    # The profile the effective context names, whose daemon `wait_daemon`
    # asks; another engine's context is left to Colima's own switch on start.
    profile = _context_profile(run) or "default"
    plan = engine_install.macos_plan(
        home=answers.home,
        cpu=cpu,
        memory=memory,
        macos_major=macos_major,
        profile=profile,
    )
    entry = (
        next((p for p in colima.profiles(run) if p.name == profile), None)
        if colima.installed(shutil.which)
        else None
    )
    existing = entry is not None
    rebuilt = True
    if entry is not None:
        start = _existing_colima_start(
            entry,
            answers.home,
            cpu=cpu,
            memory=memory,
            macos_major=macos_major,
            profile=profile,
        )
        if start is None:
            # Its mounts cannot be repeated: the file is edited, as US4 says.
            rebuilt = False
            start = [*colima.start_argv(profile), "--edit"]
        # Colima ignores `colima start` and its flags on a running VM: the
        # root is mounted only after a stop (FR-037).
        changes = start != colima.start_argv(profile)
        stop = [colima.stop_argv(profile)] if entry.status == "Running" else []
        plan = [plan[0], *(stop if changes else []), start]
    if existing and preflight.docker_cli(shutil.which):
        # Installed: nothing to install. A terminal was already asked by US4's
        # offer. Without the Docker CLI the install below adds it (FR-036).
        start = colima.start_argv(profile)
        if ask.interactive or not _consented(
            answers, ask, "", unmet, "pass --install-engine to let setup start Colima"
        ):
            if ask.interactive:
                ask.say(unmet)
            return EXIT_PREREQ
        try:
            with Step(
                f"Start Colima profile {profile}", writer=ask.writer, plain=plain
            ):
                container.check(run, start, what="colima start")
                if not container.wait_daemon(run, sleep):
                    raise container.DockerFailed(
                        "Colima started, but Docker did not answer within 120 s"
                    )
        except container.DockerFailed as exc:
            ask.say(f"setup: {exc}")
            ask.say(
                f"Start it yourself, then run the installer again: {shlex.join(start)}"
            )
            return EXIT_PREREQ
        return None
    manual = [f"  {line}" for line in engine_install.manual_commands(plan)]
    if " " in str(answers.home):
        ask.say(unmet)
        ask.say(colima.LIMA_SPACES.format(path=answers.home) + ".")
        if not ask.interactive and not answers.install_engine:
            ask.say("--install-engine does not apply to a root with a space")
        return EXIT_PREREQ
    if not rebuilt:
        # A bare start would leave the root unshared: refuse before installing.
        config = colima.colima_home() / profile / "colima.yaml"
        ask.say(unmet)
        ask.say(
            f"{config} is missing or not read exactly (a flow-style `mounts:` "
            "list or a `mountPoint`), so setup cannot add the root to Colima "
            f"profile {profile} without dropping its mounts. Install and start it "
            f"yourself, adding {answers.home} under `mounts:` as a writable "
            "entry and keeping every entry already there (never ~):"
        )
        for line in manual:
            ask.say(line)
        if not ask.interactive and not answers.install_engine:
            ask.say("--install-engine does not apply to a profile setup cannot read")
        return EXIT_PREREQ
    if engine_install.homebrew(shutil.which) is None:
        ask.say(unmet)
        for line in [*engine_install.homebrew_hint(), *manual]:
            ask.say(line)
        if not ask.interactive and not answers.install_engine:
            ask.say("--install-engine needs Homebrew: install it, then pass the flag")
        return EXIT_PREREQ
    if not _consented(
        answers,
        ask,
        "No container engine is running. Install Colima (open source, installed "
        "with Homebrew) with the Docker CLI and Compose plugin, and start it?",
        unmet,
        "pass --install-engine to let setup install Colima",
    ):
        ask.say("To install it yourself:")
        for line in manual:
            ask.say(line)
        return EXIT_PREREQ
    install, *stop, start = plan
    try:
        prefix = engine_install.brew_prefix(run)
        if prefix is None:
            raise container.DockerFailed("brew --prefix failed")
        with Step("Install Colima, Docker and Compose", writer=ask.writer, plain=plain):
            container.check(run, install, what="brew install")
        with Step("Link the Compose plugin", writer=ask.writer, plain=plain):
            try:
                engine_install.link_compose_plugin(prefix, run=run)
            except OSError as exc:
                raise container.DockerFailed(
                    f"linking the Compose plugin failed: {exc}"
                ) from exc
        if stop:
            _stop_running_colima(stop[0], profile, ask, run=run)
        with Step(f"Start Colima profile {profile}", writer=ask.writer, plain=plain):
            container.check(run, start, what="colima start")
            if not container.wait_daemon(run, sleep):
                raise container.DockerFailed(
                    "Colima started, but Docker did not answer within 120 s"
                )
    except container.DockerFailed as exc:
        ask.say(f"setup: {exc}")
        ask.say("Finish the install yourself, then run the installer again:")
        for line in manual:
            ask.say(line)
        return EXIT_PREREQ
    return None


def _existing_colima_start(
    entry: colima.Profile,
    home: pathlib.Path,
    *,
    cpu: int | None,
    memory: int | None,
    macos_major: int,
    profile: str = "default",
) -> list[str] | None:
    """The existing profile, started after the install (FR-037): every
    mount it has plus the root writable (`--mount` replaces the list), never
    smaller than it is, on the VM type it was created with (Colima fixes it
    then) or `vz`/`virtiofs` on macOS 13 or newer. Without an exact parse its
    mounts cannot be repeated without dropping one: None, and no install.
    Before macOS 13 neither `--vm-type` nor `--mount-type` is passed."""
    config = colima.read_config(colima.colima_home() / profile / "colima.yaml")
    if not config.exact:
        return None
    try:
        proposal = colima.propose(config, home=home, state=home, repos_dir=home)
    except ValueError:
        proposal = None  # a root with a space is refused before any start
    if cpu is not None and entry.cpus:
        cpu = max(cpu, entry.cpus)
    if memory is not None and entry.memory:
        memory = max(memory, math.ceil(entry.memory / 2**30))
    if macos_major < 13:
        vm, mount_type = None, None  # whatever the profile has (FR-044)
    elif config.vm_type:
        vm, mount_type = config.vm_type, config.mount_type
    else:
        vm, mount_type = "vz", "virtiofs"
    return colima.start_argv(
        profile,
        colima.restart_mounts(config, proposal),
        cpu=cpu,
        memory=memory,
        vm=vm,
        mount_type=mount_type,
    )


def _stop_running_colima(
    stop: list[str],
    profile: str,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> None:
    """Stop the running profile so its start applies the root mount,
    after a second consent when containers in it would stop, as US4's restart
    asks. Its socket is asked directly: no context points at it before the
    Docker CLI was installed. Unlisted, every container counts as stopping."""
    sock = colima.colima_home() / profile / "docker.sock"
    try:
        names = container.running(run, host=f"unix://{sock}")
        question = f"Restarting Colima stops: {', '.join(names)}." if names else ""
    except container.DockerFailed:
        question = "Restarting Colima stops every container running in it."
    if question and not ask.confirm(f"{question} Continue?", default=False):
        raise container.DockerFailed(
            f"Colima profile {profile} is running and was not restarted to mount "
            "the root"
        )
    with Step(
        f"Stop Colima profile {profile}", writer=ask.writer, plain=not ask.interactive
    ):
        container.check(run, stop, what="colima stop")


def _consented(
    answers: Answers, ask: Prompter, question: str, unmet: str, flag: str
) -> bool:
    """A terminal asks; `--yes` installs or starts nothing without
    `--install-engine` (FR-042), and says so under the unmet message."""
    if ask.interactive:
        if ask.confirm(question, default=True):
            return True
        ask.say(unmet)
        return False
    if answers.install_engine:
        return True
    ask.say(unmet)
    ask.say(flag)
    return False
