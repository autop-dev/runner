"""Read-only git inspection for the worktree reaper (spec 306, D94 item 4).

Everything here only *reads* the customer's clone; the decisions and the
two effects (preserve, remove) live in `reap.py`. Adapted from the core's
reaper helpers (dispatcher.py `_list_worktrees`, `_wt_clean`,
`_branch_has_commits_absent_from_origin`, `_safe_wt_path`) and spec 306's
terminal proof (`_tip_recoverable_from_pr`): a squash-merged PR's commits
are on no origin branch once GitHub deletes the head branch, but the PR's
recorded head (`refs/pull/<n>/head`) still holds them.

Every call runs with `GIT_OPTIONAL_LOCKS=0` (set by the executor): `git
status` would otherwise refresh the index and stamp it with the current
time, and the reaper's own pass would then keep every worktree looking
freshly used, so none would ever reach the idle threshold.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import re

from autop_runner.executor import gitops
from autop_runner.executor.implement_reuse import RECOVERABLE_IGNORED_DIRS
from autop_runner.forge.host import pull_head_ref

_SHA = re.compile(r"[0-9a-f]{40,64}")


@dataclasses.dataclass(frozen=True)
class Worktree:
    """One `git worktree list --porcelain` record."""

    path: pathlib.Path
    head: str
    branch: str  # "" when detached
    locked: bool = False
    prunable: bool = False


def list_worktrees(repo_dir: pathlib.Path, env: dict) -> list[Worktree] | None:
    """Every registered worktree of the clone, the main checkout included;
    None when git cannot list them (the whole pass is then skipped)."""
    p = gitops.sh(
        ["git", "worktree", "list", "--porcelain"], cwd=str(repo_dir), env=env
    )
    if p.returncode:
        return None
    out: list[Worktree] = []
    for block in p.stdout.strip().split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        if "worktree" not in fields:
            continue
        branch = fields.get("branch", "")
        out.append(
            Worktree(
                path=pathlib.Path(fields["worktree"]),
                head=fields.get("HEAD", "").lower(),
                branch=branch.removeprefix("refs/heads/") if branch else "",
                locked="locked" in fields,
                prunable="prunable" in fields,
            )
        )
    return out


def is_sibling(repo_dir: pathlib.Path, path: pathlib.Path) -> bool:
    """Only `<repo>--<slug>` next to the clone is a runner worktree
    (`gitops.worktree_path`); the main checkout and any worktree a person
    made elsewhere are never the reaper's. Compared through `realpath`
    (macOS `/var` → `/private/var`), which also works for a vanished path."""
    parent = os.path.realpath(repo_dir.parent)
    return (
        os.path.realpath(path.parent) == parent
        and path.name.startswith(f"{repo_dir.name}--")
        and os.path.realpath(path) != os.path.realpath(repo_dir)
    )


@dataclasses.dataclass(frozen=True)
class TreeState:
    """What removing the tree would destroy. `dirty` paths are tracked
    changes and ordinary untracked files — a commit can preserve them.
    `material` paths are *ignored* files outside the known scratch and
    regenerable build directories (a `.env`, a local database): `git add`
    skips them, so no push can preserve them and the tree is never removed
    automatically."""

    dirty: tuple[str, ...]
    material: tuple[str, ...]
    # Runner scratch git does *not* ignore here (`?? .venv/` in a repo with
    # no .gitignore for it): harmless to delete, but `git add -A` would
    # commit it into a preservation branch, so it blocks preserving.
    scratch: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.dirty and not self.material


def tree_state(wt: pathlib.Path, env: dict) -> TreeState | None:
    entries = gitops.wt_status_entries(str(wt), env=env)
    if entries is None:
        return None
    dirty: list[str] = []
    material: list[str] = []
    scratch: list[str] = []
    for entry in entries:
        status, path = entry[:3], entry[3:]
        if status in {"?? ", "!! "} and gitops.runner_generated_untracked(path):
            if status == "?? ":
                scratch.append(path)
            continue
        if status == "!! ":
            name = pathlib.PurePosixPath(path.rstrip("/")).name
            if path.endswith("/") and name in RECOVERABLE_IGNORED_DIRS:
                continue
            material.append(path)
            continue
        dirty.append(path)
    return TreeState(tuple(dirty), tuple(material), tuple(scratch))


def last_activity(wt: pathlib.Path, tree: TreeState, env: dict) -> float | None:
    """Newest sign of use, as a POSIX time: the HEAD commit's committer
    date, the worktree's own git metadata (`HEAD`, its reflog — written by
    every checkout, commit, merge, pull and reset — and the index), and the
    modification time of every changed path. None when HEAD is unreadable.
    A person editing a file yesterday keeps the tree in use even without a
    commit."""
    log = gitops.sh(["git", "log", "-1", "--format=%ct"], cwd=str(wt), env=env)
    try:
        times = [float(log.stdout.strip())]
    except ValueError:
        return None
    gitdir = gitops.sh(["git", "rev-parse", "--git-dir"], cwd=str(wt), env=env)
    if gitdir.returncode == 0 and gitdir.stdout.strip():
        meta = pathlib.Path(gitdir.stdout.strip())
        if not meta.is_absolute():
            meta = wt / meta
        for name in ("HEAD", "logs/HEAD", "index"):
            with contextlib.suppress(OSError):
                times.append((meta / name).stat().st_mtime)
    for path in tree.dirty:
        with contextlib.suppress(OSError):
            times.append((wt / path.rstrip("/")).lstat().st_mtime)
    return max(times)


def unpublished_count(repo_dir: pathlib.Path, tip: str, env: dict) -> int | None:
    """Commits reachable from `tip` and from no origin branch (after the
    executor's `fetch --prune`, so a deleted remote branch no longer counts
    as a home for its commits); None when git cannot tell."""
    p = gitops.sh(
        ["git", "rev-list", "--count", tip, "--not", "--remotes=origin"],
        cwd=str(repo_dir),
        env=env,
    )
    try:
        return int(p.stdout.strip()) if p.returncode == 0 else None
    except ValueError:
        return None


def contained_in_pr(
    repo_dir: pathlib.Path, tip: str, pr: dict, env: dict
) -> bool | None:
    """Whether GitHub's record of the PR holds `tip`: equal to the head the
    plane read, or an ancestor of `refs/pull/<n>/head` (fetched: the object
    may never have been local). None when the fetch or the check fails —
    the caller keeps the tree (spec 306 FR-003, fail closed)."""
    head = str(pr.get("head_sha") or "").lower()
    if head and head == tip:
        return True
    try:
        number = int(pr.get("number") or 0)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    fetched = gitops.sh(
        ["git", "fetch", "--no-tags", "origin", pull_head_ref(number)],
        cwd=str(repo_dir),
        env=env,
    )
    if fetched.returncode:
        return None
    ancestor = gitops.sh(
        ["git", "merge-base", "--is-ancestor", tip, "FETCH_HEAD"],
        cwd=str(repo_dir),
        env=env,
    )
    if ancestor.returncode in (0, 1):
        return ancestor.returncode == 0
    return None


def current_head(wt: pathlib.Path, env: dict) -> str:
    head = gitops.head_sha(wt, env=env).strip().lower()
    return head if _SHA.fullmatch(head) else ""


def valid_sha(value: str) -> bool:
    return bool(_SHA.fullmatch(value or ""))
