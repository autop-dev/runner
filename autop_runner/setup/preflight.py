"""What the machine must already have before the installer touches anything.

Everything here is a *read*: no file is written and no container is started
until every check passes, so a machine that is missing Docker looks exactly as
it did before the install attempt. In container mode it also names the engine
(`engine.identify`) for the `Checked:` line and the probe's remedies, and
refuses Podman's Docker emulation. Installing a container runtime is not done
here: the message names the missing thing, and the wizard either installs or
starts one with consent (`engine_install`) or exits with EXIT_PREREQ.
"""

from __future__ import annotations

import dataclasses
import os
import platform
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence

from autop_runner.setup import engine as engines

SUPPORTED_SYSTEMS = {"darwin", "linux"}
SUPPORTED_MACHINES = {"arm64", "aarch64", "x86_64", "amd64"}
MIN_COMPOSE = (2, 24)
REFUSED = "permission denied while trying to connect"
NO_ENGINE = (
    "Docker is not installed or its daemon is not running "
    "(Docker Desktop, Colima or Docker Engine)"
)


@dataclasses.dataclass(frozen=True)
class Check:
    """`detail` says what is wrong when `ok` is false; `found` says what was
    seen when it is true, phrased for one summary line — an install log that
    records nothing about a passing preflight is a log that cannot be read
    later. Optional, so every existing construction still type-checks."""

    name: str
    ok: bool
    detail: str
    found: str = ""
    # The `engine` check carries what it identified, for the wizard's probe.
    engine: engines.Engine | None = dataclasses.field(default=None, compare=False)


def _version(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in text.strip().lstrip("v").split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def checks(
    mode: str,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    system: str | None = None,
    machine: str | None = None,
    euid: int | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Check]:
    """Ordered, cheap, and all of them reported — an operator fixing two
    missing tools should learn both in one run."""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    euid = os.geteuid() if euid is None else euid
    result = [
        Check(
            "platform",
            system in SUPPORTED_SYSTEMS and machine in SUPPORTED_MACHINES,
            f"{system}/{machine}; Autop supports macOS and Linux on arm64 or x86_64",
            found=f"platform {system}/{machine}",
        ),
        Check(
            "user",
            euid != 0,
            "run the installer as the user that will own the clones, not as root",
            found="not root",
        ),
    ]
    if any(not c.ok for c in result):
        return result  # nothing below can be trusted on a wrong platform
    if mode == "container":
        server, stderr = _command_with_stderr(
            run, ["docker", "version", "--format", "{{.Server.Version}}"]
        )
        result.append(
            Check(
                "docker",
                server is not None,
                # The CLI answered but the socket refused this user: installed
                # and running, so "not installed" would send them the wrong way.
                "the Docker daemon refuses this user: `sudo usermod -aG docker "
                "$USER`, then log out and back in"
                if REFUSED in stderr and system == "linux"
                else NO_ENGINE,
                found=f"docker {server.strip()}" if server else "",
            )
        )
        compose = _command(run, ["docker", "compose", "version", "--short"])
        result.append(
            Check(
                "compose",
                compose is not None and _version(compose) >= MIN_COMPOSE,
                f"Docker Compose {MIN_COMPOSE[0]}.{MIN_COMPOSE[1]} or newer is "
                f"required (found {compose.strip() if compose else 'nothing'})",
                found=f"compose {compose.strip()}" if compose else "",
            )
        )
        if server is not None:
            engine = engines.identify(run=run, env=os.environ if env is None else env)
            result.append(
                Check(
                    "engine",
                    engine.kind != "podman",
                    engines.SUPPORTED,
                    found=engine.found,
                    engine=engine,
                )
            )
    else:
        for tool in ("git", "gh"):
            path = shutil.which(tool)
            result.append(
                Check(
                    tool,
                    path is not None,
                    f"{tool} is not on PATH",
                    found=f"{tool} {path}" if path else "",
                )
            )
    return result


def _command(
    run: Callable[..., subprocess.CompletedProcess], argv: Sequence[str]
) -> str | None:
    return _command_with_stderr(run, argv)[0]


def _command_with_stderr(
    run: Callable[..., subprocess.CompletedProcess], argv: Sequence[str]
) -> tuple[str | None, str]:
    try:
        done = run(list(argv), capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return (done.stdout if done.returncode == 0 else None), done.stderr or ""


def docker_cli(which: Callable[[str], str | None] = shutil.which) -> bool:
    """Whether the `docker` CLI is on PATH, apart from whether a daemon answered:
    the `docker` check fails the same way for both."""
    return which("docker") is not None


def no_engine(result: Sequence[Check]) -> bool:
    """The `docker` check failed for want of an engine (not a refused socket)."""
    return any(
        c.name == "docker" and not c.ok and c.detail == NO_ENGINE for c in result
    )


def engine_of(result: Sequence[Check]) -> engines.Engine | None:
    """The engine preflight identified (container mode only)."""
    return next((c.engine for c in result if c.engine is not None), None)


def met_message(result: Sequence[Check]) -> str:
    """One line for the install log: what passed, and the versions behind it.
    Built from the `Check`s already gathered — nothing is run twice."""
    found = [c.found for c in result if c.ok and c.found]
    return f"Checked: {', '.join(found)}." if found else ""


def unmet_message(result: Sequence[Check]) -> str:
    failed = [c for c in result if not c.ok]
    if not failed:
        return ""
    lines = ["This machine is not ready yet:"]
    lines += [f"  - {c.name}: {c.detail}" for c in failed]
    lines.append("Fix those and run the installer again.")
    return "\n".join(lines)
