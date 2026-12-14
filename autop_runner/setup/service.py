"""Boot persistence for the direct-host opt-in (FR-045).

macOS gets a LaunchAgent, because the login session is where the agent CLI's
Keychain login lives; Linux gets a systemd *user* unit for the same reason.
Anything needing root (`systemctl enable docker`, `loginctl enable-linger`) is
printed for the operator instead of attempted (installer.md).
"""

from __future__ import annotations

import os
import pathlib
import plistlib
import string
import subprocess
import time
from collections.abc import Callable

from autop_runner.setup.layout import TEMPLATES, Spot

LAUNCHD_LABEL = "dev.autop.runner"
SYSTEMD_UNIT = "autop-runner.service"
# The host helper a container install gets (control spec 028 US6).
HELPER_LABEL = "dev.autop.helper"
HELPER_UNIT = "autop-helper.service"


# `launchctl bootout` returns before launchd has finished removing the job, so
# an immediate `bootstrap` of the same label fails with "5: Input/output
# error" (seen on every `setup --upgrade` of a loaded helper, 2026-10-21).
BOOTSTRAP_ATTEMPTS = 5
BOOTSTRAP_RETRY_SECONDS = 1.0


class SupervisorFailed(RuntimeError):
    """launchd or systemd did not take the unit: setup must not say it did."""


def _render(name: str, **values: object) -> str:
    return string.Template((TEMPLATES / name).read_text()).substitute(**values)


def launchd_plist(
    spot: Spot, *, autop: pathlib.Path, url: str, home: pathlib.Path
) -> str:
    """`home` is substituted into `PATH` as a concrete path: launchd expands no
    variables in `EnvironmentVariables`, so `$HOME/.local/bin` there is simply a
    directory that does not exist."""
    return _render(
        "dev.autop.runner.plist.tmpl",
        autop=autop,
        url=url,
        config=spot.config,
        home=home,
        log=pathlib.Path("~/Library/Logs/autop-runner.log").expanduser(),
    )


def systemd_unit(spot: Spot, *, autop: pathlib.Path, url: str) -> str:
    return _render(
        "autop-runner.service.tmpl", autop=autop, url=url, config=spot.config
    )


def install(
    spot: Spot,
    *,
    autop: pathlib.Path,
    url: str,
    system: str,
    home: pathlib.Path,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> pathlib.Path:
    """Write the unit and ask the supervisor to take it."""
    if system == "Darwin":
        text = launchd_plist(spot, autop=autop, url=url, home=home)
        return _load(home, LAUNCHD_LABEL, text, system=system, run=run)
    text = systemd_unit(spot, autop=autop, url=url)
    return _load(home, SYSTEMD_UNIT, text, system=system, run=run)


def _load(
    home: pathlib.Path,
    name: str,
    text: str,
    *,
    system: str,
    run: Callable[..., subprocess.CompletedProcess],
    load: bool = True,
) -> pathlib.Path:
    if system == "Darwin":
        path = home / "Library" / "LaunchAgents" / f"{name}.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if not load:
            return path
        uid = _uid(run)
        run(
            ["launchctl", "bootout", f"gui/{uid}/{name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        # `bootout` fails when nothing was loaded yet; only `bootstrap` counts.
        argv = ["launchctl", "bootstrap", f"gui/{uid}", str(path)]
        for attempt in range(1, BOOTSTRAP_ATTEMPTS + 1):
            try:
                _checked(run, argv)
                break
            except SupervisorFailed:
                if attempt == BOOTSTRAP_ATTEMPTS:
                    raise
                time.sleep(BOOTSTRAP_RETRY_SECONDS)
        return path
    path = home / ".config" / "systemd" / "user" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if not load:
        return path
    for argv in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", name],
    ):
        _checked(run, argv)
    return path


def _checked(run: Callable[..., subprocess.CompletedProcess], argv: list[str]) -> None:
    done = run(argv, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        lines = (done.stderr or done.stdout or "").strip().splitlines()
        cause = lines[-1] if lines else f"exit status {done.returncode}"
        raise SupervisorFailed(f"`{' '.join(argv[:3])}` failed: {cause}")


def _helper_path(
    dirs: list[str], docker: pathlib.Path | None, home: str | None = None
) -> str:
    """The helper's `PATH`: the directory of the `docker` setup ran with
    first (`/snap/bin`, `~/.docker/bin` are on no fixed list), so a restart
    runs the same executable even when it is already listed behind another
    `docker`; a directory `PATH` cannot hold is left out. A `%h` entry is
    compared as `home`, so the home's own directory is not listed twice."""
    first = str(docker.parent) if docker is not None else None
    if first is not None and ":" not in first:

        def same(d: str) -> bool:
            return (d.replace("%h", home, 1) if home else d) == first

        dirs = [first, *(d for d in dirs if not same(d))]
    return ":".join(dirs)


def helper_plist(
    *,
    autop: pathlib.Path,
    home: pathlib.Path,
    user_home: pathlib.Path,
    docker: pathlib.Path | None = None,
) -> str:
    """Kept alive at login, throttled to one start a minute; `PATH` as the
    runner's plist, with the home written out (launchd expands nothing), and
    `docker`'s directory ahead of it."""
    log = helper_log("Darwin", user_home)
    path = _helper_path(
        [
            f"{user_home}/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ],
        docker,
    )
    return plistlib.dumps(
        {
            "Label": HELPER_LABEL,
            "ProgramArguments": [str(autop), "runner", "helper", "--home", str(home)],
            "EnvironmentVariables": {"PATH": path},
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 60,
            "ProcessType": "Background",
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }
    ).decode()


def _quoted(path: pathlib.Path) -> str:
    """One systemd `ExecStart` word: quoted, `%` and `$` taken literally."""
    text = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + text.replace("%", "%%").replace("$", "$$") + '"'


def helper_unit(
    *,
    autop: pathlib.Path,
    home: pathlib.Path,
    docker: pathlib.Path | None = None,
    user_home: pathlib.Path | None = None,
) -> str:
    # `%h` is the one specifier meant to expand; `docker`'s directory is
    # taken literally (`%%`), quoted as one `Environment=` assignment.
    path = _helper_path(
        ["%h/.local/bin", "/usr/local/bin", "/usr/bin", "/bin"],
        None if docker is None else pathlib.Path(str(docker).replace("%", "%%")),
        None if user_home is None else str(user_home).replace("%", "%%"),
    )
    env = ("PATH=" + path).replace("\\", "\\\\").replace('"', '\\"')
    return f"""# Autop runner helper: restarts the runner's container when the console
# asks. `autop runner setup` writes and loads this file; do not hand-edit it.

[Unit]
Description=Autop runner helper
Documentation=https://autop.dev

[Service]
Type=simple
Environment="{env}"
ExecStart={_quoted(autop)} runner helper --home {_quoted(home)}
Restart=always
RestartSec=15
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def install_helper(
    *,
    autop: pathlib.Path,
    home: pathlib.Path,
    system: str,
    user_home: pathlib.Path,
    docker: pathlib.Path | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    load: bool = True,
) -> pathlib.Path:
    """Write the helper's unit and ask the supervisor to take it; `docker` is
    the executable setup resolved, whose directory the helper's `PATH` keeps.
    Without `load` the unit is only written: the running helper is the caller."""
    if system == "Darwin":
        text = helper_plist(autop=autop, home=home, user_home=user_home, docker=docker)
        # launchd opens `StandardOutPath` itself and will not start a job whose
        # log directory is missing.
        pathlib.Path(helper_log(system, user_home)).parent.mkdir(
            parents=True, exist_ok=True
        )
        return _load(user_home, HELPER_LABEL, text, system=system, run=run, load=load)
    text = helper_unit(autop=autop, home=home, docker=docker, user_home=user_home)
    return _load(user_home, HELPER_UNIT, text, system=system, run=run, load=load)


def helper_log(system: str, user_home: pathlib.Path) -> str:
    if system == "Darwin":
        return str(user_home / "Library" / "Logs" / "autop-helper.log")
    return f"journalctl --user -u {HELPER_UNIT.removesuffix('.service')}"


def _unit(system: str, home: pathlib.Path) -> pathlib.Path:
    if system == "Darwin":
        return home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    return home / ".config" / "systemd" / "user" / SYSTEMD_UNIT


# What `systemctl --user is-active` prints for a unit with no process.
_SYSTEMD_STOPPED = frozenset({"inactive", "failed"})
# `launchctl print` for a label that is not loaded in the domain.
_LAUNCHCTL_NO_SERVICE = 113
# Where `autop runner run` records its pid for as long as it runs, next to its
# credential (`cli.PID_FILE`): a runner started by hand has no unit to ask.
PID_FILE_NAME = "runner.pid"


def stopped(
    system: str,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    alive: Callable[[int], bool] | None = None,
) -> bool:
    """`True` only when no direct-host runner process is alive: neither the
    installed unit's nor one started by hand, whose pid is recorded in
    `state/runner.pid` (the direct-host state directory). Fails closed: a pid
    file that cannot be read, a supervisor that cannot be asked, or an answer
    it does not recognise, reads as still running."""
    try:
        if not _pid_gone(state / PID_FILE_NAME, alive or _alive):
            return False
    except (UnicodeError, OverflowError):
        return False
    return _supervisor(system, home=home, run=run) in _NO_PROCESS


# `_supervisor` answers that mean the unit has no process.
_NO_PROCESS = frozenset({"absent", "unloaded", "stopped"})


def _supervisor(
    system: str,
    *,
    home: pathlib.Path,
    run: Callable[..., subprocess.CompletedProcess],
) -> str:
    """What launchd or systemd says about the installed unit: `absent` (no unit
    file), `unloaded` (launchd only), `stopped`, `running`, or `unknown` when it
    cannot be asked or its answer is not recognised."""
    if not _unit(system, home).exists():
        return "absent"
    try:
        if system == "Darwin":
            argv = ["launchctl", "print", f"gui/{_uid(run)}/{LAUNCHD_LABEL}"]
        else:
            argv = ["systemctl", "--user", "is-active", SYSTEMD_UNIT]
        done = run(argv, capture_output=True, text=True, check=False)
    except OSError:
        return "unknown"
    if system == "Darwin":
        if done.returncode == _LAUNCHCTL_NO_SERVICE:
            return "unloaded"  # booted out: not loaded at all
        states = [
            line.strip().removeprefix("state = ")
            for line in (done.stdout or "").splitlines()
            if line.strip().startswith("state = ")
        ]
        if done.returncode != 0 or not states:
            return "unknown"
        return {"not running": "stopped", "running": "running"}.get(
            states[0], "unknown"
        )
    answer = (done.stdout or "").strip()
    if answer in _SYSTEMD_STOPPED:
        return "stopped"
    return "running" if answer == "active" else "unknown"


def process_line(
    system: str,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    alive: Callable[[int], bool] | None = None,
) -> str:
    """The `autop runner status` line for a direct-host runner. A clean exit
    (any SIGTERM is a drain) is not restarted by the supervisor, so a runner can
    stay down with its config and credential in perfect order: status has to say
    so, and how to start it."""
    pid_file = state / PID_FILE_NAME
    unusable = f"process unknown (no usable pid in {pid_file})"
    try:
        if not _pid_gone(pid_file, alive or _alive):
            pid = int(pid_file.read_text())
            return f"process running (pid {pid})" if pid > 0 else unusable
    except (OSError, ValueError, OverflowError):
        return unusable
    found = _supervisor(system, home=home, run=run)
    if found == "running":
        return "process running"
    if found == "unknown":
        return "process unknown (the service manager gave no clear answer)"
    if found == "absent":
        start = "AUTOP_EXECUTION=direct-host autop runner run"
    elif system != "Darwin":
        start = f"systemctl --user start {SYSTEMD_UNIT.removesuffix('.service')}"
    elif found == "unloaded":
        start = f'launchctl bootstrap gui/$(id -u) "{_unit(system, home)}"'
    else:
        start = f"launchctl kickstart gui/$(id -u)/{LAUNCHD_LABEL}"
    return f"process STOPPED — Autop shows this runner offline; start it: {start}"


def _pid_gone(path: pathlib.Path, alive: Callable[[int], bool]) -> bool:
    """No pid recorded, or the recorded one is no longer a process (the runner
    removes the file on a clean exit; a crash leaves a dead pid behind)."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        pid = int(text)
    except ValueError:
        return False
    return pid > 0 and not alive(pid)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # another user's process (EPERM) is still a process
    return True


def _uid(run: Callable[..., subprocess.CompletedProcess]) -> str:
    done = run(["id", "-u"], capture_output=True, text=True, check=False)
    return (done.stdout or "0").strip()


def boot_notes(system: str, *, mode: str) -> list[str]:
    """What the installer cannot do without sudo or a GUI."""
    notes: list[str] = []
    if mode == "container":
        if system == "Darwin":
            notes += [
                "Docker Desktop: enable 'Start when you sign in' in its settings,",
                "or with Colima: `brew services start colima`.",
                "A headless Mac mini also needs automatic login for that user.",
            ]
        else:
            notes.append("`sudo systemctl enable docker` so Docker starts at boot.")
    elif system == "Linux":
        notes.append(
            "`sudo loginctl enable-linger $USER` so the user unit starts without a login."
        )
    return notes
