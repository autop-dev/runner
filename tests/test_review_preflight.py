"""Typed review-worktree preflight (core 0272b4b #397, e36f1fc #402).

Ported from the core's test_dispatcher.py preflight tests; Git is faked at
`gitops.sh` for the probe classifications (decisions and argv), and real git
against a local bare origin proves the foreign / dirty / missing readings.
"""

from __future__ import annotations

import pathlib
import subprocess

import pytest

from autop_runner.executor import gitops
from autop_runner.executor import review_preflight as rp
from autop_runner.executor.outcome import RunOutcome

PORCELAIN = [
    "git",
    "status",
    "--porcelain=v1",
    "--untracked-files=all",
    "--ignore-submodules=none",
]
SYNCED = {
    ("git", "fetch", "origin", "feat/x"),
    ("git", "rev-parse", "--verify", "origin/feat/x"),
    ("git", "reset", "--hard", "origin/feat/x"),
}


def _cp(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def _fake_sh(monkeypatch, answer):
    calls = []

    def sh(args, cwd=None, env=None, **_):
        calls.append(list(args))
        return answer(list(args))

    monkeypatch.setattr(gitops, "sh", sh)
    return calls


def _checkout(tmp_path: pathlib.Path) -> pathlib.Path:
    (tmp_path / ".git").write_text("gitdir: fake\n")
    return tmp_path


# ── probe classification (faked git) ─────────────────────────────────────────


def test_reset_reports_the_git_inspection_that_failed(monkeypatch, tmp_path):
    """A failed preparation says which Git read failed instead of saying dirty."""

    def answer(args):
        if args == ["git", "branch", "--show-current"]:
            return _cp("feat/x\n")
        if args == ["git", "fetch", "origin", "feat/x"]:
            return _cp(rc=128, stderr="fatal: cannot lock ref 'origin/feat/x'")
        pytest.fail(f"unexpected Git command: {args}")

    _fake_sh(monkeypatch, answer)
    failure = rp.reset_review_worktree(
        _checkout(tmp_path), tmp_path, "feat/x", "job-1", env={}
    )
    assert failure.kind == "worktree_probe_failed"
    assert "could not fetch `feat/x`" in failure.detail
    assert "command `git fetch origin feat/x`" in failure.detail
    assert "rc=128" in failure.detail and "cannot lock ref" in failure.detail


def test_resolve_reports_the_branch_inspection_stderr(monkeypatch, tmp_path):
    repo = tmp_path / "app"
    repo.mkdir()
    wt = gitops.worktree_path(repo, "feat/x")
    wt.mkdir()
    monkeypatch.setattr(gitops, "checkout_of", lambda *a, **k: wt)
    _fake_sh(monkeypatch, lambda args: _cp(rc=128, stderr="fatal: index.lock exists"))
    _, failure = rp.review_worktree(repo, "feat/x", "job-1", env={})
    assert failure.kind == "worktree_probe_failed"
    assert "branch inspection failed" in failure.detail
    assert "command `git branch --show-current`" in failure.detail
    assert "rc=128" in failure.detail and "index.lock exists" in failure.detail


def test_a_failed_clean_is_dirty_only_when_porcelain_proves_residue(
    monkeypatch, tmp_path
):
    def answer(args):
        if args == ["git", "branch", "--show-current"]:
            return _cp("feat/x\n")
        if tuple(args) in SYNCED:
            return _cp()
        if args == ["git", "clean", "-fd"]:
            return _cp(rc=1, stderr="warning: clean stopped")
        if args == PORCELAIN:
            return _cp(" M tracked.py\n?? scratch.txt\n")
        pytest.fail(f"unexpected Git command: {args}")

    _fake_sh(monkeypatch, answer)
    failure = rp.reset_review_worktree(
        _checkout(tmp_path), tmp_path, "feat/x", "job-1", env={}
    )
    assert failure.kind == "worktree_dirty"
    assert "git status --porcelain: M tracked.py ?? scratch.txt" in failure.detail
    assert "clean failed" in failure.detail


@pytest.mark.parametrize(
    ("porcelain", "kind"),
    [
        (_cp(rc=128, stderr="fatal: index.lock exists"), "worktree_probe_failed"),
        (_cp(""), "worktree_probe_failed"),
    ],
)
def test_a_failed_clean_without_proven_residue_is_a_probe_failure(
    monkeypatch, tmp_path, porcelain, kind
):
    def answer(args):
        if args == ["git", "branch", "--show-current"]:
            return _cp("feat/x\n")
        if tuple(args) in SYNCED:
            return _cp()
        if args == ["git", "clean", "-fd"]:
            return _cp(rc=1, stderr="warning: clean stopped")
        if args == PORCELAIN:
            return porcelain
        pytest.fail(f"unexpected Git command: {args}")

    _fake_sh(monkeypatch, answer)
    failure = rp.reset_review_worktree(
        _checkout(tmp_path), tmp_path, "feat/x", "job-1", env={}
    )
    assert failure.kind == kind
    if porcelain.returncode:
        assert "command `git status --porcelain=v1 --untracked-files=all" in (
            failure.detail
        )
        assert "index.lock exists" in failure.detail
    else:
        assert "git status --porcelain was clean" in failure.detail


def test_a_broken_gitdir_link_is_a_probe_failure(monkeypatch, tmp_path):
    (tmp_path / ".git").write_text("gitdir: /missing/worktree/gitdir\n")

    def answer(args):
        assert args == ["git", "branch", "--show-current"]
        return _cp(rc=128, stderr="fatal: not a git repository: /missing/worktree")

    _fake_sh(monkeypatch, answer)
    failure = rp.reset_review_worktree(tmp_path, tmp_path, "feat/x", "job-1", env={})
    assert failure.kind == "worktree_probe_failed"
    assert "not a git repository" in failure.detail


def test_a_checkout_without_git_metadata_is_missing(tmp_path):
    failure = rp.reset_review_worktree(tmp_path, tmp_path, "feat/x", "job-1")
    assert failure.kind == "worktree_missing"


def test_an_unresolvable_absent_checkout_is_missing(monkeypatch, tmp_path):
    """An absent derived checkout is not reported as a failed Git probe."""
    repo = tmp_path / "app"
    repo.mkdir()

    def boom(*a, **k):
        raise RuntimeError("git worktree add could not recreate the checkout")

    monkeypatch.setattr(rp, "review_worktree", boom)
    _, failure = rp.prepare_review_worktree(repo, "feat/x", "job-1", env={})
    assert failure.kind == "worktree_missing"
    assert "could not be resolved" in failure.detail


def test_a_busy_worktree_stays_contention(monkeypatch, tmp_path):
    def busy(*a, **k):
        raise gitops.WorktreeBusyError("worktree in use")

    monkeypatch.setattr(rp, "review_worktree", busy)
    with pytest.raises(gitops.WorktreeBusyError):
        rp.prepare_review_worktree(tmp_path, "feat/x", "job-1")


def test_probe_detail_redacts_credentials():
    """Probe diagnostics cannot copy a job token or a credentialed URL."""
    token = "ghs_" + "a" * 36
    detail = rp.probe_detail(
        ["git", "fetch", "origin"],
        _cp(
            rc=128,
            stderr=f"fatal: auth {token} failed for https://x:{token}@github.com/a/b",
        ),
    )
    assert token not in detail and "[REDACTED]" in detail


# ── one repair, one retry (address_review's preflight) ──────────────────────


@pytest.mark.parametrize("kind", ["worktree_missing", "worktree_probe_failed"])
def test_a_recoverable_failure_is_repaired_and_retried_once(
    monkeypatch, tmp_path, kind
):
    results = [(tmp_path, rp.PreflightFailure(kind, "locked")), (tmp_path, None)]
    repairs = []
    monkeypatch.setattr(rp, "prepare_review_worktree", lambda *a, **k: results.pop(0))
    monkeypatch.setattr(
        rp, "repair_review_worktree", lambda *a, **k: repairs.append(a) or None
    )
    assert rp.prepare_with_recovery(tmp_path, "feat/x", "job-1") == (tmp_path, None)
    assert len(repairs) == 1 and results == []


def test_a_persistent_failure_records_the_recovery_attempt(monkeypatch, tmp_path):
    failure = rp.PreflightFailure("worktree_probe_failed", "status failed: rc=128")
    monkeypatch.setattr(
        rp, "prepare_review_worktree", lambda *a, **k: (tmp_path, failure)
    )
    monkeypatch.setattr(
        rp,
        "repair_review_worktree",
        lambda *a, **k: "git worktree repair failed: rc=1: lock held",
    )
    _, final = rp.prepare_with_recovery(tmp_path, "feat/x", "job-1")
    assert final.kind == "worktree_probe_failed"
    assert "status failed" in final.detail
    assert "recovery attempt: git worktree repair failed" in final.detail


@pytest.mark.parametrize("kind", ["worktree_dirty", "foreign"])
def test_dirt_and_foreign_checkouts_are_never_repaired(monkeypatch, tmp_path, kind):
    failure = rp.PreflightFailure(kind, "evidence")
    monkeypatch.setattr(
        rp, "prepare_review_worktree", lambda *a, **k: (tmp_path, failure)
    )
    monkeypatch.setattr(
        rp,
        "repair_review_worktree",
        lambda *a, **k: pytest.fail("residue must not be repaired away"),
    )
    assert rp.prepare_with_recovery(tmp_path, "feat/x", "job-1") == (
        tmp_path,
        failure,
    )


def test_a_retry_keeps_the_porcelain_proof_whole():
    """AC4 of #397: recovery text cannot displace verified residue evidence."""
    failure = rp.PreflightFailure(
        "worktree_dirty",
        "review worktree clean failed at `"
        + "/very-long-segment" * 30
        + "`: rc=1: "
        + "cleanup failure " * 30
        + "; git status --porcelain: M tracked.py",
    )
    final = rp.with_recovery_detail(
        failure, "git worktree repair failed: rc=1: " + "locked " * 60
    )
    assert "git status --porcelain: M tracked.py" in final.detail


def test_the_repair_runs_git_worktree_repair_in_the_clone(monkeypatch, tmp_path):
    calls = _fake_sh(monkeypatch, lambda args: _cp(rc=1, stderr="fatal: busy"))
    reason = rp.repair_review_worktree(tmp_path)
    assert calls == [["git", "worktree", "repair"]]
    assert reason == "git worktree repair failed: rc=1: fatal: busy"


# ── headlines (e36f1fc) ──────────────────────────────────────────────────────


def test_typed_preflight_headlines_carry_their_code():
    dirty = RunOutcome(False, "x", subtype="worktree_dirty")
    assert dirty.headline() == (
        "worktree_dirty: review worktree has verified unpublished residue."
    )
    probe = RunOutcome(
        False, "x", subtype="worktree_probe_failed", completion_detail="rc=128"
    )
    assert probe.headline() == "worktree_probe_failed: rc=128."
    # implement's own worktree_missing has no detail and keeps its result.
    missing = RunOutcome(
        False, "worktree for b unavailable", subtype="worktree_missing"
    )
    assert missing.headline() == "worktree for b unavailable"


def test_stdout_tail_never_crosses_the_wire():
    wire = RunOutcome(False, "x", stdout_tail="transcript").to_wire()
    assert "stdout_tail" not in wire
    assert wire["review_worktree_exists"] is None


# ── real git ─────────────────────────────────────────────────────────────────


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path, fixture_file_transport):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    (seed / "a.py").write_text("a\n")
    git(seed, *ident, "add", "-A")
    git(seed, *ident, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    git(seed, "push", "-q", "origin", "main:feat/x")
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = ws / "app"
    git(ws, "clone", "-q", str(origin), str(repo))
    return repo


def test_a_clean_other_branch_checkout_is_foreign(clone):
    wt = gitops.worktree_path(clone, "feat/x")
    git(clone, "worktree", "add", "-q", "-b", "other", str(wt), "origin/main")
    _, failure = rp.prepare_review_worktree(clone, "feat/x", "job-1")
    assert failure.kind == "foreign"
    assert "found `other`" in failure.detail
    assert "git status --porcelain was clean" in failure.detail


def test_an_other_branch_checkout_with_residue_is_dirty(clone):
    wt = gitops.worktree_path(clone, "feat/x")
    git(clone, "worktree", "add", "-q", "-b", "other", str(wt), "origin/main")
    (wt / "scratch.txt").write_text("left behind\n")
    _, failure = rp.prepare_review_worktree(clone, "feat/x", "job-1")
    assert failure.kind == "worktree_dirty"
    assert "git status --porcelain: ?? scratch.txt" in failure.detail


def test_a_healthy_checkout_is_resolved_and_reset(clone):
    wt, failure = rp.prepare_with_recovery(clone, "feat/x", "job-1")
    assert failure is None
    assert git(wt, "branch", "--show-current") == "feat/x"
    (wt / "junk.txt").write_text("x\n")
    again, failure = rp.prepare_with_recovery(clone, "feat/x", "job-1")
    assert failure is None and again == wt
    assert not (wt / "junk.txt").exists()  # reset + clean restored it


def test_a_deleted_registered_checkout_is_missing_not_dirty(clone, monkeypatch):
    """The derived tree vanished but git still lists it: one repair and one
    retry run, and what is left is a recoverable `worktree_missing` (the core
    repairs the registry; it does not prune a registration here)."""
    wt, failure = rp.prepare_with_recovery(clone, "feat/x", "job-1")
    assert failure is None
    subprocess.run(["rm", "-rf", str(wt)], check=True)
    real, repairs = rp.repair_review_worktree, []
    monkeypatch.setattr(
        rp, "repair_review_worktree", lambda *a, **k: repairs.append(a) or real(*a, **k)
    )
    _, failure = rp.prepare_with_recovery(clone, "feat/x", "job-1")
    assert failure is not None and failure.kind == "worktree_missing"
    assert len(repairs) == 1


def test_the_base_clones_own_branch_is_refused_without_repair(clone, monkeypatch):
    """mail-web#1452: a release PR's head is `main`, the branch the base
    clone has checked out. Git refuses a second checkout of it, which used to
    read as `worktree_missing` after a pointless repair; it is `base_checkout`,
    and the base clone is left alone."""
    monkeypatch.setattr(
        rp,
        "repair_review_worktree",
        lambda *a, **k: pytest.fail("the base clone's branch is never repaired"),
    )
    head = git(clone, "rev-parse", "HEAD")
    wt, failure = rp.prepare_with_recovery(clone, "main", "job-1")
    assert failure.kind == "base_checkout"
    assert f"`main` is the base clone's own checkout at `{clone}`" in failure.detail
    assert wt != clone and not wt.exists()
    assert git(clone, "branch", "--show-current") == "main"
    assert git(clone, "rev-parse", "HEAD") == head
