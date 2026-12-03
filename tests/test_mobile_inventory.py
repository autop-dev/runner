import json
import subprocess

from autop_runner.config import MobileProfile
from autop_runner.mobile import probe as mobile_probe
from autop_runner.mobile.probe import Check, Report, inventory


def _profile(tmp_path):
    return MobileProfile(tmp_path / "android", tmp_path / "java", "3.24.3")


def _report():
    return Report([Check("host", True, "macOS", "")], {"java": "17.0.12"})


def test_inventory_lists_every_installed_version_newest_first(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    store = tmp_path / "toolchains"
    for version in ("3.22.0", "3.24.3"):
        (store / "flutter" / version).mkdir(parents=True)
    for relative in (
        "platforms/android-33",
        "platforms/android-35",
        "platforms/android-34",
        "build-tools/34.0.0",
        "build-tools/35.0.0",
        "system-images/android-34/google_apis/arm64-v8a",
        "system-images/android-35/google_apis/arm64-v8a",
    ):
        (profile.android_home / relative).mkdir(parents=True)
    for relative, version in (
        ("cmdline-tools/latest/source.properties", "12.0"),
        ("platform-tools/source.properties", "35.0.2"),
        ("emulator/source.properties", "35.2.10"),
    ):
        path = profile.android_home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Pkg.Desc=fixture\nPkg.Revision = {version}\n")

    responses = {
        ("sw_vers", "-productVersion"): "15.1\n",
        (
            str(store / "flutter/3.24.3/bin/flutter"),
            "--version",
            "--machine",
        ): json.dumps({"frameworkVersion": "3.24.3", "dartSdkVersion": "3.5.3"}),
        ("xcodebuild", "-version"): "Xcode 16.1\nBuild version 16B40\n",
        ("xcrun", "simctl", "list", "runtimes", "-j"): json.dumps(
            {
                "runtimes": [
                    {"platform": "iOS", "version": "17.5", "isAvailable": False},
                    {"platform": "iOS", "version": "18.1", "isAvailable": True},
                    {"platform": "tvOS", "version": "18.1", "isAvailable": True},
                ]
            }
        ),
        ("pod", "--version"): "1.16.2\n",
    }

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, responses[tuple(argv)], "")

    monkeypatch.setattr(mobile_probe.platform, "machine", lambda: "arm64")
    found = inventory(_report(), profile, store, run=run)

    assert found == {
        "macos": "15.1",
        "arch": "arm64",
        "android_home": str(profile.android_home),
        "java_home": str(profile.java_home),
        "flutter": "3.24.3",
        "dart": "3.5.3",
        "flutter_installed": "3.24.3, 3.22.0",
        "java": "17.0.12",
        "android_cmdline_tools": "12.0",
        "android_platform_tools": "35.0.2",
        "android_emulator": "35.2.10",
        "android_platforms": "35, 34, 33",
        "android_build_tools": "35.0.0, 34.0.0",
        "android_system_images": (
            "android-35/google_apis/arm64-v8a, android-34/google_apis/arm64-v8a"
        ),
        "xcode": "16.1 (16B40)",
        "ios_runtimes": "18.1, 17.5",
        "cocoapods": "1.16.2",
    }


def test_unreadable_value_omitted_and_no_env_value_leaks(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    store = tmp_path / "toolchains"
    secret = "do-not-report-this-environment-value"
    monkeypatch.setenv("MOBILE_SECRET", secret)
    monkeypatch.setattr(mobile_probe.platform, "machine", lambda: "arm64")

    def run(argv, **_kwargs):
        key = tuple(argv)
        if key == ("pod", "--version"):
            raise OSError(secret)
        if key == ("xcrun", "simctl", "list", "runtimes", "-j"):
            return subprocess.CompletedProcess(argv, 0, secret, "")
        if key == ("xcodebuild", "-version"):
            return subprocess.CompletedProcess(
                argv, 0, f"Xcode 16.1\nBuild version {secret}\n", ""
            )
        return subprocess.CompletedProcess(argv, 1, secret, secret)

    found = inventory(_report(), profile, store, run=run)

    assert found == {
        "arch": "arm64",
        "android_home": str(profile.android_home),
        "java_home": str(profile.java_home),
        "java": "17.0.12",
    }
    assert secret not in repr(found)
