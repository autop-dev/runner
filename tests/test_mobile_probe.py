import json
import subprocess

import pytest

from autop_runner.config import MobileProfile
from autop_runner.mobile import devices
from autop_runner.mobile.probe import TIMEOUT_SECONDS, probe
from autop_runner.setup import mobile


def _profile(tmp_path, *, abi="arm64-v8a"):
    sdk = tmp_path / "android"
    for path in (
        sdk / "cmdline-tools/latest/bin/sdkmanager",
        sdk / "platform-tools/adb",
        sdk / "emulator/emulator",
        sdk / "licenses/android-sdk-license",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (sdk / "licenses/android-sdk-license").write_text(
        "24333f8a63b6825ea9c5514f83c2829b004d1fee\n"
    )
    (sdk / "platforms/android-34").mkdir(parents=True)
    (sdk / "build-tools/34.0.0").mkdir(parents=True)
    (sdk / f"system-images/android-34/google_apis/{abi}").mkdir(parents=True)
    return MobileProfile(sdk, tmp_path / "java", "3.24.3")


class Machine:
    def __init__(self, profile, overrides=None):
        self.profile = profile
        self.calls = []
        self.overrides = overrides or {}
        self.responses = {
            ("/tools/flutter", "--version", "--machine"): (
                0,
                json.dumps({"frameworkVersion": "3.24.3"}),
                "",
            ),
            (str(profile.java_home / "bin/java"), "-version"): (
                0,
                "",
                'openjdk version "17.0.12"',
            ),
            ("xcode-select", "-p"): (
                0,
                "/Applications/Xcode.app/Contents/Developer\n",
                "",
            ),
            ("xcodebuild", "-version"): (0, "Xcode 16.1\nBuild version 16B40\n", ""),
            ("xcodebuild", "-checkFirstLaunchStatus"): (0, "", ""),
            ("xcrun", "simctl", "list", "runtimes", "-j"): (
                0,
                json.dumps(
                    {
                        "runtimes": [
                            {
                                "name": "iOS 18.1",
                                "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-1",
                                "platform": "iOS",
                                "isAvailable": True,
                            }
                        ]
                    }
                ),
                "",
            ),
            ("/tools/pod", "--version"): (0, "1.16.2\n", ""),
        }

    def which(self, name):
        return {"flutter": "/tools/flutter", "pod": "/tools/pod"}.get(name)

    def run(self, argv, **kwargs):
        key = tuple(argv)
        self.calls.append((key, kwargs))
        override = self.overrides.get(key)
        if isinstance(override, BaseException):
            raise override
        code, stdout, stderr = override or self.responses[key]
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def probe(self, **kwargs):
        return probe(
            self.profile,
            run=self.run,
            which=self.which,
            system="darwin",
            machine=kwargs.pop("machine", "arm64"),
            env=kwargs.pop("env", {}),
            **kwargs,
        )


def _states(report):
    return {check.name: check for check in report.checks}


def test_full_android_machine_is_ready(tmp_path):
    machine = Machine(_profile(tmp_path))
    report = machine.probe()
    states = _states(report)
    assert "mobile-android" in report.capabilities()
    assert "3.24.3" in states["flutter"].found
    assert "17.0.12" in states["java"].found
    assert "API 34" in states["android-sdk"].found
    assert str(machine.profile.android_home) in states["android-sdk"].found
    assert report.versions()["android_api"] == "34"


def test_configured_managed_flutter_is_preferred_over_path(tmp_path):
    profile = _profile(tmp_path)
    root = tmp_path / "toolchains"
    managed = root / "flutter" / profile.flutter / "bin/flutter"
    managed.parent.mkdir(parents=True)
    managed.touch()
    machine = Machine(profile)
    machine.responses[(str(managed), "--version", "--machine")] = (
        0,
        json.dumps({"frameworkVersion": profile.flutter}),
        "",
    )

    report = machine.probe(flutter_root=root)

    flutter = _states(report)["flutter"]
    assert flutter.ok
    assert str(managed) in flutter.found
    assert machine.calls[0][0] == (str(managed), "--version", "--machine")


@pytest.mark.parametrize("record", ["", "not-an-android-licence-record\n"])
def test_empty_or_invalid_android_licence_is_missing(tmp_path, record):
    profile = _profile(tmp_path)
    (profile.android_home / "licenses/android-sdk-license").write_text(record)

    report = Machine(profile).probe()
    licence = _states(report)["android-licences"]

    assert not licence.ok
    assert licence.found == "Android SDK licences are not accepted"
    assert "mobile-android" not in report.capabilities()


def test_java_version_ignores_quoted_java_tool_options(tmp_path):
    profile = _profile(tmp_path)
    java = (str(profile.java_home / "bin/java"), "-version")
    machine = Machine(
        profile,
        {
            java: (
                0,
                "",
                'Picked up JAVA_TOOL_OPTIONS: -Dexample="17.secret"\n'
                'openjdk version "21.0.5" 2024-10-15\n',
            )
        },
    )

    report = machine.probe()
    java_check = _states(report)["java"]

    assert java_check.ok
    assert "Java 21.0.5" in java_check.found
    assert "17.secret" not in java_check.found
    assert report.versions()["java"] == "21.0.5"


def test_missing_android_components_name_sdkmanager_packages(tmp_path):
    profile = _profile(tmp_path)
    (profile.android_home / "platform-tools/adb").unlink()

    report = Machine(profile).probe()
    android_sdk = _states(report)["android-sdk"]

    assert not android_sdk.ok
    assert report.path("android_home") == profile.android_home
    assert android_sdk.remedy == (
        'run `sdkmanager "platform-tools" "emulator" "platforms;android-35" '
        '"build-tools;35.0.0"`'
    )


def test_missing_sdkmanager_remedy_installs_command_line_tools(tmp_path):
    profile = _profile(tmp_path)
    (profile.android_home / "cmdline-tools/latest/bin/sdkmanager").unlink()

    android_sdk = _states(Machine(profile).probe())["android-sdk"]

    assert not android_sdk.ok
    assert "`brew install --cask android-commandlinetools`" in android_sdk.remedy
    assert '`sdkmanager "platform-tools" "emulator"' in android_sdk.remedy


def test_inaccessible_android_sdk_does_not_abort_remaining_checks(
    tmp_path, monkeypatch
):
    profile = _profile(tmp_path)
    sdkmanager = profile.android_home / "cmdline-tools/latest/bin/sdkmanager"
    original_is_file = type(sdkmanager).is_file

    def inaccessible(path):
        if path == sdkmanager:
            raise PermissionError("inaccessible SDK directory")
        return original_is_file(path)

    monkeypatch.setattr(type(sdkmanager), "is_file", inaccessible)

    report = Machine(profile).probe()
    states = _states(report)

    assert not states["android-sdk"].ok
    assert len(report.checks) == 10
    assert states["cocoapods"].ok


def test_missing_android_image_remedy_names_detected_architecture(tmp_path):
    profile = _profile(tmp_path, abi="x86_64")
    (profile.android_home / "system-images/android-34/google_apis/x86_64").rmdir()

    image = _states(Machine(profile).probe(machine="x86_64"))["android-emulator-image"]

    assert not image.ok
    assert image.remedy == (
        'run `sdkmanager "system-images;android-35;google_apis;x86_64"` '
        "for this Mac's x86_64 architecture"
    )


def test_play_store_image_does_not_claim_google_apis_readiness(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    supported = profile.android_home / "system-images/android-34/google_apis"
    supported.rename(supported.with_name("google_apis_playstore"))
    monkeypatch.setattr(devices.platform, "machine", lambda: "arm64")

    report = Machine(profile).probe()
    commands = mobile.plan(
        report,
        android_home=profile.android_home,
        abi="arm64-v8a",
        flutter=profile.flutter,
        flutter_root=tmp_path / "toolchains",
    )
    package = "system-images;android-35;google_apis;arm64-v8a"

    assert "mobile-android" not in report.capabilities()
    assert any(package in command for command in commands)
    assert devices._android_image(profile) == package


def test_full_ios_machine_is_ready(tmp_path):
    report = Machine(_profile(tmp_path)).probe()
    states = _states(report)
    assert report.capabilities() == ["mobile-android", "mobile-ios"]
    assert "Xcode 16.1" in states["xcode"].found
    assert states["ios-runtime"].found == "iOS 18.1"
    assert "1.16.2" in states["cocoapods"].found
    assert report.versions()["ios_runtime"] == "iOS 18.1"


def test_command_line_tools_only_drops_ios_keeps_android(tmp_path):
    profile = _profile(tmp_path)
    selected = ("xcode-select", "-p")
    machine = Machine(
        profile,
        {selected: (0, "/Library/Developer/CommandLineTools\n", "")},
    )
    report = machine.probe()
    assert report.capabilities() == ["mobile-android"]
    xcode = _states(report)["xcode"]
    assert not xcode.ok
    assert "xcode-select -s /Applications/Xcode.app/Contents/Developer" in xcode.remedy
    assert ("xcodebuild", "-version") not in [call[0] for call in machine.calls]


@pytest.mark.parametrize(
    ("argv", "response", "check_name", "remedy"),
    (
        (
            ("xcodebuild", "-checkFirstLaunchStatus"),
            (69, "", "secret error"),
            "xcode-first-launch",
            "sudo xcodebuild -license accept",
        ),
        (
            ("xcrun", "simctl", "list", "runtimes", "-j"),
            (0, '{"runtimes": []}', ""),
            "ios-runtime",
            "Xcode Settings > Platforms",
        ),
    ),
)
def test_unaccepted_licence_and_missing_runtime_name_remedies(
    tmp_path, argv, response, check_name, remedy
):
    profile = _profile(tmp_path)
    report = Machine(profile, {argv: response}).probe()
    states = _states(report)

    assert [check.name for check in report.checks if not check.ok] == [check_name]
    assert not states[check_name].ok
    assert remedy in states[check_name].remedy
    assert "secret error" not in states[check_name].found
    assert report.capabilities() == ["mobile-android"]


def test_linux_runs_no_command():
    calls = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("must not run")

    report = probe(None, run=forbidden, which=forbidden, system="linux")
    assert calls == []
    assert report.capabilities() == []
    assert len(report.checks) == 1
    assert not report.checks[0].ok
    assert report.checks[0].name == "host"
    assert report.checks[0].remedy == "the mobile profile supports macOS only"


def test_timeout_and_nonzero_exit_fail_one_check_only(tmp_path):
    profile = _profile(tmp_path)
    failures = (
        (
            ("/tools/flutter", "--version", "--machine"),
            subprocess.TimeoutExpired(["flutter"], TIMEOUT_SECONDS),
            "flutter",
            "timed out",
        ),
        (("/tools/pod", "--version"), (9, "secret", "secret"), "cocoapods", "exited 9"),
    )
    for argv, failure, name, reason in failures:
        report = Machine(profile, {argv: failure}).probe()
        missing = [check for check in report.checks if not check.ok]
        assert [check.name for check in missing] == [name]
        assert reason in missing[0].found
        assert "secret" not in missing[0].found


def test_probe_argv_and_output_carry_no_secret(tmp_path):
    profile = _profile(tmp_path)
    machine = Machine(profile)
    secrets = {"API_TOKEN": "token-hunter2", "SIGNING_PASSWORD": "signing-hunter2"}
    report = machine.probe(env=secrets)
    assert [call[0] for call in machine.calls] == [
        ("/tools/flutter", "--version", "--machine"),
        (str(profile.java_home / "bin/java"), "-version"),
        ("xcode-select", "-p"),
        ("xcodebuild", "-version"),
        ("xcodebuild", "-checkFirstLaunchStatus"),
        ("xcrun", "simctl", "list", "runtimes", "-j"),
        ("/tools/pod", "--version"),
    ]
    assert all(
        kwargs
        == {
            "capture_output": True,
            "text": True,
            "timeout": TIMEOUT_SECONDS,
            "check": False,
        }
        for _, kwargs in machine.calls
    )
    found = "\n".join(check.found for check in report.checks)
    assert all(value not in found for value in secrets.values())
    assert "keychain" not in " ".join(" ".join(argv) for argv, _ in machine.calls)
