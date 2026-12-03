"""Per-repository toolchains (R033): what a worktree pins, on PATH.

The image carries one Node (R032), but every repository pins its own: Node in
`.nvmrc` or `engines`, Python in `.python-version`, Go in `go.mod`. Before an
agent spawns, the runner reads those declarations itself, installs each with
the image's pinned `mise` into `<state>/toolchains` (the mounted state
directory, so a container recreate keeps them), and prepends their `bin`
directories to the job's PATH. Node's bundled corepack then serves the pnpm or
yarn pinned in `packageManager`.

`mise` never reads the repository's configuration: it runs from the toolchain
directory with its own config isolated there, and only core tools at
strictly-shaped versions are passed, so a declaration cannot name a plugin,
backend, hook, task or env. Without `mise` (a direct host that does not have
it) or without declarations, the environment is returned unchanged; a failed
install is logged and leaves the job on the image's tools rather than failing
it here.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tomllib

from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import EventSink
from autop_runner.mobile import flutter_sdk

log = logging.getLogger("autop.runner.toolchain")

TOOLS = ("node", "python", "go")
_ALIASES = {"nodejs": "node", "golang": "go"}
# A concrete or prefix version (`22`, `22.12.0`, `3.13`, `1.23rc1`) or `lts`.
_VERSION = re.compile(r"^(?:lts|\d+(?:\.\d+){0,2}(?:[a-z]+\d*)?)$")
_PACKAGE_MANAGER = re.compile(r"^(pnpm|yarn)@\d+\.\d+\.\d+")
INSTALL_TIMEOUT_SECONDS = 900


@dataclasses.dataclass(frozen=True)
class Tool:
    name: str
    version: str
    source: str

    @property
    def spec(self) -> str:
        return f"{self.name}@{self.version}"


def _version(raw: str) -> str | None:
    value = raw.strip().lower().removeprefix("v")
    if value in ("lts/*", "node", "lts/latest") or value.startswith("lts/"):
        value = "lts"
    return value if _VERSION.match(value) else None


def _read(path: pathlib.Path) -> str | None:
    try:
        return path.read_text() if path.is_file() else None
    except (OSError, UnicodeDecodeError):
        return None


def node_from_engines(spec: str) -> str | None:
    """The major (or major.minor) an `engines.node` range asks for.

    An upper bound decides (`>=22.12 <23` is 22); `^22`, `~22.12`, `22.x` and a
    bare version name theirs. A lower bound alone (`>=18`) says nothing an
    image Node of a later major fails, so it installs nothing.
    """
    text = spec.strip().split("||")[0].strip()
    upper = re.search(r"<\s*v?(\d+)(?:\.0)*(?![.\d])", text)
    if upper and int(upper.group(1)) > 0:
        return str(int(upper.group(1)) - 1)
    upper_eq = re.search(r"<=\s*v?(\d+)", text)
    if upper_eq:
        return upper_eq.group(1)
    if text.startswith(">"):
        return None
    match = re.match(r"^[\^~=]?\s*v?(\d+)(?:\.(\d+|x|\*))?", text)
    if not match:
        return None
    major, minor = match.group(1), match.group(2)
    if text.startswith("~") and minor and minor.isdigit():
        return f"{major}.{minor}"
    return major


def _from_mise_toml(cwd: pathlib.Path) -> tuple[dict[str, str], str] | None:
    for name in ("mise.toml", ".mise.toml"):
        text = _read(cwd / name)
        if text is None:
            continue
        try:
            tools = tomllib.loads(text).get("tools", {})
        except tomllib.TOMLDecodeError:
            return None
        found = {}
        for key, value in tools.items() if isinstance(tools, dict) else ():
            if isinstance(value, list) and value:
                value = value[0]
            if isinstance(value, dict):
                value = value.get("version")
            if isinstance(value, str):
                found[_ALIASES.get(key, key)] = value
        return found, name
    return None


def _from_tool_versions(cwd: pathlib.Path) -> dict[str, str]:
    found = {}
    for line in (_read(cwd / ".tool-versions") or "").splitlines():
        words = line.split("#", 1)[0].split()
        if len(words) >= 2:
            found.setdefault(_ALIASES.get(words[0], words[0]), words[1])
    return found


def _package_json(cwd: pathlib.Path) -> dict:
    try:
        data = json.loads(_read(cwd / "package.json") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _from_idiomatic(cwd: pathlib.Path, package: dict) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for name in (".nvmrc", ".node-version"):
        text = _read(cwd / name)
        if text and text.strip():
            found["node"] = (text.strip().splitlines()[0], name)
            break
    engines = package.get("engines")
    if "node" not in found and isinstance(engines, dict):
        node = engines.get("node")
        major = node_from_engines(node) if isinstance(node, str) else None
        if major:
            found["node"] = (major, "package.json engines.node")
    text = _read(cwd / ".python-version")
    if text and text.strip():
        found["python"] = (text.strip().splitlines()[0], ".python-version")
    gomod = _read(cwd / "go.mod") or ""
    toolchain = re.search(r"^toolchain\s+go(\S+)", gomod, re.MULTILINE)
    directive = re.search(r"^go\s+(\d+\.\d+(?:\.\d+)?)\s*$", gomod, re.MULTILINE)
    if toolchain or directive:
        found["go"] = ((toolchain or directive).group(1), "go.mod")
    return found


def declared(cwd: pathlib.Path) -> list[Tool]:
    """The supported tools `cwd` pins, highest-precedence declaration first:
    `mise.toml`, then `.tool-versions`, then each tool's idiomatic file."""
    package = _package_json(cwd)
    chosen: dict[str, Tool] = {}

    def offer(name: str, raw: str, source: str) -> None:
        if name not in TOOLS or name in chosen:
            return
        version = _version(raw)
        if version is None:
            log.info("toolchain: ignoring %s %r from %s", name, raw, source)
            return
        chosen[name] = Tool(name, version, source)

    mise = _from_mise_toml(cwd)
    if mise:
        for name, raw in mise[0].items():
            offer(name, raw, mise[1])
    for name, raw in _from_tool_versions(cwd).items():
        offer(name, raw, ".tool-versions")
    for name, (raw, source) in _from_idiomatic(cwd, package).items():
        offer(name, raw, source)
    return [chosen[name] for name in TOOLS if name in chosen]


def package_manager(cwd: pathlib.Path) -> str | None:
    """`pnpm` or `yarn` when `packageManager` pins one (corepack serves it)."""
    value = _package_json(cwd).get("packageManager")
    match = _PACKAGE_MANAGER.match(value) if isinstance(value, str) else None
    return match.group(1) if match else None


@contextlib.contextmanager
def _locked(path: pathlib.Path):
    """One installer at a time across this runner's concurrent jobs."""
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _mise_env(env: dict, root: pathlib.Path) -> dict:
    isolated = {key: value for key, value in env.items() if not key.startswith("MISE_")}
    return {
        **isolated,
        "MISE_DATA_DIR": str(root),
        "MISE_CACHE_DIR": str(root / "cache"),
        "MISE_CONFIG_DIR": str(root / "config"),
        "MISE_STATE_DIR": str(root / "state"),
        "MISE_GLOBAL_CONFIG_FILE": str(root / "config" / "config.toml"),
        "MISE_YES": "1",
        "MISE_PARANOID": "1",
    }


def _run(argv: list[str], *, env: dict, cwd: pathlib.Path) -> str:
    return subprocess.run(
        argv,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=INSTALL_TIMEOUT_SECONDS,
    ).stdout.strip()


def provision(
    settings: RuntimeSettings,
    cwd: pathlib.Path,
    env: dict,
    *,
    sink: EventSink | None = None,
) -> dict:
    """`env` with `cwd`'s declared toolchains first on PATH (see module doc)."""
    tools = declared(cwd)
    mise = shutil.which("mise", path=env.get("PATH")) or shutil.which("mise")
    if tools and not mise:
        log.info("toolchain: no mise on PATH; %s left to the image", tools)
    if settings.mobile is None and (not tools or not mise):
        return env
    root = settings.state_dir / "toolchains"
    root.mkdir(parents=True, exist_ok=True)
    mise_env = _mise_env(env, root)
    bins: list[str] = []
    with _locked(root / ".install.lock"):
        for tool in tools if mise else ():
            try:
                _run([mise, "install", tool.spec], env=mise_env, cwd=root)
                where = pathlib.Path(
                    _run([mise, "where", tool.spec], env=mise_env, cwd=root)
                )
            except (OSError, subprocess.SubprocessError) as exc:
                detail = getattr(exc, "stderr", None) or exc
                log.warning(
                    "toolchain: %s from %s failed: %s", tool.spec, tool.source, detail
                )
                continue
            bins.append(str(where / "bin"))
            if tool.name == "node":
                _enable_corepack(where / "bin", cwd, mise_env)
        prepared = (
            {**env, "PATH": os.pathsep.join([*bins, env.get("PATH", "")])}
            if bins
            else env
        )
        if settings.mobile is not None:
            prepared = flutter_sdk.job_env(settings.mobile, cwd, prepared, root)
    if bins:
        if sink is not None:
            sink.activity("toolchain: " + ", ".join(t.spec for t in tools))
        log.info("toolchain: %s on PATH for %s", ", ".join(bins), cwd)
    return prepared


def _enable_corepack(bin_dir: pathlib.Path, cwd: pathlib.Path, env: dict) -> None:
    """Corepack's shims next to the pinned Node, for its `packageManager`."""
    manager = package_manager(cwd)
    corepack = bin_dir / "corepack"
    if manager is None or (bin_dir / manager).exists():
        return
    if not corepack.exists():
        log.info(
            "toolchain: %s has no corepack; %s left to the image", bin_dir, manager
        )
        return
    path_env = {**env, "PATH": os.pathsep.join([str(bin_dir), env.get("PATH", "")])}
    try:
        _run([str(corepack), "enable", manager], env=path_env, cwd=bin_dir)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("toolchain: corepack enable %s failed: %s", manager, exc)
