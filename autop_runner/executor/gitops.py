"""Git and worktree plumbing on the customer's clone.

Ported from dispatcher.py `_sh` (1401), `_head_sha` (1465), `_base_branch`
(1512), `_checkout_of` (1581), `_freshen` (1595), `WorktreePath` (1651),
`_worktree` / `_worktree_locked` (1695, 1862; stale-registration prune from
3c06dbd, #401), `_origin_branch_sha` (2152), the local half of
implement_suppression.py `_local_fingerprint` (ca2c722, #509),
`_receiver_generated_untracked` / `_wt_status_entries` / `_wt_clean` (18186),
and `preserve_unpublished_work` (6367).

Every git call runs with the job environment (`credentials/env.py`), so a
fetch, ls-remote or push authenticates through the per-job token broker as the
Coder App for this repository only.

Simplified from the core, deliberately: its handout/acquisition bookkeeping
(`_acquired_worktrees`, `_replacement_worktrees`, weakref finalizers) guarded
the receiver's many concurrent flows against each other. The plane now grants
one lease per job and one job per target, so the runner keeps a per-repo lock
(serialising `worktree add`/`fetch` on one clone) and an in-process busy set.
Receiver scratch is `.autop/` (D19) instead of `.autopilot/`.
"""

from __future__ import annotations

import hashlib
import logging
import pathlib
import re
import subprocess
import threading
import time
from contextlib import contextmanager

from autop_runner import gitenv
from autop_runner.credentials import broker as credential_broker

log = logging.getLogger("autop.runner.git")

# Reentrant, as the core's: review-worktree resolution holds it across
# `prepare_worktree`, which takes it again.
_repo_locks: dict[str, threading.RLock] = {}
_repo_locks_meta = threading.Lock()
_busy: set[str] = set()
_busy_lock = threading.Lock()

_FIREBASE_LOCAL_FILE_RE = re.compile(r"firebase\.local-[0-9]+\.json")
# Paths the runner (or ordinary gates) generate: never a human's local work.
RUNNER_GENERATED_ROOT_DIRS = (
    ".autop/",
    ".local/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".venv/",
)


class WorktreeBusyError(RuntimeError):
    """A worktree belongs to a running job and cannot be touched safely."""


def sh(
    args: list[str],
    cwd: str | None = None,
    env: dict | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    command_env = gitenv.runner_git_env(env)
    if args and pathlib.Path(args[0]).name == "git":
        target = pathlib.Path(cwd or pathlib.Path.cwd())
        index = 1
        # This internal wrapper accepts only -C before the subcommand. Other
        # global options could override the inspected paths or hardening.
        while args[index : index + 1] == ["-C"] and index + 1 < len(args):
            target = (target / args[index + 1]).resolve()
            index += 2
        if index >= len(args) or args[index].startswith("-"):
            raise gitenv.UnsafeRepositoryConfig("runner Git arguments")
        command_env = gitenv.runner_repository_env(
            target, env, status=args[index] == "status"
        )
    return subprocess.run(
        args,
        cwd=cwd,
        env=command_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def head_sha(wt, env=None) -> str:
    """The current HEAD sha of a worktree (empty on failure)."""
    p = sh(["git", "rev-parse", "HEAD"], cwd=str(wt), env=env)
    return p.stdout.strip() if p.returncode == 0 and isinstance(p.stdout, str) else ""


def base_branch(
    repo_dir: pathlib.Path, base: str | None = None, env: dict | None = None
) -> str:
    """The branch a feature branch is cut from: explicit `base`, else
    `origin/HEAD`, else `main` (an empty base would make `origin/` a bad ref)."""
    if base:
        return base
    p = sh(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"], cwd=str(repo_dir), env=env
    )
    ref = p.stdout.strip() if p.returncode == 0 else ""
    # Strip the known prefix: branch names may contain slashes.
    prefix = "refs/remotes/origin/"
    if ref.startswith(prefix):
        return ref[len(prefix) :]
    return "main"


def worktree_base(wt: pathlib.Path, repo_dir: pathlib.Path, env=None) -> str:
    """Keep the assigned implementation base through reuse and publication."""
    return base_branch(repo_dir, getattr(wt, "base", "") or None, env=env)


def checkout_of(
    repo_dir: pathlib.Path, branch: str, env: dict | None = None
) -> pathlib.Path | None:
    """Path of the worktree that already has `branch` checked out, if any."""
    p = sh(["git", "worktree", "list", "--porcelain"], cwd=str(repo_dir), env=env)
    path: str | None = None
    for line in p.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line == f"branch refs/heads/{branch}" and path:
            return pathlib.Path(path)
    return None


def origin_branch_sha(
    repo_dir: pathlib.Path, branch: str, env: dict | None = None
) -> str | None:
    """The authoritative remote branch SHA, "" if absent, None if unknown."""
    p = sh(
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
    if p.returncode == 2:
        return ""
    if p.returncode:
        log.warning(
            "worktree: could not resolve remote head for %s: %s", branch, p.stderr[:200]
        )
        return None
    fields = p.stdout.split()
    if len(fields) != 2 or not re.fullmatch(r"[0-9a-fA-F]{40,64}", fields[0]):
        log.warning("worktree: malformed remote head for %s", branch)
        return None
    return fields[0].lower()


def local_fingerprint(
    repo_dir: pathlib.Path, wt: pathlib.Path, branch: str, env: dict | None = None
) -> dict[str, str] | None:
    """The runner half of the core's `implement_suppression._local_fingerprint`
    (ca2c722, #509): the local branch SHA, the authoritative remote branch
    SHA ("" when proven absent), and a SHA-256 digest of the worktree's
    porcelain status. The plane stores it with an `unchanged` terminal and
    can never read this machine itself, so the evidence rides in the free-form
    terminal report. Only SHAs and a hash leave the machine, never git output.
    Any read that cannot prove its fact answers None (the plane fails open)."""
    head = sh(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=str(repo_dir),
        env=env,
    )
    sha = head.stdout.strip() if isinstance(head.stdout, str) else ""
    if head.returncode or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        return None
    ref = sh(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=str(wt), env=env)
    if ref.returncode or (ref.stdout or "").strip() != f"refs/heads/{branch}":
        return None
    remote = origin_branch_sha(repo_dir, branch, env=env)
    if remote is None:
        return None
    status = sh(["git", "status", "--porcelain=v1", "-z"], cwd=str(wt), env=env)
    if status.returncode or not isinstance(status.stdout, str):
        return None
    digest = hashlib.sha256(status.stdout.encode()).hexdigest()
    return {
        "branch": branch,
        "branch_sha": sha.lower(),
        "remote_branch_sha": remote,
        "worktree_status": f"{'dirty' if status.stdout else 'clean'}:{digest}",
    }


def runner_generated_untracked(path: str) -> bool:
    """Whether an untracked porcelain path is known local scratch."""
    parts = pathlib.PurePosixPath(path.rstrip("/")).parts
    pycache_directory = "__pycache__" in parts[:-1] or (
        path.endswith("/") and bool(parts) and parts[-1] == "__pycache__"
    )
    return (
        path.startswith(".ai/")
        or path.startswith(RUNNER_GENERATED_ROOT_DIRS)
        or pycache_directory
        or bool(_FIREBASE_LOCAL_FILE_RE.fullmatch(path))
    )


def wt_status_entries(
    wt_path: str, env: dict | None = None, *, include_ignored: bool = True
) -> list[str] | None:
    """The NUL-delimited porcelain listing (None = unknown)."""
    p = sh(
        [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            *(["--ignored=matching"] if include_ignored else []),
            "--ignore-submodules=none",
        ],
        cwd=wt_path,
        env=env,
    )
    if p.returncode:
        return None
    return [entry for entry in p.stdout.split("\0") if entry]


def wt_clean(
    wt_path: str, env: dict | None = None, *, include_ignored: bool = True
) -> bool:
    """Check for pending changes, allowing known runner scratch paths."""
    entries = wt_status_entries(wt_path, env=env, include_ignored=include_ignored)
    if entries is None:
        return False
    for entry in entries:
        if entry[:3] not in {"?? ", "!! "} or not runner_generated_untracked(entry[3:]):
            return False
    return True


def freshen(wt: pathlib.Path, base: str, env: dict | None = None) -> str:
    """Bring a branch worktree up to `origin/<base>`: 'fresh', 'merged',
    'conflict' (merge aborted, tree clean), or 'skipped' (fetch failed or the
    tree is dirty — never compare against a possibly stale ref)."""
    fetched = sh(["git", "fetch", "origin", base], cwd=str(wt), env=env)
    if fetched.returncode != 0:
        log.warning(
            "freshen: fetch origin %s failed in %s: %s",
            base,
            wt,
            fetched.stderr.strip()[:200],
        )
        return "skipped"
    ahead = sh(
        ["git", "rev-list", "--count", f"HEAD..origin/{base}"], cwd=str(wt), env=env
    )
    if ahead.returncode == 0 and ahead.stdout.strip() == "0":
        return "fresh"
    # `git merge` refuses on a dirty tree with an rc indistinguishable from a
    # conflict; leave that merge to the agent instead of sending it hunting.
    if not wt_clean(str(wt), env=env):
        log.info(
            "freshen: %s has uncommitted changes; leaving the merge to the agent", wt
        )
        return "skipped"
    r = sh(["git", "merge", "--no-edit", f"origin/{base}"], cwd=str(wt), env=env)
    if r.returncode == 0:
        return "merged"
    aborted = sh(["git", "merge", "--abort"], cwd=str(wt), env=env)
    if aborted.returncode != 0:
        log.warning(
            "freshen: merge --abort FAILED in %s; tree may be left half-merged", wt
        )
    return "conflict"


class WorktreePath(pathlib.Path):
    """The worktree handed to an agent, carrying how current it is."""

    freshness: str = "skipped"
    base: str = ""
    reused: bool = False
    remote_branch_preexisted: bool = False
    remote_branch_absence_proven: bool = True
    # Set by review-worktree freshening: the branch revision checked out before
    # a local base merge, and the HEAD handed to the agent after it.
    source_sha: str = ""
    freshened_sha: str = ""
    # A detached finalizer tree records the remote ref it was cut from.
    detached_from: str = ""
    # Directory name a local-only leftover was moved to before this fresh
    # tree was cut (`implement_reuse.set_aside_residue`, D105).
    set_aside: str = ""


@contextmanager
def repo_lock(repo_dir: pathlib.Path):
    key = str(repo_dir.resolve())
    with _repo_locks_meta:
        lock = _repo_locks.setdefault(key, threading.RLock())
    with lock:
        yield


@contextmanager
def busy(wt: pathlib.Path):
    """Mark a worktree in use by this job for its whole run."""
    key = str(wt)
    with _busy_lock:
        if key in _busy:
            raise WorktreeBusyError(f"worktree {wt} is in use by another job")
        _busy.add(key)
    try:
        yield
    finally:
        with _busy_lock:
            _busy.discard(key)


def is_busy(wt: pathlib.Path) -> bool:
    """Whether a running job on this runner holds the worktree."""
    with _busy_lock:
        return str(wt) in _busy


def worktree_path(repo_dir: pathlib.Path, branch: str) -> pathlib.Path:
    return repo_dir.parent / f"{repo_dir.name}--{branch.replace('/', '-')}"


def prepare_worktree(
    repo_dir: pathlib.Path,
    branch: str,
    *,
    create: bool,
    freshen_base: bool = False,
    base: str | None = None,
    env: dict | None = None,
    fetch: bool = True,
) -> WorktreePath:
    """Resolve/create the worktree for `branch` (the core's `_worktree`).

    New branches are cut from `origin/<base>` (never the checkout's stale local
    HEAD — the core's 2026-07-28 incident), or from `origin/<branch>` when the
    remote already has that branch, so a collaborator's commits are kept.
    ``fetch=False`` is for credential-free, disposable worktrees whose caller
    has already verified the local remote-tracking base; it performs no remote
    operation and never freshens a reused tree.
    """
    if not fetch:
        return _prepare_local_worktree(repo_dir, branch, base or "main", env)
    with repo_lock(repo_dir):
        wt = worktree_path(repo_dir, branch)
        existing = checkout_of(repo_dir, branch, env=env)
        # Decided once, from this locked read: a checkout that was live here
        # never qualifies as stale later in the call (the core's guard).
        stale_checkout = (
            create
            and existing is not None
            and existing != repo_dir
            and not existing.exists()
        )
        if existing is not None and existing != repo_dir and existing.exists():
            wt = existing
        elif stale_checkout:
            # A deleted linked-worktree directory leaves its administrative
            # record behind, so git still refuses to check the branch out
            # elsewhere and every later `worktree add` fails (core #401). The
            # list read above proves this exact branch was registered at a
            # path that no longer exists, so pruning is metadata recovery, not
            # removal of a live checkout. It runs under the repo lock; if prune
            # itself fails, the add below stays the authoritative result and
            # its failure reaches the plane as a typed setup refusal.
            pruned = sh(["git", "worktree", "prune"], cwd=str(repo_dir), env=env)
            if pruned.returncode != 0:
                log.warning(
                    "worktree: could not prune stale registration for %s in %s: %s",
                    branch,
                    repo_dir,
                    (pruned.stderr or "").strip()[:200],
                )
        with _busy_lock:
            if str(wt) in _busy:
                raise WorktreeBusyError(f"worktree {wt} is in use by another job")
        err = ""
        freshness = "skipped"
        freshened_base = base or ""
        reused = False
        remote_ref = f"refs/remotes/origin/{branch}"
        remote_branch_preexisted = False
        remote_branch_absence_proven = True
        if wt.exists():
            reused = True
            sh(["git", "checkout", branch], cwd=str(wt), env=env)
            sh(["git", "pull", "--ff-only", "origin", branch], cwd=str(wt), env=env)
            if freshen_base:
                freshened_base = base_branch(repo_dir, base, env=env)
                freshness = freshen(wt, freshened_base, env=env)
        elif create:
            base_name = base_branch(repo_dir, base, env=env)
            freshened_base = base_name
            # Ask the server: a fetch refspec may omit the branch while still
            # succeeding, so a remote-tracking ref cannot prove absence.
            remote_sha = origin_branch_sha(repo_dir, branch, env=env)
            remote_branch_preexisted = bool(remote_sha)
            remote_branch_absence_proven = remote_sha == ""
            refspecs = [f"+refs/heads/{base_name}:refs/remotes/origin/{base_name}"]
            if remote_branch_preexisted:
                refspecs.append(f"+refs/heads/{branch}:{remote_ref}")
            fetched = sh(
                ["git", "fetch", "origin", *refspecs], cwd=str(repo_dir), env=env
            )
            if fetched.returncode != 0:
                remote_branch_absence_proven = False
                log.warning(
                    "worktree: fetch origin failed in %s; %s may be cut from a "
                    "stale origin/%s",
                    repo_dir,
                    branch,
                    base_name,
                )
            if stale_checkout and remote_branch_absence_proven:
                # The only case where deleting the old local ref is safe: git
                # said it belonged to a vanished checkout, and both the
                # authoritative ls-remote and the exact-ref fetch prove origin
                # has no feature branch to preserve. Recovery then starts from
                # the current base instead of silently reviving an
                # inaccessible stale local head. Any doubt keeps the ref.
                deleted = sh(
                    ["git", "branch", "-D", branch], cwd=str(repo_dir), env=env
                )
                if deleted.returncode != 0:
                    raise RuntimeError(
                        f"could not remove stale local branch {branch} after "
                        f"worktree prune: {(deleted.stderr or '').strip()[:200]}"
                    )
            start_ref = (
                f"origin/{branch}"
                if remote_branch_preexisted
                else f"origin/{base_name}"
            )
            r = sh(
                ["git", "worktree", "add", "-b", branch, str(wt), start_ref],
                cwd=str(repo_dir),
                env=env,
            )
            err = r.stderr
            if r.returncode != 0:  # branch already exists locally → check it out
                reused = True
                sh(["git", "fetch", "origin", branch], cwd=str(repo_dir), env=env)
                r = sh(
                    ["git", "worktree", "add", str(wt), branch],
                    cwd=str(repo_dir),
                    env=env,
                )
                err = r.stderr
            freshness = "fresh"
        else:
            sh(["git", "fetch", "origin", branch], cwd=str(repo_dir), env=env)
            r = sh(
                ["git", "worktree", "add", str(wt), branch], cwd=str(repo_dir), env=env
            )
            err = r.stderr
        if not wt.exists():
            raise RuntimeError(f"worktree for {branch} missing at {wt}: {err.strip()}")
        # `worktree add -b … origin/<base>` records origin/<base> as upstream;
        # once the feature branch exists remotely, track it instead.
        if (
            sh(
                ["git", "show-ref", "--verify", "--quiet", remote_ref],
                cwd=str(wt),
                env=env,
            ).returncode
            == 0
        ):
            tracked = sh(
                ["git", "branch", f"--set-upstream-to=origin/{branch}", branch],
                cwd=str(wt),
                env=env,
            )
            if tracked.returncode != 0:
                log.warning("worktree: could not set %s upstream in %s", branch, wt)
        out = WorktreePath(wt)
        out.freshness = freshness
        out.base = freshened_base
        out.reused = reused
        out.remote_branch_preexisted = remote_branch_preexisted
        out.remote_branch_absence_proven = remote_branch_absence_proven
        return out


def _prepare_local_worktree(
    repo_dir: pathlib.Path, branch: str, base: str, env: dict | None
) -> WorktreePath:
    """Create a disposable branch from an already-verified local origin ref."""
    with repo_lock(repo_dir):
        wt = worktree_path(repo_dir, branch)
        existing = checkout_of(repo_dir, branch, env=env)
        occupied = (
            existing
            if existing is not None and existing != repo_dir and existing.exists()
            else wt
        )
        with _busy_lock:
            if str(occupied) in _busy:
                raise WorktreeBusyError(f"worktree {occupied} is in use by another job")
        if occupied.exists():
            sh(
                ["git", "worktree", "remove", "--force", str(occupied)],
                cwd=str(repo_dir),
                env=env,
            )
        sh(["git", "worktree", "prune"], cwd=str(repo_dir), env=env)
        sh(["git", "branch", "-D", branch], cwd=str(repo_dir), env=env)
        result = sh(
            ["git", "worktree", "add", "-b", branch, str(wt), f"origin/{base}"],
            cwd=str(repo_dir),
            env=env,
        )
        if result.returncode != 0 or not wt.exists():
            raise RuntimeError(
                f"worktree for {branch} missing at {wt}: "
                f"{(result.stderr or '').strip()}"
            )
        out = WorktreePath(wt)
        out.freshness, out.base = "fresh", base
        return out


def remove_worktree(
    repo_dir: pathlib.Path, wt: pathlib.Path, branch: str, env: dict | None
) -> None:
    """Remove one disposable worktree and its local branch, best effort."""
    with repo_lock(repo_dir):
        commands = (
            ["git", "worktree", "remove", "--force", str(wt)],
            ["git", "branch", "-D", branch],
        )
        for args in commands:
            try:
                result = sh(args, cwd=str(repo_dir), env=env)
                if result.returncode:
                    raise RuntimeError((result.stderr or "").strip()[:200])
            except gitenv.UnsafeRepositoryConfig:
                raise
            except Exception as exc:  # noqa: BLE001 - cleanup never masks outcome
                log.warning(
                    "worktree cleanup failed in %s: %s: %r", repo_dir, args, exc
                )


PRESERVE_COMMIT_MESSAGE = (
    "chore(wip): preserve unpublished work for #{issue}\n\n"
    "Recovered by the runner after a run ended without publishing — "
    "typically an agent that backgrounded its gates and ended the turn, "
    "which in headless mode ends the process. Committed so a disposable "
    "worktree cannot take the work with it.\n\n"
    "UNVERIFIED: no gate is known to have passed against this tree. "
    "Whoever resumes must run the repository gates first and treat "
    "every file here as a draft. No PR was opened for the same reason."
)


def preserved_files_note(git, wt: pathlib.Path, base: str) -> str:
    """What the recovery commit carries: `git diff --cached --name-status`
    against `origin/<base>` when the worktree knows its base (else against
    HEAD, the uncommitted part alone), each path flagged when the staged
    spec's tasks.md never names it. Control C77 (mail-admin#94): an
    auth-faking module rode along with the recovered work and only a full
    read of the commit revealed it; the message now says so up front."""
    ref = ""
    listed = None
    if base:
        ref = base if base.startswith("origin/") else f"origin/{base}"
        diff = git(["git", "diff", "--cached", "--name-status", ref])
        if diff.returncode == 0:
            listed = diff.stdout
    if listed is None:
        ref = "HEAD"
        diff = git(["git", "diff", "--cached", "--name-status", "HEAD"])
        listed = diff.stdout if diff.returncode == 0 else ""
    lines = [line for line in listed.splitlines() if line.strip()]
    if not lines:
        return ""
    try:
        tasks = (wt / ".autop" / "spec" / "tasks.md").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        tasks = ""
    rows = []
    for line in lines[:200]:
        status, _, rest = line.partition("\t")
        path = rest.split("\t")[-1].strip()
        flag = " (not named in tasks.md)" if tasks and path not in tasks else ""
        rows.append(f"  {status.strip()[:1]} {path}{flag}")
    if len(lines) > 200:
        rows.append(f"  … {len(lines) - 200} more")
    return f"\n\nFiles changed against {ref}:\n" + "\n".join(rows)


def preserve_unpublished_work(
    repo: str,
    issue: int,
    branch: str,
    wt: pathlib.Path,
    *,
    env: dict,
    timeout_seconds: float | None = None,
    remote_branch: str | None = None,
    message: str | None = None,
    preserve_label: str | None = None,
) -> str | None:
    """Commit and push whatever a stalled run left behind; the pushed branch or
    None. Deterministic on purpose, and never opens a PR (the work passed no
    gate). The push goes through the job's credential helper.

    `remote_branch` (the worktree reaper, spec 306): push `HEAD` to that new
    branch instead of `branch` itself, without `-u` and never forced, so a
    merged or closed PR's deleted head branch is not recreated and an open
    PR's head never moves; `message` replaces the implement wording.

    `preserve_label` (R029, an open PR's review round): the same separate,
    never-forced push, to `preserve_ref_name(label, <recovery commit>)`,
    named only once the commit exists."""
    deadline = (
        time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    )

    def git(args, command_env=env):
        kwargs = {}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout_seconds)
            kwargs["timeout"] = remaining
        return sh(args, cwd=str(wt), env=command_env, **kwargs)

    status = git(["git", "status", "--porcelain"])
    if status.returncode != 0:
        log.warning("preserve: status failed in %s; nothing saved", wt)
        return None
    if status.stdout.strip():
        if git(["git", "add", "-A"]).returncode != 0:
            log.warning("preserve: git add failed in %s; nothing saved", wt)
            return None
        note = preserved_files_note(git, wt, getattr(wt, "base", "") or "")
        commit = git(
            [
                "git",
                "commit",
                "-m",
                (message or PRESERVE_COMMIT_MESSAGE.format(issue=issue)) + note,
            ]
        )
        if commit.returncode != 0:
            log.warning("preserve: commit failed in %s", wt)
            return None
    if preserve_label is not None and remote_branch is None:
        head = git(["git", "rev-parse", "HEAD"])
        remote_branch = preserve_ref_name(
            preserve_label, head.stdout.strip() if head.returncode == 0 else ""
        )
        if remote_branch is None:
            log.warning("preserve: no preservation ref for %s in %s", repo, wt)
            return None
    target = remote_branch or branch
    with credential_broker.scoped_push_env(env, f"refs/heads/{target}") as push_env:
        push = git(
            ["git", "push", "origin", f"HEAD:refs/heads/{remote_branch}"]
            if remote_branch
            else ["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}"],
            push_env,
        )
    if push.returncode != 0:
        log.warning("preserve: push failed for %s@%s", repo, target)
        return None
    log.info("preserve: pushed unpublished work for %s#%s to %s", repo, issue, target)
    return target


def preserve_ref_name(label: str, sha: str) -> str | None:
    """`attempt-preserve/<label>-<sha12>`: the core's preservation namespace
    (`_attempt_preserve_branch`), content-addressed so a repeated push of the
    same commit is a no-op rather than a conflict. None for an unusable
    label or SHA."""
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha or ""):
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip(".-")
    return f"attempt-preserve/{safe}-{sha[:12].lower()}" if safe else None
