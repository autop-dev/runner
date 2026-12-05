import os
import pathlib
import subprocess

import pytest

from autop_runner.config import MobileProfile
from autop_runner.executor import runtime
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import ListSink
from autop_runner.mobile import devices
from autop_runner.mobile.probe import Check, Report
from tests.conftest import git_metadata

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


def settings(tmp_path, capabilities=("mobile-ios", "mobile-android")):
    # Runtime-mobile tests exercise lease and environment behavior, not SDK
    # installation. Model the managed SDK as already installed so no test can
    # fall through to flutter_sdk.ensure's real network clone.
    flutter = tmp_path / "state/toolchains/flutter/3.24.3/bin/flutter"
    flutter.parent.mkdir(parents=True)
    flutter.touch()
    git_metadata(flutter.parent.parent / ".git")
    profile = MobileProfile(tmp_path / "android", tmp_path / "java", "3.24.3")
    return RuntimeSettings(
        state_dir=tmp_path / "state",
        mobile=profile,
        mobile_device_slots=2,
        mobile_capabilities=[tuple(capabilities)],
    )


def install_mobile(monkeypatch, *, cleanup=None):
    held = devices.Lease(1, pathlib.Path("slot-1.lock"), -1)
    prepared = {
        "AUTOP_DEVICE_SLOT": "1",
        "AUTOP_IOS_SIMULATOR_UDID": "U1",
        "AUTOP_ANDROID_AVD": "autop-android-1",
        "AUTOP_ANDROID_EMULATOR_PORT": "5554",
        "ANDROID_SERIAL": "emulator-5554",
    }
    released = []
    monkeypatch.setattr(runtime.devices, "lease", lambda *_: held)
    monkeypatch.setattr(runtime.devices, "prepare", lambda *_, **__: dict(prepared))
    monkeypatch.setattr(
        runtime.devices,
        "release",
        cleanup or (lambda lease, env, **__: released.append((lease, dict(env)))),
    )
    return prepared, released


def invoke(tmp_path, configured, **kwargs):
    kwargs.setdefault("env", {"PATH": "/usr/bin"})
    return runtime.run_agent(
        tmp_path,
        "prompt",
        settings=configured,
        max_turns=1,
        model="model",
        provider="codex",
        flow="implement",
        **kwargs,
    )


@pytest.mark.parametrize("subtype", ["success", "failed", "timeout", "cancelled"])
def test_release_runs_on_success_failure_timeout_cancel(monkeypatch, tmp_path, subtype):
    configured = settings(tmp_path)
    _, released = install_mobile(monkeypatch)
    wanted = RunOutcome(subtype == "success", subtype, subtype=subtype)
    monkeypatch.setattr(
        "autop_runner.executor.external.run_external_agent", lambda *a, **k: wanted
    )
    assert invoke(tmp_path, configured) is wanted
    assert len(released) == 1


def test_fallback_probe_uses_managed_toolchain_root(monkeypatch, tmp_path):
    configured = settings(tmp_path)
    configured.mobile_capabilities.clear()
    seen = []

    def probe(_profile, *, flutter_root):
        seen.append(flutter_root)
        return Report([Check("host", True, "macOS", "")])

    monkeypatch.setattr(runtime.mobile_probe, "probe", probe)
    install_mobile(monkeypatch)
    monkeypatch.setattr(
        "autop_runner.executor.external.run_external_agent",
        lambda *a, **k: RunOutcome(True, "done", subtype="success"),
    )

    assert invoke(tmp_path, configured).ok
    assert seen == [configured.state_dir / "toolchains"]


def test_cleanup_failure_keeps_outcome(monkeypatch, tmp_path, caplog):
    configured = settings(tmp_path, capabilities=("mobile-android",))
    wanted = RunOutcome(True, "done", subtype="success")
    monkeypatch.setattr(
        "autop_runner.executor.external.run_external_agent", lambda *a, **k: wanted
    )
    held = devices.Lease(1, pathlib.Path("slot-1.lock"), -1)
    monkeypatch.setattr(runtime.devices, "lease", lambda *_: held)
    monkeypatch.setattr(
        runtime.devices,
        "prepare",
        lambda *_, **__: {
            "AUTOP_DEVICE_SLOT": "1",
            "AUTOP_ANDROID_AVD": "autop-android-1",
            "ANDROID_SERIAL": "emulator-5554",
        },
    )

    real_release = devices.release

    def cleanup(lease, env, **_kwargs):
        real_release(
            lease,
            env,
            run=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no"),
        )

    monkeypatch.setattr(runtime.devices, "release", cleanup)
    assert invoke(tmp_path, configured) is wanted
    assert "mobile device cleanup failed" in caplog.text


def test_prompt_paragraph_only_when_leased(monkeypatch, tmp_path):
    seen = []
    configured = settings(tmp_path)
    prepared, _ = install_mobile(monkeypatch)

    def external(_provider, _cwd, prompt, **kwargs):
        seen.append((prompt, kwargs["env"]))
        return RunOutcome(True, "done", subtype="success")

    monkeypatch.setattr("autop_runner.executor.external.run_external_agent", external)
    invoke(tmp_path, configured)
    assert seen[0][0] == "prompt\n\n" + devices.PROMPT
    assert prepared.items() <= seen[0][1].items()

    plain = RuntimeSettings(state_dir=tmp_path / "plain")
    invoke(tmp_path, plain)
    assert seen[1][0] == "prompt"
    assert "AUTOP_DEVICE_SLOT" not in seen[1][1]


def test_failed_platform_variables_do_not_survive_inherited_env(monkeypatch, tmp_path):
    seen = []
    sink = ListSink()
    configured = settings(tmp_path, capabilities=("mobile-ios",))
    held = devices.Lease(1, pathlib.Path("slot-1.lock"), -1)
    monkeypatch.setattr(runtime.devices, "lease", lambda *_: held)
    monkeypatch.setattr(
        runtime.devices, "prepare", lambda *_, **__: {"AUTOP_DEVICE_SLOT": "1"}
    )
    monkeypatch.setattr(runtime.devices, "release", lambda *_, **__: None)

    def external(_provider, _cwd, _prompt, **kwargs):
        seen.append(kwargs["env"])
        return RunOutcome(True, "done", subtype="success")

    monkeypatch.setattr("autop_runner.executor.external.run_external_agent", external)
    outcome = invoke(
        tmp_path,
        configured,
        sink=sink,
        env={
            "PATH": "/usr/bin",
            "AUTOP_IOS_SIMULATOR_UDID": "stale-ios",
            "ANDROID_SERIAL": "emulator-9998",
        },
    )
    assert seen[0]["AUTOP_DEVICE_SLOT"] == "1"
    assert "AUTOP_IOS_SIMULATOR_UDID" not in seen[0]
    assert "ANDROID_SERIAL" not in seen[0]
    assert sink.merged()["last_action"] == (
        "mobile device preparation failed: mobile-ios"
    )
    assert outcome.ok


def test_review_flow_and_plain_runner_lease_nothing(monkeypatch, tmp_path):
    calls = []
    configured = settings(tmp_path)
    monkeypatch.setattr(runtime.devices, "lease", lambda *_: calls.append("lease"))
    monkeypatch.setattr(
        "autop_runner.executor.external.run_external_agent",
        lambda *a, **k: RunOutcome(True, "done", subtype="success"),
    )
    runtime.run_agent(
        tmp_path,
        "review",
        settings=configured,
        max_turns=1,
        model="model",
        provider="codex",
        flow="pr_review",
        review_only=True,
        env={"PATH": "/usr/bin"},
    )
    invoke(tmp_path, RuntimeSettings(state_dir=tmp_path / "plain"))
    assert calls == []


def test_device_commands_use_profile_tool_environment(monkeypatch, tmp_path):
    configured = settings(tmp_path, capabilities=("mobile-android",))
    held = devices.Lease(1, pathlib.Path("slot-1.lock"), -1)
    seen = {}
    monkeypatch.setattr(runtime.devices, "lease", lambda *_: held)

    def prepare(_lease, _capabilities, _profile, *, env):
        seen["prepare"] = env
        return {
            "AUTOP_DEVICE_SLOT": "1",
            "AUTOP_ANDROID_AVD": "autop-android-1",
            "ANDROID_SERIAL": "emulator-5554",
        }

    def release(_lease, _env, *, process_env):
        seen["release"] = process_env

    monkeypatch.setattr(runtime.devices, "prepare", prepare)
    monkeypatch.setattr(runtime.devices, "release", release)
    monkeypatch.setattr(
        "autop_runner.executor.external.run_external_agent",
        lambda *a, **k: RunOutcome(True, "done", subtype="success"),
    )

    invoke(tmp_path, configured, env={"PATH": "/job/bin", "KEEP": "yes"})

    sdk = configured.mobile.android_home
    expected_path = os.pathsep.join(
        (
            str(sdk / "platform-tools"),
            str(sdk / "emulator"),
            str(sdk / "cmdline-tools/latest/bin"),
            "/job/bin",
        )
    )
    assert seen["prepare"] == seen["release"]
    assert seen["prepare"] == {
        "PATH": expected_path,
        "KEEP": "yes",
        "ANDROID_HOME": str(sdk),
        "ANDROID_SDK_ROOT": str(sdk),
        "JAVA_HOME": str(configured.mobile.java_home),
    }


def test_emulator_home_shared_by_creation_cleanup_and_agent(monkeypatch, tmp_path):
    configured = settings(tmp_path, capabilities=("mobile-android",))
    avd_home = tmp_path / "emulator" / "avd"
    avd = avd_home / "autop-android-1.avd"
    userdata = avd / "userdata-qemu.img"
    snapshots = avd / "snapshots"
    calls = []
    agent_envs = []

    def run(argv, **kwargs):
        calls.append(tuple(argv))
        if argv[0] == "avdmanager":
            assert kwargs["env"]["ANDROID_AVD_HOME"] == str(avd_home)
            if argv[1] == "list":
                output = "autop-android-1\n" if avd.exists() else ""
                return subprocess.CompletedProcess(argv, 0, output, "")
            assert argv[1:3] == ["create", "avd"]
            avd.mkdir(parents=True)
        else:
            assert argv == ["adb", "devices"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    real_prepare, real_release = devices.prepare, devices.release
    monkeypatch.setattr(
        devices, "prepare", lambda *a, **kw: real_prepare(*a, **kw, run=run)
    )
    monkeypatch.setattr(
        devices, "release", lambda *a, **kw: real_release(*a, **kw, run=run)
    )

    def external(_provider, _cwd, _prompt, **kwargs):
        agent_envs.append(kwargs["env"])
        assert kwargs["env"]["ANDROID_AVD_HOME"] == str(avd_home)
        assert not userdata.exists()
        assert not snapshots.exists()
        userdata.write_text("job's installed app and data")
        snapshots.mkdir()
        (snapshots / "default_boot").write_text("job's snapshot")
        return RunOutcome(True, "done", subtype="success")

    monkeypatch.setattr("autop_runner.executor.external.run_external_agent", external)
    inherited = {
        "PATH": "/job/bin",
        "HOME": str(tmp_path / "home"),
        "ANDROID_USER_HOME": str(tmp_path / "user"),
        "ANDROID_EMULATOR_HOME": str(tmp_path / "emulator"),
    }
    for _ in range(2):
        assert invoke(tmp_path, configured, env=inherited).ok

    assert len(agent_envs) == 2
    assert sum(call[:3] == ("avdmanager", "create", "avd") for call in calls) == 1
    assert "ANDROID_AVD_HOME" not in inherited
