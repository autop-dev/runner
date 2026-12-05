"""Offline execution regressions for PR #2 reviews (spec 095 US4)."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from autop_runner import gitenv, skills
from autop_runner.executor import gitops, prepare, read_repos, review_preflight
from tests.test_git_hygiene import _forbid_repository_command, _git, _repo


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_alternate_refs_command_refused_before_fetch_marker(
    tmp_path, monkeypatch, dry_run, config_name
):
    repo = _repo(tmp_path)
    remote_root = tmp_path / "remote"
    remote_root.mkdir()
    remote = _repo(remote_root)
    (remote / "tracked").write_text("remote change\n")
    _git(remote, "commit", "-am", "remote change")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / ".git" / "objects" / "info" / "alternates").write_text(
        f"{remote / '.git' / 'objects'}\n"
    )
    marker = tmp_path / "executed"
    program = repo / "alternate-refs"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(
        repo,
        "config",
        "--file",
        str(repo / ".git" / config_name),
        "core.alternateRefsCommand",
        str(program),
    )
    command = ["fetch", *(["--dry-run"] if dry_run else []), "origin"]
    # All runner environment overrides still allow this command to execute
    # when Git negotiates alternate refs; inspection must refuse it first.
    # Permit only this disposable transport for the positive execution probe;
    # production now independently blocks local transports (R065).
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        *command,
        env={**gitenv.runner_git_env(), "GIT_ALLOW_PROTOCOL": "file"},
    )
    assert marker.exists()
    marker.unlink()
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", *command], cwd=str(repo))
    assert str(error.value) == (
        "unsafe repository configuration: core.alternaterefscommand"
    )
    assert not started
    assert not marker.exists()


@pytest.mark.parametrize("command", ["fetch", "ls-remote"])
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_remote_helper_path_refused_before_marker(
    tmp_path, monkeypatch, command, config_name
):
    repo = _repo(tmp_path)
    marker = tmp_path / "executed"
    program = repo / "CHECKOUT_PROGRAM"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    (repo / "git-remote-..").mkdir()
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "remote.origin.url", "unused")
    _git(
        repo,
        "config",
        "--file",
        str(repo / ".git" / config_name),
        "remote.origin.vcs",
        "../../CHECKOUT_PROGRAM",
    )
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, command, "origin")
    assert marker.exists()
    marker.unlink()
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", command, "origin"], cwd=str(repo))
    assert error.value.key == "remote.origin.vcs"
    assert "CHECKOUT_PROGRAM" not in str(error.value)
    assert not started
    assert not marker.exists()


@pytest.mark.parametrize(
    "key",
    [
        "lfs.extension.probe.clean",
        "lfs.extension.probe.smudge",
        "lfs.customtransfer.probe.path",
        "lfs.standalonetransferagent",
    ],
)
@pytest.mark.parametrize(
    "command", [["add", "tracked"], ["checkout", "HEAD", "--", "tracked"]]
)
@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_lfs_executable_settings_refused_before_git(
    tmp_path, monkeypatch, key, command, config_name
):
    repo = _repo(tmp_path)
    marker = tmp_path / "executed"
    program = tmp_path / "lfs-program"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
    program.chmod(0o755)
    for name, value in gitenv._LFS.items():
        _git(repo, "config", name, value)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    config = repo / ".git" / config_name
    _git(
        repo,
        "config",
        "--file",
        str(config),
        key,
        "probe" if key == "lfs.standalonetransferagent" else str(program),
    )
    (repo / ".gitattributes").write_text("tracked filter=lfs\n")
    (repo / "tracked").write_text("changed LFS content\n")
    # Refusal must precede Git itself, independently of whether git-lfs is
    # installed. Both extension and standalone transfer selection are covered.
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", *command], cwd=str(repo))
    assert error.value.key == key
    assert str(program) not in str(error.value)
    assert not started
    assert not marker.exists()


def _gitlink_repo(tmp_path):
    parent = _repo(tmp_path)
    child = _repo(parent)
    (child / ".gitattributes").write_text("tracked filter=probe\n")
    _git(child, "add", ".gitattributes")
    _git(child, "commit", "-m", "attributes")
    oid = _git(child, "rev-parse", "HEAD").stdout.strip()
    _git(parent, "update-index", "--add", "--cacheinfo", f"160000,{oid},repo")
    _git(parent, "commit", "-m", "gitlink without gitmodules")
    return parent, child


def _status(parent, entry):
    if entry == "worktree":
        return gitops.wt_status_entries(str(parent))
    if entry == "review":
        return review_preflight._porcelain(parent, None)
    if entry in {"prepare", "read"}:
        run = prepare._subprocess_run if entry == "prepare" else read_repos._run
        return run(["git", "status"], cwd=parent, env=None, timeout=10)
    return skills._git("-C", str(parent), "status", "--porcelain")


@pytest.mark.parametrize("entry", ["worktree", "review", "skills", "prepare", "read"])
@pytest.mark.parametrize("absorbed", [False, True])
def test_status_refuses_submodule_filter_before_marker(
    tmp_path, monkeypatch, entry, absorbed
):
    parent, child = _gitlink_repo(tmp_path)
    if absorbed:
        (parent / ".gitmodules").write_text(
            '[submodule "repo"]\npath = repo\nurl = unused\n'
        )
        _git(parent, "submodule", "absorbgitdirs")
        (parent / ".gitmodules").unlink()
    marker = tmp_path / "executed"
    program = tmp_path / "clean-filter"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
    program.chmod(0o755)
    _git(child, "config", "filter.probe.clean", str(program))
    # Same-size changes force content inspection, rather than a stat-only
    # dirty result that need not invoke the configured clean filter.
    (child / "tracked").write_text("two\n")
    # Recursion=false does not protect --ignore-submodules=none.
    _git(
        parent,
        "status",
        "--porcelain",
        "--ignore-submodules=none",
        env=gitenv.runner_git_env(),
    )
    assert marker.exists()
    marker.unlink()
    real_run = subprocess.run
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        assert argv[:2] != ["git", "status"]
        assert argv[0:3] != ["git", "-C", str(parent)]
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match="populated submodule"):
        _status(parent, entry)
    assert ["git", "ls-files", "--stage", "-z"] in commands
    assert not marker.exists()
    assert (child / "tracked").read_text() == "two\n"


@pytest.mark.parametrize("dirty", [False, True])
def test_populated_submodule_is_never_reported_clean(tmp_path, dirty):
    parent, child = _gitlink_repo(tmp_path)
    if dirty:
        (child / "untracked").write_text("preserve me\n")
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match="populated submodule"):
        gitops.wt_clean(str(parent))


def test_unpopulated_submodule_preserves_parent_dirty_detection(tmp_path):
    parent, child = _gitlink_repo(tmp_path)
    shutil.rmtree(child)
    child.mkdir()
    assert gitops.wt_clean(str(parent))
    (parent / "tracked").write_text("preserve parent change\n")
    assert not gitops.wt_clean(str(parent))
    porcelain, error = review_preflight._porcelain(parent, None)
    assert "tracked" in porcelain
    assert not error


@pytest.mark.parametrize("failure", ["exit", "malformed"])
def test_submodule_index_failure_is_never_clean(tmp_path, monkeypatch, failure):
    repo = _repo(tmp_path)
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[:2] == ["git", "ls-files"]:
            if failure == "exit":
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, b"invalid\0")
        assert argv[:2] != ["git", "status"]
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(gitenv.UnsafeRepositoryConfig, match="inspection failed"):
        gitops.wt_clean(str(repo))
