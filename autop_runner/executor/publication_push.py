"""The runner's own push of an agent's work, and its proof.

Ported from dispatcher.py @b4c1b5d (#421) `_receiver_publish_changed_run`
and @5e418e2 (#417) `ImplementPublicationRecovery` /
`_recover_confirmed_absent_implement_publication`, plus the two call-site
patterns the core repeats in `implement`, `_resume_implement_session`,
`address_review` and `_pre_review_fix` (`checkpoint`, `recover_implement`).

The agent's VCS events and its local upstream are not publication authority.
Once a run leaves a new commit, the runner pushes that branch itself (never
force), then proves the exact remote ref — or an open PR whose head is the
exact SHA. `unpublished_work` is reserved for a final push that actually
failed; a push that succeeded but could not be proven is
`publication_check_failed`.

Autop specifics:
* Every git/gh call runs under the per-job environment: the push
  authenticates through the per-job token broker as the Coder App, fenced by
  the lease epoch. No token is handled here.
* The runner never pushes for a run that was cancelled or whose lease was
  lost (`LeaseSession.abort`, the core's `_job_was_cancelled`), and re-checks
  that before each attempt: the broker would refuse a stale epoch anyway, but
  a refusal would read as a push failure in the evidence.
* Push stderr reaches evidence only through `bounded_diagnostic` (redacted,
  then truncated).
* An authentication verdict ends the push loop (fb0ed26 #439, f597b8d #469):
  the next push would use the same credential, so it is not retried. A push
  the broker refused is `credential_invalid` at once — a public repository's
  proof would otherwise read anonymously and call it `unpublished_work`.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import subprocess
from collections.abc import Callable

from autop_runner.executor import credential_check, gitops, publication
from autop_runner.executor.credential_check import AUTH_FAILED, CREDENTIAL_INVALID
from autop_runner.executor.diagnostics import bounded_diagnostic, gh_auth_fault
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from autop_runner.executor.remote_proof import observe_remote_branch

log = logging.getLogger("autop.runner.publication")

RECEIVER_PUSH_ATTEMPTS = 2
_PROVEN = frozenset({"published", "unchanged"})
_AUTH = frozenset({AUTH_FAILED, CREDENTIAL_INVALID})
BRANCH_SWITCHED = "branch_switched"


def _state(remote) -> str:
    """The failed-proof state an observation supports (f597b8d)."""
    if remote.credential_invalid:
        return CREDENTIAL_INVALID
    return AUTH_FAILED if remote.auth_fault else "publication_check_failed"


def _head_branch(wt: pathlib.Path, env: dict | None) -> str | None:
    """Read the branch whose ref a bare branch push would publish."""
    try:
        current = gitops.sh(
            ["git", "symbolic-ref", "--short", "HEAD"], cwd=str(wt), env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if current.returncode or not isinstance(current.stdout, str):
        return None
    return current.stdout.strip() or None


def _branch_switched_detail(head_branch: str | None) -> str:
    observed = (
        repr(head_branch) if head_branch is not None else "<detached-or-unreadable>"
    )
    return bounded_diagnostic(f"{BRANCH_SWITCHED}: head_branch={observed}")


def publish_changed_run(
    repo: str,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
    pr: int | None = None,
    resolve_pr: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> PublicationVerification | None:
    """Push a changed agent checkout, then prove its authoritative remote ref.

    None when HEAD did not move (nothing for the runner to publish) or the
    run was cancelled before the first push. A proof that still says
    "unpublished" earns one more push; the PR lookup (`resolve_pr`) runs only
    after the final push so a retry does not multiply GitHub reads.
    """
    before = publication.publication_sha(pre_run_sha)
    expected = publication.publication_sha(gitops.head_sha(wt, env=env))
    if not expected or expected == before:
        return None
    push_details: list[str] = []
    last_push_failed = False
    verification: PublicationVerification | None = None
    for attempt in range(1, RECEIVER_PUSH_ATTEMPTS + 1):
        if cancelled is not None and cancelled():
            log.info("receiver publication of %s stopped: job aborted", branch)
            return verification
        # The per-repo lock keeps this push from interleaving with another
        # job's fetch/worktree mutation on the same clone.
        with gitops.repo_lock(repo_dir):
            current = publication.publication_sha(gitops.head_sha(wt, env=env))
            if current != expected:
                remote = observe_remote_branch(repo_dir, branch, env=env, repo=repo)
                return PublicationVerification(
                    _state(remote),
                    branch=str(branch)[:240],
                    pre_run_sha=before,
                    expected_sha=expected,
                    observed_sha=publication.publication_sha(remote.sha),
                    remote_branch_state=remote.state,
                    remote_query_detail=(
                        "receiver publication stopped because worktree HEAD changed "
                        "after the agent exited"
                        + (f"; {remote.detail}" if remote.detail else "")
                    ),
                    worktree=str(wt)[:500],
                    receiver_push_attempts=attempt - 1,
                    receiver_push_detail="; ".join(push_details),
                )
            head_branch = _head_branch(wt, env)
            if head_branch != branch:
                return PublicationVerification(
                    BRANCH_SWITCHED,
                    branch=str(branch)[:240],
                    pre_run_sha=before,
                    expected_sha=expected,
                    remote_query_detail=_branch_switched_detail(head_branch),
                    worktree=str(wt)[:500],
                    receiver_push_attempts=attempt - 1,
                    receiver_push_detail="; ".join(push_details),
                )
            since = credential_check.mark(env)
            try:
                pushed = gitops.sh(
                    [
                        "git",
                        "push",
                        "--set-upstream",
                        "origin",
                        f"HEAD:refs/heads/{branch}",
                    ],
                    cwd=str(wt),
                    env=env,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_push_failed = True
                push_details.append(
                    f"attempt {attempt}: git push could not run: {type(exc).__name__}"
                )
            else:
                last_push_failed = pushed.returncode != 0
                if last_push_failed:
                    detail = bounded_diagnostic(
                        pushed.stderr or "git push returned no stderr"
                    )
                    push_details.append(
                        f"attempt {attempt} rc={pushed.returncode}: {detail}"
                    )
                    refusal = credential_check.refusal_since(env, since)
                    if refusal is not None and refusal.kind == "credential":
                        return PublicationVerification(
                            CREDENTIAL_INVALID,
                            branch=str(branch)[:240],
                            pre_run_sha=before,
                            expected_sha=expected,
                            remote_branch_state="unknown",
                            remote_query_detail=credential_check.refusal_detail(
                                refusal
                            ),
                            worktree=str(wt)[:500],
                            receiver_push_attempts=attempt,
                            receiver_push_detail="; ".join(push_details),
                        )
        # Verify outside the lock: its retries must not block other jobs' git.
        verification = dataclasses.replace(
            publication.verify_branch_publication(
                repo, branch, wt, pre_run_sha=before, env=env, pr=pr, resolve_pr=False
            ),
            receiver_push_attempts=attempt,
            receiver_push_detail="; ".join(push_details),
        )
        if verification.state in _PROVEN or verification.state in _AUTH:
            # The core stops on an auth proof: another push would present the
            # same credential, multiplying one incident.
            return verification
        if attempt < RECEIVER_PUSH_ATTEMPTS:
            log.info(
                "receiver publication: %s not proven after push attempt %s; "
                "retrying once",
                branch,
                attempt,
            )
    if verification is None:
        return None
    if resolve_pr:
        # Keep the PR-head equality proof (5e418e2), after the final push.
        verification = dataclasses.replace(
            publication.verify_branch_publication(
                repo, branch, wt, pre_run_sha=before, env=env, pr=pr, resolve_pr=True
            ),
            receiver_push_attempts=verification.receiver_push_attempts,
            receiver_push_detail=verification.receiver_push_detail,
        )
        if verification.state in _PROVEN:
            return verification
    if verification.state != "unpublished_work" or last_push_failed:
        return verification
    # A successful `git push` without exact remote proof is an unavailable
    # verification, not a claim that the work is unpushed.
    return dataclasses.replace(
        verification,
        state="publication_check_failed",
        remote_query_detail=(
            verification.remote_query_detail
            or "receiver push completed but the remote branch did not return "
            "the expected commit"
        ),
    )


def checkpoint(
    outcome: RunOutcome,
    repo: str,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
    pr: int | None = None,
    resolve_pr: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> RunOutcome:
    """The core's post-run pair: the runner's own push (skipped for a
    cancelled run or an aborted job), then the publication proof."""
    verification = None
    if outcome.subtype != "cancelled" and not (cancelled and cancelled()):
        verification = publish_changed_run(
            repo,
            branch,
            wt,
            repo_dir,
            pre_run_sha=pre_run_sha,
            env=env,
            pr=pr,
            resolve_pr=resolve_pr,
            cancelled=cancelled,
        )
    return publication.verify_changed_run_publication(
        outcome,
        repo,
        branch,
        wt,
        pre_run_sha=pre_run_sha,
        env=env,
        pr=pr,
        resolve_pr=resolve_pr,
        verification=verification,
    )


# ── implement: confirmed-absent recovery (5e418e2) ───────────────────────────


@dataclasses.dataclass(frozen=True)
class ImplementPublicationRecovery:
    """Result of the runner's bounded confirmed-absence recovery."""

    pr: int | None = None
    error: str = ""
    auth_fault: bool = False
    # fb0ed26: the post-push proof itself could not authenticate — retained
    # as `publication_check_auth_failed`, not `publication_auth_failed`.
    check_state: str = ""


def recover_confirmed_absent(
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    verification: PublicationVerification,
    *,
    env: dict | None = None,
    base: str | None = None,
    label: str | None = None,
) -> ImplementPublicationRecovery:
    """Push exactly one clean, confirmed-absent implement branch and recover
    its PR. Only `ls-remote` rc 2 (absence *proven*) and a clean tree still
    at the validated SHA earn a push; a dirty tree or a moved HEAD never do."""
    if not (
        verification.state == "unpublished_work"
        and verification.remote_branch_state == "absent"
        and verification.pr_state == "absent"
        and verification.expected_sha
    ):
        return ImplementPublicationRecovery()
    with gitops.repo_lock(repo_dir):
        try:
            status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ImplementPublicationRecovery(
                error="receiver recovery could not inspect worktree status: "
                f"{type(exc).__name__}"
            )
        if status.returncode != 0:
            return ImplementPublicationRecovery(
                error="receiver recovery could not inspect worktree status: "
                + bounded_diagnostic(status.stderr or status.stdout)
            )
        if status.stdout.strip():
            return ImplementPublicationRecovery(
                error="receiver recovery refused dirty worktree"
            )
        try:
            current = publication.publication_sha(gitops.head_sha(wt, env=env))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ImplementPublicationRecovery(
                error="receiver recovery could not inspect worktree HEAD: "
                f"{type(exc).__name__}"
            )
        if current != verification.expected_sha:
            return ImplementPublicationRecovery(
                error="receiver recovery refused changed or unreadable worktree HEAD"
            )
        head_branch = _head_branch(wt, env)
        if head_branch != branch:
            return ImplementPublicationRecovery(
                error=_branch_switched_detail(head_branch),
                check_state=BRANCH_SWITCHED,
            )
        try:
            pushed = gitops.sh(
                [
                    "git",
                    "push",
                    "--set-upstream",
                    "origin",
                    f"HEAD:refs/heads/{branch}",
                ],
                cwd=str(wt),
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ImplementPublicationRecovery(
                error=f"receiver recovery push for {repo}@{branch} could not run: "
                f"{type(exc).__name__}"
            )
        if pushed.returncode != 0:
            detail = bounded_diagnostic(
                pushed.stderr or pushed.stdout or "git returned no diagnostic"
            )
            return ImplementPublicationRecovery(
                error=f"receiver recovery push for {repo}@{branch} failed: {detail}",
                auth_fault=gh_auth_fault(pushed),
            )
        observed = observe_remote_branch(repo_dir, branch, env=env, repo=repo)
        if observed.state != "present" or observed.sha != current:
            actual = observed.sha or observed.state
            detail = (
                f": {bounded_diagnostic(observed.detail)}" if observed.detail else ""
            )
            state = _state(observed) if observed.auth_fault else ""
            return ImplementPublicationRecovery(
                error=(f"{state}: " if state else "")
                + f"receiver recovery remote verification failed for "
                f"{repo}@{branch}: expected {current}, observed {actual}{detail}",
                auth_fault=observed.auth_fault,
                check_state=state,
            )
    # The validated object is now visible on the remote branch. Resolve an
    # existing PR first; only a clean absence lets the atomic draft creation run.
    lookup = publication.implement_pr_for_branch(repo, branch, env=env)
    if isinstance(lookup, int):
        return ImplementPublicationRecovery(pr=lookup)
    if isinstance(lookup, publication.PRLookupFailure):
        return ImplementPublicationRecovery(
            error=lookup.error, auth_fault=lookup.auth_fault
        )
    created = publication.create_draft_pr(
        repo, issue, branch, env=env, base=base, label=label
    )
    if isinstance(created, publication.PRLookupFailure):
        return ImplementPublicationRecovery(
            error=created.error, auth_fault=created.auth_fault
        )
    return ImplementPublicationRecovery(pr=created)


def recover_implement(
    outcome: RunOutcome,
    *,
    ok: bool,
    subtype: str,
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    pre_run_sha: str,
    env: dict | None = None,
    base: str | None = None,
    label: str | None = None,
) -> RunOutcome:
    """Implement's fallback after the runner's own push still left
    `unpublished_work`. Recovery may repair the publication fact, but never
    turns a failed agent run into a successful one or loses its subtype (the
    bounded resume keys on `error_max_turns`): `ok`/`subtype` are the agent's
    own, from before verification."""
    if outcome.subtype != "unpublished_work":
        return outcome
    proof = publication.outcome_publication_verification(
        outcome, branch, wt, pre_run_sha=pre_run_sha
    )
    if proof is None:
        return outcome
    recovered = recover_confirmed_absent(
        repo, issue, branch, wt, repo_dir, proof, env=env, base=base, label=label
    )
    if recovered.pr is not None:
        return dataclasses.replace(
            outcome,
            ok=ok,
            subtype=subtype,
            pushed=True,
            pr=str(recovered.pr),
            publication_pr_state="present",
            result=f"receiver pushed `{branch}` after confirmed remote absence and "
            f"recovered draft PR #{recovered.pr}",
            completion_detail="",
        )
    if not recovered.error:
        return outcome
    detail = f"{outcome.result}; receiver recovery failed: {recovered.error}"
    if recovered.check_state == BRANCH_SWITCHED:
        return dataclasses.replace(
            outcome,
            ok=False,
            result=recovered.error,
            subtype="publication_check_failed",
            pushed=False,
            pushed_sha="",
            completion_detail=recovered.error,
        )
    if recovered.check_state:
        # fb0ed26 / f597b8d: the pushed branch could not be proven for an
        # auth cause — keep the worktree, name the cause, never preserve.
        return dataclasses.replace(
            outcome,
            ok=False,
            result=recovered.error,
            subtype=recovered.check_state,
            pushed=False,
            pushed_sha="",
            publication_remote_branch_state="query_failed",
            completion_detail=recovered.error,
        )
    if recovered.auth_fault:
        return publication.publication_auth_failure(outcome, repo, branch, detail)
    return dataclasses.replace(outcome, result=detail, completion_detail=detail)
