"""Offline marker regressions for PR #2 review 6203015973 (spec 095 US4)."""

from __future__ import annotations

import os
import re
import subprocess

import pytest

from autop_runner import gitenv
from autop_runner.executor import gitops, implement_pre_review
from tests.test_git_hygiene import _forbid_repository_command, _git, _repo
from tests.test_git_hygiene_review import _gitlink_repo


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize("event", ["pre-commit", "post-checkout"])
def test_configured_hook_refused_before_marker(
    tmp_path, monkeypatch, config_name, event
):
    repo = _repo(tmp_path)
    marker = tmp_path / "executed"
    program = tmp_path / "configured-hook"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    config = repo / ".git" / config_name
    # Dots in a friendly name must not bypass the executable-key check.
    key = "hook.probe.with.dots.command"
    _git(repo, "config", "--file", str(config), key, str(program))
    _git(repo, "config", "--file", str(config), "hook.probe.with.dots.event", event)
    command = (
        ["commit", "--allow-empty", "-m", "probe"]
        if event == "pre-commit"
        else ["checkout", "HEAD", "--", "tracked"]
    )
    _git(repo, *command, env=gitenv.runner_git_env())
    version = tuple(
        map(int, re.search(r"(\d+)\.(\d+)", _git(repo, "--version").stdout).groups())
    )
    # Older CI Git lacks configured hooks, but must still enforce refusal.
    if version >= (2, 54):
        assert marker.exists()
    marker.unlink(missing_ok=True)
    started = _forbid_repository_command(monkeypatch)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
        gitops.sh(["git", *command], cwd=str(repo))
    assert str(error.value) == f"unsafe repository configuration: {key}"
    assert not started
    assert not marker.exists()


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
def test_recent_objects_hook_refused_before_fetch_collection(
    tmp_path, monkeypatch, config_name
):
    repo = _repo(tmp_path)
    _git(repo, "repack", "-ad")
    unreachable = repo / "unreachable"
    unreachable.write_text("old unreachable object\n")
    oid = _git(repo, "hash-object", "-w", str(unreachable)).stdout.strip()
    packs = repo / ".git/objects/pack"
    subprocess.run(
        ["git", "-C", str(repo), "pack-objects", str(packs / "pack")],
        input=oid + "\n",
        text=True,
        capture_output=True,
        check=True,
    )
    _git(repo, "prune-packed")
    for pack in packs.iterdir():
        os.utime(pack, (1, 1))
    assert len(list(packs.glob("*.pack"))) == 2
    _git(repo, "remote", "add", "origin", str(repo))
    for key, value in (
        ("gc.autoPackLimit", "1"),
        ("gc.autoDetach", "false"),
        ("gc.cruftPacks", "true"),
        ("maintenance.auto", "true"),
        ("maintenance.autoDetach", "false"),
        # Git 2.54 defaults to geometric maintenance; enable collection
        # explicitly as a checkout can, also on older Git versions.
        ("maintenance.strategy", "incremental"),
        ("maintenance.gc.enabled", "true"),
        ("extensions.worktreeConfig", "true"),
    ):
        _git(repo, "config", key, value)
    marker = tmp_path / "executed"
    program = tmp_path / "recent-objects"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    _git(
        repo,
        "config",
        "--file",
        str(repo / ".git" / config_name),
        "gc.recentObjectsHook",
        str(program),
    )
    with monkeypatch.context() as patch:
        started = _forbid_repository_command(patch)
        with pytest.raises(gitenv.UnsafeRepositoryConfig) as error:
            gitops.sh(["git", "fetch", "origin"], cwd=str(repo))
        assert (
            str(error.value) == "unsafe repository configuration: gc.recentobjectshook"
        )
        assert not started
        assert not marker.exists()
    # Bypass inspection to prove command-scope maintenance suppression too.
    # Permit only the disposable file transport; retain all other overrides.
    offline = {**gitenv.runner_git_env(), "GIT_ALLOW_PROTOCOL": "file"}
    _git(repo, "fetch", "origin", env=offline)
    assert not marker.exists()
    assert len(list(packs.glob("*.pack"))) == 2
    # Re-enable automatic maintenance only for the positive execution probe.
    _git(
        repo,
        "-c",
        "maintenance.auto=true",
        "-c",
        "gc.auto=1",
        "fetch",
        "origin",
        env=offline,
    )
    assert marker.exists()


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize(
    "destination",
    [
        "absolute",
        "relative",
        "file-url",
        "pushurl",
        "rewrite",
        "push-rewrite",
        "explicit",
    ],
)
def test_runner_push_refuses_local_receive_hook(tmp_path, config_name, destination):
    repo = _repo(tmp_path)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(remote))
    marker = tmp_path / "executed"
    hook = remote / "hooks/pre-receive"
    hook.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    hook.chmod(0o755)
    _git(repo, "config", "extensions.worktreeConfig", "true")
    config = repo / ".git" / config_name

    def configure(key, value):
        _git(repo, "config", "--file", str(config), key, value)

    target = {
        "absolute": str(remote),
        "relative": "../remote.git",
        "file-url": remote.as_uri(),
    }.get(destination, "https://example.invalid/repo")
    configure("remote.origin.url", target)
    if destination == "pushurl":
        configure("remote.origin.pushurl", str(remote))
    elif destination in {"rewrite", "push-rewrite"}:
        setting = "insteadOf" if destination == "rewrite" else "pushInsteadOf"
        configure(f"url.{remote}.{setting}", target)
    # A checkout must not be able to re-enable this transport.
    configure("protocol.file.allow", "always")
    command = [
        "push",
        str(remote) if destination == "explicit" else "origin",
        "HEAD:refs/heads/probe",
    ]
    # The local receive-pack drops the parent's hook override. Reject the push
    # from its hook so the subsequent protected attempt has the same ref delta.
    with pytest.raises(subprocess.CalledProcessError):
        _git(
            repo,
            "-c",
            "protocol.file.allow=always",
            *command,
            env={**gitenv.runner_git_env(), "GIT_ALLOW_PROTOCOL": "file"},
        )
    assert marker.exists()
    marker.unlink()
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as refused:
        gitops.sh(["git", *command], cwd=str(repo))
    assert refused.value.key == (
        f"url.{remote}.{'insteadof' if destination == 'rewrite' else 'pushinsteadof'}"
        if destination in {"rewrite", "push-rewrite"}
        else "protocol.file.allow"
    )
    # Independently prove the transport boundary, even without inspection.
    with pytest.raises(subprocess.CalledProcessError) as blocked:
        _git(repo, *command, env=gitenv.runner_git_env())
    assert "transport 'file' not allowed" in blocked.value.stderr
    assert not marker.exists()
    assert not (remote / "refs/heads/probe").exists()


@pytest.mark.parametrize("config_name", ["config", "config.worktree"])
@pytest.mark.parametrize("driver", ["external", "textconv"])
def test_review_deleted_gitlink_never_launches_child_diff(
    tmp_path, config_name, driver
):
    parent, child = _gitlink_repo(tmp_path)
    base = _git(parent, "rev-parse", "HEAD").stdout.strip()
    _git(parent, "rm", "--cached", "repo")
    (parent / ".gitignore").write_text("repo/\n")
    _git(parent, "add", ".gitignore")
    _git(parent, "commit", "-m", "delete gitlink, retain ignored checkout")
    head = _git(parent, "rev-parse", "HEAD").stdout.strip()
    marker = tmp_path / "executed"
    program = tmp_path / "child-diff"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    if driver == "external":
        _git(child, "config", "diff.external", str(program))
    else:
        (child / ".gitattributes").write_text("tracked diff=probe\n")
        _git(child, "config", "diff.probe.textconv", str(program))
    _git(parent, "config", "extensions.worktreeConfig", "true")
    _git(
        parent,
        "config",
        "--file",
        str(parent / ".git" / config_name),
        "diff.submodule",
        "diff",
    )
    # Use implementation review's own cleanliness check, which excludes the
    # ignored directory; the deleted gitlink is absent from the status guard.
    assert implement_pre_review.clean_head(str(parent), None) == head
    command = ["diff", "--no-ext-diff", "--no-textconv", base, head]
    # Re-enable the vulnerable diff format only for the positive probe. The
    # parent's two --no-* flags do not protect the child's configured driver.
    _git(parent, "-c", "diff.submodule=diff", *command, env=gitenv.runner_git_env())
    assert marker.exists()
    marker.unlink()
    diff = implement_pre_review._git(str(parent), None, *command)
    assert "deleted file mode 160000" in diff
    assert (
        f"-Subproject commit {_git(child, 'rev-parse', 'HEAD').stdout.strip()}" in diff
    )
    assert not marker.exists()
    assert child.is_dir()
