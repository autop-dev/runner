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

import os
import pathlib
import shutil
import subprocess
from collections.abc import Mapping
from typing import Any

RUNNER_CREDENTIAL_KEYS = frozenset({"AUTOP_RUNNER_TOKEN", "AUTOP_ENROLL_TOKEN"})
RUNNER_GITCONFIG = pathlib.Path("~/.autop/runner.gitconfig").expanduser()
HARDENING = (("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"))
_LFS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.required": "true",
}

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


def write_runner_gitconfig(
    state_dir: pathlib.Path, repos_dir: pathlib.Path | None = None
) -> pathlib.Path:
    """Write the runner-owned global config outside agent-writable checkouts."""
    path = pathlib.Path(state_dir) / "runner.gitconfig"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lines = []
    if repos_dir is not None:
        lines.extend(("[safe]", f"\tdirectory = {repos_dir}"))
    if shutil.which("git-lfs"):
        lines.extend(
            (
                "[filter \"lfs\"]",
                "\tclean = git-lfs clean -- %f",
                "\tsmudge = git-lfs smudge -- %f",
                "\tprocess = git-lfs filter-process",
                "\trequired = true",
            )
        )
    text = "\n".join(lines) + ("\n" if lines else "")
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    global RUNNER_GITCONFIG
    RUNNER_GITCONFIG = path
    return path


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
    env["GIT_CONFIG_GLOBAL"] = str(RUNNER_GITCONFIG)
    config = [(k, v) for k, v in existing if k is not None and v is not None]
    config.extend(HARDENING)
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for n, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    return env


def _unsafe(key: str, value: str) -> bool:
    key = key.lower()
    if key.startswith("filter.lfs."):
        return key not in _LFS or value != _LFS[key]
    if key.startswith("alias."):
        return value.lstrip().startswith("!")
    exact = {
        "core.fsmonitor",
        "core.hookspath",
        "core.sshcommand",
        "core.gitproxy",
        "core.askpass",
        "core.editor",
        "core.pager",
        "sequence.editor",
        "diff.external",
        "gpg.program",
        "uploadpack.packobjectshook",
    }
    if key in exact:
        return True
    parts = key.split(".")
    return (
        key.startswith(("credential.", "include.", "includeif.", "filter."))
        or (len(parts) >= 3 and parts[0] == "diff" and parts[-1] in {"textconv", "command"})
        or (len(parts) >= 3 and parts[0] == "merge" and parts[-1] == "driver")
        or (len(parts) >= 3 and parts[0] == "gpg" and parts[-1] == "program")
    )


def unsafe_local_config(path: pathlib.Path) -> str | None:
    """Return the first program-executing local/worktree key, never its value."""
    if not (pathlib.Path(path) / ".git").exists():
        return None
    for scope in ("--local", "--worktree"):
        try:
            done = subprocess.run(
                ["git", "-C", str(path), "config", scope, "--null", "--list"],
                cwd=None,
                env=runner_git_env(),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode:
            continue
        for entry in done.stdout.split("\0"):
            if not entry:
                continue
            key, _, value = entry.partition("\n")
            if _unsafe(key, value):
                return key
    return None


class UnsafeRepositoryConfig(RuntimeError):
    def __init__(self, key: str):
        self.key = key
        super().__init__(f"unsafe repository configuration: {key}")


def refuse_unsafe_local_config(path: pathlib.Path) -> None:
    key = unsafe_local_config(path)
    if key is not None:
        raise UnsafeRepositoryConfig(key)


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
