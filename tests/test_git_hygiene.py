from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

from autop_runner import gitenv
from autop_runner.executor import gitops
from tests.conftest import git_metadata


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


def _forbid_repository_command(monkeypatch):
    started = []
    real_run = subprocess.run

    def unexpected(*args, **kwargs):
        if args[0][:3] == ["git", "config", "--file"]:
            assert args[0][4:] == ["--no-includes", "--null", "--list"]
            return real_run(*args, **kwargs)
        started.append((args, kwargs))
        raise AssertionError("git process started")

    monkeypatch.setattr(subprocess, "run", unexpected)
    return started


def test_runner_git_runs_no_fsmonitor_or_hooks(tmp_path, fixture_file_transport):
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
        ("gpg.ssh.defaultKeyCommand", "/secret/signing-key"),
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


def test_unsafe_local_config_starts_only_config_reader(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _git(repo, "config", "core.sshCommand", "/secret/ssh")
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match=r"core\.sshcommand"):
        gitops.sh(["git", "status"], cwd=str(repo))
    assert started == []


@pytest.mark.parametrize("comment", ["#", ";"])
@pytest.mark.parametrize("prefix", ["", 'description = "safe #; value" ', "[core] "])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_comment_backslash_cannot_hide_executable_config(
    tmp_path, monkeypatch, comment, prefix, config_name
):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    (metadata / config_name).write_text(
        f"[core]\n{prefix}{comment} ignored \\\nsshCommand = /secret/ssh\n"
    )
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "status"], cwd=str(tmp_path))
    assert error.value.key == "core.sshcommand"
    assert "/secret/ssh" not in str(error.value)
    assert started == []


def test_comments_preserve_quoted_literals_and_real_continuations(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        '[remote "origin#;name"]\n'
        'url = "https://example.test/\\\n'
        'repo#;fragment" # ignored \\\n'
        "[core]\n"
        'description = "escaped \\"#; quote" ; ignored \\\n'
        '[filter "lfs"]\n'
        "process = git-lfs \\\nfilter-process ; ignored \\\n"
        "required = true\n"
    )
    assert gitenv._optional_config(config) == [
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
    git_metadata(metadata)
    (metadata / config_name).write_bytes(
        (
            f"[core]{newline}description=x{separator}[benign]{newline}"
            f"sshCommand=/secret/ssh{newline}"
        ).encode()
    )
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "status"], cwd=str(tmp_path))
    assert error.value.key == "core.sshcommand"
    assert "/secret/ssh" not in str(error.value)
    assert started == []


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_git_newlines_preserve_continuations_and_embedded_carriage_returns(
    tmp_path, newline
):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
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
    git_metadata(metadata)
    (metadata / config_name).write_text(f"[{section}]\n{setting}\n")
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "fetch", "origin"], cwd=str(tmp_path))
    assert error.value.key == key.lower()
    assert setting.split("=", 1)[1] not in str(error.value)
    assert started == []


def test_subsection_escapes_are_literal_and_preserve_whitespace(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        r'[remote "Name\n\t\b\"\\\#\; "]'
        "\n"
        r'url = "https://example.test/\t\n\b"'
        "\n"
        r'[filter "\l\f\s"]'
        "\n"
        "process = git-lfs filter-process\n"
    )
    assert gitenv._optional_config(config) == [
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


@pytest.mark.parametrize("failure", ["exit", "missing-git", "timeout"])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_config_list_failure_refuses_before_repository_command(
    tmp_path, monkeypatch, failure, config_name
):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    config = metadata / config_name
    config.write_text("[core]\nbare = false\n")
    calls = []

    def failed(argv, **kwargs):
        calls.append(argv)
        assert argv == [
            "git",
            "config",
            "--file",
            str(config),
            "--no-includes",
            "--null",
            "--list",
        ]
        if failure == "exit":
            raise subprocess.CalledProcessError(
                3, argv, output=b"core.bare\nfalse\0", stderr=b"/private/value"
            )
        if failure == "missing-git":
            raise FileNotFoundError("git")
        raise subprocess.TimeoutExpired(argv, 10, stderr=b"/private/value")

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(tmp_path))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert "/private/value" not in str(raised.value)
    assert len(calls) == 1


def test_malformed_config_refuses_before_git(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".git" / "config").write_text("[broken\n")
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(repo))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


def test_missing_gitdir_refuses_before_git(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: ../missing\n")
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "status"], cwd=str(checkout))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


@pytest.mark.parametrize("pointer", ["gitdir", "commondir"])
@pytest.mark.parametrize(
    "name", ["metadata ", "metadata\t", " metadata", "metadata\u00a0"]
)
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r\n\r\n", ""])
def test_metadata_pointer_whitespace_cannot_hide_config(
    tmp_path, monkeypatch, pointer, name, ending
):
    repo = _repo(tmp_path)
    original = repo / ".git"
    if pointer == "gitdir":
        metadata = repo / name
        original.rename(metadata)
        original.write_text(f"gitdir: {name}{ending}", newline="")
    else:
        gitdir = repo / "worktree"
        gitdir.mkdir()
        metadata = gitdir / name
        original.rename(metadata)
        original.write_text("gitdir: worktree\n")
        (gitdir / "HEAD").write_bytes((metadata / "HEAD").read_bytes())
        (gitdir / "commondir").write_text(name + ending, newline="")
    # The formerly stripped path is a harmless decoy.
    decoy = metadata.with_name(name.strip())
    decoy.mkdir()
    (decoy / "config").write_text("[core]\n bare = false\n")
    with (metadata / "config").open("a") as config:
        config.write("[core]\n sshCommand = /private/program\n")
    # Git itself sees the command at the whitespace-preserving path.
    assert _git(repo, "config", "--local", "--get", "core.sshCommand").stdout == (
        "/private/program\n"
    )
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "fetch", "origin"], cwd=str(repo))
    assert raised.value.key == "core.sshcommand"
    assert "/private/program" not in str(raised.value)
    assert started == []


@pytest.mark.parametrize("layout", ["bare", "ancestor", "empty", "missing"])
def test_missing_dotgit_refuses_implicit_repository_layouts(
    tmp_path, monkeypatch, layout
):
    if layout == "bare":
        checkout = tmp_path / "checkout"
        _git(tmp_path, "init", "--bare", str(checkout))
        _git(checkout, "config", "core.sshCommand", "/private/program")
    elif layout == "ancestor":
        repo = _repo(tmp_path)
        _git(repo, "config", "core.sshCommand", "/private/program")
        checkout = repo / "child"
        checkout.mkdir()
    else:
        checkout = tmp_path / "checkout"
        if layout == "empty":
            checkout.mkdir()
    if layout in {"bare", "ancestor"}:
        assert _git(
            checkout, "config", "--local", "--get", "core.sshCommand"
        ).stdout == ("/private/program\n")
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as raised:
        gitops.sh(["git", "push", "origin", "HEAD"], cwd=str(checkout))
    assert raised.value.key == gitenv.INSPECTION_FAILED
    assert started == []


def test_config_reader_lists_common_and_worktree_files_with_hardened_env(
    tmp_path, monkeypatch
):
    common = tmp_path / "common"
    gitdir = common / "worktrees" / "topic"
    gitdir.mkdir(parents=True)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: ../common/worktrees/topic\n")
    (gitdir / "commondir").write_text("../..\n")
    local = common / "config"
    worktree = gitdir / "config.worktree"
    local.touch()
    worktree.touch()
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "runner-secret")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "enroll-secret")
    monkeypatch.delenv("AUTOP_TOKEN_SOCKET", raising=False)
    monkeypatch.setenv("GIT_DIR", "/agent/repo")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/agent/config")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "include.path")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/agent/config")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'include.path=/agent/config'")
    calls = []

    def run(argv, **kwargs):
        assert argv[:3] == ["git", "config", "--file"]
        assert argv[4:] == ["--no-includes", "--null", "--list"]
        path = pathlib.Path(argv[3])
        assert path.is_absolute()
        calls.append(path.resolve())
        env = kwargs["env"]
        assert "AUTOP_RUNNER_TOKEN" not in env
        assert "AUTOP_ENROLL_TOKEN" not in env
        assert "GIT_DIR" not in env
        assert "GIT_CONFIG_PARAMETERS" not in env
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] != "/agent/config"
        assert env["GIT_CONFIG_COUNT"] == str(len(gitenv.HARDENING))
        assert env["GIT_CONFIG_KEY_0"] == "core.fsmonitor"
        assert env["GIT_CONFIG_VALUE_0"] == "false"
        assert env["GIT_CONFIG_KEY_1"] == "core.hooksPath"
        assert env["GIT_CONFIG_VALUE_1"] == "/dev/null"
        assert kwargs["cwd"] == pathlib.Path(env["GIT_CONFIG_GLOBAL"]).parent
        assert kwargs["cwd"] != checkout
        assert kwargs["capture_output"] is True
        assert kwargs["check"] is True
        assert kwargs["timeout"] == 10
        assert not kwargs.get("text")
        output = (
            b"core.bare\nfalse\0"
            if path.resolve() == local
            else b"core.sshcommand\n/private/program\0"
        )
        return subprocess.CompletedProcess(argv, 0, output, b"")

    monkeypatch.setattr(subprocess, "run", run)
    assert gitenv.unsafe_local_config(checkout) == "core.sshcommand"
    assert calls == [local, worktree]


@pytest.mark.parametrize("output", [b"core.bare\nfalse", b"\nvalue\0", b"\xff\0"])
def test_invalid_config_listing_refuses(tmp_path, monkeypatch, output):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    (metadata / "config").touch()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, output),
    )
    assert gitenv.unsafe_local_config(tmp_path) == gitenv.INSPECTION_FAILED


def test_empty_and_missing_config_are_allowed(tmp_path, monkeypatch):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    assert gitenv.unsafe_local_config(tmp_path) is None
    assert calls == []
    (metadata / "config").touch()
    assert gitenv.unsafe_local_config(tmp_path) is None
    assert len(calls) == 1


@pytest.mark.parametrize("layout", ["bare", "ancestor"])
@pytest.mark.parametrize("invalid", ["empty", "HEAD", "objects", "refs"])
def test_invalid_dotgit_cannot_hide_discovered_repository(
    tmp_path, monkeypatch, layout, invalid
):
    if layout == "bare":
        checkout = tmp_path / "bare"
        _git(tmp_path, "init", "--bare", str(checkout))
        repository = checkout
    else:
        repository = _repo(tmp_path)
        checkout = repository / "child"
        checkout.mkdir()
    marker = tmp_path / "executed"
    program = tmp_path / "ssh-command"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(repository, "config", "core.sshCommand", str(program))
    _git(repository, "remote", "add", "origin", "ssh://unused.test/repo")
    metadata = checkout / ".git"
    git_metadata(metadata)
    if invalid == "empty":
        (metadata / "HEAD").unlink()
        (metadata / "objects").rmdir()
        (metadata / "refs").rmdir()
    elif invalid == "HEAD":
        (metadata / "HEAD").write_text("invalid\n")
    else:
        (metadata / invalid).rmdir()
    # Confirm that real discovery skips the decoy and sees the unsafe config.
    assert _git(checkout, "config", "--local", "--get", "core.sshCommand").stdout == (
        str(program) + "\n"
    )
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "fetch", "origin"], cwd=str(checkout))
    assert error.value.key == gitenv.INSPECTION_FAILED
    assert started == []
    assert not marker.exists()


@pytest.mark.parametrize("layout", ["clone", "worktree", "detached"])
def test_discoverable_metadata_without_config_is_allowed(tmp_path, layout):
    repo = _repo(tmp_path)
    checkout = repo
    if layout == "worktree":
        checkout = tmp_path / "worktree"
        _git(repo, "worktree", "add", "-b", "topic", str(checkout))
    elif layout == "detached":
        _git(repo, "checkout", "--detach", "HEAD")
    (repo / ".git/config").unlink()
    result = gitops.sh(["git", "status", "--porcelain"], cwd=str(checkout))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_ssh_default_key_command_refused_before_commit(
    tmp_path, monkeypatch, config_name
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = _repo(tmp_path)
    marker = tmp_path / "executed"
    program = tmp_path / "signing-key"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    config = repo / ".git" / config_name
    for key, value in (
        ("gpg.format", "ssh"),
        ("commit.gpgsign", "true"),
        ("gpg.ssh.defaultKeyCommand", str(program)),
    ):
        _git(repo, "config", "--file", str(config), key, value)
    # No signing key or signing tool is needed: the configured command runs
    # before Git discovers that it cannot sign this disposable commit.
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "commit", "--allow-empty", "-m", "probe")
    assert marker.exists()
    marker.unlink()
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", "commit", "--allow-empty", "-m", "preserve"], cwd=str(repo))
    assert error.value.key == "gpg.ssh.defaultkeycommand"
    assert str(program) not in str(error.value)
    assert started == []
    assert not marker.exists()


@pytest.mark.parametrize("specific", [False, True])
@pytest.mark.parametrize("command", [("fetch", "origin"), ("fetch", "--all")])
def test_runner_fetch_never_executes_submodule_config(
    tmp_path, specific, command, fixture_file_transport
):
    parent_root = tmp_path / "parent"
    child_root = tmp_path / "child"
    parent_root.mkdir()
    child_root.mkdir()
    parent = _repo(parent_root)
    child = _repo(child_root)
    _git(
        parent,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(child),
        "sub",
    )
    _git(parent, "commit", "-am", "submodule")
    _git(parent, "remote", "add", "origin", str(parent))
    _git(parent, "config", "fetch.recurseSubmodules", "true")
    _git(parent, "config", "submodule.recurse", "true")
    if specific:
        _git(parent, "config", "submodule.sub.fetchRecurseSubmodules", "true")
        _git(
            parent,
            "config",
            "-f",
            ".gitmodules",
            "submodule.sub.fetchRecurseSubmodules",
            "true",
        )
    submodule = parent / "sub"
    marker = tmp_path / "executed"
    program = tmp_path / "submodule-ssh"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(submodule, "remote", "set-url", "origin", "ssh://unused.test/repo")
    _git(submodule, "config", "core.sshCommand", str(program))
    assert gitenv.unsafe_local_config(parent) is None
    assert gitenv.unsafe_local_config(submodule) == "core.sshcommand"
    # The local parent fetch succeeds; an unhardened recursive child fetch
    # runs only this marker script, which exits before any network access.
    with pytest.raises(subprocess.CalledProcessError):
        _git(parent, *command)
    assert marker.exists()
    marker.unlink()
    result = gitops.sh(["git", *command], cwd=str(parent))
    assert result.returncode == 0, result.stderr
    assert not marker.exists()


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize("command", ["commit", "tag", "annotated-tag"])
def test_runner_disables_signing_even_without_key_inspection(
    tmp_path, monkeypatch, config_name, command
):
    # Ambient signingKey can suppress defaultKeyCommand. The disposable
    # repository alone must control this positive execution probe.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = _repo(tmp_path)
    marker = tmp_path / "signing-ran"
    program = tmp_path / "signing-program"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    config = repo / ".git" / config_name
    for key, value in (
        ("commit.gpgSign", "true" if command == "commit" else "false"),
        ("tag.gpgSign", "true" if command == "tag" else "false"),
        ("tag.forceSignAnnotated", "true" if command == "annotated-tag" else "false"),
        ("gpg.format", "ssh"),
        ("gpg.ssh.defaultKeyCommand", str(program)),
    ):
        _git(repo, "config", "--file", str(config), key, value)
    args = {
        "commit": ("commit", "--allow-empty", "-m", "preserve"),
        "tag": ("tag", "-m", "probe", "probe"),
        # Explicit -a requests an unsigned tag and overrides forceSignAnnotated.
        "annotated-tag": ("tag", "-m", "probe", "probe"),
    }[command]
    # The same configuration still executes for an ordinary agent Git.
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, *args)
    assert marker.exists()
    marker.unlink()
    original = config.read_bytes()
    # Deliberately bypass inspection: command-scope policy is independently
    # effective even if a future program-executing key escapes the denylist.
    _git(repo, *args, env=gitenv.runner_git_env())
    assert not marker.exists()
    assert config.read_bytes() == original
    if command == "commit":
        assert "gpgsig" not in _git(repo, "cat-file", "-p", "HEAD").stdout
    else:
        assert "SIGNATURE" not in _git(repo, "cat-file", "-p", "refs/tags/probe").stdout
        _git(repo, "tag", "lightweight", env=gitenv.runner_git_env())
        assert (
            _git(repo, "cat-file", "-t", "refs/tags/lightweight").stdout == "commit\n"
        )


@pytest.mark.parametrize("pointer", ["gitdir", "commondir", "symlink"])
def test_command_keeps_inspected_metadata_when_pointer_changes(
    tmp_path, monkeypatch, pointer, fixture_file_transport
):
    repo = _repo(tmp_path)
    checkout = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-b", "topic", str(checkout))
    _git(repo, "remote", "add", "origin", str(repo))
    other_root = tmp_path / "other"
    other_root.mkdir()
    # Keep the advertised objects available after the pointer swap. Separate
    # _repo commits only coincided when both were created in the same second.
    other = other_root / "repo"
    _git(other_root, "clone", str(repo), str(other))
    marker = tmp_path / "wrong-repository-ran"
    program = tmp_path / "ssh-command"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(other, "config", "core.sshCommand", str(program))
    _git(other, "remote", "set-url", "origin", "ssh://unused.test/repo")
    metadata = repo / ".git/worktrees/worktree"
    if pointer == "symlink":
        link = tmp_path / "metadata-link"
        link.symlink_to(metadata, target_is_directory=True)
        (checkout / ".git").write_text(f"gitdir: {link}\n")
    real_run = subprocess.run
    commands = []

    def run(argv, **kwargs):
        if argv[:2] == ["git", "fetch"]:
            commands.append(argv)
            env = kwargs["env"]
            assert env["GIT_DIR"] == str(metadata)
            assert env["GIT_COMMON_DIR"] == str(repo / ".git")
            assert env["GIT_WORK_TREE"] == str(checkout)
            if pointer == "gitdir":
                (checkout / ".git").write_text(f"gitdir: {other / '.git'}\n")
            elif pointer == "commondir":
                (metadata / "commondir").write_text(str(other / ".git") + "\n")
            else:
                link.unlink()
                link.symlink_to(other / ".git", target_is_directory=True)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    result = gitops.sh(["git", "fetch", "origin"], cwd=str(checkout))
    assert result.returncode == 0, result.stderr
    assert len(commands) == 1
    assert not marker.exists()


def test_runner_binds_work_tree_over_checkout_configuration(tmp_path):
    repo = _repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "tracked").write_text("different tree\n")
    _git(repo, "config", "core.worktree", str(elsewhere))
    assert _git(repo, "status", "--porcelain").stdout
    result = gitops.sh(["git", "status", "--porcelain"], cwd=str(repo))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert (elsewhere / "tracked").read_text() == "different tree\n"


def test_bound_runner_commands_create_and_use_linked_worktree(tmp_path):
    repo = _repo(tmp_path)
    checkout = tmp_path / "worktree"
    added = gitops.sh(
        ["git", "worktree", "add", "-b", "topic", str(checkout)], cwd=str(repo)
    )
    assert added.returncode == 0, added.stderr
    result = gitops.sh(["git", "status", "--porcelain"], cwd=str(checkout))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    removed = gitops.sh(["git", "worktree", "remove", str(checkout)], cwd=str(repo))
    assert removed.returncode == 0, removed.stderr


@pytest.mark.parametrize(
    "entry", ["gitops", "prepare", "read", "discovery", "verdict", "skills"]
)
def test_runner_entry_points_bind_the_inspected_checkout(tmp_path, monkeypatch, entry):
    from autop_runner import config, skills
    from autop_runner.executor import ci_verdict, prepare, read_repos

    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin", "https://github.com/example/repo.git")
    real_run = subprocess.run
    commands = []

    def run(argv, **kwargs):
        if argv[:3] != ["git", "config", "--file"]:
            commands.append(argv)
            env = kwargs["env"]
            assert env["GIT_DIR"] == str(repo / ".git")
            assert env["GIT_COMMON_DIR"] == str(repo / ".git")
            assert env["GIT_WORK_TREE"] == str(repo)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    if entry == "gitops":
        assert gitops.sh(["git", "status"], cwd=str(repo)).returncode == 0
    elif entry in {"prepare", "read"}:
        run_git = prepare._subprocess_run if entry == "prepare" else read_repos._run
        assert (
            run_git(["git", "status"], cwd=repo, env=None, timeout=10).returncode == 0
        )
    elif entry == "discovery":
        assert config._origin_name(repo) == "example/repo"
    elif entry == "verdict":
        assert ci_verdict.tracked(repo, "tracked")
    else:
        assert skills._git("-C", str(repo), "status", "--porcelain") == ""
    if entry in {"gitops", "prepare", "read", "skills"}:
        assert commands[0] == ["git", "ls-files", "--stage", "-z"]
        assert len(commands) == 2
    else:
        assert len(commands) == 1


@pytest.mark.parametrize("section", ["include", 'includeIf "gitdir:**"'])
def test_includes_are_listed_but_never_followed(tmp_path, section):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    included = tmp_path / "included"
    included.write_text("[malformed\n")
    (metadata / "config").write_text(f'[{section}]\npath = "{included}"\n')
    # Following the include would produce an inspection failure, hiding its key.
    assert gitenv.unsafe_local_config(tmp_path) == (
        "include.path" if section == "include" else "includeif.gitdir:**.path"
    )


def test_nul_records_preserve_values_and_duplicate_keys(tmp_path):
    metadata = tmp_path / ".git"
    git_metadata(metadata)
    config = metadata / "config"
    config.write_text(
        '[core]\ndescription = "one\\ntwo\r"\n'
        + '[filter "lfs"]\nrequired\nprocess = git-lfs filter-process\n'
        + '[alias]\nsafe = status\nsafe = "!/private/program\\nargument"\n'
    )
    entries = gitenv._optional_config(config)
    assert entries[0] == ("core.description", "one\ntwo\r")
    assert entries[1] == ("filter.lfs.required", "true")
    assert entries[-2:] == [
        ("alias.safe", "status"),
        ("alias.safe", "!/private/program\nargument"),
    ]
    assert gitenv.unsafe_local_config(tmp_path) == "alias.safe"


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
def test_transport_commands_refused_before_repository_command(
    tmp_path, monkeypatch, key, command, worktree
):
    repo = tmp_path / "repo"
    metadata = repo / ".git"
    metadata.mkdir(parents=True)
    (metadata / "config").write_text('[remote "origin"]\nurl = /local/remote\n')
    target = metadata / ("config.worktree" if worktree else "config")
    with target.open("a") as stream:
        stream.write(f'[remote "origin"]\n{key} = /secret/program\n')
    started = _forbid_repository_command(monkeypatch)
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


@pytest.mark.parametrize("target", ["file", "directory"])
def test_deleted_global_config_is_rewritten_with_the_same_trust(tmp_path, target):
    # macOS tmp_cleaner removes the file first and the empty directory days later.
    repos = tmp_path / "repos"
    repos.mkdir()
    repo = _repo(repos)
    path = gitenv.write_runner_gitconfig(repos)
    try:
        content = path.read_text()
        path.unlink()
        if target == "directory":
            path.parent.rmdir()
        assert gitenv.unsafe_local_config(repo) is None
        rewritten = pathlib.Path(gitenv.runner_git_env()["GIT_CONFIG_GLOBAL"])
        assert rewritten != path
        assert rewritten.read_text() == content
        assert str(repos.resolve()) in content
        assert rewritten.stat().st_mode & 0o777 == 0o600
        assert rewritten.parent.stat().st_mode & 0o777 == 0o700
    finally:
        gitenv.write_runner_gitconfig()


@pytest.mark.parametrize("failure", ["tampered", "unwritable"])
def test_unusable_global_config_does_not_blame_the_repository(
    tmp_path, monkeypatch, failure
):
    repo = _repo(tmp_path)
    path = gitenv.write_runner_gitconfig()
    try:
        with monkeypatch.context() as patch:
            if failure == "tampered":
                path.chmod(0o666)
            else:
                path.unlink()

                def full(*args, **kwargs):
                    raise OSError("No space left on device")

                patch.setattr(gitenv, "_write_config", full)
            with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
                gitenv.refuse_unsafe_local_config(repo)
        assert error.value.key == gitenv.RUNNER_CONFIG_FAILED
        assert "restart the runner" in str(error.value)
        assert "unsafe repository" not in str(error.value)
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
