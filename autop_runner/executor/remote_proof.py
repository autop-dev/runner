"""Read-only observations that prove (or fail to prove) a publication.

Ported from dispatcher.py @5e418e2 (#417): `RemoteBranchObservation` /
`_observe_publication_remote_branch`, and `PRHeadResolution` /
`_resolve_pr_review_head` with its reply classification; @fb0ed26 (#439):
the auth retry and `_observe_publication_api_branch`, the positive-only
branch-ref fallback; @f597b8d (#469): an invalid credential named as such.

Three answers, never two: a branch is *present* at a validated SHA, proven
*absent* (`ls-remote --exit-code` rc 2, nothing else), or the read *failed*.
The last must never be reported as "unpublished": a transport blip, a GitHub
outage, or a per-job token the broker refused (a stale lease) says nothing
about whether the work reached GitHub.

Both reads run under the job environment, so they authenticate as the Coder
App for this repository through the per-job broker; they mutate nothing.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import re
import subprocess
import time
import urllib.parse

from autop_runner.executor import credential_check
from autop_runner.executor.diagnostics import (
    bounded_diagnostic,
    gh_auth_fault,
    gh_retryable,
)
from autop_runner.executor.gitops import sh

log = logging.getLogger("autop.runner.publication")

# The core reads both with its PR-lookup budget (`config.PR_LOOKUP_*`); same
# values as `publication.PR_LOOKUP_*`.
LOOKUP_ATTEMPTS = 3
LOOKUP_RETRY_SECONDS = 30.0
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.IGNORECASE)
_PR_HEAD_NOT_FOUND = re.compile(
    r"(?:\b404\b|not found|could not resolve to a pull request|unknown pull request)",
    re.IGNORECASE,
)


def _backoff(reason: str, attempt: int) -> None:
    log.warning("%s (attempt %s/%s)", reason[:240], attempt, LOOKUP_ATTEMPTS)
    time.sleep(LOOKUP_RETRY_SECONDS * (2 ** (attempt - 1)))


@dataclasses.dataclass(frozen=True)
class RemoteBranchObservation:
    """One bounded authoritative remote-ref observation."""

    state: str  # present | absent | query_failed
    sha: str = ""
    detail: str = ""
    # fb0ed26 (#439): an authentication fault the proof could not resolve. A
    # `present` observation carries it too when only the API fallback answered:
    # that evidence may prove the expected SHA, never anything else.
    auth_fault: bool = False
    # f597b8d (#469), Autop: the broker refused the job's credential.
    credential_invalid: bool = False
    via_api: bool = False


def observe_remote_branch(
    repo_dir: pathlib.Path,
    branch: str,
    env: dict | None = None,
    *,
    repo: str = "",
) -> RemoteBranchObservation:
    """Read one remote branch with bounded retry and explicit absence proof.

    fb0ed26 (#439): an authentication fault gets exactly one more read, then
    GitHub's branch-ref API as positive-only fallback (`repo` names it; none
    without). The core forced a credential refresh before that read; here
    every git call already asks the broker for a fresh per-job token, so the
    immediate retry *is* the refresh. A broker refusal is classified at once,
    without retry (credential_check): a credential refusal is
    `credential_invalid`; a fenced one is only a failed read — the session is
    already lost and reports nothing.
    """
    last_detail = ""
    attempts = max(1, LOOKUP_ATTEMPTS)
    auth_retried = False
    attempt = 0
    while True:
        attempt += 1
        since = credential_check.mark(env)
        auth = False
        try:
            result = sh(
                [
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "--heads",
                    "origin",
                    f"refs/heads/{branch}",
                ],
                cwd=str(repo_dir),
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_detail = (
                f"remote query for {branch} could not run: {type(exc).__name__}"
            )
        else:
            if result.returncode == 2:
                return RemoteBranchObservation("absent")
            if result.returncode == 0:
                fields = (result.stdout or "").split()
                if len(fields) == 2 and _SHA.fullmatch(fields[0]):
                    return RemoteBranchObservation("present", fields[0].lower())
                last_detail = (
                    f"remote query for {branch} returned malformed branch evidence"
                )
            else:
                detail = bounded_diagnostic(
                    result.stderr or result.stdout or "git returned no diagnostic"
                )
                last_detail = (
                    f"remote query for {branch} rc={result.returncode}: {detail}"
                )
                refusal = credential_check.refusal_since(env, since)
                if refusal is not None and refusal.kind in {"credential", "fenced"}:
                    return RemoteBranchObservation(
                        "query_failed",
                        detail=f"{last_detail}; {credential_check.refusal_detail(refusal)}",
                        auth_fault=refusal.kind == "credential",
                        credential_invalid=refusal.kind == "credential",
                    )
                # A plane outage behind the helper is transient, not auth.
                auth = refusal is None and gh_auth_fault(result)
        if auth and not auth_retried:
            auth_retried = True
            log.warning(
                "publication verification: remote authentication failed for %s; "
                "retrying once with a fresh per-job credential",
                branch,
            )
            continue
        # An auth retry is a two-query operation: whatever the second read
        # says, do not turn the proof into a longer nested retry window.
        if auth_retried:
            return _api_fallback(repo, branch, env, last_detail)
        if attempt < attempts:
            _backoff(f"publication verification: {last_detail}", attempt)
            continue
        return RemoteBranchObservation(
            "query_failed",
            detail=(
                f"{last_detail or f'remote query for {branch} did not run'} after "
                f"{attempts} attempts"
            ),
        )


def _api_fallback(
    repo: str, branch: str, env: dict | None, git_detail: str
) -> RemoteBranchObservation:
    """fb0ed26: after an unresolved git auth fault, the branch-ref API may
    still prove publication — and only that (`auth_fault` stays set)."""
    fallback = (
        observe_api_branch(repo, branch, env)
        if repo
        else RemoteBranchObservation("query_failed")
    )
    if fallback.state == "present":
        return dataclasses.replace(fallback, auth_fault=True, via_api=True)
    return RemoteBranchObservation(
        "query_failed",
        detail="; ".join(v for v in (git_detail, fallback.detail) if v),
        auth_fault=True,
        credential_invalid=fallback.credential_invalid,
    )


def observe_api_branch(
    repo: str, branch: str, env: dict | None = None
) -> RemoteBranchObservation:
    """`_observe_publication_api_branch` (fb0ed26): GitHub's branch-ref API
    as a positive publication fallback. Never `absent`: a missing, malformed
    or failed read proves nothing about the branch."""
    encoded = urllib.parse.quote(branch, safe="")
    since = credential_check.mark(env)
    try:
        result = sh(
            [
                "gh",
                "api",
                f"repos/{repo}/git/ref/heads/{encoded}",
                "--method",
                "GET",
                "--jq",
                ".object.sha",
            ],
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return RemoteBranchObservation(
            "query_failed",
            detail=f"GitHub branch-ref query for {branch} could not run: "
            f"{type(exc).__name__}",
        )
    if result.returncode == 0:
        sha = (result.stdout or "").strip()
        if _SHA.fullmatch(sha):
            return RemoteBranchObservation("present", sha.lower())
        return RemoteBranchObservation(
            "query_failed",
            detail=f"GitHub branch-ref query for {branch} returned malformed evidence",
        )
    detail = bounded_diagnostic(
        result.stderr or result.stdout or "gh returned no diagnostic"
    )
    refusal = credential_check.refusal_since(env, since)
    return RemoteBranchObservation(
        "query_failed",
        detail=f"GitHub branch-ref query for {branch} rc={result.returncode}: {detail}",
        auth_fault=gh_auth_fault(result) or refusal is not None,
        credential_invalid=refusal is not None and refusal.kind == "credential",
    )


@dataclasses.dataclass(frozen=True)
class PRHeadResolution:
    """A PR head lookup that separates transient lag from a terminal PR.

    Only `transient` may be retried by a caller; `reason` is bounded."""

    sha: str = ""
    state: str = "resolved"  # resolved | transient | terminal
    reason: str = ""
    confirmed_gone: bool = False


def _pr_head_answer(repo: str, pr: int, p) -> PRHeadResolution | str:
    """One PR REST reply → a final resolution, or the reason to read again."""
    if p.returncode != 0:
        detail = bounded_diagnostic(p.stderr or p.stdout or "gh returned no diagnostic")
        reason = f"PR #{pr} head lookup in {repo} rc={p.returncode}: {detail}"
        if _PR_HEAD_NOT_FOUND.search(f"{p.stderr or ''}\n{p.stdout or ''}"):
            return PRHeadResolution(
                "", "terminal", f"PR #{pr} no longer exists or is inaccessible"
            )
        if not gh_retryable(p):
            return PRHeadResolution("", "terminal", reason)
        return reason
    try:
        payload = json.loads(p.stdout or "{}")
    except ValueError:
        return f"PR #{pr} head lookup returned invalid JSON"
    invalid = f"PR #{pr} head lookup returned an invalid response"
    if not isinstance(payload, dict):
        return invalid
    state = payload.get("state")
    state = state.strip().lower() if isinstance(state, str) else ""
    if state not in {"open", "closed"}:
        return f"PR #{pr} head lookup returned no valid state"
    if state != "open":
        condition = "merged" if payload.get("merged") is True else state
        return PRHeadResolution("", "terminal", f"PR #{pr} is {condition}", True)
    head = payload.get("head")
    if not isinstance(head, dict) or "repo" not in head:
        return invalid
    ref = head.get("ref")
    if not isinstance(ref, str):
        return invalid
    if not ref.strip():
        return PRHeadResolution(
            "", "terminal", f"PR #{pr} head branch was deleted", True
        )
    if head["repo"] is None:
        return PRHeadResolution(
            "", "terminal", f"PR #{pr} head repository was deleted", True
        )
    if not isinstance(head["repo"], dict):
        return invalid
    sha = head.get("sha").strip() if isinstance(head.get("sha"), str) else ""
    if _SHA.fullmatch(sha):
        return PRHeadResolution(sha.lower())
    return f"PR #{pr} head SHA unavailable (possible replication lag)"


def resolve_pr_head(repo: str, pr: int, env: dict | None = None) -> PRHeadResolution:
    """The PR REST resource's head with a short bounded retry. Authoritative
    for this PR, unlike a branch lookup that can race a force-push; webhooks
    can arrive before a new head replicates, hence the retry."""
    reason = ""
    for attempt in range(1, LOOKUP_ATTEMPTS + 1):
        try:
            p = sh(
                ["gh", "api", f"repos/{repo}/pulls/{pr}", "--method", "GET"], env=env
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            answer = (
                f"PR #{pr} head lookup in {repo} could not run: {type(exc).__name__}"
            )
        else:
            answer = _pr_head_answer(repo, pr, p)
        if isinstance(answer, PRHeadResolution):
            return answer
        reason = answer
        if attempt < LOOKUP_ATTEMPTS:
            _backoff(reason, attempt)
    return PRHeadResolution(
        "",
        "transient",
        f"{reason or f'PR #{pr} head lookup did not run'} after "
        f"{LOOKUP_ATTEMPTS} attempts",
    )
