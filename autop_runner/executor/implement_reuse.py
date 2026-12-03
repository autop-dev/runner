"""An inherited `feat/issue-N` branch: classify it before any agent starts.

Ported from dispatcher.py @48839d0 (the core's group F): `ImplementBranchRecovery`
and `_classify_implement_orphan_branch` (4242), `_branch_ahead_count` (4160),
`_reset_empty_implement_branch`, `_orphan_continuation_note`,
`_prepare_reused_implement_worktree` (2537) with `_closed_pr_matches_branch_head`,
`_branch_behind_base`, `_attempt_preserve_branch`, `_wt_recoverable`,
`_origin_branch_missing`, and `_recreate_reserved_implement_worktree` (2275).

Split (D39). Ownership is the plane's record: every implement outcome reports
the branch head the runner created (`branch_owner = "runner"`), and the next
implement packet carries those heads (`owned_branch_heads`) — the core's
`jobs.receiver_owns_implement_branch`. The human-task filing, the dependency
comment, the card moves and the recovery/unavailable skip counters that end a
refusal are plane actions (phase 4); here every refusal is a typed outcome.

**Divergence (D39, open question):** the core replaced a stale attempt by
preserving it to `attempt-preserve/<branch>-<sha>` and then deleting the remote
branch with `--force-with-lease`. Deleting a branch on the customer's GitHub is
a destructive, irreversible operation, so the runner preserves and then
refuses (`decline`) whenever the stale branch still exists on origin; it
recreates only when the remote branch is already gone, where recreation is
local to the runner's own worktree and the preserved ref keeps every commit.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import re
import time
from collections.abc import Iterable

from autop_runner.credentials import broker as credential_broker
from autop_runner.executor import gitops, publication
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.implement_recovery import branch_pr_heads

log = logging.getLogger("autop.runner.implement_reuse")

IMPLEMENT_BRANCH = re.compile(r"feat/issue-[1-9][0-9]*$")
RECOVERABLE_IGNORED_DIRS = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        "out",
        "target",
        "coverage",
        "htmlcov",
        "test-results",
        "playwright-report",
        ".venv",
        "venv",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        ".parcel-cache",
        ".angular",
        ".gradle",
        ".tox",
        ".terraform",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_SHA = re.compile(r"[0-9a-fA-F]{40,64}")


@dataclasses.dataclass(frozen=True)
class ImplementBranchRecovery:
    """A runner-authored classification: the values reach job state and
    prompts, so GitHub text never becomes a category or an instruction."""

    # empty | resumable | open_pr | closed_pr | foreign | diverged | busy | unknown
    kind: str
    pr: int | None = None


@dataclasses.dataclass
class ReuseDecline:
    """Why a reused worktree could not be prepared. `transient` marks causes
    that clear on their own (a busy tree, a failed lookup) — the plane counts
    them on their own looser bound."""

    transient: bool = False
    reason: str = ""


def _decline(
    decline: ReuseDecline | None, operation: str, error: str = "", *, transient=False
) -> None:
    if decline is None:
        return
    decline.transient = transient
    detail = publication.redact_diagnostic(error).strip() if error else ""
    decline.reason = f"{operation}: {detail}" if detail else operation


def orphan_continuation_note(branch: str) -> str:
    return (
        f"\n\nContinue receiver-owned orphan work on `{branch}`; do not restart "
        "from a fresh branch. Inspect the current branch and worktree, preserve "
        "any useful changes, complete the remaining work, and run the required gates."
    )


# `branch_ahead_count`'s proven local/remote split. Unlike None (a failed
# query, worth retrying), it is a fact that no retry changes: the checkout
# holds commits origin lacks, or lacks origin's. Reported as `unknown`, it was
# a retryable failure that a fresh job repeated every sweep, forever.
DIVERGED = -1


def branch_ahead_count(
    repo_dir: pathlib.Path, branch: str, base: str, wt: pathlib.Path, *, env=None
) -> int | None:
    """Commits beyond a refreshed base, `DIVERGED`, or None (fail closed). The
    remote branch is preferred; a local-only branch counts once ownership is
    proven."""
    remote_sha = gitops.origin_branch_sha(repo_dir, branch, env=env)
    if remote_sha is None:
        return None
    refspecs = [f"+refs/heads/{base}:refs/remotes/origin/{base}"]
    ref = "HEAD"
    if remote_sha:
        refspecs.append(f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        ref = f"origin/{branch}"
    fetched = gitops.sh(
        ["git", "fetch", "origin", *refspecs], cwd=str(repo_dir), env=env
    )
    if fetched.returncode:
        return None
    if remote_sha:
        local_head = gitops.head_sha(wt, env=env).lower()
        remote_head = gitops.sh(
            ["git", "rev-parse", "--verify", f"origin/{branch}^{{commit}}"],
            cwd=str(repo_dir),
            env=env,
        )
        if remote_head.returncode or not _SHA.fullmatch(local_head):
            return None
        if local_head != remote_head.stdout.strip().lower():
            # An ambiguous local/remote split: never ask an agent to reconcile
            # it or publish over commits it never saw.
            return DIVERGED
    ahead = gitops.sh(
        ["git", "rev-list", "--count", f"origin/{base}..{ref}"], cwd=str(wt), env=env
    )
    if ahead.returncode:
        return None
    try:
        count = int(ahead.stdout.strip() or "0")
    except ValueError:
        return None
    return count if count >= 0 else None


def classify_orphan_branch(
    repo_dir: pathlib.Path,
    repo: str,
    branch: str,
    wt: pathlib.Path,
    owned_heads: Iterable[str],
    *,
    env=None,
) -> ImplementBranchRecovery:
    """Classify a reused issue branch without adopting unproven work; every
    failed query is `unknown`, never a guess from the branch name."""
    if not IMPLEMENT_BRANCH.fullmatch(branch):
        return ImplementBranchRecovery("foreign")
    owned = {h.strip().lower() for h in owned_heads if h}
    with gitops.repo_lock(repo_dir):
        if gitops.is_busy(wt):
            return ImplementBranchRecovery("busy")
        base = gitops.worktree_base(wt, repo_dir, env=env)
        ahead = branch_ahead_count(repo_dir, branch, base, wt, env=env)
        if ahead is None:
            return ImplementBranchRecovery("unknown")
        owner = gitops.head_sha(wt, env=env).strip().lower() in owned
        existing = publication.pr_for_branch(repo, branch, env=env)
        if isinstance(existing, publication.PRLookupFailure):
            return ImplementBranchRecovery("unknown")
        if isinstance(existing, int):
            return ImplementBranchRecovery("open_pr", existing)
        closed = branch_pr_heads(repo, branch, "closed", env=env)
        if closed is None:
            return ImplementBranchRecovery("unknown")
        if closed:
            return ImplementBranchRecovery("closed_pr")
        if ahead == DIVERGED:
            return ImplementBranchRecovery("diverged")
        if ahead == 0 and gitops.wt_clean(str(wt), env=env):
            return ImplementBranchRecovery("empty")
        return ImplementBranchRecovery("resumable" if owner else "foreign")


def reset_empty_branch(
    repo_dir: pathlib.Path, branch: str, wt: pathlib.Path, *, env=None
) -> bool:
    """Reset a proven-empty issue branch to its current base: local checkout
    only — never a remote delete, a force-push, or a dirty tree."""
    with gitops.repo_lock(repo_dir):
        if gitops.is_busy(wt) or not gitops.wt_clean(str(wt), env=env):
            return False
        base = gitops.worktree_base(wt, repo_dir, env=env)
        fetched = gitops.sh(
            [
                "git",
                "fetch",
                "origin",
                f"+refs/heads/{base}:refs/remotes/origin/{base}",
            ],
            cwd=str(repo_dir),
            env=env,
        )
        if fetched.returncode:
            return False
        ahead = gitops.sh(
            ["git", "rev-list", "--count", f"origin/{base}..HEAD"], cwd=str(wt), env=env
        )
        if ahead.returncode or ahead.stdout.strip() not in {"", "0"}:
            return False
        reset = gitops.sh(
            ["git", "reset", "--hard", f"origin/{base}"], cwd=str(wt), env=env
        )
        return reset.returncode == 0


def set_aside_residue(
    repo_dir: pathlib.Path, branch: str, wt: pathlib.Path, *, env=None
) -> pathlib.Path | None:
    """Move a local-only leftover out of the issue branch's way so a fresh
    run can start; returns where it went, or None when it must stay (D105).

    An attempt interrupted before its first push (the lease expired while the
    machine slept) leaves edits no `owned_branch_heads` entry can vouch for,
    and the core handed every such tree to a human. Nothing here deletes or
    rewrites that work: the worktree is moved, uncommitted edits and all, to
    `<repo>--<slug>--stalled-<UTC>` (still a `<repo>--` sibling, so the
    reaper preserves and removes it once stalled, D94) and its local branch
    is renamed to `stalled/<slug>-<UTC>`, freeing the name.

    Only when origin *proves* the branch absent: a branch that exists there
    (or cannot be read) may hold work this runner cannot see, and a fresh run
    would then publish over or beside it. A busy tree is never moved.
    """
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    aside = wt.with_name(f"{wt.name}--stalled-{stamp}")
    aside_branch = f"stalled/{branch.replace('/', '-')}-{stamp}"
    with gitops.repo_lock(repo_dir):
        if gitops.is_busy(wt) or aside.exists():
            return None
        if gitops.origin_branch_sha(repo_dir, branch, env=env) != "":
            return None
        moved = gitops.sh(
            ["git", "worktree", "move", str(wt), str(aside)],
            cwd=str(repo_dir),
            env=env,
        )
        if moved.returncode:
            log.warning(
                "implement: could not set aside %s: %s",
                wt.name,
                (moved.stderr or "").strip()[:200],
            )
            return None
        renamed = gitops.sh(
            ["git", "branch", "-m", branch, aside_branch], cwd=str(repo_dir), env=env
        )
        if renamed.returncode:
            # Half a set-aside would leave the branch checked out under a
            # name the next run cannot find; put the tree back where it was.
            gitops.sh(
                ["git", "worktree", "move", str(aside), str(wt)],
                cwd=str(repo_dir),
                env=env,
            )
            log.warning(
                "implement: could not rename %s aside: %s",
                branch,
                (renamed.stderr or "").strip()[:200],
            )
            return None
    log.info("implement: set aside leftover %s as %s", wt.name, aside.name)
    return aside


# ── stale attempts ───────────────────────────────────────────────────────────


def wt_recoverable(wt_path: str, env=None) -> tuple[bool, list[str]]:
    """Only runner scratch and ignored directories whose *name* says they are
    regenerable build output may be discarded; anything else is material."""
    entries = gitops.wt_status_entries(wt_path, env=env)
    if entries is None:
        return False, []
    ignored_dirs: list[str] = []
    for entry in entries:
        status, path = entry[:3], entry[3:]
        if status in {"?? ", "!! "} and gitops.runner_generated_untracked(path):
            continue
        if status == "!! ":
            if not path.endswith("/"):
                return False, []
            if (
                pathlib.PurePosixPath(path.rstrip("/")).name
                not in RECOVERABLE_IGNORED_DIRS
            ):
                return False, []
            if path not in ignored_dirs:
                ignored_dirs.append(path)
            continue
        return False, []
    return True, ignored_dirs


def origin_branch_missing(repo_dir: pathlib.Path, branch: str, env=None) -> bool | None:
    sha = gitops.origin_branch_sha(repo_dir, branch, env=env)
    return None if sha is None else sha == ""


def branch_behind_base(
    repo_dir: pathlib.Path, branch: str, base: str, env=None
) -> bool | None:
    fetched = gitops.sh(["git", "fetch", "origin", base], cwd=str(repo_dir), env=env)
    if fetched.returncode:
        return None
    ancestor = gitops.sh(
        ["git", "merge-base", "--is-ancestor", f"origin/{base}", branch],
        cwd=str(repo_dir),
        env=env,
    )
    if ancestor.returncode == 0:
        return False
    if ancestor.returncode == 1:
        return True
    return None


def attempt_preserve_branch(
    repo_dir: pathlib.Path, branch: str, env=None
) -> str | None:
    head = gitops.sh(
        ["git", "rev-parse", "--verify", branch], cwd=str(repo_dir), env=env
    )
    sha = head.stdout.strip() if head.returncode == 0 else ""
    return gitops.preserve_ref_name(branch, sha)


def closed_pr_matches_branch_head(
    repo_dir: pathlib.Path,
    branch: str,
    wt: pathlib.Path,
    closed_heads: set[str],
    *,
    env=None,
    decline: ReuseDecline | None = None,
) -> tuple[bool | None, str]:
    remote_sha = gitops.origin_branch_sha(repo_dir, branch, env=env)
    if remote_sha is None:
        _decline(
            decline, "git ls-remote origin", "remote state unavailable", transient=True
        )
        return None, ""
    branch_sha = remote_sha
    if not branch_sha:
        checked = gitops.sh(["git", "branch", "--show-current"], cwd=str(wt), env=env)
        if checked.returncode or checked.stdout.strip() != branch:
            _decline(decline, "git branch --show-current", checked.stderr)
            return None, remote_sha
        branch_sha = gitops.head_sha(wt, env=env).lower()
        if not _SHA.fullmatch(branch_sha):
            _decline(decline, "git rev-parse HEAD", "invalid local head")
            return None, remote_sha
    return branch_sha in closed_heads, remote_sha


def recreate_stale_worktree(
    repo_dir: pathlib.Path,
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    expected_remote_sha: str | None = None,
    env=None,
    decline: ReuseDecline | None = None,
) -> gitops.WorktreePath | None:
    """Preserve a known-stale attempt, then replace it — only where no remote
    branch has to be deleted (see the module docstring)."""
    if wt == repo_dir or not wt.exists():
        _decline(decline, "git worktree replacement", "worktree missing")
        return None
    if gitops.is_busy(wt):
        _decline(
            decline,
            "worktree replacement reservation",
            "worktree is busy",
            transient=True,
        )
        return None
    recoverable, _ignored = wt_recoverable(str(wt), env=env)
    if not recoverable:
        _decline(decline, "git status --porcelain", "worktree has local changes")
        return None
    missing = origin_branch_missing(repo_dir, branch, env=env)
    if missing is None:
        _decline(decline, "git ls-remote origin", "remote state unavailable")
        return None
    if expected_remote_sha == "" and not missing:
        _decline(
            decline,
            "git ls-remote origin",
            "remote branch changed after classification",
        )
        return None
    preserved = attempt_preserve_branch(repo_dir, branch, env=env)
    if not preserved:
        _decline(decline, "git rev-parse branch for preservation")
        return None
    with credential_broker.scoped_push_env(env, f"refs/heads/{preserved}") as push_env:
        copied = gitops.sh(
            ["git", "push", "origin", f"refs/heads/{branch}:refs/heads/{preserved}"],
            cwd=str(repo_dir),
            env=push_env,
        )
    if copied.returncode:
        _decline(decline, f"git push origin {branch}:{preserved}", copied.stderr)
        return None
    missing_after = origin_branch_missing(repo_dir, branch, env=env)
    if missing_after is not True:
        # The remote stale branch would have to be deleted: destructive on the
        # customer's GitHub, so it is a human decision (D39). Its commits are
        # now also on the preserved ref.
        _decline(
            decline,
            "stale attempt replacement",
            f"preserved as {preserved}; deleting the remote branch {branch} "
            "needs a human",
        )
        return None
    removed = gitops.sh(
        ["git", "worktree", "remove", "--force", str(wt)], cwd=str(repo_dir), env=env
    )
    if removed.returncode:
        _decline(decline, "git worktree remove --force", removed.stderr)
        return None
    gitops.sh(["git", "worktree", "prune"], cwd=str(repo_dir), env=env)
    deleted = gitops.sh(["git", "branch", "-D", branch], cwd=str(repo_dir), env=env)
    if deleted.returncode:
        _decline(decline, f"git branch -D {branch}", deleted.stderr)
        return None
    log.info("preserved stale %s@%s as %s; recreating it", repo, branch, preserved)
    return gitops.prepare_worktree(
        repo_dir,
        branch,
        create=True,
        base=gitops.worktree_base(wt, repo_dir, env=env),
        env=env,
    )


def prepare_reused_worktree(
    repo_dir: pathlib.Path,
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    env=None,
    decline: ReuseDecline | None = None,
) -> gitops.WorktreePath | None:
    """Freshen, or safely replace, a worktree inherited by implement. Stale =
    a closed PR whose head is still the branch head, or (with no open PR) a
    branch proven behind the refreshed base."""
    with gitops.repo_lock(repo_dir):
        if gitops.is_busy(wt):
            _decline(
                decline, "worktree reservation", "worktree is busy", transient=True
            )
            return None
        open_heads = branch_pr_heads(repo, branch, "open", env=env)
        if open_heads is None:
            _decline(
                decline,
                "gh pr list --state open",
                "PR state unavailable",
                transient=True,
            )
            return None
        stale, expected_remote_sha = False, None
        if not open_heads:
            closed_heads = branch_pr_heads(repo, branch, "closed", env=env)
            if closed_heads is None:
                _decline(
                    decline,
                    "gh pr list --state closed",
                    "PR state unavailable",
                    transient=True,
                )
                return None
            if closed_heads:
                matches, remote_sha = closed_pr_matches_branch_head(
                    repo_dir, branch, wt, closed_heads, env=env, decline=decline
                )
                if matches is None:
                    return None
                stale = matches
                if stale:
                    expected_remote_sha = remote_sha
        if not stale and not open_heads:
            base = gitops.worktree_base(wt, repo_dir, env=env)
            if branch_behind_base(repo_dir, branch, base, env=env):
                stale = True
        if stale:
            replaced = recreate_stale_worktree(
                repo_dir,
                repo,
                branch,
                wt,
                expected_remote_sha=expected_remote_sha,
                env=env,
                decline=decline,
            )
            if replaced is None:
                return None
            wt = replaced
    return rw.freshen_for_job(wt, repo_dir, env=env)
