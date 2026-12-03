"""No-agent exact-SHA recovery of a kept implement checkout (protocol 4).

Ported from dispatcher.py @5885ecf (#464) `retry_preserved_credential_publication`
and the `credential_recovery_sha` branch of `implement` that calls it; design
D78. An implement whose publication failed only because the job's credential
was refused (`credential_invalid`, or `publication_check_auth_failed`) kept
its worktree at a known commit. Re-running the agent would spend a whole
coding session to reproduce work that already exists — and could overwrite it.
So once the credential is healthy the plane queues `implement` again with
`packet.recover = {"sha", "branch"}`, addressed to the runner that holds the
checkout (`packet.runner_id`), and this module republishes exactly that
commit: never an agent, never a force push.

Every mutable fact is re-checked under the repository lock, as the core did:

* the tree is clean (`git status --porcelain` empty) and HEAD is the SHA;
* the remote branch is proven absent (`ls-remote --exit-code` rc 2) — or it
  already *is* that SHA, which is success without a push;
* then `git push origin <sha>:refs/heads/<branch>` (an exact, non-force
  refspec that can create the branch and nothing else) and the same remote
  proof after it.

The draft PR is then found or opened through the same lookup-then-create
calls the implement publication recovery uses (`publication_push.
recover_confirmed_absent`'s tail). Anything else — a dirty or moved tree, a
diverged or unreadable remote, a failed push — is refused, effect-free where
nothing was pushed, as `recovery: "exact_sha_refused"` with a bounded,
redacted reason; the plane hands it to a human (`implement-worktree-recovery`)
and never falls back to a fresh agent run. A refusal by the credential broker
reports the credential cause instead, so the plane keeps the recovery pending
behind the credential incident rather than escalating it.

Autop adaptations: the core recorded the failure and SHA in its own job
record and re-read it; here the SHA is plane-authoritative (the attempt's
`publication_expected_sha`, carried in the packet), so a later agent on the
same machine cannot forge it. `session.abort` is checked before the push and
before the PR is opened (a cancelled job or a lost lease publishes nothing).
"""

from __future__ import annotations

import logging
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

from autop_runner.executor import credential_check, gitops, publication
from autop_runner.executor.diagnostics import bounded_diagnostic
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.remote_proof import observe_remote_branch
from autop_runner.worker import Outcome

log = logging.getLogger("autop.runner.implement")

REFUSED = "exact_sha_refused"
PUBLISHED = "exact_sha_published"
REASON_MAX = 500


class _Refused(Exception):
    """One fail-closed refusal; `pushed` is whether GitHub already changed."""

    def __init__(self, reason: str, *, pushed: bool = False):
        super().__init__(reason)
        self.pushed = pushed


class _Cancelled(Exception):
    """The job was cancelled or its lease lost before the push."""


class _Credential(Exception):
    """The broker refused the job's credential: not a refusal of the state."""

    def __init__(self, detail: str, *, pushed: bool = False):
        super().__init__(detail)
        self.pushed = pushed


def requested(packet: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The plane's `recover` instruction, or None for an ordinary implement.
    Any present value — even a malformed one — means "never run the agent":
    `run` refuses what it cannot validate."""
    recover = packet.get("recover")
    if recover is None:
        return None
    return recover if isinstance(recover, Mapping) else {}


def invalid(recover: Mapping[str, Any] | None, branch: str) -> Outcome | None:
    """The refusal for an instruction this runner cannot act on, checked
    before any worktree is touched; None when it is valid (or absent)."""
    if recover is None:
        return None
    sha = publication.publication_sha(str(recover.get("sha") or ""))
    if len(sha) != 40:
        return refused(branch, "the recovery SHA is not a 40-hex commit id")
    if str(recover.get("branch") or "") != branch:
        return refused(branch, "the recovery branch is not this issue's branch")
    return None


def refused(branch: str, reason: str, *, pushed: bool = False) -> Outcome:
    """The typed refusal the plane settles as one hand-off."""
    text = bounded_diagnostic(reason, REASON_MAX)
    log.warning("exact-SHA recovery refused for %s: %s", branch, text)
    return Outcome(
        "failed",
        {
            "note": f"exact-SHA recovery refused: {text}"[:240],
            "recovery": REFUSED,
            "reason": text,
            "branch": branch,
        },
        effect_free=not pushed,
    )


def _cancelled(branch: str) -> Outcome:
    run = RunOutcome(False, "cancelled before exact-SHA recovery", subtype="cancelled")
    return Outcome("failed", {"run": run.to_wire(), "branch": branch})


def _credential(branch: str, detail: str, *, pushed: bool) -> Outcome:
    """The same report shape as the preflight's (`credential_check.preflight`),
    so the plane refunds the attempt and keeps the recovery pending."""
    return Outcome(
        "failed",
        {
            "note": f"{credential_check.CREDENTIAL_INVALID}: {detail}"[:240],
            "branch": branch,
            **credential_check.facts(credential_check.CREDENTIAL_INVALID, detail),
        },
        effect_free=not pushed,
    )


def _observe(repo: str, repo_dir: pathlib.Path, branch: str, env, *, pushed: bool):
    observed = observe_remote_branch(repo_dir, branch, env=env, repo=repo)
    if observed.credential_invalid:
        raise _Credential(observed.detail or "remote read refused", pushed=pushed)
    return observed


def _republish(
    repo: str,
    repo_dir: pathlib.Path,
    branch: str,
    wt: pathlib.Path,
    sha: str,
    env: dict,
    abort,
) -> bool:
    """The core's `retry_preserved_credential_publication`, raising instead of
    returning False so the reason reaches the operator. True when this call
    pushed; False when the remote already held exactly `sha`."""
    with gitops.repo_lock(repo_dir):
        try:
            status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
            current = publication.publication_sha(gitops.head_sha(wt, env=env))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise _Refused(f"worktree unreadable: {type(exc).__name__}") from exc
        if status.returncode:
            raise _Refused(
                "worktree status unreadable: "
                + bounded_diagnostic(status.stderr or status.stdout or "")
            )
        if status.stdout.strip():
            raise _Refused("worktree has uncommitted changes")
        if current != sha:
            raise _Refused(f"worktree HEAD {current or 'unreadable'} is not {sha}")
        observed = _observe(repo, repo_dir, branch, env, pushed=False)
        if observed.state == "present":
            if publication.publication_sha(observed.sha) == sha:
                return False  # already published: the proof is the remote itself
            raise _Refused(
                f"remote {branch} is at {observed.sha or 'an unreadable commit'}, "
                f"not {sha}"
            )
        if observed.state != "absent":
            raise _Refused(
                f"remote {branch} could not be read"
                + (f": {observed.detail}" if observed.detail else "")
            )
        if abort.is_set():
            raise _Cancelled
        since = credential_check.mark(env)
        try:
            pushed = gitops.sh(
                # Exact and non-force: creates `branch` at `sha` or fails; a
                # branch someone created meanwhile is rejected by git itself.
                ["git", "push", "origin", f"{sha}:refs/heads/{branch}"],
                cwd=str(wt),
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise _Refused(f"git push could not run: {type(exc).__name__}") from exc
        if pushed.returncode:
            refusal = credential_check.refusal_since(env, since)
            if refusal is not None and refusal.kind == "credential":
                raise _Credential(credential_check.refusal_detail(refusal))
            # A rejected push changed nothing (git pushes all or nothing).
            raise _Refused(
                f"git push rc={pushed.returncode}: "
                + bounded_diagnostic(pushed.stderr or pushed.stdout or "")
            )
        observed = _observe(repo, repo_dir, branch, env, pushed=True)
        if (
            observed.state != "present"
            or publication.publication_sha(observed.sha) != sha
        ):
            raise _Refused(
                f"pushed {sha} but remote {branch} shows "
                f"{observed.sha or observed.state}",
                pushed=True,
            )
        return True


def run(
    session: Any,
    *,
    recover: Mapping[str, Any],
    repo: str,
    repo_dir: pathlib.Path,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    env: dict,
    base: str | None,
    label: str,
) -> Outcome:
    """Republish the kept commit and find or open its draft PR — or refuse.
    The caller has already passed the credential preflight and proven the
    branch is this runner's (`implement._inherited_branch`)."""
    bad = invalid(recover, branch)
    if bad is not None:
        return bad
    sha = publication.publication_sha(str(recover.get("sha") or ""))
    if session.abort.is_set():
        return _cancelled(branch)
    from autop_runner.executor import implementation_hold

    held = implementation_hold.check(repo, issue, env)
    if session.abort.is_set():
        return _cancelled(branch)
    if held:
        return Outcome(
            "failed",
            {
                "run": RunOutcome(
                    False, held, subtype="implementation_blocked"
                ).to_wire(cap=0),
                "branch": branch,
                "worktree_path": str(wt)[:500],
            },
            effect_free=True,
        )
    pushed = False
    try:
        pushed = _republish(repo, repo_dir, branch, wt, sha, env, session.abort)
    except _Cancelled:
        return _cancelled(branch)
    except _Credential as exc:
        return _credential(branch, str(exc), pushed=exc.pushed)
    except _Refused as exc:
        return refused(branch, str(exc), pushed=exc.pushed)
    if hasattr(session, "emit"):
        session.emit(
            "log",
            line=f"exact-SHA recovery: {branch} at {sha[:12]}"
            + (" pushed" if pushed else " already on the remote"),
        )
    if session.abort.is_set():
        return _cancelled(branch)
    pr = publication.implement_pr_for_branch(repo, branch, env=env)
    if pr is None:
        pr = publication.create_draft_pr(
            repo,
            issue,
            branch,
            env=env,
            base=base,
            label=label,
            repair_note=(
                f"exact-SHA credential recovery republished `{branch}` at "
                f"{sha} from the runner's kept checkout without running an "
                "agent, then opened this draft. Pre-PR review did not approve "
                "this description."
            ),
        )
    if isinstance(pr, publication.PRLookupFailure):
        # The commit is published and proven; only the PR is missing. Not
        # effect-free, and the plane still hands it to a human (no agent).
        return refused(
            branch, f"published {sha} but no draft PR: {pr.error}", pushed=True
        )
    outcome = RunOutcome(
        True,
        f"exact-SHA recovery published `{branch}` at {sha} and "
        f"{'opened' if pushed else 'found'} draft PR #{pr}",
        pushed=True,
        pr=str(pr),
        pushed_sha=sha,
        publication_branch=branch,
        publication_expected_sha=sha,
        publication_observed_sha=sha,
        publication_remote_branch_state="present",
        publication_pr_state="present",
        publication_verifier_attempted=True,
    )
    return Outcome(
        "succeeded",
        {
            "run": outcome.to_wire(),
            "pr": pr,
            "branch": branch,
            "head_sha": sha,
            "recovery": PUBLISHED,
            # The plane's ownership ledger (D39): this head is still ours.
            "branch_owner": "runner",
            "branch_head": sha,
            "worktree_path": str(wt)[:500],
        },
    )
