"""The test session removes only the outer Autop job's git shims."""

from __future__ import annotations

import os

from autop_runner.executor.external import guard_script
from tests.conftest import undone


def test_undone_drops_job_bin_and_git_core_wherever_they_sit():
    job = os.path.join(os.sep, "tmp", "autop-job")
    job_bin = os.path.join(job, "bin")
    git_core = os.path.join(job, "git-core")
    fake_bin = os.path.join(os.sep, "test", "fake-bin")
    system_bin = os.path.join(os.sep, "usr", "bin")
    env = {
        "AUTOP_TOKEN_SOCKET": os.path.join(job, "token.sock"),
        "PATH": os.pathsep.join(
            [job_bin, fake_bin, job, git_core, job_bin, system_bin]
        ),
        "GIT_EXEC_PATH": git_core,
        "KEEP": "yes",
    }

    clean = undone(env)

    assert clean["PATH"] == os.pathsep.join([fake_bin, system_bin])
    assert "GIT_EXEC_PATH" not in clean
    assert clean["KEEP"] == "yes"


def test_undone_drops_external_runtime_guard_from_path(tmp_path):
    guard_dir = tmp_path / "external-guard"
    guard_dir.mkdir()
    guard = guard_dir / "git"
    guard.write_text(guard_script("/usr/bin/git", "git", guard_log="/tmp/log"))
    guard.chmod(0o700)
    keep = tmp_path / "keep"
    runtime_tmp = guard_dir.parent / "tmp"
    env = {
        "AUTOP_TOKEN_SOCKET": str(tmp_path / "job" / "token.sock"),
        "PATH": os.pathsep.join([str(guard_dir), str(keep)]),
        "TMPDIR": str(runtime_tmp),
        "TMP": str(runtime_tmp),
        "TEMP": str(runtime_tmp),
    }

    clean = undone(env)

    assert clean["PATH"] == str(keep)
    assert not {"TMPDIR", "TMP", "TEMP"} & clean.keys()


def test_undone_skips_missing_temp_variables_under_runtime_root(tmp_path, monkeypatch):
    guard_dir = tmp_path / "external-guard"
    guard_dir.mkdir()
    guard = guard_dir / "git"
    guard.write_text(guard_script("/usr/bin/git", "git", guard_log="/tmp/log"))
    guard.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    env = {
        "AUTOP_TOKEN_SOCKET": str(tmp_path / "job" / "token.sock"),
        "PATH": str(guard_dir),
    }

    clean = undone(env)

    assert clean["PATH"] == ""
    assert not {"TMPDIR", "TMP", "TEMP"} & clean.keys()


def test_undone_matches_the_resolved_path_form(tmp_path):
    real_root = tmp_path / "real"
    real_root.mkdir()
    alias_root = tmp_path / "alias"
    alias_root.symlink_to(real_root, target_is_directory=True)
    keep = tmp_path / "keep"

    alias_job = alias_root / "job"
    real_job = real_root / "job"
    from_alias = undone(
        {
            "AUTOP_TOKEN_SOCKET": str(alias_job / "token.sock"),
            "PATH": os.pathsep.join([os.path.realpath(alias_job / "bin"), str(keep)]),
            "GIT_EXEC_PATH": os.path.realpath(alias_job / "git-core"),
        }
    )
    from_real = undone(
        {
            "AUTOP_TOKEN_SOCKET": str(real_job / "token.sock"),
            "PATH": os.pathsep.join([str(alias_job / "bin"), str(keep)]),
        }
    )

    assert from_alias["PATH"] == str(keep)
    assert "GIT_EXEC_PATH" not in from_alias
    assert from_real["PATH"] == str(keep)


def test_undone_keeps_a_foreign_git_exec_path():
    job = os.path.join(os.sep, "tmp", "autop-job")
    foreign = os.path.join(os.sep, "opt", "git", "libexec")
    clean = undone(
        {
            "AUTOP_TOKEN_SOCKET": os.path.join(job, "token.sock"),
            "PATH": os.path.join(os.sep, "usr", "bin"),
            "GIT_EXEC_PATH": foreign,
        }
    )

    assert clean["GIT_EXEC_PATH"] == foreign


def test_undone_is_a_no_op_without_a_socket():
    env = {
        "PATH": os.pathsep.join(["/job/bin", "/usr/bin"]),
        "GIT_EXEC_PATH": "/job/git-core",
    }

    clean = undone(env)

    assert clean == env
    assert clean is not env


def test_undone_needs_no_filesystem(tmp_path):
    job = tmp_path / "does-not-exist" / "job"
    env = {
        "AUTOP_TOKEN_SOCKET": str(job / "token.sock"),
        "PATH": os.pathsep.join([str(job / "bin"), "/usr/bin"]),
        "GIT_EXEC_PATH": str(job / "git-core"),
    }
    assert not job.exists()

    clean = undone(env)

    assert clean["PATH"] == "/usr/bin"
    assert "GIT_EXEC_PATH" not in clean
    assert not job.exists()
