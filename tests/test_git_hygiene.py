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
        ("remote.origin.uploadpack", "/secret/upload"),
        ("remote.origin.receivepack", "/secret/receive"),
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


@pytest.mark.parametrize("comment", ["#", ";"])
@pytest.mark.parametrize("prefix", ["", 'description = "safe #; value" ', "[core] "])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_comment_backslash_cannot_hide_executable_config(
    tmp_path, monkeypatch, comment, prefix, config_name
):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / config_name).write_text(
        f"[core]\n{prefix}{comment} ignored \\\nsshCommand = /secret/ssh\n"
    )
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "status"], cwd=str(tmp_path))
    assert error.value.key == "core.sshCommand"
    assert "/secret/ssh" not in str(error.value)
    assert started == []


def test_comments_preserve_quoted_literals_and_real_continuations():
    assert gitenv._entries(
        '[remote "origin#;name"]\n'
        'url = "https://example.test/\\\n'
        'repo#;fragment" # ignored \\\n'
        "[core]\n"
        'description = "escaped \\"#; quote" ; ignored \\\n'
        '[filter "lfs"]\n'
        "process = git-lfs \\\nfilter-process ; ignored \\\n"
        "required = true\n"
    ) == [
        ("remote.origin#;name.url", "https://example.test/repo#;fragment"),
        ("core.description", 'escaped "#; quote'),
        ("filter.lfs.process", "git-lfs filter-process"),
        ("filter.lfs.required", "true"),
    ]


@pytest.mark.parametrize(
    "separator", ["\v", "\f", "\r", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_non_git_line_separators_cannot_hide_executable_config(
    tmp_path, monkeypatch, separator, newline, config_name
):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / config_name).write_bytes(
        (
            f"[core]{newline}description=x{separator}[benign]{newline}"
            f"sshCommand=/secret/ssh{newline}"
        ).encode()
    )
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "status"], cwd=str(tmp_path))
    assert error.value.key == "core.sshCommand"
    assert "/secret/ssh" not in str(error.value)
    assert started == []


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_git_newlines_preserve_continuations_and_embedded_carriage_returns(
    tmp_path, newline
):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / "config").write_bytes(
        (
            f"[core]{newline}"
            f'description = "before\rmiddle\vafter"{newline}'
            f'[filter "lfs"]{newline}'
            f"process = git-lfs \\{newline}filter-process{newline}"
        ).encode()
    )
    assert gitenv.unsafe_local_config(tmp_path) is None
    assert gitenv._optional_config(metadata / "config") == [
        ("core.description", "before\rmiddle\vafter"),
        ("filter.lfs.process", "git-lfs filter-process"),
    ]


@pytest.mark.parametrize(
    ("section", "setting", "key"),
    [
        (r'protocol "ex\t"', "allow=always", "protocol.ext.allow"),
        (r'protocol "\e\x\t"', "allow=always", "protocol.ext.allow"),
        (
            r'url "ex\t::/program "',
            "insteadOf=https://example.test/",
            "url.ext::/program .insteadOf",
        ),
        (
            r'url "ex\t::/program "',
            "pushInsteadOf=https://example.test/",
            "url.ext::/program .pushInsteadOf",
        ),
    ],
)
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_subsection_escapes_cannot_hide_external_transport_config(
    tmp_path, monkeypatch, section, setting, key, config_name
):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / config_name).write_text(f"[{section}]\n{setting}\n")
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "fetch", "origin"], cwd=str(tmp_path))
    assert error.value.key == key
    assert setting.split("=", 1)[1] not in str(error.value)
    assert started == []


def test_subsection_escapes_are_literal_and_preserve_whitespace():
    assert gitenv._entries(
        r'[remote "Name\n\t\b\"\\\#\; "]'
        "\n"
        r'url = "https://example.test/\t\n\b"'
        "\n"
        r'[filter "\l\f\s"]'
        "\n"
        "process = git-lfs filter-process\n"
    ) == [
        ('remote.Namentb"\\#; .url', "https://example.test/\t\n\b"),
        ("filter.lfs.process", "git-lfs filter-process"),
    ]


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


@pytest.mark.parametrize(
    "key,command", [("uploadpack", "fetch"), ("receivepack", "push")]
)
@pytest.mark.parametrize("worktree", [False, True])
def test_transport_commands_refused_without_starting_git(
    tmp_path, monkeypatch, key, command, worktree
):
    repo = tmp_path / "repo"
    metadata = repo / ".git"
    metadata.mkdir(parents=True)
    (metadata / "config").write_text('[remote "origin"]\nurl = /local/remote\n')
    target = metadata / ("config.worktree" if worktree else "config")
    with target.open("a") as stream:
        stream.write(f'[remote "origin"]\n{key} = /secret/program\n')
    started = _forbid_subprocess(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", command, "origin"], cwd=str(repo))
    assert str(error.value) == f"unsafe repository configuration: remote.origin.{key}"
    assert started == []


def test_global_config_ignores_agent_writable_state_and_tmpdir(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o777)
    (state / "runner.gitconfig").write_text("[include]\npath = /secret/config\n")
    monkeypatch.setenv("HOME", str(state))
    monkeypatch.setenv("TMPDIR", str(state))
    path = gitenv.write_runner_gitconfig(tmp_path / "repos")
    assert path.parent.parent == pathlib.Path("/tmp").resolve()
    assert path.stat().st_uid == os.getuid()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert "include" not in path.read_text()
    assert gitenv.runner_git_env()["GIT_CONFIG_GLOBAL"] == str(path)


@pytest.mark.parametrize("target", ["file", "directory", "symlink"])
def test_global_config_refuses_changed_permissions_or_symlinks(
    tmp_path, monkeypatch, target
):
    path = gitenv.write_runner_gitconfig()
    # Restore a usable config even if the assertion fails, for later tests.
    try:
        if target == "symlink":
            path.unlink()
            path.symlink_to(tmp_path / "agent-config")
        else:
            (path if target == "file" else path.parent).chmod(0o777)
        with pytest.raises(ValueError, match="not private"):
            gitenv.runner_git_env()
    finally:
        gitenv.write_runner_gitconfig()


def test_safe_directory_covers_mounted_clones_and_worktrees_only(tmp_path):
    # Git's ownership test switch exercises safe.directory without chown/root.
    repos = tmp_path / 'repos # "mounted"'
    repos.mkdir()
    repo = _repo(repos)
    worktree = repos / "repo--feature"
    _git(repo, "worktree", "add", "-b", "feature", str(worktree))
    outside = _repo(tmp_path)
    gitenv.write_runner_gitconfig(repos)
    env = gitenv.runner_git_env({**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"})
    for checkout in (repo, worktree):
        assert _git(checkout, "status", "--porcelain", env=env).stdout == ""
    with pytest.raises(subprocess.CalledProcessError) as error:
        _git(outside, "status", "--porcelain", env=env)
    assert "dubious ownership" in error.value.stderr
