"""Publication proof and the coder's own PR operations.

Ported from dispatcher.py `_publication_sha` / `verify_branch_publication` /
`_verified_pushed_branch_sha` / `publication_verification_failure` /
`_verify_changed_run_publication` / `_outcome_publication_verification` /
`ImplementBranchPublication` / `_inspect_implement_branch_publication` (3547),
`PRLookupFailure` and `pr_for_branch` (3295), `_implement_pr_for_branch` (3484),
`pr_refs` (3256), `create_draft_pr_for_branch` (6023), `publication_failure` /
`publication_auth_failure` (5418). Redaction lives in `diagnostics`, the
remote-ref and PR-head observations (5e418e2, #417) in `remote_proof`, and the
runner's own push (b4c1b5d, #421) in `publication_push`; the verifier here
accepts that push's checkpoint.

The remote ref is the authority: a process saying it pushed is not evidence.
An *unavailable* remote read is not evidence of absence either: it is the
distinct `publication_check_failed`, never `unpublished_work` (#417). An
unresolved authentication fault is `publication_check_auth_failed` (fb0ed26,
#439), and a refused job credential `credential_invalid` (f597b8d, #469; the
cause is the broker's refusal, `credential_check`).

Adaptations:
* Every `gh` call runs under the job environment, so it authenticates as the
  Coder App for this repository through the per-job broker. The core's
  "refresh credentials on 401/403" step (`config.repo_env`) becomes a plain
  retry: each `gh` invocation already fetches a fresh token.
* `create_draft_pr` sets the packet's PR label at creation, exactly as the
  agent's own `gh pr create --draft --label …` does: labelling a PR the coder
  creates is part of the coder's work product. Every *other* label change is a
  plane action (D31).
* Markers say Autop (D19): `<!-- autop:publication-recovery -->`. A draft the
  runner opens itself takes the issue title; repair details go in a PR comment.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import re
import subprocess
import time
from typing import Any

from autop_runner.executor.credential_check import AUTH_FAILED, CREDENTIAL_INVALID
from autop_runner.executor.diagnostics import (
    bounded_diagnostic,
    bounded_tail_diagnostic,
    gh_auth_fault,
    gh_retryable,
    redact_diagnostic,
)
from autop_runner.executor.gitops import head_sha, sh, wt_clean
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from autop_runner.executor.remote_proof import observe_remote_branch, resolve_pr_head

log = logging.getLogger("autop.runner.publication")

PR_LOOKUP_ATTEMPTS = 3
PR_LOOKUP_RETRY_SECONDS = 30.0
PR_INDEXING_ATTEMPTS = 5
PR_INDEXING_RETRY_SECONDS = 5.0
_PR_LOOKUP_ERROR_MAX_CHARS = 1_000
_PUBLICATION_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.IGNORECASE)
_PR_CREATE_URL = re.compile(r"/pull/(\d+)(?:\s|$)")
PUSH_REJECTED = re.compile(
    r"(?:\bpush\b.*\brejected\b|\[rejected\]|non-fast-forward|remote rejected)",
    re.IGNORECASE,
)
AGENT_TERMINAL_MESSAGE_MAX_CHARS = 2_000
# ── publication proof ────────────────────────────────────────────────────────


def publication_sha(value: str) -> str:
    """One validated object ID, never arbitrary git/agent output."""
    text = str(value or "").strip()
    return text.lower() if _PUBLICATION_SHA.fullmatch(text) else ""


def verify_branch_publication(
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
    pr: int | None = None,
    resolve_pr: bool = False,
) -> PublicationVerification:
    """Prove that this run's branch advanced on its authoritative remote ref.

    An absent ref, local read failure, concurrent update, and a push that
    leaves the old remote SHA are `unpublished_work`; a Git or GitHub read that
    could not answer is `publication_check_failed` (5e418e2). An open PR whose
    head equals the expected SHA is proof on its own.
    """
    expected = publication_sha(head_sha(wt, env=env))
    before = publication_sha(pre_run_sha)
    remote = observe_remote_branch(wt, branch, env=env, repo=repo)
    observed = publication_sha(remote.sha)
    pr_state = "present" if isinstance(pr, int) and pr > 0 else "unknown"
    resolved_pr = pr if pr_state == "present" else None
    if resolve_pr and pr_state != "present":
        lookup = pr_for_branch(repo, branch, env=env)
        if isinstance(lookup, int):
            resolved_pr, pr_state = lookup, "present"
        elif lookup is None:
            pr_state = "absent"
        else:
            pr_state = "query_failed"
    pr_head = None
    pr_query_failed = pr_state == "query_failed"
    # A matching PR head is independent proof that the expected commit reached
    # GitHub; it reconciles Git's eventual consistency with GitHub's PR view.
    if resolved_pr is not None and observed != expected:
        pr_head = resolve_pr_head(repo, resolved_pr, env=env)
        if pr_head.sha:
            pr_state = "present"
        elif pr_head.state == "transient":
            pr_state, pr_query_failed = "query_failed", True
        elif pr_head.state == "terminal":
            pr_state = "terminal"
    # A no-op push is not a failed publication, and must not be mistaken for
    # evidence that an old commit was published by this run.
    if expected and pr_head is not None and pr_head.sha == expected:
        state = "unchanged" if expected == before else "published"
    elif expected and before and expected == before and observed == expected:
        state = "unchanged"
    elif (
        expected
        and before
        and expected == before
        and remote.state == "absent"
        and pr_state == "absent"
        and wt_clean(str(wt), env=env)
    ):
        # No ref is expected for a run that made no change. Requiring both a
        # clean worktree and a proven-absent PR keeps uncommitted work and
        # uncertain GitHub reads on their existing preservation paths (#244).
        state = "unchanged"
    elif expected and before and observed == expected and observed != before:
        state = "published"
    elif remote.credential_invalid:
        # f597b8d: a refused credential has a concrete, repairable cause.
        state = CREDENTIAL_INVALID
    elif remote.auth_fault:
        # fb0ed26: an auth fault neither the retry nor the positive-only API
        # fallback resolved — including API evidence of another SHA.
        state = AUTH_FAILED
    elif remote.state == "query_failed" or pr_query_failed:
        # An unavailable read says nothing about whether the branch was
        # pushed: never hand an operator an "unpublished" claim for it.
        state = "publication_check_failed"
    else:
        state = "unpublished_work"
    return PublicationVerification(
        state,
        branch=str(branch)[:240],
        pre_run_sha=before,
        expected_sha=expected,
        observed_sha=observed,
        remote_branch_state=remote.state,
        remote_query_detail=remote.detail,
        pr=resolved_pr,
        pr_state=pr_state,
        worktree=str(wt)[:500],
    )


def verified_pushed_branch_sha(
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
) -> PublicationVerification:
    """The event-time branch checkpoint without a PR lookup."""
    return verify_branch_publication(
        repo, branch, wt, pre_run_sha=pre_run_sha, env=env, resolve_pr=False
    )


def _as_outcome(value: Any) -> RunOutcome:
    return value if isinstance(value, RunOutcome) else RunOutcome(*value)


def publication_verification_failure(
    outcome, verification: PublicationVerification
) -> RunOutcome:
    """Preserve a run while replacing a false publication success with facts."""
    outcome = _as_outcome(outcome)
    if verification.state in {"published", "unchanged"}:
        return outcome
    reason = verification.reason()
    if verification.state == "branch_switched":
        # Keep the receiver's precise result without introducing a new wire
        # subtype that older planes do not negotiate.
        subtype = "publication_check_failed"
    elif verification.state in {
        "publication_check_failed",
        AUTH_FAILED,
        CREDENTIAL_INVALID,
    }:
        subtype = verification.state
    else:
        subtype = "unpublished_work"
    agent_terminal_message = bounded_tail_diagnostic(
        outcome.agent_terminal_message or outcome.result,
        AGENT_TERMINAL_MESSAGE_MAX_CHARS,
    )
    return dataclasses.replace(
        outcome,
        ok=False,
        result=reason,
        subtype=subtype,
        # A failed proof displaces every agent-reported push claim (b4c1b5d):
        # the runner has just established that it cannot prove publication.
        pushed=False,
        pushed_sha="",
        completion_detail=reason,
        agent_terminal_message=agent_terminal_message,
        publication_branch=verification.branch,
        publication_expected_sha=verification.expected_sha,
        publication_observed_sha=verification.observed_sha,
        publication_pr_state=verification.pr_state,
        publication_remote_branch_state=verification.remote_branch_state,
        publication_verifier_attempted=True,
    )


def verify_changed_run_publication(
    outcome,
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
    pr: int | None = None,
    resolve_pr: bool = False,
    verification: PublicationVerification | None = None,
) -> RunOutcome:
    """Apply publication proof only when the run reported a push or changed HEAD.

    `verification` is the runner's own push checkpoint (`publication_push`,
    b4c1b5d); when present it is authoritative even for a failed run.
    """
    outcome = _as_outcome(outcome)
    if (
        outcome.pushed_sha
        and not outcome.publication_branch
        and not outcome.publication_verifier_attempted
        and verification is None
    ):
        return outcome
    # A failed runtime that never reported a push keeps its own diagnostic,
    # unless the runner already made its changed-HEAD publication checkpoint.
    if not outcome.pushed and not outcome.ok and verification is None:
        return outcome
    failure_evidence = "\n".join(
        str(v)
        for v in (outcome.result, outcome.completion_detail, *outcome.errors)
        if v
    )
    if (
        not outcome.ok
        and PUSH_REJECTED.search(failure_evidence)
        and verification is None
    ):
        return outcome
    expected = publication_sha(head_sha(wt, env=env))
    before = publication_sha(pre_run_sha)
    if not outcome.pushed and (not expected or expected == before):
        return outcome
    verification = verification or verify_branch_publication(
        repo, branch, wt, pre_run_sha=before, env=env, pr=pr, resolve_pr=resolve_pr
    )
    checked = publication_verification_failure(outcome, verification)
    if checked is not outcome:
        return checked
    proven = verification.changed and bool(verification.expected_sha)
    return dataclasses.replace(
        outcome,
        pushed=outcome.pushed or proven,
        pushed_sha=verification.expected_sha if proven else outcome.pushed_sha,
        publication_branch=verification.branch,
        publication_expected_sha=verification.expected_sha,
        publication_observed_sha=verification.observed_sha,
        publication_pr_state=verification.pr_state,
        publication_remote_branch_state=verification.remote_branch_state,
        publication_verifier_attempted=True,
        # A PR found during this proof is authoritative: implement's terminal
        # hand-off must not replace it with a second lookup (5e418e2).
        pr=str(verification.pr) if verification.pr is not None else outcome.pr,
    )


def outcome_publication_verification(
    outcome: RunOutcome, branch: str, wt: pathlib.Path, *, pre_run_sha: str
) -> PublicationVerification | None:
    """Recover a terminal proof already read by `verify_changed_run_publication`."""
    if not outcome.publication_verifier_attempted or not outcome.publication_branch:
        return None
    before = publication_sha(pre_run_sha)
    expected = publication_sha(outcome.publication_expected_sha)
    observed = publication_sha(outcome.publication_observed_sha)
    if expected and observed == expected:
        state = "unchanged" if expected == before else "published"
    elif (
        expected
        and before
        and expected == before
        and outcome.publication_remote_branch_state == "absent"
        and outcome.publication_pr_state == "absent"
        and wt_clean(str(wt))
    ):
        # Reconstruct the unchanged state recorded by the verifier. The wire
        # facts intentionally carry no separate verifier-state field.
        state = "unchanged"
    elif outcome.subtype in {AUTH_FAILED, CREDENTIAL_INVALID}:
        state = outcome.subtype
    elif "query_failed" in {
        outcome.publication_remote_branch_state,
        outcome.publication_pr_state,
    }:
        state = "publication_check_failed"
    else:
        state = "unpublished_work"
    return PublicationVerification(
        state,
        branch,
        pre_run_sha=before,
        expected_sha=expected,
        observed_sha=observed,
        remote_branch_state=(
            outcome.publication_remote_branch_state
            or ("present" if observed else "unknown")
        ),
        pr_state=outcome.publication_pr_state or "unknown",
        worktree=str(wt)[:500],
    )


# ── PR lookup and creation (as the Coder App) ────────────────────────────────


@dataclasses.dataclass(frozen=True)
class PRLookupFailure:
    """A failed branch-to-PR lookup that must not read as an empty result."""

    error: str
    auth_fault: bool = False


def _pr_lookup_error(repo: str, branch: str, p: subprocess.CompletedProcess) -> str:
    detail = (p.stderr or p.stdout or "gh returned no diagnostic").strip()
    if len(detail) > _PR_LOOKUP_ERROR_MAX_CHARS:
        detail = detail[:_PR_LOOKUP_ERROR_MAX_CHARS] + "… [truncated]"
    return redact_diagnostic(
        f"PR lookup failed for {repo}@{branch} rc={p.returncode}: {detail}"
    )


def pr_for_branch(
    repo: str, branch: str, env: dict | None = None
) -> int | PRLookupFailure | None:
    """An open branch PR, a clean absence (None), or a lookup failure.

    REST (its own rate bucket), with `--method GET -f` so gh percent-encodes the
    branch; `head` is `owner:branch`, so only same-repo heads match.
    """
    owner = repo.partition("/")[0]
    for attempt in range(1, PR_LOOKUP_ATTEMPTS + 1):
        try:
            p = sh(
                [
                    "gh",
                    "api",
                    f"repos/{repo}/pulls",
                    "--method",
                    "GET",
                    "-f",
                    "state=open",
                    "-F",
                    "per_page=1",
                    "-f",
                    f"head={owner}:{branch}",
                    "--jq",
                    ".[0].number // empty",
                ],
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = PRLookupFailure(
                f"PR lookup failed for {repo}@{branch}: gh could not run: {type(exc).__name__}"
            )
            if (
                isinstance(exc, subprocess.TimeoutExpired)
                and attempt < PR_LOOKUP_ATTEMPTS
            ):
                time.sleep(PR_LOOKUP_RETRY_SECONDS * (2 ** (attempt - 1)))
                continue
            return failure
        if p.returncode == 0:
            num = p.stdout.strip()
            if not num:
                return None
            if num.isdigit():
                return int(num)
            return PRLookupFailure(
                f"PR lookup returned an invalid PR number for {repo}@{branch}"
            )
        error = _pr_lookup_error(repo, branch, p)
        log.warning("%s (attempt %s/%s)", error[:200], attempt, PR_LOOKUP_ATTEMPTS)
        auth_fault = gh_auth_fault(p)
        if auth_fault or gh_retryable(p):
            if attempt == PR_LOOKUP_ATTEMPTS:
                return PRLookupFailure(error, auth_fault=auth_fault)
            # Each gh call fetches a fresh per-job token, so a retry *is* the
            # core's credential refresh.
            time.sleep(PR_LOOKUP_RETRY_SECONDS * (2 ** (attempt - 1)))
            continue
        return PRLookupFailure(error)
    return PRLookupFailure(f"PR lookup did not run for {repo}@{branch}")


def implement_pr_for_branch(repo: str, branch: str, env=None):
    """Poll indexing only after a clean absence; never nest error retries."""
    for attempt in range(PR_INDEXING_ATTEMPTS):
        result = pr_for_branch(repo, branch, env=env)
        if result is not None:
            return result
        if attempt + 1 < PR_INDEXING_ATTEMPTS:
            time.sleep(PR_INDEXING_RETRY_SECONDS * 2**attempt)
    return None


def pr_refs(repo: str, pr: int, env: dict | None = None) -> dict | None:
    """A PR's refs, head SHA, repository, draft flag and state (None on failure)."""
    # gh's GraphQL projection may return nameWithOwner="" for App-authored
    # PRs. REST supplies the actual head repository without inferring it from
    # the target: a fork must still fail the caller's same-repository check.
    p = sh(["gh", "api", f"repos/{repo}/pulls/{pr}"], env=env)
    if p.returncode != 0:
        return None
    try:
        d = json.loads(p.stdout or "{}")
        head, base = d.get("head") or {}, d.get("base") or {}
        head_repo = head.get("repo") or {}
        return {
            "branch": head.get("ref") or "",
            "base": base.get("ref") or "",
            "head_repo": head_repo.get("full_name") or "",
            "sha": head.get("sha") or "",
            "draft": bool(d.get("draft")),
            "state": str(d.get("state") or "").lower(),
        }
    except (ValueError, AttributeError, TypeError):
        return None


@dataclasses.dataclass(frozen=True)
class ImplementBranchPublication:
    """One branch/PR observation for implement's terminal paths."""

    verification: PublicationVerification
    pr: int | None = None
    lookup_error: str = ""
    lookup_auth_fault: bool = False

    def reason(self, detail: str = "") -> str:
        extra = bounded_diagnostic(detail or self.lookup_error)
        return self.verification.reason() + (
            f"; publication_detail={extra}" if extra else ""
        )


def inspect_implement_branch_publication(
    repo: str,
    branch: str,
    wt: pathlib.Path,
    *,
    pre_run_sha: str,
    env: dict | None = None,
    wait_for_pr_index: bool = True,
    verification: PublicationVerification | None = None,
    known_pr: int | None = None,
) -> ImplementBranchPublication:
    """Resolve one implement branch's remote proof and open-PR state together.
    `known_pr` is a PR the verifier already proved (5e418e2): no second read."""
    if verification is None:
        verification = verify_branch_publication(
            repo, branch, wt, pre_run_sha=pre_run_sha, env=env, resolve_pr=False
        )
    if isinstance(known_pr, int) and known_pr > 0:
        return ImplementBranchPublication(
            dataclasses.replace(verification, pr=known_pr, pr_state="present"),
            pr=known_pr,
        )
    lookup = (
        implement_pr_for_branch(repo, branch, env=env)
        if wait_for_pr_index
        else pr_for_branch(repo, branch, env=env)
    )
    if isinstance(lookup, int):
        return ImplementBranchPublication(
            dataclasses.replace(verification, pr=lookup, pr_state="present"), pr=lookup
        )
    if lookup is None:
        return ImplementBranchPublication(
            dataclasses.replace(verification, pr_state="absent")
        )
    return ImplementBranchPublication(
        dataclasses.replace(verification, pr_state="unknown"),
        lookup_error=lookup.error,
        lookup_auth_fault=lookup.auth_fault,
    )


def create_draft_pr(
    repo: str,
    issue: int,
    branch: str,
    env: dict | None = None,
    *,
    base: str | None = None,
    label: str | None = None,
    work_in_progress: bool = False,
    timeout_type: str = "",
    title: str | None = None,
    body: str | None = None,
    repair_note: str = "",
) -> int | PRLookupFailure:
    """Create the one recovery draft after a clean, proven no-PR lookup.

    `gh pr create` rejects an existing PR atomically; a lost race is resolved by
    re-reading, and an unverifiable re-read stays a failure, never absence.
    A draft the runner opens itself carries the issue's title and gets its
    repair details as one marked PR comment (`repair_note` overrides them).
    """
    is_wip = work_in_progress or timeout_type == "wall_clock"
    note = ""  # repair details: a PR comment, never the title (operator, C-entry)
    if title and body and not is_wip:
        pass  # The pre-publication gate supplies the reviewed PR description.
    else:
        # A runner-opened draft keeps the issue's own name, like any other PR;
        # "Autop recovery for #N" hid what the PR does in every list view.
        title = standard_pr_title(repo, issue, env=env)
        if timeout_type == "wall_clock":
            # The plane posts the timeout hand-off comment (elapsed time, commit
            # count, worktree notice); a second runner comment would repeat it.
            body = f"Closes #{issue}\n\n<!-- autop:timeout-wip -->"
        elif work_in_progress:
            body = f"Closes #{issue}\n\n<!-- autop:pytest-timeout-wip -->"
            note = (
                "Work in progress preserved by the runner after the pytest "
                "gate exceeded its reserved budget. This draft is intentionally "
                "not ready for review; rerun the required gates before marking "
                "it ready."
            )
        else:
            body = f"Closes #{issue}\n\n<!-- autop:publication-recovery -->"
            note = repair_note or (
                f"The run's commits reached `{branch}` but no pull request was "
                "open, so the runner opened this draft during publication "
                "recovery. Pre-PR review did not approve this description."
            )
    try:
        created = sh(
            [
                "gh",
                "pr",
                "create",
                "--draft",
                *(["--label", label] if label else []),
                "--repo",
                repo,
                "--head",
                branch,
                *(["--base", base] if base else []),
                "--title",
                title,
                "--body",
                body,
            ],
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PRLookupFailure(
            f"PR recovery creation failed for {repo}@{branch}: gh could not run: "
            f"{type(exc).__name__}"
        )
    if created.returncode != 0:
        if "already exists" in f"{created.stdout} {created.stderr}".lower():
            existing = pr_for_branch(repo, branch, env=env)
            if is_wip and isinstance(existing, int):
                refs = pr_refs(repo, existing, env=env)
                if not (
                    refs
                    and refs["state"] == "open"
                    and refs["draft"]
                    and refs["branch"] == branch
                    and refs["head_repo"] == repo
                ):
                    return PRLookupFailure(
                        "concurrent PR is not a verified open WIP draft"
                    )
            if isinstance(existing, int | PRLookupFailure):
                return existing
        error = _pr_lookup_error(repo, branch, created).replace(
            "PR lookup failed", "PR recovery creation failed", 1
        )
        return PRLookupFailure(error, auth_fault=gh_auth_fault(created))
    match = _PR_CREATE_URL.search(created.stdout or "")
    if match is None:
        return PRLookupFailure(
            f"PR recovery creation returned no pull URL for {repo}@{branch}"
        )
    pr = int(match.group(1))
    if note:
        _post_repair_note(repo, pr, note, env=env)
    return pr


# Bounded like GitHub's own title limit; the issue title is human input.
_TITLE_MAX = 256
REPAIR_MARKER = "<!-- autop:repair-note -->"


def standard_pr_title(repo: str, issue: int, env: dict | None = None) -> str:
    """The issue's own title for a draft the runner opens without the coder's
    reviewed description. An unreadable issue falls back to a neutral name
    that still says what the PR is for, never to a "recovery" label."""
    try:
        read = sh(
            [
                "gh",
                "issue",
                "view",
                str(issue),
                "--repo",
                repo,
                "--json",
                "title",
                "--jq",
                ".title",
            ],
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        read = None
    title = (
        " ".join((read.stdout or "").split()) if read and not read.returncode else ""
    )
    return title[:_TITLE_MAX] if title else f"Resolve #{issue}"


def _post_repair_note(repo: str, pr: int, note: str, env: dict | None) -> None:
    """Best effort: the draft already exists and is the publication fact; a
    missing note must not turn a proven publication into a failure. The plane
    ignores the Coder App's own comments, so the note never becomes feedback."""
    body = f"{REPAIR_MARKER}\n**Autop repair:** {note}"
    try:
        posted = sh(
            ["gh", "pr", "comment", str(pr), "--repo", repo, "--body", body], env=env
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("repair note for %s#%s: gh could not run: %s", repo, pr, exc)
        return
    if posted.returncode != 0:
        log.warning(
            "repair note for %s#%s not posted: %s",
            repo,
            pr,
            bounded_diagnostic(posted.stderr or ""),
        )


# ── outcome transforms ───────────────────────────────────────────────────────

# A reason starting with one of these is the verifier's own evidence: it must
# survive the short terminal note unprefixed (worktree and remote-ref facts).
_VERIFIER_STATES = (
    "published",
    "unchanged",
    "unpublished_work",
    "publication_check_failed",
    # Internal receiver diagnostic; it travels under the existing
    # `publication_check_failed` wire subtype.
    "branch_switched",
    AUTH_FAILED,
    CREDENTIAL_INVALID,
)


def publication_failure(
    outcome, repo: str, pr: int | None, saved: str | None = None, detail: str = ""
) -> RunOutcome:
    """An otherwise successful run whose publication failed is a failure."""
    outcome = _as_outcome(outcome)
    if any(detail.startswith(f"{s}:") for s in _VERIFIER_STATES):
        message = detail
    elif detail:
        message = f"PR publication failed for the successful run in {repo} — {detail}"
    elif pr is not None:
        message = (
            f"PR #{pr} was opened but could not be published ready for review in {repo}"
        )
    else:
        message = f"No PR could be found for the successful run in {repo}"
    if saved:
        message += f" — unpublished work preserved on `{saved}` (unverified, no PR)"
    return dataclasses.replace(
        outcome, ok=False, result=message, subtype="publication_failed"
    )


def publication_auth_failure(
    outcome, repo: str, branch: str, detail: str
) -> RunOutcome:
    """Exhausted publication credentials: an actionable hand-off, not an agent
    failure — a later dispatch can publish the preserved branch."""
    outcome = _as_outcome(outcome)
    message = (
        f"PR publication authentication failed for the successful run in {repo} "
        f"— {detail} — refresh credentials and republish branch `{branch}`"
    )
    if any(detail.startswith(f"{s}:") for s in _VERIFIER_STATES):
        message = (
            f"{detail} — PR publication authentication failed; refresh credentials "
            f"and republish branch `{branch}`"
        )
    return dataclasses.replace(
        outcome, ok=False, result=message, subtype="publication_auth_failed"
    )
