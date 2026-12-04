"""`autop runner helper`: the host-side service that restarts the runner when
the console asks (control spec 028 US6).

The runner container is confined — no Docker socket, every capability dropped
— so it cannot stop or recreate itself. This helper runs as the operator's user
on the host (a LaunchAgent or a systemd user unit `autop runner setup`
installs), watches the state directory for the marker the idle runner leaves
(`control-request.json`, every 15 s), polls `GET /control` (every 30 s) with the
runner credential already on the host, reports `started`, and acts only when
the plane answers `running` — or, for the marker only, when the plane did not
answer within a minute (F028-14). A restart is `docker compose stop` (safe: the
idle runner exits at once; force: `-t 10`, so a hung runner is killed), then
`up -d` and the wait for `registered:`. Nothing changed, so nothing is rolled
back.

Host execution records (the compose file, helper metadata, backups and locks)
live in `<home>/runner-host`, outside every container mount. The shared
`helper.json` is discovery information only and is never read by this service.

An upgrade (US7) backs up `compose.yml`, runs `autop runner setup --upgrade
--yes --to-version <v>` unattended (force: after `stop -t 10`), and on success
records the previous version and image in `helper.json` and re-executes itself
as the new package. On any failure it reinstalls the previous version through
the recorded installer, restores the compose file, starts the old runner and
reports whether it registered; the backup outlives a helper killed mid-upgrade,
so the next start rolls back what it left, once it stopped a wizard that
outlived the helper. No argv starts with `sudo`; log lines name actions,
versions, states and file names, never the credential.

Every poll pass the plane answers also posts a `host` load sample (US9): the
host's load, memory and the `home`/`repos` disks, the runner container's root
filesystem as `engine`, and Docker's storage totals read at most every ten
minutes — labels and numbers only.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any, NoReturn

import httpcore
import httpx

from autop_runner import __version__, credstore, load
from autop_runner.client import PlaneClient, PlaneError, PlaneUnavailable
from autop_runner.redact import redact_text
from autop_runner.setup import (
    container,
    hygiene,
    isolation_migrate,
    selfupdate,
    service,
)
from autop_runner.setup.layout import Spot, layout, make_private, write_private
from autop_runner.worker import Backoff

MARKER = "control-request.json"
HELPER = "helper.json"
# Held over a whole pass, so the service and a `helper --once` run by hand
# never act on the same request together.
LOCK = hygiene.HELPER_LOCK
BACKUP = "compose.yml.previous"
# `helper.json` as it was before the wizard rewrote it: the version and the
# installer a rollback restores, also for a helper that died mid-upgrade.
HELPER_BACKUP = "helper.json.previous"
# The backup pair being put in place: once written, the staged copies are the
# backups, so a helper killed between the two replacements is finished by the
# next start instead of leaving one new and one old backup (FR-033).
COMMIT = "backup.commit"
# Locked by the helper and inherited by the wizard, holding the wizard's pid:
# held with no helper running is a wizard that outlived it.
WIZARD = hygiene.UPGRADE_LOCK
MARKER_POLL_SECONDS = 15
PLANE_POLL_SECONDS = 30
START_REPORT_SECONDS = 60
TERMINAL_REPORT_SECONDS = 600
FORCE_STOP_SECONDS = 10
# `docker system df` walks every image and volume: read at most this often.
DF_SECONDS = 600
ENGINE_DF_SECONDS = 10
HYGIENE_DAILY_SECONDS = 86400
HYGIENE_LOW_SECONDS = 3600
# A report's request timeout, cut to what its retry budget has left.
REPORT_REQUEST_SECONDS = 20.0
# A poll's whole request, inside one marker interval, so an unresponsive
# plane never delays the next marker check.
POLL_REQUEST_SECONDS = 10.0
VERSION = re.compile(r"^[0-9]+(\.[0-9]+)*$")
# The unattended `autop runner setup --upgrade`: a drain, a pull, a restart.
SETUP_TIMEOUT = 1800
# How long a killed wizard's group has to close its output pipes.
REAP_SECONDS = 10
# Whether the runner a crashed upgrade left is up, asked once at start.
RECOVER_SECONDS = 10
# Set for the wizard the helper runs: it must not reload the helper's service.
UNATTENDED = "AUTOP_HELPER_UPGRADE"
ACTIONS = ("restart", "upgrade")
MODES = ("safe", "force")
LOG = logging.getLogger("autop.helper")


def _client(
    url: str,
    token: str,
    timeout: float | None = None,
    trace: Callable[[str, dict[str, Any]], None] | None = None,
) -> PlaneClient:
    if timeout is None:
        return PlaneClient(url, token, trace=trace)
    return PlaneClient(url, token, timeout=timeout, read=timeout, trace=trace)


class _Fence:
    """Ends one plane request's network I/O at its deadline. As httpcore's
    trace hook it holds every connection the request opens; `cut()` shuts
    them down, so a blocked send or a trickling receive returns at once, and
    from then on a connection that completes is shut too and no request
    headers or body are sent: nothing reaches the plane after the deadline."""

    _OPENED = (
        "connect_tcp.complete",
        "connect_unix_socket.complete",
        "start_tls.complete",
    )
    _SENDS = (".send_request_headers.started", ".send_request_body.started")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cut = False
        self._streams: list[Any] = []

    def trace(self, name: str, info: dict[str, Any]) -> None:
        stream = info.get("return_value") if name.endswith(self._OPENED) else None
        with self._lock:
            if stream is not None:
                self._streams.append(stream)
            cut = self._cut
        if cut and (stream is not None or name.endswith(self._SENDS)):
            if stream is not None:
                self._shut(stream)
            raise httpcore.NetworkError("the request's deadline passed")

    def cut(self) -> None:
        with self._lock:
            self._cut = True
            streams = list(self._streams)
        for stream in streams:
            self._shut(stream)

    @staticmethod
    def _shut(stream: Any) -> None:
        # The plain socket's shutdown, under any TLS layer: it wakes a
        # thread blocked on the socket, which `close()` alone does not.
        with contextlib.suppress(Exception):
            sock = stream.get_extra_info("socket")
            if isinstance(sock, socket.socket):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _within(
    seconds: float, call: Callable[[], Any], cut: Callable[[], None] | None = None
) -> Any:
    """`call()`'s result or exception, or `PlaneUnavailable` once `seconds`
    passed. httpx bounds each connect, write and read, not their sum, so the
    request runs on a daemon thread; at the deadline `cut()` ends its I/O and
    the thread returns on its own, closing its client, without being waited
    on."""
    outcome: list[tuple[bool, Any]] = []

    def target() -> None:
        try:
            outcome.append((True, call()))
        except BaseException as exc:  # noqa: BLE001 — re-raised by the caller
            outcome.append((False, exc))

    worker = threading.Thread(target=target, name="autop-helper-plane", daemon=True)
    worker.start()
    worker.join(seconds)
    if not outcome and cut is not None:
        cut()
    if not outcome:
        raise PlaneUnavailable(f"Autop did not answer within {seconds:g}s")
    done, value = outcome[0]
    if done:
        return value
    raise value


def _invalid(action: Any, mode: Any, version: Any) -> str | None:
    # Only a value this helper knows is named back: anything else in the
    # marker could be a secret pasted there, so it never reaches a log or report.
    if action not in ACTIONS:
        return "unknown action" if action is not None else "no action"
    if mode not in MODES:
        return "unknown mode" if mode is not None else "no mode"
    if version is not None and not (
        isinstance(version, str) and VERSION.fullmatch(version)
    ):
        return "the version is not a release number"
    if action == "upgrade" and version is None:
        return "an upgrade names no version"
    return None


def _back_up(
    state: pathlib.Path,
    pairs: list[tuple[pathlib.Path, str]],
    drop: tuple[str, ...] = (),
) -> None:
    """Each `source` copied to its backup and each `drop` backup removed, all
    or none at all: a copy that fails midway (a full disk) never leaves a
    partial backup, and a helper killed between the replacements never a pair
    from two upgrades, for a rollback to restore (FR-033)."""
    _settle(state)
    staged: list[pathlib.Path] = []
    plan = {"replace": [name for _, name in pairs], "remove": list(drop)}
    try:
        for source, name in pairs:
            staged.append(state / f"{name}.tmp")
            shutil.copy2(source, staged[-1])
        write_private(state / COMMIT, json.dumps(plan))
    except OSError:
        for tmp in [*staged, state / f"{COMMIT}.tmp"]:
            tmp.unlink(missing_ok=True)
        raise
    _settle(state)


def _settle(state: pathlib.Path) -> None:
    """A committed backup pair finished (each staged copy moved into place,
    each dropped backup removed), an uncommitted one's staged copies
    discarded. Repeatable: a pass killed midway is finished by the next."""
    if (state / COMMIT).exists():
        try:
            plan = json.loads((state / COMMIT).read_text())
        except (OSError, ValueError):
            plan = {}
        plan = plan if isinstance(plan, dict) else {}
        names = (BACKUP, HELPER_BACKUP)
        for name in plan.get("replace") or ():
            if name in names and (state / f"{name}.tmp").exists():
                os.replace(state / f"{name}.tmp", state / name)
        for name in plan.get("remove") or ():
            if name in names:
                (state / name).unlink(missing_ok=True)
        (state / COMMIT).unlink(missing_ok=True)
    for name in (BACKUP, HELPER_BACKUP):
        (state / f"{name}.tmp").unlink(missing_ok=True)


def _last_setup_line(text: str | None) -> str:
    """The wizard's own cause: the last `setup: ` line it printed."""
    for line in reversed((text or "").splitlines()):
        if line.startswith("setup: "):
            return line.strip()
    return ""


def _pinned_image(compose: pathlib.Path) -> str | None:
    """The digest the compose file pins (`image: repo@sha256:…`)."""
    try:
        text = compose.read_text()
    except OSError:
        return None
    found = re.search(r"^\s*image:\s*(\S+)\s*$", text, re.MULTILINE)
    return found.group(1) if found else None


def run_group(
    argv: list[str],
    *,
    timeout: float,
    env: dict[str, str],
    popen: Callable[..., Any] = subprocess.Popen,
    killpg: Callable[[int, int], None] = os.killpg,
    hold: int | None = None,
) -> subprocess.CompletedProcess:
    """`argv` in a session of its own with its output captured, stderr merged
    into stdout in the order it was written, so its last `setup: ` line is the
    last one it printed (FR-032). Past `timeout` the whole process group is
    killed and the wizard reaped before `TimeoutExpired` is raised: no
    installer or docker command it started keeps changing the host while the
    rollback runs (FR-032). `hold`, the locked `WIZARD` file, is inherited by
    the wizard, which writes its own pid in it before it runs, so a helper
    that died at any point after the spawn leaves the pid a later one stops
    (FR-033)."""
    if hold is not None:
        # The pid is the wizard's: `exec` keeps it. Unwritten, nothing runs.
        script = f'printf %s "$$" 1<>/dev/fd/{hold} && exec "$@"'
        argv = ["/bin/sh", "-c", script, "autop-upgrade", *argv]
    with popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        start_new_session=True,
        pass_fds=() if hold is None else (hold,),
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                killpg(proc.pid, signal.SIGKILL)
            except (PermissionError, ProcessLookupError):
                proc.kill()
            # The pipes close once every process that inherited them is gone;
            # one that left the group is not waited on past the bound.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=REAP_SECONDS)
            proc.wait()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


class Helper:
    def __init__(
        self,
        spot: Spot,
        *,
        home: pathlib.Path,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        client: Callable[..., Any] = _client,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        execv: Callable[..., Any] = os.execv,
        log: logging.Logger = LOG,
        wizard: Callable[..., subprocess.CompletedProcess] = run_group,
        killpg: Callable[[int, int], None] = os.killpg,
        system: str = platform.system(),
        meminfo: pathlib.Path = load.MEMINFO,
    ):
        self.spot, self.home = spot, home
        # Consume the explicit self-update handoff before recovery, Docker,
        # hygiene or the wizard can start a child. Ordinary starts still
        # reload the on-disk credential for each request.
        self._handoff = (
            credstore.load(isolation_migrate.credential_path(spot))
            if os.environ.pop(selfupdate.HELPER_HANDOFF, None) == "1"
            else None
        )
        os.environ.pop(credstore.ENV_TOKEN, None)
        os.environ.pop(credstore.ENV_ENROLL_TOKEN, None)
        self.run, self.client, self.sleep, self.clock = run, client, sleep, clock
        self.wizard, self.killpg = wizard, killpg
        self.execv, self.log = execv, log
        self.system, self.meminfo = system, meminfo
        self.passes = 0
        # Recovery that has not run yet (another helper held the pass) or met
        # a wizard that outlived the helper and could not be stopped yet:
        # retried at each pass, which acts on nothing until it ran (FR-033).
        self.interrupted = False
        # Docker's totals and when they were last read; a failed read is kept
        # as `None` until the next read, never an older answer.
        self.docker: dict | None = None
        self.docker_read_at: float | None = None
        self.last_hygiene: dict | None = None
        self.last_hygiene_at: float | None = None
        self.last_low_at: float | None = None
        self.upgrade_lock: int | None = None
        self.helper_lock: int | None = None

    def run_forever(self) -> None:
        self.log.info("autop helper %s watching %s", __version__, MARKER)
        try:
            self.recover()
        except Exception as exc:  # noqa: BLE001 — the service outlives a recovery
            self.log.warning("recovery failed (%s)", type(exc).__name__)
        if self.last_hygiene_at is None:
            self._hygiene("start")
        while True:
            began = self.clock()
            try:
                self.once()
            except Exception as exc:  # noqa: BLE001 — the service outlives any pass
                self.log.warning("the pass failed (%s)", type(exc).__name__)
            # A pass's poll time comes out of the interval, not on top of it.
            self.sleep(max(0.0, MARKER_POLL_SECONDS - (self.clock() - began)))

    def once(self) -> str | None:
        """One pass: `succeeded`, `failed`, `skipped`, or `None` (nothing asked,
        or another helper is acting on this state directory). A successful
        upgrade does not return: the helper re-executes as the new package."""
        return self._locked(self._pass)

    def recover(self) -> str | None:
        """An upgrade's backup with no marker is a helper that died mid-upgrade
        (FR-033): a runner that is not registered is rolled back and the
        upgrade reported `failed`; a registered one only loses the backup, once
        the `previous` a succeeded upgrade could not record is recorded. Skipped
        while another helper holds the pass, it stays pending for the next."""
        self.interrupted = True
        return self._locked(self._recover)

    def _locked(self, act: Callable[[], str | None]) -> str | None:
        try:
            make_private(self.spot.host_state)
            lock = open(self.spot.host_state / LOCK, "a")  # noqa: SIM115 — `with` below
        except OSError as exc:
            self.log.warning("cannot open %s (%s); skipped", LOCK, type(exc).__name__)
            return None
        with lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.log.info("another helper is acting; skipped this pass")
                return None
            try:
                self.helper_lock = lock.fileno()
                return act()
            finally:
                self.helper_lock = None
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _pass(self) -> str | None:
        if self.interrupted:
            outcome = self._recover()
            if outcome is not None or self.interrupted:
                # Still pending: no request is acted on beside a live wizard.
                return outcome
        if self.last_hygiene_at is not None and self.clock() - self.last_hygiene_at >= HYGIENE_DAILY_SECONDS:  # fmt: skip  # noqa: E501
            self._hygiene("daily")
        poll = self.passes % 2 == 0  # every other 15 s pass: every 30 s
        self.passes += 1
        marker = self.spot.state / MARKER
        if marker.exists():
            try:
                data = json.loads(marker.read_text())
                if not isinstance(data, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError):
                return self._refuse("the file is not a JSON object")
            return self._act(
                data.get("action"),
                data.get("mode"),
                data.get("version"),
                from_marker=True,
            )
        if not poll:
            return None
        reply = self._poll()
        if reply is None:
            return None
        if not reply.get("actionable"):
            self._post_host()
            return None
        return self._act(
            reply.get("action"),
            reply.get("mode"),
            reply.get("target"),
            from_marker=False,
        )

    def _refuse(self, why: str) -> str:
        (self.spot.state / MARKER).unlink(missing_ok=True)
        self.log.warning("refused an invalid control request: %s", why)
        self._report(
            "failed",
            retry_for=TERMINAL_REPORT_SECONDS,
            reason=f"invalid control request: {why}",
        )
        return "failed"

    def _act(self, action: Any, mode: Any, target: Any, *, from_marker: bool) -> str:
        why = _invalid(action, mode, target)
        if why is not None:
            return self._refuse(why)
        self.log.info("%s (%s) requested; reporting started", action, mode)
        reply = self._report(
            "started",
            retry_for=START_REPORT_SECONDS,
            from_version=self._installed(),
            to_version=target,
        )
        (self.spot.state / MARKER).unlink(missing_ok=True)
        # Only an unreachable plane lets the marker proceed (F028-14): a
        # refusal (`{}`) or any state but `running` is no permission.
        if reply is None and from_marker:
            self.log.warning(
                "Autop did not answer within %ss; acting on %s",
                START_REPORT_SECONDS,
                MARKER,
            )
        elif (reply or {}).get("state") != "running":
            state = (reply or {}).get("state") or "unknown"
            self.log.info("the request is %s; nothing to do", state)
            self._drop_backups()
            return "skipped"
        else:
            # The plane's record is what `started` moved to `running`; a stale
            # marker must not perform some other request under its name, nor
            # fill in what that record left out.
            action, mode = reply.get("action"), reply.get("mode")
            target = reply.get("target")
            why = _invalid(action, mode, target)
            if why is not None:
                return self._refuse(why)
        if action == "upgrade":
            return self._upgrade(mode, target)
        return self._restart(mode)

    def _restart(self, mode: str) -> str:
        grace = ["-t", str(FORCE_STOP_SECONDS)] if mode == "force" else []
        try:
            self.log.info("restart (%s): stopping the runner", mode)
            container.check(
                self.run,
                container.compose_argv(self.spot, "stop", *grace),
                what="docker compose stop",
            )
            self.log.info("restart (%s): starting the runner", mode)
            container.up(self.spot, run=self.run)
            container.wait_registered(
                self.spot, run=self.run, sleep=self.sleep, clock=self.clock
            )
        except (container.DockerFailed, container.NotRegistered) as exc:
            reason = str(exc)
        except (OSError, subprocess.SubprocessError) as exc:
            reason = f"docker could not run ({type(exc).__name__})"
        else:
            self.log.info("restart (%s): the runner registered", mode)
            self._report(
                "succeeded", retry_for=TERMINAL_REPORT_SECONDS, to_version=None
            )
            return "succeeded"
        self.log.warning("restart (%s) failed; reporting it", mode)
        self._report("failed", retry_for=TERMINAL_REPORT_SECONDS, reason=reason)
        return "failed"

    def _upgrade(self, mode: str, target: str) -> str:
        try:
            hold = self._hold()
        except OSError as exc:
            reason = f"an earlier upgrade is still running ({type(exc).__name__})"
            self.log.warning("upgrade (%s): %s; nothing changed", mode, reason)
            self._report(
                "failed",
                retry_for=TERMINAL_REPORT_SECONDS,
                to_version=target,
                reason=reason,
            )
            return "failed"
        try:
            self.upgrade_lock = hold
            return self._upgrade_holding(mode, target, hold)
        finally:
            self.upgrade_lock = None
            os.close(hold)

    def _hold(self) -> int:
        """`WIZARD`, locked and emptied for the wizard about to start; an
        `OSError` while an earlier wizard still holds it."""
        fd = os.open(self.spot.host_state / WIZARD, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
        except OSError:
            os.close(fd)
            raise
        return fd

    def _quiesce(self) -> bool:
        """`True` once no wizard holds `WIZARD`: one that outlived a killed
        helper has its whole group killed first, and `REAP_SECONDS` to go.
        Only a held lock names a live wizard, so no stale pid is signalled;
        a pid not written yet (a wizard just spawned) is read again."""
        try:
            fd = os.open(self.spot.host_state / WIZARD, os.O_RDWR)
        except FileNotFoundError:
            return True
        try:
            if self._free(fd):
                return True
            signalled = False
            deadline = self.clock() + REAP_SECONDS
            while True:
                pid = 0 if signalled else self._pid(fd)
                if pid > 1:
                    self.log.warning("an upgrade outlived the helper; stopping it")
                    with contextlib.suppress(PermissionError, ProcessLookupError):
                        self.killpg(pid, signal.SIGKILL)
                    signalled = True
                if self.clock() >= deadline:
                    return False
                self.sleep(0.5)
                if self._free(fd):
                    return True
        finally:
            os.close(fd)

    @staticmethod
    def _pid(fd: int) -> int:
        try:
            return int(os.pread(fd, 32, 0).decode().strip())
        except ValueError:
            return 0

    @staticmethod
    def _free(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True

    def _upgrade_holding(self, mode: str, target: str, hold: int) -> str:
        record = self._record()
        previous, installer = self._installed(record), record.get("installer")
        assert self.spot.compose is not None  # the helper is container-only
        compose = self.spot.compose
        image = _pinned_image(compose)
        self._hygiene("before upgrade")
        try:
            # Replaced together: a retry after a failed rollback keeps the
            # pair it left until both new copies are whole.
            record_file = self.spot.host_state / HELPER
            if record_file.exists():
                _back_up(
                    self.spot.host_state,
                    [(record_file, HELPER_BACKUP), (compose, BACKUP)],
                )
            else:
                _back_up(
                    self.spot.host_state, [(compose, BACKUP)], drop=(HELPER_BACKUP,)
                )
        except OSError as exc:
            reason = (
                f"could not back up {compose.name} and {HELPER} ({type(exc).__name__})"
            )
            self.log.warning("upgrade (%s): %s; nothing changed", mode, reason)
            self._report(
                "failed",
                retry_for=TERMINAL_REPORT_SECONDS,
                to_version=target,
                reason=reason,
            )
            return "failed"
        argv = [
            str(record.get("autop") or "autop"),
            *("runner", "setup", "--upgrade", "--yes", "--to-version", target),
            *("--home", str(self.home)),
        ]
        cause = ""
        try:
            if mode == "force":
                self.log.info("upgrade (force): stopping the runner")
                container.check(
                    self.run,
                    container.compose_argv(
                        self.spot, "stop", "-t", str(FORCE_STOP_SECONDS)
                    ),
                    what="docker compose stop",
                )
            # US10's disk hygiene runs here, before the new image is pulled.
            self.log.info("upgrade (%s): %s to %s", mode, previous, target)
            done = self.wizard(
                argv,
                timeout=SETUP_TIMEOUT,
                env={**os.environ, UNATTENDED: "1"},
                hold=hold,
            )
            if done.returncode != 0:
                # `run_group` merged stderr into stdout in the order written.
                cause = _last_setup_line(done.stdout)
                cause = cause or f"the upgrade exited {done.returncode}"
        except subprocess.TimeoutExpired:
            cause = f"timed out after {SETUP_TIMEOUT // 60} minutes"
        except container.DockerFailed as exc:
            cause = str(exc)
        except (OSError, subprocess.SubprocessError) as exc:
            cause = f"could not start the upgrade: {exc}"
        if not cause:
            self.log.info("upgrade (%s): %s is running", mode, target)
            self._report(
                "succeeded", retry_for=TERMINAL_REPORT_SECONDS, to_version=target
            )
            if self._remember({"version": previous, "image": image}):
                self._drop_backups()
                self._hygiene("after upgrade")
            self._reexec()
        self.log.warning("upgrade (%s) to %s failed; rolling back", mode, target)
        rolled = self._rollback(installer, previous)
        self._report(
            "failed",
            retry_for=TERMINAL_REPORT_SECONDS,
            to_version=target,
            reason=f"{cause}; {rolled}",
        )
        return "failed"

    def _rollback(self, installer: Any, previous: str) -> str:
        """The previous command, `helper.json`, compose file and runner back;
        the backups are removed only once that runner registered."""
        backup = self.spot.host_state / BACKUP
        assert self.spot.compose is not None
        if installer in ("uv", "pipx", "venv") and not service.stopped(
            self.system,
            home=pathlib.Path("~").expanduser(),
            state=layout("direct-host", root=self.spot.root).state,
            run=self.run,
        ):
            return (
                "rollback refused: the direct-host runner is running (or its state "
                "could not be read); drain it before retrying; backups kept"
            )
        try:
            # An unknown installer (a developer checkout) upgraded no package.
            if installer in ("uv", "pipx", "venv"):
                container.check(
                    self.run,
                    selfupdate.upgrade_argv(
                        selfupdate.Installer(installer, installer), previous
                    ),
                    what=f"reinstalling {previous}",
                )
            if (self.spot.host_state / HELPER_BACKUP).exists():
                shutil.copy2(
                    self.spot.host_state / HELPER_BACKUP, self.spot.host_state / HELPER
                )
            shutil.copy2(backup, self.spot.compose)
            isolation_migrate.undo(self.spot, backup)
            container.up(self.spot, run=self.run)
            container.wait_registered(
                self.spot, run=self.run, sleep=self.sleep, clock=self.clock
            )
        except (container.DockerFailed, container.NotRegistered) as exc:
            cause = str(exc)
        except (
            OSError,
            subprocess.SubprocessError,
            isolation_migrate.MigrationError,
        ) as exc:
            cause = f"{type(exc).__name__} during the rollback"
        else:
            self._drop_backups()
            self.log.info("rolled back: %s is running again", previous)
            self._hygiene("after rollback")
            return f"the previous version {previous} is running again"
        self.log.warning("the rollback to %s failed; %s kept", previous, BACKUP)
        # Whatever the rollback started (an `up -d` that never registered, so
        # it holds no job) is stopped before the report says so.
        try:
            container.check(
                self.run,
                container.compose_argv(
                    self.spot, "stop", "-t", str(FORCE_STOP_SECONDS)
                ),
                what="docker compose stop",
            )
        except container.DockerFailed as exc:
            stopped = f"the runner could not be stopped: {exc}"
        except (OSError, subprocess.SubprocessError) as exc:
            stopped = f"the runner could not be stopped ({type(exc).__name__})"
        else:
            stopped = "the runner is stopped"
        return f"rollback failed: {cause}; {stopped}"

    def _recover(self) -> str | None:
        self.interrupted = False
        backup = self.spot.host_state / BACKUP
        _settle(self.spot.host_state)
        if not backup.exists() or (self.spot.state / MARKER).exists():
            return None
        # A wizard still installing or starting the target would race the
        # rollback: it is stopped first, or nothing is touched until it is.
        if not self._quiesce():
            self.interrupted = True
            self.log.warning(
                "an interrupted upgrade is still running; kept %s, retrying", BACKUP
            )
            return None
        try:
            # `wait_registered` reads the last start's logs, also of a runner
            # stopped since (a force stop, the wizard's drain).
            up = container.compose_argv(self.spot, "ps", "-q", "runner")
            if not container.check_output(self.run, up, what="docker compose ps"):
                raise container.NotRegistered("the runner is not running")
            container.wait_registered(
                self.spot,
                run=self.run,
                sleep=self.sleep,
                clock=self.clock,
                timeout=RECOVER_SECONDS,
            )
        except (
            container.DockerFailed,
            container.NotRegistered,
            OSError,
            subprocess.SubprocessError,
        ):
            self.log.warning("an upgrade was interrupted; rolling back")
            # The record from before the upgrade: the wizard may have
            # rewritten `helper.json` to the target before the helper died.
            record = self._record(HELPER_BACKUP) or self._record()
            rolled = self._rollback(record.get("installer"), self._installed(record))
            self._report(
                "failed",
                retry_for=TERMINAL_REPORT_SECONDS,
                reason=f"the helper was interrupted during the upgrade; {rolled}",
            )
            return "failed"
        # An upgrade that succeeded but could not record what it replaced:
        # recorded from the backups now, which stay until it is.
        old = self._record(HELPER_BACKUP)
        if old and self._installed(old) != self._installed():
            image = _pinned_image(backup)
            if not self._remember({"version": self._installed(old), "image": image}):
                return None
        self.log.info("the runner is registered; removed a stale %s", BACKUP)
        self._drop_backups()
        return None

    def _drop_backups(self) -> None:
        # `BACKUP` first: without it there is nothing to recover, and a
        # pending commit re-creates only a whole pair.
        for name in (BACKUP, COMMIT, f"{BACKUP}.tmp", f"{HELPER_BACKUP}.tmp"):
            (self.spot.host_state / name).unlink(missing_ok=True)
        (self.spot.host_state / HELPER_BACKUP).unlink(missing_ok=True)

    def _remember(self, previous: dict[str, Any]) -> bool:
        """`previous` into the `helper.json` the wizard just rewrote; `False`
        when it cannot be written, and the backups that hold it must stay."""
        record = self._record()
        try:
            write_private(
                self.spot.host_state / HELPER,
                json.dumps({**record, "previous": previous}),
            )
        except OSError as exc:
            self.log.warning(
                "could not record the previous version in %s (%s); kept %s and %s",
                HELPER,
                type(exc).__name__,
                BACKUP,
                HELPER_BACKUP,
            )
            return False
        return True

    def _reexec(self) -> NoReturn:
        credential = self._handoff or credstore.load(
            isolation_migrate.credential_path(self.spot), env={}
        )
        selfupdate.reexec(
            ["runner", "helper", "--home", str(self.home)],
            autop=self._record().get("autop") or None,
            execv=self.execv,
            credential=credential,
        )

    def _record(self, name: str = HELPER) -> dict[str, Any]:
        try:
            record = json.loads((self.spot.host_state / name).read_text())
        except (OSError, ValueError):
            return {}
        return record if isinstance(record, dict) else {}

    def _installed(self, record: dict[str, Any] | None = None) -> str:
        version = (self._record() if record is None else record).get("version")
        if isinstance(version, str) and VERSION.fullmatch(version):
            return version
        return __version__

    def _plane(self, **options: Any) -> Any:
        cred = self._handoff or credstore.load(
            isolation_migrate.credential_path(self.spot), env={}
        )
        return self.client(cred.url, cred.token, **options)

    def _ask(self, seconds: float, ask: Callable[[Any], Any]) -> Any:
        """One plane request, over within `seconds` whatever its phases take."""
        fence = _Fence()

        def call() -> Any:
            plane = self._plane(timeout=seconds, trace=fence.trace)
            try:
                return ask(plane)
            finally:
                plane.close()

        return _within(seconds, call, fence.cut)

    def _scrub(self, text: str) -> str:
        """A reason quotes docker's output, which can echo anything: the
        credential this helper holds and its path are removed by value, other
        secrets by the patterns the runner redacts events with (FR-029)."""
        credential_path = isolation_migrate.credential_path(self.spot)
        extra = [str(self.spot.credential), str(credential_path)]
        if self._handoff is not None:
            extra.append(self._handoff.token)
        with contextlib.suppress(
            credstore.CredentialError, OSError, ValueError, KeyError, TypeError
        ):
            extra.append(credstore.load(credential_path, env={}).token)
        return redact_text(text, tuple(extra))

    def _report(self, state: str, *, retry_for: float, **detail: Any) -> dict | None:
        """The plane's reply; `None` once `retry_for` seconds passed without one
        (the plane unreachable), `{}` when it could not be asked or refused (no
        usable credential, a 401 or 4xx, a body that is not an object). Never
        raises. No attempt starts, and no wait or request timeout runs, past
        `retry_for` seconds from the first."""
        if isinstance(detail.get("reason"), str):
            detail["reason"] = self._scrub(detail["reason"])
        deadline = self.clock() + retry_for

        def left() -> float:
            return max(0.0, deadline - self.clock())

        backoff = Backoff(lambda delay: self.sleep(min(delay, left())), cap=15.0)
        failure = "no attempt"
        while left() > 0:
            try:
                reply = self._ask(
                    min(REPORT_REQUEST_SECONDS, left()),
                    lambda plane: plane.control_report(state, **detail),
                )
                if not isinstance(reply, dict):
                    raise ValueError("not an object")
                return reply
            except PlaneUnavailable as exc:
                failure = type(exc).__name__
            except (
                credstore.CredentialError,
                PlaneError,
                httpx.HTTPError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                self.log.warning("reporting %s failed (%s)", state, type(exc).__name__)
                return {}
            if left() > 0:
                backoff.wait()
        self.log.warning(
            "Autop unreachable for %ss (%s); dropped the %s report",
            retry_for,
            failure,
            state,
        )
        return None

    def _repos_dir(self) -> pathlib.Path | None:
        try:
            raw = json.loads(self.spot.config.read_text()).get("repos_dir")
        except (OSError, ValueError, AttributeError):
            return None
        if not isinstance(raw, str) or not raw:
            return None
        path = pathlib.Path(raw).expanduser()
        # As `RunnerConfig` requires; a relative one would measure the cwd.
        return path if path.is_absolute() else None

    def _engine_df(self) -> dict | None:
        """The runner container's root filesystem from `df -Pk /` inside it;
        `None` when the container is not running or the answer is unreadable."""
        argv = container.compose_argv(
            self.spot, "exec", "-T", "runner", "df", "-Pk", "/"
        )
        try:
            done = self.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
                timeout=ENGINE_DF_SECONDS,
            )
            if done.returncode != 0:
                return None
            fields = done.stdout.splitlines()[1].split()
            return {"total": int(fields[1]) * 1024, "free": int(fields[3]) * 1024}
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            IndexError,
            AttributeError,
        ):
            return None

    def _host_sample(self) -> dict:
        disks = {"home": self.home}
        repos = self._repos_dir()
        if repos is not None:
            disks["repos"] = repos
        sample = load.sample(
            disks,
            mem=lambda: load.host_mem(self.system, self.run, meminfo=self.meminfo),
        )
        engine = self._engine_df()
        if engine is not None:
            sample["disk"]["engine"] = engine
        now = self.clock()
        if engine is not None and engine["free"] < hygiene.LOW_ENGINE_BYTES and (self.last_low_at is None or now - self.last_low_at >= HYGIENE_LOW_SECONDS):  # fmt: skip  # noqa: E501
            self.last_low_at = now
            self._hygiene("low engine disk")
        if self.docker_read_at is None or now - self.docker_read_at >= DF_SECONDS:
            self.docker_read_at = now
            self.docker = load.docker_df(self.run)
        sample["docker"] = self.docker
        if self.last_hygiene is not None:
            sample["hygiene"] = self.last_hygiene
        return sample

    def _hygiene(self, reason: str) -> None:
        self.last_hygiene_at = self.clock()
        try:
            _work, result = hygiene.run_pass(
                self.spot,
                run=self.run,
                log=self.log.info,
                upgrade_lock=self.upgrade_lock,
                helper_lock=self.helper_lock,
            )
            assert result is not None
            self.last_hygiene = hygiene.summary(result)
            self.log.info("Docker hygiene (%s): removed %s, freed %s bytes, kept %s, failed %s", reason, len(result.removed), result.freed, len(result.kept), len(result.failed))  # fmt: skip  # noqa: E501
        except Exception as exc:  # noqa: BLE001 — cleanup never stops the helper
            self.log.warning(
                "Docker hygiene (%s) failed (%s)", reason, type(exc).__name__
            )

    def _post_host(self) -> None:
        try:
            sample = self._host_sample()
            self._ask(POLL_REQUEST_SECONDS, lambda plane: plane.load("host", sample))
        except Exception as exc:  # noqa: BLE001 — a sample never ends the service
            self.log.warning("posting the host sample failed (%s)", type(exc).__name__)

    def _poll(self) -> dict | None:
        try:
            reply = self._ask(POLL_REQUEST_SECONDS, lambda plane: plane.control_state())
            if not isinstance(reply, dict):
                raise ValueError("not an object")
            return reply
        except Exception as exc:  # noqa: BLE001 — a plane error never ends the service
            self.log.warning(
                "polling Autop failed (%s); next poll in %ss",
                type(exc).__name__,
                PLANE_POLL_SECONDS,
            )
            return None
