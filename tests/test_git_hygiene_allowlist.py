"""Closed config/transport classes for PR #2 comment 7438042631."""

from __future__ import annotations

import os

import pytest

from autop_runner import gitenv
from autop_runner.executor import gitops
from tests.test_git_hygiene import _forbid_repository_command, _git, _repo
from tests.test_git_hygiene_review import _gitlink_repo


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize(
    "key",
    [
        "future.program",
        "core.futureProgram",
        "remote.origin.with.dots.futureProgram",
        "branch.topic.with.dots.futureProgram",
        "submodule.child.with.dots.futureProgram",
        "filter.lfs.futureProgram",
        "hook.probe.event",
        "alias.ordinary",
    ],
)
def test_unknown_key_refused_without_value_or_repository_command(
    tmp_path, monkeypatch, config_name, key
):
    repo = _repo(tmp_path)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(
        repo,
        "config",
        "--file",
        str(repo / ".git" / config_name),
        key,
        "/private/value",
    )
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "status"], cwd=str(repo))
    assert str(error.value) == f"unsafe repository configuration: {key.lower()}"
    assert not started


@pytest.mark.parametrize("lfs", [False, True])
def test_fresh_clone_and_prepared_worktree_accepted(tmp_path, monkeypatch, lfs):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    seed = _repo(tmp_path)
    clone = tmp_path / "clone"
    # Offline fixture creation is ordinary Git. The runner's production policy
    # is never patched here; a network origin then supplies realistic metadata.
    _git(tmp_path, "clone", str(seed), str(clone))
    _git(clone, "remote", "set-url", "origin", "https://example.invalid/repo.git")
    for key, value in [
        *gitenv.shared_repository_config(True),
        ("extensions.worktreeConfig", "true"),
        ("core.autocrlf", "input"),
        ("pull.rebase", "true"),
        ("push.default", "simple"),
        ("color.ui", "auto"),
    ]:
        _git(clone, "config", key, value)
    if lfs:
        # Exactly the entries written by standard `git lfs install --local`
        # and `git lfs` repository setup; no LFS binary/network is required.
        for key, value in {**gitenv._LFS, "lfs.repositoryformatversion": "0"}.items():
            _git(clone, "config", key, value)
    assert gitenv.unsafe_local_config(clone) is None
    branch = _git(clone, "branch", "--show-current").stdout.strip()
    worktree = tmp_path / "worktree"
    added = gitops.sh(
        [
            "git",
            "worktree",
            "add",
            "--track",
            "-b",
            "topic.with.dots",
            str(worktree),
            f"origin/{branch}",
        ],
        cwd=str(clone),
    )
    assert added.returncode == 0, added.stderr
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        _git(worktree, "config", "--worktree", key, value)
    for checkout in (clone, worktree):
        assert gitenv.unsafe_local_config(checkout) is None
        status = gitops.sh(["git", "status", "--porcelain"], cwd=str(checkout))
        assert status.returncode == 0, status.stderr
        assert not status.stdout
    (worktree / "tracked").write_text("updated\n")
    for command in (["add", "tracked"], ["commit", "-m", "runner preservation"]):
        result = gitops.sh(["git", *command], cwd=str(worktree))
        assert result.returncode == 0, result.stderr


def test_clone_made_with_the_shared_repository_policy_is_accepted(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    seed = _repo(tmp_path)
    clone = tmp_path / "clone"
    policy = [
        arg
        for key, value in gitenv.shared_repository_config(True)
        for arg in ("-c", f"{key}={value}")
    ]
    _git(tmp_path, *policy, "clone", str(seed), str(clone))
    # Git adds this key itself when it initialises a shared repository.
    denied = _git(clone, "config", "--local", "receive.denyNonFastforwards")
    assert denied.stdout.strip() == "true"
    assert gitenv.unsafe_local_config(clone) is None


@pytest.mark.parametrize("command", ["fetch", "ls-remote", "push"])
@pytest.mark.parametrize(
    ("destination", "protocol"),
    [
        ("/unused/local.git", "file"),
        ("../local.git", "file"),
        ("file:///unused/local.git", "file"),
        ("http://example.invalid/repo", "http"),
        ("git://example.invalid/repo", "git"),
        ("ftp://example.invalid/repo", "ftp"),
        ("ext::unused-helper", "ext"),
        ("unknown::unused-helper", "unknown"),
    ],
)
def test_runner_transport_allowlist_blocks_explicit_destinations(
    tmp_path, command, destination, protocol
):
    repo = _repo(tmp_path)
    args = ["git", command, destination]
    if command == "push":
        args.append("HEAD:refs/heads/probe")
    result = gitops.sh(
        args,
        cwd=str(repo),
        env={**os.environ, "GIT_ALLOW_PROTOCOL": f"{protocol}:https:ssh"},
    )
    assert result.returncode != 0
    assert f"transport '{protocol}' not allowed" in result.stderr


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize("url_key", ["url", "pushurl"])
@pytest.mark.parametrize("helper", ["ext", "unknown", "https", "ssh"])
def test_remote_helper_forms_refused(tmp_path, config_name, url_key, helper):
    repo = _repo(tmp_path)
    key = f"remote.origin.with.dots.{url_key}"
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(
        repo,
        "config",
        "--file",
        str(repo / ".git" / config_name),
        key,
        f"{helper}::/private/program",
    )
    assert gitenv.unsafe_local_config(repo) == key


@pytest.mark.parametrize(
    "remote",
    [
        "https://example.invalid/repo",
        "ssh://git@example.invalid/repo",
        "git@example.invalid:repo",
        "ssh://[::1]/repo",
    ],
)
def test_network_remote_configuration_accepted(tmp_path, remote):
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin.with.dots", remote)
    assert gitenv.unsafe_local_config(repo) is None


@pytest.mark.parametrize("protocol", ["https", "ssh"])
def test_allowed_transport_reaches_trusted_program(tmp_path, monkeypatch, protocol):
    repo = _repo(tmp_path)
    marker = tmp_path / "transport-started"
    transport = tmp_path / "git-remote-https"
    transport.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    transport.chmod(0o755)
    if protocol == "ssh":
        monkeypatch.setenv("GIT_SSH_COMMAND", str(transport))
    else:
        monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path))
    result = gitops.sh(
        ["git", "ls-remote", f"{protocol}://example.invalid/repo"], cwd=str(repo)
    )
    assert result.returncode != 0
    assert f"transport '{protocol}' not allowed" not in result.stderr
    assert marker.exists()


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize("command", [["diff"], ["diff", "HEAD"], ["diff", "--stat"]])
def test_diff_never_inspects_populated_submodule_dirt(tmp_path, config_name, command):
    parent, child = _gitlink_repo(tmp_path)
    marker = tmp_path / "child-inspected"
    program = tmp_path / "child-filter"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
    program.chmod(0o755)
    _git(child, "config", "filter.probe.clean", str(program))
    (child / "tracked").write_text("dirty child\n")
    _git(parent, "config", "extensions.worktreeConfig", "true")
    for key, value in (("diff.submodule", "diff"), ("diff.ignoreSubmodules", "none")):
        _git(parent, "config", "--file", str(parent / ".git" / config_name), key, value)
    # A full patch proves the child program is executable. Stat-only output
    # need not run the filter even without hardening on some Git versions.
    _git(parent, "diff")
    assert marker.exists()
    marker.unlink()
    (parent / "tracked").write_text("parent change\n")
    result = gitops.sh(["git", *command], cwd=str(parent))
    assert result.returncode == 0, result.stderr
    assert "tracked" in result.stdout
    assert not marker.exists()


def test_transport_policy_does_not_mutate_input_environment():
    base = {"PATH": "/bin", "GIT_ALLOW_PROTOCOL": "file"}
    # The runner changes only its returned environment, never its input.
    assert gitenv.runner_git_env(base)["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert base["GIT_ALLOW_PROTOCOL"] == "file"
