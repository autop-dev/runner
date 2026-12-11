"""The installer's `docker` calls, each one a seam the tests can record.

Two rules shape this module. The enrollment token is passed on **stdin** — not
argv, not the environment — so it never reaches a process list or a shell
history. And the image is always resolved to something immutable before it is
written into the compose file — a registry digest for a pulled image, the image
ID for a locally built one — so a later `up` cannot silently start something
else.
"""

from __future__ import annotations

import json
import logging
import pathlib
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from typing import TextIO

from autop_runner.setup.layout import Spot, agent_uid

log = logging.getLogger("autop.setup")
REGISTERED = "registered:"
# `docker compose` writes its progress to stderr — ` Container <name>  Created`,
# ` Network <name>  Creating` — so stderr is *never* empty and its last line is
# usually a success. Skipping those lines is what lets the child's own
# diagnostic (on stdout) be the reported cause of a failure.
PROGRESS = re.compile(
    r"^\S.*\s+(?:Created|Creating|Started|Starting|Stopped|Stopping|Running"
    r"|Removed|Removing|Waiting|Pulling|Pulled)$"
)


class DockerFailed(RuntimeError):
    pass


class NotRegistered(RuntimeError):
    pass


def _last_meaningful(text: str | None) -> str:
    """The last line that says something: compose progress is not a cause."""
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped and not PROGRESS.match(stripped):
            return stripped
    return ""


def _run(
    run: Callable[..., subprocess.CompletedProcess],
    argv: Sequence[str],
    *,
    what: str,
    stream: TextIO | None = None,
    **kwargs,
) -> str:
    if stream is not None:
        # The child draws its own progress on the operator's terminal; stderr
        # is still captured, because it carries the cause of a failure.
        done = run(
            list(argv),
            stdout=stream,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            **kwargs,
        )
        if done.returncode != 0:
            raise DockerFailed(f"{what} failed: {_last_meaningful(done.stderr)}")
        return ""
    done = run(list(argv), capture_output=True, text=True, check=False, **kwargs)
    if done.returncode != 0:
        # stdout first: when compose mediates the call, the failing child's own
        # message is there and the interesting part of stderr is progress.
        detail = _last_meaningful(done.stdout) or _last_meaningful(done.stderr)
        raise DockerFailed(f"{what} failed: {detail}")
    return done.stdout or ""


OVERRIDE = "compose.override.yml"


def compose_argv(spot: Spot, *args: str) -> list[str]:
    """`docker compose` for the rendered file, plus the operator's sibling
    `compose.override.yml` when one exists. An explicit `-f` turns off
    Compose's own override discovery, so without this every setup, upgrade
    and rollback `up -d` would silently drop an operator's addition, such as
    the test PostgreSQL of `deploy/compose.testdb.yml` (control C99). The
    override is the operator's file: setup never writes or removes it."""
    argv = ["docker", "compose", "-f", str(spot.compose)]
    override = spot.compose.parent / OVERRIDE if spot.compose else None
    if override is not None and override.is_file():
        argv += ["-f", str(override)]
    return [*argv, *args]


def _agent_account(spot: Spot) -> str | None:
    """Read the numeric agent account rendered into an isolated compose file."""
    if spot.compose is None:
        return None
    try:
        text = spot.compose.read_text()
    except OSError:
        return None
    values = {}
    for name in ("AUTOP_AGENT_UID", "AUTOP_RUNNER_GID"):
        match = re.search(rf'^\s+{name}:\s+"([0-9]+)"\s*$', text, re.MULTILINE)
        if match is None:
            return None
        values[name] = match.group(1)
    return f"{values['AUTOP_AGENT_UID']}:{values['AUTOP_RUNNER_GID']}"


def resolve_digest(
    image: str,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    stream: TextIO | None = None,
) -> str:
    """Pull the tag once, then pin what arrived. With a `stream` (a terminal)
    Docker's own pull progress is shown on it."""
    _run(run, ["docker", "pull", image], what="docker pull", stream=stream)
    out = _run(
        run,
        ["docker", "image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
        what="docker image inspect",
    )
    ref = out.strip()
    if "@sha256:" not in ref:
        raise DockerFailed(f"{image} has no digest to pin (is it a local build?)")
    return ref


def local_image_id(
    tag: str, *, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> str:
    """The image ID of a locally built image (`--build`), which has no registry
    digest until it is pushed. An ID names exact bytes on this machine, so it
    pins at least as tightly as a digest does."""
    out = _run(
        run,
        ["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
        what="docker image inspect",
    )
    image_id = out.strip()
    if not image_id.startswith("sha256:"):
        raise DockerFailed(f"{tag} has no image id to pin")
    return image_id


def build(
    tag: str,
    *,
    context: pathlib.Path,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """`--build`: an image from a local checkout, for hosts the published one
    does not fit."""
    _run(
        run,
        [
            "docker",
            "build",
            "-f",
            str(context / "deploy" / "Dockerfile"),
            "-t",
            tag,
            str(context),
        ],
        what="docker build",
    )
    return tag


def enroll(
    spot: Spot,
    token: str,
    *,
    url: str,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Exchange the one-time token for the credential, inside the container so
    the credential lands in the state directory the runner will read."""
    return _run(
        run,
        compose_argv(
            spot,
            "run",
            "--rm",
            "-T",
            "runner",
            "runner",
            "enroll",
            "--url",
            url,
            "--token-stdin",
        ),
        what="enrollment",
        input=f"{token}\n",
    )


def up(
    spot: Spot,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    recreate: bool = False,
) -> None:
    """`recreate` after the agent login changed: the CLIs read it from the
    container's environment, which only a new container has. The old one is
    stopped like a drain (SIGTERM, the compose grace period), so its current
    job finishes first."""
    extra = ["--force-recreate"] if recreate else []
    _run(run, compose_argv(spot, "up", "-d", *extra), what="docker compose up")


def agent_argv(spot: Spot, cli: str, *args: str, tty: bool) -> list[str]:
    """A one-off container of the installed service with an agent CLI as its
    entrypoint: the runner's image, env file and mounts, so a login made or
    checked here is the one jobs use, without touching the running runner.
    `tty` for a provider's own login screen; without it, stdin is a pipe."""
    account = _agent_account(spot)
    return compose_argv(
        spot,
        "run",
        "--rm",
        "--no-deps",
        *([] if tty else ["-T"]),
        *(["--user", account] if account else []),
        "--env",
        "AUTOP_RUNNER_TOKEN=",
        "--env",
        "AUTOP_URL=",
        "--entrypoint",
        cli,
        "runner",
        *args,
    )


def stop(
    spot: Spot, *, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> None:
    """A drain: SIGTERM, finish the current job, exit 0 (up to 65 minutes)."""
    _run(run, compose_argv(spot, "stop"), what="docker compose stop")


def drain_shared_install(
    state: pathlib.Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Drain an older install without executing its worker-writable compose.

    Docker's runtime mount record identifies this installation. Project labels
    alone are insufficient: another home may use the same fixed project name.
    Refuse ambiguity before stopping anything or letting setup recreate it.
    """
    out = _run(
        run,
        [
            "docker",
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            "label=com.docker.compose.project=autop-runner",
            "--filter",
            "label=com.docker.compose.service=runner",
        ],
        what="discovering the installed runner",
    )
    ids = out.split()
    if len(ids) > 1 or any(not re.fullmatch(r"[0-9a-f]{64}", cid) for cid in ids):
        raise DockerFailed("ambiguous installed runner containers; nothing stopped")
    for cid in ids:
        raw = _run(
            run,
            ["docker", "inspect", "--format", "{{json .Mounts}}", cid],
            what="identifying the installed runner",
        )
        try:
            mounts = json.loads(raw)
            owned = isinstance(mounts, list) and any(
                isinstance(mount, dict)
                and mount.get("Type") == "bind"
                and mount.get("Destination") == "/home/autop/.autop"
                and isinstance(mount.get("Source"), str)
                and pathlib.Path(mount["Source"]).resolve() == state.resolve()
                for mount in mounts
            )
        except (ValueError, OSError):
            owned = False
        if not owned:
            raise DockerFailed(
                "installed runner belongs to another home or cannot be identified; nothing stopped"
            )
        # Same SIGTERM and 65-minute job-completion allowance as our compose.
        _run(
            run,
            ["docker", "stop", "--time", "3900", cid],
            what="draining the installed runner",
        )


def running(
    run: Callable[..., subprocess.CompletedProcess], *, host: str | None = None
) -> list[str]:
    """The names of the containers a restart of the engine would stop; on
    `host` (a `unix://` socket) when no context points at it yet."""
    argv = ["docker", *(["-H", host] if host else []), "ps", "--format", "{{.Names}}"]
    out = _run(run, argv, what="docker ps")
    return [name.strip() for name in out.splitlines() if name.strip()]


def wait_daemon(
    run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    timeout: float = 120,
) -> bool:
    """Whether the daemon answers within `timeout`, asked every 2 s."""
    started = clock()
    while True:
        try:
            done = run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            done = None
        if done is not None and done.returncode == 0 and (done.stdout or "").strip():
            return True
        if clock() - started >= timeout:
            return False
        sleep(2.0)


def check(
    run: Callable[..., subprocess.CompletedProcess], argv: list[str], *, what: str
) -> None:
    """Run a consented engine command (`colima`, `brew`); its cause on failure."""
    _run(run, argv, what=what)


def check_output(
    run: Callable[..., subprocess.CompletedProcess], argv: list[str], *, what: str
) -> str:
    """A read-only engine command's stripped output; its cause on failure."""
    return _run(run, argv, what=what).strip()


def wait_registered(
    spot: Spot,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    timeout: float = 90,
) -> str:
    """Wait for the runner's own proof that the plane accepted it — from the
    container's current start: an earlier life's `registered:` line is no
    proof once a restart cannot see its state (S3.10), and an earlier life's
    missing-config line is no diagnosis of the current one."""
    started = clock()
    while True:
        since = _started_at(spot, run)
        current = ""
        if since is not None:
            current = _run(
                run,
                compose_argv(spot, "logs", "--no-color", "--since", since),
                what="docker compose logs",
            )
            for line in current.splitlines():
                if REGISTERED in line:
                    return line.strip()
        if clock() - started >= timeout:
            # Only at the deadline, and only from the current start: an earlier
            # life's missing-config line says nothing about this one. The
            # wizard explains a container that does not see its state (FR-026).
            unseen = [line for line in current.splitlines() if UNSEEN.search(line)]
            if unseen:
                raise NotRegistered(
                    f"the runner did not register: {unseen[-1].strip()}"
                )
            raise NotRegistered(
                f"the runner did not register within {timeout:.0f}s; "
                f"`{' '.join(compose_argv(spot, 'logs'))}` shows why"
            )
        sleep(2.0)


def _started_at(
    spot: Spot, run: Callable[..., subprocess.CompletedProcess]
) -> str | None:
    """When the runner's container last started, in the engine's own clock (the
    one its log timestamps use); None before there is one to ask about."""
    ids = run(
        compose_argv(spot, "ps", "-a", "-q", "runner"),
        capture_output=True,
        text=True,
        check=False,
    )
    ident = (ids.stdout or "").strip().splitlines() if ids.returncode == 0 else []
    if not ident:
        return None
    done = run(
        ["docker", "inspect", "--format", "{{.State.StartedAt}}", ident[0].strip()],
        capture_output=True,
        text=True,
        check=False,
    )
    when = (done.stdout or "").strip() if done.returncode == 0 else ""
    # A created container that never started reports Go's zero time.
    return when if when and not when.startswith("0001-") else None


# What the runner says inside a container that does not see its state: either
# diagnostic, since a `runner.json` line need not say "not found" (FR-026).
UNSEEN = re.compile(r"config file not found|runner\.json")
INFO_FORMAT = (
    "{{.OperatingSystem}}\t{{.Name}}\t{{.NCPU}}\t{{.MemTotal}}"
    "\t{{.SecurityOptions}}\t{{.DockerRootDir}}"
)


def engine_facts(
    run: Callable[..., subprocess.CompletedProcess],
) -> dict[str, str | None]:
    """The five reads `engine.identify` needs; `None` for any that failed."""
    from autop_runner.setup.preflight import _command  # preflight imports engine

    context = _command(run, ["docker", "context", "show"])
    endpoint = None
    if context and context.strip():
        endpoint = _command(
            run,
            [
                "docker",
                "context",
                "inspect",
                context.strip(),
                "--format",
                "{{.Endpoints.docker.Host}}",
            ],
        )
    return {
        "context": context,
        "endpoint": endpoint,
        "info": _command(run, ["docker", "info", "--format", INFO_FORMAT]),
        "platform": _command(
            run, ["docker", "version", "--format", "{{.Server.Platform.Name}}"]
        ),
        # Podman's compatibility API names itself here ("Podman Engine") even
        # behind /var/run/docker.sock or TCP, where nothing else need say so.
        "components": _command(
            run,
            [
                "docker",
                "version",
                "--format",
                "{{range .Server.Components}}{{.Name}}\n{{end}}",
            ],
        ),
    }


# Positional arguments only ($1 state marker, $2 clones marker): nothing
# reaches the container through its environment. One line per check; exit 0,
# so a non-zero exit is Docker's own.
PROBE_SCRIPT = """\
seen() {
  if [ -d "$1" ] && [ ! -x "$1" ]; then echo "UNREADABLE $3"; return 1; fi
  if [ ! -f "$1/$2" ]; then echo "MISSING $3"; return 1; fi
  if ! cat "$1/$2" >/dev/null 2>&1; then echo "UNREADABLE $3"; return 1; fi
  echo "OK $3"
}
wrote() {
  if touch "$1/$2.w" 2>/dev/null; then echo "OK-W $3"; else echo "UNWRITABLE $3"; fi
}
if seen /probe/state "$1" state; then wrote /probe/state "$1" state; fi
if seen /probe/repos "$2" repos; then wrote /probe/repos "$2" repos; fi
exit 0
"""

# A separate preflight for the account boundary. The source is deliberately
# group-writable by the host user's gid: a native bind mount preserves that
# access, while a mount that collapses ownership to an unrelated 0:0 does not.
AGENT_MOUNT_PROBE_SCRIPT = """\
if ! cat "/probe/agent/$1" >/dev/null 2>&1; then
  echo "UNREADABLE agent"
elif touch "/probe/agent/$1.w" 2>/dev/null; then
  echo "OK agent"
else
  echo "UNWRITABLE agent"
fi
exit 0
"""


def agent_mount_probe(
    source: pathlib.Path,
    image_ref: str,
    *,
    uid: int,
    gid: int,
    marker: str,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """Prove a bind source is usable by the separate agent account.

    No provider or runner environment reaches this container. In particular,
    do not add supplementary group 0 here: doing so would hide engines that
    report every bind as root-owned even though the real one-off login
    container runs only as the rendered agent uid/gid.
    """
    argv = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--user",
        f"{agent_uid(uid)}:{gid}",
        "--entrypoint",
        "sh",
        "-v",
        f"{source}:/probe/agent",
        image_ref,
        "-c",
        AGENT_MOUNT_PROBE_SCRIPT,
        "sh",
        marker,
    ]
    done = run(argv, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        detail = " ".join(
            line.strip()
            for line in (done.stderr or "").splitlines()
            if line.strip() and "docker run --help" not in line
        ) or _last_meaningful(done.stdout)
        raise DockerFailed(f"the agent-account mount probe failed: {detail}")
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]


def probe(
    spot: Spot,
    image_ref: str,
    repos_dir: pathlib.Path,
    *,
    uid: int,
    gid: int,
    markers: tuple[str, str],
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """A throwaway container from the pinned image, as the compose user, with
    the two root directories mounted and nothing else (FR-022): no token, no
    environment, no pull. The wizard places and removes the markers."""
    argv = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--user",
        f"{uid}:{gid}",
        "--group-add",
        "0",
        "--entrypoint",
        "sh",
        "-v",
        f"{spot.state}:/probe/state",
        "-v",
        f"{repos_dir}:/probe/repos",
        image_ref,
        "-c",
        PROBE_SCRIPT,
        "sh",
        markers[0],
        markers[1],
    ]
    done = run(argv, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        # stderr first: `Mounts denied: …` and `--pull never`'s "No such
        # image" are Docker's own lines, and the script itself prints only
        # to stdout.
        # `See 'docker run --help'.` follows the cause: keep every other line.
        detail = " ".join(
            line.strip()
            for line in (done.stderr or "").splitlines()
            if line.strip() and "docker run --help" not in line
        ) or _last_meaningful(done.stdout)
        raise DockerFailed(f"the root probe failed: {detail}")
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
