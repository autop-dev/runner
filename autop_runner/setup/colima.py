"""Colima as the engine: which profile, what it mounts, what to propose, and
the exact `colima`/`brew` argv the wizard runs — only on the operator's consent.

Reads only; nothing here runs a mutation. The configuration parse needs no YAML
library (FR-035) and is advice: the probe, not this parse, decides whether a
path is visible.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import shutil
import subprocess
from collections.abc import Callable

SOCKET = re.compile(r"/\.colima/(?:([^/]+)/)?docker\.sock$")
# A top-level key as Colima writes them; any other spelling (an escape, a
# complex `?` key, a flow mapping, an anchor or tag) is YAML not read here.
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LIMA_SPACES = (
    "Lima (Colima's VM) cannot mount a path that contains a space: {path}; "
    "choose a path without spaces"
)


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str
    status: str
    cpus: int | None = None
    memory: int | None = None  # bytes
    disk: int | None = None  # bytes


@dataclasses.dataclass(frozen=True)
class Mount:
    location: pathlib.Path
    writable: bool = False

    @property
    def flag(self) -> str:
        return f"{self.location}:w" if self.writable else str(self.location)


@dataclasses.dataclass(frozen=True)
class ColimaConfig:
    mounts: tuple[Mount, ...]
    # False when `mounts:` was empty or absent: Colima then shares its
    # defaults, and a restart without additions must pass no `--mount`.
    explicit: bool = True
    mount_type: str | None = None
    vm_type: str | None = None
    cpu: int | None = None
    memory: int | None = None  # GiB
    home: pathlib.Path | None = None  # what `~` meant in the file
    # Read and fully understood: a restart repeats exactly these mounts. A
    # missing file, a flow-style list or a `mountPoint` makes it False, and
    # the wizard then prints the lines without offering to run them.
    exact: bool = True


@dataclasses.dataclass(frozen=True)
class Proposal:
    add_mounts: tuple[pathlib.Path, ...]
    home_inside: pathlib.Path | None


def installed(which: Callable[[str], str | None] = shutil.which) -> bool:
    return which("colima") is not None


def _int(value: object) -> int | None:
    try:
        return int(float(str(value)))
    except ValueError:
        return None


def profiles(run: Callable[..., subprocess.CompletedProcess]) -> list[Profile]:
    """`colima list --json` prints one JSON object per line (NDJSON)."""
    try:
        done = run(
            ["colima", "list", "--json"], capture_output=True, text=True, check=False
        )
    except OSError:
        return []
    found = []
    for line in (done.stdout or "").splitlines() if done.returncode == 0 else []:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("name"):
            found.append(
                Profile(
                    str(entry["name"]),
                    str(entry.get("status") or ""),
                    _int(entry.get("cpus")),
                    _int(entry.get("memory")),
                    _int(entry.get("disk")),
                )
            )
    return found


def profile_for(endpoint: str) -> str | None:
    """`~/.colima/<p>/docker.sock` names `<p>`; the legacy `~/.colima/docker.sock`
    is the default profile."""
    match = SOCKET.search(endpoint.removeprefix("unix://"))
    return (match.group(1) or "default") if match else None


def colima_home() -> pathlib.Path:
    """Where this user's `colima` CLI keeps its profiles: `$COLIMA_HOME`, as
    Colima itself reads it, else `~/.colima`."""
    return pathlib.Path(
        os.environ.get("COLIMA_HOME") or pathlib.Path.home() / ".colima"
    )


def local_profile(endpoint: str, *, home: pathlib.Path | None = None) -> str | None:
    """The profile whose own socket on this machine `endpoint` is, else None.
    A TCP or SSH endpoint whose daemon is only *named* colima is another
    machine's, and a socket under another user's `.colima` is that user's
    instance: `colima -p` would stop this user's profile instead."""
    if not endpoint.startswith("unix://"):
        return None
    socket = os.path.realpath(endpoint.removeprefix("unix://"))
    profile = profile_for(socket)
    if profile is None:
        return None
    root = home if home is not None else colima_home()
    own = {os.path.realpath(root / profile / "docker.sock")}
    if profile == "default":
        own.add(os.path.realpath(root / "docker.sock"))
    return profile if socket in own else None


def config_path(profile: str, *, endpoint: str = "") -> pathlib.Path:
    """Beside the profile's socket when the endpoint is one, else under `~`."""
    socket = endpoint.removeprefix("unix://")
    match = SOCKET.search(socket)
    root = pathlib.Path(socket[: match.start()]) if match else pathlib.Path.home()
    return root / ".colima" / profile / "colima.yaml"


def _scalar(value: str) -> str:
    return value.strip().strip("'\"")


def _literal(value: str) -> bool:
    """Whether `_scalar` gives the scalar's exact text: a plain value not
    ending in a quote, or one quoted pair with no escape (`\\` in double
    quotes, `''` in single) and no `#` cut out of it as a comment."""
    value = value.strip()
    if not value or value[0] not in "'\"":
        return not value.endswith(("'", '"'))
    inner = value[1:-1]
    return (
        len(value) > 1
        and value[-1] == value[0]
        and value[0] not in inner
        and (value[0] == "'" or "\\" not in inner)
    )


def default_mounts(home: pathlib.Path, profile: str) -> tuple[Mount, ...]:
    """What Colima shares when `mounts:` is empty or absent: `~` and its own
    `/tmp/<profile id>`, both writable. A `--mount` list replaces both."""
    ident = "colima" if profile == "default" else f"colima-{profile}"
    return (Mount(home, writable=True), Mount(pathlib.Path("/tmp") / ident, True))


def read_config(path: pathlib.Path) -> ColimaConfig:
    """The keys the wizard needs, line by line; `~` is the home directory that
    holds `.colima` (`path` is `<home>/.colima/<profile>/colima.yaml`)."""
    home = path.parents[2]
    try:
        text = path.read_text()
    except OSError:
        text = None
    exact = text is not None
    top: dict[str, str] = {}
    entries: list[dict[str, str]] = []
    in_mounts = False
    seen_key = False
    for raw in (text or "").splitlines():
        if raw.lstrip().startswith("#"):
            continue
        line = re.split(r"[ \t]#", raw, maxsplit=1)[0].rstrip()
        body = line.strip()
        if not body:
            continue
        if not seen_key and line[0].isspace():
            # An indented root mapping is valid YAML whose keys this parser
            # would skip: a restart would drop its mounts.
            exact = False
        seen_key = seen_key or not line[0].isspace()
        if in_mounts and body.startswith("-"):
            entries.append({})
            body = body[1:].strip()
        elif (body == "-" or body.startswith("- ")) and not line[0].isspace():
            continue  # another key's unindented block sequence
        elif not line[0].isspace():
            raw_key, _, value = body.partition(":")
            # `mounts :` and `"mounts":` are the same key as `mounts:`.
            key = _scalar(raw_key)
            if not _literal(raw_key) or not KEY.fullmatch(key):
                exact = False
            in_mounts = key == "mounts" and not _scalar(value)
            if key == "mounts" and _scalar(value) not in {"", "[]"}:
                exact = False  # a flow-style list this parser does not read
            top[key] = _scalar(value)
            continue
        if in_mounts and entries and body:
            key, _, value = body.partition(":")
            entries[-1][_scalar(key)] = _scalar(value)
            if not _literal(value) or value.strip().startswith(("&", "*", "!")):
                # A restart would pass a different pathname; an anchor, alias
                # or tag is YAML this parser does not resolve.
                exact = False

    def expand(location: str) -> pathlib.Path:
        if location == "~" or location.startswith("~/"):
            return home / location[2:]
        return pathlib.Path(location)

    mounts = tuple(
        Mount(expand(e["location"]), e.get("writable", "").lower() == "true")
        for e in entries
        if e.get("location")
    )
    exact = exact and all(set(e) <= {"location", "writable"} for e in entries)
    return ColimaConfig(
        mounts or default_mounts(home, path.parent.name),
        explicit=bool(mounts),
        mount_type=top.get("mountType") or None,
        vm_type=top.get("vmType") or None,
        cpu=_int(top.get("cpu", "")),
        memory=_int(top.get("memory", "")),
        home=home,
        exact=exact,
    )


def covering(mounts: tuple[Mount, ...], path: pathlib.Path) -> Mount | None:
    """The most specific mount containing `path`: a nested mount shadows its
    parent, so a read-only `~/Projects` beats a writable `~` beneath it."""
    path = pathlib.Path(os.path.normpath(path))
    found = [m for m in mounts if path.is_relative_to(os.path.normpath(m.location))]
    return max(
        found,
        key=lambda m: len(pathlib.Path(os.path.normpath(m.location)).parts),
        default=None,
    )


def _writable_at(mounts: tuple[Mount, ...], path: pathlib.Path) -> bool:
    mount = covering(mounts, path)
    return mount is not None and mount.writable


def propose(
    config: ColimaConfig,
    *,
    home: pathlib.Path,
    state: pathlib.Path,
    repos_dir: pathlib.Path,
) -> Proposal:
    """Only the root (and a clones directory or state outside it) as writable
    mounts, never `~`; or `--home` inside the first writable mount."""
    need = [home]
    need += [p for p in (state, repos_dir) if not covering((Mount(home),), p)]
    for path in need:
        if " " in str(path):
            raise ValueError(LIMA_SPACES.format(path=path))
    add = []
    for path in need:
        # `~` itself (or above it) is never proposed: the root is the mount.
        above_home = config.home is not None and config.home.is_relative_to(path)
        if not _writable_at(config.mounts, path) and not above_home:
            add.append(path)
    writable = next((m for m in config.mounts if m.writable), None)
    inside = writable.location / "autop" if writable else None
    if inside is not None and (
        inside == home or " " in str(inside) or not _writable_at(config.mounts, inside)
    ):
        inside = None
    return Proposal(tuple(add), inside)


def restart_mounts(config: ColimaConfig, proposal: Proposal | None) -> list[Mount]:
    """Every mount the profile already has, plus the additions. With no
    additions and an implicit (default) list, none: Colima keeps its own."""
    added = [Mount(p, writable=True) for p in (proposal.add_mounts if proposal else ())]
    if not config.explicit and not added:
        return []
    return [*config.mounts, *added]


def stop_argv(profile: str) -> list[str]:
    return ["colima", "stop", "-p", profile]


def start_argv(
    profile: str,
    mounts: list[Mount] | tuple[Mount, ...] = (),
    *,
    cpu: int | None = None,
    memory: int | None = None,
    vm: str | None = None,
    mount_type: str | None = None,
) -> list[str]:
    argv = ["colima", "start", "-p", profile]
    for mount in mounts:
        argv += ["--mount", mount.flag]
    if cpu is not None:
        argv += ["--cpu", str(cpu)]
    if memory is not None:
        argv += ["--memory", str(memory)]
    if vm is not None:
        argv += ["--vm-type", vm]
    if mount_type is not None:
        argv += ["--mount-type", mount_type]
    return argv


def recommend(jobs: int, *, host_cpus: int, host_mem_gib: int) -> tuple[int, int]:
    """(CPUs, GiB) for `jobs` at a time: two for the VM and one CPU and two GiB
    per job, at most every host CPU and half the host's memory."""
    cpu = min(host_cpus, 2 + jobs)
    mem = min(host_mem_gib // 2, max(4, 2 + 2 * jobs))
    return cpu, mem


def brew_service_started(run: Callable[..., subprocess.CompletedProcess]) -> bool:
    try:
        done = run(
            ["brew", "services", "list"], capture_output=True, text=True, check=False
        )
    except OSError:
        return False
    for line in (done.stdout or "").splitlines() if done.returncode == 0 else []:
        fields = line.split()
        if fields[:1] == ["colima"] and "started" in fields[1:2]:
            return True
    return False


def autostart_argv() -> list[str]:
    return ["brew", "services", "start", "colima"]
