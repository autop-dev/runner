"""Fresh detached checkouts for packet-declared read repositories."""

from __future__ import annotations

import fcntl
import json
import pathlib
import re
import shutil
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig, valid_full_name
from autop_runner.credentials.broker import TokenBroker, for_env
from autop_runner.credentials.env import job_env
from autop_runner.executor import gitops
from autop_runner.executor.prepare import (
    CLONE_TIMEOUT,
    READ_TIMEOUT,
    Run,
    _reason,
    is_transient,
)
from autop_runner.worker import Outcome

_COMPONENT = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class ReadCheckout:
    repo: str
    ref: str
    sha: str
    path: pathlib.Path
    clone: pathlib.Path


class ReadRepoError(RuntimeError):
    def __init__(self, repo: str, message: str, *, retryable: bool = False):
        super().__init__(f"read repository {repo}: {message}")
        self.repo = repo
        self.retryable = retryable


def repositories(packet: dict[str, Any]) -> frozenset[str]:
    entries = packet.get("read_repos") or []
    if not isinstance(entries, list):
        return frozenset()
    return frozenset(
        str(entry.get("repo"))
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("repo"), str)
    )


def _run(argv, *, cwd, env, timeout):
    return subprocess.run(
        argv,
        cwd=cwd,
        env=gitenv.runner_repository_env(
            pathlib.Path(cwd), env, status=argv[1:2] == ["status"]
        ),
        timeout=timeout,
        capture_output=True,
        text=True,
    )


def add_detached(
    run: Run,
    clone: pathlib.Path,
    repo: str,
    ref: str,
    path: pathlib.Path,
    env: dict,
    *,
    fetch_all: bool = False,
    detach_ref: bool = False,
    worktree_env: dict | None = None,
) -> tuple[str, str | None, str]:
    """Fetch, verify and add one detached worktree.

    Returns ``(stage, reason, sha)``; an empty stage means success.  The two
    switches preserve project-audit's all-branches/pruning behavior while the
    coding path fetches only its frozen ref and detaches at the resolved SHA.
    """
    fetch = (
        ["git", "fetch", "-q", "--prune", "origin"]
        if fetch_all
        else [
            "git",
            "fetch",
            "origin",
            f"+refs/heads/{ref}:refs/remotes/origin/{ref}",
        ]
    )
    result = run(fetch, cwd=clone, env=env, timeout=CLONE_TIMEOUT)
    if result.returncode:
        return "fetch", _reason(result), ""
    remote_ref = f"refs/remotes/origin/{ref}"
    verified = run(
        ["git", "rev-parse", "--verify", "-q", f"{remote_ref}^{{commit}}"],
        cwd=clone,
        env=env,
        timeout=READ_TIMEOUT,
    )
    if verified.returncode:
        return "ref", f"has no branch {ref} on origin", ""
    sha = str(verified.stdout or "").strip()
    target = remote_ref if detach_ref else sha
    added = run(
        ["git", "worktree", "add", "--detach", str(path), target],
        cwd=clone,
        env=worktree_env or env,
        timeout=CLONE_TIMEOUT,
    )
    if added.returncode:
        return "worktree", _reason(added), sha
    return "", None, sha


def remove_detached(
    run: Run, clone: pathlib.Path, path: pathlib.Path, env: dict
) -> None:
    run(
        ["git", "worktree", "remove", "--force", str(path)],
        cwd=clone,
        env=env,
        timeout=CLONE_TIMEOUT,
    )


def _registered(clone: pathlib.Path, env: dict, run: Run) -> list[pathlib.Path]:
    listed = run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=clone,
        env=env,
        timeout=READ_TIMEOUT,
    )
    if listed.returncode:
        return []
    return [
        pathlib.Path(line.removeprefix("worktree "))
        for line in str(listed.stdout or "").splitlines()
        if line.startswith("worktree ")
    ]


def _under(path: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


@contextmanager
def _sweep_lock(root: pathlib.Path):
    """Serialize orphan sweeping, job lock publication and final cleanup."""
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / ".sweep.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        lock.close()


def _sweep_orphans_locked(
    clone: pathlib.Path, root: pathlib.Path, env: dict, run: Run
) -> None:
    """Sweep one clone while the shared read-root lock is held."""
    with gitops.repo_lock(clone):
        registered = _registered(clone, env, run)
        for job_dir in list(root.iterdir()):
            if not job_dir.is_dir() or job_dir.is_symlink():
                continue
            try:
                lock = (job_dir / ".lock").open("a+")
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                with suppress(OSError, UnboundLocalError):
                    lock.close()
                continue
            try:
                for path in registered:
                    if _under(path, job_dir):
                        remove_detached(run, clone, path, env)
                shutil.rmtree(job_dir, ignore_errors=True)
            finally:
                lock.close()
        run(
            ["git", "worktree", "prune"],
            cwd=clone,
            env=env,
            timeout=READ_TIMEOUT,
        )


def sweep_orphans(
    clone: pathlib.Path, env: dict | None = None, *, run: Run = _run
) -> None:
    """Remove registered read worktrees whose owning job lock is free."""
    env = dict(env or {})
    root = clone.parent / ".autop-read"
    if not root.is_dir():
        return
    with _sweep_lock(root):
        _sweep_orphans_locked(clone, root, env, run)


def _cleanup_partial(
    run: Run, clone: pathlib.Path, path: pathlib.Path, env: dict
) -> None:
    """Remove both the directory and registration left by an interrupted add."""
    with suppress(OSError, subprocess.SubprocessError):
        remove_detached(run, clone, path, env)
    shutil.rmtree(path, ignore_errors=True)
    with suppress(OSError, subprocess.SubprocessError):
        run(
            ["git", "worktree", "prune"],
            cwd=clone,
            env=env,
            timeout=READ_TIMEOUT,
        )


def _exception_reason(exc: OSError | subprocess.SubprocessError) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {exc.timeout} seconds"
    return f"{type(exc).__name__}: {exc}"


def _component(value: str) -> str:
    clean = _COMPONENT.sub("-", value).strip(".-")
    return clean[:120] or "job"


def _env_name(repo: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", repo.rsplit("/", 1)[-1].upper())


def _token_evidence(env: dict, repo: str) -> str:
    broker = for_env(env)
    requested, issued = broker.read_token_status(repo) if broker else (False, False)
    return (
        "read-scoped token "
        f"requested={'yes' if requested else 'no'}, issued={'yes' if issued else 'no'}"
    )


@contextmanager
def checkouts(
    config: RunnerConfig,
    packet: dict[str, Any],
    env: dict,
    job_id: str,
    *,
    run: Run = _run,
):
    entries = packet.get("read_repos")
    if entries is None:
        yield []
        return
    if not isinstance(entries, list):
        raise ReadRepoError("(packet)", "read_repos is not a list")
    if entries and gitenv.RUNNER_PROFILE == "solo":
        raise ReadRepoError("(packet)", "read repositories are unavailable in Solo")

    env_repos: dict[str, str] = {}
    for entry in entries:
        repo = str(entry.get("repo") or "") if isinstance(entry, dict) else ""
        if not valid_full_name(repo):
            continue
        name = f"AUTOP_READ_REPO_{_env_name(repo)}"
        previous = env_repos.get(name)
        if previous and previous.casefold() != repo.casefold():
            raise ReadRepoError(
                repo,
                f"environment variable {name} collides with {previous}",
            )
        env_repos[name] = repo

    made: list[ReadCheckout] = []
    locks: dict[pathlib.Path, Any] = {}
    seen: set[str] = set()
    try:
        for entry in entries:
            repo = str(entry.get("repo") or "") if isinstance(entry, dict) else ""
            ref = str(entry.get("ref") or "") if isinstance(entry, dict) else ""
            if not valid_full_name(repo) or repo.casefold() in seen:
                raise ReadRepoError(repo or "(packet)", "invalid checkout declaration")
            seen.add(repo.casefold())
            clone = config.clone_of(repo)
            if clone is None:
                raise ReadRepoError(repo, "has no clone on this runner", retryable=True)
            root = clone.parent / ".autop-read"
            job_dir = root / _component(job_id)
            owner, name = repo.split("/", 1)
            path = job_dir / owner / name
            try:
                checked_ref = run(
                    ["git", "check-ref-format", "--branch", ref],
                    cwd=clone,
                    env=env,
                    timeout=READ_TIMEOUT,
                )
                if checked_ref.returncode:
                    raise ReadRepoError(repo, "invalid checkout declaration")
                with _sweep_lock(root):
                    _sweep_orphans_locked(clone, root, env, run)
                    if job_dir not in locks:
                        job_dir.mkdir(parents=True, exist_ok=True)
                        lock = (job_dir / ".lock").open("a+")
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError as exc:
                            lock.close()
                            raise ReadRepoError(
                                repo,
                                f"checkout already active for job {job_id}",
                                retryable=True,
                            ) from exc
                        except BaseException:
                            lock.close()
                            raise
                        locks[job_dir] = lock
                    path.parent.mkdir(parents=True, exist_ok=True)
                with gitops.repo_lock(clone):
                    stage, reason, sha = add_detached(run, clone, repo, ref, path, env)
                    if stage:
                        _cleanup_partial(run, clone, path, env)
            except (OSError, subprocess.SubprocessError) as exc:
                if job_dir in locks:
                    with (
                        suppress(OSError, subprocess.SubprocessError),
                        gitops.repo_lock(clone),
                    ):
                        _cleanup_partial(run, clone, path, env)
                raise ReadRepoError(
                    repo,
                    f"checkout failed for {ref}: {_exception_reason(exc)}",
                    retryable=isinstance(exc, subprocess.TimeoutExpired),
                ) from exc
            if stage:
                raise ReadRepoError(
                    repo,
                    f"{stage} failed for {ref}: {reason}; {_token_evidence(env, repo)}",
                    retryable=stage == "fetch" and is_transient(reason or ""),
                )
            made.append(ReadCheckout(repo, ref, sha, path, clone))
        env["AUTOP_READ_REPOS"] = json.dumps(
            [
                {
                    "repo": item.repo,
                    "ref": item.ref,
                    "sha": item.sha,
                    "path": str(item.path),
                }
                for item in made
            ],
            separators=(",", ":"),
        )
        for item in made:
            env[f"AUTOP_READ_REPO_{_env_name(item.repo)}"] = str(item.path)
        yield made
    finally:
        for item in reversed(made):
            try:
                with gitops.repo_lock(item.clone):
                    remove_detached(run, item.clone, item.path, env)
            except (OSError, subprocess.SubprocessError):
                pass
        for job_dir, lock in locks.items():
            with _sweep_lock(job_dir.parent):
                try:
                    shutil.rmtree(job_dir, ignore_errors=True)
                finally:
                    lock.close()
        for clone in dict.fromkeys(item.clone for item in made):
            try:
                with gitops.repo_lock(clone):
                    run(
                        ["git", "worktree", "prune"],
                        cwd=clone,
                        env=env,
                        timeout=READ_TIMEOUT,
                    )
            except (OSError, subprocess.SubprocessError):
                pass


@contextmanager
def job_context(
    config,
    session,
    packet,
    base_env=None,
    *,
    broker_cls=TokenBroker,
    push_refs: str = "",
):
    """Broker, credential environment and read checkouts for a coding job.

    `push_refs` is the job's own branch allowance (runner#203): the broker
    holds it, so the git and gh shims fence pushes and `pr create` to the job
    branch whatever the agent does to its environment.
    """
    with broker_cls(
        session.client,
        session.job,
        on_stale=session.lose,
        read_repos=repositories(packet),
        push_refs=push_refs,
        **({"lease_lost": session.lost} if gitenv.RUNNER_PROFILE == "solo" else {}),
    ) as broker:
        env = job_env(broker, base_env)
        with ExitStack() as stack:
            try:
                made = stack.enter_context(
                    checkouts(config, packet, env, str(session.job["job_id"]))
                )
            except ReadRepoError as exc:
                yield (
                    None,
                    [],
                    Outcome(
                        "failed",
                        {"note": str(exc), "setup": "read_repo_checkout"},
                        retryable=exc.retryable,
                        effect_free=True,
                    ),
                )
                return
            else:
                yield env, made, None
