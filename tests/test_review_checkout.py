"""Detached PR-head review checkout (control spec 083 US1)."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from autop_runner.config import RunnerConfig
from autop_runner.executor import gitops
from autop_runner.executor import review as rv
from autop_runner.executor import review_diff as rd
from autop_runner.executor.review_checkout import (
    CheckoutFailed,
    HeadMoved,
    head_checkout,
)
from autop_runner.executor.settings import RuntimeSettings

SHA = "a" * 40


def _git(cwd: pathlib.Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class _Sink:
    def __init__(self):
        self.lines: list[str] = []

    def activity(self, line: str) -> None:
        self.lines.append(line)

    def update(self, **_fields) -> None:
        pass


class _Session:
    def __init__(self, job_id: str = "12345678-job"):
        self.job = {"job_id": job_id}
        self._sink = _Sink()

    def sink(self):
        return self._sink


class _ExecutorSession(_Session):
    def __init__(self, head: str):
        super().__init__()
        self.client = object()
        self.abort = threading.Event()
        self.job = {
            "job_id": "12345678-job",
            "repo": {"full_name": "acme/app"},
            "packet": {
                "pr": {"number": 12, "head_sha": head, "branch": "main"},
                "files": ["file0.txt"],
                "route": {
                    "flow": "pr_review",
                    "full": {
                        "provider": "claude",
                        "model": "opus",
                        "max_turns": 24,
                    },
                },
            },
        }

    @property
    def packet(self):
        return self.job["packet"]

    def lose(self):
        self.abort.set()


@contextlib.contextmanager
def _prepared_read_repos(*_args, **_kwargs):
    yield {}, (), None


def _checkout_failure_outcome(monkeypatch, tmp_path, config, failure):
    @contextlib.contextmanager
    def failed_checkout(*_args, **_kwargs):
        raise failure
        yield

    monkeypatch.setattr(rv.read_repos, "job_context", _prepared_read_repos)
    monkeypatch.setattr(rv, "head_checkout", failed_checkout)
    session = _ExecutorSession("a" * 40)
    execute = rv.make_pr_review_executor(
        config, RuntimeSettings(state_dir=tmp_path / "state")
    )
    return execute(session)


@pytest.fixture
def repository(tmp_path, fixture_file_transport):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "app"
    origin.mkdir()
    _git(origin, "init", "--bare")
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "test@example.com")
    for index in range(8):
        (seed / f"file{index}.txt").write_text(f"file {index}\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "head")
    head = _git(seed, "rev-parse", "HEAD")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")
    _git(seed, "push", "origin", "HEAD:refs/pull/12/head")
    _git(tmp_path, "clone", str(origin), str(clone))
    _git(clone, "checkout", "main")
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {"acme/app": {"workspace": str(clone)}},
            "runtimes": ["claude"],
        }
    )
    return origin, clone, head, config


def _registered(clone: pathlib.Path) -> list[pathlib.Path]:
    return [
        pathlib.Path(line.removeprefix("worktree "))
        for line in _git(clone, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]


def _reviewer_script(path: pathlib.Path) -> pathlib.Path:
    path.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys, time

prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
files = [pathlib.Path(f"file{{index}}.txt").read_text() for index in range(8)]
(log / "runtime.json").write_text(json.dumps({{
    "argv": sys.argv[1:], "files": files, "prompt": prompt,
}}))

def emit(event):
    print(json.dumps(event), flush=True)

emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "r-1"}})
if os.environ.get("WAIT_FOR_CANCEL"):
    (log / "started").write_text("ready")
    while True:
        time.sleep(0.05)
emit({{"type": "result", "subtype": "success", "num_turns": 9,
      "result": "VERDICT: APPROVE"}})
"""
    )
    path.chmod(0o755)
    return path


def test_reviewer_runs_in_a_detached_checkout_at_the_head(repository):
    _, clone, head, config = repository
    before = (
        _git(clone, "rev-parse", "HEAD"),
        _git(clone, "status", "--porcelain"),
        _git(clone, "diff", "--cached"),
    )
    with head_checkout(
        config, _Session(), "acme/app", 12, head, os.environ
    ) as checkout:
        assert checkout is not None
        assert checkout.path.name.startswith("app--review-")
        assert _git(checkout.path, "rev-parse", "HEAD") == head
        assert _git(checkout.path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _registered(clone) == [clone]
    assert before == (
        _git(clone, "rev-parse", "HEAD"),
        _git(clone, "status", "--porcelain"),
        _git(clone, "diff", "--cached"),
    )


def test_reviewer_fetches_a_fork_head_from_the_pull_ref(repository, tmp_path):
    origin, clone, _, config = repository
    fork = tmp_path / "fork"
    _git(tmp_path, "clone", str(origin), str(fork))
    _git(fork, "checkout", "main")
    _git(fork, "config", "user.name", "Fork Author")
    _git(fork, "config", "user.email", "fork@example.com")
    (fork / "fork-only.txt").write_text("fork head\n")
    _git(fork, "add", "fork-only.txt")
    _git(fork, "commit", "-m", "fork head")
    fork_head = _git(fork, "rev-parse", "HEAD")
    _git(fork, "push", "origin", "HEAD:refs/pull/12/head")

    absent = subprocess.run(
        ["git", "cat-file", "-e", f"{fork_head}^{{commit}}"],
        cwd=clone,
        capture_output=True,
        text=True,
    )
    assert absent.returncode != 0

    with head_checkout(
        config, _Session(), "acme/app", 12, fork_head, os.environ
    ) as checkout:
        assert checkout is not None
        assert _git(checkout.path, "rev-parse", "HEAD") == fork_head
    assert _registered(clone) == [clone]


def test_a_reviewer_that_reads_eight_files_locally_still_verdicts(
    repository, monkeypatch, tmp_path
):
    _, _, head, config = repository
    logs = tmp_path / "logs"
    logs.mkdir()
    claude = _reviewer_script(tmp_path / "claude")
    packet = {
        "pr": {"number": 12, "head_sha": head, "branch": "main"},
        "files": ["file0.txt"],
        "route": {
            "flow": "pr_review",
            "full": {"provider": "claude", "model": "opus", "max_turns": 24},
        },
    }
    route = rv.FlowRoute.from_wire(packet["route"])
    with head_checkout(
        config, _Session(), "acme/app", 12, head, os.environ
    ) as checkout:
        assert checkout is not None
        monkeypatch.setattr(rd, "pr_head_sha", lambda *_a, **_kw: head)
        monkeypatch.setattr(
            rd,
            "build_context",
            lambda *_a, **_kw: (
                "PR #12 in acme/app\n\ntitle\n\n=== DIFF ===\n"
                "diff --git a/file0.txt b/file0.txt\n"
                "--- a/file0.txt\n+++ b/file0.txt\n+x\n"
            ),
        )
        reviewer = rv.make_reviewer(
            route,
            RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(claude)),
            env={**os.environ, "LOG_DIR": str(logs)},
            cwd=checkout.path,
            environment=rv.environment_paragraph(head, checkout.path),
            budget=rv.budget_paragraph(route.full.max_turns),
        )
        result = rv.compute_verdict(packet, "acme/app", review=reviewer, env={})
        assert result.ok and result.verdict == "APPROVE"
    runtime = json.loads((logs / "runtime.json").read_text())
    assert runtime["files"] == [f"file {index}\n" for index in range(8)]
    cap_index = runtime["argv"].index("--max-turns")
    assert runtime["argv"][cap_index + 1] == "24"


def test_prompt_names_the_checkout_and_the_budget(repository):
    _, clone, head, _ = repository
    checkout = clone.parent / "app--review-12345678"
    environment = rv.environment_paragraph(head, checkout)
    budget = rv.budget_paragraph(24)
    prompt = rv.reviewer_prompt("CTX", environment=environment, budget=budget)
    assert str(checkout) in prompt and head in prompt
    assert "read-only checkout" in prompt and "at most 24 turns" in prompt
    assert "each tool call ends a turn" in prompt
    assert "There is no repository checkout" not in prompt


@pytest.mark.parametrize("ending", ["verdict", "failure"])
def test_checkout_is_removed_after_verdict_and_failure(repository, ending):
    _, clone, head, config = repository
    try:
        with head_checkout(
            config,
            _Session(f"{ending}-00000000"),
            "acme/app",
            12,
            head,
            os.environ,
        ) as checkout:
            assert checkout is not None and checkout.path.exists()
            if ending == "failure":
                raise RuntimeError("review failed")
    except RuntimeError:
        pass
    assert _registered(clone) == [clone]


def test_cancel_removes_prunes_and_releases_the_busy_checkout(
    repository, monkeypatch, tmp_path
):
    _, clone, head, config = repository
    logs = tmp_path / "logs"
    logs.mkdir()
    claude = _reviewer_script(tmp_path / "claude")
    session = _ExecutorSession(head)
    path = clone.parent / "app--review-12345678"
    calls = []
    original_sh = gitops.sh

    def recording_sh(args, **kwargs):
        calls.append(args)
        return original_sh(args, **kwargs)

    monkeypatch.setattr(gitops, "sh", recording_sh)
    result = {}

    def review_until_cancelled():
        try:
            with head_checkout(
                config, session, "acme/app", 12, head, os.environ
            ) as checkout:
                assert checkout is not None
                route = rv.FlowRoute.from_wire(session.packet["route"])
                reviewer = rv.make_reviewer(
                    route,
                    RuntimeSettings(
                        state_dir=tmp_path / "state", claude_bin=str(claude)
                    ),
                    env={
                        **os.environ,
                        "LOG_DIR": str(logs),
                        "WAIT_FOR_CANCEL": "1",
                    },
                    cancel=session.abort,
                    cwd=checkout.path,
                    environment=rv.environment_paragraph(head, checkout.path),
                    budget=rv.budget_paragraph(route.full.max_turns),
                )
                result["run"] = reviewer("review context")
        except (AssertionError, OSError, RuntimeError) as exc:
            result["error"] = exc

    thread = threading.Thread(target=review_until_cancelled)
    thread.start()
    for _ in range(200):
        if (logs / "started").exists():
            break
        time.sleep(0.05)
    else:
        pytest.fail("review runtime did not start")

    assert path.exists() and path in _registered(clone)
    assert gitops.is_busy(path)
    session.abort.set()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert "error" not in result
    assert not result["run"].ok and result["run"].subtype == "cancelled"
    assert not path.exists() and _registered(clone) == [clone]
    assert ["git", "worktree", "prune"] in calls
    assert not gitops.is_busy(path)


def test_partial_worktree_add_is_removed_when_git_raises(repository, monkeypatch):
    _, clone, head, config = repository
    original_sh = gitops.sh
    partial_path = clone.parent / "app--review-12345678"

    def partial_add(args, **kwargs):
        result = original_sh(args, **kwargs)
        if args[:3] == ["git", "worktree", "add"]:
            assert result.returncode == 0 and partial_path.exists()
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return result

    monkeypatch.setattr(gitops, "sh", partial_add)
    with (
        pytest.raises(CheckoutFailed, match="worktree add") as caught,
        head_checkout(config, _Session(), "acme/app", 12, head, os.environ),
    ):
        pass
    assert caught.value.step == "worktree add"
    assert not partial_path.exists()
    assert _registered(clone) == [clone]


def test_worktree_add_exception_does_not_remove_a_busy_checkout(
    repository, monkeypatch
):
    _, clone, head, config = repository
    original_sh = gitops.sh
    busy_path = clone.parent / "app--review-12345678"
    _git(clone, "worktree", "add", "--detach", str(busy_path), head)

    def failed_add(args, **kwargs):
        if args[:3] == ["git", "worktree", "add"]:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return original_sh(args, **kwargs)

    monkeypatch.setattr(gitops, "sh", failed_add)
    with (
        gitops.busy(busy_path),
        pytest.raises(CheckoutFailed, match="worktree add"),
        head_checkout(config, _Session(), "acme/app", 12, head, os.environ),
    ):
        pass
    assert busy_path.exists() and busy_path in _registered(clone)
    original_sh(
        ["git", "worktree", "remove", "--force", str(busy_path)], cwd=str(clone)
    )


def test_orphan_review_worktree_is_swept_and_a_busy_one_kept(repository):
    _, clone, head, config = repository
    dead = clone.parent / "app--review-dead"
    live = clone.parent / "app--review-live"
    _git(clone, "worktree", "add", "--detach", str(dead), head)
    _git(clone, "worktree", "add", "--detach", str(live), head)
    with (
        gitops.busy(live),
        head_checkout(config, _Session(), "acme/app", 12, head, os.environ),
    ):
        paths = _registered(clone)
        assert dead not in paths and live in paths
    _git(clone, "worktree", "remove", "--force", str(live))
    assert _registered(clone) == [clone]


@pytest.mark.parametrize("second_uses_alias", [False, True])
def test_concurrent_reviews_keep_live_checkout_with_symlinked_parent(
    repository, tmp_path, second_uses_alias
):
    _, clone, head, config = repository
    alias = tmp_path / "alias"
    alias.symlink_to(clone.parent, target_is_directory=True)
    alias_config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {"acme/app": {"workspace": str(alias / clone.name)}},
            "runtimes": ["claude"],
        }
    )
    second_config = alias_config if second_uses_alias else config
    # Overlap the lifetimes deterministically: the second job sweeps while
    # the first reviewer still owns and reads its checkout.
    with head_checkout(
        alias_config, _Session("first-job"), "acme/app", 12, head, os.environ
    ) as first:
        assert first is not None
        with head_checkout(
            second_config, _Session("second-job"), "acme/app", 12, head, os.environ
        ) as second:
            assert second is not None and first.path != second.path
            assert set(_registered(clone)) == {
                clone.resolve(),
                first.path.resolve(),
                second.path.resolve(),
            }
            assert (first.path / "file0.txt").read_text() == "file 0\n"
            assert _git(first.path, "rev-parse", "HEAD") == head
            assert _git(second.path, "rev-parse", "HEAD") == head
        assert first.path.exists() and not second.path.exists()
        assert gitops.is_busy(first.path.resolve())
        assert not gitops.is_busy(second.path.resolve())
    assert not first.path.exists() and not gitops.is_busy(first.path.resolve())
    assert _registered(clone) == [clone]


def test_unreachable_head_sha_is_the_head_moved_outcome(
    repository, monkeypatch, tmp_path
):
    _, clone, _, config = repository
    with (
        pytest.raises(HeadMoved),
        head_checkout(config, _Session(), "acme/app", 12, SHA, os.environ),
    ):
        pass
    assert _registered(clone) == [clone]
    outcome = _checkout_failure_outcome(monkeypatch, tmp_path, config, HeadMoved())
    assert outcome.state == "failed"
    assert outcome.detail["head_moved"] is True
    assert outcome.detail["note"] == "PR head changed before review — no verdict"


def test_missing_pull_head_ref_is_the_head_moved_outcome(repository):
    origin, clone, head, config = repository
    _git(origin, "update-ref", "-d", "refs/pull/12/head")
    with (
        pytest.raises(HeadMoved),
        head_checkout(config, _Session(), "acme/app", 12, head, os.environ),
    ):
        pass
    assert _registered(clone) == [clone]


def test_fetch_failure_fails_before_the_reviewer_with_repo_and_step(
    repository, monkeypatch, tmp_path
):
    origin, clone, head, config = repository
    origin.rename(origin.with_suffix(".gone"))
    invoked = False
    with (
        pytest.raises(CheckoutFailed, match="fetch") as caught,
        head_checkout(config, _Session(), "acme/app", 12, head, os.environ),
    ):
        invoked = True
    assert caught.value.step == "fetch" and not invoked
    assert _registered(clone) == [clone]
    outcome = _checkout_failure_outcome(
        monkeypatch, tmp_path, config, CheckoutFailed("fetch", "origin unavailable")
    )
    assert outcome.state == "failed" and outcome.effect_free
    assert outcome.detail["reviewer_healthy"] is False
    assert outcome.detail["head_moved"] is False
    assert outcome.detail["note"] == (
        "review checkout failed: fetch for acme/app: origin unavailable"
    )


def test_lock_failure_fails_before_the_reviewer_with_repo_and_step(
    repository, monkeypatch, tmp_path
):
    _, _, head, config = repository
    reviewer_invoked = False

    @contextlib.contextmanager
    def failed_repo_lock(_clone):
        raise TimeoutError("timed out waiting for repository lock")
        yield

    def unexpected_reviewer(*_args, **_kwargs):
        nonlocal reviewer_invoked
        reviewer_invoked = True
        raise AssertionError("reviewer must not run when checkout locking fails")

    monkeypatch.setattr(gitops, "repo_lock", failed_repo_lock)
    monkeypatch.setattr(rv, "make_reviewer", unexpected_reviewer)
    monkeypatch.setattr(rv.read_repos, "job_context", _prepared_read_repos)

    outcome = rv.make_pr_review_executor(
        config, RuntimeSettings(state_dir=tmp_path / "state")
    )(_ExecutorSession(head))

    assert not reviewer_invoked
    assert outcome.state == "failed" and outcome.effect_free
    assert outcome.detail["reviewer_healthy"] is False
    assert outcome.detail["head_moved"] is False
    assert outcome.detail["note"] == (
        "review checkout failed: repository lock for acme/app: "
        "timed out waiting for repository lock"
    )
