"""Read-only, credential-blind checks for a macOS mobile toolchain."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from autop_runner.config import MobileProfile

TIMEOUT_SECONDS = 20
ANDROID_API = "35"
ANDROID_BUILD_TOOLS = "35.0.0"
JAVA_VERSION_LINE = re.compile(
    r'^(?:openjdk|java) version "(?P<version>(?P<major>\d+)(?:\.\d+)*(?:_\d+)?'
    r'(?:[-+][0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)*)*)"(?:[ \t]+.*)?$',
    re.MULTILINE,
)
ANDROID_LICENCE_RECORD = re.compile(r"[0-9a-fA-F]{40}")

REMEDIES = {
    "host": "the mobile profile supports macOS only",
    "flutter": "install Flutter and put `flutter` on PATH",
    "java": "install JDK 17 and configure mobile.java_home",
    "android-sdk": "install the missing Android SDK components with sdkmanager",
    "android-licences": "run `sdkmanager --licenses` yourself and accept the Android SDK licences",
    "android-emulator-image": "install a google_apis Android system image with sdkmanager",
    "xcode": "install Xcode from the App Store and run `sudo xcode-select -s /Applications/Xcode.app/Contents/Developer`",  # noqa: E501
    "xcode-first-launch": "run `sudo xcodebuild -license accept` and `xcodebuild -runFirstLaunch` yourself",  # noqa: E501
    "ios-runtime": "open Xcode Settings > Platforms and install an iOS simulator runtime",
    "cocoapods": "install CocoaPods with `brew install cocoapods`",
}
ANDROID_CHECKS = ("host", "flutter", "java", "android-sdk", "android-licences", "android-emulator-image")  # fmt: skip  # noqa: E501
IOS_CHECKS = ("host", "flutter", "xcode", "xcode-first-launch", "ios-runtime", "cocoapods")  # fmt: skip  # noqa: E501
CAPABILITY_CHECKS = (("mobile-android", ANDROID_CHECKS), ("mobile-ios", IOS_CHECKS))  # fmt: skip  # noqa: E501


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    found: str
    remedy: str


@dataclass
class Report:
    checks: list[Check]
    _tool_versions: dict[str, str] = field(default_factory=dict, repr=False)
    _tool_paths: dict[str, pathlib.Path] = field(default_factory=dict, repr=False)

    def capabilities(self) -> list[str]:
        states = {check.name: check.ok for check in self.checks}
        return [name for name, needed in CAPABILITY_CHECKS if all(states.get(check, False) for check in needed)]  # fmt: skip  # noqa: E501

    def versions(self) -> dict[str, str]:
        return dict(self._tool_versions)

    def path(self, name: str) -> pathlib.Path | None:
        """Return a tool path discovered by this probe, when available."""
        return self._tool_paths.get(name)


def _out(run: Callable[..., Any], argv: Sequence[str]) -> tuple[Any | None, str]:
    """Run one bounded command; return only a redacted failure description."""
    tool = pathlib.Path(argv[0]).name
    try:
        result = run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"{tool} timed out after {TIMEOUT_SECONDS}s"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None, f"{tool} could not be run"
    if result.returncode != 0:
        return None, f"{tool} exited {result.returncode}"
    return result, ""


def probe(
    profile: MobileProfile | None,
    *,
    flutter_root: pathlib.Path | None = None,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    system: str | None = None,
    machine: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Report:
    """Inspect mobile prerequisites without raising or reading credential state."""
    system = (system or platform.system()).lower()
    if system != "darwin":
        return Report([Check("host", False, system, REMEDIES["host"])])

    checks = [Check("host", True, "macOS", REMEDIES["host"])]
    versions: dict[str, str] = {}
    paths: dict[str, pathlib.Path] = {}
    environment = os.environ if env is None else env
    abi = "arm64-v8a" if (machine or platform.machine()).lower() in {"arm64", "aarch64"} else "x86_64"  # fmt: skip  # noqa: E501
    remedies = {
        **REMEDIES,
        "android-sdk": (
            'run `sdkmanager "platform-tools" "emulator" '
            f'"platforms;android-{ANDROID_API}" '
            f'"build-tools;{ANDROID_BUILD_TOOLS}"`'
        ),
        "android-emulator-image": (
            "run `sdkmanager "
            f'"system-images;android-{ANDROID_API};google_apis;{abi}"` '
            f"for this Mac's {abi} architecture"
        ),
    }

    def checked(name: str, inspect: Callable[[], tuple[bool, str]]) -> None:
        try:
            ok, found = inspect()
        except Exception:  # noqa: BLE001 - a bad response must not abort later checks
            ok, found = False, f"{name} returned an unreadable response"
        checks.append(Check(name, ok, found, remedies[name]))

    def flutter() -> tuple[bool, str]:
        executable = None
        if profile is not None and flutter_root is not None:
            managed = flutter_root / "flutter" / profile.flutter / "bin/flutter"
            try:
                if managed.is_file():
                    executable = str(managed)
            except OSError:
                pass
        executable = executable or which("flutter")
        if not executable:
            return False, "flutter was not found"
        result, reason = _out(run, [executable, "--version", "--machine"])
        if result is None:
            return False, reason
        version = json.loads(result.stdout).get("frameworkVersion")
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:-\S+)?", version):  # fmt: skip  # noqa: E501
            return False, "flutter returned no framework version"
        versions["flutter"] = version
        return True, f"Flutter {version} ({executable})"

    def java() -> tuple[bool, str]:
        home = profile.java_home if profile else None
        if home is None:
            result, reason = _out(run, ["/usr/libexec/java_home", "-v", "17"])
            if result is None:
                return False, reason
            if not result.stdout.strip():
                return False, "java_home returned no path"
            home = pathlib.Path(result.stdout.strip())
        executable = str(home / "bin" / "java")
        result, reason = _out(run, [executable, "-version"])
        if result is None:
            return False, reason
        output = "\n".join((result.stderr or "", result.stdout or ""))
        match = JAVA_VERSION_LINE.search(output)
        if not match:
            return False, "java returned no readable version"
        version = match.group("version")
        if int(match.group("major")) < 17:
            return False, f"Java {version} is older than 17"
        versions["java"] = version
        paths["java_home"] = home
        return True, f"Java {version} ({home})"

    def android_home() -> tuple[pathlib.Path | None, str]:
        if profile:
            return profile.android_home, ""
        configured = environment.get("ANDROID_HOME")
        if configured:
            return pathlib.Path(configured), ""
        brew = which("brew")
        if not brew:
            return None, "Android SDK was not found"
        result, reason = _out(run, [brew, "--prefix"])
        if result is None:
            return None, reason
        if not result.stdout.strip():
            return None, "brew returned no prefix"
        return pathlib.Path(result.stdout.strip()) / "share/android-commandlinetools", ""  # fmt: skip  # noqa: E501

    try:
        sdk_home, sdk_reason = android_home()
    except Exception:  # noqa: BLE001 - probe is a never-raise diagnostic
        sdk_home, sdk_reason = None, "Android SDK discovery failed"
    if sdk_home is not None:
        paths["android_home"] = sdk_home
    sdkmanager = sdk_home / "cmdline-tools/latest/bin/sdkmanager" if sdk_home else None
    try:
        sdkmanager_missing = sdkmanager is None or not sdkmanager.is_file()
    except OSError:
        sdkmanager_missing = True
    if sdkmanager_missing:
        remedies["android-sdk"] = (
            "install Android command-line tools with "
            "`brew install --cask android-commandlinetools`, then "
            f"{remedies['android-sdk']}"
        )

    def android_sdk() -> tuple[bool, str]:
        if sdk_home is None:
            return False, sdk_reason
        required = (
            sdkmanager,
            sdk_home / "platform-tools/adb",
            sdk_home / "emulator/emulator",
        )
        platforms = [path for path in (sdk_home / "platforms").glob("android-*") if path.is_dir() and path.name.removeprefix("android-").isdigit()]  # fmt: skip  # noqa: E501
        builds = [path for path in (sdk_home / "build-tools").glob("*") if path.is_dir() and re.fullmatch(r"\d+(?:\.\d+)*", path.name)]  # fmt: skip  # noqa: E501
        if not all(path.is_file() for path in required) or not platforms or not builds:
            return False, f"incomplete Android SDK at {sdk_home}"
        newest = max(platforms, key=lambda path: int(path.name.removeprefix("android-")))  # fmt: skip  # noqa: E501
        api = newest.name.removeprefix("android-")
        build = max(builds, key=lambda path: tuple(int(x) for x in path.name.split(".")))  # fmt: skip  # noqa: E501
        versions["android_api"] = api
        return True, f"Android SDK {sdk_home} (API {api}, build-tools {build.name})"

    def android_licences() -> tuple[bool, str]:
        if sdk_home is None:
            return False, sdk_reason
        licence = sdk_home / "licenses/android-sdk-license"
        if not licence.is_file():
            return False, "Android SDK licences are not accepted"
        records = [
            line.strip() for line in licence.read_text().splitlines() if line.strip()
        ]
        if not records or not all(
            ANDROID_LICENCE_RECORD.fullmatch(record) for record in records
        ):
            return False, "Android SDK licences are not accepted"
        return True, str(licence)

    def android_image() -> tuple[bool, str]:
        if sdk_home is None:
            return False, sdk_reason
        images = sorted(path for path in (sdk_home / "system-images").glob(f"android-*/google_apis/{abi}") if path.is_dir())  # fmt: skip  # noqa: E501
        return (True, str(images[-1])) if images else (False, f"no Android emulator image for {abi}")  # fmt: skip  # noqa: E501

    def xcode() -> tuple[bool, str]:
        selected, reason = _out(run, ["xcode-select", "-p"])
        if selected is None:
            return False, reason
        developer = selected.stdout.strip()
        if not developer.endswith(".app/Contents/Developer"):
            return False, developer or "Command Line Tools are selected"
        result, reason = _out(run, ["xcodebuild", "-version"])
        if result is None:
            return False, reason
        first = result.stdout.splitlines()[0].strip() if result.stdout else ""
        match = re.fullmatch(r"Xcode (\d+(?:\.\d+)*)", first)
        if not match:
            return False, "xcodebuild returned no version"
        versions["xcode"] = match.group(1)
        return True, f"{first} ({developer})"

    def first_launch() -> tuple[bool, str]:
        result, reason = _out(run, ["xcodebuild", "-checkFirstLaunchStatus"])
        return (True, "Xcode licence and first-launch components are ready") if result else (False, reason)  # fmt: skip  # noqa: E501

    def ios_runtime() -> tuple[bool, str]:
        result, reason = _out(run, ["xcrun", "simctl", "list", "runtimes", "-j"])
        if result is None:
            return False, reason
        runtimes = json.loads(result.stdout).get("runtimes", [])
        available = [r for r in runtimes if r.get("isAvailable") is True and (r.get("platform") == "iOS" or ".iOS-" in str(r.get("identifier", "")))]  # fmt: skip  # noqa: E501
        if not available:
            return False, "no available iOS simulator runtime"
        name = str(available[-1].get("name") or available[-1].get("identifier"))
        if not re.fullmatch(r"iOS \d+(?:\.\d+)*", name):
            return False, "iOS runtime returned no readable version"
        versions["ios_runtime"] = name
        return True, name

    def cocoapods() -> tuple[bool, str]:
        executable = which("pod")
        if not executable:
            return False, "pod was not found"
        result, reason = _out(run, [executable, "--version"])
        if result is None:
            return False, reason
        version = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        return (True, f"CocoaPods {version} ({executable})") if re.fullmatch(r"\d+(?:\.\d+)+(?:[.-][A-Za-z0-9]+)?", version) else (False, "pod returned no version")  # fmt: skip  # noqa: E501

    for name, inspect in (
        ("flutter", flutter),
        ("java", java),
        ("android-sdk", android_sdk),
        ("android-licences", android_licences),
        ("android-emulator-image", android_image),
        ("xcode", xcode),
        ("xcode-first-launch", first_launch),
        ("ios-runtime", ios_runtime),
        ("cocoapods", cocoapods),
    ):
        checked(name, inspect)
    return Report(checks, versions, paths)


def _version_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", value))


def _newest(values: Sequence[str]) -> list[str]:
    return sorted(
        set(values), key=lambda value: (_version_key(value), value), reverse=True
    )


def _property(path: pathlib.Path, name: str) -> str | None:
    try:
        for line in path.read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == name and value.strip():
                return value.strip()
    except (OSError, UnicodeError):
        pass
    return None


def _tool_version(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(
        r"\d+(?:\.\d+)*(?:[-+][0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)*)?", value
    ):
        return value
    return None


def inventory(
    report: Report,
    profile: MobileProfile,
    store: pathlib.Path,
    *,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, str]:
    """Return the bounded, credential-blind inventory reported to the plane."""
    found: dict[str, str] = {}

    def put(name: str, value: object) -> None:
        if isinstance(value, str) and value.strip():
            found[name] = value.strip()[:200]

    def output(argv: Sequence[str]) -> str | None:
        result, _reason = _out(run, argv)
        if result is None or not isinstance(result.stdout, str):
            return None
        value = result.stdout.strip()
        return value or None

    put("macos", _tool_version(output(["sw_vers", "-productVersion"])))
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        put("arch", platform.machine())
    put("android_home", str(profile.android_home))
    put("java_home", str(profile.java_home))

    flutter_root = store / "flutter"
    flutter_output = output(
        [str(flutter_root / profile.flutter / "bin/flutter"), "--version", "--machine"]
    )
    if flutter_output:
        try:
            flutter_data = json.loads(flutter_output)
        except (TypeError, ValueError):
            flutter_data = {}
        if isinstance(flutter_data, dict):
            put("flutter", _tool_version(flutter_data.get("frameworkVersion")))
            put("dart", _tool_version(flutter_data.get("dartSdkVersion")))
    try:
        installed = [
            path.name
            for path in flutter_root.iterdir()
            if path.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+(?:-\S+)?", path.name)
        ]
    except OSError:
        installed = []
    if installed:
        put("flutter_installed", ", ".join(_newest(installed)))

    put("java", _tool_version(report.versions().get("java")))
    for name, relative in (
        ("android_cmdline_tools", "cmdline-tools/latest/source.properties"),
        ("android_platform_tools", "platform-tools/source.properties"),
        ("android_emulator", "emulator/source.properties"),
    ):
        put(
            name,
            _tool_version(_property(profile.android_home / relative, "Pkg.Revision")),
        )

    def directory_versions(relative: str, pattern: str, strip: str = "") -> list[str]:
        try:
            return [
                path.name.removeprefix(strip)
                for path in (profile.android_home / relative).iterdir()
                if path.is_dir() and re.fullmatch(pattern, path.name)
            ]
        except OSError:
            return []

    platforms = directory_versions("platforms", r"android-\d+", "android-")
    builds = directory_versions("build-tools", r"\d+(?:\.\d+)*")
    if platforms:
        put("android_platforms", ", ".join(_newest(platforms)))
    if builds:
        put("android_build_tools", ", ".join(_newest(builds)))
    try:
        images = [
            relative
            for path in (profile.android_home / "system-images").glob("android-*/*/*")
            if path.is_dir()
            and re.fullmatch(
                r"android-\d+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+",
                (
                    relative := str(
                        path.relative_to(profile.android_home / "system-images")
                    )
                ),
            )
        ]
    except OSError:
        images = []
    if images:
        put("android_system_images", ", ".join(_newest(images)))

    xcode = output(["xcodebuild", "-version"])
    if xcode:
        match = re.fullmatch(
            r"Xcode (?P<version>\d+(?:\.\d+)*)\s+"
            r"Build version (?P<build>\d+[A-Za-z]\d+[A-Za-z]?)",
            xcode,
        )
        if match:
            put("xcode", f"{match.group('version')} ({match.group('build')})")
    runtimes = output(["xcrun", "simctl", "list", "runtimes", "-j"])
    if runtimes:
        try:
            runtime_data = json.loads(runtimes).get("runtimes", [])
            versions = [
                str(item["version"])
                for item in runtime_data
                if (
                    item.get("platform") == "iOS"
                    or ".iOS-" in str(item.get("identifier", ""))
                )
                and _tool_version(item.get("version")) is not None
            ]
        except (AttributeError, TypeError, ValueError):
            versions = []
        if versions:
            put("ios_runtimes", ", ".join(_newest(versions)))
    pods = output(["pod", "--version"])
    if pods:
        put("cocoapods", _tool_version(pods.splitlines()[0]))
    return found


def checks_map(report: Report) -> dict[str, str]:
    return {check.name: "ok" if check.ok else "missing" for check in report.checks}
