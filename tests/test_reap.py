"""The `reap_worktrees` executor (spec 306 adapted to Autop, D94 item 4).

Real git end to end: a bare local origin (with `refs/pull/<n>/head` refs as
GitHub keeps them), the customer's clone, and sibling worktrees in every
state the reaper distinguishes; the worker's lease session against the fake
plane. The clock is injected to age worktrees; no network, no `gh`.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import gitops
from autop_runner.executor.reap import Reaper, make_reap_worktrees_executor
from autop_runner.executor.registry import build_executors
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

ID = ("-c", "user.email=t@t", "-c", "user.name=t")
LATER = 30 * 86_400  # the "stalled" clock offset: well past 7 days


def git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def world(tmp_path, fixture_file_transport):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("app\n")
    (seed / ".gitignore").write_text(".env\nnode_modules/\n")
    git(seed, *ID, "add", "-A")
    git(seed, *ID, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = ws / "app"
    git(ws, "clone", "-q", str(origin), str(clone))
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {"acme/app": {"workspace": str(clone)}},
            "runtimes": ["claude"],
        }
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    base_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "agent",
        "GIT_AUTHOR_EMAIL": "a@a",
        "GIT_COMMITTER_NAME": "agent",
        "GIT_COMMITTER_EMAIL": "a@a",
    }

    def worktree(branch: str, *, push=False, files=None) -> tuple[pathlib.Path, str]:
        wt = gitops.worktree_path(clone, branch)
        git(clone, "fetch", "-q", "origin")
        git(clone, "worktree", "add", "-q", "-b", branch, str(wt), "origin/main")
        for name, text in (files or {f"{branch.replace('/', '_')}.py": "x\n"}).items():
            (wt / name).write_text(text)
        git(wt, *ID, "add", "-A")
        git(wt, *ID, "commit", "-qm", f"work on {branch}")
        if push:
            git(wt, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return wt, git(wt, "rev-parse", "HEAD")

    def pull_ref(number: int, sha: str) -> None:
        """GitHub's `refs/pull/<n>/head`, which outlives the head branch."""
        git(origin, "update-ref", f"refs/pull/{number}/head", sha)

    def delete_remote(branch: str) -> None:
        git(origin, "update-ref", "-d", f"refs/heads/{branch}")

    def run(*, offset: float = 0.0, **reap):
        plane = FakePlane()
        plane.add_job(
            "reap_worktrees",
            repo={"id": 1, "full_name": "acme/app", "default_branch": "main"},
            runner_id="runner-1",
            min_protocol=5,
            reap={"prs": {}, "closed_issues": [], "busy_branches": [], **reap},
        )
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        executor = make_reap_worktrees_executor(
            config, settings, base_env, clock=lambda: time.time() + offset
        )
        worker = Worker(
            client, {}, sleep=lambda _: None, executors={"reap_worktrees": executor}
        )
        job = client.claim(wait_seconds=0, request_id=f"req-{time.time_ns()}")["job"]
        worker.execute(job)
        report = plane.terminal[job["attempt_id"]]
        return SimpleNamespace(
            report=report,
            reap=report.get("outcome", {}).get("reap", {}),
            events=plane.events.get(job["attempt_id"], []),
        )

    return SimpleNamespace(
        tmp=tmp_path,
        origin=origin,
        clone=clone,
        worktree=worktree,
        pull_ref=pull_ref,
        delete_remote=delete_remote,
        run=run,
        config=config,
        settings=settings,
        base_env=base_env,
    )


def remote_refs(world) -> dict[str, str]:
    out = git(world.origin, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1) for line in out.splitlines())


def local_branches(world) -> set[str]:
    return set(git(world.clone, "branch", "--format=%(refname:short)").split())


def by_name(entries) -> dict[str, dict]:
    return {e["branch"]: e for e in entries}


# ── finished work: merged / closed PRs, closed issues ────────────────────────


def test_a_squash_merged_branch_is_removed_by_its_pr_head(world):
    """The core's reaper was dead here: the head branch is gone, so the
    commits are on no origin branch — but `refs/pull/1/head` holds them."""
    wt, sha = world.worktree("feat/issue-1", push=True)
    world.pull_ref(1, sha)
    world.delete_remote("feat/issue-1")
    r = world.run(
        prs={"feat/issue-1": {"number": 1, "state": "merged", "head_sha": sha}}
    )
    assert r.report["action"] == "complete", r.report
    [entry] = r.reap["removed"]
    assert entry["reason"] == "merged" and entry["pr"] == 1
    assert entry["worktree"] == "app--feat-issue-1"
    assert not wt.exists()
    assert "feat/issue-1" not in local_branches(world)
    assert r.reap["counts"]["removed"] == 1


def test_a_tip_behind_the_pr_head_is_proven_through_refs_pull(world):
    """The local tip is an ancestor of the PR head (the agent's last push was
    never pulled back); the plane's head SHA differs, so git fetches it."""
    wt, sha = world.worktree("feat/issue-2", push=True)
    ahead = world.tmp / "ahead"
    git(world.tmp, "clone", "-q", str(world.origin), str(ahead))
    git(ahead, "checkout", "-q", "feat/issue-2")
    (ahead / "more.py").write_text("y\n")
    git(ahead, *ID, "add", "-A")
    git(ahead, *ID, "commit", "-qm", "more")
    head = git(ahead, "rev-parse", "HEAD")
    git(ahead, "push", "-q", "origin", "HEAD:refs/pull/2/head")
    world.delete_remote("feat/issue-2")
    r = world.run(
        prs={"feat/issue-2": {"number": 2, "state": "merged", "head_sha": head}}
    )
    assert [e["reason"] for e in r.reap["removed"]] == ["merged"]
    assert not wt.exists()
    assert sha != head


def test_a_closed_unmerged_pr_is_removed_as_closed(world):
    wt, sha = world.worktree("feat/issue-3", push=True)
    world.pull_ref(3, sha)
    world.delete_remote("feat/issue-3")
    r = world.run(
        prs={"feat/issue-3": {"number": 3, "state": "closed", "head_sha": sha}}
    )
    assert [e["reason"] for e in r.reap["removed"]] == ["closed"]
    assert not wt.exists()


def test_commits_after_the_merged_head_are_kept_while_recent(world):
    wt, sha = world.worktree("feat/issue-4", push=True)
    world.pull_ref(4, sha)
    world.delete_remote("feat/issue-4")
    (wt / "late.py").write_text("late\n")
    git(wt, *ID, "add", "-A")
    git(wt, *ID, "commit", "-qm", "after the merge")
    r = world.run(
        prs={"feat/issue-4": {"number": 4, "state": "merged", "head_sha": sha}}
    )
    [kept] = r.reap["kept"]
    assert kept["reason"] == "commits absent from its PR" and kept["pr"] == 4
    assert wt.exists() and r.reap["removed"] == []


def test_an_unreadable_pr_head_keeps_the_tree(world):
    """No `refs/pull/5/head` on origin: the ancestry proof fails closed."""
    wt, _sha = world.worktree("feat/issue-5")
    r = world.run(
        prs={"feat/issue-5": {"number": 5, "state": "merged", "head_sha": "a" * 40}}
    )
    assert [k["reason"] for k in r.reap["kept"]] == ["could not check remote state"]
    assert wt.exists()


def test_a_closed_issue_without_a_pr_removes_a_published_branch(world):
    wt, _sha = world.worktree("feat/issue-6", push=True)
    r = world.run(closed_issues=[6])
    assert [e["reason"] for e in r.reap["removed"]] == ["issue closed"]
    assert not wt.exists()
    # The remote branch is never touched (D42).
    assert "refs/heads/feat/issue-6" in remote_refs(world)


# ── stalled, unused worktrees (the operator's priority) ──────────────────────


def test_a_recent_published_branch_is_kept_and_a_stalled_one_removed(world):
    wt, sha = world.worktree("feat/issue-7", push=True)
    prs = {"feat/issue-7": {"number": 7, "state": "open", "head_sha": sha}}
    recent = world.run(prs=prs)
    assert [k["reason"] for k in recent.reap["kept"]] == ["recently used"]
    stalled = world.run(prs=prs, offset=LATER)
    [entry] = stalled.reap["removed"]
    assert entry["reason"] == "stalled" and entry["idle_days"] >= 29
    assert not wt.exists()
    assert remote_refs(world)["refs/heads/feat/issue-7"] == sha


def test_the_passs_own_status_does_not_re_date_a_worktree(world):
    """`git status` would refresh the index; the pass runs it with optional
    locks off, so a tree stays exactly as idle as it was."""
    wt, _sha = world.worktree("feat/issue-8", push=True)
    index = pathlib.Path(git(wt, "rev-parse", "--git-dir")) / "index"
    old = time.time() - 10 * 86_400
    os.utime(wt / "feat_issue-8.py", (old, old))
    before = index.stat().st_mtime
    world.run()
    assert index.stat().st_mtime == before


def test_a_stalled_dirty_tree_is_preserved_then_removed(world):
    wt, sha = world.worktree("feat/issue-9", push=True)
    (wt / "wip.py").write_text("half done\n")
    recent = world.run()
    assert [k["reason"] for k in recent.reap["kept"]] == ["uncommitted changes"]
    r = world.run(offset=LATER)
    [entry] = r.reap["preserved"]
    ref = entry["preserved_as"]
    assert ref.startswith("attempt-preserve/feat-issue-9-")
    refs = remote_refs(world)
    saved = refs[f"refs/heads/{ref}"]
    assert git(world.origin, "show", f"{saved}:wip.py") == "half done"
    # The feature branch on origin did not move; the local tree is gone.
    assert refs["refs/heads/feat/issue-9"] == sha
    assert not wt.exists() and "feat/issue-9" not in local_branches(world)


def test_stalled_unpushed_commits_are_preserved_then_removed(world):
    wt, sha = world.worktree("feat/issue-10")
    r = world.run(offset=LATER)
    [entry] = r.reap["preserved"]
    assert remote_refs(world)[f"refs/heads/{entry['preserved_as']}"] == sha
    assert "refs/heads/feat/issue-10" not in remote_refs(world)
    assert not wt.exists()


def test_recent_unpushed_commits_are_kept(world):
    wt, _sha = world.worktree("feat/issue-11")
    r = world.run()
    assert [k["reason"] for k in r.reap["kept"]] == ["unpushed commits"]
    assert wt.exists()


def test_a_refused_preservation_push_keeps_the_tree(world):
    hook = world.origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'refusing' >&2\nexit 1\n")
    hook.chmod(0o755)
    wt, _sha = world.worktree("feat/issue-12")
    r = world.run(offset=LATER)
    assert [k["reason"] for k in r.reap["kept"]] == ["preservation push failed"]
    assert wt.exists() and r.reap["preserved"] == []


# ── never touched ────────────────────────────────────────────────────────────


def test_a_busy_branch_from_the_plane_is_kept(world):
    wt, _sha = world.worktree("feat/issue-13", push=True)
    r = world.run(busy_branches=["feat/issue-13"], offset=LATER)
    assert [k["reason"] for k in r.reap["kept"]] == ["live job"]
    assert wt.exists()


def test_a_worktree_held_by_a_running_job_is_kept(world):
    wt, _sha = world.worktree("feat/issue-14", push=True)
    with gitops.busy(wt):
        r = world.run(offset=LATER)
    assert [k["reason"] for k in r.reap["kept"]] == ["live job"]
    assert wt.exists()


def test_ignored_local_files_are_never_removed(world):
    wt, _sha = world.worktree("feat/issue-15", push=True)
    (wt / ".env").write_text("SECRET=1\n")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("x\n")
    r = world.run(offset=LATER)
    assert [k["reason"] for k in r.reap["kept"]] == ["ignored local files"]
    assert wt.exists()


def test_regenerable_build_output_does_not_block_removal(world):
    wt, _sha = world.worktree("feat/issue-16", push=True)
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("x\n")
    r = world.run(offset=LATER)
    assert [e["reason"] for e in r.reap["removed"]] == ["stalled"]
    assert not wt.exists()


def test_the_main_checkout_and_foreign_worktrees_are_not_the_reapers(world):
    other = world.tmp / "elsewhere"
    git(world.clone, "worktree", "add", "-q", "-b", "mine", str(other), "origin/main")
    r = world.run(offset=LATER)
    assert r.reap["counts"]["scanned"] == 0
    assert other.exists() and world.clone.exists()


def test_a_vanished_worktree_registration_is_pruned(world):
    wt, _sha = world.worktree("feat/issue-17")
    shutil.rmtree(wt)
    r = world.run()
    assert r.reap["counts"]["pruned"] == 1
    assert "app--feat-issue-17" not in git(world.clone, "worktree", "list")
    # The branch is left alone.
    assert "feat/issue-17" in local_branches(world)


def test_a_detached_stalled_tree_is_removed_when_published(world):
    wt = gitops.worktree_path(world.clone, "issue-comment-3")
    git(world.clone, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
    r = world.run(offset=LATER)
    [entry] = r.reap["removed"]
    assert entry["branch"] == "(detached)" and entry["reason"] == "stalled"
    assert not wt.exists()


# ── report hygiene, cancellation ─────────────────────────────────────────────


def test_the_report_names_no_absolute_path_and_counts_every_class(world):
    world.worktree("feat/issue-18", push=True)
    world.worktree("feat/issue-19")
    r = world.run()
    text = json.dumps(r.report)
    assert str(world.tmp) not in text
    assert "/private" not in text
    counts = r.reap["counts"]
    assert counts == {
        "scanned": 2,
        "removed": 0,
        "preserved": 0,
        "kept": 2,
        "pruned": 0,
    }
    assert r.reap["kept_reasons"] == {"recently used": 1, "unpushed commits": 1}
    assert "kept 2" in r.report["outcome"]["note"]


def test_an_aborted_session_stops_before_any_effect(world):
    wt, _sha = world.worktree("feat/issue-20", push=True)
    session = SimpleNamespace(
        job={"packet": {"reap": {}}},
        abort=threading.Event(),
        sink=lambda: SimpleNamespace(activity=lambda _line: None),
    )
    session.abort.set()
    env = {**world.base_env, "GIT_OPTIONAL_LOCKS": "0"}
    outcome = Reaper(
        session,
        "acme/app",
        world.clone,
        env,
        world.settings,
        lambda: time.time() + LATER,
    ).run()
    assert outcome.state == "failed" and outcome.detail["cancelled"] is True
    assert outcome.effect_free and wt.exists()


def test_a_runner_without_the_clone_hands_the_job_back(world, tmp_path):
    config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "repos": {}, "runtimes": ["claude"]}
    )
    session = SimpleNamespace(job={"repo": {"full_name": "acme/app"}})
    outcome = make_reap_worktrees_executor(config, world.settings)(session)
    assert outcome.state == "abandoned" and outcome.effect_free


# ── wiring ───────────────────────────────────────────────────────────────────


def test_the_registry_runs_the_kind(world):
    assert "reap_worktrees" in build_executors(world.config, world.settings)


def test_the_idle_threshold_is_a_setting():
    assert RuntimeSettings.from_env({}).reap_idle_days == 7
    assert RuntimeSettings.from_env({"AUTOP_REAP_IDLE_DAYS": "2"}).reap_idle_days == 2
    assert RuntimeSettings.from_env({"AUTOP_REAP_IDLE_DAYS": "0"}).reap_idle_days == 7


def test_preserve_ref_names_are_content_addressed():
    assert (
        gitops.preserve_ref_name("feat/issue-7", "ABCDEF0123456789" + "0" * 24)
        == "attempt-preserve/feat-issue-7-abcdef012345"
    )
    assert gitops.preserve_ref_name("feat/issue-7", "nope") is None
