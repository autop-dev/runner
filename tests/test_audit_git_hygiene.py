"""Codex audit Git is runner-owned, including its guarded dynamic tools."""

import os
import pathlib
import shlex
import subprocess
from unittest.mock import Mock

import pytest

from autop_runner import gitenv
from autop_runner.executor.audit_codex import AuditTools
from autop_runner.tools import audit_bash_guard
from tests.test_audit import PINNED, _commit, git
from tests.test_git_hygiene import _git
from tests.test_git_hygiene_review import _gitlink_repo


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("target", ["relative", "absolute", "symlink", "implicit"])
def test_audit_git_inspects_and_binds_the_selected_checkout(tmp_path, linked, target):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    repo = scratch if target == "implicit" else scratch / "checkout with spaces"
    seed = tmp_path / "seed" if linked else repo
    git(tmp_path, "init", "-q", str(seed))
    _commit(seed, {"selected.txt": "selected\n"}, "selected")
    if linked:
        git(seed, "worktree", "add", "--detach", str(repo))
    if target == "symlink":
        (scratch / "alias").symlink_to(repo, target_is_directory=True)
        prefix = "git -C alias"
    elif target == "implicit":
        prefix = "git"
    else:
        path = repo.name if target == "relative" else str(repo)
        prefix = f"git -C {shlex.quote(path)}"
    # A decoy scratch repository must not supply the inspection or result.
    if target != "implicit":
        git(scratch, "init", "-q")
        _commit(scratch, {"decoy.txt": "decoy\n"}, "decoy")
        git(scratch, "config", "core.sshCommand", "must-not-be-inspected")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "AUTOP_RUNNER_TOKEN": "runner-canary",
        "AUTOP_ENROLL_TOKEN": "enroll-canary",
        "GIT_DIR": str(scratch / "decoy"),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "untrusted"),
    }
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs)
        return subprocess.run(argv, **kwargs)

    tools = AuditTools(scratch, env, lambda _: None, run=run)
    for suffix in (
        "-c core.fsmonitor=false ls-files",
        f"{PINNED} log --no-textconv -1",
        f"{PINNED} show --no-textconv HEAD:selected.txt",
    ):
        ok, text = tools("git", {"command": f"{prefix} {suffix}"})
        assert ok and "selected" in text, text
    for call in calls:
        child = call["env"]
        config = {
            child[f"GIT_CONFIG_KEY_{i}"]: child[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(child["GIT_CONFIG_COUNT"]))
        }
        assert config.items() >= dict(gitenv.HARDENING).items()
        assert child["GIT_CONFIG_NOSYSTEM"] == "1"
        assert child["GIT_CONFIG_GLOBAL"] == str(gitenv.RUNNER_GITCONFIG)
        assert pathlib.Path(child["GIT_CONFIG_GLOBAL"]).stat().st_mode & 0o777 == 0o600
        assert child["GIT_ALLOW_PROTOCOL"] == "https:ssh"
        assert not gitenv.RUNNER_CREDENTIAL_KEYS & child.keys()
        assert child["GIT_WORK_TREE"] == str(repo.resolve())
        assert child["GIT_COMMON_DIR"] == str((seed / ".git").resolve())
        assert child["GIT_DIR"] == git(repo, "rev-parse", "--absolute-git-dir")
    assert tools.env == env  # Only the Git child receives runner configuration.


@pytest.mark.parametrize("scope", ["local", "worktree"])
def test_audit_git_refuses_selected_worktree_before_launch(tmp_path, scope):
    scratch, seed = tmp_path / "scratch", tmp_path / "seed"
    scratch.mkdir()
    repo = scratch / "api"
    git(tmp_path, "init", "-q", str(seed))
    _commit(seed, {"a.txt": "a\n"}, "a")
    git(seed, "config", "extensions.worktreeConfig", "true")
    git(seed, "worktree", "add", "--detach", str(repo))
    git(repo, "config", f"--{scope}", "core.sshCommand", "private-command-canary")
    run = Mock(side_effect=AssertionError("unsafe audit Git started"))
    tools = AuditTools(scratch, {}, lambda _: None, run=run)
    with pytest.raises(gitenv.UnsafeRepositoryConfig) as refused:
        tools("git", {"command": "git -C api -c core.fsmonitor=false ls-files"})
    assert str(refused.value) == "unsafe repository configuration: core.sshcommand"
    run.assert_not_called()


def test_audit_git_without_checkout_metadata_refuses_ancestor_discovery(tmp_path):
    git(tmp_path, "init", "-q")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    run = Mock(side_effect=AssertionError("uninspected ancestor Git started"))
    tools = AuditTools(scratch, {}, lambda _: None, run=run)
    with pytest.raises(gitenv.UnsafeRepositoryConfig):
        tools("git", {"command": "git -c core.fsmonitor=false ls-files"})
    run.assert_not_called()


def test_non_git_audit_reads_keep_the_analyst_environment(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", ""))
    tools = AuditTools(tmp_path, env, lambda _: None, run=run)
    assert tools("grep", {"pattern": "absent"}) == (True, "")
    assert run.call_args.kwargs["env"] == env


@pytest.mark.parametrize("command", ["show", "log"])
@pytest.mark.parametrize("driver", ["external", "textconv"])
@pytest.mark.parametrize("scope", ["local", "worktree"])
def test_audit_deleted_gitlink_refuses_inline_child_diff(
    tmp_path, command, driver, scope
):
    parent, child = _gitlink_repo(tmp_path)
    oid = _git(child, "rev-parse", "HEAD").stdout.strip()
    _git(parent, "rm", "--cached", "repo")
    (parent / ".gitignore").write_text("repo/\n")
    _git(parent, "add", ".gitignore")
    _git(parent, "commit", "-m", "delete gitlink, retain ignored checkout")
    marker = tmp_path / "executed"
    program = tmp_path / "child-diff"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    _git(child, "config", "extensions.worktreeConfig", "true")
    if driver == "external":
        key = "diff.external"
    else:
        (child / ".gitattributes").write_text("tracked diff=probe\n")
        key = "diff.probe.textconv"
    _git(child, "config", f"--{scope}", key, str(program))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    suffix = f"{command} --no-textconv --no-ext-diff -p -1"
    prefix = f"git -C repo {PINNED} {suffix}"
    # Prove the fixture exercises child execution even with every runner
    # override and both parent --no-* flags. Only the parent is inspected.
    _git(
        parent,
        *shlex.split(f"{PINNED} {suffix} --submodule=diff HEAD"),
        env=gitenv.runner_repository_env(parent, env),
    )
    assert marker.exists()
    marker.unlink()
    run = Mock(wraps=subprocess.run)
    tools = AuditTools(tmp_path, env, lambda _: None, run=run)
    # Reject every prefix, including ones Git might currently find ambiguous,
    # and the bare/separate-value forms before launching the audit command.
    options = [f"--{'submodule'[:n]}=diff" for n in range(1, 10)]
    options += ["--submodule", "--submodule diff", "--submodule=short"]
    for option in options:
        assert tools("git", {"command": f"{prefix} {option} HEAD"}) == (
            False,
            audit_bash_guard.REASON,
        ), option
        run.assert_not_called()
        assert not marker.exists(), option
    # Ordinary audit patches still show the removed gitlink and object ID,
    # without traversing or deleting the retained checkout.
    ok, text = tools("git", {"command": f"{prefix} HEAD"})
    assert ok, text
    assert "deleted file mode 160000" in text
    assert f"-Subproject commit {oid}" in text
    assert not marker.exists()
    assert child.is_dir()


@pytest.mark.parametrize("scope", ["local", "worktree"])
def test_audit_recursive_listing_refuses_child_sparse_index_fetch(tmp_path, scope):
    parent, child = _gitlink_repo(tmp_path)
    for name in ("included", "excluded"):
        (child / name).mkdir()
        (child / name / "file").write_text(f"{name}\n")
    _git(child, "add", "included", "excluded")
    _git(child, "commit", "-m", "sparse directories")
    oid = _git(child, "rev-parse", "HEAD").stdout.strip()
    tree = _git(child, "rev-parse", "HEAD:excluded").stdout.strip()
    _git(parent, "config", "-f", ".gitmodules", "submodule.repo.path", "repo")
    _git(parent, "config", "-f", ".gitmodules", "submodule.repo.url", "./repo")
    _git(parent, "config", "submodule.repo.active", "true")
    _git(parent, "add", ".gitmodules")
    _git(parent, "update-index", "--cacheinfo", f"160000,{oid},repo")
    _git(parent, "commit", "-m", "register sparse child")
    _git(child, "sparse-checkout", "init", "--cone", "--sparse-index")
    _git(child, "sparse-checkout", "set", "included")
    assert (
        f"040000 {tree} 0\texcluded/"
        in _git(child, "ls-files", "--sparse", "--stage").stdout
    )

    marker = tmp_path / "executed"
    program = tmp_path / "child-ssh"
    # No SSH or network I/O: the configured transport only creates a marker.
    program.write_text(f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 1\n")
    program.chmod(0o755)
    _git(child, "config", f"--{scope}", "core.sshCommand", str(program))
    _git(child, "config", "remote.origin.url", "ssh://offline.invalid/repo")
    _git(child, "config", "remote.origin.promisor", "true")
    (child / ".git" / "objects" / tree[:2] / tree[2:]).unlink()

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    # Positive control: parent inspection and command-scope recursion settings
    # cannot protect the child's missing-tree fetch from this CLI override.
    probe = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "ls-files", "--recurse-submodules"],
        cwd=parent,
        env=gitenv.runner_repository_env(parent, env),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert probe.returncode != 0, probe.stdout
    assert marker.exists(), probe.stderr
    marker.unlink()

    run = Mock(wraps=subprocess.run)
    tools = AuditTools(tmp_path, env, lambda _: None, run=run)
    prefix = "git -C repo -c core.fsmonitor=false ls-files"
    option = "recurse-submodules"
    for length in range(1, len(option) + 1):
        for suffix in ("", "=true"):
            command = f"{prefix} --{option[:length]}{suffix}"
            assert tools("git", {"command": command}) == (
                False,
                audit_bash_guard.REASON,
            ), command
            run.assert_not_called()
            assert not marker.exists(), command
    # Nonrecursive listing preserves gitlink evidence without reading the
    # child's sparse index or fetching its missing object.
    ok, text = tools("git", {"command": f"{prefix} --stage"})
    assert ok, text
    assert f"160000 {oid} 0\trepo" in text
    assert "tracked" in text
    assert not marker.exists()
