"""Implement recovery after a run: session resume, timeout hand-offs.

Ported from dispatcher.py @48839d0: `_resume_implement_session` (6821),
`_recover_pytest_gate_timeout` (6575), the runner half of
`_publish_implement_timeout` (6666), and their helpers `_reusable_draft_for_branch`
/ `_publishable_commit_count` / `_publish_existing_commits` (6142-6305),
`_remote_branch_ahead_state` and the pushed-branch proofs (3995-4160),
`_branch_pr_heads` (2100).

Split (D39): the plane owns the counters these read — the resume budget
(`packet.resume`), the consecutive-timeout attempt (`packet.timeout_attempt`) —
and the hand-offs they end in: the needs-human escalation, the Blocked card
move, the timeout artifact and the timeout-publication comment (all plane
actions, D31). The runner does what needs the clone and the Coder identity:
resume the same Claude session with the remaining budget, push the agent's
existing commits, and open the draft PR a timeout leaves behind, never
manufacturing a commit or touching a human-owned PR.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import re
from typing import Any

from autop_runner import gitenv
from autop_runner.executor import (
    gitops,
    implementation_hold,
    publication,
    publication_push,
)
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.outcome import RunOutcome, timeout_elapsed_seconds
from autop_runner.executor.prompts import SOLO_IMPLEMENT_DESCRIPTION
from autop_runner.executor.routing import (
    AgentConfig,
    allowed_tools,
    disallowed_tools,
    reclassified,
)
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.forge import calls as forge

log = logging.getLogger("autop.runner.implement_recovery")

# The core's config.IMPLEMENT_RESUME_MAX_TURNS / _MAX_ATTEMPTS defaults; the
# plane ships the remaining budget per job.
RESUME_MAX_TURNS = 120
RESUME_MAX_ATTEMPTS = 2


TIMEOUT_PUBLISHED = "published"


TIMEOUT_NOTHING = "nothing"


TIMEOUT_REFUSED = "refused"


TIMEOUT_FAILED = "failed"


REMOTE_AHEAD = "ahead"


REMOTE_ABSENT = "absent"


REMOTE_BEHIND = "behind"


REMOTE_MISSING_HEAD = "missing_head"


REMOTE_UNKNOWN = "unknown"


def branch_pr_heads(
    repo: str, branch: str, state: str, env: dict | None = None
) -> set[str] | None:
    """Return PR head SHAs for ``branch`` in ``state``; ``None`` is unknown.

    The stale-worktree decision is destructive, so a failed GitHub query must
    not be confused with an empty listing. The normal publication lookup has
    retries and deliberately raises on failure; this preflight is different:
    uncertainty simply retains the existing attempt for a human or later run.
    """
    try:
        p = forge.pr_heads_for_branch(repo, branch, state, env=env)
    except OSError as e:
        log.warning(f"worktree: {state} PR lookup failed for {repo}@{branch}: {e!r}")
        return None
    if p.returncode or p.stderr.strip():
        log.warning(
            f"worktree: {state} PR lookup failed for {repo}@{branch} "
            f"rc={p.returncode}: {p.stderr[:200]}"
        )
        return None
    result = p.stdout.strip()
    if not result:
        return set()
    heads = {line.strip().lower() for line in result.splitlines() if line.strip()}
    if not heads or any(
        not re.fullmatch(r"[0-9a-fA-F]{40,64}", head) for head in heads
    ):
        log.warning(
            f"worktree: malformed {state} PR lookup for {repo}@{branch}: {result[:200]}"
        )
        return None
    return heads


def remote_branch_ahead_state(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    branch: str,
    *,
    env: dict | None = None,
    require_worktree_head: bool = False,
) -> str:
    """Run the same proof, but say *why* it did not succeed.

    Every historical caller wants only the boolean; the timeout watchdog also
    has to tell an empty branch apart from a proof it could not run.
    """
    remote = gitops.sh(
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
    if remote.returncode != 0:
        # `--exit-code` returns 2 for an ordinary missing branch. Do not turn
        # normal first-run setup into an alarming operator log.
        if remote.returncode != 2:
            log.warning(
                f"publication recovery: cannot inspect remote {branch}; skip self-open"
            )
            return REMOTE_UNKNOWN
        return REMOTE_ABSENT
    base = gitops.worktree_base(wt, repo_dir, env=env)
    fetched = gitops.sh(
        [
            "git",
            "fetch",
            "origin",
            f"refs/heads/{base}:refs/remotes/origin/{base}",
            f"refs/heads/{branch}:refs/remotes/origin/{branch}",
        ],
        cwd=str(repo_dir),
        env=env,
    )
    if fetched.returncode != 0:
        log.warning(f"publication recovery: fetch failed for {branch}; skip self-open")
        return REMOTE_UNKNOWN
    if require_worktree_head:
        contains_head = gitops.sh(
            [
                "git",
                "merge-base",
                "--is-ancestor",
                "HEAD",
                f"origin/{branch}",
            ],
            cwd=str(wt),
            env=env,
        )
        if contains_head.returncode != 0:
            # A clean worktree can still contain a local-only final commit.
            # Publishing in that state would strand it when the worktree is
            # reaped, so require the fetched remote branch to contain HEAD.
            return REMOTE_MISSING_HEAD
    ahead = gitops.sh(
        ["git", "rev-list", "--count", f"origin/{base}..origin/{branch}"],
        cwd=str(repo_dir),
        env=env,
    )
    if ahead.returncode != 0:
        return REMOTE_UNKNOWN
    try:
        count = int(ahead.stdout.strip() or "0")
    except ValueError:
        return REMOTE_UNKNOWN
    return REMOTE_AHEAD if count > 0 else REMOTE_BEHIND


def pushed_branch_is_ahead(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    branch: str,
    *,
    env: dict | None = None,
) -> bool:
    """Whether a remote orphan branch has commits beyond its configured base.

    This deliberately ignores local worktree cleanliness: dirty residue makes
    automatic publication unsafe, but it makes starting a replacement agent
    even less safe when the prior run already pushed durable commits.
    """
    if not (wt / ".git").exists() or not (repo_dir / ".git").exists():
        return False
    with gitops.repo_lock(repo_dir):
        return remote_branch_ahead_state(wt, repo_dir, branch, env=env) == REMOTE_AHEAD


def pushed_branch_is_clean_and_ahead(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    branch: str,
    *,
    env: dict | None = None,
) -> bool:
    """Whether an implement branch is safely eligible for receiver PR creation.

    Unlike orphan detection, automatic publication also requires a clean tree
    and proof that the fetched remote branch contains the worktree HEAD.
    """
    if not (wt / ".git").exists() or not (repo_dir / ".git").exists():
        return False
    with gitops.repo_lock(repo_dir):
        status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
        if status.returncode != 0 or status.stdout.strip():
            return False
        return (
            remote_branch_ahead_state(
                wt, repo_dir, branch, env=env, require_worktree_head=True
            )
            == REMOTE_AHEAD
        )


def reusable_draft_for_branch(
    repo: str,
    branch: str,
    env: dict | None = None,
    *,
    reject_closed: bool = False,
) -> tuple[int | None, str, str]:
    """Return a verified open same-repository draft, absence, or refusal.

    The timeout watchdogs must distinguish a clean no-PR lookup from an
    unreadable, ready, closed, or foreign PR. Only the first authorizes a
    receiver push/create path; every other state protects a human-owned branch.

    The third element separates those two reasons for the human-facing
    hand-off: `TIMEOUT_REFUSED` means GitHub was read and the PR
    it named must not be touched, while `TIMEOUT_FAILED` means the
    lookup never answered. Only the former may be reported as "an existing pull
    request stopped this"; both still refuse to push.
    """
    lookup = publication.pr_for_branch(repo, branch, env=env)
    if isinstance(lookup, publication.PRLookupFailure):
        return None, lookup.error, TIMEOUT_FAILED
    if lookup is None:
        if reject_closed:
            closed = branch_pr_heads(repo, branch, "closed", env=env)
            if closed is None:
                return None, "closed PR lookup failed", TIMEOUT_FAILED
            if closed:
                return (
                    None,
                    "a closed PR already exists for this branch",
                    TIMEOUT_REFUSED,
                )
        return None, "", ""
    refs = publication.pr_refs(repo, lookup, env=env)
    if (
        refs
        and refs["state"] == "open"
        and refs["draft"]
        and refs["branch"] == branch
        and refs["head_repo"] == repo
    ):
        return lookup, "", ""
    if not refs:
        # The PR exists but could not be read, so nothing about it is verified.
        return (
            None,
            f"existing PR #{lookup} could not be read",
            TIMEOUT_FAILED,
        )
    state = "ready for review" if not refs["draft"] else "unverified"
    return (
        None,
        f"existing PR #{lookup} is {state}",
        TIMEOUT_REFUSED,
    )


def publishable_commit_count(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    env: dict,
) -> tuple[int, bool]:
    """Count the commits this run added on top of what the receiver handed over.

    `<base>..HEAD` is the wrong question twice over. The *local* base ref can
    sit behind `origin/<base>`, so a branch the agent never touched counts as
    work and the watchdog would push and publish an empty change. And a reused
    worktree carries `_freshen_for_job`'s receiver-created merge, which is not
    the agent's commit and must never become a published PR on its own.

    When the receiver recorded the HEAD it handed to the agent
    (`WorktreePath.freshened_sha`) that commit is the only correct floor: a run
    ending on it produced nothing, whatever any base comparison counts. Without
    a baseline the branch was cut fresh for this run from the explicit remote
    base ref, which is then the floor. The second element is False when the
    count could not be read at all.
    """
    floor = (
        getattr(wt, "freshened_sha", "")
        or f"origin/{gitops.worktree_base(wt, repo_dir, env=env)}"
    )
    counted = gitops.sh(
        ["git", "rev-list", "--count", f"{floor}..HEAD"],
        cwd=str(wt),
        env=env,
    )
    if counted.returncode != 0:
        return 0, False
    try:
        return int(counted.stdout.strip() or "0"), True
    except ValueError:
        return 0, False


def publish_existing_commits(
    repo: str,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    env: dict,
    on_pushed=None,
) -> tuple[bool, bool, str]:
    """Push only existing commits, then prove the remote contains ``HEAD``.

    The wall-clock path deliberately has no preservation step: uncommitted
    edits remain in the worktree for a human. A clean local branch can still
    already be ahead remotely, in which case the proof permits draft creation
    without a no-op push.

    The third element separates the two ways this can decline: the agent left
    nothing publishable (`TIMEOUT_NOTHING`) versus a git command
    that failed or could not be trusted (`TIMEOUT_FAILED`). Only
    the former may be reported to a human as "nothing to publish".
    """
    with gitops.repo_lock(repo_dir):
        status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
        if status.returncode != 0:
            log.warning(f"timeout publication: cannot inspect worktree status in {wt}")
            return False, False, TIMEOUT_FAILED
        dirty = bool(status.stdout.strip())
        agent_commits, counted = publishable_commit_count(wt, repo_dir, env=env)
        if not counted:
            log.warning(
                f"timeout publication: cannot count this run's commits on {branch}"
            )
            return False, dirty, TIMEOUT_FAILED
        if agent_commits:
            pushed = gitops.sh(
                ["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}"],
                cwd=str(wt),
                env=env,
            )
            if pushed.returncode != 0:
                log.warning(
                    f"timeout publication: push failed for {repo}@{branch}: "
                    f"{pushed.stderr[:200]}"
                )
                return False, dirty, TIMEOUT_FAILED
            if on_pushed is not None:
                on_pushed()
        state = remote_branch_ahead_state(
            wt,
            repo_dir,
            branch,
            env=env,
            require_worktree_head=True,
        )
        if state == REMOTE_AHEAD:
            return True, dirty, TIMEOUT_PUBLISHED
        if agent_commits:
            # Commits existed and the push reported success, so an unproven
            # remote is a failed proof, not an empty branch.
            log.warning(
                f"timeout publication: pushed {branch}, but remote proof failed "
                f"({state}); no draft PR was created"
            )
            return False, dirty, TIMEOUT_FAILED
        if state == REMOTE_UNKNOWN:
            # The proof could not run. Saying "nothing to publish" here would
            # assert something this call never established.
            log.warning(f"timeout publication: remote proof unavailable for {branch}")
            return False, dirty, TIMEOUT_FAILED
        # Absent, behind, or a remote that does not contain this HEAD, with no
        # commit of this run's own: everything the remote lacks was put there
        # by the receiver, so there is genuinely nothing of the agent's.
        return False, dirty, TIMEOUT_NOTHING


# ── session resume ───────────────────────────────────────────────────────────


@dataclasses.dataclass
class ResumeBudget:
    """What the plane allows: attempts left for this issue, turns per resume."""

    attempts_left: int = RESUME_MAX_ATTEMPTS
    max_turns: int = RESUME_MAX_TURNS
    used: int = 0

    @classmethod
    def from_wire(cls, data: dict[str, Any] | None) -> ResumeBudget:
        data = data or {}
        return cls(
            attempts_left=max(0, int(data.get("attempts_left", RESUME_MAX_ATTEMPTS))),
            max_turns=max(1, int(data.get("max_turns") or RESUME_MAX_TURNS)),
        )


def resume_implement_session(
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    cfg: AgentConfig,
    session_id: str,
    budget: ResumeBudget,
    label: str,
    settings: RuntimeSettings,
    env: dict,
    sink=None,
    evidence_key: str | None = None,
    cancel=None,
    git_env: dict | None = None,
) -> RunOutcome | None:
    """Resume one Claude implement session solely to publish proven local
    work; None when the core would not (another runtime, no session, budget
    spent, nothing unpublished). `git_env` is the job environment the runner
    pushes and proves with (the core's `gh_env`); `env` is the agent's."""
    if cfg.provider != "claude" or not session_id:
        return None
    held = implementation_hold.check(
        repo, issue, git_env if git_env is not None else env
    )
    if held:
        return RunOutcome(False, held, subtype="implementation_blocked")
    if budget.attempts_left - budget.used <= 0:
        log.info("publication recovery attempts exhausted; skip resume")
        return None
    if not rw.has_unpublished_work(wt, repo_dir, env=env):
        return None
    budget.used += 1
    if sink is not None:
        sink.update(last_action="resuming unpublished implement work")
    solo = settings.profile == "solo"
    prompt = (
        f"Your implement run for issue #{issue} in {repo} ended without publishing. "
        "Finish the existing work now: confirm the repository gates, commit the "
        f"current branch `{branch}`"
        + (
            " with the configured Git identity and no co-author trailer, then push it "
            "and set its upstream. "
            + SOLO_IMPLEMENT_DESCRIPTION.replace("#<issue>", f"#{issue}")
            + " "
            if solo
            else ", push it, and open one DRAFT PR "
            f"(`gh pr create --draft --label {label} --base "
            f"{gitops.worktree_base(wt, repo_dir, env=git_env if git_env is not None else env)}`) "
            "against its assigned base "
            f"with `Closes #{issue}`; the receiver marks it ready. "
        )
        + "Do not wait on background work; poll it to completion in this run. "
        "Do not merge or alter unrelated code."
    )
    resume_start_sha = gitops.head_sha(wt, env=env)
    outcome = run_agent(
        wt,
        prompt,
        settings=settings,
        max_turns=budget.max_turns,
        model=cfg.model,
        provider=cfg.provider,
        thinking_tokens=cfg.thinking_tokens,
        effort=cfg.effort,
        extra_args=[*cfg.extra_args, "--resume", session_id],
        env=env,
        sink=sink,
        evidence_key=evidence_key,
        cancel=cancel,
        allowed_tools=allowed_tools("implement"),
        disallowed_tools=disallowed_tools(settings, "implement"),
        block_project=True,
        # This call exists because a run ended holding unpublished work: it is
        # the last place allowed to end the same way.
        publish_guard=True,
        publication_verifier=lambda: publication.verified_pushed_branch_sha(
            repo, branch, wt, pre_run_sha=resume_start_sha, env=env
        ),
        flow="implement",
    )
    outcome = reclassified(outcome, cfg.provider)  # spec 029: a refused login
    outcome = implementation_hold.guard(
        outcome, repo, issue, git_env if git_env is not None else env
    )
    if solo or outcome.subtype == "implementation_blocked":
        return outcome
    # The runner's own push of the resumed work (b4c1b5d), never after a
    # cancel or a lost lease.
    outcome = publication_push.checkpoint(
        outcome,
        repo,
        branch,
        wt,
        repo_dir,
        pre_run_sha=resume_start_sha,
        env=git_env if git_env is not None else env,
        resolve_pr=True,
        cancelled=cancel.is_set if cancel is not None else None,
    )
    if outcome.subtype == "credential_invalid":
        # 0471f06 `_resume_implement_session`: this resume was spent only to
        # publish; a refused credential after it must not consume the issue's
        # bounded recovery allowance (the plane counts `resume_attempts_used`).
        budget.used -= 1
    return outcome


# ── pytest-gate timeout ──────────────────────────────────────────────────────


def recover_pytest_gate_timeout(
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    outcome: RunOutcome,
    *,
    env: dict,
    label: str | None = None,
) -> tuple[RunOutcome, int | None, str | None]:
    """Preserve a timed-out test run as an unready draft only when Git proves
    it. A timeout is not successful verification, so this bypasses the
    ready-for-review path; an unverified or ready PR never receives
    unverified commits."""
    lookup, refusal, _ = reusable_draft_for_branch(repo, branch, env=env)
    if refusal:
        return (
            dataclasses.replace(
                outcome,
                result="pytest gate timeout; receiver did not push unverified work "
                f"because {refusal}",
            ),
            None,
            None,
        )
    with gitops.repo_lock(repo_dir):
        saved = gitops.preserve_unpublished_work(
            repo, issue, branch, wt, env=env, timeout_seconds=60
        )
    if not saved:
        return outcome, None, None
    if not pushed_branch_is_clean_and_ahead(wt, repo_dir, branch, env=env):
        return (
            dataclasses.replace(
                outcome,
                result="pytest gate timeout; receiver preserved work on "
                f"`{saved}`, but could not prove it safe to open a draft PR",
            ),
            None,
            saved,
        )
    if lookup is not None:
        return (
            dataclasses.replace(
                outcome,
                pushed=True,
                pr=str(lookup),
                result="pytest gate timeout; receiver preserved work on "
                f"`{saved}` and found existing PR #{lookup}",
            ),
            lookup,
            saved,
        )
    created = publication.create_draft_pr(
        repo,
        issue,
        branch,
        env=env,
        work_in_progress=True,
        base=gitops.worktree_base(wt, repo_dir, env=env),
        label=label,
    )
    if isinstance(created, publication.PRLookupFailure):
        log.warning("pytest timeout recovery: WIP draft creation failed for %s", repo)
        return outcome, None, saved
    return (
        dataclasses.replace(
            outcome,
            pushed=True,
            pr=str(created),
            result="pytest gate timeout; receiver preserved work on "
            f"`{saved}` and opened unready WIP draft PR #{created}",
        ),
        created,
        saved,
    )


# ── wall-clock timeout ───────────────────────────────────────────────────────


def publish_implement_timeout(
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    outcome: RunOutcome,
    *,
    env: dict,
    attempt: int,
    marker: str,
    label: str | None = None,
    report: dict | None = None,
) -> int | None:
    """Make a killed implement run visible without manufacturing a commit.

    Runner half: push the agent's existing commits, prove the remote holds
    HEAD, and open the draft (a clean no-PR lookup only; a closed, ready or
    foreign PR refuses). `report` carries `state`, `pushed_branch`, and — once
    a PR stands — the hand-off comment and escalation reason the plane posts.
    """

    def _state(state: str) -> None:
        if report is not None:
            report["state"] = state

    def _note_push() -> None:
        if report is not None:
            report["pushed_branch"] = branch

    _state(TIMEOUT_FAILED)
    try:
        pr, refusal, refusal_state = reusable_draft_for_branch(
            repo, branch, env=env, reject_closed=True
        )
        if refusal:
            _state(refusal_state)
            return None
        proven, dirty, push_state = publish_existing_commits(
            repo, branch, wt, repo_dir, env=env, on_pushed=_note_push
        )
        if not proven:
            _state(push_state)
            return None
        base = gitops.worktree_base(wt, repo_dir, env=env)
        count = gitops.sh(
            ["git", "rev-list", "--count", f"origin/{base}..origin/{branch}"],
            cwd=str(repo_dir),
            env=env,
        )
        try:
            commit_count = int(count.stdout.strip() or "0")
        except ValueError:
            commit_count = -1
        if count.returncode != 0 or commit_count < 1:
            return None
        if pr is None:
            created = publication.create_draft_pr(
                repo,
                issue,
                branch,
                env=env,
                base=base,
                timeout_type="wall_clock",
                label=label,
            )
            if isinstance(created, publication.PRLookupFailure):
                return None
            pr = created
        _state(TIMEOUT_PUBLISHED)
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — retain the established timeout fallback
        log.warning(
            "timeout publication failed: %s", publication.bounded_diagnostic(str(exc))
        )
        return None
    worktree_notice = (
        f"Uncommitted work remains in the worktree at `{wt.resolve()}` on the "
        "runner machine — this draft is not the whole picture."
        if dirty
        else "The worktree holds no uncommitted work."
    )
    if report is not None:
        report["comment"] = (
            f"{marker}\n"
            f"<!-- autop:timeout-publication attempt={attempt} -->\n"
            f"Wall-clock timeout after "
            f"{timeout_elapsed_seconds(outcome.elapsed_seconds)}s. "
            f"The branch has {commit_count} commit(s) beyond `{base}`. "
            "The pre-PR self-review did not complete. This PR was published as a "
            f"draft by the runner. {worktree_notice}"
        )
        report["escalation"] = {
            "policy_id": "implement-timeout-published",
            "reason": f"Wall-clock timeout publication opened PR #{pr} from "
            f"`{branch}`. {worktree_notice}",
        }
    return pr
