"""Which container engine `docker` talks to, and what to do when it cannot see
the root.

Identification only chooses remedy text (FR-017): the probe in `container`,
not the name of the engine, decides whether a directory is visible. Every
fact is a read (`container.engine_facts`), so preflight stays write-free.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping

from autop_runner.setup import colima, container

# Podman's own sockets: `podman.sock`, `podman-machine-default-api.sock`. Not
# "podman" anywhere in the endpoint: that may be a user or directory name.
PODMAN_SOCKET = re.compile(r"/podman[^/]*\.sock$")
SUPPORTED = (
    "Podman's Docker emulation is not supported; use Docker Desktop, Colima, "
    "OrbStack, Rancher Desktop or Docker Engine"
)


@dataclasses.dataclass(frozen=True)
class Engine:
    kind: str  # docker-desktop, colima, orbstack, rancher-desktop, podman,
    # docker-engine, docker-engine-rootless, docker-engine-snap
    label: str
    endpoint: str = ""
    context: str = ""
    docker_host_override: bool = False
    ncpu: int | None = None
    mem_bytes: int | None = None
    colima_profile: str | None = None

    @property
    def found(self) -> str:
        """The `Checked:` entry; says when `DOCKER_HOST` beats the context."""
        if not self.docker_host_override:
            return self.label
        return f"{self.label} (DOCKER_HOST overrides context {self.context or '?'})"


@dataclasses.dataclass(frozen=True)
class ProbeFailure:
    """`cause`: not-visible, unreadable, unwritable, host-unwritable (the host
    refused before the probe could run), mounts-denied or run-failed;
    `detail` adds what was seen."""

    path: pathlib.Path
    cause: str
    detail: str = ""


def _int(text: str) -> int | None:
    return int(text) if text.strip().isdigit() else None


def identify(
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    env: Mapping[str, str],
) -> Engine:
    facts = container.engine_facts(run)
    context = (facts["context"] or "").strip()
    override = bool(env.get("DOCKER_HOST"))
    endpoint = env["DOCKER_HOST"] if override else (facts["endpoint"] or "").strip()
    info = (facts["info"] or "").rstrip("\n").split("\t")
    info += [""] * (6 - len(info))
    system, name, ncpu, mem, security, root_dir = (part.strip() for part in info[:6])
    platform_name = (facts["platform"] or "").strip()
    components = (facts.get("components") or "").strip()
    common = {
        "endpoint": endpoint,
        "context": context,
        "docker_host_override": override,
        "ncpu": _int(ncpu),
        "mem_bytes": _int(mem),
    }
    socket = colima.profile_for(endpoint)
    # Not `name`: that is the daemon host's hostname, which can say anything.
    # Behind a generic socket or TCP only the server component names Podman,
    # and its root directory is its own storage (`.../containers/storage`).
    if (
        "podman" in f"{platform_name} {system} {components}".lower()
        or PODMAN_SOCKET.search(endpoint)
        or root_dir.rstrip("/").endswith("/containers/storage")
    ):
        return Engine("podman", "Podman", **common)
    if system == "Docker Desktop" or platform_name.startswith("Docker Desktop"):
        version = re.match(r"Docker Desktop\s+(\S+)", platform_name)
        label = f"Docker Desktop {version.group(1)}" if version else "Docker Desktop"
        return Engine("docker-desktop", label, **common)
    if socket or name == "colima" or name.startswith("colima-"):
        profile = socket or (
            "default" if name == "colima" else name.removeprefix("colima-")
        )
        return Engine(
            "colima", f"Colima (profile {profile})", colima_profile=profile, **common
        )
    if system == "OrbStack" or name == "orbstack" or "/.orbstack/" in endpoint:
        return Engine("orbstack", "OrbStack", **common)
    if "rancher-desktop" in name or "/.rd/" in endpoint:
        return Engine("rancher-desktop", "Rancher Desktop", **common)
    if "rootless" in security:
        return Engine("docker-engine-rootless", "Docker Engine (rootless)", **common)
    if root_dir.startswith("/var/snap/docker"):
        return Engine("docker-engine-snap", "Docker Engine (snap)", **common)
    return Engine("docker-engine", "Docker Engine", **common)


def _what_failed(engine: Engine, failure: ProbeFailure) -> str:
    path, label = failure.path, engine.label
    return {
        "not-visible": f"{path} is not visible to {label}: the probe container "
        "found no such directory, or one without the marker the wizard placed "
        "there (a phantom the engine created earlier).",
        "mounts-denied": f"{label} refused to mount {path} ({failure.detail}).",
        "unreadable": f"{label} shows {path}, but the runner's user cannot read "
        "the private file the wizard placed there.",
        "unwritable": f"{label} shows {path}, but the runner's user cannot write "
        f"a file there that you own{f' ({failure.detail})' if failure.detail else ''}.",
        "host-unwritable": f"{path} is not writable by your user on this host"
        f"{f' ({failure.detail})' if failure.detail else ''}, so whether {label} "
        "sees it could not be checked.",
    }.get(failure.cause, f"The root probe failed for {path}: {failure.detail}.")


def _action(
    engine: Engine,
    failure: ProbeFailure,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    repos_dir: pathlib.Path,
) -> list[str]:
    alt = "or choose `--home` in a directory the engine already shares"
    if failure.cause == "run-failed":
        return [
            "Make sure `docker run` works with the pinned image (the line above "
            "says why it did not), then run setup again."
        ]
    outside = not repos_dir.resolve().is_relative_to(home.resolve())
    also = f" and {repos_dir}" if outside else ""
    if engine.kind == "docker-desktop":
        return [
            f"Add {home}{also} under Docker Desktop → Settings → Resources → "
            "File sharing, or choose `--home` under a shared directory (/Users "
            "on macOS)."
        ]
    if engine.kind == "colima":
        profile = engine.colima_profile or "default"
        flag = "" if profile == "default" else f" -p {profile}"
        lines = _colima_proposal(engine, home=home, state=state, repos_dir=repos_dir)
        # Only when the marker was not seen: a directory whose marker the
        # container read is the host's own, and `rm -rf` there would delete it.
        if failure.cause == "not-visible":
            quoted = shlex.quote(str(failure.path))
            lines.append(
                f"An earlier failed bind may have left a phantom {failure.path} "
                f"inside the Colima VM: only when `colima ssh{flag} -- ls -la "
                f"{quoted}` shows it root-owned and without your files, remove it "
                f"with `colima ssh{flag} -- sudo rm -rf {quoted}` (printed, not run)."
            )
        return lines
    if engine.kind == "rancher-desktop":
        return [
            f"Add {home}{also} to Rancher Desktop's shared directories (Preferences → "
            f"Virtual Machine → Volumes), {alt}."
        ]
    if engine.kind == "docker-engine-snap":
        return [
            "Docker installed as a snap only sees non-hidden paths under your "
            "home directory (its home confinement): choose `--home` there, or "
            "install Docker Engine from Docker's own packages."
        ]
    return [f"Make {home}{also} visible and writable to {engine.label}, {alt}."]


def _colima_proposal(
    engine: Engine,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    repos_dir: pathlib.Path,
) -> list[str]:
    """The profile's mounts as its `colima.yaml` lists them, and both ways out:
    `--home` inside a writable mount, or the root added at a restart that keeps
    every existing mount (FR-027, FR-028)."""
    profile = engine.colima_profile or "default"
    path = colima.config_path(profile, endpoint=engine.endpoint)
    config = colima.read_config(path)
    note = "" if config.explicit else " (no `mounts:` list: Colima's defaults)"
    lines = [f"Colima profile {profile} mounts, from {path}{note}:"]
    lines += [
        f"  {m.location} ({'writable' if m.writable else 'read-only'})"
        for m in config.mounts
    ]
    try:
        proposal = colima.propose(config, home=home, state=state, repos_dir=repos_dir)
    except ValueError as exc:
        return [*lines, f"{exc}."]
    if proposal.home_inside is not None:
        lines.append(
            f"Either (a) run setup with `--home {shlex.quote(str(proposal.home_inside))}`,"
            " inside a writable mount, or"
        )
    added = " plus ".join(str(p) for p in proposal.add_mounts)
    why = f"with {added} added" if added else "so the VM picks up its mounts"
    stop = shlex.join(colima.stop_argv(profile))
    b = "(b) " if proposal.home_inside else ""
    if not config.exact:
        # A `--mount` list replaces the profile's, and this one could not be
        # rebuilt exactly: the file keeps its own entries, so it is edited.
        edit = shlex.join([*colima.start_argv(profile), "--edit"])
        lines.append(
            f"{b}restart Colima {why}: {path} is missing or not read exactly (a "
            "flow-style `mounts:` list or a `mountPoint`), so no command that "
            f"replaces its mounts is printed; run `{stop}` then `{edit}`"
            + (
                f" and add {added} under `mounts:` as writable entries, keeping "
                "every entry already there (never ~)."
                if added
                else ", keeping every entry under `mounts:`."
            )
        )
        return lines
    start = colima.start_argv(profile, colima.restart_mounts(config, proposal))
    lines.append(
        f"{b}restart Colima {why}, keeping every mount above (never ~): "
        f"`{stop}` then `{shlex.join(start)}`."
    )
    return lines


def remedy(
    engine: Engine,
    failure: ProbeFailure,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    repos_dir: pathlib.Path,
) -> str:
    """What failed, the engine-specific fix, and that nothing was configured."""
    lines = [_what_failed(engine, failure)]
    lines += _action(engine, failure, home=home, state=state, repos_dir=repos_dir)
    if failure.cause in {"unreadable", "unwritable", "host-unwritable"}:
        lines.append(
            f"If root owns {failure.path}, `sudo chown -R $(id -u):$(id -g) "
            f"{shlex.quote(str(failure.path))}` first."
        )
    lines.append(
        f"Checked {state} and {repos_dir}; no configuration file was written "
        "and no enrollment token was used."
    )
    return "\n".join(lines)
