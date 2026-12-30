"""Small pieces every PR/issue flow executor shares.

* `report_run` — the core's `_finish_run` (10954) projected onto the protocol:
  a successful run completes, anything else fails non-retryable (these flows
  mutate GitHub, so retry policy is the plane's, D28), always with the core's
  bounded failure evidence (`RunOutcome.to_wire`).
* `conflict_note` — the "behind its base and does NOT merge cleanly" prompt
  suffix the core appended in implement, ci_fix and address_review, naming the
  base the runner actually tried.
* `clone_for` — the customer's clone of the job's repository, or the
  effect-free abandon that hands the job to a runner that has it.
* `stage_packet_spec` / `spec_refusal` — protocol 13: stage the pinned spec a
  `pre_review` or PR repair packet ships, or refuse before any agent starts.
"""

from __future__ import annotations

import functools
import pathlib
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.executor import gitops, spec_inputs
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import SPEC_DIR
from autop_runner.worker import LeaseSession, Outcome


def report_run(outcome: RunOutcome, *, cap: int, **facts: Any) -> Outcome:
    detail = {"run": outcome.to_wire(cap=cap), **facts}
    return Outcome("succeeded" if outcome.ok else "failed", detail)


SPEC_NOTE = (
    "\n\nThe pinned spec of the issue this PR implements (spec.md, plan.md, "
    f"tasks.md, the constitution and any declared inputs) is staged under `{SPEC_DIR}` "
    "(excluded from git). Read it there; never fetch the control repository "
    "or search the disk for it."
)


def stage_packet_spec(wt: pathlib.Path, packet: Mapping[str, Any]) -> str:
    """Protocol 13 (atc#54, control C39): `pre_review` and the PR repair jobs
    carry the closing issue's pinned `spec` in implement's shape. Stage it
    over any stale copy (a reused worktree's leftover, or none after a review
    reset cleaned it) and return the prompt note; "" for an unpinned issue.
    Raises `SpecInputError` / `OSError`, which the caller turns into a
    refusal before any agent starts (`spec_refusal`)."""
    spec = packet.get("spec")
    if not isinstance(spec, Mapping) or not spec:
        return ""
    # Lazy: implement imports this module.
    from autop_runner.executor.implement import write_worktree_spec

    write_worktree_spec(pathlib.Path(wt), spec.get("files") or {})
    return SPEC_NOTE


def spec_refusal_reason(exc: Exception) -> str:
    """Implement's wording: a typed input error is safe to show; any other
    staging fault stays generic."""
    if isinstance(exc, spec_inputs.SpecInputError):
        return str(exc)
    return "spec staging failed; no agent started"


def spec_refusal(exc: Exception, *, cap: int, **facts: Any) -> Outcome:
    return report_run(
        RunOutcome(False, spec_refusal_reason(exc), subtype="spec_unresolvable"),
        cap=cap,
        **facts,
    )


def clone_for(
    config: RunnerConfig, session: LeaseSession
) -> tuple[str, pathlib.Path | None, Outcome | None]:
    """(repo, clone, None) or (repo, None, refusal).

    Only a clone proven to be the job's repo (`RunnerConfig.clone_of`: the
    explicit mapping or an origin-verified clone under `repos_dir`) -- never
    the unverified `<repos_dir>/<name>` prepare would clone into, which may
    hold a same-named repo of another owner. Resolved per job, not cached,
    so a clone the plane prepared after startup is found without a restart.

    A solo job also checks the clone against the directory in its envelope.
    Refusals are effect-free."""
    repository = session.job.get("repo") or {}
    repo = repository.get("full_name") or ""
    if not repo:
        reason = "job names no repo"
        repo_dir = None
    else:
        reason = f"no clone of {repo} on this runner"
        repo_dir = config.clone_of(repo)
    if repo_dir is None or not (repo_dir / ".git").exists():
        if gitenv.RUNNER_PROFILE == "solo":
            return repo, None, Outcome("failed", {"error": reason}, effect_free=True)
        return repo, None, Outcome("abandoned", {"reason": reason}, effect_free=True)
    if gitenv.RUNNER_PROFILE == "solo":
        try:
            got = gitops.sh(
                ["git", "remote", "get-url", "origin"], cwd=str(repo_dir), timeout=10
            )
            origin = got.stdout.removesuffix("\n") if got.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError, gitenv.UnsafeRepositoryConfig):
            origin = ""
        if not gitenv.same_local_origin(origin, repository.get("git_dir")):
            reason = (
                f"clone of {repo} does not have the origin directory named by the plane"
            )
            return repo, None, Outcome("failed", {"error": reason}, effect_free=True)
    return repo, repo_dir, None


def conflict_note(
    wt: pathlib.Path, repo_dir: pathlib.Path, branch: str, env: dict | None
) -> str:
    """Only the conflict case costs prompt tokens; 'fresh'/'merged' say nothing.
    Name the base the runner really tried: a PR into an `epic/*` branch must
    not be sent to merge origin/HEAD."""
    if getattr(wt, "freshness", "skipped") != "conflict":
        return ""
    merge_base = getattr(wt, "base", "") or gitops.base_branch(repo_dir, env=env)
    return (
        f"\n\nNOTE: `{branch}` is behind its base `{merge_base}` and the "
        f"base does NOT merge cleanly. Before anything else: merge "
        f"`{merge_base}` into `{branch}` (merge — do NOT rebase a pushed "
        f"branch) and resolve every conflict faithfully to BOTH sides' "
        f"intent."
    )


def cancelled(outcome: RunOutcome, session: LeaseSession) -> bool:
    return outcome.subtype == "cancelled" or session.abort.is_set()


def busy_is_abandon(
    execute: Callable[[LeaseSession], Outcome],
) -> Callable[[LeaseSession], Outcome]:
    """A worktree held by another job on this runner is local contention, not
    a failure: nothing ran, so hand the job back (the core re-queued)."""

    @functools.wraps(execute)
    def wrapped(session: LeaseSession) -> Outcome:
        try:
            return execute(session)
        except gitops.WorktreeBusyError as exc:
            return Outcome("abandoned", {"reason": str(exc)}, effect_free=True)

    return wrapped
