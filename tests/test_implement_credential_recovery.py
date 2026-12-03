"""No-agent exact-SHA recovery of a kept implement checkout (protocol 4).

Ported from example-org/autopilot-core@5885ecf (#464) tests/test_dispatcher.py, the
`retry_preserved_credential_publication` cases: an exact, non-force push of a
clean retained commit to a proven-absent branch; a remote already at that
SHA is success; a dirty or moved tree, a diverged remote, and every
unprovable state refuse without starting an agent. Real git against a local
bare origin (the `world` of `test_implement`), a fake `gh`, no network.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import threading
from types import SimpleNamespace

from autop_runner.executor import gitops, implementation_hold
from autop_runner.executor import implement_credential_recovery as recovery
from tests.test_implement import git
from tests.test_implement import world as world  # the fixture

BRANCH = "feat/issue-7"
ID = ("-c", "user.email=t@t", "-c", "user.name=t")


def kept_checkout(world, *, name: str = "feature.py") -> tuple[pathlib.Path, str]:
    """The worktree a credential-refused implement left behind: one commit
    on `feat/issue-7`, never pushed."""
    wt = gitops.worktree_path(world.clone, BRANCH)
    git(world.clone, "fetch", "-q", "origin")
    git(world.clone, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    (wt / name).write_text("print('kept')\n")
    git(wt, *ID, "add", "-A")
    git(wt, *ID, "commit", "-qm", "feat: kept work")
    return wt, git(wt, "rev-parse", "HEAD")


def remote_sha(world, branch: str = BRANCH) -> str:
    p = subprocess.run(
        ["git", "ls-remote", str(world.origin), f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return p.stdout.split("\t")[0].strip()


def recover(world, sha: str, *, owned=None, **extra):
    return world.run(
        "pr",
        recover={"sha": sha, "branch": BRANCH, **extra},
        owned_branch_heads=owned or [sha],
        runner_id="r-1",
    )


def pr_creates(r) -> list:
    return [c for c in r.gh["calls"] if c["argv"][:2] == ["pr", "create"]]


def assert_no_agent(world):
    assert not (world.logs / "prompt.txt").exists()


# ── success ──────────────────────────────────────────────────────────────────


def test_a_clean_kept_commit_is_pushed_exactly_and_gets_its_draft(world):
    _wt, sha = kept_checkout(world)
    r = recover(world, sha)
    assert r.report["action"] == "complete", r.report
    outcome = r.report["outcome"]
    assert outcome["recovery"] == "exact_sha_published"
    assert outcome["pr"] == 40 and outcome["head_sha"] == sha
    run = outcome["run"]
    assert run["ok"] and run["pushed"] and run["pushed_sha"] == sha
    assert remote_sha(world) == sha
    [create] = pr_creates(r)
    assert "--draft" in create["argv"] and "autop" in create["argv"]
    assert_no_agent(world)


def test_a_remote_already_at_the_sha_is_success_without_a_push(world):
    wt, sha = kept_checkout(world)
    git(wt, "push", "-q", "origin", f"{sha}:refs/heads/{BRANCH}")
    r = recover(world, sha)
    assert r.report["action"] == "complete", r.report
    assert r.report["outcome"]["recovery"] == "exact_sha_published"
    assert remote_sha(world) == sha
    assert_no_agent(world)


def test_a_live_hold_stops_exact_sha_recovery_without_a_pr(world):
    _wt, sha = kept_checkout(world)
    (world.tmp / "gh.json").write_text(
        json.dumps({"labels": [{"name": "needs-human"}]})
    )
    r = recover(world, sha)
    assert r.report["action"] == "fail"
    assert r.report["outcome"]["run"]["subtype"] == "implementation_blocked"
    assert not pr_creates(r)
    assert_no_agent(world)


# ── refusals: nothing reaches GitHub, no agent ───────────────────────────────


def _refused(r) -> str:
    assert r.report["action"] == "fail", r.report
    assert r.report["effect_free"] is True
    outcome = r.report["outcome"]
    assert outcome["recovery"] == "exact_sha_refused"
    assert "run" not in outcome
    return outcome["reason"]


def test_a_dirty_tree_is_refused(world):
    wt, sha = kept_checkout(world)
    (wt / "wip.py").write_text("half\n")
    reason = _refused(recover(world, sha))
    assert "uncommitted" in reason
    assert remote_sha(world) == ""
    assert_no_agent(world)


def _move_head(wt) -> str:
    (wt / "later.py").write_text("x\n")
    git(wt, *ID, "add", "-A")
    git(wt, *ID, "commit", "-qm", "a later commit")
    return git(wt, "rev-parse", "HEAD")


def test_a_moved_head_is_refused(world):
    wt, sha = kept_checkout(world)
    later = _move_head(wt)
    # Even a head the runner owns: only the plane's exact SHA is published.
    reason = _refused(recover(world, sha, owned=[sha, later]))
    assert sha in reason and later in reason
    assert remote_sha(world) == ""
    assert_no_agent(world)


def test_a_head_without_ownership_proof_is_refused(world):
    wt, sha = kept_checkout(world)
    _move_head(wt)
    reason = _refused(recover(world, sha))
    assert "foreign" in reason
    assert remote_sha(world) == ""
    assert_no_agent(world)


def test_a_diverged_remote_branch_is_never_overwritten(world):
    _wt, sha = kept_checkout(world)
    other = world.tmp / "other"
    git(world.tmp, "clone", "-q", str(world.origin), str(other))
    git(other, "checkout", "-q", "-b", BRANCH)
    (other / "theirs.py").write_text("y\n")
    git(other, *ID, "add", "-A")
    git(other, *ID, "commit", "-qm", "someone else's work")
    git(other, "push", "-q", "origin", BRANCH)
    theirs = remote_sha(world)
    r = recover(world, sha)
    assert r.report["action"] == "fail", r.report
    assert r.report["outcome"].get("recovery") == "exact_sha_refused"
    assert remote_sha(world) == theirs
    assert_no_agent(world)


def test_a_missing_checkout_is_refused_and_not_created(world):
    reason = _refused(recover(world, "c" * 40))
    assert "no kept checkout" in reason
    assert not gitops.worktree_path(world.clone, BRANCH).exists()
    assert_no_agent(world)


def test_a_malformed_recovery_instruction_never_runs_the_agent(world):
    kept_checkout(world)
    reason = _refused(recover(world, "not-a-sha"))
    assert "40-hex" in reason
    assert remote_sha(world) == ""
    assert_no_agent(world)


def test_a_branch_the_plane_did_not_name_is_refused(world):
    _wt, sha = kept_checkout(world)
    reason = _refused(recover(world, sha, branch="feat/issue-8"))
    assert "branch" in reason
    assert remote_sha(world) == ""


def test_a_refused_credential_reports_the_cause_not_a_refusal(world):
    """The preflight runs first: a still-broken credential keeps the
    recovery pending behind the incident instead of escalating it."""
    _wt, sha = kept_checkout(world)
    world.plane.refuse_tokens = "the project is paused; no publishing tokens"
    r = recover(world, sha)
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["credential"]["state"] == "credential_invalid"
    assert "recovery" not in outcome
    assert remote_sha(world) == ""
    assert "ghs_" not in json.dumps(r.report)


# ── the module on its own: abort and push refusal ────────────────────────────


def _session(aborted: bool = False):
    abort = threading.Event()
    if aborted:
        abort.set()
    return SimpleNamespace(abort=abort)


def _run(world, wt, sha, session):
    return recovery.run(
        session,
        recover={"sha": sha, "branch": BRANCH},
        repo="acme/app",
        repo_dir=world.clone,
        issue=7,
        branch=BRANCH,
        wt=wt,
        env={},
        base="main",
        label="autop",
    )


def test_an_aborted_job_publishes_nothing(world):
    wt, sha = kept_checkout(world)
    out = _run(world, wt, sha, _session(aborted=True))
    assert out.state == "failed" and out.detail["run"]["subtype"] == "cancelled"
    assert remote_sha(world) == ""


def test_an_abort_during_the_checks_stops_before_the_push(world, monkeypatch):
    monkeypatch.setattr(implementation_hold, "check", lambda *a, **k: "")
    wt, sha = kept_checkout(world)
    session = _session()
    real = recovery.observe_remote_branch

    def observe_then_abort(*args, **kwargs):
        session.abort.set()
        return real(*args, **kwargs)

    monkeypatch.setattr(recovery, "observe_remote_branch", observe_then_abort)
    out = _run(world, wt, sha, session)
    assert out.detail["run"]["subtype"] == "cancelled"
    assert remote_sha(world) == ""


def test_a_rejected_push_is_an_effect_free_refusal(world, monkeypatch):
    monkeypatch.setattr(implementation_hold, "check", lambda *a, **k: "")
    wt, sha = kept_checkout(world)
    real = gitops.sh

    def reject_push(args, **kwargs):
        if args[:2] == ["git", "push"]:
            assert args == ["git", "push", "origin", f"{sha}:refs/heads/{BRANCH}"]
            return SimpleNamespace(returncode=1, stdout="", stderr="! [rejected]")
        return real(args, **kwargs)

    monkeypatch.setattr(gitops, "sh", reject_push)
    out = _run(world, wt, sha, _session())
    assert out.state == "failed" and out.effect_free is True
    assert out.detail["recovery"] == "exact_sha_refused"
    assert "rejected" in out.detail["reason"]


def test_an_unreadable_issue_body_does_not_refuse_a_recovery(world):
    """The commit exists already; the issue text and spec are not read."""
    _wt, sha = kept_checkout(world)
    r = world.run(
        "pr",
        issue={"number": 7, "body": None},
        spec_error="unreachable",
        recover={"sha": sha, "branch": BRANCH},
        owned_branch_heads=[sha],
    )
    assert r.report["action"] == "complete", r.report
    assert remote_sha(world) == sha
    assert_no_agent(world)
