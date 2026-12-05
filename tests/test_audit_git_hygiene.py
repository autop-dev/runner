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


@pytest.mark.parametrize("subcommand", ["log", "show", "ls-files"])
@pytest.mark.parametrize(
    "option",
    [
        "--future-audit-option=private-value",
        "--recurse-submodules",
        "--recurse-submodules=yes",
        "--recurse-sub",
        "--submodule=diff",
        "--submodule diff",
        "--sub=diff",
        "--git-dir=elsewhere",
        "--work-tree=elsewhere",
        "-C elsewhere",
        "--super-prefix=elsewhere",
        "--config-env=core.sshCommand=PRIVATE",
        "--exec=program",
        "--output=result",
        "--ext-diff",
        "--textconv",
        "--show-signature",
        "--remerge-diff",
        "--diff-merges=remerge",
        "--alternate-refs",
        "--indexed-objects",
        "--sta",
        "--stat=80",
        "--no-ext",
        "-pz",
        "-sz",
        "--max-count --textconv",
    ],
)
def test_audit_unknown_or_unlisted_options_refuse_before_git(
    tmp_path, subcommand, option
):
    # An option after an ordinary operand still cannot bypass the parser.
    defaults = "-c core.fsmonitor=false" if subcommand == "ls-files" else PINNED
    pinned = "" if subcommand == "ls-files" else " --no-textconv"
    run = Mock(side_effect=AssertionError("refused audit command started"))
    tools = AuditTools(tmp_path, {}, lambda _: None, run=run)
    command = f"git {defaults} {subcommand}{pinned} HEAD {option}"
    assert tools("git", {"command": command}) == (False, audit_bash_guard.REASON)
    assert "private-value" not in audit_bash_guard.REASON
    run.assert_not_called()


@pytest.mark.parametrize(
    "suffix",
    [
        "log --no-textconv -c core.fsmonitor=true",
        "log --no-textconv --max-count=",
        "log --no-textconv --max-count=two",
        "log --no-textconv --max-count 2",
        "log --no-textconv -n",
        "log --no-textconv -n --textconv",
        "log --no-textconv -n2p",
        "log --no-textconv -S",
        "log --no-textconv -G --ext-diff",
        "log --no-textconv --pretty",
        "log --no-textconv --pretty=alias",
        "log --no-textconv --pretty=format:%GS",
        "log --no-textconv --format=%Q",
        "log --no-textconv --format=%aS",
        "log --no-textconv --format=%cS",
        "log --no-textconv --pretty=oneline --format=%GF",
        "show --no-textconv --grep=secret",
        "show --no-textconv --all",
        "show --no-textconv --date=format:arbitrary",
        "show --no-textconv -U1p",
        "ls-files --format=%(objectname)",
        "ls-files --with-tree=HEAD",
        "ls-files --exclude-from=/etc/passwd",
        "ls-files --modified",
        "ls-files -cm",
        "ls-files -n1",
        "ls-files --abbrev=bad",
    ],
)
def test_audit_option_value_forms_and_subcommand_scope(tmp_path, suffix):
    defaults = "-c core.fsmonitor=false" if suffix.startswith("ls-files") else PINNED
    run = Mock(side_effect=AssertionError("refused audit command started"))
    tools = AuditTools(tmp_path, {}, lambda _: None, run=run)
    assert tools("git", {"command": f"git {defaults} {suffix}"}) == (
        False,
        audit_bash_guard.REASON,
    )
    run.assert_not_called()


@pytest.mark.parametrize(
    "suffix, expected",
    [
        ("log --no-textconv -1 --oneline", "second"),
        ("log --no-textconv -n 2 --format=%s", "first"),
        ("log --no-textconv -n2 --pretty=fuller", "second"),
        ("log --no-textconv --max-count=2 --skip=1 --pretty=oneline", "first"),
        ("log --no-textconv --grep=second --format=tformat:%h%x20%s", "second"),
        ("log --no-textconv -S removed -p -- a.txt", "-removed"),
        ("log --no-textconv -G added --stat -- a.txt", "a.txt"),
        ("log --no-textconv HEAD~1..HEAD --name-only -- a.txt", "a.txt"),
        ("log --no-textconv --since=2000-01-01 --author=t --format=%an", "t"),
        ("show --no-textconv --pretty=raw -m -U1 HEAD", "+added"),
        ("show --no-textconv --format=%s --name-status HEAD", "a.txt"),
        ("show --no-textconv HEAD~1:a.txt", "removed"),
        ("show --no-textconv :a.txt", "added"),
        ("ls-files -s -z --abbrev=8", "a.txt"),
        ("ls-files --cached --full-name --eol", "a.txt"),
        ("ls-files -- --future-audit-option", "--future-audit-option"),
    ],
)
def test_audit_allowlisted_reads_keep_history_and_listing(tmp_path, suffix, expected):
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", str(repo))
    _commit(repo, {"a.txt": "removed\n", "--future-audit-option": "file\n"}, "first")
    _commit(repo, {"a.txt": "added\n"}, "second")
    defaults = "-c core.fsmonitor=false" if suffix.startswith("ls-files") else PINNED
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    tools = AuditTools(tmp_path, env, lambda _: None)
    ok, text = tools("git", {"command": f"git -C repo {defaults} {suffix}"})
    assert ok and expected in text, text


@pytest.mark.parametrize("scope", ["local", "worktree"])
def test_audit_recursive_listing_cannot_fetch_from_child_sparse_index(tmp_path, scope):
    """A missing child sparse tree must never reach its configured SSH program.

    The positive probe uses an offline marker as SSH, not a network endpoint.
    Only the parent is inspected, exactly as in the reported audit bypass.
    """
    parent, child = _gitlink_repo(tmp_path)
    _commit(child, {"kept/a": "keep\n", "excluded/b": "exclude\n"}, "sparse child")
    oid = _git(child, "rev-parse", "HEAD:excluded").stdout.strip()
    _git(child, "sparse-checkout", "init", "--cone", "--sparse-index")
    _git(child, "sparse-checkout", "set", "kept")
    sparse = _git(child, "ls-files", "--sparse", "--stage").stdout
    assert f"040000 {oid}" in sparse
    (parent / ".gitmodules").write_text(
        '[submodule "repo"]\npath = repo\nurl = ssh://offline.invalid/repo\n'
    )
    _git(parent, "config", "submodule.repo.active", "true")
    marker = tmp_path / "executed"
    program = tmp_path / "offline-ssh"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    program.chmod(0o755)
    _git(child, "config", "extensions.worktreeConfig", "true")
    _git(child, "config", f"--{scope}", "core.sshCommand", str(program))
    _git(child, "config", "remote.origin.url", "ssh://offline.invalid/repo")
    _git(child, "config", "remote.origin.promisor", "true")
    _git(child, "config", "extensions.partialClone", "origin")
    # Keep the sparse index but remove its tree to force lazy fetch on expand.
    (child / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    positive = subprocess.run(
        ["git", *audit_bash_guard.NO_FSMONITOR, "ls-files", "--recurse-submodules"],
        cwd=parent,
        env=gitenv.runner_repository_env(parent, env),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert marker.exists(), positive.stderr
    marker.unlink()
    run = Mock(wraps=subprocess.run)
    tools = AuditTools(tmp_path, env, lambda _: None, run=run)
    prefix = "git -C repo -c core.fsmonitor=false ls-files"
    options = [f"--{'recurse-submodules'[:n]}" for n in range(1, 19)]
    options += ["--recurse-submodules=yes", "--recurse-submodules yes"]
    for option in options:
        assert tools("git", {"command": f"{prefix} {option}"}) == (
            False,
            audit_bash_guard.REASON,
        ), option
        run.assert_not_called()
        assert not marker.exists()
    ok, text = tools("git", {"command": f"{prefix} -s"})
    assert ok and "160000" in text and "repo" in text, text
    assert not marker.exists()
