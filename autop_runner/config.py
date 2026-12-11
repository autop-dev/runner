"""Local runner configuration, schema v1.

This file is *non-secret* by contract: it names the runner, lists the
repositories it has cloned and where, and which runtimes it offers. The runner
credential and the control-plane URL come from the environment
(`AUTOP_URL`, `AUTOP_RUNNER_ID`, `AUTOP_RUNNER_TOKEN`) so the file can be committed
to a dotfiles repo or shown in a bug report without leaking anything.

Everything reported from this file can only *narrow* the capability policy the
tenant configured on the plane; it can never widen it (spec FR-015).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field

from autop_runner import gitenv
from autop_runner.protocol import RUNTIMES

SCHEMA_VERSION = 1
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_FLUTTER_RE = re.compile(r"^\d+\.\d+\.\d+$")
# The variable a test PostgreSQL's URL is exported under (control C99). Never
# one the runner, git or gh reads, and never a credential-shaped name: the URL
# carries fixed non-secret credentials, but the name must not shadow a secret.
_TEST_DB_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_TEST_DB_ENV_REFUSED_PREFIXES = ("AUTOP", "GIT_", "GH_", "GITHUB_", "SSH_")
_TEST_DB_ENV_REFUSED_WORDS = ("TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL")
_ORIGIN_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<name>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def git_read_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for a read-only `git` subprocess run against an arbitrary
    repo path (`-C <path> ...`): `gitenv.scrub` of `base` (default
    `os.environ`; pass an explicit mapping in tests), so an inherited
    `GIT_DIR` cannot make every child answer for one repository."""
    return gitenv.runner_git_env(os.environ if base is None else base)


def valid_full_name(full_name: str) -> bool:
    """True for a well-formed `owner/name`: rejects anything `_REPO_RE`
    rejects, which includes a `.`/`..` path segment (either side must start
    alphanumeric) and a trailing slash -- both of which, left unchecked,
    would let a path-traversal-shaped name turn into a `repos_dir`-escaping
    path."""
    return bool(_REPO_RE.match(full_name))


class ConfigError(ValueError):
    """The runner config is malformed; the message names the field, not values."""


@dataclass(frozen=True)
class RepoMapping:
    full_name: str
    workspace: pathlib.Path


@dataclass(frozen=True)
class MobileProfile:
    android_home: pathlib.Path
    java_home: pathlib.Path
    flutter: str


@dataclass(frozen=True)
class TestPostgres:
    """A disposable PostgreSQL the runner offers its jobs (control C99): its
    URL is exported as `env` to every job, whose test suites read it."""

    env: str


def parse_test_postgres(raw: object) -> TestPostgres:
    if not isinstance(raw, dict):
        raise ConfigError("test_postgres: must be an object")
    env = raw.get("env")
    if not isinstance(env, str) or not _TEST_DB_ENV_RE.fullmatch(env):
        raise ConfigError("test_postgres.env: must be an UPPER_SNAKE variable name")
    if env.startswith(_TEST_DB_ENV_REFUSED_PREFIXES) or any(
        word in env for word in _TEST_DB_ENV_REFUSED_WORDS
    ):
        raise ConfigError(
            "test_postgres.env: must not be a runner, git, GitHub or "
            "credential-shaped variable"
        )
    return TestPostgres(env)


@dataclass(frozen=True)
class RunnerConfig:
    name: str
    labels: tuple[str, ...]
    max_concurrent_jobs: int
    repos: tuple[RepoMapping, ...]
    runtimes: tuple[str, ...] = field(default_factory=tuple)
    repos_dir: pathlib.Path | None = None
    mobile: MobileProfile | None = None
    test_postgres: TestPostgres | None = None

    @classmethod
    def from_dict(cls, raw: dict) -> RunnerConfig:
        if not isinstance(raw, dict):
            raise ConfigError("config must be a JSON object")
        if raw.get("schema_version") != SCHEMA_VERSION:
            raise ConfigError(f"schema_version must be {SCHEMA_VERSION}")

        name = raw.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ConfigError(
                "name must be 1-63 chars of [a-z0-9-], starting alphanumeric"
            )

        labels = raw.get("labels", [])
        if not isinstance(labels, list) or not all(
            isinstance(x, str) and x for x in labels
        ):
            raise ConfigError("labels must be a list of non-empty strings")

        max_jobs = raw.get("max_concurrent_jobs", 1)
        if not isinstance(max_jobs, int) or isinstance(max_jobs, bool) or max_jobs < 1:
            raise ConfigError("max_concurrent_jobs must be an integer >= 1")

        repos_raw = raw.get("repos", {})
        if not isinstance(repos_raw, dict):
            raise ConfigError(
                "repos must be an object of {owner/name: {workspace: path}}"
            )
        repos: list[RepoMapping] = []
        for full_name, entry in repos_raw.items():
            if not _REPO_RE.match(full_name):
                raise ConfigError(f"repos: {full_name!r} is not an owner/name")
            ws = entry.get("workspace") if isinstance(entry, dict) else None
            if not isinstance(ws, str) or not ws:
                raise ConfigError(f"repos[{full_name}].workspace is required")
            path = pathlib.Path(ws).expanduser()
            if not path.is_absolute():
                raise ConfigError(f"repos[{full_name}].workspace must be absolute")
            repos.append(RepoMapping(full_name, path))

        runtimes = raw.get("runtimes", [])
        if not isinstance(runtimes, list) or not all(
            isinstance(x, str) for x in runtimes
        ):
            raise ConfigError("runtimes must be a list of strings")
        unknown = sorted(set(runtimes) - set(RUNTIMES))
        if unknown:
            raise ConfigError(f"runtimes: unknown {unknown}; allowed {list(RUNTIMES)}")

        repos_dir_raw = raw.get("repos_dir")
        repos_dir: pathlib.Path | None = None
        if repos_dir_raw is not None:
            if not isinstance(repos_dir_raw, str) or not repos_dir_raw:
                raise ConfigError("repos_dir must be a non-empty string")
            repos_dir = pathlib.Path(repos_dir_raw).expanduser()
            if not repos_dir.is_absolute():
                raise ConfigError("repos_dir must be absolute")

        mobile: MobileProfile | None = None
        if "mobile" in raw:
            mobile_raw = raw["mobile"]
            if not isinstance(mobile_raw, dict):
                raise ConfigError("mobile.block: must be an object")
            paths: dict[str, pathlib.Path] = {}
            for key in ("android_home", "java_home"):
                value = mobile_raw.get(key)
                if not isinstance(value, str) or not value:
                    raise ConfigError(f"mobile.{key}: must be a non-empty path")
                try:
                    paths[key] = pathlib.Path(value).expanduser()
                except RuntimeError as exc:
                    raise ConfigError(
                        f"mobile.{key}: could not expand user path"
                    ) from exc
                if not paths[key].is_absolute():
                    raise ConfigError(f"mobile.{key}: must be absolute")
            flutter = mobile_raw.get("flutter")
            if not isinstance(flutter, str) or not _FLUTTER_RE.fullmatch(flutter):
                raise ConfigError("mobile.flutter: must be an N.N.N version")
            mobile = MobileProfile(paths["android_home"], paths["java_home"], flutter)

        test_postgres = (
            parse_test_postgres(raw["test_postgres"])
            if "test_postgres" in raw
            else None
        )

        return cls(
            name=name,
            labels=tuple(labels),
            max_concurrent_jobs=max_jobs,
            repos=tuple(repos),
            runtimes=tuple(dict.fromkeys(runtimes)),
            repos_dir=repos_dir,
            mobile=mobile,
            test_postgres=test_postgres,
        )

    @classmethod
    def load(cls, path: pathlib.Path) -> RunnerConfig:
        try:
            raw = json.loads(path.read_text())
        except FileNotFoundError as exc:
            raise ConfigError(f"config file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config file is not valid JSON: {path}") from exc
        return cls.from_dict(raw)

    def ready_repos(self) -> tuple[RepoMapping, ...]:
        """Explicit mappings whose workspace holds a checkout (`.git`, a
        directory or a worktree's file), plus every GitHub clone found
        under `repos_dir` (flat or owner/name) (identified by its `origin` URL, so a repo
        the plane prepared is reported without editing this file). An empty
        mapped directory is not ready: reporting it would let the plane offer
        work the runner can only refuse. Calls `git remote get-url` once per
        child of `repos_dir`; keep `repos_dir` to the runner's own clones."""
        explicit = [
            r
            for r in self.repos
            if (r.workspace / ".git").exists()
            and gitenv.unsafe_local_config(r.workspace) is None
        ]
        seen = {r.full_name.lower() for r in explicit}
        found: list[RepoMapping] = []
        for path, full_name in _discover(self.repos_dir):
            if full_name.lower() not in seen:
                found.append(RepoMapping(full_name, path))
                seen.add(full_name.lower())
        return tuple(explicit + sorted(found, key=lambda r: r.full_name))

    def clone_of(self, full_name: str) -> pathlib.Path | None:
        """A clone we can prove is `full_name` -- what flow executors run in.
        The explicit mapping (trusted: the operator configured it), else the
        likely `<repos_dir>/<name>` only if its `origin` is `full_name` (one
        `git remote get-url`, checked before scanning every sibling), else a
        clone found elsewhere under `repos_dir` by its origin; None
        otherwise, and None for a malformed `full_name`. Never the
        unverified `<repos_dir>/<name>` fallback: `acme/app` and `other/app`
        share that path, and a flow must not run an agent in the wrong repo.
        Case-insensitive, as GitHub names are. Runs per job, unlike
        `ready_repos` (registration and `status`) -- hence the likely path
        first."""
        if not valid_full_name(full_name):
            return None
        wanted = full_name.lower()
        for r in self.repos:
            if r.full_name.lower() == wanted:
                gitenv.refuse_unsafe_local_config(r.workspace)
                return r.workspace
        if self.repos_dir is not None:
            for likely in (
                self.repos_dir / full_name.split("/")[-1],
                self.repos_dir.joinpath(*wanted.split("/")),
            ):
                name = _origin_name(likely, refuse_unsafe=True)
                if name is not None and name.lower() == wanted:
                    return likely
        for path, name in _discover(self.repos_dir):
            if name.lower() == wanted:
                return path
        return None

    def workspace_for(self, full_name: str) -> pathlib.Path | None:
        """Reuse an existing clone or mapping; otherwise use owner/name.

        Keeping the owner in new clone paths allows same-named repositories
        from different organisations. Existing flat clones remain discoverable
        without moving worktrees. Prepare still verifies the target's origin.
        Flows must use `clone_of`, never this unverified destination.
        """
        if not valid_full_name(full_name):
            return None
        found = self.clone_of(full_name)
        if found is not None or self.repos_dir is None:
            return found
        return self.repos_dir.joinpath(*full_name.lower().split("/"))


def _origin_name(path: pathlib.Path, *, refuse_unsafe: bool = False) -> str | None:
    """`owner/name` from `path`'s `origin` remote, or None if `path` is not a
    git checkout, has no readable `origin`, or that origin is not a
    well-formed GitHub `owner/name` (also rejects a syntactically-permissive
    `_ORIGIN_RE` match, e.g. `../..`, that `valid_full_name` would refuse;
    see `origin_repo_name`). Read-only; any failure means 'not a usable
    clone', not an error."""
    if not (path / ".git").exists():
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=gitenv.runner_repository_env(path),
        )
    except gitenv.UnsafeRepositoryConfig:
        if refuse_unsafe:
            raise
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return origin_repo_name(r.stdout)


def origin_repo_name(url: str) -> str | None:
    """`owner/name` from a GitHub remote URL -- `https://github.com/o/n`,
    `git@github.com:o/n`, `ssh://git@github.com/o/n`, each with or without
    `.git` or a trailing slash -- or None for anything else, including a
    syntactically-permissive `_ORIGIN_RE` match (e.g. `../..`) that
    `valid_full_name` refuses. Case is preserved; compare lowercased."""
    m = _ORIGIN_RE.match(url.strip())
    if not m or not valid_full_name(m["name"]):
        return None
    return m["name"]


def _discover(repos_dir: pathlib.Path | None) -> list[tuple[pathlib.Path, str]]:
    """Discover flat and owner/name GitHub clones below `repos_dir`. Read-only; failures are
    'not a clone'. An unreadable `repos_dir` (e.g. permission denied partway
    through the listing) is 'no more clones found', not a crash."""
    if repos_dir is None or not repos_dir.is_dir():
        return []
    out: list[tuple[pathlib.Path, str]] = []
    try:
        children = sorted(p for p in repos_dir.iterdir() if p.is_dir())
    except OSError:
        return out
    for child in children:
        name = _origin_name(child)
        if name is not None:
            out.append((child, name))
        elif not (child / ".git").exists() and not child.is_symlink():
            # One namespace level only; never traverse a checkout's contents
            # or temporary clones still being prepared.
            if child.name.startswith("."):
                continue
            try:
                nested = sorted(p for p in child.iterdir() if p.is_dir())
            except OSError:
                continue
            for candidate in nested:
                name = _origin_name(candidate)
                if name is not None:
                    out.append((candidate, name))
    return out
