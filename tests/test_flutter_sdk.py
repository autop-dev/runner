"""Pinned Flutter SDK installation and mobile job environment."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess

import pytest

from autop_runner import gitenv
from autop_runner.config import MobileProfile
from autop_runner.mobile import flutter_sdk
from tests.conftest import git_metadata


def _profile(tmp_path: pathlib.Path, flutter: str = "3.22.1") -> MobileProfile:
    return MobileProfile(tmp_path / "android", tmp_path / "java", flutter)


def _installed(root: pathlib.Path, version: str) -> pathlib.Path:
    sdk = root / "flutter" / version
    (sdk / "bin").mkdir(parents=True)
    (sdk / "bin/flutter").write_text("")
    git_metadata(sdk / ".git")
    return sdk


class _Run:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[:2] == ["git", "clone"]:
            target = pathlib.Path(argv[-1])
            (target / "bin").mkdir(parents=True)
            (target / "bin/flutter").write_text("")
            git_metadata(target / ".git")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def test_fvmrc_version_cloned_once_and_first_on_path(tmp_path):
    root = tmp_path / "store"
    (tmp_path / ".fvmrc").write_text(json.dumps({"flutter": "3.24.3"}))
    run = _Run()

    first = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=run
    )
    second = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=run
    )

    clone = [call for call in run.calls if call[0][:2] == ["git", "clone"]]
    assert len(clone) == 1
    assert clone[0][0][:-1] == [
        "git",
        "clone",
        "--depth",
        "1",
        "--branch",
        "3.24.3",
        "https://github.com/flutter/flutter.git",
    ]
    assert run.calls[1][0][1:] == ["--version", "--suppress-analytics"]
    assert run.calls[1][1]["timeout"] == flutter_sdk.INSTALL_TIMEOUT_SECONDS
    sdk_bin = str(root / "flutter/3.24.3/bin")
    assert first["PATH"].split(os.pathsep)[0] == sdk_bin
    assert second["PATH"].split(os.pathsep)[0] == sdk_bin


def test_present_version_not_cloned(tmp_path):
    root = tmp_path / "store"
    sdk = _installed(root, "3.24.3")
    (tmp_path / ".fvmrc").write_text('{"flutter": "3.24.3"}')
    run = _Run()
    env = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=run
    )

    assert env["PATH"].split(os.pathsep)[0] == str(sdk / "bin")
    assert run.calls == []


def test_sdk_children_receive_hardened_environment_without_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "runner-secret")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "enroll-secret")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/agent/config")
    run = _Run()
    assert flutter_sdk.ensure("3.24.3", tmp_path, run=run) is not None
    assert len(run.calls) == 2
    for _, kwargs in run.calls:
        env = kwargs["env"]
        assert "AUTOP_RUNNER_TOKEN" not in env
        assert "AUTOP_ENROLL_TOKEN" not in env
        assert env["GIT_CONFIG_GLOBAL"] != "/agent/config"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_VALUE_0"] == "false"
        assert env["GIT_CONFIG_VALUE_1"] == "/dev/null"


def test_reused_sdk_refuses_unsafe_configuration(tmp_path):
    sdk = _installed(tmp_path, "3.24.3")
    (sdk / ".git/config").write_text(
        '[remote "origin"]\nuploadpack = /secret/program\n'
    )
    run = _Run()
    with pytest.raises(
        gitenv.UnsafeRepositoryConfig, match=r"remote\.origin\.uploadpack"
    ):
        flutter_sdk.ensure("3.24.3", tmp_path, run=run)
    assert run.calls == []


def test_precedence_fvmrc_mise_tool_versions(tmp_path):
    (tmp_path / ".fvmrc").write_text('{"flutter": "3.24.3"}')
    (tmp_path / "mise.toml").write_text('[tools]\nflutter = "3.22.1"\n')
    (tmp_path / ".tool-versions").write_text("flutter 3.19.6\n")
    assert flutter_sdk.declared(tmp_path) == "3.24.3"
    (tmp_path / ".fvmrc").unlink()
    assert flutter_sdk.declared(tmp_path) == "3.22.1"
    (tmp_path / "mise.toml").unlink()
    (tmp_path / ".mise.toml").write_text('[tools]\nflutter = "3.21.0"\n')
    assert flutter_sdk.declared(tmp_path) == "3.19.6"


@pytest.mark.parametrize(
    "value", ["stable", "^3.24.0", "https://x/y", "../x", " 3.24.3 "]
)
def test_non_version_declarations_ignored(tmp_path, caplog, value):
    caplog.set_level("INFO", logger="autop.runner.flutter_sdk")
    root = tmp_path / "store"
    default = _installed(root, "3.22.1")
    (tmp_path / ".fvmrc").write_text(json.dumps({"flutter": value}))
    run = _Run()

    env = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=run
    )

    assert env["PATH"].split(os.pathsep)[0] == str(default / "bin")
    assert run.calls == []
    assert f"ignoring {value!r} from .fvmrc" in caplog.text


def test_no_declaration_uses_profile_default(tmp_path):
    root = tmp_path / "store"
    default = _installed(root, "3.22.1")
    env = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=_Run()
    )
    assert env["PATH"].split(os.pathsep)[0] == str(default / "bin")


def test_failed_clone_cleans_up_and_falls_back(tmp_path, caplog):
    root = tmp_path / "store"
    default = _installed(root, "3.22.1")
    (tmp_path / ".fvmrc").write_text('{"flutter": "3.24.3"}')

    def fail(argv, **_kwargs):
        target = pathlib.Path(argv[-1])
        (target / "partial").write_text("partial")
        raise subprocess.CalledProcessError(1, argv, stderr="clone failed")

    env = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=fail
    )

    assert env["PATH"].split(os.pathsep)[0] == str(default / "bin")
    assert sorted(path.name for path in (root / "flutter").iterdir()) == ["3.22.1"]
    assert "install 3.24.3 failed: clone failed" in caplog.text


@pytest.mark.parametrize("failure", ["mkdir", "mkdtemp"])
def test_install_allocation_failure_logs_and_falls_back(
    tmp_path, caplog, monkeypatch, failure
):
    root = tmp_path / "store"
    default = _installed(root, "3.22.1")
    (tmp_path / ".fvmrc").write_text('{"flutter": "3.24.3"}')

    if failure == "mkdir":
        original_mkdir = pathlib.Path.mkdir

        def fail_install_parent(path, *args, **kwargs):
            if path == root / "flutter":
                raise OSError("allocation failed")
            return original_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "mkdir", fail_install_parent)
    else:
        monkeypatch.setattr(
            flutter_sdk.tempfile,
            "mkdtemp",
            lambda **_kwargs: (_ for _ in ()).throw(OSError("allocation failed")),
        )

    run = _Run()
    env = flutter_sdk.job_env(
        _profile(tmp_path), tmp_path, {"PATH": "/usr/bin"}, root, run=run
    )

    assert env["PATH"].split(os.pathsep)[0] == str(default / "bin")
    assert run.calls == []
    assert "install 3.24.3 failed: allocation failed" in caplog.text


def test_android_and_java_environment(tmp_path):
    root = tmp_path / "store"
    profile = _profile(tmp_path)
    sdk = _installed(root, profile.flutter)
    env = flutter_sdk.job_env(
        profile, tmp_path, {"PATH": "/usr/bin", "KEEP": "yes"}, root, run=_Run()
    )
    assert env == {
        "PATH": os.pathsep.join(
            [
                str(sdk / "bin"),
                str(profile.android_home / "platform-tools"),
                str(profile.android_home / "emulator"),
                str(profile.android_home / "cmdline-tools/latest/bin"),
                "/usr/bin",
            ]
        ),
        "KEEP": "yes",
        "ANDROID_HOME": str(profile.android_home),
        "ANDROID_SDK_ROOT": str(profile.android_home),
        "JAVA_HOME": str(profile.java_home),
    }
