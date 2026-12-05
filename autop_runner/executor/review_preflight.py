"""Review-worktree preflight: resolve and reset a PR checkout, typed.

Ported from dispatcher.py at core 829afa7 (end state of 0272b4b, #397 and
e36f1fc, #402): `ReviewWorktreePreflightFailure`, `_review_worktree_probe_detail`,
`_review_worktree` / `_reset_review_worktree` (moved here from
`review_worktree`), `_review_worktree_porcelain`,
`_foreign_review_worktree_failure`, `_prepare_review_worktree`,
`_repair_review_worktree` and `_with_review_worktree_recovery_detail`
(`_bounded_review_worktree_dirty_detail` is `diagnostics.bounded_dirty_detail`).

A review checkout is disposable only once its branch identity is known. A
failed Git read is therefore never reported as dirt: it is `worktree_missing`
(no checkout, or no Git metadata in it) or `worktree_probe_failed` (a present
checkout whose identity/status/fetch/reset probe failed). Both are
recoverable — one locked `git worktree repair`, then one more resolve/reset —
and a failure that survives stays an ordinary charged attempt. Only a
successful `git status --porcelain` that lists files is `worktree_dirty`, the
one code allowed to hand the PR to a human at once. `foreign` is a successful
clean read proving the checkout belongs to another branch; `base_checkout`
(Autop) proves the branch is the base clone's own and is never repaired.

Adaptations: the core's legacy `dirty`/`inspection` codes and the plain-Path
test seam are not carried (Autop never emitted them, and every handout here is
a real checkout). Every detail is redacted by `diagnostics.bounded_diagnostic`
before it can reach the plane or a PR comment.
"""

from __future__ import annotations

import dataclasses
import pathlib

from autop_runner import gitenv
from autop_runner.executor import gitops
from autop_runner.executor.diagnostics import (
    PORCELAIN_MARK,
    bounded_diagnostic,
    bounded_dirty_detail,
)
from autop_runner.executor.review_diff import subprocess_failure_detail

WORKTREE_MISSING = "worktree_missing"
WORKTREE_PROBE_FAILED = "worktree_probe_failed"
WORKTREE_DIRTY = "worktree_dirty"
FOREIGN = "foreign"
# Autop: the PR head is the branch the base clone itself has checked out (a
# release PR from the default branch). Git refuses a second checkout of it and
# the base clone is never handed to an agent, so no repair can help.
BASE_CHECKOUT = "base_checkout"
# One repair + re-resolve for these only: neither proves residue.
RECOVERABLE = frozenset({WORKTREE_MISSING, WORKTREE_PROBE_FAILED})

_PORCELAIN = [
    "git",
    "status",
    "--porcelain=v1",
    "--untracked-files=all",
    "--ignore-submodules=none",
]


@dataclasses.dataclass(frozen=True)
class PreflightFailure:
    """One runner-owned reason a review checkout cannot be handed to an agent."""

    kind: str
    detail: str


def failure_detail(value) -> str:
    """A typed failure's detail, or a bounded string for a plain reason."""
    if isinstance(value, PreflightFailure):
        return value.detail
    return bounded_diagnostic(value) or "review worktree preparation failed"


def probe_detail(args, result) -> str:
    """Bounded, redacted evidence for one failed Git probe (e36f1fc)."""
    command = bounded_diagnostic(" ".join(map(str, args)), limit=240)
    return f"command `{command}`; " + subprocess_failure_detail(
        result.returncode, result.stderr, result.stdout
    )


def _porcelain(wt: pathlib.Path, env: dict | None) -> tuple[str | None, str]:
    """Bounded porcelain; a failed read is None, never clean."""
    status = gitops.sh(_PORCELAIN, cwd=str(wt), env=env)
    if status.returncode:
        return None, probe_detail(_PORCELAIN, status)
    return bounded_diagnostic(status.stdout), ""


def _branch_probe_failure(wt: pathlib.Path, branch: str, result) -> PreflightFailure:
    return PreflightFailure(
        WORKTREE_PROBE_FAILED,
        f"review worktree branch inspection failed for `{branch}` at `{wt}`: "
        + probe_detail(["git", "branch", "--show-current"], result),
    )


def _foreign(
    wt: pathlib.Path, branch: str, actual: str, job_key: str, env: dict | None
) -> PreflightFailure:
    """A proven other-branch checkout, classified by its own residue (#397)."""
    detail = (
        f"review worktree branch mismatch for {job_key}: expected `{branch}`, "
        f"found `{actual or '(unreadable)'}` at `{wt}`"
    )
    porcelain, error = _porcelain(wt, env)
    if porcelain is None:
        return PreflightFailure(
            WORKTREE_PROBE_FAILED, f"{detail}; git status --porcelain failed: {error}"
        )
    if porcelain:
        return PreflightFailure(
            WORKTREE_DIRTY, f"{detail}; {PORCELAIN_MARK} {porcelain}"
        )
    return PreflightFailure(FOREIGN, f"{detail}; git status --porcelain was clean")


def review_worktree(
    repo_dir: pathlib.Path,
    branch: str,
    job_key: str,
    *,
    env: dict | None = None,
) -> tuple[pathlib.Path, PreflightFailure | None]:
    """Resolve a review checkout only after proving a reused path's branch.

    Keep the identity read and resolution under the same repo lock. Otherwise
    another flow could populate an absent derived path with a wrong-branch
    checkout before this flow reacquires the lock and mutates it.
    """
    with gitops.repo_lock(repo_dir):
        wt = gitops.worktree_path(repo_dir, branch)
        existing = gitops.checkout_of(repo_dir, branch, env=env)
        # Resolved: git lists real paths, and a symlinked clone path must not
        # make the base clone look like a reusable review checkout.
        if existing is not None and existing.resolve() == repo_dir.resolve():
            return wt, PreflightFailure(
                BASE_CHECKOUT,
                f"`{branch}` is the base clone's own checkout at `{repo_dir}`; "
                "a review never resets or edits the base clone, so a PR whose "
                "head is that branch cannot be addressed",
            )
        if existing is not None and existing.exists():
            wt = existing
        if wt.exists():
            checked_out = gitops.sh(
                ["git", "branch", "--show-current"], cwd=str(wt), env=env
            )
            if checked_out.returncode:
                return wt, _branch_probe_failure(wt, branch, checked_out)
            actual = checked_out.stdout.strip()
            if actual != branch:
                return wt, _foreign(wt, branch, actual, job_key, env)
        # The repo lock is reentrant, so resolution continues under it while
        # competing threads stay excluded from the absent derived path.
        return gitops.prepare_worktree(repo_dir, branch, create=False, env=env), None


def reset_review_worktree(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    branch: str,
    job_key: str,
    *,
    env: dict | None = None,
) -> PreflightFailure | None:
    """Restore a review checkout to its fetched PR branch before reuse.

    Establish the branch identity before the first destructive command, then
    fetch the explicit remote branch and reset only to that fetched ref. A
    failed clean is dirt only when a follow-up porcelain read proves residue.
    """
    if not (wt / ".git").exists():
        return PreflightFailure(
            WORKTREE_MISSING, f"review worktree is missing Git metadata at `{wt}`"
        )
    with gitops.repo_lock(repo_dir):
        checked_out = gitops.sh(
            ["git", "branch", "--show-current"], cwd=str(wt), env=env
        )
        if checked_out.returncode:
            return _branch_probe_failure(wt, branch, checked_out)
        actual = checked_out.stdout.strip()
        if actual != branch:
            return _foreign(wt, branch, actual, job_key, env)
        for args, what in (
            (["git", "fetch", "origin", branch], "could not fetch"),
            (
                ["git", "rev-parse", "--verify", f"origin/{branch}"],
                "fetched head missing for",
            ),
            (["git", "reset", "--hard", f"origin/{branch}"], "reset failed for"),
        ):
            result = gitops.sh(args, cwd=str(wt), env=env)
            if result.returncode:
                return PreflightFailure(
                    WORKTREE_PROBE_FAILED,
                    f"review worktree {what} `{branch}` at `{wt}`: "
                    + probe_detail(args, result),
                )
        cleaned = gitops.sh(["git", "clean", "-fd"], cwd=str(wt), env=env)
        if cleaned.returncode:
            clean = probe_detail(["git", "clean", "-fd"], cleaned)
            head = f"review worktree clean failed for `{branch}` at `{wt}`: {clean}"
            porcelain, error = _porcelain(wt, env)
            if porcelain is None:
                return PreflightFailure(
                    WORKTREE_PROBE_FAILED,
                    f"{head}; git status --porcelain failed: {error}",
                )
            if porcelain:
                return PreflightFailure(
                    WORKTREE_DIRTY, f"{head}; {PORCELAIN_MARK} {porcelain}"
                )
            return PreflightFailure(
                WORKTREE_PROBE_FAILED, f"{head}; git status --porcelain was clean"
            )
    return None


def prepare_review_worktree(
    repo_dir: pathlib.Path,
    branch: str,
    job_key: str,
    *,
    env: dict | None = None,
) -> tuple[pathlib.Path, PreflightFailure | None]:
    """Resolve and reset one review checkout; an exception is a typed failure.

    A busy worktree is local contention, not a failure: it propagates to the
    executor's `busy_is_abandon`, as the core re-raised `WorktreeBusyError`.
    """
    fallback = gitops.worktree_path(repo_dir, branch)
    try:
        wt, failure = review_worktree(repo_dir, branch, job_key, env=env)
    except gitops.WorktreeBusyError:
        raise
    except gitenv.UnsafeRepositoryConfig:
        raise
    except (OSError, RuntimeError) as exc:
        return fallback, PreflightFailure(
            WORKTREE_PROBE_FAILED if fallback.exists() else WORKTREE_MISSING,
            f"review worktree could not be resolved for `{branch}` at `{fallback}`: "
            + bounded_diagnostic(f"{type(exc).__name__}: {exc}"),
        )
    if failure is not None:
        return wt, failure
    try:
        return wt, reset_review_worktree(wt, repo_dir, branch, job_key, env=env)
    except gitops.WorktreeBusyError:
        raise
    except gitenv.UnsafeRepositoryConfig:
        raise
    except (OSError, RuntimeError) as exc:
        return wt, PreflightFailure(
            WORKTREE_PROBE_FAILED
            if wt.exists() and (wt / ".git").exists()
            else WORKTREE_MISSING,
            f"review worktree preparation raised for `{branch}` at `{wt}`: "
            + bounded_diagnostic(f"{type(exc).__name__}: {exc}"),
        )


def repair_review_worktree(
    repo_dir: pathlib.Path, *, env: dict | None = None
) -> str | None:
    """Refresh Git's worktree registry before the one re-resolution attempt;
    None on success, else a bounded reason for the evidence."""
    try:
        with gitops.repo_lock(repo_dir):
            repaired = gitops.sh(
                ["git", "worktree", "repair"], cwd=str(repo_dir), env=env
            )
    except OSError as exc:
        return "git worktree repair raised: " + bounded_diagnostic(
            f"{type(exc).__name__}: {exc}"
        )
    if repaired.returncode:
        return "git worktree repair failed: " + subprocess_failure_detail(
            repaired.returncode, repaired.stderr, repaired.stdout
        )
    return None


def with_recovery_detail(
    failure: PreflightFailure, repair_failure: str | None
) -> PreflightFailure:
    """Record that the one recovery attempt already ran; dirt keeps its proof."""
    recovery = repair_failure or "git worktree repair completed"
    detail = f"{failure.detail}; recovery attempt: {recovery}"
    return dataclasses.replace(
        failure,
        detail=(
            bounded_dirty_detail(detail)
            if failure.kind == WORKTREE_DIRTY
            else bounded_diagnostic(detail)
        ),
    )


def prepare_with_recovery(
    repo_dir: pathlib.Path,
    branch: str,
    job_key: str,
    *,
    env: dict | None = None,
) -> tuple[pathlib.Path, PreflightFailure | None]:
    """address_review's preflight: a missing or unreadable checkout is not
    proof of residue, so repair Git's registry and resolve/reset once more
    before deciding the review cannot start (the second preparation recreates
    an absent derived tree from the PR branch when Git can)."""
    wt, failure = prepare_review_worktree(repo_dir, branch, job_key, env=env)
    if failure is None or failure.kind not in RECOVERABLE:
        return wt, failure
    repair_failure = repair_review_worktree(repo_dir, env=env)
    wt, failure = prepare_review_worktree(repo_dir, branch, job_key, env=env)
    if failure is not None:
        failure = with_recovery_detail(failure, repair_failure)
    return wt, failure
