"""`prepare_repo`: clone a repository onto this runner at the plane's request
(D74, spec `prepare-repo.md` §Runner → Executor).

The plane queues the job addressed to this runner for every repo of an
active project that its inventory lacks (after registration, a project
change, or an un-drain). The plane does not know about `repos_dir`: a runner
without one (and without an explicit mapping for the repo) fails each such
job cleanly, not retryable, and is offered another at every trigger until
the operator sets `repos_dir`. The clone runs inside the job's lease with
the same credential helper every push uses (`job_env`): git asks the broker,
the broker fetches a per-job installation token from the plane under the
current epoch, and the token is never written anywhere. On success
the plane records the repo in this runner's inventory, so work for it can be
offered at once.

Idempotent: a target that is already a clone of this repo (origin compared
by `owner/name`, so HTTPS and SSH forms agree) is fetched and reported, so a
retried or duplicated job succeeds. A target that exists but is not that clone is
refused, never overwritten: it is the operator's directory. A fresh clone is
made in a temporary sibling and renamed into place only once the default
branch is confirmed, so a failure leaves nothing behind that discovery could
mistake for a ready clone. Nothing here touches GitHub state, so every
failure is effect-free.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from autop_runner import gitenv
from autop_runner.config import RunnerConfig, origin_repo_name, valid_full_name
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor.publication import redact_diagnostic
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.forge.host import WEB_BASE
from autop_runner.worker import Executor, LeaseSession, Outcome

GITHUB = WEB_BASE
CLONE_TIMEOUT = 15 * 60
READ_TIMEOUT = 60
STALE_AFTER = 60 * 60
# git's own words for "try again later" versus "this will never work",
# matched as whole phrases so a stray "500" in a path or id cannot flip it.
# In cloud the clone is HTTPS, where GitHub answers a missing or inaccessible
# repo with "remote: Repository not found." -- final. Installation lag and a
# plane blip surface differently: the credential helper returns no token, and
# with prompts disabled git says "could not read Username for
# 'https://github.com': terminal prompts disabled"; that token may be
# obtainable next attempt, so it is retried and the plane's attempt cap
# bounds it (D74). "does not appear to be a git repository" and "could not
# read from remote repository" are local-path/SSH wordings, not HTTPS ones,
# and are final.
_TRANSIENT = re.compile(
    r"\b(?:could not resolve|connection (?:refused|reset|timed out)|timed out"
    r"|temporarily unavailable|service unavailable|http (?:500|502|503)"
    r"|the remote end hung up"
    # no token from the helper right now (see above)
    r"|could not read username|terminal prompts disabled"
    # curl's wordings as git relays them over HTTPS: 5xx from the server,
    # refused or unreachable connections, and a transfer cut short.
    r"|returned error: 5\d\d|failed to connect|couldn't connect to server"
    r"|rpc failed|early eof)\b"
)


def is_transient(reason: str) -> bool:
    return bool(_TRANSIENT.search(reason.lower()))


Run = Callable[..., subprocess.CompletedProcess]


def _subprocess_run(argv, *, cwd, env, timeout) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=(
            gitenv.runner_git_env(env)
            if argv[1:2] == ["clone"]
            else gitenv.runner_repository_env(
                Path(cwd), env, status=argv[1:2] == ["status"]
            )
        ),
        timeout=timeout,
        capture_output=True,
        text=True,
    )


def _norm(url: str) -> str:
    return url.strip().rstrip("/").removesuffix(".git").lower()


def same_origin(origin: str, url: str) -> bool:
    """True when `origin` names the repository `url` does. Two GitHub URLs
    compare by `owner/name` (`config.origin_repo_name`), so an SSH origin
    such as `git@github.com:acme/app` matches `https://github.com/acme/app.git`
    -- the same parsing discovery uses. Anything else (a `file://` remote in
    tests) compares as a normalised URL. Case-insensitive, as GitHub names
    are and as `workspace_for` treats them."""
    if not origin:
        return False
    a, b = origin_repo_name(origin), origin_repo_name(url)
    if a is not None and b is not None:
        return a.lower() == b.lower()
    return _norm(origin) == _norm(url)


def _reason(p: subprocess.CompletedProcess) -> str:
    return redact_diagnostic(p.stderr or "").strip()[:400]


def _failed(error: str, *, retryable: bool = False) -> Outcome:
    return Outcome("failed", {"error": error}, retryable=retryable, effect_free=True)


def _git_failed(prefix: str, p: subprocess.CompletedProcess) -> Outcome:
    reason = _reason(p)
    return _failed(f"{prefix}: {reason}", retryable=is_transient(reason))


def _unplaceable(target: Path, exc: OSError, *, retryable: bool = False) -> Outcome:
    message = redact_diagnostic(str(exc))[:300]
    return _failed(
        f"cannot place the clone at {target}: {type(exc).__name__}: {message}",
        retryable=retryable,
    )


_CANCELLED = Outcome("abandoned", {"reason": "cancelled"}, effect_free=True)


def make_prepare_repo_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
    *,
    remote_base: str = GITHUB,
    run: Run | None = None,
) -> Executor:
    """`run` is injectable for tests; the default is `subprocess.run` with
    captured text output and a timeout."""
    run = run or _subprocess_run

    def execute(session: LeaseSession) -> Outcome:
        repository = session.job.get("repo") or {}
        repo = repository.get("full_name") or ""
        branch = repository.get("default_branch") or "main"
        # Checked here although `workspace_for` also answers None for a
        # malformed name: this way a bad name from the plane is reported as
        # such, not misreported as "no repos_dir configured".
        if not valid_full_name(repo):
            return _failed(f"malformed repository name {repo!r}")
        url = f"{remote_base}{repo}.git"
        if gitenv.RUNNER_PROFILE == "solo":
            url = repository.get("git_dir")
            if not url:
                return _failed(f"plane named no git directory for {repo}")
            if gitenv.local_git_directory(url) is None:
                return _failed(f"plane named an invalid git directory for {repo}")
        target = config.workspace_for(repo)
        if target is None:
            return _failed(
                f"no repos_dir configured on this runner; cannot clone {repo}"
            )
        sink = session.sink()
        with TokenBroker(session.client, session.job) as broker:
            # `job_env` scrubs repo-redirecting variables (`gitenv`) and
            # layers the job's credential helper on top.
            env = job_env(broker, base_env)
            try:
                return _prepare(session, sink, run, env, repo, branch, url, target)
            except subprocess.TimeoutExpired:
                return _failed("git timed out", retryable=True)
            except OSError as exc:
                # git itself could not be started (not installed, not on
                # PATH): an operator fix, not something a retry heals.
                message = redact_diagnostic(str(exc))[:200]
                return _failed(f"cannot run git: {type(exc).__name__}: {message}")

    return execute


def _sweep_stale(parent: Path) -> None:
    """Remove `.prepare-*` temp dirs a crashed clone left in `parent`. Only
    ones older than `STALE_AFTER`: a younger one may be another job's clone
    in progress (a clone is capped at `CLONE_TIMEOUT`, well under it).
    Best effort; a failure here never fails the job."""
    cutoff = time.time() - STALE_AFTER
    try:
        stale = [
            p
            for p in parent.glob(".prepare-*")
            if p.is_dir() and not p.is_symlink() and p.stat().st_mtime < cutoff
        ]
    except OSError:
        return
    for p in stale:
        shutil.rmtree(p, ignore_errors=True)


def _prepare(session, sink, run, env, repo, branch, url, target: Path) -> Outcome:
    solo = gitenv.RUNNER_PROFILE == "solo"

    def git(*args, cwd, timeout=READ_TIMEOUT):
        return run(["git", *args], cwd=cwd, env=env, timeout=timeout)

    def mark(cwd):
        if session.abort.is_set():
            return _CANCELLED
        marked = git("config", "--local", "--replace-all", "autop.repo", repo, cwd=cwd)
        if marked.returncode:
            return _git_failed("cannot record the repository name", marked)

    if (target / ".git").exists():
        try:
            gitenv.refuse_unsafe_local_config(target)
        except gitenv.UnsafeRepositoryConfig as exc:
            return _failed(str(exc))
        got = git("remote", "get-url", "origin", cwd=target)
        origin = got.stdout if got.returncode == 0 else ""
        origin = origin.removesuffix("\n") if solo else origin.strip()
        matches = gitenv.same_local_origin if solo else same_origin
        if not matches(origin, url):
            # A foreign origin may embed a credential; never echo it raw.
            shown = redact_diagnostic(origin)[:200] or "unset"
            return _failed(f"{target} is not a clone of {repo} (origin {shown})")
        if session.abort.is_set():
            return _CANCELLED
        sink.activity(f"fetching {repo} at {target}")
        fetched = git("fetch", "-q", "origin", cwd=target, timeout=CLONE_TIMEOUT)
        if fetched.returncode != 0:
            return _git_failed("fetch failed", fetched)
        if git("rev-parse", "--verify", f"origin/{branch}", cwd=target).returncode:
            return _failed(f"{repo} has no branch {branch} on origin")
        if solo and (refused := mark(target)):
            return refused
        done = "fetched"
    elif target.exists():
        return _failed(f"{target} exists and is not a clone of {repo}")
    else:
        if session.abort.is_set():
            return _CANCELLED
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _sweep_stale(target.parent)
            tmp = Path(tempfile.mkdtemp(prefix=".prepare-", dir=target.parent))
        except OSError as exc:
            return _unplaceable(target, exc)
        try:
            clone = tmp / "clone"
            sink.activity(f"cloning {repo}")
            options = ["--no-local"] if solo else []
            made = git(
                "clone", "-q", *options, url, str(clone), cwd=tmp, timeout=CLONE_TIMEOUT
            )
            if made.returncode != 0:
                return _git_failed("clone failed", made)
            if git("rev-parse", "--verify", f"origin/{branch}", cwd=clone).returncode:
                return _failed(f"{repo} has no branch {branch} on origin")
            if solo and (refused := mark(clone)):
                return refused
            try:
                clone.rename(target)
            except OSError as exc:
                # Something appeared at the target meanwhile; the next attempt
                # meets it on the "exists" branch and decides properly.
                return _unplaceable(target, exc, retryable=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        done = "cloned"
    got = git("rev-parse", f"origin/{branch}", cwd=target)
    head = got.stdout.strip() if got.returncode == 0 else ""
    if not head:
        # Verified a moment ago, so this is a broken checkout, not a network
        # blip; succeeding with an empty head would record a clone nobody
        # can work from.
        return _failed(f"cannot read the head of {branch} in {target}")
    sink.activity(f"{done} {repo} at {target} ({head[:12]})")
    return Outcome("succeeded", {"repo": repo, "path": str(target), "head": head})
