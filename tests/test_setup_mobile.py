import json
import pathlib
import subprocess
from types import SimpleNamespace

import pytest

from autop_runner.config import MobileProfile, RunnerConfig
from autop_runner.mobile.probe import REMEDIES, Check, Report, probe
from autop_runner.setup import mobile, wizard
from autop_runner.setup.layout import layout, runner_json

CHECKS = (
    "host",
    "flutter",
    "java",
    "android-sdk",
    "android-licences",
    "android-emulator-image",
    "xcode",
    "xcode-first-launch",
    "ios-runtime",
    "cocoapods",
)


class Ask:
    def __init__(self, consent=True):
        self.lines = []
        self.consent = consent
        self.confirmed = 0

    def say(self, line="", **_kwargs):
        self.lines.append(line)

    def confirm(self, _question, *, default):
        self.confirmed += 1
        return self.consent


class Machine:
    def __init__(self, *, brew=True):
        self.calls = []
        self.brew = brew
        self.sdkmanager_error = None

    def which(self, name):
        return "/opt/homebrew/bin/brew" if name == "brew" and self.brew else None

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        stdout = "/opt/homebrew\n" if argv[-1:] == ["--prefix"] else ""
        if (
            self.sdkmanager_error
            and argv[0].endswith("/sdkmanager")
            and argv[-1] != "--licenses"
        ):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=self.sdkmanager_error
            )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")


def report(*, ok=(), paths=None):
    ready = set(ok) | {"host"}
    return Report(
        [
            Check(name, name in ready, f"found {name}", REMEDIES[name])
            for name in CHECKS
        ],
        _tool_paths=paths or {},
    )


def answers(tmp_path, **overrides):
    values = {
        "mode": "direct-host",
        "flutter": "3.24.3",
        "root": tmp_path / ".autop",
        "assume_yes": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def provision(monkeypatch, tmp_path):
    machine = Machine()
    monkeypatch.setattr(mobile.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mobile.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mobile.mobile_probe, "probe", lambda *_a, **_k: report())
    installed = []

    def ensure(version, root, *, run):
        installed.append((version, root, run))
        return root / "flutter" / version

    monkeypatch.setattr(mobile.flutter_sdk, "ensure", ensure)
    return machine, installed, tmp_path


def test_plan_printed_then_run_after_consent(provision):
    machine, installed, tmp_path = provision
    ask = Ask()
    profile = mobile.run_mobile(
        answers(tmp_path), ask, run=machine.run, which=machine.which
    )
    text = "\n".join(ask.lines)
    assert "brew install cocoapods" in text
    assert "brew install --cask temurin@17 android-commandlinetools" in text
    assert "platform-tools emulator" in text
    assert "platforms;android-35" in text
    assert "build-tools;35.0.0" in text
    assert "system-images;android-35;google_apis;arm64-v8a" in text
    assert "git clone --depth 1 --branch 3.24.3" in text
    assert ask.confirmed == 1
    assert installed[0][:2] == ("3.24.3", tmp_path / ".autop/toolchains")
    assert profile.android_home == pathlib.Path(
        "/opt/homebrew/share/android-commandlinetools"
    )


def test_yes_consents(provision):
    machine, _installed, tmp_path = provision
    ask = Ask(consent=False)
    mobile.run_mobile(
        answers(tmp_path, assume_yes=True), ask, run=machine.run, which=machine.which
    )
    assert ask.confirmed == 0
    assert any(
        call[0][:3] == ["/opt/homebrew/bin/brew", "install", "cocoapods"]
        for call in machine.calls
    )


def test_refused_consent_runs_and_writes_nothing(provision):
    machine, installed, tmp_path = provision
    ask = Ask(consent=False)
    with pytest.raises(mobile.MobileRefused):
        mobile.run_mobile(answers(tmp_path), ask, run=machine.run, which=machine.which)
    assert [call[0] for call in machine.calls] == [
        ["/opt/homebrew/bin/brew", "--prefix"]
    ]
    assert installed == []
    assert not (tmp_path / ".autop").exists()


def test_no_homebrew_prints_and_exits_prereq(monkeypatch, tmp_path):
    machine = Machine(brew=False)
    ask = Ask()
    monkeypatch.setattr(mobile.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mobile.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mobile.mobile_probe, "probe", lambda *_a, **_k: report())
    with pytest.raises(mobile.MobilePrerequisite, match="Homebrew"):
        mobile.run_mobile(answers(tmp_path), ask, run=machine.run, which=machine.which)
    assert "brew install cocoapods" in "\n".join(ask.lines)
    assert machine.calls == []


@pytest.mark.parametrize(
    ("assume_yes", "tty", "expected"),
    [(False, True, True), (False, False, False), (True, True, False)],
)
def test_licences_attached_to_tty_and_skipped_otherwise(
    provision, monkeypatch, assume_yes, tty, expected
):
    machine, _installed, tmp_path = provision
    monkeypatch.setattr(mobile.sys, "stdin", SimpleNamespace(isatty=lambda: tty))
    mobile.run_mobile(
        answers(tmp_path, assume_yes=assume_yes),
        Ask(),
        run=machine.run,
        which=machine.which,
    )
    licence = [call for call in machine.calls if call[0][-1:] == ["--licenses"]]
    assert bool(licence) is expected
    if licence:
        assert licence[0][1]["check"] is False
        assert licence[0][1]["env"]["JAVA_HOME"] == str(mobile.JAVA_HOME)
        licence_index = machine.calls.index(licence[0])
        packages_index = next(
            index
            for index, call in enumerate(machine.calls)
            if call[0][0].endswith("/sdkmanager") and call[0][-1] != "--licenses"
        )
        assert licence_index < packages_index


def test_sdkmanager_uses_selected_java_home_after_jdk_upgrade(provision, monkeypatch):
    machine, _installed, tmp_path = provision
    monkeypatch.setenv("JAVA_HOME", "/Library/Java/JavaVirtualMachines/old.jdk/Home")
    monkeypatch.setattr(mobile.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    mobile.run_mobile(answers(tmp_path), Ask(), run=machine.run, which=machine.which)

    sdkmanager_calls = [
        call for call in machine.calls if call[0][0].endswith("/sdkmanager")
    ]
    assert len(sdkmanager_calls) == 2
    assert all(
        call[1]["env"]["JAVA_HOME"] == str(mobile.JAVA_HOME)
        for call in sdkmanager_calls
    )


def test_yes_with_unaccepted_licences_fails_without_prompting(provision):
    machine, _installed, tmp_path = provision
    machine.sdkmanager_error = "licences not accepted"
    ask = Ask()

    with pytest.raises(mobile.MobileSetupError, match="licences not accepted"):
        mobile.run_mobile(
            answers(tmp_path, assume_yes=True),
            ask,
            run=machine.run,
            which=machine.which,
        )

    assert not any(call[0][-1:] == ["--licenses"] for call in machine.calls)
    package = next(
        call
        for call in machine.calls
        if call[0][0].endswith("/sdkmanager") and call[0][-1] != "--licenses"
    )
    assert package[1]["stdin"] is subprocess.DEVNULL
    assert "Android licences (Autop never answers this)" in "\n".join(ask.lines)


def test_terminal_licence_and_managed_flutter_make_android_ready(monkeypatch, tmp_path):
    real_probe = mobile.mobile_probe.probe
    prefix = tmp_path / "homebrew"
    android_home = prefix / "share/android-commandlinetools"

    class ProvisioningMachine(Machine):
        def which(self, name):
            return {"brew": str(prefix / "bin/brew")}.get(name)

        def run(self, argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            if argv[-1:] == ["--prefix"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"{prefix}\n", stderr=""
                )
            if argv[-1:] == ["--licenses"]:
                licence = android_home / "licenses/android-sdk-license"
                licence.parent.mkdir(parents=True, exist_ok=True)
                licence.write_text("a" * 40)
            elif argv[0] == str(android_home / "cmdline-tools/latest/bin/sdkmanager"):
                licence = android_home / "licenses/android-sdk-license"
                if not licence.is_file():
                    return subprocess.CompletedProcess(
                        argv, 1, stdout="", stderr="licences not accepted"
                    )
                for executable in (
                    android_home / "platform-tools/adb",
                    android_home / "emulator/emulator",
                    android_home / "cmdline-tools/latest/bin/sdkmanager",
                ):
                    executable.parent.mkdir(parents=True, exist_ok=True)
                    executable.touch()
                (android_home / "platforms/android-35").mkdir(parents=True)
                (android_home / "build-tools/35.0.0").mkdir(parents=True)
                (android_home / "system-images/android-35/google_apis/arm64-v8a").mkdir(
                    parents=True
                )
            elif argv[-2:] == ["--version", "--machine"]:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout='{"frameworkVersion": "3.24.3"}',
                    stderr="",
                )
            elif argv[-1:] == ["-version"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="", stderr='openjdk version "17.0.1"'
                )
            elif argv[0] in {"xcode-select", "xcodebuild", "xcrun"}:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="missing")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    machine = ProvisioningMachine()
    monkeypatch.setattr(mobile.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mobile.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mobile.mobile_probe, "probe", lambda *_a, **_k: report())
    monkeypatch.setattr(mobile.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def ensure(version, root, *, run):
        sdk = root / "flutter" / version
        executable = sdk / "bin/flutter"
        executable.parent.mkdir(parents=True)
        executable.touch()
        return sdk

    monkeypatch.setattr(mobile.flutter_sdk, "ensure", ensure)

    profile = mobile.run_mobile(
        answers(tmp_path), Ask(), run=machine.run, which=machine.which
    )
    final = real_probe(
        profile,
        flutter_root=tmp_path / ".autop/toolchains",
        run=machine.run,
        which=machine.which,
        system="darwin",
        machine="arm64",
        env={},
    )

    flutter = next(check for check in final.checks if check.name == "flutter")
    assert flutter.ok
    assert str(tmp_path / ".autop/toolchains/flutter/3.24.3/bin/flutter") in (
        flutter.found
    )
    assert "mobile-android" in final.capabilities()


def test_detected_sdkmanager_is_used_when_absent_from_path(provision, monkeypatch):
    machine, _installed, tmp_path = provision
    android_home = tmp_path / "existing/android-sdk"
    java_home = tmp_path / "existing/jdk-17"
    executable = android_home / "cmdline-tools/latest/bin/sdkmanager"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setattr(
        mobile.mobile_probe,
        "probe",
        lambda *_a, **_k: report(
            ok={"android-sdk", "java"},
            paths={"android_home": android_home, "java_home": java_home},
        ),
    )

    profile = mobile.run_mobile(
        answers(tmp_path), Ask(), run=machine.run, which=machine.which
    )

    assert profile.android_home == android_home
    assert profile.java_home == java_home
    assert machine.which("sdkmanager") is None
    sdkmanager = next(
        call[0] for call in machine.calls if call[0][0] == str(executable)
    )
    assert f"--sdk_root={android_home}" in sdkmanager


def test_incomplete_sdk_with_accepted_licences_is_repaired_in_place(
    provision, monkeypatch
):
    machine, _installed, tmp_path = provision
    android_home = tmp_path / "existing/android-sdk"
    brew_prefix = tmp_path / "homebrew"
    brew = brew_prefix / "bin/brew"
    installed_sdkmanager = (
        brew_prefix
        / "share/android-commandlinetools/cmdline-tools/latest/bin/sdkmanager"
    )
    licence = android_home / "licenses/android-sdk-license"
    licence.parent.mkdir(parents=True)
    licence.write_text("a" * 40)

    def which(name):
        return {
            "brew": str(brew),
            "flutter": str(tmp_path / "flutter/bin/flutter"),
        }.get(name)

    def run(argv, **kwargs):
        machine.calls.append((list(argv), kwargs))
        if argv[-1:] == ["--prefix"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{brew_prefix}\n", stderr=""
            )
        if argv[:3] == [str(brew), "install", "--cask"]:
            installed_sdkmanager.parent.mkdir(parents=True)
            installed_sdkmanager.touch()
        if argv[0].endswith("/sdkmanager") and not pathlib.Path(argv[0]).is_file():
            raise FileNotFoundError(argv[0])
        if argv[0] == str(installed_sdkmanager):
            sdk_root = pathlib.Path(argv[1].removeprefix("--sdk_root="))
            for package in argv[2:]:
                relative = {
                    "cmdline-tools;latest": "cmdline-tools/latest/bin/sdkmanager",
                    "platform-tools": "platform-tools/adb",
                    "emulator": "emulator/emulator",
                }.get(package)
                if relative:
                    executable = sdk_root / relative
                    executable.parent.mkdir(parents=True, exist_ok=True)
                    executable.touch()
                else:
                    (sdk_root / package.replace(";", "/")).mkdir(parents=True)
        if argv[-2:] == ["--version", "--machine"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"frameworkVersion": "3.24.3"}', stderr=""
            )
        if argv[-1:] == ["-version"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="", stderr='openjdk version "17.0.1"'
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(
        mobile.mobile_probe,
        "probe",
        lambda *_a, **_k: report(
            ok={"android-licences"}, paths={"android_home": android_home}
        ),
    )

    profile = mobile.run_mobile(answers(tmp_path), Ask(), run=run, which=which)

    assert profile.android_home == android_home
    assert not any(call[0][-1:] == ["--licenses"] for call in machine.calls)
    package = next(
        call[0]
        for call in machine.calls
        if call[0][0].endswith("/sdkmanager") and call[0][-1] != "--licenses"
    )
    assert package[0] == str(installed_sdkmanager)
    assert f"--sdk_root={android_home}" in package
    assert "cmdline-tools;latest" in package
    final = probe(
        profile, run=run, which=which, system="darwin", machine="arm64", env={}
    )
    assert "mobile-android" in final.capabilities()


def test_missing_xcode_prints_steps_no_sudo(provision):
    machine, _installed, tmp_path = provision
    ask = Ask()
    mobile.run_mobile(answers(tmp_path), ask, run=machine.run, which=machine.which)
    assert "Person-only iOS setup" in "\n".join(ask.lines)
    argv = [call[0] for call in machine.calls]
    assert not any(command[0] == "sudo" for command in argv)
    assert not any("xcode" in word.lower() for command in argv for word in command)


@pytest.mark.parametrize(
    ("mode", "system"), [("container", "Darwin"), ("direct-host", "Linux")]
)
def test_container_or_linux_refused_before_write(tmp_path, mode, system):
    given = answers(tmp_path, mode=mode)
    with pytest.raises(mobile.MobilePrerequisite, match=r"direct-host.*macOS"):
        mobile.validate_host(given, system=system)
    assert not given.root.exists()


def test_wizard_completion_writes_mobile_warns_and_prints_readiness(
    monkeypatch, tmp_path
):
    profile = MobileProfile(tmp_path / "android", tmp_path / "java", "3.24.3")
    given = wizard.Answers(
        url="https://api.autop.test",
        mode="direct-host",
        root=tmp_path / ".autop",
        home=tmp_path / "home",
        repos_dir=tmp_path / "repos",
        agent_env=tmp_path / "agent.env",
        assume_yes=True,
        profile="mobile",
        flutter="3.24.3",
    )
    spot = layout(given.mode, root=given.root, home=given.home)
    ask = Ask()
    ask.interactive = False
    events = []

    monkeypatch.setattr(wizard.setup_mobile, "validate_host", lambda _answers: None)
    monkeypatch.setattr(
        wizard.preflight,
        "checks",
        lambda _mode, *, run: [
            wizard.preflight.Check("platform", True, "", found="macOS")
        ],
    )
    monkeypatch.setattr(
        wizard,
        "_start_stopped_colima",
        lambda result, *_args, **_kwargs: result,
    )
    monkeypatch.setattr(
        wizard.preflight, "met_message", lambda _result: "Checked: macOS"
    )
    monkeypatch.setattr(wizard, "_build_context", lambda _answers: None)

    def install(_answers, _ask, *, run):
        events.append("installed")
        return profile

    monkeypatch.setattr(wizard.setup_mobile, "run_mobile", install)
    monkeypatch.setattr(wizard, "_enrolled", lambda _spot: True)
    monkeypatch.setattr(
        wizard,
        "_plan",
        lambda *_args: wizard.Plan("mobile-1", 1, (), ("claude",)),
    )
    monkeypatch.setattr(wizard, "_note_uncloned", lambda *_args: None)
    monkeypatch.setattr(wizard, "_agent_login", lambda *_args: given.agent_env)
    monkeypatch.setattr(wizard, "_overrides", lambda *_args: {})
    monkeypatch.setattr(wizard, "_start", lambda *_args, **_kwargs: "runner ready")
    monkeypatch.setattr(wizard.service, "boot_notes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(wizard, "_host_lifecycle", lambda _system: [])

    def final_probe(written, *, flutter_root, run):
        assert events == ["installed"]
        assert written == profile
        assert flutter_root == spot.root / "toolchains"
        assert spot.config.is_file()
        events.append("probed")
        return report(ok=CHECKS)

    monkeypatch.setattr(wizard.setup_mobile.mobile_probe, "probe", final_probe)

    assert (
        wizard._steps(given, spot, ask, run=Machine().run, sleep=lambda _s: None) == 0
    )

    payload = json.loads(spot.config.read_text())
    assert payload["mobile"] == {
        "android_home": str(tmp_path / "android"),
        "java_home": str(tmp_path / "java"),
        "flutter": "3.24.3",
    }
    assert events == ["installed", "probed"]
    text = "\n".join(ask.lines)
    assert "direct-host execution" in text
    assert "Mobile doctor:" in text
    assert "ok        host" in text
    assert "Capabilities: mobile-android, mobile-ios" in text


@pytest.mark.parametrize("interactive", [True, False])
def test_upgrade_preserves_mobile_block(tmp_path, interactive):
    spot = layout("direct-host", root=tmp_path / ".autop", home=tmp_path / "home")
    profile = MobileProfile(tmp_path / "android", tmp_path / "java", "3.24.3")
    spot.config.parent.mkdir(parents=True)
    spot.config.write_text(
        runner_json(
            name="mobile-1",
            max_concurrent_jobs=1,
            repos={},
            runtimes=["claude"],
            repos_dir=tmp_path / "repos",
            mobile=profile,
        )
    )
    ask = Ask()
    ask.interactive = interactive
    given = wizard.Answers(
        url="https://api.autop.test",
        mode="direct-host",
        root=tmp_path / ".autop",
        home=tmp_path / "home",
        upgrade=True,
        assume_yes=not interactive,
    )
    wizard._write(
        given,
        spot,
        ask,
        wizard.Plan("mobile-1", 1, (), ("claude",)),
        tmp_path / "agent.env",
        tmp_path / "repos",
        {},
        None,
    )
    assert RunnerConfig.load(spot.config).mobile == profile


def test_flutter_flag_and_release_index_default(provision):
    machine, installed, tmp_path = provision
    mobile.run_mobile(
        answers(tmp_path, flutter="3.24.3"),
        Ask(),
        run=machine.run,
        which=machine.which,
        fetch=lambda _url: pytest.fail("explicit --flutter must not fetch"),
    )
    index = {
        "current_release": {"stable": "stable-hash"},
        "releases": [{"hash": "stable-hash", "version": "3.27.1"}],
    }
    mobile.run_mobile(
        answers(tmp_path, flutter=None),
        Ask(),
        run=machine.run,
        which=machine.which,
        fetch=lambda _url: index,
    )
    assert [entry[0] for entry in installed] == ["3.24.3", "3.27.1"]


@pytest.mark.parametrize("selected_installed", [False, True])
def test_flutter_plan_uses_selected_store_version(
    provision, monkeypatch, selected_installed
):
    machine, _installed, tmp_path = provision
    monkeypatch.setattr(
        mobile.mobile_probe,
        "probe",
        lambda *_a, **_k: report(ok={"flutter"}),
    )
    selected = tmp_path / ".autop/toolchains/flutter/3.24.3/bin/flutter"
    if selected_installed:
        selected.parent.mkdir(parents=True)
        selected.touch()
    ask = Ask()

    mobile.run_mobile(answers(tmp_path), ask, run=machine.run, which=machine.which)

    clone_printed = "git clone --depth 1 --branch 3.24.3" in "\n".join(ask.lines)
    assert clone_printed is not selected_installed
