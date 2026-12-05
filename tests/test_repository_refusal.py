"""Spec 095 US4 S15: executor fallbacks must preserve repository refusals."""

from contextlib import nullcontext
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autop_runner.config import RunnerConfig
from autop_runner.executor import (
    authoring,
    credential_check,
    epic,
    fixes,
    gitops,
    implement,
    implement_recovery,
    issue_mention,
    read_repos,
    reap,
    review_preflight,
    setup,
)
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.settings import RuntimeSettings
from tests.conftest import git_metadata
from tests.fakeplane import FakePlane
from tests.test_worker import worker

KEY = "remote.origin.uploadpack"
VALUE = "/private/checkout-controlled-program"
REASON = f"unsafe repository configuration: {KEY}"


@pytest.fixture
def unsafe(tmp_path, monkeypatch):
    path = tmp_path / "unsafe"
    (path / ".git").mkdir(parents=True)
    (path / ".git/config").write_text(f'[remote "origin"]\nuploadpack = {VALUE}\n')
    # Stub the read-only config listing; no repository/agent command may run.
    subprocess = Mock(side_effect=AssertionError("unexpected subprocess"))

    def run(argv, **kwargs):
        if argv[:3] == ["git", "config", "--file"]:
            assert argv[3:] == [
                str(path / ".git/config"),
                "--no-includes",
                "--null",
                "--list",
            ]
            return CompletedProcess(argv, 0, f"{KEY}\n{VALUE}\0".encode(), b"")
        return subprocess(argv, **kwargs)

    monkeypatch.setattr(gitops.subprocess, "run", run)

    def refuse(*args, **kwargs):
        gitops.sh(["git", "status", "--porcelain"], cwd=str(path), env={})

    return path, refuse, subprocess


def _report(executor, **packet):
    plane = FakePlane()
    job = plane.add_job(
        kind="implement", repo={"id": 9, "full_name": "acme/control"}, **packet
    )
    worker(plane, executors={"implement": executor}).run(max_jobs=1)
    report = plane.terminal[f"att-{job}"]
    assert report["action"] == "fail"
    assert report["retryable"] is False
    assert report["outcome"] == {"reason": REASON, "runner_name": "mini"}
    assert VALUE not in str(report)
    return report


def _config(tmp_path, secondary):
    control = tmp_path / "control"
    git_metadata(control / ".git")
    return RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {
                "acme/control": {"workspace": str(control)},
                "acme/app": {"workspace": str(secondary)},
            },
            "runtimes": ["claude"],
        }
    ), control


def test_setup_secondary_repository_refusal_reaches_terminal_report(
    tmp_path, monkeypatch, unsafe
):
    path, _, subprocess = unsafe
    config, control = _config(tmp_path, path)
    wt = tmp_path / "control--setup-s1"
    wt.mkdir()
    # Prepare a healthy control tree first, then encounter the unsafe product
    # clone through the real RunnerConfig.clone_of inspection.
    monkeypatch.setattr(setup, "_has_origin_base", lambda *a: True)
    monkeypatch.setattr(gitops, "prepare_worktree", lambda *a, **k: wt)
    removed = Mock()
    monkeypatch.setattr(gitops, "remove_worktree", removed)
    agent = Mock(side_effect=AssertionError("unsafe repository reached agent"))
    monkeypatch.setattr(setup, "run_agent", agent)
    _report(
        setup.make_setup_executor(config, RuntimeSettings(state_dir=tmp_path)),
        session_id="s1",
        control={"full_name": "acme/control", "default_branch": "main"},
        repos=[{"full_name": "acme/app", "default_branch": "main"}],
    )
    removed.assert_called_once()
    assert removed.call_args.args[:3] == (control, wt, "setup/s1")
    assert not gitops.is_busy(wt)
    agent.assert_not_called()
    subprocess.assert_not_called()


@pytest.mark.parametrize("flow", ["authoring", "implement", "issue_mention", "epic"])
def test_worktree_refusal_is_not_reclassified_as_setup_failure(
    tmp_path, monkeypatch, unsafe, flow
):
    path, refuse, subprocess = unsafe
    config, _ = _config(tmp_path, path)
    settings = RuntimeSettings(state_dir=tmp_path)
    monkeypatch.setattr(
        read_repos, "job_context", lambda *a, **k: nullcontext(({}, (), None))
    )
    monkeypatch.setattr(credential_check, "preflight", lambda *a: None)
    monkeypatch.setattr(gitops, "prepare_worktree", refuse)
    monkeypatch.setattr(epic, "finalize_worktree", refuse)
    monkeypatch.setattr(
        authoring,
        "TokenBroker",
        lambda *a, **k: nullcontext(SimpleNamespace(scratch=str(tmp_path))),
    )
    monkeypatch.setattr(authoring, "job_env", lambda *a: {})
    factories = {
        "authoring": authoring.make_authoring_executor,
        "implement": implement.make_implement_executor,
        "issue_mention": issue_mention.make_issue_mention_executor,
        "epic": epic.make_epic_finalize_executor,
    }
    _report(
        factories[flow](config, settings),
        session_id="s1",
        branch="feat/issue-1",
        issue={"number": 1, "body": "Do the thing"} if flow == "implement" else 1,
        comment_id=123,
        instruction="Do the thing",
        route={"flow": flow, "full": {"provider": "claude"}},
    )
    subprocess.assert_not_called()


def test_credential_probe_does_not_fail_open_on_unsafe_config(tmp_path, unsafe):
    path, _, subprocess = unsafe
    _report(lambda session: credential_check.preflight(session, path, {}))
    subprocess.assert_not_called()


@pytest.mark.parametrize("phase", ["resolve", "reset"])
def test_review_refusal_never_attempts_repair(tmp_path, monkeypatch, unsafe, phase):
    _, refuse, subprocess = unsafe
    if phase == "resolve":
        monkeypatch.setattr(review_preflight, "review_worktree", refuse)
    else:
        monkeypatch.setattr(
            review_preflight, "review_worktree", lambda *a, **k: (tmp_path, None)
        )
        monkeypatch.setattr(review_preflight, "reset_review_worktree", refuse)
    repair = Mock(side_effect=AssertionError("unsafe checkout must not be repaired"))
    monkeypatch.setattr(review_preflight, "repair_review_worktree", repair)
    _report(
        lambda session: review_preflight.prepare_with_recovery(
            tmp_path, "feat/x", "job"
        )
    )
    repair.assert_not_called()
    subprocess.assert_not_called()


@pytest.mark.parametrize("flow", [fixes, epic])
def test_preservation_refusal_reaches_worker(tmp_path, monkeypatch, unsafe, flow):
    _, refuse, subprocess = unsafe
    monkeypatch.setattr(flow, "_has_local_work", lambda *a: True)
    monkeypatch.setattr(gitops, "preserve_unpublished_work", refuse)
    _report(
        lambda session: flow._preserve_local_work(
            "acme/app", 1, "feat/x", tmp_path, "a" * 40, {}
        )
    )
    subprocess.assert_not_called()


def test_timeout_publication_refusal_is_not_hidden_by_timeout(
    tmp_path, monkeypatch, unsafe
):
    _, refuse, subprocess = unsafe
    monkeypatch.setattr(
        implement_recovery,
        "reusable_draft_for_branch",
        lambda *a, **k: (None, None, None),
    )
    monkeypatch.setattr(implement_recovery, "publish_existing_commits", refuse)
    _report(
        lambda session: implement_recovery.publish_implement_timeout(
            "acme/app",
            1,
            "feat/x",
            tmp_path,
            tmp_path,
            RunOutcome(False, "timeout", subtype="timeout"),
            env={},
            attempt=1,
            marker="<!-- autop -->",
        )
    )
    subprocess.assert_not_called()


def test_replacement_worktree_refusal_reaches_worker(tmp_path, monkeypatch, unsafe):
    _, refuse, subprocess = unsafe
    monkeypatch.setattr(
        implement.reuse, "set_aside_residue", lambda *a, **k: tmp_path / "aside"
    )
    monkeypatch.setattr(gitops, "prepare_worktree", refuse)
    _report(
        lambda session: implement._fresh_beside_leftover(
            tmp_path, "feat/x", tmp_path, {}, {}
        )
    )
    subprocess.assert_not_called()


def test_cleanup_refusal_cannot_report_success(unsafe):
    path, _, subprocess = unsafe
    _report(lambda session: gitops.remove_worktree(path, path / "wt", "feat/x", {}))
    subprocess.assert_not_called()


def test_reaper_refusal_cannot_report_success(tmp_path, monkeypatch, unsafe):
    path, refuse, subprocess = unsafe
    wt = SimpleNamespace(path=path, prunable=False)
    monkeypatch.setattr(reap.inspect, "list_worktrees", lambda *a: [wt])
    monkeypatch.setattr(reap.inspect, "is_sibling", lambda *a: True)
    monkeypatch.setattr(reap.Reaper, "_git", lambda *a: SimpleNamespace(returncode=0))
    monkeypatch.setattr(reap.Reaper, "_reap", refuse)
    _report(
        lambda session: reap.Reaper(
            session,
            "acme/app",
            tmp_path,
            {},
            RuntimeSettings(state_dir=tmp_path),
            lambda: 0,
        ).run()
    )
    subprocess.assert_not_called()
