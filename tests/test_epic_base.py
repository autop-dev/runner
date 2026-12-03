"""Recovery must use the same epic base as the initial implementation."""

import subprocess

import pytest

from autop_runner.executor import (
    gitops,
    implement_publish,
    implement_recovery,
    implement_reuse,
    publication,
    review_worktree,
)
from autop_runner.executor.outcome import RunOutcome
from tests.test_implement import world  # noqa: F401
from tests.test_publication import clone, git  # noqa: F401

BASE = "epic/004-job-detail-insight"


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    wt = gitops.WorktreePath(tmp_path / "work")
    wt.mkdir()
    (wt / ".git").write_text("test metadata")
    wt.base = BASE
    calls = []

    def sh(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(
                argv, 0, "refs/remotes/origin/main\n", ""
            )
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(argv, 0, "origin/feat/issue-7\n", "")
        if argv[:2] == ["git", "rev-list"]:
            return subprocess.CompletedProcess(argv, 0, "1\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(gitops, "sh", sh)
    return wt, tmp_path, calls


def test_new_epic_worktree_retains_base_for_recovery(clone):  # noqa: F811
    git(clone.app, "branch", BASE)
    git(clone.app, "push", "origin", BASE)
    wt = gitops.prepare_worktree(clone.app, "feat/issue-7", create=True, base=BASE)
    assert wt.base == BASE
    assert git(wt, "rev-parse", "HEAD") == git(clone.app, "rev-parse", f"origin/{BASE}")


def test_reused_worktree_retains_explicit_epic_base_without_freshening(clone):  # noqa: F811
    git(clone.app, "branch", BASE)
    git(clone.app, "push", "origin", BASE)
    gitops.prepare_worktree(clone.app, "feat/issue-7", create=True, base=BASE)
    wt = gitops.prepare_worktree(clone.app, "feat/issue-7", create=True, base=BASE)
    assert wt.base == BASE


def test_success_publication_counts_work_against_epic(recorded):
    wt, repo, calls = recorded
    assert implement_publish.has_pushed_branch_work(wt, repo, "feat/issue-7", {})
    assert [
        "git",
        "rev-list",
        "--count",
        f"origin/{BASE}..origin/feat/issue-7",
    ] in calls


def test_timeout_commit_floor_is_epic_when_no_run_baseline(recorded):
    wt, repo, calls = recorded
    assert implement_recovery.publishable_commit_count(wt, repo, env={}) == (1, True)
    assert ["git", "rev-list", "--count", f"origin/{BASE}..HEAD"] in calls


def test_run_baseline_still_takes_precedence_over_epic(recorded):
    wt, repo, calls = recorded
    wt.freshened_sha = "a" * 40
    implement_recovery.publishable_commit_count(wt, repo, env={})
    assert ["git", "rev-list", "--count", f"{'a' * 40}..HEAD"] in calls


def test_remote_proof_fetches_and_compares_epic(recorded):
    wt, repo, calls = recorded
    assert (
        implement_recovery.remote_branch_ahead_state(wt, repo, "feat/issue-7", env={})
        == implement_recovery.REMOTE_AHEAD
    )
    assert any(f"refs/heads/{BASE}:refs/remotes/origin/{BASE}" in cmd for cmd in calls)
    assert not any("refs/heads/main:refs/remotes/origin/main" in cmd for cmd in calls)


def test_pytest_timeout_draft_targets_epic(recorded, monkeypatch):
    wt, repo, _ = recorded
    monkeypatch.setattr(
        implement_recovery,
        "reusable_draft_for_branch",
        lambda *a, **k: (None, None, None),
    )
    monkeypatch.setattr(
        gitops, "preserve_unpublished_work", lambda *a, **k: "feat/issue-7"
    )
    monkeypatch.setattr(
        implement_recovery, "pushed_branch_is_clean_and_ahead", lambda *a, **k: True
    )
    created = []
    monkeypatch.setattr(
        publication, "create_draft_pr", lambda *a, **k: created.append(k) or 21
    )
    _, pr, _ = implement_recovery.recover_pytest_gate_timeout(
        "acme/app", 7, "feat/issue-7", wt, repo, RunOutcome(False, "timeout"), env={}
    )
    assert pr == 21 and created[0]["base"] == BASE


def test_wall_clock_timeout_draft_and_evidence_use_epic(recorded, monkeypatch):
    wt, repo, _ = recorded
    monkeypatch.setattr(
        implement_recovery,
        "reusable_draft_for_branch",
        lambda *a, **k: (None, None, None),
    )
    monkeypatch.setattr(
        implement_recovery,
        "publish_existing_commits",
        lambda *a, **k: (True, False, implement_recovery.TIMEOUT_PUBLISHED),
    )
    created = []
    monkeypatch.setattr(
        publication, "create_draft_pr", lambda *a, **k: created.append(k) or 21
    )
    report = {}
    pr = implement_recovery.publish_implement_timeout(
        "acme/app",
        7,
        "feat/issue-7",
        wt,
        repo,
        RunOutcome(False, "timeout"),
        env={},
        attempt=1,
        marker="<!-- autop -->",
        report=report,
    )
    assert pr == 21 and created[0]["base"] == BASE
    assert f"beyond `{BASE}`" in report["comment"]


def test_empty_branch_reset_uses_epic(recorded, monkeypatch):
    wt, repo, calls = recorded
    monkeypatch.setattr(gitops, "wt_clean", lambda *a, **k: True)
    original = gitops.sh

    def empty(argv, **kwargs):
        result = original(argv, **kwargs)
        if argv[:2] == ["git", "rev-list"]:
            result.stdout = "0\n"
        return result

    monkeypatch.setattr(gitops, "sh", empty)
    assert implement_reuse.reset_empty_branch(repo, "feat/issue-7", wt, env={})
    assert ["git", "reset", "--hard", f"origin/{BASE}"] in calls
    assert not any("origin/main" in cmd for cmd in calls)


def test_orphan_classification_uses_epic(recorded, monkeypatch):
    wt, repo, _ = recorded
    seen = []
    monkeypatch.setattr(
        implement_reuse,
        "branch_ahead_count",
        lambda repo, branch, base, wt, **kw: seen.append(base) or 0,
    )
    monkeypatch.setattr(publication, "pr_for_branch", lambda *a, **k: None)
    monkeypatch.setattr(implement_reuse, "branch_pr_heads", lambda *a, **k: [])
    monkeypatch.setattr(gitops, "wt_clean", lambda *a, **k: True)
    assert (
        implement_reuse.classify_orphan_branch(
            repo, "acme/app", "feat/issue-7", wt, [], env={}
        ).kind
        == "empty"
    )
    assert seen == [BASE]


def test_freshen_without_pr_keeps_assigned_epic(recorded, monkeypatch):
    wt, repo, _ = recorded
    seen = []
    monkeypatch.setattr(
        gitops, "freshen", lambda wt, base, **kw: seen.append(base) or "fresh"
    )
    assert review_worktree.freshen_for_job(wt, repo, env={}).base == BASE
    assert seen == [BASE]


def test_pr_actual_base_overrides_worktree_metadata(recorded, monkeypatch):
    wt, repo, _ = recorded
    seen = []
    monkeypatch.setattr(review_worktree, "pr_base", lambda *a, **k: "epic/actual")
    monkeypatch.setattr(
        gitops, "freshen", lambda wt, base, **kw: seen.append(base) or "fresh"
    )
    assert (
        review_worktree.freshen_for_job(wt, repo, repo="acme/app", pr=21, env={}).base
        == "epic/actual"
    )
    assert seen == ["epic/actual"]


def test_unknown_pr_base_does_not_fall_back_to_worktree_or_main(recorded, monkeypatch):
    wt, repo, _ = recorded
    monkeypatch.setattr(review_worktree, "pr_base", lambda *a, **k: "")
    monkeypatch.setattr(
        gitops, "freshen", lambda *a, **k: pytest.fail("unknown PR base must not merge")
    )
    assert (
        review_worktree.freshen_for_job(
            wt, repo, repo="acme/app", pr=21, env={}
        ).freshness
        == "skipped"
    )


@pytest.mark.parametrize("base", [None, "", "main", "master", "develop"])
def test_old_epic_packet_without_integration_base_starts_no_agent(
    world,  # noqa: F811
    monkeypatch,
    base,
):
    monkeypatch.setattr(
        gitops,
        "prepare_worktree",
        lambda *a, **k: pytest.fail("unsafe epic packet touched a worktree"),
    )
    result = world.run("pr", epic="acme/control#50", base=base)
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "spec_unresolvable"
    assert run["result"] == "epic integration base is missing or invalid"
    assert not result.gh["calls"]


@pytest.mark.parametrize("epic_direct", [None, False, 1, "true"])
def test_non_true_epic_direct_without_base_starts_no_agent(
    world,  # noqa: F811
    monkeypatch,
    epic_direct,
):
    monkeypatch.setattr(
        gitops,
        "prepare_worktree",
        lambda *a, **k: pytest.fail("unsafe epic packet touched a worktree"),
    )
    result = world.run("pr", epic="acme/control#50", base=None, epic_direct=epic_direct)
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "spec_unresolvable"
    assert run["result"] == "epic integration base is missing or invalid"
    assert not result.gh["calls"]


def test_direct_epic_packet_without_base_uses_default_branch(world):  # noqa: F811
    result = world.run("pr", epic="acme/control#50", epic_direct=True)
    assert result.report["action"] == "complete", result.report
    assert result.report["outcome"]["run"]["subtype"] == "success"
    wt = world.clone.parent / "app--feat-issue-7"
    assert git(wt, "merge-base", "HEAD", "origin/main") == git(
        world.clone, "rev-parse", "origin/main"
    )


@pytest.mark.parametrize("base", ["main", BASE])
def test_direct_epic_packet_with_base_starts_no_agent(
    world,  # noqa: F811
    monkeypatch,
    base,
):
    monkeypatch.setattr(
        gitops,
        "prepare_worktree",
        lambda *a, **k: pytest.fail(
            "direct epic packet with a base touched a worktree"
        ),
    )
    result = world.run("pr", epic="acme/control#50", base=base, epic_direct=True)
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "spec_unresolvable"
    assert run["result"] == "epic integration base is missing or invalid"
    assert not result.gh["calls"]


def test_new_child_contains_epic_changes_without_unreleased_main_changes(clone):  # noqa: F811
    git(clone.app, "checkout", "-b", BASE)
    (clone.app / "epic-only.txt").write_text("sibling integration\n")
    git(clone.app, "add", "epic-only.txt")
    git(
        clone.app,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@test",
        "commit",
        "-qm",
        "epic sibling",
    )
    git(clone.app, "push", "origin", BASE)
    git(clone.app, "checkout", "main")
    (clone.app / "main-only.txt").write_text("unrelated release\n")
    git(clone.app, "add", "main-only.txt")
    git(
        clone.app,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@test",
        "commit",
        "-qm",
        "main change",
    )
    git(clone.app, "push", "origin", "main")
    wt = gitops.prepare_worktree(clone.app, "feat/issue-7", create=True, base=BASE)
    assert (wt / "epic-only.txt").read_text() == "sibling integration\n"
    assert not (wt / "main-only.txt").exists()
    assert git(wt, "rev-parse", "HEAD") == git(clone.app, "rev-parse", f"origin/{BASE}")


def test_missing_epic_ref_never_creates_child_from_main(clone):  # noqa: F811
    with pytest.raises(RuntimeError, match="worktree"):
        gitops.prepare_worktree(clone.app, "feat/issue-7", create=True, base=BASE)
    assert not gitops.worktree_path(clone.app, "feat/issue-7").exists()


def test_resume_without_upstream_compares_assigned_epic(recorded, monkeypatch):
    wt, repo, calls = recorded
    original = gitops.sh

    def no_upstream(argv, **kwargs):
        result = original(argv, **kwargs)
        if "@{upstream}..HEAD" in argv:
            result.returncode = 128
        return result

    monkeypatch.setattr(gitops, "sh", no_upstream)
    assert review_worktree.has_unpublished_work(wt, repo, env={})
    assert ["git", "rev-list", "--count", f"origin/{BASE}..HEAD"] in calls
