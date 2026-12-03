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

from collections.abc import Mapping
from typing import Any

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
