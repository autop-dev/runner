"""The one git environment scrub every `git` subprocess starts from.

`git -C <path> ...` is supposed to operate on `<path>`, but an inherited
`GIT_DIR` (or `GIT_WORK_TREE`, `GIT_COMMON_DIR`, ...) overrides `-C`
entirely: every git call would silently act on whichever repository the
parent process's environment names -- discovery would report one origin for
every clone, and a flow would commit, fetch or push in the wrong repository.
Confirmed by reproduction: with `GIT_DIR` pointing at clone A,
`git -C <clone B> remote get-url origin` answers A's origin. A runner started
from a git hook, or from a shell inside another checkout, inherits exactly
that. `GIT_CONFIG` and every per-invocation `GIT_CONFIG_*` override (count,
key/value pairs, `GIT_CONFIG_PARAMETERS`, global/system file overrides) can
re-point hooks, credential helpers and remotes, so they go too; callers that
need config overrides (the job's credential helper) add their own afterwards.
Inherited `GIT_AUTHOR_*` and `GIT_COMMITTER_*` go as well: the plane names the
identity a job commits as (spec 027), and the machine's never leaks into one.

Used by read-only inspection (`config.git_read_env`) and by the job
environment every flow runs with (`credentials.env.job_env`).
"""

from __future__ import annotations

import logging
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from typing import Any

log = logging.getLogger("autop.runner")

RUNNER_CREDENTIAL_KEYS = frozenset({"AUTOP_RUNNER_TOKEN", "AUTOP_ENROLL_TOKEN"})
# Set from RuntimeSettings at runner startup, before any worker threads start.
RUNNER_PROFILE = "cloud"
RUNNER_GITCONFIG: pathlib.Path | None = None
_config_dir: tempfile.TemporaryDirectory | None = None
_config_repos_dir: pathlib.Path | None = None
_config_lock = threading.RLock()
HARDENING = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    # Runner preservation/publication never needs signatures. Keep these at
    # command scope even if inspection misses a signing-program setting.
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
    ("tag.forceSignAnnotated", "false"),
    # Only the parent checkout has been inspected. Never enter submodules
    # because of its config (including command-specific recursion defaults).
    ("submodule.recurse", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("push.recurseSubmodules", "no"),
    # Inline submodule diffs launch uninspected child Git commands, even for
    # deleted gitlinks that no longer appear in the current index.
    ("diff.submodule", "short"),
    ("diff.ignoreSubmodules", "dirty"),
    # Fetch must not start maintenance (including older Git auto-gc).
    ("maintenance.auto", "false"),
    ("gc.auto", "0"),
    # Local transport children discard command-scope hardening before loading
    # the destination's config/hooks. Cloud refuses local paths and file://.
    ("protocol.file.allow", "never"),
)
_LFS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.required": "true",
}
# Exact keys only: no entire namespace is trusted. Keep this list aligned with
# the accepted-key inventory in DECISIONS R066. Signing/recursion/maintenance
# switches here are inert for runner Git because HARDENING overrides them.
_LOCAL_KEYS = frozenset(
    [
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "core.ignorecase",
        "core.precomposeunicode",
        "core.symlinks",
        "core.worktree",
        "core.sharedrepository",
        "core.autocrlf",
        "core.eol",
        "core.safecrlf",
        "core.quotepath",
        "core.whitespace",
        "core.abbrev",
        "core.compression",
        "core.bigfilethreshold",
        "core.untrackedcache",
        "core.sparsecheckout",
        "core.sparsecheckoutcone",
        "core.description",
        "extensions.worktreeconfig",
        "extensions.objectformat",
        "extensions.refstorage",
        "extensions.partialclone",
        "user.name",
        "user.email",
        "user.useconfigonly",
        "user.signingkey",
        "init.defaultbranch",
        "branch.autosetupmerge",
        "branch.autosetuprebase",
        "branch.sort",
        "commit.gpgsign",
        "commit.cleanup",
        "tag.gpgsign",
        "tag.forcesignannotated",
        "gpg.format",
        "remote.pushdefault",
        "fetch.prune",
        "fetch.prunetags",
        "fetch.recursesubmodules",
        "pull.rebase",
        "pull.ff",
        "push.default",
        "push.autosetupremote",
        "push.recursesubmodules",
        "receive.denynonfastforwards",
        "diff.submodule",
        "diff.ignoresubmodules",
        "diff.algorithm",
        "diff.renames",
        "diff.renamelimit",
        "diff.context",
        "diff.mnemonicprefix",
        "diff.noprefix",
        "diff.colormoved",
        "status.showuntrackedfiles",
        "status.branch",
        "status.short",
        "status.relativepaths",
        "submodule.recurse",
        "submodule.active",
        "gc.auto",
        "gc.autopacklimit",
        "gc.autodetach",
        "gc.cruftpacks",
        "maintenance.auto",
        "maintenance.autodetach",
        "maintenance.strategy",
        "maintenance.gc.enabled",
        "lfs.repositoryformatversion",
        "color.ui",
        "color.diff",
        "color.status",
        "color.branch",
    ]
)
# Subsection names may contain dots; match only the section and final variable.
_LOCAL_SUBSECTION_KEYS = {
    "remote": frozenset(
        [
            "url",
            "pushurl",
            "fetch",
            "push",
            "mirror",
            "tagopt",
            "prune",
            "prunetags",
            "promisor",
            "partialclonefilter",
        ]
    ),
    "branch": frozenset(["remote", "merge", "pushremote", "rebase", "description"]),
    "submodule": frozenset(["url", "active", "fetchrecursesubmodules", "ignore"]),
}
INSPECTION_FAILED = "inspection failed"
RUNNER_CONFIG_FAILED = "runner git configuration"
GIT_LOCATION_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG",
    }
)
GIT_IDENTITY_PREFIXES = ("GIT_AUTHOR_", "GIT_COMMITTER_")


def scrub(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of `env` without `GIT_LOCATION_KEYS`, any `GIT_CONFIG_*` and
    any `GIT_IDENTITY_PREFIXES` key, with credential prompting disabled
    (`GIT_TERMINAL_PROMPT=0`)."""
    out = {
        k: v
        for k, v in env.items()
        if k not in GIT_LOCATION_KEYS
        and not k.startswith(("GIT_CONFIG_", *GIT_IDENTITY_PREFIXES))
    }
    out["GIT_TERMINAL_PROMPT"] = "0"
    return out


class RunnerGitConfigError(ValueError):
    """The runner's own git configuration is unusable; no repository is at fault."""


def _private_config(path: pathlib.Path) -> None:
    for item, mode in ((path.parent, 0o700), (path, 0o600)):
        info = item.lstat()
        expected_type = stat.S_ISDIR if item == path.parent else stat.S_ISREG
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode
            or not expected_type(info.st_mode)
        ):
            raise RunnerGitConfigError("runner git configuration is not private")


def write_runner_gitconfig(repos_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Use private ephemeral storage, never bind-mounted state or TMPDIR."""
    global RUNNER_GITCONFIG, _config_dir, _config_repos_dir
    with _config_lock:
        # /tmp is container-local even on Docker Desktop. Resolve macOS's
        # /tmp symlink, then verify every ancestor is controlled by root.
        root = pathlib.Path("/tmp").resolve()
        for parent in (root, *root.parents):
            info = parent.stat()
            if info.st_uid != 0 or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise RunnerGitConfigError(
                    "runner git configuration needs a trusted /tmp"
                )
        private = tempfile.TemporaryDirectory(prefix="autop-git-", dir=root)
        path = pathlib.Path(private.name) / "runner.gitconfig"
        _write_config(path, repos_dir)
        _private_config(path)
        _config_dir = private
        RUNNER_GITCONFIG = path
        _config_repos_dir = repos_dir
        return path


def _current_gitconfig() -> pathlib.Path:
    """The verified runner gitconfig, rewritten when something deleted it.

    macOS deletes /tmp files untouched for about three days (tmp_cleaner), and
    systemd-tmpfiles can age them out on Linux, while a runner stays up for weeks.
    Only absence is repaired, in a new private directory with the same trusted
    checkout root. A present file with the wrong owner, mode or type was
    tampered with and is still refused.
    """
    with _config_lock:
        if RUNNER_GITCONFIG is None:
            return write_runner_gitconfig()
        try:
            _private_config(RUNNER_GITCONFIG)
            return RUNNER_GITCONFIG
        except FileNotFoundError:
            log.warning("runner git configuration was deleted; writing a new one")
        try:
            return write_runner_gitconfig(_config_repos_dir)
        except OSError as exc:
            raise RunnerGitConfigError(
                "runner git configuration cannot be written"
            ) from exc


def _write_config(path: pathlib.Path, repos_dir: pathlib.Path | None) -> None:
    lines = []
    if repos_dir is not None:
        # Git's /* suffix includes clones and sibling worktrees below the
        # configured checkout root; trusting the root alone does not.
        root = str(repos_dir.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        root = root.replace("\n", "\\n").replace("\t", "\\t")
        lines.extend(("[safe]", f'\tdirectory = "{root}"', f'\tdirectory = "{root}/*"'))
    if shutil.which("git-lfs"):
        lines.extend(
            (
                '[filter "lfs"]',
                "\tclean = git-lfs clean -- %f",
                "\tsmudge = git-lfs smudge -- %f",
                "\tprocess = git-lfs filter-process",
                "\trequired = true",
            )
        )
    text = "\n".join(lines) + ("\n" if lines else "")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)


def runner_git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Harden a runner-account git environment without losing job helpers."""
    source = dict(os.environ if base is None else base)
    try:
        count = int(source.get("GIT_CONFIG_COUNT", "0"))
    except (TypeError, ValueError):
        count = 0
    # Only job environments created by credentials.env may carry trusted
    # command-scope entries (the broker helper). Ambient GIT_CONFIG_* is
    # attacker-controlled inheritance and scrubbed rather than replayed.
    existing = (
        [
            (source.get(f"GIT_CONFIG_KEY_{n}"), source.get(f"GIT_CONFIG_VALUE_{n}"))
            for n in range(max(0, count))
        ]
        if source.get("AUTOP_TOKEN_SOCKET")
        else []
    )
    env = scrub(source)
    if source.get("AUTOP_TOKEN_SOCKET"):
        for key, value in source.items():
            if key.startswith(GIT_IDENTITY_PREFIXES):
                env[key] = value
    for key in RUNNER_CREDENTIAL_KEYS:
        env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # Replace inherited policy too. Git enforces this after URL rewriting and
    # for explicit command destinations, before launching a transport helper.
    solo = RUNNER_PROFILE == "solo"
    env["GIT_ALLOW_PROTOCOL"] = "file" if solo else "https:ssh"
    env["GIT_CONFIG_GLOBAL"] = str(_current_gitconfig())
    config = [(k, v) for k, v in existing if k is not None and v is not None]
    config.extend(
        (key, "always" if solo and key == "protocol.file.allow" else value)
        for key, value in HARDENING
    )
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for n, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    return env


def _unsafe(key: str, value: str) -> bool:
    key = key.lower()
    if key == "autop.repo" and RUNNER_PROFILE == "solo":
        return False
    if key in _LFS:
        return value != _LFS[key]
    if key in _LOCAL_KEYS:
        return False
    section, separator, rest = key.partition(".")
    subsection, dot, variable = rest.rpartition(".")
    if (
        separator
        and dot
        and subsection
        and variable in _LOCAL_SUBSECTION_KEYS.get(section, ())
    ):
        # Even helpers named after an allowed protocol are unnecessary.
        # Ordinary URLs (including IPv6 SSH) and scp-style SSH are fine;
        # Git's transport allowlist enforces the configured profile.
        return variable in {"url", "pushurl"} and bool(re.match(r"^[^/:]+::", value))
    return True


def local_git_directory(value: object) -> pathlib.Path | None:
    """Verify the exact Git directory before Git can try a suffixed path."""
    if not isinstance(value, str) or not pathlib.Path(value).is_absolute():
        return None
    try:
        path = pathlib.Path(value).resolve(strict=True)
        _validate_git_dir(path, path)
    except (OSError, ValueError):
        return None
    return path


def same_local_origin(origin: str, expected: object) -> bool:
    named = local_git_directory(expected)
    return named is not None and named == local_git_directory(origin)


def _read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8", newline="")


def _optional_config(path: pathlib.Path) -> list[tuple[str, str]]:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISREG(mode):
        raise OSError(f"git config is not a regular file: {path}")
    env = runner_git_env()
    # Explicit-file mode with includes disabled only reads this file. Run
    # outside the checkout so discovery cannot load its configuration first.
    result = subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(path.absolute()),
            "--no-includes",
            "--null",
            "--list",
        ],
        cwd=pathlib.Path(env["GIT_CONFIG_GLOBAL"]).parent,
        env=env,
        capture_output=True,
        check=True,
        timeout=10,
    )
    # Git frames each record as key LF value NUL (or key NUL for a boolean
    # without a value). Binary capture preserves embedded CR/LF in values.
    output = result.stdout
    if output and not output.endswith(b"\0"):
        raise ValueError("unterminated git config listing")
    entries = []
    for record in output.split(b"\0")[:-1]:
        key, separator, value = record.partition(b"\n")
        if not key:
            raise ValueError("empty git config key")
        entries.append(
            (key.decode("utf-8"), value.decode("utf-8") if separator else "true")
        )
    return entries


def _git_dirs(path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    marker = path / ".git"
    mode = marker.stat().st_mode
    if stat.S_ISDIR(mode):
        git_dir = marker
    elif stat.S_ISREG(mode):
        # Git removes trailing CR/LF only; spaces and tabs belong to the path.
        line = _read_text(marker).rstrip("\r\n")
        if not line.startswith("gitdir: "):
            raise ValueError("invalid gitdir file")
        target = line[len("gitdir: ") :]
        if not target or "\n" in target or "\0" in target:
            raise ValueError("invalid gitdir path")
        git_dir = pathlib.Path(target)
        if not git_dir.is_absolute():
            git_dir = marker.parent / git_dir
    else:
        raise OSError(".git is not a file or directory")
    if not stat.S_ISDIR(git_dir.stat().st_mode):
        raise OSError("gitdir is not a directory")

    common_dir = git_dir
    try:
        common_mode = (git_dir / "commondir").stat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(common_mode):
            raise OSError("commondir is not a regular file")
        target = _read_text(git_dir / "commondir").rstrip("\r\n")
        if not target or "\n" in target or "\0" in target:
            raise ValueError("invalid commondir path")
        common_dir = pathlib.Path(target)
        if not common_dir.is_absolute():
            common_dir = git_dir / common_dir
        if not stat.S_ISDIR(common_dir.stat().st_mode):
            raise OSError("common git directory is not a directory")
    return common_dir, git_dir


def _validate_git_dir(common_dir: pathlib.Path, git_dir: pathlib.Path) -> None:
    """Require Git's discovery signatures so it cannot skip inspected metadata."""
    for name in ("objects", "refs"):
        directory = common_dir / name
        if not directory.is_dir() or not os.access(directory, os.X_OK):
            raise ValueError("invalid git directory")
    head = git_dir / "HEAD"
    if head.is_symlink():
        valid = os.readlink(head).startswith("refs/")
    else:
        if not stat.S_ISREG(head.stat().st_mode):
            raise ValueError("HEAD is not a regular file")
        # Git's validate_headref reads at most 255 bytes and accepts either
        # a refs/ symref or a hexadecimal object id (including unborn HEAD).
        with head.open("rb") as stream:
            value = stream.read(255)
        valid = re.match(rb"(?:ref:[ \t\r\n]*refs/|[0-9a-fA-F]{40})", value)
    if not valid:
        raise ValueError("invalid HEAD")


def _inspect_repository(
    path: pathlib.Path, *, explicit_git_dir: bool = False
) -> tuple[pathlib.Path, pathlib.Path]:
    """Return the exact metadata inspected, never rediscover it after checking."""
    try:
        # Inspect checkout metadata or the exact Git directory registered
        # with the Solo forge. Neither case uses Git's discovery fallback.
        common_dir, git_dir = (path, path) if explicit_git_dir else _git_dirs(path)
        common_dir = common_dir.resolve(strict=True)
        git_dir = git_dir.resolve(strict=True)
        for config_path in (common_dir / "config", git_dir / "config.worktree"):
            for key, value in _optional_config(config_path):
                if _unsafe(key, value):
                    raise UnsafeRepositoryConfig(key)
        _validate_git_dir(common_dir, git_dir)
    except RunnerGitConfigError:
        raise UnsafeRepositoryConfig(RUNNER_CONFIG_FAILED) from None
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        raise UnsafeRepositoryConfig(INSPECTION_FAILED) from None
    return common_dir, git_dir


def unsafe_local_config(path: pathlib.Path) -> str | None:
    """List each config with hardened Git; return an unsafe key or failure marker."""
    try:
        _inspect_repository(pathlib.Path(path))
    except UnsafeRepositoryConfig as exc:
        return exc.key
    return None


def refusal(key: str) -> str:
    """The operator-facing reason for an `unsafe_local_config` result."""
    if key == RUNNER_CONFIG_FAILED:
        return (
            "runner git configuration is unusable; restart the runner "
            "(the repository was not inspected)"
        )
    return f"unsafe repository configuration: {key}"


class UnsafeRepositoryConfig(RuntimeError):
    def __init__(self, key: str):
        self.key = key
        super().__init__(refusal(key))


def refuse_unsafe_local_config(path: pathlib.Path) -> None:
    key = unsafe_local_config(path)
    if key is not None:
        raise UnsafeRepositoryConfig(key)


def runner_repository_env(
    path: pathlib.Path,
    base: Mapping[str, str] | None = None,
    *,
    status: bool = False,
) -> dict[str, str]:
    """Inspect and bind one runner command to that checkout's metadata.

    Explicit absolute locations prevent Git from falling back to an ancestor
    or bare repository, following a changed gitdir/commondir pointer, or using
    core.worktree to select a different working tree. Never pass this command
    environment to the agent or re-scrub it before starting Git.
    """
    try:
        work_tree = pathlib.Path(path).resolve(strict=True)
    except (OSError, ValueError):
        raise UnsafeRepositoryConfig(INSPECTION_FAILED) from None
    common_dir, git_dir = _inspect_repository(work_tree)
    env = runner_git_env(base)
    env.update(
        GIT_DIR=str(git_dir),
        GIT_COMMON_DIR=str(common_dir),
        GIT_WORK_TREE=str(work_tree),
    )
    if status:
        _refuse_populated_submodules(work_tree, env)
    return env


def _refuse_populated_submodules(path: pathlib.Path, env: dict[str, str]) -> None:
    """Status enters gitlinks even with recursion off; never hide their dirt.

    Read only the inspected parent's index, without filters or recursion.
    Refuse nonempty gitlink directories instead of trusting child metadata or
    ignoring their changes. Use the index, not the mutable .gitmodules file.
    """
    try:
        # An absent index contains no gitlinks (also covers unborn checkouts).
        if not (pathlib.Path(env["GIT_DIR"]) / "index").exists():
            return
        result = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=path,
            env=env,
            capture_output=True,
            check=True,
            timeout=10,
        )
        if result.stdout and not result.stdout.endswith(b"\0"):
            raise ValueError("unterminated index listing")
        for record in result.stdout.split(b"\0")[:-1]:
            metadata, separator, name = record.partition(b"\t")
            if not separator:
                raise ValueError("invalid index listing")
            if not metadata.startswith(b"160000 "):
                continue
            child = path / os.fsdecode(name)
            if child.is_symlink():
                raise UnsafeRepositoryConfig("populated submodule")
            if child.is_dir():
                with os.scandir(child) as entries:
                    if next(entries, None) is not None:
                        raise UnsafeRepositoryConfig("populated submodule")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise UnsafeRepositoryConfig(INSPECTION_FAILED) from None


def runner_forge_env(
    path: pathlib.Path, base: Mapping[str, str] | None
) -> dict[str, str]:
    """Inspect and bind read-only commands on the plane's explicit Git directory."""
    common_dir, git_dir = _inspect_repository(path, explicit_git_dir=True)
    env = runner_git_env(base)
    env.update(
        GIT_DIR=str(git_dir), GIT_COMMON_DIR=str(common_dir), GIT_NO_LAZY_FETCH="1"
    )
    return env


def identity(job: Mapping[str, Any]) -> tuple[str, str] | None:
    """The claim reply's `git_identity` as (name, email) when both are
    non-empty strings, else None (spec 027)."""
    ident = job.get("git_identity")
    if not isinstance(ident, dict):
        return None
    name, email = ident.get("name"), ident.get("email")
    if isinstance(name, str) and name and isinstance(email, str) and email:
        return name, email
    return None


def shared_repository_config(separate: bool) -> list[tuple[str, str]]:
    """Git's group-write policy for repositories shared with the agent account."""
    return [("core.sharedRepository", "group")] if separate else []
