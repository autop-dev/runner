"""Disposable detached checkout for a PR review (control spec 083 US1)."""

from __future__ import annotations

import dataclasses
import pathlib
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.executor import flowkit, gitops
from autop_runner.executor.prepare import CLONE_TIMEOUT, READ_TIMEOUT
from autop_runner.forge.host import review_head_ref
from autop_runner.redact import redact_text
from autop_runner.worker import LeaseSession, Outcome


@dataclasses.dataclass(frozen=True)
class HeadCheckout:
    path: pathlib.Path
    sha: str


class HeadMoved(RuntimeError):
    """The packet head is no longer reachable after fetching the origin."""


class CheckoutAbandoned(RuntimeError):
    """The runner lost the local clone needed for a solo review."""

    def __init__(self, outcome: Outcome):
        self.outcome = outcome
        super().__init__(outcome.detail["reason"])


class CheckoutFailed(RuntimeError):
    """A checkout preparation step failed without exposing raw git output."""

    def __init__(self, step: str, reason: str):
        self.step = step
        self.reason = reason
        super().__init__(f"{step}: {reason}")


def _reason(result: subprocess.CompletedProcess) -> str:
    text = redact_text(str(result.stderr or result.stdout or ""), max_len=800)
    return " ".join(text.split())[:400] or f"git exited {result.returncode}"


def _git(
    clone: pathlib.Path,
    env: Mapping[str, str],
    *args: str,
    timeout: float = READ_TIMEOUT,
) -> subprocess.CompletedProcess:
    try:
        return gitops.sh(["git", *args], cwd=str(clone), env=dict(env), timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = " ".join(redact_text(str(exc), max_len=800).split())[:400]
        raise CheckoutFailed(args[0] if args else "git", reason) from exc


def _review_worktrees(
    clone: pathlib.Path, env: Mapping[str, str]
) -> list[pathlib.Path]:
    listed = _git(clone, env, "worktree", "list", "--porcelain")
    if listed.returncode:
        raise CheckoutFailed("orphan sweep", _reason(listed))
    prefix = f"{clone.name}--review-"
    paths = []
    for line in listed.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        path = pathlib.Path(line.removeprefix("worktree ")).resolve()
        if path.parent.resolve() == clone.parent.resolve() and path.name.startswith(
            prefix
        ):
            paths.append(path)
    return paths


def _sweep_orphans(clone: pathlib.Path, env: Mapping[str, str]) -> None:
    for path in _review_worktrees(clone, env):
        if gitops.is_busy(path):
            continue
        removed = _git(
            clone,
            env,
            "worktree",
            "remove",
            "--force",
            str(path),
            timeout=CLONE_TIMEOUT,
        )
        if removed.returncode:
            raise CheckoutFailed("orphan sweep", _reason(removed))


def _cleanup(clone: pathlib.Path, path: pathlib.Path, env: Mapping[str, str]) -> None:
    try:
        with gitops.repo_lock(clone):
            gitops.sh(
                ["git", "worktree", "remove", "--force", str(path)],
                cwd=str(clone),
                env=dict(env),
                timeout=CLONE_TIMEOUT,
            )
            gitops.sh(
                ["git", "worktree", "prune"],
                cwd=str(clone),
                env=dict(env),
                timeout=READ_TIMEOUT,
            )
    except (OSError, subprocess.SubprocessError):
        pass


@contextmanager
def head_checkout(
    config: RunnerConfig,
    session: LeaseSession,
    repo: str,
    pr: int,
    head_sha: str,
    env: Mapping[str, str],
    base: str = "",
) -> Iterator[HeadCheckout | None]:
    """Yield a detached checkout at ``head_sha``, or the inline-only fallback."""
    solo = gitenv.RUNNER_PROFILE == "solo"
    remote, branch = "origin", None
    if solo:
        _, clone, refused = flowkit.clone_for(config, session)
        if refused is not None:
            if refused.state == "abandoned":
                raise CheckoutAbandoned(refused)
            raise CheckoutFailed("origin check", refused.detail["error"])
        remote = session.job["repo"]["git_dir"]
        branch = str(session.packet["pr"].get("branch") or "")
    else:
        clone = config.clone_of(repo)
    if clone is None:
        session.sink().activity(
            f"no clone of {repo} on this runner; reviewing from the inline diff"
        )
        yield None
        return

    head_ref = review_head_ref(pr, branch=branch)
    if solo:
        refs = [head_ref, f"refs/heads/{base}"] if base else [head_ref]
        for ref in refs:
            if "\0" in ref or _git(clone, env, "check-ref-format", ref).returncode:
                raise CheckoutFailed("branch validation", "invalid review branch")
    job_id = str(session.job.get("job_id") or "unknown")
    # Git lists canonical paths; ownership must use the same key even when
    # the configured clone's parent is a symlink.
    path = (clone.parent / f"{clone.name}--review-{job_id[:8]}").resolve()
    made = False
    busy = None
    busy_entered = False
    try:
        with ExitStack() as stack:
            try:
                stack.enter_context(gitops.repo_lock(clone))
            except Exception as exc:
                reason = " ".join(redact_text(str(exc), max_len=800).split())[:400]
                raise CheckoutFailed("repository lock", reason) from exc
            _sweep_orphans(clone, env)
            fetched = _git(
                clone,
                env,
                "fetch",
                "-q",
                "--prune",
                remote,
                head_ref,
                timeout=CLONE_TIMEOUT,
            )
            if fetched.returncode:
                remote_head = _git(
                    clone,
                    env,
                    "ls-remote",
                    "--exit-code",
                    remote,
                    head_ref,
                    timeout=CLONE_TIMEOUT,
                )
                if remote_head.returncode == 2:
                    raise HeadMoved
                raise CheckoutFailed("fetch", _reason(fetched))
            verified = _git(
                clone, env, "rev-parse", "--verify", "-q", "FETCH_HEAD^{commit}"
            )
            if verified.returncode or verified.stdout.strip().lower() != head_sha:
                raise HeadMoved
            if base:
                fetched_base = _git(
                    clone,
                    env,
                    "fetch",
                    "-q",
                    remote,
                    f"+refs/heads/{base}:refs/remotes/origin/{base}",
                    timeout=CLONE_TIMEOUT,
                )
                if fetched_base.returncode:
                    raise CheckoutFailed("base fetch", _reason(fetched_base))
            try:
                added = _git(
                    clone,
                    env,
                    "worktree",
                    "add",
                    "--detach",
                    str(path),
                    head_sha,
                    timeout=CLONE_TIMEOUT,
                )
            except CheckoutFailed as exc:
                if not gitops.is_busy(path):
                    _cleanup(clone, path, env)
                raise CheckoutFailed("worktree add", exc.reason) from exc
            if added.returncode:
                if not gitops.is_busy(path):
                    _cleanup(clone, path, env)
                raise CheckoutFailed("worktree add", _reason(added))
            made = True
            busy = gitops.busy(path)
            try:
                busy.__enter__()
                busy_entered = True
            except gitops.WorktreeBusyError as exc:
                raise CheckoutFailed(
                    "worktree add", redact_text(str(exc), max_len=400)
                ) from exc
        yield HeadCheckout(path=path, sha=head_sha)
    finally:
        try:
            if made:
                _cleanup(clone, path, env)
        finally:
            if busy is not None and busy_entered:
                busy.__exit__(None, None, None)
