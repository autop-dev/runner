"""Consent-gated provisioning for the direct-host macOS mobile profile."""

from __future__ import annotations

import os
import pathlib
import platform
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import httpx

from autop_runner.config import MobileProfile
from autop_runner.mobile import flutter_sdk
from autop_runner.mobile import probe as mobile_probe

ANDROID_API = "35"
BUILD_TOOLS = "35.0.0"
FORMULAE = ["cocoapods"]
CASKS = ["temurin@17", "android-commandlinetools"]
RELEASES = (
    "https://storage.googleapis.com/flutter_infra_release/releases/releases_macos.json"
)
JAVA_HOME = pathlib.Path(
    "/Library/Java/JavaVirtualMachines/temurin-17.jdk/Contents/Home"
)
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_IOS_PERSON_CHECKS = ("xcode", "xcode-first-launch", "ios-runtime")


class MobileSetupError(RuntimeError):
    """A mobile setup failure whose text is safe to show to the owner."""


class MobilePrerequisite(MobileSetupError):
    """The host lacks a prerequisite the owner must provide."""


class MobileRefused(MobileSetupError):
    """The owner declined the printed installation plan."""


def _states(report: mobile_probe.Report) -> dict[str, bool]:
    return {check.name: check.ok for check in report.checks}


def plan(
    report: mobile_probe.Report,
    *,
    android_home: pathlib.Path,
    abi: str,
    flutter: str,
    flutter_root: pathlib.Path,
) -> list[list[str]]:
    """Return install argv for scriptable checks which are currently missing."""
    states = _states(report)
    commands: list[list[str]] = []
    formulae = [name for name in FORMULAE if not states.get("cocoapods", False)]
    if formulae:
        commands.append(["brew", "install", *formulae])
    casks: list[str] = []
    if not states.get("java", False):
        casks.append(CASKS[0])
    if not states.get("android-sdk", False):
        casks.append(CASKS[1])
    if casks:
        commands.append(["brew", "install", "--cask", *casks])
    if not states.get("android-sdk", False) or not states.get(
        "android-emulator-image", False
    ):
        commands.append(
            [
                "sdkmanager",
                f"--sdk_root={android_home}",
                "cmdline-tools;latest",
                "platform-tools",
                "emulator",
                f"platforms;android-{ANDROID_API}",
                f"build-tools;{BUILD_TOOLS}",
                f"system-images;android-{ANDROID_API};google_apis;{abi}",
            ]
        )
    if not (flutter_root / "flutter" / flutter / "bin/flutter").is_file():
        commands.append(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                flutter,
                flutter_sdk.FLUTTER_REPOSITORY,
                str(flutter_root / "flutter" / flutter),
            ]
        )
    return commands


def stable(fetch: Callable[[str], Any]) -> str:
    """Resolve the current stable version from Flutter's official release index."""
    response = fetch(RELEASES)
    if hasattr(response, "raise_for_status"):
        response.raise_for_status()
    data = response.json() if hasattr(response, "json") else response
    try:
        stable_hash = data["current_release"]["stable"]
        version = next(
            item["version"]
            for item in data["releases"]
            if item.get("hash") == stable_hash
        )
    except (AttributeError, KeyError, StopIteration, TypeError) as exc:
        raise MobilePrerequisite("Flutter's release index is unreadable") from exc
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise MobilePrerequisite("Flutter's stable release is not an N.N.N version")
    return version


def _fetch(url: str):
    response = httpx.get(url, timeout=20)
    response.raise_for_status()
    return response


def _last_line(done: subprocess.CompletedProcess) -> str:
    text = "\n".join(str(part or "") for part in (done.stdout, done.stderr)).strip()
    return text.splitlines()[-1] if text else f"exited {done.returncode}"


def _print_plan(ask, commands: list[list[str]]) -> None:
    ask.say("Mobile toolchain install plan:")
    for argv in commands:
        ask.say(f"  {shlex.join(argv)}")


def validate_host(answers, *, system: str | None = None) -> None:
    """Refuse unsupported execution before the wizard can write anything."""
    if answers.mode != "direct-host" or (system or platform.system()) != "Darwin":
        raise MobilePrerequisite(
            "the mobile profile needs direct-host execution on macOS"
        )


def run_mobile(
    answers,
    ask,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    fetch: Callable[[str], Any] = _fetch,
) -> MobileProfile:
    """Print and, after one consent, provision the scriptable mobile tools."""
    validate_host(answers)
    if answers.flutter is not None and not _VERSION.fullmatch(answers.flutter):
        raise MobileSetupError("--flutter must be an N.N.N version")
    try:
        version = answers.flutter or stable(fetch)
    except (httpx.HTTPError, ValueError) as exc:
        raise MobilePrerequisite("could not read Flutter's stable release") from exc
    abi = (
        "arm64-v8a" if platform.machine().lower() in {"arm64", "aarch64"} else "x86_64"
    )
    report = mobile_probe.probe(
        None,
        run=run,
        which=which,
        system="darwin",
        machine=platform.machine(),
    )
    brew = which("brew")
    prefix = pathlib.Path("/opt/homebrew" if abi == "arm64-v8a" else "/usr/local")
    if brew:
        done = run([brew, "--prefix"], capture_output=True, text=True, check=False)
        if done.returncode == 0 and (done.stdout or "").strip():
            prefix = pathlib.Path(done.stdout.strip())

    flutter_root = answers.root / "toolchains"
    states = _states(report)
    android_home = report.path("android_home") or (
        prefix / "share/android-commandlinetools"
    )
    java_home = (
        report.path("java_home") if states.get("java", False) else None
    ) or JAVA_HOME
    commands = plan(
        report,
        android_home=android_home,
        abi=abi,
        flutter=version,
        flutter_root=flutter_root,
    )
    _print_plan(ask, commands)
    if not brew:
        ask.say("Homebrew is required; install it yourself, then run setup again.")
        raise MobilePrerequisite("Homebrew is not installed")
    if not answers.assume_yes and not ask.confirm(
        "Run this mobile toolchain install plan?", default=False
    ):
        raise MobileRefused("mobile toolchain installation was not approved")

    for argv in (command for command in commands if command[0] == "brew"):
        executable = brew
        actual = [executable, *argv[1:]]
        done = run(actual, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise MobileSetupError(f"{shlex.join(argv)}: {_last_line(done)}")

    sdkmanager_path = android_home / "cmdline-tools/latest/bin/sdkmanager"
    if not sdkmanager_path.is_file():
        sdkmanager_path = (
            prefix
            / "share/android-commandlinetools/cmdline-tools/latest/bin/sdkmanager"
        )
    sdkmanager = str(sdkmanager_path)
    sdkmanager_env = os.environ.copy()
    sdkmanager_env["JAVA_HOME"] = str(java_home)
    licence = [sdkmanager, f"--sdk_root={android_home}", "--licenses"]
    if not states.get("android-licences", False):
        ask.say(f"Android licences (Autop never answers this): {shlex.join(licence)}")
        if not answers.assume_yes and sys.stdin.isatty():
            done = run(licence, check=False, env=sdkmanager_env)
            if done.returncode != 0:
                raise MobileSetupError(
                    f"{shlex.join(licence)}: exited {done.returncode}"
                )

    # Licences are terminal-only, so install non-interactive SDK packages only
    # after the owner has had the opportunity to accept them.
    for argv in (command for command in commands if command[0] not in {"brew", "git"}):
        actual = [sdkmanager, *argv[1:]] if argv[0] == "sdkmanager" else argv
        done = run(
            actual,
            capture_output=True,
            text=True,
            check=False,
            env=sdkmanager_env,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            raise MobileSetupError(f"{shlex.join(argv)}: {_last_line(done)}")

    # Flutter is installed by ensure below; the printed clone is the stable,
    # final-path form of its atomic temporary-directory implementation.
    if flutter_sdk.ensure(version, flutter_root, run=run) is None:
        raise MobileSetupError(f"could not install Flutter {version}")

    missing = {check.name: check for check in report.checks if not check.ok}
    person_only = [missing[name] for name in _IOS_PERSON_CHECKS if name in missing]
    if person_only:
        ask.say("Person-only iOS setup (Autop does not run these steps):")
        for check in person_only:
            ask.say(f"  {check.remedy}")

    return MobileProfile(android_home, java_home, version)


def doctor_lines(report: mobile_probe.Report) -> list[str]:
    """Render the same human-readable checks as ``autop runner doctor``."""
    lines = []
    for check in report.checks:
        state = "ok      " if check.ok else "missing "
        detail = check.found if check.ok else check.remedy
        lines.append(f"{state}  {check.name}  {detail}")
    capabilities = ", ".join(report.capabilities()) or "none"
    lines.append(f"Capabilities: {capabilities}")
    return lines
