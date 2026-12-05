"""Behavior at runner Git and agent-shell ownership boundaries (spec 095)."""

import signal
import subprocess
import threading
import time
from unittest.mock import Mock

import pytest

from autop_runner import gitenv
from autop_runner.executor import gitops, setup
from autop_runner.isolation import Isolation
from tests.test_git_hygiene import _git, _repo


@pytest.mark.parametrize("form", ["implicit", "relative", "absolute", "repeated"])
@pytest.mark.parametrize("unsafe", [False, True])
def test_gitops_inspects_the_effective_directory(tmp_path, monkeypatch, form, unsafe):
    repo = _repo(tmp_path)
    if unsafe:
        _git(repo, "config", "core.sshCommand", "private-canary")
    monkeypatch.chdir(repo if form == "implicit" else tmp_path)
    paths = {
        "implicit": [],
        "relative": ["-C", repo.name],
        "absolute": ["-C", str(repo)],
        "repeated": ["-C", str(tmp_path), "-C", repo.name],
    }
    argv = ["git", *paths[form], "ls-files"]
    if unsafe:
        with pytest.raises(gitenv.UnsafeRepositoryConfig, match=r"core\.sshcommand"):
            gitops.sh(argv)
    else:
        done = gitops.sh(argv)
        assert done.returncode == 0 and "tracked" in done.stdout


@pytest.mark.parametrize(
    "option",
    [
        ["--git-dir=/uninspected"],
        ["--work-tree=/uninspected"],
        ["-c", "core.hooksPath=/uninspected"],
        ["-C"],
    ],
)
def test_gitops_refuses_globals_that_override_its_boundary(
    tmp_path, monkeypatch, option
):
    run = Mock(side_effect=AssertionError("uninspected Git launched"))
    monkeypatch.setattr(gitops.subprocess, "run", run)
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match="runner Git arguments"):
        gitops.sh(["/usr/bin/git", *option], cwd=str(tmp_path))
    run.assert_not_called()


def test_gitops_absolute_git_executable_still_requires_inspection(tmp_path):
    with pytest.raises(gitenv.UnsafeRepositoryConfig):
        gitops.sh(["/usr/bin/git", "ls-files"], cwd=str(tmp_path))


def test_setup_shell_git_runs_as_agent_and_releases_its_session(tmp_path, monkeypatch):
    isolation = Isolation("separate", 1234, 2345)
    broker = Mock()
    proc = Mock(pid=4567)
    proc.wait.return_value = 0
    launch = Mock(return_value=proc)
    signal_group = Mock()
    monkeypatch.setattr(setup, "popen_registered_session", launch)
    monkeypatch.setattr(setup, "for_env", lambda env: broker)
    monkeypatch.setattr(Isolation, "signal_process_group", signal_group)
    env = {"PATH": "/trusted/bin"}
    result = setup._verify_one(
        {"name": "git check", "command": "git status"},
        tmp_path,
        env,
        threading.Event(),
        time.monotonic(),
        isolation,
    )
    assert result["exit_status"] == 0
    assert launch.call_args.args == (["bash", "-lc", "git status"],)
    kwargs = launch.call_args.kwargs
    for key, value in isolation.child_kwargs().items():
        assert kwargs[key] == value
    assert kwargs["token_broker"] is broker
    assert kwargs["isolation"] is isolation
    assert kwargs["env"] == env  # Agent Git retains its own configuration.
    signal_group.assert_called_once_with(4567, signal.SIGKILL)
    broker.forget_session.assert_called_once_with(4567)


def test_setup_shell_timeout_kills_as_agent(tmp_path, monkeypatch):
    isolation = Isolation("separate", 1234, 2345)
    proc = Mock(pid=4567)
    proc.wait.side_effect = [subprocess.TimeoutExpired("bash", 5), 0]
    kill = Mock()
    monkeypatch.setattr(Isolation, "signal_process_group", Mock())
    monkeypatch.setattr(Isolation, "kill_process", kill)
    setup._kill_group(proc, isolation)
    kill.assert_called_once_with(proc)
    proc.kill.assert_not_called()
