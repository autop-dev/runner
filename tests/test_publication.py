"""Worktrees, publication proof and the coder's PR operations.

The verifier cases are ported from example-org/autopilot-core@48839d0 and @5e418e2
tests/test_run_outcome.py. The worktree/freshen/preserve cases run real git
against a local bare "origin" (no network), which exercises the exact argv the
core used; `gh` is replaced by a recorded fake.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import subprocess
from types import SimpleNamespace

import pytest

from autop_runner.executor import gitops, publication, remote_proof, review_worktree
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from autop_runner.executor.remote_proof import PRHeadResolution, RemoteBranchObservation


@pytest.fixture(autouse=True)
def _fast_pr_polling(monkeypatch):
    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    monkeypatch.setattr(publication, "PR_LOOKUP_RETRY_SECONDS", 0)


def _remote(state, sha="", detail=""):
    """A stubbed `observe_remote_branch` answer (the core's tests stub
    `_observe_publication_remote_branch` the same way since 5e418e2)."""
    return lambda *a, **k: RemoteBranchObservation(state, sha, detail)


# ── verifier (ported) ────────────────────────────────────────────────────────


def test_branch_publication_verifier_proves_a_remote_advance(monkeypatch, tmp_path):
    before, expected = "a" * 40, "b" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(
        publication, "observe_remote_branch", _remote("present", expected)
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/issue-377", tmp_path, pre_run_sha=before, env={}
    )
    assert proof.published is True and proof.state == "published"
    assert proof.expected_sha == expected == proof.observed_sha
    assert proof.pr_state == "unknown"


def test_published_handoff_names_the_verified_state(tmp_path):
    published = PublicationVerification("published", "feat/x", worktree=str(tmp_path))
    handoff = publication.ImplementBranchPublication(published)
    assert handoff.reason().startswith("published: ")
    assert "unpublished_work:" not in handoff.reason()


def test_head_sha_fails_closed_on_malformed_successful_output(monkeypatch, tmp_path):
    monkeypatch.setattr(
        gitops, "sh", lambda *a, **k: SimpleNamespace(returncode=0, stdout=None)
    )
    assert gitops.head_sha(tmp_path) == ""


def test_branch_publication_verifier_unifies_unpublished_facts(monkeypatch, tmp_path):
    before, expected, observed = "a" * 40, "b" * 40, "c" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(
        publication, "observe_remote_branch", _remote("present", observed)
    )
    monkeypatch.setattr(
        publication, "resolve_pr_head", lambda *a, **k: PRHeadResolution(observed)
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/issue-377", tmp_path, pre_run_sha=before, env={}, pr=37
    )
    outcome = publication.publication_verification_failure(
        RunOutcome(True, "agent reported push", pushed=True), proof
    )
    assert proof.state == "unpublished_work"
    reason = proof.reason()
    assert "expected_sha=" + expected in reason
    assert "observed_remote_sha=" + observed in reason
    assert "pre_run_sha=" + before in reason
    assert "pr=#37" in reason
    assert f"worktree={str(tmp_path)!r}" in reason
    assert outcome.subtype == "unpublished_work" and outcome.ok is False
    assert outcome.publication_branch == "feat/issue-377"
    assert outcome.publication_expected_sha == expected


def test_publication_failure_keeps_scrubbed_bounded_agent_message_on_wire(tmp_path):
    token = "ghs_" + "Z" * 36
    explanation = "Agent stopped because the sibling API was unavailable."
    original = "x" * 2_100 + " " + explanation + " " + token
    proof = PublicationVerification(
        "unpublished_work",
        "feat/issue-245",
        expected_sha="b" * 40,
        observed_sha="a" * 40,
        worktree=str(tmp_path),
    )

    outcome = publication.publication_verification_failure(
        RunOutcome(
            True,
            original,
            pushed=True,
        ),
        proof,
    )
    wire = outcome.to_wire()

    assert outcome.result == proof.reason()
    assert outcome.completion_detail == proof.reason()
    assert outcome.agent_terminal_message.startswith("…")
    assert len(outcome.agent_terminal_message) <= 2_000
    assert explanation in outcome.agent_terminal_message
    assert token not in outcome.agent_terminal_message
    assert "[REDACTED]" in outcome.agent_terminal_message
    assert wire["agent_terminal_message"] == outcome.agent_terminal_message
    assert wire["publication_expected_sha"] == "b" * 40
    assert wire["headline"] == (
        f"{proof.reason()}\n\nAgent explanation: {outcome.agent_terminal_message}"
    )


def test_branch_publication_verifier_rejects_a_mismatched_noop_push(
    monkeypatch, tmp_path
):
    before = "a" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: before)
    monkeypatch.setattr(
        publication, "observe_remote_branch", _remote("present", "b" * 40)
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/issue-377", tmp_path, pre_run_sha=before, env={}
    )
    assert proof.state == "unpublished_work"


def test_changed_run_rechecks_after_an_event_verifier_fault(monkeypatch, tmp_path):
    before, expected = "a" * 40, "b" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(publication, "observe_remote_branch", _remote("absent"))
    outcome = RunOutcome(
        True,
        "agent reported push",
        pushed=True,
        pushed_sha=expected,
        publication_verifier_attempted=True,
    )
    checked = publication.verify_changed_run_publication(
        outcome, "o/r", "feat/issue-377", tmp_path, pre_run_sha=before, env={}
    )
    assert checked.subtype == "unpublished_work" and checked.ok is False


def test_failed_run_that_never_pushed_keeps_its_own_diagnostic(tmp_path):
    outcome = RunOutcome(False, "agent crashed", subtype="error_during_execution")
    assert (
        publication.verify_changed_run_publication(
            outcome, "o/r", "b", tmp_path, pre_run_sha="a" * 40
        )
        is outcome
    )


def test_diagnostics_are_redacted_before_truncation():
    token = "ghs_" + "Z" * 36
    detail = f"fatal: https://x-access-token:{token}@github.com/o/r.git " + "x" * 400
    bounded = publication.bounded_diagnostic(detail)
    assert token not in bounded and "[REDACTED]" in bounded
    assert len(bounded) <= 321


# ── unavailable reads and PR-head proof (core 5e418e2, #417) ───────────────


def test_publication_remote_observation_retries_before_confirming_absence(
    monkeypatch, tmp_path
):
    """A transport blip is not an absent branch until a later query proves it."""
    answers = iter(
        (
            SimpleNamespace(returncode=1, stdout="", stderr="temporary transport"),
            SimpleNamespace(returncode=2, stdout="", stderr=""),
        )
    )
    sleeps = []
    monkeypatch.setattr(remote_proof, "LOOKUP_ATTEMPTS", 2)
    monkeypatch.setattr(remote_proof, "sh", lambda *a, **k: next(answers))
    monkeypatch.setattr(remote_proof.time, "sleep", sleeps.append)
    observed = remote_proof.observe_remote_branch(tmp_path, "feat/issue-410", env={})
    assert (observed.state, observed.sha) == ("absent", "")
    assert sleeps == [remote_proof.LOOKUP_RETRY_SECONDS]


def test_remote_query_failure_after_bounded_retry_is_redacted_evidence(
    monkeypatch, tmp_path
):
    token = "ghs_" + "Q" * 36
    calls = []

    def fail(*a, **k):
        calls.append(a[0])
        return SimpleNamespace(
            returncode=128,
            stdout="",
            stderr=f"fatal: unable to access https://x:{token}@github.com/o/r/",
        )

    monkeypatch.setattr(remote_proof, "sh", fail)
    observed = remote_proof.observe_remote_branch(tmp_path, "feat/x", env={})
    assert observed.state == "query_failed" and observed.sha == ""
    assert len(calls) == remote_proof.LOOKUP_ATTEMPTS
    assert calls[0][:3] == ["git", "ls-remote", "--exit-code"]
    assert "after 3 attempts" in observed.detail and "rc=128" in observed.detail
    assert token not in observed.detail


def test_publication_remote_query_failure_is_not_unpublished_work(
    monkeypatch, tmp_path
):
    expected = "b" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(
        publication,
        "observe_remote_branch",
        _remote("query_failed", detail="remote query failed after 3 attempts"),
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/issue-410", tmp_path, pre_run_sha="a" * 40, env={}
    )
    outcome = publication.publication_verification_failure(
        RunOutcome(True, "agent reported push", pushed=True), proof
    )
    assert proof.state == "publication_check_failed"
    assert "remote_branch=query_failed" in proof.reason()
    assert "observed_remote_sha=unavailable" in proof.reason()
    assert "remote_query_detail=remote query failed after 3 attempts" in proof.reason()
    assert outcome.subtype == "publication_check_failed"
    assert "unpublished_work" not in outcome.result
    assert outcome.publication_remote_branch_state == "query_failed"
    assert outcome.headline() == (
        outcome.result + "\n\nAgent explanation: agent reported push"
    )


def test_a_failed_pr_lookup_is_a_check_failure_not_absence(monkeypatch, tmp_path):
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: "b" * 40)
    monkeypatch.setattr(publication, "observe_remote_branch", _remote("absent"))
    monkeypatch.setattr(
        publication, "pr_for_branch", lambda *a, **k: publication.PRLookupFailure("x")
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/x", tmp_path, pre_run_sha="a" * 40, resolve_pr=True
    )
    assert (proof.state, proof.pr_state) == ("publication_check_failed", "query_failed")


def test_matching_pr_head_is_publication_proof_when_remote_read_failed(
    monkeypatch, tmp_path
):
    expected = "b" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(publication, "observe_remote_branch", _remote("query_failed"))
    monkeypatch.setattr(
        publication, "resolve_pr_head", lambda *a, **k: PRHeadResolution(expected)
    )
    proof = publication.verify_branch_publication(
        "o/r", "feat/issue-410", tmp_path, pre_run_sha="a" * 40, env={}, pr=410
    )
    assert proof.state == "published"
    assert (proof.pr, proof.pr_state) == (410, "present")


def test_a_proven_pr_is_kept_on_the_outcome_for_the_terminal_hand_off(
    monkeypatch, tmp_path
):
    expected = "b" * 40
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: expected)
    monkeypatch.setattr(publication, "observe_remote_branch", _remote("query_failed"))
    monkeypatch.setattr(publication, "pr_for_branch", lambda *a, **k: 410)
    monkeypatch.setattr(
        publication, "resolve_pr_head", lambda *a, **k: PRHeadResolution(expected)
    )
    checked = publication.verify_changed_run_publication(
        RunOutcome(True, "built", pushed=True),
        "o/r",
        "feat/issue-410",
        tmp_path,
        pre_run_sha="a" * 40,
        resolve_pr=True,
    )
    assert checked.ok and checked.pr == "410"
    assert checked.publication_pr_state == "present"
    assert checked.pushed_sha == expected
    lookups = []
    monkeypatch.setattr(
        publication, "implement_pr_for_branch", lambda *a, **k: lookups.append(a)
    )
    found = publication.inspect_implement_branch_publication(
        "o/r",
        "feat/issue-410",
        tmp_path,
        pre_run_sha="a" * 40,
        verification=publication.outcome_publication_verification(
            checked, "feat/issue-410", tmp_path, pre_run_sha="a" * 40
        ),
        known_pr=410,
    )
    assert found.pr == 410 and lookups == []


@pytest.mark.parametrize(
    ("stdout", "rc", "stderr", "expected"),
    [
        (
            '{"state":"open","head":{"ref":"b","repo":{},"sha":"' + "C" * 40 + '"}}',
            0,
            "",
            ("c" * 40, "resolved"),
        ),
        ('{"state":"closed","merged":true}', 0, "", ("", "terminal")),
        ('{"state":"open","head":{"ref":"b","repo":null}}', 0, "", ("", "terminal")),
        ("", 1, "HTTP 404: Not Found", ("", "terminal")),
        ("", 1, "HTTP 502 Bad Gateway", ("", "transient")),
        ('{"state":"open","head":{"ref":"b","repo":{}}}', 0, "", ("", "transient")),
    ],
)
def test_pr_head_resolution_separates_lag_from_a_terminal_pr(
    monkeypatch, stdout, rc, stderr, expected
):
    calls = []

    def gh(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)

    monkeypatch.setattr(remote_proof, "sh", gh)
    head = remote_proof.resolve_pr_head("o/r", 7)
    assert (head.sha, head.state) == expected
    assert calls[0] == ["gh", "api", "repos/o/r/pulls/7", "--method", "GET"]
    assert len(calls) == (
        remote_proof.LOOKUP_ATTEMPTS if expected[1] == "transient" else 1
    )


# ── real git against a local bare origin ─────────────────────────────────────


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path, fixture_file_transport):
    """origin (bare) with main + a customer clone at ws/app."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        git(seed, "config", k, v)
    (seed / "a.txt").write_text("base\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    app = ws / "app"
    git(ws, "clone", "-q", str(origin), str(app))
    for k, v in (("user.email", "r@r"), ("user.name", "runner")):
        git(app, "config", k, v)
    git(app, "remote", "set-head", "origin", "main")
    return SimpleNamespace(origin=origin, seed=seed, app=app)


def advance_main(clone, text="upstream\n", name="b.txt"):
    (clone.seed / name).write_text(text)
    git(clone.seed, "add", "-A")
    git(clone.seed, "commit", "-qm", f"upstream {name}")
    git(clone.seed, "push", "-q", "origin", "main")


def test_new_branch_is_cut_from_origin_base_not_the_stale_local_head(clone):
    advance_main(clone)  # the clone's local main is now behind origin
    wt = gitops.prepare_worktree(clone.app, "feat/issue-1", create=True)
    assert wt == clone.app.parent / "app--feat-issue-1"
    assert (wt / "b.txt").exists()  # has upstream's commit
    assert wt.freshness == "fresh" and not wt.reused
    assert wt.remote_branch_absence_proven and not wt.remote_branch_preexisted


def test_a_collaborators_remote_branch_is_kept(clone):
    git(clone.seed, "checkout", "-qb", "feat/issue-2")
    (clone.seed / "c.txt").write_text("collab\n")
    git(clone.seed, "add", "-A")
    git(clone.seed, "commit", "-qm", "collab")
    git(clone.seed, "push", "-q", "origin", "feat/issue-2")
    wt = gitops.prepare_worktree(clone.app, "feat/issue-2", create=True)
    assert (wt / "c.txt").read_text() == "collab\n"
    assert wt.remote_branch_preexisted


def test_reused_worktree_is_freshened(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-3", create=True)
    advance_main(clone)
    again = gitops.prepare_worktree(
        clone.app, "feat/issue-3", create=True, freshen_base=True
    )
    assert again.reused and again.freshness == "merged"
    assert (wt / "b.txt").exists()


def test_freshen_aborts_a_conflict_and_skips_a_dirty_tree(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-4", create=True)
    (wt / "a.txt").write_text("mine\n")
    git(wt, "commit", "-qam", "mine")
    advance_main(clone, text="theirs\n", name="a.txt")
    assert gitops.freshen(wt, "main") == "conflict"
    assert gitops.wt_clean(str(wt))  # merge aborted, tree clean
    (wt / "a.txt").write_text("dirty\n")
    assert gitops.freshen(wt, "main") == "skipped"


def test_busy_worktree_is_refused(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-5", create=True)
    with gitops.busy(wt), pytest.raises(gitops.WorktreeBusyError):
        gitops.prepare_worktree(clone.app, "feat/issue-5", create=True)
    gitops.prepare_worktree(clone.app, "feat/issue-5", create=True)  # released


# ── a deleted checkout's stale registration (core 3c06dbd, #401) ────────────


def _vanish(wt):
    """Delete a linked worktree's directory behind git's back."""
    import shutil

    shutil.rmtree(wt)
    assert not wt.exists()


def test_deleted_checkout_is_pruned_and_rebuilt_from_the_remote_branch(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-10", create=True)
    (wt / "w.txt").write_text("pushed\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "pushed work")
    git(wt, "push", "-q", "-u", "origin", "feat/issue-10")
    pushed = gitops.head_sha(wt)
    _vanish(wt)
    again = gitops.prepare_worktree(clone.app, "feat/issue-10", create=True)
    assert again == wt and again.is_dir()
    assert gitops.head_sha(again) == pushed
    assert again.remote_branch_preexisted


def test_deleted_checkout_with_no_remote_branch_restarts_from_base(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-11", create=True)
    (wt / "stale.txt").write_text("never pushed\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "stale local head")
    _vanish(wt)
    advance_main(clone)
    again = gitops.prepare_worktree(clone.app, "feat/issue-11", create=True)
    assert again.is_dir() and again.remote_branch_absence_proven
    # The inaccessible stale head is not revived: the branch is re-cut from
    # the current origin/main.
    assert not (again / "stale.txt").exists()
    assert (again / "b.txt").exists()
    assert gitops.head_sha(again) == git(clone.app, "rev-parse", "origin/main")


def test_uncertain_remote_keeps_the_stale_local_branch(clone, monkeypatch):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-12", create=True)
    (wt / "local.txt").write_text("local only\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "local head")
    local = gitops.head_sha(wt)
    _vanish(wt)
    # ls-remote could not answer: absence is not proven, so no `branch -D`.
    monkeypatch.setattr(gitops, "origin_branch_sha", lambda *a, **k: None)
    again = gitops.prepare_worktree(clone.app, "feat/issue-12", create=True)
    assert not again.remote_branch_absence_proven
    assert gitops.head_sha(again) == local


def test_prune_runs_before_any_worktree_add_and_never_on_a_live_checkout(
    monkeypatch, tmp_path
):
    repo = tmp_path / "app"
    repo.mkdir()
    branch = "feat/issue-13"
    stale = tmp_path / "app--feat-issue-13"
    calls = []

    def fake_sh(args, cwd=None, env=None, timeout=None):
        calls.append(args)
        if args[:3] == ["git", "worktree", "list"]:
            out = (
                f"worktree {repo}\nbranch refs/heads/main\n\n"
                f"worktree {stale}\nbranch refs/heads/{branch}\n"
            )
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if args[:3] == ["git", "worktree", "add"]:
            pathlib.Path(args[args.index("-b") + 2 if "-b" in args else 3]).mkdir(
                exist_ok=True
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(gitops, "sh", fake_sh)
    monkeypatch.setattr(gitops, "origin_branch_sha", lambda *a, **k: "")
    gitops.prepare_worktree(repo, branch, create=True, base="main")
    prune_at = calls.index(["git", "worktree", "prune"])
    delete_at = calls.index(["git", "branch", "-D", branch])
    add_at = next(i for i, a in enumerate(calls) if a[:3] == ["git", "worktree", "add"])
    assert prune_at < delete_at < add_at
    assert calls[add_at][-1] == "origin/main"

    # Now the checkout is live: reuse it, never prune or delete.
    calls.clear()
    gitops.prepare_worktree(repo, branch, create=True, base="main")
    assert ["git", "worktree", "prune"] not in calls
    assert ["git", "branch", "-D", branch] not in calls


def test_runner_scratch_is_clean_but_real_work_is_not(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-6", create=True)
    (wt / ".autop").mkdir()
    (wt / ".autop" / "spec.md").write_text("x")
    assert gitops.wt_clean(str(wt))
    (wt / "new.py").write_text("x")
    assert not gitops.wt_clean(str(wt))


def test_publication_is_proven_only_by_the_remote_ref(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-7", create=True)
    before = gitops.head_sha(wt)
    (wt / "f.txt").write_text("work\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "work")
    unproven = publication.verify_branch_publication(
        "o/app", "feat/issue-7", wt, pre_run_sha=before
    )
    assert unproven.state == "unpublished_work"
    assert unproven.remote_branch_state == "absent"
    git(wt, "push", "-q", "-u", "origin", "feat/issue-7")
    proven = publication.verify_branch_publication(
        "o/app", "feat/issue-7", wt, pre_run_sha=before
    )
    assert proven.state == "published"
    assert proven.observed_sha == gitops.head_sha(wt)


def test_preserve_commits_and_pushes_unpublished_work(clone):
    wt = gitops.prepare_worktree(clone.app, "feat/issue-8", create=True)
    (wt / "wip.py").write_text("half done\n")
    saved = gitops.preserve_unpublished_work("o/app", 8, "feat/issue-8", wt, env=None)
    assert saved == "feat/issue-8"
    assert gitops.origin_branch_sha(wt, "feat/issue-8") == gitops.head_sha(wt)
    message = git(wt, "log", "-1", "--format=%B")
    assert message.startswith("chore(wip): preserve unpublished work for #8")
    assert "UNVERIFIED" in message


def test_preserve_label_pushes_a_separate_ref_and_never_the_branch(clone):
    """R029: an open PR's head never moves to a recovery commit."""
    wt = gitops.prepare_worktree(clone.app, "feat/issue-9", create=True)
    git(wt, "push", "-q", "-u", "origin", "feat/issue-9")
    pr_head = gitops.head_sha(wt)
    (wt / "wip.py").write_text("half done\n")
    saved = gitops.preserve_unpublished_work(
        "o/app", 9, "feat/issue-9", wt, env=None, preserve_label="feat/issue-9"
    )
    head = gitops.head_sha(wt)
    assert saved == f"attempt-preserve/feat-issue-9-{head[:12]}"
    assert gitops.origin_branch_sha(wt, saved) == head
    git(wt, "fetch", "-q", "origin", "feat/issue-9")
    assert git(wt, "rev-parse", "FETCH_HEAD").strip() == pr_head


def test_incomplete_review_work_is_preserved_off_the_pr_head(clone):
    """mail-web#1362: a stalled round's draft once landed on the PR head
    (b99146a) and was approved there. It now lands on its own ref, `pushed`
    stays false so the plane sees an unchanged PR, and the outcome names the
    ref for the hand-off."""
    wt = gitops.prepare_worktree(clone.app, "feat/issue-10", create=True)
    git(wt, "push", "-q", "-u", "origin", "feat/issue-10")
    pr_head = gitops.head_sha(wt)
    (wt / "wip.py").write_text("half done\n")
    stalled = RunOutcome(False, "shell phase stalled", subtype="phase_stall")
    outcome = review_worktree.preserve_incomplete_review_work(
        stalled, "o/app", 10, "feat/issue-10", wt, clone.app, env=None
    )
    assert outcome.pushed is False and outcome.pushed_sha == ""
    assert outcome.preserved_ref.startswith("attempt-preserve/feat-issue-10-")
    assert f"`{outcome.preserved_ref}`" in outcome.result
    assert "not on the PR" in outcome.result
    assert "preserved_ref" not in outcome.to_wire()
    assert gitops.origin_branch_sha(wt, outcome.preserved_ref) == gitops.head_sha(wt)
    git(wt, "fetch", "-q", "origin", "feat/issue-10")
    assert git(wt, "rev-parse", "FETCH_HEAD").strip() == pr_head


# ── PR lookup/creation with a recorded fake gh ───────────────────────────────


def fake_gh(monkeypatch, *responses):
    calls = []
    answers = iter(responses)

    def run(argv, **kwargs):
        calls.append(argv)
        rc, out, err = next(answers)
        return subprocess.CompletedProcess(argv, rc, out, err)

    monkeypatch.setattr(publication, "sh", run)
    return calls


def test_pr_for_branch_distinguishes_absence_from_failure(monkeypatch):
    calls = fake_gh(monkeypatch, (0, "", ""))
    assert publication.pr_for_branch("o/r", "fix/a&b") is None
    assert "head=o:fix/a&b" in calls[0]  # percent-encoded by gh, not split
    fake_gh(monkeypatch, (0, "42\n", ""))
    assert publication.pr_for_branch("o/r", "b") == 42
    fake_gh(monkeypatch, (1, "", "HTTP 404: Not Found"))
    failure = publication.pr_for_branch("o/r", "b")
    assert isinstance(failure, publication.PRLookupFailure) and not failure.auth_fault


def test_pr_lookup_retries_transient_and_flags_auth(monkeypatch):
    calls = fake_gh(monkeypatch, (1, "", "HTTP 502 Bad Gateway"), (0, "7\n", ""))
    assert publication.pr_for_branch("o/r", "b") == 7 and len(calls) == 2
    fake_gh(monkeypatch, *[(1, "", "HTTP 401: Bad credentials")] * 3)
    assert publication.pr_for_branch("o/r", "b").auth_fault is True


def test_draft_pr_is_labelled_at_creation_and_resolves_races(monkeypatch):
    calls = fake_gh(
        monkeypatch,
        (0, "Add the  widget\n", ""),  # gh issue view --jq .title
        (0, "https://github.com/o/r/pull/9\n", ""),
        (0, "", ""),  # gh pr comment
    )
    assert (
        publication.create_draft_pr(
            "o/r", 5, "feat/issue-5", base="main", label="autop"
        )
        == 9
    )
    assert calls[0][:4] == ["gh", "issue", "view", "5"]
    argv = calls[1]
    assert argv[:4] == ["gh", "pr", "create", "--draft"]
    assert (
        argv[argv.index("--label") + 1] == "autop"
    )  # set at creation, as the agent does
    # The issue's own title, never "Autop recovery for #5" (repair note below).
    assert argv[argv.index("--title") + 1] == "Add the widget"
    assert "<!-- autop:publication-recovery -->" in argv[argv.index("--body") + 1]
    note = calls[2]
    assert note[:5] == ["gh", "pr", "comment", "9", "--repo"]
    body = note[note.index("--body") + 1]
    assert body.startswith(publication.REPAIR_MARKER)
    assert "`feat/issue-5`" in body and "publication recovery" in body
    calls = fake_gh(
        monkeypatch,
        (1, "", "HTTP 404"),
        (1, "", "a pull request for branch already exists"),
        (0, "11\n", ""),
    )
    assert publication.create_draft_pr("o/r", 5, "feat/issue-5") == 11
    # An unreadable issue still gets a plain name; a lost race posts no note.
    assert calls[1][calls[1].index("--title") + 1] == "Resolve #5"
    assert not any(c[:3] == ["gh", "pr", "comment"] for c in calls)


def test_repair_note_failure_keeps_the_proven_draft(monkeypatch):
    calls = fake_gh(
        monkeypatch,
        (0, "Add the widget\n", ""),
        (0, "https://github.com/o/r/pull/9\n", ""),
        (1, "", "HTTP 502"),
    )
    assert publication.create_draft_pr("o/r", 5, "b", repair_note="exact-SHA note") == 9
    assert "exact-SHA note" in calls[2][calls[2].index("--body") + 1]


def test_reviewed_description_skips_the_title_read_and_the_note(monkeypatch):
    calls = fake_gh(monkeypatch, (0, "https://github.com/o/r/pull/9\n", ""))
    assert publication.create_draft_pr("o/r", 5, "b", title="feat: x", body="B") == 9
    assert len(calls) == 1 and calls[0][calls[0].index("--title") + 1] == "feat: x"


def test_publication_failure_keeps_verifier_facts_first():
    outcome = publication.publication_failure(
        RunOutcome(True, "done"),
        "o/r",
        None,
        saved="feat/x",
        detail="unpublished_work: branch='feat/x'",
    )
    assert outcome.subtype == "publication_failed" and not outcome.ok
    assert outcome.result.startswith("unpublished_work: ")
    assert "preserved on `feat/x`" in outcome.result
    auth = publication.publication_auth_failure(
        RunOutcome(True, "done"), "o/r", "feat/x", "HTTP 401"
    )
    assert auth.subtype == "publication_auth_failed"
    assert "republish branch `feat/x`" in auth.result
    assert dataclasses.replace(auth, ok=True).ok  # still a RunOutcome


def test_worktree_path_is_a_sibling_of_the_clone():
    repo = pathlib.Path("/w/app")
    assert gitops.worktree_path(repo, "feat/issue-9") == pathlib.Path(
        "/w/app--feat-issue-9"
    )


@pytest.mark.parametrize("head_repo", ["autop-dev/web", "other/web", ""])
def test_pr_refs_uses_rest_repository_identity(monkeypatch, head_repo):
    calls = []
    env = {"TASK_ENV": "test"}

    def read(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "head": {
                        "ref": "feat/issue-8",
                        "sha": "a" * 40,
                        "repo": {"full_name": head_repo},
                    },
                    "base": {"ref": "epic/004-job-detail-insight"},
                    "draft": True,
                    "state": "open",
                }
            ),
        )

    monkeypatch.setattr(publication, "sh", read)
    assert publication.pr_refs("autop-dev/web", 21, env=env) == {
        "branch": "feat/issue-8",
        "sha": "a" * 40,
        "head_repo": head_repo,
        "base": "epic/004-job-detail-insight",
        "draft": True,
        "state": "open",
    }
    assert calls == [(["gh", "api", "repos/autop-dev/web/pulls/21"], {"env": env})]


@pytest.mark.parametrize(
    "payload",
    [
        "invalid",
        "[]",
        "null",
        '{"head": [1]}',
        '{"head": "invalid"}',
        '{"head": {"repo": 1}}',
    ],
)
def test_pr_refs_rejects_malformed_rest_response(monkeypatch, payload):
    monkeypatch.setattr(
        publication, "sh", lambda *a, **k: SimpleNamespace(returncode=0, stdout=payload)
    )
    assert publication.pr_refs("autop-dev/web", 21) is None


def test_pr_refs_rejects_failed_rest_read(monkeypatch):
    monkeypatch.setattr(
        publication, "sh", lambda *a, **k: SimpleNamespace(returncode=1, stdout="{}")
    )
    assert publication.pr_refs("autop-dev/web", 21) is None
