"""`ci_fix` and `conflict_fix`, runner side: repair a PR branch and push.

Ported from dispatcher.py @48839d0 `ci_fix` (11157) and `conflict_fix`
(11321), from the worktree onward. Split (D37): the plane owns the claim, the
attempt counters and caps, the needs-human escalation, the pending/terminal
commit statuses, and reads the failing-check excerpt (`_failing_check_excerpt`)
with its ATC token — the Autop Coder App holds no Checks/Actions permission.
The runner resolves the branch worktree, freshens it against the PR's real
base (ci_fix only, as in the core), runs the agent, and reports the facts the
plane needs to settle the attempt: the remote PR head before and after the run
(only the PR ref proves progress, never a local commit) and the status the
core would have posted -- except that a ci_fix succeeds only as a submitted
fix with CI unverified, never "green" (control spec 005 US3, FR-008/009).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.executor import (
    ci_verdict,
    credential_check,
    gatedecl,
    gitops,
    read_repos,
    spec_inputs,
)
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.flowkit import (
    busy_is_abandon,
    cancelled,
    clone_for,
    conflict_note,
    report_run,
    spec_refusal,
    stage_packet_spec,
)
from autop_runner.executor.implement import exclude_scratch
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import (
    Conventions,
    declared_gates_block,
    read_repos_section,
    task_packet,
    with_contract,
)
from autop_runner.executor.review_diff import pr_head_sha
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.protocol import CI_CLASSIFICATION
from autop_runner.worker import LeaseSession, Outcome

log = logging.getLogger("autop.runner.fixes")


def _has_local_work(wt, starting_head: str, env: dict) -> bool:
    """Whether this repair changed HEAD or left a dirty worktree."""
    status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
    final_head = gitops.head_sha(wt, env=env)
    return bool(status.returncode == 0 and status.stdout.strip()) or bool(
        starting_head and final_head and final_head != starting_head
    )


def _local_work_is_published(wt, branch: str, remote_head: str, env: dict) -> bool:
    """Whether the remote branch contains the worktree's complete state."""
    status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
    if status.returncode != 0 or status.stdout.strip():
        return False
    final_head = gitops.head_sha(wt, env=env)
    if not final_head or not remote_head:
        return False
    if final_head == remote_head:
        return True
    fetched = gitops.sh(
        ["git", "fetch", "--no-tags", "origin", f"refs/heads/{branch}"],
        cwd=str(wt),
        env=env,
    )
    if fetched.returncode != 0:
        return False
    observed = gitops.sh(["git", "rev-parse", "FETCH_HEAD"], cwd=str(wt), env=env)
    if (
        observed.returncode != 0
        or observed.stdout.strip().lower() != remote_head.lower()
    ):
        return False
    contained = gitops.sh(
        ["git", "merge-base", "--is-ancestor", final_head, "FETCH_HEAD"],
        cwd=str(wt),
        env=env,
    )
    return contained.returncode == 0


def _preserve_local_work(
    repo: str,
    pr: int,
    branch: str,
    wt,
    starting_head: str,
    env: dict,
) -> tuple[str | None, bool]:
    """Return the preservation ref and whether an attempted save failed."""
    if not _has_local_work(wt, starting_head, env):
        return None, False
    try:
        saved = gitops.preserve_unpublished_work(
            repo,
            pr,
            branch,
            wt,
            env=env,
            preserve_label=branch,
            timeout_seconds=60,
        )
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — report the run even if saving fails
        log.warning("repair preservation failed: %s", type(exc).__name__)
        return None, True
    return saved, saved is None


def _progress(ok: bool, before: str, after: str) -> bool:
    """Fail closed when either lookup failed: an unknown baseline never
    forgives an attempt merely because the agent exited successfully."""
    return bool(ok and before and after and after != before)


FIX_SUBMITTED = "fix submitted; CI unverified"
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_STOPPED = ("cancelled", "error_max_turns")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")


def _fix_head(outcome: RunOutcome, before: str, after: str, final: str) -> str:
    """The PR head this ci_fix run provably published, or "".

    The plane's `fix_head` predicate, derived here from the same facts: the
    CLI ended successfully and the PR's remote head moved from one full commit
    to exactly the worktree's final commit. An exit code, a local-only commit
    or the agent's prose never stands in for that proof."""
    if outcome.ok is not True or outcome.subtype in _STOPPED:
        return ""
    if not all(_COMMIT_SHA.fullmatch(h or "") for h in (before, after, final)):
        return ""
    return after if after != before and after == final else ""


def _classifies(job: Mapping) -> bool:
    """Whether this attempt was negotiated at a version whose plane settles a
    `ci_failure` (FR-015); below it ci_fix is exactly today's."""
    protocol = job.get("protocol")
    return type(protocol) is int and protocol >= CI_CLASSIFICATION


def _classified(
    outcome: RunOutcome, verdict: dict | None, head: str, before: str, after: str
) -> dict | None:
    """The agent's verdict, only when the run ended successfully without a
    submitted fix and the PR's remote head provably did not move (control
    spec 020, contracts/protocol.md §Terminal report)."""
    if not verdict or head:
        return None
    if outcome.ok is not True or outcome.subtype in _STOPPED:
        return None
    if not all(_COMMIT_SHA.fullmatch(h or "") for h in (before, after)):
        return None
    return verdict if before == after else None


def _ci_fix_status(
    outcome: RunOutcome, head: str, *, sha: str, before: str, after: str
) -> dict[str, str]:
    """A submitted fix names the published head; every failure stays on the
    PR's remote head before the run (the starting head when that lookup
    failed), never a commit the run made. Failure wording is factual, never
    the agent's own prose, which could still claim green (FR-009)."""
    if head:
        return {
            "context": "ci_fix",
            "sha": head,
            "state": "success",
            "description": FIX_SUBMITTED,
        }
    if not outcome.ok:
        reason = "agent run failed"
    elif after and after == before:
        reason = "no published fix"
    else:
        reason = "publication unverified"
    return {
        "context": "ci_fix",
        "sha": before or sha,
        "state": "failure",
        "description": reason,
    }


# R043: example-shop/shop-web#316 (2026-11-04, three ci_fix attempts). The
# story retired the product path the real-stack E2E login drove ("Try another
# way" → the legacy API); the suite kept driving it and went red in CI. The
# agent diagnosed the 404 exactly, then stopped as "repair blocked": it read
# the contract's human-verification clause as forbidding every change to the
# suite's environment, never considered repairing the suite's own seam (the
# auth emulator's verification-codes endpoint), and would not push a repair
# whose failing gate it could not rerun on the runner. A person fixed it in
# seven test files; CI verified the push.
SUITE_REPAIR_SCOPE = (
    " The failing check's own test code is in scope. When an automated suite "
    "(E2E, integration, fixtures, setup, helpers, stubs) drives a path this PR "
    "intentionally changed or retired, repairing that suite so it exercises "
    "the PR's current behaviour IS the fix, provided every assertion still "
    "proves the same acceptance criterion through the product's real path. "
    "Use the seams the suite's own environment already provides (its stubs, "
    "emulators and fixtures). Never delete or skip the check, weaken an "
    "assertion, bypass auth, fake a sign-in or reconfigure the stack around "
    "the failure: the headless contract's ban on alternative server "
    "configuration forbids stand-ins for human verification, not an honest "
    "repair of an automated suite's seam."
)
CI_VERIFIES_UNRUNNABLE_GATE = (
    " A failing gate that cannot run on this machine (it needs a container "
    "stack, a browser, services or a credential this job lacks, or the "
    "repository declares it CI-only) and that no gate declaration names local "
    "is not a reason to stop without a repair: finish the fix, make every gate "
    "that CAN run here green (lint, types, unit, build), then commit and push; "
    "the PR's own check verifies the repair, and the control plane dispatches "
    "another repair if it stays red. Name the gate you could not run, and why, "
    "in the commit body. Stop and explain only when you have no faithful "
    "repair at all."
)


def make_ci_fix_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    @busy_is_abandon
    def execute(session: LeaseSession) -> Outcome:
        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        packet = session.packet
        pr, branch = int(packet["pr"]), str(packet["branch"])
        route = FlowRoute.from_wire(packet["route"])
        classify = _classifies(session.job)
        sink = session.sink()
        with read_repos.job_context(
            config,
            session,
            packet,
            base_env,
            broker_cls=TokenBroker,
            push_refs=f"refs/heads/{branch}",
        ) as prepared:
            genv, reads, refused = prepared
            if refused is not None:
                return refused
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            wt = gitops.prepare_worktree(repo_dir, branch, create=False, env=genv)
            exclude_scratch(wt)  # the verdict must not trip the Stop guard
            # BEFORE freshening: a clean freshen leaves a local, unpushed merge
            # at HEAD, and the PR head is what a commit status is about.
            sha = gitops.head_sha(wt, env=genv)
            wt = rw.freshen_for_job(wt, repo_dir, repo=repo, pr=pr, env=genv)
            base = getattr(wt, "base", "") or rw.pr_base(repo, pr, env=genv)
            if base and not _BRANCH.fullmatch(base):
                return report_run(
                    RunOutcome(
                        False,
                        f"could not read PR #{pr}'s base branch; no agent started",
                        subtype="base_unreadable",
                    ),
                    cap=route.full.max_turns,
                )
            declared, gate_facts = gatedecl.load(repo_dir, base) if base else (None, {})
            try:
                spec_note = stage_packet_spec(wt, packet)
            except (spec_inputs.SpecInputError, OSError) as exc:
                return spec_refusal(exc, cap=route.full.max_turns, sha=sha)
            # AFTER freshening, so nothing but the agent writes a verdict; one
            # the merged base or the branch tracks is never removed or accepted.
            # A stale verdict that cannot be removed would classify a run whose
            # agent wrote none: such a run is today's ci_fix.
            classify = ci_verdict.clear(wt) and classify
            classification = f"{ci_verdict.instructions()} " if classify else ""
            verdict_stop = (
                f" or, for a non-code failure, write `{ci_verdict.FILE}` and stop"
                if classify
                else ""
            )
            before = pr_head_sha(repo, pr, env=genv)
            sink.update(sha=sha, last_action="fixing CI")
            task = (
                f"CI failed on PR #{pr} (branch `{branch}`) in {repo}. Inspect the "
                f"failing checks (`gh pr checks {pr} --repo {repo}`) and logs "
                f"(`gh run view --repo {repo} --log-failed`). "
                f"{classification}"
                f"Use that failure evidence to find the ROOT cause (systematic "
                f"debugging — no guessing), finish the fix, verify it, and push "
                f"to `{branch}`."
                f"{SUITE_REPAIR_SCOPE}{CI_VERIFIES_UNRUNNABLE_GATE}"
            )
            prompt = (
                with_contract(
                    task_packet(
                        sink,
                        flow="ci_fix",
                        goal=task,
                        refs=(f"PR #{pr}", branch),
                        trigger_evidence=str(packet.get("failing_checks") or ""),
                        gates=(
                            declared_gates_block(declared, base)
                            if declared is not None
                            else "Run the repository's full gates after the fix and "
                            "self-review are complete, before pushing."
                        ),
                        exceptions="Use only the failing check and log excerpt relevant "
                        "to this failure.",
                        completion=f"Fix, verify, and push to `{branch}`"
                        f"{verdict_stop}; otherwise explain the blocker.",
                    ),
                    packet.get("prompt_append") or "",
                    declared=declared,
                )
                + spec_note
                + conflict_note(wt, repo_dir, branch, genv)
                + read_repos_section(reads)
            )
            try:
                with gitops.busy(wt):
                    outcome = run_flow_agent(
                        route,
                        wt,
                        prompt,
                        settings=settings,
                        env=genv,
                        sink=sink,
                        evidence_key=session.job["job_id"],
                        cancel=session.abort,
                    )
            finally:
                # Read (and so remove) the verdict however the run ended, a
                # run that raised included.
                verdict, ignored = ci_verdict.read(wt)
            if not classify:  # an older plane: no field it would not settle
                verdict, ignored = None, ""
            if cancelled(outcome, session):
                stopped = report_run(
                    outcome,
                    cap=route.full.max_turns,
                    cancelled=True,
                    **gate_facts,
                )
                return Outcome("failed", stopped.detail)
            # No fallback: an unreadable final commit proves nothing.
            final_sha = gitops.head_sha(wt, env=genv)
            after = pr_head_sha(repo, pr, env=genv)
            preserved = None
            preservation_failed = False
            if not session.abort.is_set() and not _local_work_is_published(
                wt, branch, after, genv
            ):
                preserved, preservation_failed = _preserve_local_work(
                    repo, pr, branch, wt, sha, genv
                )
        head = _fix_head(outcome, before, after, final_sha)
        classified = _classified(outcome, verdict, head, before, after)
        if verdict and head:
            ignored = "fix submitted"
        facts = {"ci_failure": classified} if classified else {}
        if ignored:
            facts["ci_failure_ignored"] = ignored
        if preserved:
            facts["preserved_branch"] = preserved
        if preservation_failed:
            facts["note"] = "preservation failed"
        status = _ci_fix_status(outcome, head, sha=sha, before=before, after=after)
        if classified:
            status["description"] = f"not a code failure: {classified['category']}"
        report = report_run(
            outcome,
            cap=route.full.max_turns,
            sha=sha,
            final_sha=final_sha,
            remote_head_before=before,
            remote_head_after=after,
            progress=bool(head),
            freshness=getattr(wt, "freshness", "skipped"),
            status=status,
            **gate_facts,
            **facts,
        )
        # Only a proven publication or an accepted non-code verdict completes
        # the job: a CLI that exited successfully without either is a failed
        # (still charged) attempt.
        return Outcome("succeeded" if head or classified else "failed", report.detail)

    return execute


def make_conflict_fix_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    @busy_is_abandon
    def execute(session: LeaseSession) -> Outcome:
        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        packet = session.packet
        pr, branch = int(packet["pr"]), str(packet["branch"])
        route = FlowRoute.from_wire(packet["route"])
        marker = Conventions.from_wire(packet.get("conventions")).marker
        sink = session.sink()
        with read_repos.job_context(
            config,
            session,
            packet,
            base_env,
            broker_cls=TokenBroker,
            push_refs=f"refs/heads/{branch}",
        ) as prepared:
            genv, reads, refused = prepared
            if refused is not None:
                return refused
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            wt = gitops.prepare_worktree(repo_dir, branch, create=False, env=genv)
            starting_head = gitops.head_sha(wt, env=genv)
            try:
                spec_note = stage_packet_spec(wt, packet)
            except (spec_inputs.SpecInputError, OSError) as exc:
                return spec_refusal(exc, cap=route.full.max_turns)
            # Local conflict-resolution commits are not progress until the PR
            # ref moves: take the authoritative remote baseline first.
            before = pr_head_sha(repo, pr, env=genv)
            # Name the base: told only "the PR's base branch", an agent merged
            # `origin/main` into a story PR that targets an `epic/*` branch
            # (atc#193), pulling unrelated commits into the epic's diff.
            base = rw.pr_base(repo, pr, env=genv)
            if not _BRANCH.fullmatch(base):
                return report_run(
                    RunOutcome(
                        False,
                        f"could not read PR #{pr}'s base branch; no agent started",
                        subtype="base_unreadable",
                    ),
                    cap=route.full.max_turns,
                )
            declared, gate_facts = gatedecl.load(repo_dir, base)
            sink.update(last_action="resolving conflicts")
            task = (
                f"PR #{pr} (branch `{branch}`) in {repo} has merge conflicts with "
                f"its base `{base}` (mergeStateStatus DIRTY). In this worktree: "
                f"fetch, merge `origin/{base}` — the PR's base, and no other "
                f"branch — into `{branch}` (merge — do NOT "
                f"rebase a pushed branch), resolve every conflict faithfully to "
                f"BOTH sides' intent, commit the merge and push to `{branch}`. Do "
                "not touch other branches. After pushing, reply on the PR with a "
                f"concise summary prefixed by `{marker}`. If a conflict needs a "
                "product decision, stop and explain."
            )
            prompt = (
                with_contract(
                    task_packet(
                        sink,
                        flow="conflict_fix",
                        goal=task,
                        refs=(f"PR #{pr}", branch),
                        gates=(
                            declared_gates_block(declared, base)
                            if declared is not None
                            else "Run the repository's full gates after resolving conflicts."
                        ),
                        exceptions="The receiver detected mergeStateStatus DIRTY.",
                        completion=(
                            f"Commit the merge and push to `{branch}`, then post a "
                            f"`{marker}`-prefixed PR summary."
                        ),
                    ),
                    packet.get("prompt_append") or "",
                    declared=declared,
                )
                + spec_note
                + read_repos_section(reads)
            )
            with gitops.busy(wt):
                outcome = run_flow_agent(
                    route,
                    wt,
                    prompt,
                    settings=settings,
                    env=genv,
                    sink=sink,
                    evidence_key=session.job["job_id"],
                    cancel=session.abort,
                )
            if cancelled(outcome, session):
                return report_run(
                    outcome,
                    cap=route.full.max_turns,
                    cancelled=True,
                    **gate_facts,
                )
            after = pr_head_sha(repo, pr, env=genv)
            preserved = None
            preservation_failed = False
            if not session.abort.is_set() and not _local_work_is_published(
                wt, branch, after, genv
            ):
                preserved, preservation_failed = _preserve_local_work(
                    repo, pr, branch, wt, starting_head, genv
                )
        facts = {}
        if preserved:
            facts["preserved_branch"] = preserved
        if preservation_failed:
            facts["note"] = "preservation failed"
        return report_run(
            outcome,
            cap=route.full.max_turns,
            remote_head_before=before,
            remote_head_after=after,
            progress=_progress(outcome.ok, before, after),
            **gate_facts,
            **facts,
        )

    return execute
