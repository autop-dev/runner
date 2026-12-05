"""Public skills installer: local bare Git fixture, never live network."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from autop_runner import cli, skills


def git(*args):
    return subprocess.run(
        ["git", *map(str, args)], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path, monkeypatch, fixture_file_transport):
    # Isolate fixture Git from operator configuration and never contact a remote host.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    bare = tmp_path / "remote.git"
    work = tmp_path / "author"
    git("init", "--bare", "--initial-branch=main", bare)
    git("clone", bare, work)
    git("-C", work, "config", "user.name", "Fixture")
    git("-C", work, "config", "user.email", "fixture@example.invalid")
    skill = work / "skills" / "autop-add-issue"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("first")
    git("-C", work, "add", ".")
    git("-C", work, "commit", "-m", "first")
    git("-C", work, "tag", "v1")
    git("-C", work, "push", "origin", "main", "--tags")
    monkeypatch.setattr(skills, "REPOSITORY", str(bare))
    monkeypatch.setattr(skills, "SOURCE", tmp_path / "checkout")
    return work, tmp_path / "dest"


def update(work, text="second"):
    (work / "skills/autop-add-issue/SKILL.md").write_text(text)
    git("-C", work, "add", ".")
    git("-C", work, "commit", "-m", "update")
    git("-C", work, "push", "origin", "main")


def test_clone_copy_marker_and_fast_forward(repository):
    work, dest = repository
    assert skills.install([dest], out=lambda *_: None) == 0
    target = dest / "autop-add-issue"
    assert (target / "SKILL.md").read_text() == "first"
    assert (target / skills.MARKER).is_file()
    (target / "stale").write_text("old")
    update(work)
    assert skills.install([dest], out=lambda *_: None) == 0
    assert (target / "SKILL.md").read_text() == "second"
    assert not (target / "stale").exists()
    assert git("-C", skills.SOURCE, "rev-parse", "HEAD") == git(
        "-C", work, "rev-parse", "HEAD"
    )


def test_skills_git_scrubs_credentials_and_hardens_environment(monkeypatch):
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "runner-secret")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "enroll-secret")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/agent/config")
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    skills._git("clone", "--", skills.REPOSITORY, "/destination")
    env = calls[0]
    assert "AUTOP_RUNNER_TOKEN" not in env
    assert "AUTOP_ENROLL_TOKEN" not in env
    assert env["GIT_CONFIG_GLOBAL"] != "/agent/config"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_VALUE_0"] == "false"
    assert env["GIT_CONFIG_VALUE_1"] == "/dev/null"


def test_skills_refuses_unsafe_reused_clone_before_repository_command(
    tmp_path, monkeypatch
):
    source = tmp_path / "checkout"
    (source / ".git").mkdir(parents=True)
    (source / ".git/config").write_text(
        '[remote "origin"]\nuploadpack = /secret/program\n'
    )
    monkeypatch.setattr(skills, "SOURCE", source)

    def inspect_only(argv, **kwargs):
        assert argv == [
            "git",
            "config",
            "--file",
            str(source / ".git/config"),
            "--no-includes",
            "--null",
            "--list",
        ]
        return subprocess.CompletedProcess(
            argv, 0, b"remote.origin.uploadpack\n/secret/program\0", b""
        )

    monkeypatch.setattr(subprocess, "run", inspect_only)
    messages = []
    assert skills.install([tmp_path / "dest"], out=messages.append) == 1
    assert messages == [
        "skills install failed: unsafe repository configuration: remote.origin.uploadpack"
    ]


@pytest.mark.parametrize("kind", ["directory", "symlink", "broken_symlink", "file"])
def test_never_overwrite_foreign_target(repository, kind):
    _, dest = repository
    dest.mkdir()
    target = dest / "autop-add-issue"
    if kind == "directory":
        target.mkdir()
        (target / "SKILL.md").write_text("mine")
    elif kind in ("symlink", "broken_symlink"):
        target.symlink_to(dest / "other")
        if kind == "symlink":
            (dest / "other").mkdir()
            (dest / "other" / skills.MARKER).touch()
    else:
        target.write_text("mine")
    assert skills.install([dest], out=lambda *_: None) == 1
    if kind == "directory":
        assert (target / "SKILL.md").read_text() == "mine"
    elif "symlink" in kind:
        assert target.is_symlink()
    else:
        assert target.read_text() == "mine"


@pytest.mark.parametrize("managed", [True, False])
def test_legacy_migration(repository, managed):
    _, dest = repository
    legacy = dest / "add-autop-issue"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("old")
    if managed:
        (legacy / skills.MARKER).touch()
    assert skills.install([dest], out=lambda *_: None) == 0
    assert legacy.exists() is not managed


@pytest.mark.parametrize("pin", ["tag", "commit"])
def test_pin_and_return_to_main(repository, pin):
    work, dest = repository
    first = git("-C", work, "rev-parse", "HEAD")
    update(work)
    assert skills.install([dest], ref="v1" if pin == "tag" else first) == 0
    assert (dest / "autop-add-issue/SKILL.md").read_text() == "first"
    assert git("-C", skills.SOURCE, "rev-parse", "HEAD") == first
    assert skills.install([dest]) == 0
    assert (dest / "autop-add-issue/SKILL.md").read_text() == "second"


@pytest.mark.parametrize("fault", ["dirty", "diverged", "origin", "invalid_ref"])
def test_checkout_fault_preserves_installed_copy(repository, fault):
    work, dest = repository
    assert skills.install([dest]) == 0
    if fault == "dirty":
        (skills.SOURCE / "local").touch()
    elif fault == "diverged":
        git("-C", skills.SOURCE, "config", "user.name", "Fixture")
        git("-C", skills.SOURCE, "config", "user.email", "fixture@example.invalid")
        (skills.SOURCE / "local").touch()
        git("-C", skills.SOURCE, "add", ".")
        git("-C", skills.SOURCE, "commit", "-m", "local")
    elif fault == "origin":
        git("-C", skills.SOURCE, "remote", "set-url", "origin", "/nonexistent")
    update(work)
    assert (
        skills.install([dest], ref="missing" if fault == "invalid_ref" else None) == 1
    )
    assert (dest / "autop-add-issue/SKILL.md").read_text() == "first"


def test_list_is_installed_only_and_offline(repository, monkeypatch, capsys):
    _, dest = repository
    assert skills.install([dest]) == 0
    capsys.readouterr()
    other = dest / "mine"
    other.mkdir()
    (other / "SKILL.md").write_text("mine")
    monkeypatch.setattr(skills, "_git", lambda *_: pytest.fail("list must be offline"))
    assert (
        skills.main(SimpleNamespace(skills_command="list", dest=dest, target="all"))
        == 0
    )
    assert capsys.readouterr().out == "autop-add-issue\n"


def test_cli_flags_and_default_targets(repository, monkeypatch):
    _, dest = repository
    monkeypatch.setattr(
        skills, "TARGETS", {"claude": dest / "claude", "agents": dest / "agents"}
    )
    assert cli.main(["skills", "install", "--ref", "v1"]) == 0
    for name in skills.TARGETS:
        assert (dest / name / "autop-add-issue" / skills.MARKER).is_file()
    assert cli.main(["skills", "list", "--target", "claude"]) == 0
    assert cli.main(["skills", "install", "--dest", str(dest / "custom")]) == 0


def test_failure_does_not_echo_git_diagnostics(repository, monkeypatch):
    _, dest = repository
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kw: SimpleNamespace(returncode=1, stderr="sensitive URL"),
    )
    lines = []
    assert skills.install([dest], out=lines.append) == 1
    assert "sensitive" not in " ".join(lines)


@pytest.mark.parametrize(
    "fault", ["nonclone", "source_symlink", "skill_symlink", "empty", "option_ref"]
)
def test_reject_invalid_source_before_installing(repository, fault):
    work, dest = repository
    ref = None
    if fault == "nonclone":
        skills.SOURCE.mkdir()
    elif fault == "source_symlink":
        skills.SOURCE.symlink_to(work, target_is_directory=True)
    elif fault == "option_ref":
        ref = "--all"
    else:
        if fault == "empty":
            (work / "skills/autop-add-issue/SKILL.md").unlink()
        else:
            (work / "skills/autop-add-issue/link").symlink_to("/tmp")
        git("-C", work, "add", ".")
        git("-C", work, "commit", "-m", "bad source")
        git("-C", work, "push", "origin", "main")
    assert skills.install([dest], ref=ref) == 1
    assert not dest.exists()
