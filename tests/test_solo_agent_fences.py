"""Exercise the shims with disposable credentials and a mocked Git transport."""

import os
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from autop_runner import gitenv
from autop_runner.client import PlaneClient
from autop_runner.credentials import git_wrapper
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import external, routing
from autop_runner.executor.settings import RuntimeSettings

BRANCH = "refs/heads/feat/issue-44"
KINDS = ("implement", "pre_review", "pr_review", "address_review")
HTTPS = "https://github.com/local/product.git"


@pytest.fixture
def job(monkeypatch, tmp_path):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    directory = tmp_path.resolve() / "product.git"
    directory.mkdir()
    (directory / "objects").mkdir()
    (directory / "refs").mkdir()
    (directory / "HEAD").write_text("ref: refs/heads/main\n")
    return {
        "job_id": "job-10",
        "kind": "implement",
        "repo": {"full_name": "local/product", "git_dir": str(directory)},
    }


@pytest.fixture
def operator_gh(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nprintf '%s\n' 'operator gh ran'\n")
    gh.chmod(0o700)
    return gh, {"PATH": f"{tmp_path}{os.pathsep}{os.defpath}", "AUTOP_REAL_GH": str(gh)}


def _configs(env):
    return {
        env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(env["GIT_CONFIG_COUNT"]))
    }


def test_gh_is_refused_whatever_the_arguments_and_real_gh_never_runs(job, operator_gh):
    real, operator_env = operator_gh
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job, push_refs=BRANCH) as broker:
        env = job_env(broker, operator_env)
        assert "AUTOP_REAL_GH" not in env
        assert {
            key: value
            for key, value in _configs(env).items()
            if key.startswith("credential.")
        } == {"credential.helper": ""}
        assert env["GIT_ALLOW_PROTOCOL"] == "file"
        outer = broker.dir / "outer-gh"
        outer.write_text(external.guard_script(str(real), "gh", block_project=True))
        outer.chmod(0o700)
        for executable in ("gh", str(outer)):
            for args in ([], ["--version"], ["auth", "status"], ["pr", "create"]):
                result = subprocess.run(
                    [executable, *args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert (result.returncode, result.stdout, result.stderr) == (
                    1,
                    "",
                    "gh is not available in Solo\n",
                )
    client.publishing_token.assert_not_called()
    settings = RuntimeSettings(state_dir=real.parent)
    for kind in KINDS:
        assert "Bash(gh" not in routing.allowed_tools(kind)
        assert "Bash(gh:*)" in routing.disallowed_tools(settings, kind).split(",")


@pytest.fixture
def push(monkeypatch, job):
    for name, value in (
        ("_paths", ("git-dir",)),
        ("_paused", False),
        ("_guarded", False),
        ("published", []),
    ):
        monkeypatch.setattr(git_wrapper, name, lambda *args, result=value: result)
    monkeypatch.delenv("AUTOP_PUSH_REFS", raising=False)
    client = Mock(spec=PlaneClient)
    directory = job["repo"]["git_dir"]

    def invoke(
        target,
        ref=BRANCH,
        *,
        kind="implement",
        origin=None,
        push_refs=BRANCH,
        lose_after_dry_run=False,
    ):
        remotes = {"origin": [origin or directory], "foreign": [directory, HTTPS]}
        executions = []
        lost = threading.Event()

        def run(argv, **kwargs):
            if argv[1:] == ["symbolic-ref", "--quiet", "HEAD"]:
                return subprocess.CompletedProcess(argv, 0, f"{BRANCH}\n".encode(), b"")
            if argv[1:5] == ["remote", "get-url", "--push", "--all"]:
                urls = remotes.get(argv[-1])
                return subprocess.CompletedProcess(
                    argv, 0 if urls else 2, "\n".join(urls or []), ""
                )
            if argv[1:4] == ["config", "--null", "--get-regexp"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            assert "--dry-run" in argv
            executions.append(argv)
            if lose_after_dry_run:
                lost.set()
            porcelain = f"To origin\n*\tHEAD:{ref}\t[new branch]\n"
            return subprocess.CompletedProcess(argv, 0, porcelain, "")

        def execute(real, argv):
            executions.append(argv)
            raise SystemExit(0)

        monkeypatch.setattr(git_wrapper.subprocess, "run", run)
        monkeypatch.setattr(git_wrapper.os, "execv", execute)
        monkeypatch.setattr(sys, "argv", ["shim", "git", "push", target, f"HEAD:{ref}"])
        with TokenBroker(
            client, dict(job, kind=kind), push_refs=push_refs, lease_lost=lost
        ) as broker:
            monkeypatch.setenv("AUTOP_TOKEN_SOCKET", str(broker.socket_path))
            with pytest.raises(SystemExit) as exited:
                git_wrapper.main()
        client.publishing_token.assert_not_called()
        return exited.value.code, executions

    return invoke


def test_push_elsewhere_or_other_ref_is_refused(job, push, capsys):
    directory = job["repo"]["git_dir"]
    for target, ref in (
        (f"{directory}-other", BRANCH),
        (HTTPS, BRANCH),
        ("foreign", BRANCH),
        ("origin", "refs/heads/other"),
    ):
        assert push(target, ref) == (1, [])
        assert "this job may push only" in capsys.readouterr().err
    assert push("origin", origin=HTTPS) == (1, [])


@pytest.mark.parametrize("kind", KINDS)
def test_task_branch_push_to_the_git_dir_succeeds(job, push, kind, monkeypatch):
    directory = job["repo"]["git_dir"]
    for target in ("origin", directory):
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https")
        code, (dry_run, actual) = push(target, kind=kind)
        assert code == 0
        assert "--dry-run" in dry_run
        assert actual[-3:] == [
            target,
            f"HEAD:{BRANCH}",
            "--receive-pack=git-receive-pack",
        ]
        assert os.environ["GIT_ALLOW_PROTOCOL"] == "file"


@pytest.mark.parametrize("missing", ["branch", "directory"])
def test_solo_push_refuses_an_incomplete_broker_pin(job, push, missing):
    if missing == "directory":
        job["repo"].pop("git_dir")
    assert push("origin", push_refs="" if missing == "branch" else BRANCH) == (1, [])


def test_solo_push_stops_if_the_lease_is_lost_after_the_dry_run(push):
    code, (dry_run,) = push("origin", lose_after_dry_run=True)
    assert code == 1
    assert "--dry-run" in dry_run


def test_cloud_shims_are_unchanged(job, operator_gh, push, monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "cloud")
    real, operator_env = operator_gh
    client = Mock(spec=PlaneClient)
    client.publishing_token.return_value = {"token": "fixture-token"}
    with TokenBroker(client, job, push_refs=BRANCH) as broker:
        env = job_env(broker, operator_env)
        assert env["AUTOP_REAL_GH"] == str(real)
        assert any(
            "autop_runner.credentials.git_helper" in v for v in _configs(env).values()
        )
        result = subprocess.run(
            ["gh", "--version"], env=env, capture_output=True, text=True
        )
        assert (result.returncode, result.stdout) == (0, "operator gh ran\n")
    client.publishing_token.assert_called_once_with(job)
    assert "Bash(gh pr view:*)" in routing.allowed_tools("implement").split(",")
    assert "Bash(gh:*)" not in routing.disallowed_tools(
        RuntimeSettings(state_dir=real.parent), "implement"
    ).split(",")
    code, (dry_run, actual) = push("origin", origin=HTTPS)
    assert code == 0
    assert "--dry-run" in dry_run
    assert actual[-3:] == ["push", "origin", f"HEAD:{BRANCH}"]
