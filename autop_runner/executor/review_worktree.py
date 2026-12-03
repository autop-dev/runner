"""Review worktrees: the PR-branch checkout that repair runs push from.

Shared by every flow that edits an existing PR branch (pre_review's repair,
address_review, ci_fix, conflict_fix). Ported from dispatcher.py @48839d0:
`_review_generated_untracked` (18219), `_has_unpublished_work` (5609), the
freshen baseline marker and `_review_worktree_residue` (5650-5850),
`_preserve_incomplete_review_work` (5933), `_at_receiver_baseline` /
`_incomplete_review_outcome` (6306, 6323), `pr_base` (7244),
`_freshen_for_job` (2008), `_verified_pushed_pr_sha` (1497), and
`_review_completion_snapshot` (12452; all coder replies since ae8fb3d). The
address-review completion check itself lives in `review_completion`.
The typed resolve/reset preflight lives in `review_preflight` (core 0272b4b,
e36f1fc); `review_worktree` / `reset_review_worktree` are re-exported here.

Adaptations: the coder's bot login and the Autop markers arrive in the job
packet (`bots`, `conventions`, D35) instead of `config.CODER_BOT` /
`config.AUTOPILOT_MARKER`; every git/gh call runs with the job environment so
fetches and pushes authenticate through the per-job token broker.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import re

from autop_runner.executor import gitops
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.publication import bounded_diagnostic
from autop_runner.executor.review_diff import (
    REVIEW_FAILURE_DETAIL_MAX_CHARS,
    pr_head_sha,
)
from autop_runner.executor.review_preflight import (  # noqa: F401 (re-exported)
    reset_review_worktree,
    review_worktree,
)

log = logging.getLogger("autop.runner.review_worktree")

CODER_BOT = "autop-coder[bot]"
DEFAULT_CONVENTIONS = Conventions()


REVIEW_GENERATED_ROOT_DIRS = (
    ".mypy_cache/",
    "node_modules/",
)


def review_generated_untracked(path: str) -> bool:
    """Whether an untracked path is ephemeral specifically for review retries.

    The worktree reaper intentionally treats `node_modules/` as material so a
    merged checkout with ambiguous local state is never discarded. Review
    preflight is non-destructive, and may safely ignore the deterministic
    tooling directories that a gate just created (receiver scratch such as
    `.autop/` is already covered by `gitops.runner_generated_untracked`).
    """
    return gitops.runner_generated_untracked(path) or path.startswith(
        REVIEW_GENERATED_ROOT_DIRS
    )


DEFERRED_REVIEW_WORK_SIGNAL = re.compile(
    r"\b(?:i(?:'ll| will)|we(?:'ll| will))\s+"
    r"(?:pick\s+up|wait(?:\s+for)?|come\s+back|follow\s+up|resume|continue|"
    r"(?:do|fix|finish)\b.{0,80}?\blater)\b",
    re.IGNORECASE,
)


def has_unpublished_work(
    wt: pathlib.Path, repo_dir: pathlib.Path, env: dict | None = None
) -> bool:
    """Whether a clean no-PR implement run left local work to publish.

    Git state is deliberately the only recovery signal: agent prose is not a
    reliable postcondition, and a failed git read must not trigger another
    costly session. The upstream comparison catches ordinary local-ahead
    branches; a just-created branch has no upstream, so compare it with the
    configured/default base as a safe fallback.
    """
    status = gitops.sh(["git", "status", "--porcelain"], cwd=str(wt), env=env)
    if status.returncode != 0:
        log.warning(f"publication recovery: status failed in {wt}; skip resume")
        return False
    if status.stdout.strip():
        return True
    ahead = gitops.sh(
        ["git", "rev-list", "--count", "@{upstream}..HEAD"],
        cwd=str(wt),
        env=env,
    )
    if ahead.returncode != 0:
        base = gitops.worktree_base(wt, repo_dir, env=env)
        ahead = gitops.sh(
            ["git", "rev-list", "--count", f"origin/{base}..HEAD"],
            cwd=str(wt),
            env=env,
        )
    if ahead.returncode != 0:
        log.warning(f"publication recovery: ahead check failed in {wt}; skip resume")
        return False
    try:
        return int(ahead.stdout.strip() or "0") > 0
    except ValueError:
        log.warning(f"publication recovery: invalid ahead count in {wt}; skip resume")
        return False


_REVIEW_WORKTREE_RESIDUE_MAX_PATHS = 20


_REVIEW_WORKTREE_RESIDUE_MAX_PATH_CHARS = 160


_REVIEW_FRESHEN_MARKER = "autop-review-freshen.json"


def review_freshen_marker_path(wt: pathlib.Path) -> pathlib.Path | None:
    """Return receiver-private storage inside this worktree's gitdir."""
    dot_git = wt / ".git"
    try:
        if dot_git.is_dir():
            return dot_git / _REVIEW_FRESHEN_MARKER
        marker, separator, raw_git_dir = dot_git.read_text().strip().partition(":")
    except OSError:
        return None
    if marker != "gitdir" or not separator or not raw_git_dir.strip():
        return None
    git_dir = pathlib.Path(raw_git_dir.strip())
    if not git_dir.is_absolute():
        git_dir = (wt / git_dir).resolve()
    return git_dir / _REVIEW_FRESHEN_MARKER


def review_freshen_baseline(wt: pathlib.Path) -> tuple[str, str] | None:
    """Load the source and resulting SHA of the last receiver-owned merge."""
    marker = review_freshen_marker_path(wt)
    if marker is None:
        return None
    try:
        data = json.loads(marker.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    source = data.get("source_sha") if isinstance(data, dict) else None
    freshened = data.get("freshened_sha") if isinstance(data, dict) else None
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40,64}", value)
        for value in (source, freshened)
    ):
        return None
    return source.lower(), freshened.lower()


def record_review_freshen_baseline(
    wt: pathlib.Path, source_sha: str, freshened_sha: str
) -> None:
    """Persist a receiver-created merge beside the worktree's private git state."""
    marker = review_freshen_marker_path(wt)
    if marker is None:
        return
    try:
        marker.write_text(
            json.dumps(
                {"source_sha": source_sha, "freshened_sha": freshened_sha},
                sort_keys=True,
            )
        )
    except OSError as exc:
        log.warning(
            f"review worktree: could not record freshen baseline in {wt}: {exc!r}"
        )


def review_worktree_residue(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    env: dict | None = None,
    *,
    branch: str = "",
) -> tuple[str, ...] | None:
    """Return bounded local review residue, ``()`` when clean, or ``None``
    when Git cannot establish a safe answer.

    A review retry must never hand one agent the uncommitted edits or local-only
    commits left by another. Unlike `has_unpublished_work`, this parses NUL
    porcelain so the hand-off can name a finite set of paths without trusting a
    filename to be single-line. Review-specific receiver artifacts are exempt.
    The caller treats an unknown inspection as terminal too: a new agent is not
    a safe substitute for knowing what is already in its tree.
    """
    # A missing checkout is not evidence of a clean checkout. Test fakes that
    # need the old no-shell boundary must stub this inspection explicitly.
    if not (wt / ".git").exists():
        return None
    status = gitops.sh(
        [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored=matching",
            "--ignore-submodules=none",
        ],
        cwd=str(wt),
        env=env,
    )
    if status.returncode:
        log.warning(f"review worktree: status failed in {wt}; refusing retry")
        return None
    entries = status.stdout.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        # Ordinary porcelain v1 records are `XY PATH`. With -z, a rename/copy
        # appends its source path as the next NUL-delimited item; the destination
        # is the path the next agent would edit, so report only that bounded name.
        if len(entry) < 4 or entry[2] != " ":
            log.warning(f"review worktree: malformed porcelain in {wt}; refusing retry")
            return None
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            if index >= len(entries) or not entries[index]:
                log.warning(
                    f"review worktree: malformed rename porcelain in {wt}; refusing retry"
                )
                return None
            index += 1
        # Repository-ignored output cannot enter the PR, so it is never the
        # unpublished work this preflight exists to protect. Every gate writes
        # some of it (`dist/`, `test-results/`, Playwright scratch) and the
        # runner adds `.autop/spec/` itself, so scoring it as residue
        # refused every retry on a worktree git otherwise calls clean. The
        # enumeration stays explicit rather than dropping `--ignored`: the
        # forceful `_wt_clean` boundary reads the same porcelain, and the skip
        # belongs where the difference between the two is stated.
        if code == "!!":
            continue
        if code == "??" and review_generated_untracked(path):
            continue
        if len(paths) < _REVIEW_WORKTREE_RESIDUE_MAX_PATHS:
            rendered = path.encode("unicode_escape").decode("ascii")
            kind = "untracked file" if code == "??" else "tracked modification"
            paths.append(
                f"{kind}: "
                + rendered[:_REVIEW_WORKTREE_RESIDUE_MAX_PATH_CHARS]
                + (
                    "…"
                    if len(rendered) > _REVIEW_WORKTREE_RESIDUE_MAX_PATH_CHARS
                    else ""
                )
            )
        else:
            # More material paths exist, but their names must not turn a PR
            # comment or durable job field into an unbounded output channel.
            paths.append("… additional paths omitted")
            break
    # An address-review branch normally has an upstream. Do not compare an
    # upstream-less test/new checkout with the PR base: that reports every
    # legitimate published feature commit as unpublished. The post-run recovery
    # still uses `has_unpublished_work`'s base fallback before any work can be
    # left behind; this preflight only needs the authoritative remote branch.
    published_ref = f"origin/{branch}" if branch else "@{upstream}"
    published_label = published_ref if branch else "upstream"
    ahead = gitops.sh(
        ["git", "rev-list", "--count", f"{published_ref}..HEAD"],
        cwd=str(wt),
        env=env,
    )
    if ahead.returncode:
        if paths:
            return tuple(paths)
        log.warning(f"review worktree: ahead check failed in {wt}; refusing retry")
        return None
    try:
        ahead_count = int(ahead.stdout.strip() or "0")
    except ValueError:
        log.warning(f"review worktree: invalid ahead count in {wt}; refusing retry")
        return None
    if ahead_count < 0:
        log.warning(f"review worktree: negative ahead count in {wt}; refusing retry")
        return None
    if ahead_count > 0:
        if paths:
            paths.append(f"{ahead_count} local commit(s) ahead of {published_label}")
            return tuple(paths)
        # A failed run may leave `freshen_for_job`'s own base merge ahead of
        # the PR branch. Its private marker names both the published source and
        # exact resulting HEAD, so exempt only that still-current baseline.
        baseline = review_freshen_baseline(wt)
        upstream = gitops.sh(["git", "rev-parse", published_ref], cwd=str(wt), env=env)
        head = gitops.head_sha(wt, env=env)
        receiver_baseline = bool(
            baseline
            and upstream.returncode == 0
            and upstream.stdout.strip().lower() == baseline[0]
            and head.lower() == baseline[1]
        )
        if not receiver_baseline:
            paths.append(f"{ahead_count} local commit(s) ahead of {published_label}")
    return tuple(paths)


def review_worktree_residue_detail(residue: tuple[str, ...] | None) -> str:
    """Build receiver-owned, redacted evidence for a terminal hand-off."""
    if residue is None:
        return "review worktree state could not be inspected"
    detail = ", ".join(residue)
    # This reaches the durable retry record and may become a PR comment. Reuse
    # the normal diagnostic boundary so a hostile filename cannot copy a token.
    return bounded_diagnostic(detail) or "review worktree has unpublished residue"


def at_receiver_baseline(wt: pathlib.Path, env: dict | None = None) -> bool:
    """Whether a clean worktree still sits on the HEAD the receiver handed the
    agent (`WorktreePath.freshened_sha`).

    `_freshen` may merge the base locally before the run; that merge is ahead
    of `@{upstream}` and so reads as "unpublished work" to
    `has_unpublished_work`, yet it is the receiver's commit, not the agent's,
    and a round that changed nothing (every finding declined) has no reason to
    push it. Without this distinction every no-op round on a behind-base PR
    failed as incomplete and was replayed until the cap. A plain Path (test
    fakes, pre-freshen callers) carries no baseline and never matches."""
    baseline = getattr(wt, "freshened_sha", "")
    return bool(
        baseline
        and gitops.wt_clean(str(wt), env=env)
        and gitops.head_sha(wt, env=env) == baseline
    )


def incomplete_review_outcome(
    outcome,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    env: dict | None = None,
    *,
    branch: str = "",
) -> RunOutcome:
    """Fail a nominally successful review round that has not reached its tail.

    Review feedback stays replayable unless the agent pushed its work and posted
    its reply. Material residue or local commits ahead of the published branch,
    classified identically to preflight, prove that the push cannot have
    happened; an explicit promise of future work is the companion signal for the
    abandoned-background-gate failure mode.
    """
    if not isinstance(outcome, RunOutcome):
        outcome = RunOutcome(*outcome)
    if not outcome.ok:
        return outcome
    residue = review_worktree_residue(wt, repo_dir, env=env, branch=branch)
    # `review_worktree_residue` deliberately uses its persisted marker for a
    # retry preflight. At the end of this run the WorktreePath still carries the
    # exact HEAD the receiver handed the agent, so keep a clean local base merge
    # from being mistaken for unpublished agent work.
    if residue and at_receiver_baseline(wt, env=env):
        residue = ()
    if residue:
        reason = "unpublished work remains in the review worktree"
        detail = f"{reason}: {review_worktree_residue_detail(residue)}"
    elif DEFERRED_REVIEW_WORK_SIGNAL.search(outcome.result or ""):
        reason = "agent ended while promising future work"
        detail = reason
    else:
        return outcome
    return dataclasses.replace(
        outcome,
        ok=False,
        result=f"address_review incomplete: {reason}",
        subtype="incomplete_review",
        completion_detail=detail,
    )


def preserve_incomplete_review_work(
    outcome: RunOutcome,
    repo: str,
    pr: int,
    branch: str,
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    env: dict,
) -> RunOutcome:
    """Persist an incomplete review's unpublished work before its hand-off.

    The explicit `incomplete_review` condition carries Git proof already. A
    missing runtime completion can also leave a changed worktree, so it receives
    the same preservation only when receiver-owned Git inspection confirms
    residue. Deferred prose by itself never pushes a no-op branch.
    """
    if outcome.subtype == "cancelled":
        return outcome
    requires_git_proof = outcome.subtype != "incomplete_review" or not (
        outcome.completion_detail or ""
    ).startswith("unpublished work remains in the review worktree")
    if requires_git_proof and (
        not has_unpublished_work(wt, repo_dir, env=env)
        or at_receiver_baseline(wt, env=env)
    ):
        return outcome
    # R029: never onto the open PR's head. The core pushed the recovery
    # commit to `branch` itself, which moved the PR to an unverified head, set
    # `pushed` and let the reviewer approve the draft (mail-web#1362,
    # b99146a). A separate `attempt-preserve/` ref keeps the work and leaves
    # the PR, its checks and its review state where the run found them.
    saved = gitops.preserve_unpublished_work(
        repo, pr, branch, wt, env=env, preserve_label=branch
    )
    if saved:
        detail = (
            f"{outcome.completion_detail}; unpublished work preserved on `{saved}` "
            "(unverified, not on the PR)"
        )
        return dataclasses.replace(
            outcome,
            result=(
                f"{outcome.result}; unpublished work preserved on `{saved}` "
                "(unverified, not on the PR)"
            ),
            completion_detail=detail[:REVIEW_FAILURE_DETAIL_MAX_CHARS],
            preserved_ref=saved,
        )
    residue = review_worktree_residue(wt, repo_dir, env=env, branch=branch)
    detail = (
        f"{outcome.completion_detail}; preservation failed: "
        f"{review_worktree_residue_detail(residue)}"
    )
    return dataclasses.replace(
        outcome,
        result=f"{outcome.result}; unpublished work could not be preserved",
        completion_detail=detail[:REVIEW_FAILURE_DETAIL_MAX_CHARS],
    )


def pr_base(repo: str, pr: int, env: dict | None = None) -> str:
    """Resolve a PR's BASE branch — the branch it actually merges into, which is
    NOT always the repo's default. Epic sub-issue PRs target an `epic/*`
    integration branch (boardsweep.derive_epic_branch), and anything that
    freshens such a branch against origin/HEAD merges `main` into a PR that
    never asked for it. Empty on failure, so callers can fall back to the
    checkout's default base instead of dying on a `gh` hiccup. OSError is caught
    for the same reason: this runs on a path that used to make no call at all, so
    an env without `gh` on its PATH must degrade, not take down a working job."""
    try:
        p = gitops.sh(
            [
                "gh",
                "pr",
                "view",
                str(pr),
                "--repo",
                repo,
                "--json",
                "baseRefName",
                "-q",
                ".baseRefName",
            ],
            env=env,
        )
    except OSError as e:
        log.warning(f"pr_base: {repo}#{pr} lookup failed: {e!r}")
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def freshen_for_job(
    wt: pathlib.Path,
    repo_dir: pathlib.Path,
    *,
    repo: str = "",
    pr: int | None = None,
    env: dict | None = None,
) -> gitops.WorktreePath:
    """Freshen an already-resolved worktree against the base of PR `pr`,
    attaching `.freshness`/`.base`/`.source_sha`/`.freshened_sha` (the core's
    `_freshen_for_job`, called after the worktree is resolved)."""
    out = wt if isinstance(wt, gitops.WorktreePath) else gitops.WorktreePath(wt)
    # A worktree's `.git` is a FILE pointing at the real gitdir; no metadata
    # means no real checkout, and nothing to merge.
    if not (out / ".git").exists():
        out.freshness = "skipped"
        return out
    # The PR's REAL base, not the checkout's origin/HEAD: epic sub-issue PRs are
    # opened against an `epic/*` integration branch (boardsweep.derive_epic_branch),
    # and merging origin/main into such a branch would drag every main commit the
    # epic hasn't taken into the PR diff — and back-merge main into the epic branch
    # when it lands, outside the epic_finalize flow that owns that merge. See
    # pr_base.
    #
    # An UNKNOWN base means skip, never guess. The two outcomes are not
    # symmetric: skipping costs the agent a few turns doing the merge itself
    # (an optimization — this is exactly what happened before any of this
    # existed), while merging the wrong base into an epic sub-PR is unrecoverable
    # without a revert. A transient `gh` failure must not quietly hand back the
    # very damage this lookup exists to prevent. No repo/pr at all is different:
    # no lookup was possible, nothing failed, so the default base still applies
    # (no current caller does this — the path is kept sane for future ones).
    if repo and pr:
        base = pr_base(repo, pr, env=env)
        if not base:
            log.warning(
                f"freshen: could not resolve the base of {repo}#{pr}; "
                f"skipping the freshen rather than guessing a base"
            )
            out.freshness = "skipped"
            return out
    else:
        base = gitops.worktree_base(wt, repo_dir, env=env)
        log.info(
            "freshen: no PR given for %s; using its assigned/default base %s", wt, base
        )
    out.base = base
    # `_worktree` serializes its own fetch/`worktree add` under `_repo_lock`
    # precisely so two jobs on the same checkout can't race each other's git
    # commands. `_freshen`'s fetch/merge/merge-abort need that exact same
    # protection — running them after `_worktree` already released the lock
    # would let e.g. a concurrent ci_fix and address_review on the same PR
    # (distinct claim keys, same branch worktree) collide mid-merge. Reuse the
    # per-repo lock `_worktree` was given for free.
    with gitops.repo_lock(repo_dir):
        # Bind the job to the branch revision actually checked out before
        # `_freshen` can add a local-only base merge. The caller verifies this
        # immutable SHA against GitHub after freshening, so a concurrent PR push
        # cannot receive this worker's pending or terminal verdict.
        current_sha = gitops.head_sha(out, env=env)
        prior_baseline = review_freshen_baseline(out)
        out.source_sha = (
            prior_baseline[0]
            if prior_baseline and current_sha.lower() == prior_baseline[1]
            else current_sha
        )
        out.freshness = gitops.freshen(out, base, env=env)
        out.freshened_sha = gitops.head_sha(out, env=env)
        if out.freshness == "merged" or (
            prior_baseline and current_sha.lower() == prior_baseline[1]
        ):
            record_review_freshen_baseline(out, out.source_sha, out.freshened_sha)
    return out


def verified_pushed_pr_sha(repo: str, pr: int, wt, env=None) -> str:
    """Return the remote PR head only when it is this run's local commit.

    The PR ref identifies the push destination. Exact equality prevents either
    a concurrent force-push to an older local ancestor or a commit created
    after the push event from being attributed to this run.
    """
    sha = pr_head_sha(repo, pr, env=env)
    if not sha:
        return ""
    p = gitops.sh(["git", "rev-parse", "HEAD"], cwd=str(wt), env=env)
    local_sha = p.stdout.strip() if p.returncode == 0 else ""
    return sha if local_sha == sha else ""


def coder_reply_snapshot(
    repo: str, pr: int, *, env: dict, coder_bot: str = CODER_BOT
) -> tuple[str, dict[str, str]] | None:
    """Return the PR head and EVERY conversation reply by the coder (id → body).

    Core 829afa7 `_review_completion_snapshot` (ae8fb3d #431): non-completion
    reply ids are freshness evidence too — editing an older reply to add the
    markers must not make it new to the current run. A failed lookup returns
    ``None`` and completion fails closed on the ordinary charged path.
    """
    try:
        p = gitops.sh(
            [
                "gh",
                "pr",
                "view",
                str(pr),
                "--repo",
                repo,
                "--json",
                "headRefOid,comments",
            ],
            env=env,
        )
    except OSError:
        return None
    if p.returncode:
        return None
    try:
        payload = json.loads(p.stdout)
        comments = payload.get("comments", [])
        # GraphQL reports a GitHub App actor as its slug (``autop-coder``),
        # while webhook/REST payloads use the synthetic ``autop-coder[bot]``
        # login the plane ships in the packet. Bind the public marker to that
        # actor so a participant cannot forge completion evidence.
        coder_login = login_key(coder_bot)
        bodies = {
            str(comment.get("id", "")): str(comment.get("body", ""))
            for comment in comments
            if login_key(str((comment.get("author") or {}).get("login", "")))
            == coder_login
        }
        return str(payload["headRefOid"]), bodies
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def login_key(login: str) -> str:
    """A GitHub App login compared the same way as its GraphQL slug."""
    return str(login or "").removesuffix("[bot]").casefold()


def is_completion_reply(
    body: str, conventions: Conventions = DEFAULT_CONVENTIONS
) -> bool:
    """Whether one trusted coder body carries the completion protocol: the
    loop marker first, the dedicated completion marker on a later line."""
    return body.startswith(conventions.marker) and (
        conventions.review_complete in body.splitlines()[1:]
    )


def review_completion_snapshot(
    repo: str,
    pr: int,
    *,
    env: dict,
    coder_bot: str = CODER_BOT,
    conventions: Conventions = DEFAULT_CONVENTIONS,
) -> tuple[str, dict[str, str]] | None:
    """The PR head and the coder's marked completion replies only — the
    pre-review repair's decline proof (@48839d0 shape; address_review reads
    `coder_reply_snapshot` through `review_completion`)."""
    snapshot = coder_reply_snapshot(repo, pr, env=env, coder_bot=coder_bot)
    if snapshot is None:
        return None
    head, bodies = snapshot
    return head, {
        cid: body
        for cid, body in bodies.items()
        if is_completion_reply(body, conventions)
    }
