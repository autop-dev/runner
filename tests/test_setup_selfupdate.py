import subprocess
import sys

import pytest

from autop_runner.credstore import Credential
from autop_runner.setup import selfupdate
from autop_runner.setup.selfupdate import VENV, Installer

UV_LIST = "autop-runner v0.2.2\n- autop\nruff v0.6.9\n- ruff\n"
PIPX_LIST = "autop-runner 0.2.2\nblack 24.8.0\n"


def scripted(outputs):
    """A `run` answering each argv from `outputs` (missing → empty, rc 0)."""
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        out = outputs.get(" ".join(argv), "")
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, int):
            return subprocess.CompletedProcess(argv, out, stdout="", stderr="boom")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    run.calls = calls
    return run


def on_path(*names):
    return lambda name: f"/usr/local/bin/{name}" if name in names else None


UV_DIR = "/home/me/.local/share/uv/tools"
PIPX_DIR = "/home/me/.local/share/pipx/venvs"
UV_PREFIX = f"{UV_DIR}/autop-runner"
PIPX_PREFIX = f"{PIPX_DIR}/autop-runner"
UV_OWNS = {"uv tool list": UV_LIST, "uv tool dir": f"{UV_DIR}\n"}
PIPX_OWNS = {
    "pipx list --short": PIPX_LIST,
    "pipx environment --value PIPX_LOCAL_VENVS": f"{PIPX_DIR}\n",
}


@pytest.mark.parametrize(
    ("outputs", "prefix", "which", "kind"),
    [
        # The private venv is known by the running interpreter's prefix alone.
        ({}, str(VENV), on_path("uv", "pipx"), "venv"),
        (UV_OWNS, UV_PREFIX, on_path("uv", "pipx"), "uv"),
        # uv is asked first; a uv that does not list the package defers to pipx.
        (
            {"uv tool list": "ruff v0.6.9\n", **PIPX_OWNS},
            PIPX_PREFIX,
            on_path("uv", "pipx"),
            "pipx",
        ),
        (PIPX_OWNS, PIPX_PREFIX, on_path("pipx"), "pipx"),
        # Both list the package: the one whose venv is running owns the command.
        ({**UV_OWNS, **PIPX_OWNS}, PIPX_PREFIX, on_path("uv", "pipx"), "pipx"),
        ({**UV_OWNS, **PIPX_OWNS}, UV_PREFIX, on_path("uv", "pipx"), "uv"),
        # A developer checkout is owned by neither, whatever they list.
        ({**UV_OWNS, **PIPX_OWNS}, "/src/runner/.venv", on_path("uv", "pipx"), None),
        # A listing without a directory that can be read is no proof.
        ({"uv tool list": UV_LIST}, UV_PREFIX, on_path("uv"), None),
        ({**UV_OWNS, "uv tool dir": 2}, UV_PREFIX, on_path("uv"), None),
        # A name that merely starts with the package's is not the package.
        (
            {**UV_OWNS, "uv tool list": "autop-runner-dev v1\n"},
            UV_PREFIX,
            on_path("uv"),
            None,
        ),
        # A failing list, a list that cannot start, no installer at all.
        ({**UV_OWNS, "uv tool list": 2}, UV_PREFIX, on_path("uv"), None),
        (
            {**PIPX_OWNS, "pipx list --short": OSError("gone")},
            PIPX_PREFIX,
            on_path("pipx"),
            None,
        ),
        (
            {**UV_OWNS, "uv tool list": subprocess.TimeoutExpired("uv", 60)},
            UV_PREFIX,
            on_path("uv"),
            None,
        ),
        (UV_OWNS, UV_PREFIX, on_path(), None),
    ],
)
def test_detect_finds_uv_pipx_venv_or_nothing(outputs, prefix, which, kind):
    run = scripted(outputs)
    found = selfupdate.detect(run=run, prefix=prefix, which=which)
    assert (found.kind if found else None) == kind
    # Detection only reads: no argv installs anything or starts with sudo.
    assert all(argv[0] != "sudo" and "install" not in argv for argv in run.calls)
    if kind == "venv":
        assert run.calls == []


def test_upgrade_argv_per_installer_with_and_without_a_version():
    uv, pipx, venv = (Installer(k, k) for k in ("uv", "pipx", "venv"))
    pip = str(VENV / "bin" / "pip")
    assert selfupdate.upgrade_argv(uv, None) == [
        *("uv", "tool", "install", "--force", "--refresh", "--quiet"),
        "autop-runner",
    ]
    assert selfupdate.upgrade_argv(uv, "0.2.3")[-1] == "autop-runner==0.2.3"
    # R039: an unpinned upgrade never resolves below the running command.
    assert selfupdate.upgrade_argv(uv, None, floor="0.2.23")[-1] == (
        "autop-runner>=0.2.23"
    )
    assert selfupdate.upgrade_argv(pipx, None, floor="0.2.23")[-1] == (
        "autop-runner>=0.2.23"
    )
    assert selfupdate.upgrade_argv(uv, "0.2.3", floor="0.2.23")[-1] == (
        "autop-runner==0.2.3"
    )
    assert selfupdate.upgrade_argv(pipx, None) == [
        *("pipx", "install", "--force", "autop-runner")
    ]
    assert selfupdate.upgrade_argv(pipx, "0.2.3") == [
        *("pipx", "install", "--force", "autop-runner==0.2.3")
    ]
    assert selfupdate.upgrade_argv(venv, None) == [
        *(pip, "install", "--quiet", "--upgrade", "--no-cache-dir", "autop-runner")
    ]
    assert selfupdate.upgrade_argv(venv, "0.2.3")[-1] == "autop-runner==0.2.3"
    # The manual commands carry the same cache bypasses.
    assert "--refresh" in selfupdate.MANUAL[0]
    assert "--no-cache-dir" in selfupdate.MANUAL[2]
    assert len(selfupdate.MANUAL) == 3


def test_installed_version_reads_autop_version():
    assert (
        selfupdate.installed_version(
            scripted({"/bin/autop --version": "autop 0.2.3\n"}), "/bin/autop"
        )
        == "0.2.3"
    )
    assert selfupdate.installed_version(scripted({}), "/bin/autop") is None
    failed = scripted({"/bin/autop --version": 1})
    assert selfupdate.installed_version(failed, "/bin/autop") is None
    missing = scripted({"/bin/autop --version": FileNotFoundError("/bin/autop")})
    assert selfupdate.installed_version(missing, "/bin/autop") is None


def test_reexec_uses_the_autop_on_path_then_the_recorded_one(monkeypatch):
    seen = []

    def execv(path, argv):
        seen.append((path, argv))

    argv = ["runner", "setup", "--upgrade", "--no-self-update"]
    monkeypatch.setattr(selfupdate.shutil, "which", lambda name: "/new/bin/autop")
    with pytest.raises(SystemExit):
        selfupdate.reexec(argv, execv=execv)
    # An explicit command wins over PATH.
    with pytest.raises(SystemExit):
        selfupdate.reexec(argv, autop="/recorded/autop", execv=execv)
    # Nothing on PATH: the command this process was started as.
    monkeypatch.setattr(selfupdate.shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["/old/bin/autop", "runner", "setup"])
    with pytest.raises(SystemExit):
        selfupdate.reexec(argv, execv=execv)
    assert seen == [
        ("/new/bin/autop", ["/new/bin/autop", *argv]),
        ("/recorded/autop", ["/recorded/autop", *argv]),
        ("/old/bin/autop", ["/old/bin/autop", *argv]),
    ]


def test_reexec_keeps_credential():
    seen = []
    credential = Credential("https://api.autop.test", "runner-1", "secret")

    def execve(path, argv, env):
        seen.append((path, argv, env))

    with pytest.raises(SystemExit):
        selfupdate.reexec(
            ["runner", "setup", "--no-self-update"],
            autop="/new/autop",
            credential=credential,
            execve=execve,
        )
    assert seen[0][2]["AUTOP_RUNNER_TOKEN"] == "secret"
    assert seen[0][2]["AUTOP_URL"] == "https://api.autop.test"
