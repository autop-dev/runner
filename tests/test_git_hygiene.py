from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

from autop_runner import gitenv
from autop_runner.executor import gitops


def _git(repo: pathlib.Path, *args: str, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "repo"
    _git(tmp_path, "init", str(repo))
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.test")
    (repo / "tracked").write_text("one\n")
    _git(repo, "add", "tracked")
    _git(repo, "commit", "-m", "initial")
    return repo


def _forbid_subprocess(monkeypatch):
    started = []

    def unexpected(*args, **kwargs):
        started.append((args, kwargs))
        raise AssertionError("git process started")

    monkeypatch.setattr(subprocess, "run", unexpected)
    return started


def test_runner_git_runs_no_fsmonitor_or_hooks(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "executed"
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\ntouch {marker}\n")
    program.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(program))
    hooks = repo / ".git" / "hooks"
    for name in ("pre-commit", "post-checkout"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (hooks / name).chmod(0o755)

    env = gitenv.runner_git_env(os.environ)
    (repo / "tracked").write_text("two\n")
    for args in (
        ("status", "--porcelain"),
        ("add", "tracked"),
        ("commit", "-m", "change"),
        ("checkout", "HEAD", "--", "tracked"),
        ("ls-files",),
        ("push", "--dry-run", ".", "HEAD:refs/heads/probe"),
    ):
        _git(repo, *args, env=env)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("core.fsmonitor", "/secret/program"),
        ("core.hooksPath", "/secret/hooks"),
        ("core.sshCommand", "/secret/ssh"),
        ("core.gitProxy", "/secret/proxy"),
        ("core.askPass", "/secret/ask"),
        ("core.editor", "/secret/editor"),
        ("core.pager", "/secret/pager"),
        ("sequence.editor", "/secret/editor"),
        ("diff.external", "/secret/diff"),
        ("diff.demo.textconv", "/secret/textconv"),
        ("diff.demo.command", "/secret/diff"),
        ("merge.demo.driver", "/secret/merge"),
        ("filter.demo.clean", "/secret/filter"),
        ("credential.helper", "/secret/helper"),
        ("include.path", "/secret/config"),
        ("includeIf.gitdir:/tmp/.path", "/secret/config"),
        ("gpg.program", "/secret/gpg"),
        ("gpg.ssh.program", "/secret/gpg"),
        ("uploadpack.packObjectsHook", "/secret/hook"),
        ("alias.demo", "!/secret/alias"),
    ],
)
def test_unsafe_local_config_refuses_before_git(tmp_path, key, value):
    repo = _repo(tmp_path)
    _git(repo, "config", key, value)
    found = gitenv.unsafe_local_config(repo)
    assert found is not None and found.lower() == key.lower()
    assert value not in f"unsafe repository configuration: {found}"


def test_unsafe_local_config_starts_no_git_process(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _git(repo, "config", "core.sshCommand", "/secret/ssh")
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match=r"core\.sshCommand"):
        gitops.sh(["git", "status"], cwd=str(repo))
    assert started == []


def test_external_transport_is_refused_before_marker_runs(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "external-transport-ran"
    program = tmp_path / "external-transport"
    program.write_text(f"#!/bin/sh\ntouch {marker}\n")
    program.chmod(0o755)
    _git(repo, "config", "protocol.ext.allow", "always")
    _git(repo, "remote", "add", "origin", f"ext::{program} %S repo")

    with pytest.raises(gitenv.UnsafeRepositoryConfig):
        gitops.sh(["git", "push", "origin", "HEAD"], cwd=str(repo))
    assert not marker.exists()


def test_external_transport_vcs_is_refused_before_marker_runs(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "external-transport-vcs-ran"
    program = tmp_path / "external-transport-vcs"
    program.write_text(f"#!/bin/sh\ntouch {marker}\n")
    program.chmod(0o755)
    _git(repo, "config", "protocol.allow", "always")
    _git(repo, "config", "remote.origin.vcs", "ext")
    _git(repo, "config", "remote.origin.url", str(program))

    with pytest.raises(gitenv.UnsafeRepositoryConfig):
        gitops.sh(["git", "push", "origin", "HEAD"], cwd=str(repo))
    assert not marker.exists()


def test_config_read_failure_refuses_before_git(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    real_read_text = gitenv._read_text

    def unreadable(path):
        if path == repo / ".git" / "config":
            raise OSError("unreadable")
        return real_read_text(path)

    monkeypatch.setattr(gitenv, "_read_text", unreadable)
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(repo))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


def test_malformed_config_refuses_before_git(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".git" / "config").write_text("[broken\n")
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(repo))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


def test_missing_gitdir_refuses_before_git(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: ../missing\n")
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(checkout))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


def test_standard_lfs_filter_is_allowed(tmp_path):
    repo = _repo(tmp_path)
    for key, value in {
        "filter.lfs.clean": "git-lfs clean -- %f",
        "filter.lfs.smudge": "git-lfs smudge -- %f",
        "filter.lfs.process": "git-lfs filter-process",
        "filter.lfs.required": "true",
    }.items():
        _git(repo, "config", key, value)
    assert gitenv.unsafe_local_config(repo) is None


def test_runner_git_env_has_no_runner_credential():
    env = gitenv.runner_git_env(
        {
            "PATH": "/bin",
            "AUTOP_RUNNER_TOKEN": "runner-secret",
            "AUTOP_ENROLL_TOKEN": "enroll-secret",
            "AUTOP_TOKEN_SOCKET": "/run/autop/token.sock",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "helper",
        }
    )
    assert "AUTOP_RUNNER_TOKEN" not in env
    assert "AUTOP_ENROLL_TOKEN" not in env
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert env["GIT_CONFIG_KEY_1"] == "core.fsmonitor"
    assert env["GIT_CONFIG_KEY_2"] == "core.hooksPath"
