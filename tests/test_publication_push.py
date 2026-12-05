"""The runner's own push of an agent's work, and its proof.

Ported from example-org/autopilot-core@b4c1b5d (#421) and @5e418e2 (#417)
tests/test_dispatcher.py: `_receiver_publish_changed_run` and
`_recover_confirmed_absent_implement_publication`, asserting argv and
decisions over a recorded fake `sh`; plus real git against a local bare origin
for the paths a fake could get wrong (upstream set, non-force rejection).
"""

from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace

import pytest

from autop_runner.executor import gitops, publication, publication_push, remote_proof
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from tests.conftest import git_metadata

BEFORE, EXPECTED = "a" * 40, "b" * 40
PUSH = [
    "git",
    "push",
    "--set-upstream",
    "origin",
    "HEAD:refs/heads/feat/issue-418",
]


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    monkeypatch.setattr(publication, "PR_LOOKUP_RETRY_SECONDS", 0)
    monkeypatch.setattr(remote_proof, "LOOKUP_RETRY_SECONDS", 0)


def _cp(stdout="", rc=0, stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def fake_git(monkeypatch, handler):
    """Route every `sh` the publisher and its proofs use through `handler`."""
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        answer = handler(args)
        if answer is None:
            pytest.fail(f"unexpected command: {args}")
        return answer

    for module in (gitops, remote_proof, publication):
        monkeypatch.setattr(module, "sh", run)
    return calls


def _publish(tmp_path, **kwargs):
    return publication_push.publish_changed_run(
        "acme/app",
        "feat/issue-418",
        tmp_path,
        tmp_path,
        pre_run_sha=kwargs.pop("pre_run_sha", BEFORE),
        env={},
        **kwargs,
    )


# ── the runner's own push (b4c1b5d) ──────────────────────────────────────────


def test_a_changed_run_is_pushed_with_upstream_then_verified(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-418\n")
        if args[:2] == ["git", "push"]:
            return _cp()
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(f"{EXPECTED}\trefs/heads/feat/issue-418\n")
        return None

    calls = fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "published"
    assert verification.expected_sha == verification.observed_sha == EXPECTED
    assert verification.receiver_push_attempts == 1
    assert calls.count(PUSH) == 1
    # Never a force push, and never a refspec that could move another ref.
    assert not any(
        "--force" in a or "-f" in a for a in calls if a[:2] == ["git", "push"]
    )


def test_an_unchanged_head_is_not_pushed(monkeypatch, tmp_path):
    calls = fake_git(
        monkeypatch,
        lambda a: _cp(BEFORE) if a[:3] == ["git", "rev-parse", "HEAD"] else None,
    )
    assert _publish(tmp_path) is None
    assert all(a[:2] != ["git", "push"] for a in calls)


def test_clean_unchanged_absent_branch_and_pr_is_not_unpublished(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(BEFORE)
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=2)
        if args[:3] == ["git", "status", "--porcelain=v1"]:
            return _cp()
        return None

    calls = fake_git(monkeypatch, handler)
    monkeypatch.setattr(publication, "pr_for_branch", lambda *a, **k: None)
    checked = publication_push.checkpoint(
        RunOutcome(True, "done", pushed=True),
        "acme/app",
        "feat/issue-418",
        tmp_path,
        tmp_path,
        pre_run_sha=BEFORE,
        env={},
        resolve_pr=True,
    )

    assert checked.ok and checked.subtype != "unpublished_work"
    assert checked.publication_remote_branch_state == "absent"
    assert checked.publication_pr_state == "absent"
    assert all(a[:2] != ["git", "push"] for a in calls)


def test_changed_commit_with_absent_branch_and_pr_stays_unpublished(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: EXPECTED)
    monkeypatch.setattr(
        publication,
        "observe_remote_branch",
        lambda *a, **k: remote_proof.RemoteBranchObservation("absent"),
    )
    monkeypatch.setattr(publication, "pr_for_branch", lambda *a, **k: None)

    verification = publication.verify_branch_publication(
        "acme/app",
        "feat/issue-418",
        tmp_path,
        pre_run_sha=BEFORE,
        env={},
        resolve_pr=True,
    )

    assert verification.state == "unpublished_work"
    assert verification.expected_sha == EXPECTED


def test_a_failed_push_retries_once_and_keeps_redacted_stderr(monkeypatch, tmp_path):
    token = "ghs_" + "T" * 36
    pushes = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-418\n")
        if args[:2] == ["git", "push"]:
            pushes.append(args)
            return _cp(
                rc=1, stderr=f"remote: authentication rejected for x:{token}@github"
            )
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=2)
        return None

    fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "unpublished_work"
    assert len(pushes) == 2
    reason = verification.reason()
    assert "receiver_push_attempts=2" in reason
    assert "authentication rejected" in reason
    assert token not in reason


def test_a_failed_push_retries_even_when_its_remote_check_is_unavailable(
    monkeypatch, tmp_path
):
    pushes = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-418\n")
        if args[:2] == ["git", "push"]:
            pushes.append(args)
            return _cp(rc=1, stderr="remote: authentication rejected")
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=128, stderr="fatal: unable to access remote")
        return None

    fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "publication_check_failed"
    assert len(pushes) == 2
    assert "receiver_push_attempts=2" in verification.reason()


def test_a_successful_but_unproven_push_is_a_check_failure(monkeypatch, tmp_path):
    """Pushed but unproven is `publication_check_failed`, never a false
    `unpublished_work`; and it displaces every agent push claim."""
    pushes = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-418\n")
        if args[:2] == ["git", "push"]:
            pushes.append(args)
            return _cp()
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=2)
        return None

    fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "publication_check_failed"
    assert len(pushes) == 2
    assert "receiver_push_attempts=2" in verification.reason()
    outcome = publication.verify_changed_run_publication(
        RunOutcome(True, "done", pushed=True, pushed_sha=EXPECTED),
        "acme/app",
        "feat/issue-418",
        tmp_path,
        pre_run_sha=BEFORE,
        env={},
        verification=verification,
    )
    assert outcome.subtype == "publication_check_failed"
    assert outcome.pushed is False and outcome.pushed_sha == ""


def test_a_head_moved_after_the_agent_exited_is_never_pushed(monkeypatch, tmp_path):
    heads = iter([EXPECTED, "c" * 40])

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(next(heads))
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=2)
        return None

    calls = fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "publication_check_failed"
    assert verification.receiver_push_attempts == 0
    assert "worktree HEAD changed" in verification.reason()
    assert all(a[:2] != ["git", "push"] for a in calls)


def test_a_switched_head_branch_is_never_pushed(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED)
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/agent-work\n")
        return None

    calls = fake_git(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "branch_switched"
    assert verification.receiver_push_attempts == 0
    assert "branch_switched: head_branch='feat/agent-work'" in verification.reason()
    assert calls.count(["git", "symbolic-ref", "--short", "HEAD"]) == 1
    assert all(a[:2] != ["git", "push"] for a in calls)
    outcome = publication.verify_changed_run_publication(
        RunOutcome(True, "done"),
        "acme/app",
        "feat/issue-418",
        tmp_path,
        pre_run_sha=BEFORE,
        env={},
        verification=verification,
    )
    assert outcome.subtype == "publication_check_failed"
    assert outcome.result.startswith("branch_switched:")


def test_an_aborted_job_stops_before_the_next_push(monkeypatch, tmp_path):
    """Autop: the lease can be lost or the job cancelled between attempts."""
    abort = threading.Event()

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED)
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-418\n")
        if args[:2] == ["git", "push"]:
            abort.set()  # the heartbeat learns of the cancel mid-push
            return _cp(rc=1, stderr="rejected")
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(rc=2)
        return None

    calls = fake_git(monkeypatch, handler)
    verification = _publish(tmp_path, cancelled=abort.is_set)
    assert verification.receiver_push_attempts == 1
    assert calls.count(PUSH) == 1
    abort.set()
    calls.clear()
    assert _publish(tmp_path, cancelled=abort.is_set) is None
    assert all(a[:2] != ["git", "push"] for a in calls)


def test_the_checkpoint_skips_the_push_for_a_cancelled_run(monkeypatch, tmp_path):
    git_metadata(tmp_path / ".git")
    published = []
    monkeypatch.setattr(
        publication_push, "publish_changed_run", lambda *a, **k: published.append(a)
    )
    cancelled = RunOutcome(False, "cancelled", subtype="cancelled")
    for outcome, abort in ((cancelled, False), (RunOutcome(True, "done"), True)):
        publication_push.checkpoint(
            outcome,
            "acme/app",
            "feat/x",
            tmp_path,
            tmp_path,
            pre_run_sha=BEFORE,
            cancelled=lambda abort=abort: abort,
        )
    assert published == []


# ── confirmed-absent recovery (5e418e2) ──────────────────────────────────────


def _absent(state="unpublished_work", remote="absent", pr="absent"):
    return PublicationVerification(
        state,
        "feat/issue-410",
        pre_run_sha=BEFORE,
        expected_sha=EXPECTED,
        remote_branch_state=remote,
        pr_state=pr,
        worktree="/w",
    )


def _recover(tmp_path, verification, **kwargs):
    return publication_push.recover_confirmed_absent(
        "acme/app",
        410,
        "feat/issue-410",
        tmp_path,
        tmp_path,
        verification,
        env={},
        **kwargs,
    )


def test_confirmed_absence_pushes_then_creates_the_labelled_draft(
    monkeypatch, tmp_path
):
    def handler(args):
        if args[:3] == ["git", "status", "--porcelain"]:
            return _cp()
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-410\n")
        if args[:2] == ["git", "push"]:
            return _cp()
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(f"{EXPECTED}\trefs/heads/feat/issue-410\n")
        return None

    calls = fake_git(monkeypatch, handler)
    monkeypatch.setattr(publication, "implement_pr_for_branch", lambda *a, **k: None)
    created = []
    monkeypatch.setattr(
        publication,
        "create_draft_pr",
        lambda *a, **k: created.append((a, k)) or 410,
    )
    recovered = _recover(tmp_path, _absent(), base="main", label="autop")
    assert recovered == publication_push.ImplementPublicationRecovery(pr=410)
    assert [
        "git",
        "push",
        "--set-upstream",
        "origin",
        "HEAD:refs/heads/feat/issue-410",
    ] in calls
    assert created == [
        (
            ("acme/app", 410, "feat/issue-410"),
            {"env": {}, "base": "main", "label": "autop"},
        )
    ]


def test_recovery_requires_the_validated_object_on_the_remote(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "status", "--porcelain"]:
            return _cp()
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED)
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-410\n")
        if args[:2] == ["git", "push"]:
            return _cp()
        if args[:3] == ["git", "ls-remote", "--exit-code"]:
            return _cp(f"{'c' * 40}\trefs/heads/feat/issue-410\n")
        return None

    fake_git(monkeypatch, handler)
    monkeypatch.setattr(
        publication,
        "implement_pr_for_branch",
        lambda *a, **k: pytest.fail("unverified recovery must not look up a PR"),
    )
    recovered = _recover(tmp_path, _absent())
    assert recovered.pr is None
    assert "remote verification failed" in recovered.error
    assert EXPECTED in recovered.error and "c" * 40 in recovered.error


def test_recovery_keeps_a_rejected_push_for_the_hand_off(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "status", "--porcelain"]:
            return _cp()
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED)
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-410\n")
        if args[:2] == ["git", "push"]:
            return _cp(rc=1, stderr="remote rejected the branch")
        return None

    fake_git(monkeypatch, handler)
    recovered = _recover(tmp_path, _absent())
    assert recovered.pr is None
    assert "receiver recovery push" in recovered.error
    assert "remote rejected the branch" in recovered.error


def test_recovery_refuses_a_dirty_worktree(monkeypatch, tmp_path):
    calls = fake_git(
        monkeypatch,
        lambda a: (
            _cp(" M app.py\n") if a[:3] == ["git", "status", "--porcelain"] else None
        ),
    )
    recovered = _recover(tmp_path, _absent())
    assert recovered.error == "receiver recovery refused dirty worktree"
    assert calls == [["git", "status", "--porcelain"]]


@pytest.mark.parametrize(("head", "rc"), [("c" * 40, 0), ("", 1)])
def test_recovery_refuses_a_changed_or_unreadable_head(monkeypatch, tmp_path, head, rc):
    def handler(args):
        if args[:3] == ["git", "status", "--porcelain"]:
            return _cp()
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(head, rc=rc)
        return None

    calls = fake_git(monkeypatch, handler)
    recovered = _recover(tmp_path, _absent())
    assert recovered.error == (
        "receiver recovery refused changed or unreadable worktree HEAD"
    )
    assert all(a[:2] != ["git", "push"] for a in calls)


def test_recovery_refuses_a_switched_head_branch(monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "status", "--porcelain"]:
            return _cp()
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED)
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/agent-work\n")
        return None

    calls = fake_git(monkeypatch, handler)
    recovered = _recover(tmp_path, _absent())
    assert recovered.check_state == "branch_switched"
    assert recovered.error == "branch_switched: head_branch='feat/agent-work'"
    assert all(a[:2] != ["git", "push"] for a in calls)


@pytest.mark.parametrize(
    ("state", "remote", "pr"),
    [
        ("published", "absent", "absent"),
        ("unpublished_work", "present", "absent"),
        ("unpublished_work", "absent", "present"),
        ("unpublished_work", "query_failed", "absent"),
        ("publication_check_failed", "absent", "absent"),
    ],
)
def test_recovery_needs_proven_absence_of_branch_and_pr(
    monkeypatch, tmp_path, state, remote, pr
):
    calls = fake_git(monkeypatch, lambda a: None)
    recovered = _recover(tmp_path, _absent(state, remote, pr))
    assert recovered == publication_push.ImplementPublicationRecovery()
    assert calls == []


def test_recover_implement_keeps_the_agents_own_verdict(monkeypatch, tmp_path):
    """Core test_implement_recovery_retains_exhausted_verdict_and_resumes: a
    recovered PR repairs the publication fact but never turns a turn-capped
    run into a success."""
    monkeypatch.setattr(
        publication_push,
        "recover_confirmed_absent",
        lambda *a, **k: publication_push.ImplementPublicationRecovery(pr=410),
    )
    unpublished = RunOutcome(
        False,
        "unpublished_work: …",
        subtype="unpublished_work",
        publication_branch="feat/issue-410",
        publication_expected_sha=EXPECTED,
        publication_remote_branch_state="absent",
        publication_pr_state="absent",
        publication_verifier_attempted=True,
    )
    common = {
        "repo": "acme/app",
        "issue": 410,
        "branch": "feat/issue-410",
        "wt": tmp_path,
        "repo_dir": tmp_path,
        "pre_run_sha": BEFORE,
    }
    exhausted = publication_push.recover_implement(
        unpublished, ok=False, subtype="error_max_turns", **common
    )
    assert (exhausted.ok, exhausted.subtype) == (False, "error_max_turns")
    assert exhausted.pr == "410" and exhausted.pushed
    success = publication_push.recover_implement(
        unpublished, ok=True, subtype="success", **common
    )
    assert success.ok and success.publication_pr_state == "present"
    assert "recovered draft PR #410" in success.result


def test_recover_implement_names_a_failed_recovery_or_its_auth_fault(
    monkeypatch, tmp_path
):
    unpublished = RunOutcome(
        False,
        "unpublished_work: branch='feat/x'",
        subtype="unpublished_work",
        publication_branch="feat/x",
        publication_expected_sha=EXPECTED,
        publication_verifier_attempted=True,
    )
    common = {
        "ok": True,
        "subtype": "success",
        "repo": "acme/app",
        "issue": 1,
        "branch": "feat/x",
        "wt": tmp_path,
        "repo_dir": tmp_path,
        "pre_run_sha": BEFORE,
    }
    monkeypatch.setattr(
        publication_push,
        "recover_confirmed_absent",
        lambda *a, **k: publication_push.ImplementPublicationRecovery(error="boom"),
    )
    failed = publication_push.recover_implement(unpublished, **common)
    assert failed.subtype == "unpublished_work"
    assert failed.result.endswith("; receiver recovery failed: boom")
    monkeypatch.setattr(
        publication_push,
        "recover_confirmed_absent",
        lambda *a, **k: publication_push.ImplementPublicationRecovery(
            error="branch_switched: head_branch='feat/agent-work'",
            check_state="branch_switched",
        ),
    )
    switched = publication_push.recover_implement(unpublished, **common)
    assert switched.subtype == "publication_check_failed"
    assert switched.result == "branch_switched: head_branch='feat/agent-work'"
    monkeypatch.setattr(
        publication_push,
        "recover_confirmed_absent",
        lambda *a, **k: publication_push.ImplementPublicationRecovery(
            error="HTTP 401", auth_fault=True
        ),
    )
    auth = publication_push.recover_implement(unpublished, **common)
    assert auth.subtype == "publication_auth_failed"


# ── real git against a local bare origin ─────────────────────────────────────


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def branch(tmp_path, fixture_file_transport):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    app = tmp_path / "app"
    git(tmp_path, "clone", "-q", str(origin), str(app))
    for k, v in (("user.email", "r@r"), ("user.name", "runner")):
        git(app, "config", k, v)
    (app / "a.txt").write_text("base\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "base")
    git(app, "push", "-q", "origin", "main")
    git(app, "checkout", "-qb", "feat/issue-418")
    before = git(app, "rev-parse", "HEAD")
    (app / "work.py").write_text("work\n")
    git(app, "add", "-A")
    git(app, "commit", "-qm", "agent work, never pushed")
    return SimpleNamespace(origin=origin, app=app, before=before)


def test_a_committed_but_unpushed_run_is_published_by_the_runner(branch):
    verification = publication_push.publish_changed_run(
        "acme/app",
        "feat/issue-418",
        branch.app,
        branch.app,
        pre_run_sha=branch.before,
    )
    head = git(branch.app, "rev-parse", "HEAD")
    assert verification.state == "published" and verification.observed_sha == head
    assert git(branch.origin, "rev-parse", "feat/issue-418") == head
    # --set-upstream: the success path's "pushed branch work" check reads it.
    assert git(branch.app, "rev-parse", "--abbrev-ref", "@{upstream}") == (
        "origin/feat/issue-418"
    )


def test_an_agent_switched_branch_leaves_no_remote_branch(branch):
    git(branch.app, "checkout", "-qb", "feat/agent-work")
    (branch.app / "other.py").write_text("other branch\n")
    git(branch.app, "add", "-A")
    git(branch.app, "commit", "-qm", "agent switched branches")

    verification = publication_push.publish_changed_run(
        "acme/app",
        "feat/issue-418",
        branch.app,
        branch.app,
        pre_run_sha=branch.before,
    )

    assert verification.state == "branch_switched"
    assert "head_branch='feat/agent-work'" in verification.reason()
    for remote_branch in ("feat/issue-418", "feat/agent-work"):
        observed = subprocess.run(
            [
                "git",
                "ls-remote",
                "--exit-code",
                "--heads",
                str(branch.origin),
                f"refs/heads/{remote_branch}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert observed.returncode == 2


def test_a_diverged_remote_is_never_force_pushed(branch, tmp_path):
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(branch.origin), str(other))
    for k, v in (("user.email", "o@o"), ("user.name", "other")):
        git(other, "config", k, v)
    git(other, "checkout", "-qb", "feat/issue-418")
    (other / "theirs.py").write_text("theirs\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "someone else's work")
    git(other, "push", "-q", "origin", "feat/issue-418")
    theirs = git(other, "rev-parse", "HEAD")
    verification = publication_push.publish_changed_run(
        "acme/app",
        "feat/issue-418",
        branch.app,
        branch.app,
        pre_run_sha=branch.before,
    )
    assert verification.state == "unpublished_work"
    assert verification.receiver_push_attempts == 2
    assert "rejected" in verification.receiver_push_detail
    assert git(branch.origin, "rev-parse", "feat/issue-418") == theirs
