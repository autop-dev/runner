"""The success path of `implement` after a run: its PR, or a healthy non-PR
ending, or one resume of the same session, or a recovery draft, else a
publication failure (the core's order).

Ported from dispatcher.py `implement` (13329, the `if ok:` tail),
`_has_pushed_branch_work` (5986), `completed_no_pr` / `paused_on_question`
(5584), `issue_labels` and `_issue_closed_with_autopilot_marker`; with
5e418e2 (#417) a PR the publication proof already found is reused, never
looked up again. Split out of `implement` to keep each module to one job.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib

from autop_runner.executor import gitops, implementation_hold, publication
from autop_runner.executor.outcome import RunOutcome
from autop_runner.forge import calls as forge


def has_pushed_branch_work(
    wt: pathlib.Path, repo_dir: pathlib.Path, branch: str, env: dict | None = None
) -> bool:
    """Whether the branch is already published with commits beyond the base."""
    upstream = gitops.sh(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        cwd=str(wt),
        env=env,
    )
    remote_branch = upstream.stdout.strip() if upstream.returncode == 0 else ""
    if remote_branch != f"origin/{branch}":
        return False
    base = gitops.worktree_base(wt, repo_dir, env=env)
    ahead = gitops.sh(
        ["git", "rev-list", "--count", f"origin/{base}..{remote_branch}"],
        cwd=str(wt),
        env=env,
    )
    if ahead.returncode != 0:
        return False
    try:
        return int(ahead.stdout.strip() or "0") > 0
    except ValueError:
        return False


def issue_labels(repo: str, issue: int, env: dict | None) -> set[str] | None:
    p = forge.issue_labels(repo, issue, env=env)
    if p.returncode != 0:
        return None
    return {line.strip() for line in p.stdout.splitlines() if line.strip()}


def issue_closed_with_marker(
    repo: str, issue: int, marker: str, env: dict | None
) -> bool:
    """Whether GitHub proves the no-PR run closed its issue deliberately (the
    core's `_issue_closed_with_autopilot_marker`): the issue is closed and its
    *newest* comment starts with the marker. Agent prose is not a completion
    signal, and both reads fail closed."""
    issue_p = forge.issue(repo, issue, env=env)
    if issue_p.returncode != 0:
        return False
    comments_p = forge.issue_comments(repo, issue, env=env)
    if comments_p.returncode != 0:
        return False
    try:
        state = json.loads(issue_p.stdout).get("state")
        comments = json.loads(comments_p.stdout or "[]")
    except (ValueError, AttributeError):
        return False
    if comments and all(isinstance(page, list) for page in comments):
        comments = [comment for page in comments for comment in page]
    if not isinstance(comments, list) or not comments:
        return False
    latest = comments[-1]
    return (
        state == "closed"
        and isinstance(latest, dict)
        and str(latest.get("body") or "").lstrip().startswith(marker)
    )


def completed_no_pr(outcome: RunOutcome, repo: str, issue: int) -> RunOutcome:
    return dataclasses.replace(
        outcome,
        result=f"Issue #{issue} in {repo} was closed with an Autop completion comment",
        subtype="completed_no_pr",
    )


def paused_on_question(
    outcome: RunOutcome, repo: str, issue: int, question_label: str
) -> RunOutcome:
    return dataclasses.replace(
        outcome,
        result=f"Issue #{issue} in {repo} is paused pending a stakeholder answer "
        f"({question_label})",
        subtype="paused-on-question",
    )


# ── the success path ───────────────────────────────────────────────────────────


def publish(
    outcome: RunOutcome,
    *,
    repo,
    repo_dir,
    issue,
    branch,
    wt,
    genv,
    packet,
    conventions,
    run_start_sha,
    resume,
    solo=False,
    cancelled=lambda: False,
) -> tuple[int | None, RunOutcome]:
    """After a successful run: find its PR, or the healthy non-PR endings, or
    one resume of the same session, or a recovery draft, else a publication
    failure (the core's order)."""

    def inspect(current: RunOutcome):
        proof = publication.outcome_publication_verification(
            current, branch, wt, pre_run_sha=run_start_sha
        )
        # A PR the verifier (or recovery) already proved stays authoritative:
        # no second lookup that could disagree with it (5e418e2).
        known = (
            int(current.pr)
            if not solo
            and current.publication_verifier_attempted
            and current.publication_pr_state == "present"
            and str(current.pr).isdigit()
            else None
        )
        return publication.inspect_implement_branch_publication(
            repo,
            branch,
            wt,
            pre_run_sha=run_start_sha,
            env=genv,
            verification=None if solo else proof,
            known_pr=known,
            wait_for_pr_index=not solo,
        )

    def solo_ready(found):
        # The exact remote ref is authoritative in Solo, even without an upstream.
        sha = found.verification.observed_sha
        if not sha or sha != found.verification.expected_sha:
            return False
        if not gitops.wt_clean(str(wt), env=genv, include_ignored=False):
            return False
        if found.pr is not None:
            return True
        base_ref = f"origin/{gitops.worktree_base(wt, repo_dir, env=genv)}"
        cmd = ["git", "merge-base", "--is-ancestor", sha, base_ref]
        return gitops.sh(cmd, cwd=str(wt), env=genv).returncode == 1

    outcome = implementation_hold.guard(
        outcome, repo, issue, genv, conventions.question_label
    )
    if outcome.subtype == "implementation_blocked":
        return None, outcome
    found = inspect(outcome)
    ready = solo and solo_ready(found)
    pr = found.pr if not solo or ready else None
    lookup_error, auth_fault = found.lookup_error, found.lookup_auth_fault
    if (
        not solo
        and pr is None
        and not lookup_error
        and conventions.question_label in (issue_labels(repo, issue, genv) or set())
    ):
        # A clean exit with the pause label is the ask-on-issue hand-off; a
        # resume would repeat the question before anyone could answer it.
        outcome = paused_on_question(outcome, repo, issue, conventions.question_label)
    elif pr is None and not lookup_error and not ready:
        resumed = resume()
        if resumed is not None:
            outcome = resumed
            outcome = implementation_hold.guard(
                outcome, repo, issue, genv, conventions.question_label
            )
            if outcome.subtype == "implementation_blocked":
                return None, outcome
            if outcome.ok:
                found = inspect(outcome)
                ready = solo and solo_ready(found)
                pr = found.pr if not solo or ready else None
                lookup_error, auth_fault = found.lookup_error, found.lookup_auth_fault
    if pr is None:
        if outcome.subtype == "paused-on-question":
            pass
        elif (
            not solo
            and not lookup_error
            and issue_closed_with_marker(repo, issue, conventions.marker, genv)
        ):
            outcome = completed_no_pr(outcome, repo, issue)
        elif (
            outcome.ok
            and not lookup_error
            and (ready if solo else has_pushed_branch_work(wt, repo_dir, branch, genv))
        ):
            outcome = implementation_hold.guard(
                outcome, repo, issue, genv, conventions.question_label
            )
            if outcome.subtype == "implementation_blocked":
                return None, outcome
            description = _solo_description(wt, repo, issue, genv) if solo else {}
            if solo and cancelled():
                return None, outcome
            created = publication.create_draft_pr(
                repo,
                issue,
                branch,
                env=genv,
                base=gitops.base_branch(repo_dir, packet.get("base"), env=genv),
                label=conventions.label,
                **description,
            )
            if isinstance(created, publication.PRLookupFailure):
                lookup_error, auth_fault = created.error, created.auth_fault
            else:
                pr = created
        if pr is None and outcome.subtype not in {
            "completed_no_pr",
            "paused-on-question",
            "timeout",
            "gate_timeout",
            "phase_stall",  # a7a5bd3: keeps its subtype and its evidence
        }:
            outcome = (
                publication.publication_auth_failure(
                    outcome, repo, branch, lookup_error
                )
                if auth_fault
                else publication.publication_failure(
                    outcome, repo, None, detail=found.reason(lookup_error)
                )
            )
    if solo and pr is not None:
        outcome = dataclasses.replace(
            outcome, pushed=True, pushed_sha=found.verification.observed_sha
        )
    return pr, outcome


def _solo_description(wt, repo, issue, env):
    from autop_runner.executor.implement_pre_review import pr_description

    try:
        title, body = pr_description(wt, issue, solo=True)
    except (OSError, ValueError):
        title = publication.standard_pr_title(repo, issue, env=env)
        body = f"Closes #{issue}"
    return {"title": title, "body": body}
