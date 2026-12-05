"""`autop runner setup --upgrade` upgrades the installed command first (spec 028 US5).

The package is upgraded through the installer that put it on the machine —
`uv tool`, `pipx`, or the private venv `install.sh` falls back to — with that
installer's cache bypass, because a cached index once reinstalled the old
version. The new command then re-executes itself for the rest of the upgrade.
Nothing here reads, passes or prints the enrollment token, and no argv starts
with `sudo`: every installer here is per-user.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import NoReturn

from autop_runner.credstore import ENV_TOKEN, ENV_URL, Credential
from autop_runner.setup.layout import ROOT

PACKAGE = "autop-runner"
HELPER_HANDOFF = "AUTOP_HELPER_REEXEC"
# `install.sh`'s fallback when neither uv nor pipx is on the machine.
VENV = ROOT / "venv"
# What an operator runs by hand when no installer owns the package.
MANUAL = (
    f"uv tool install --force --refresh {PACKAGE}",
    f"pipx install --force {PACKAGE}",
    f"~/.autop/venv/bin/pip install --upgrade --no-cache-dir {PACKAGE}",
)


@dataclasses.dataclass(frozen=True)
class Installer:
    kind: str  # uv | pipx | venv
    label: str


def _lists_package(
    run: Callable[..., subprocess.CompletedProcess], argv: Sequence[str]
) -> bool:
    try:
        done = run(list(argv), capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if done.returncode != 0:
        return False
    return any(
        line.startswith(f"{PACKAGE} ") for line in (done.stdout or "").splitlines()
    )


def _same(a: str | pathlib.Path, b: str | pathlib.Path) -> bool:
    return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(
        os.path.expanduser(b)
    )


def _runs_from(
    run: Callable[..., subprocess.CompletedProcess],
    argv: Sequence[str],
    prefix: str,
) -> bool:
    """Whether `argv` prints the directory of the installer's venvs and the
    running interpreter is this package's venv in it: a listed package is not
    necessarily the running command (both installers, a developer checkout)."""
    try:
        done = run(list(argv), capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    lines = (done.stdout or "").strip().splitlines()
    if done.returncode != 0 or len(lines) != 1 or not lines[0].strip():
        return False
    return _same(pathlib.Path(lines[0].strip()) / PACKAGE, prefix)


def detect(
    *,
    run: Callable[..., subprocess.CompletedProcess],
    prefix: str = sys.prefix,
    which: Callable[[str], str | None] = shutil.which,
) -> Installer | None:
    """The installer that owns the running command, or `None` (a developer
    checkout, an unknown tool)."""
    if _same(prefix, VENV):
        return Installer("venv", "pip in ~/.autop/venv")
    if (
        which("uv")
        and _lists_package(run, ["uv", "tool", "list"])
        and _runs_from(run, ["uv", "tool", "dir"], prefix)
    ):
        return Installer("uv", "uv")
    if (
        which("pipx")
        and _lists_package(run, ["pipx", "list", "--short"])
        and _runs_from(
            run, ["pipx", "environment", "--value", "PIPX_LOCAL_VENVS"], prefix
        )
    ):
        return Installer("pipx", "pipx")
    return None


def upgrade_argv(
    installer: Installer, version: str | None, floor: str | None = None
) -> list[str]:
    """`floor` bounds an unpinned upgrade at the running version: right after a
    release a CDN-stale index otherwise resolves the previous one (R039)."""
    if version:
        spec = f"{PACKAGE}=={version}"
    elif floor:
        spec = f"{PACKAGE}>={floor}"
    else:
        spec = PACKAGE
    if installer.kind == "uv":
        return ["uv", "tool", "install", "--force", "--refresh", "--quiet", spec]
    if installer.kind == "pipx":
        return ["pipx", "install", "--force", spec]
    pip = str(VENV / "bin" / "pip")
    return [pip, "install", "--quiet", "--upgrade", "--no-cache-dir", spec]


def installed_version(
    run: Callable[..., subprocess.CompletedProcess], autop: str
) -> str | None:
    """`autop --version` prints `autop 0.2.3`."""
    try:
        done = run([autop, "--version"], capture_output=True, text=True, check=False)
    except OSError:
        return None
    words = (done.stdout or "").split()
    if done.returncode != 0 or len(words) != 2 or words[0] != "autop":
        return None
    return words[1]


def reexec(
    argv: Sequence[str],
    *,
    autop: str | None = None,
    execv: Callable[[str, list[str]], object] = os.execv,
    execve: Callable[[str, list[str], dict[str, str]], object] = os.execve,
    credential: Credential | None = None,
) -> NoReturn:
    """Replace this process with the `autop` on `PATH` (the one just installed)."""
    path = autop or shutil.which("autop") or sys.argv[0]
    # Buffered output would die with this process image.
    sys.stdout.flush()
    sys.stderr.flush()
    child_argv = [path, *argv]
    if credential is None:
        execv(path, child_argv)
    elif execv is not os.execv:
        # Injectable two-argument executors are test doubles; production uses
        # execve below so the scrubbed credential crosses exactly this boundary.
        execv(path, child_argv)
    else:
        child_env = dict(os.environ)
        child_env[ENV_URL] = credential.url
        child_env[ENV_TOKEN] = credential.token
        if list(argv[:2]) == ["runner", "helper"]:
            child_env[HELPER_HANDOFF] = "1"
        execve(path, child_argv, child_env)
    raise SystemExit(f"could not re-execute {path}")
