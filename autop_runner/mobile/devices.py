"""Per-job iOS simulator and Android emulator slots for mobile runners."""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from autop_runner.config import MobileProfile
from autop_runner.mobile.probe import ANDROID_API

log = logging.getLogger("autop.runner.mobile.devices")
TIMEOUT_SECONDS = 60
ENV_KEYS = frozenset(
    {
        "AUTOP_DEVICE_SLOT",
        "AUTOP_IOS_SIMULATOR_UDID",
        "AUTOP_ANDROID_AVD",
        "AUTOP_ANDROID_EMULATOR_PORT",
        "ANDROID_SERIAL",
    }
)

PROMPT = (
    "Mobile devices: this job owns one iOS simulator and one Android virtual "
    "device, named in `AUTOP_IOS_SIMULATOR_UDID`, `AUTOP_ANDROID_AVD`, "
    "`AUTOP_ANDROID_EMULATOR_PORT` and `ANDROID_SERIAL` (a platform's variables "
    "are absent when this runner cannot serve it). Use only these devices. Boot "
    "them yourself, in the background and headless (`xcrun simctl boot "
    '"$AUTOP_IOS_SIMULATOR_UDID"`; `emulator -avd "$AUTOP_ANDROID_AVD" -port '
    '"$AUTOP_ANDROID_EMULATOR_PORT" -no-window -no-audio &`), and wait for them '
    "before running UI tests. Build debug or unsigned artefacts only (`flutter "
    "build apk --debug`, `flutter build ios --simulator`); never sign, archive "
    "for distribution or upload to a store: the repository's CI deploys."
)


@dataclass
class Lease:
    slot: int
    path: pathlib.Path
    fd: int

    def close(self) -> None:
        if self.fd < 0:
            return
        fd, self.fd = self.fd, -1
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def lease(state_dir: pathlib.Path, slots: int) -> Lease:
    """Acquire the first free OS-locked slot, waiting on slot one if needed."""
    root = state_dir / "devices"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    count = max(1, int(slots))
    first: tuple[pathlib.Path, int] | None = None
    for slot in range(1, count + 1):
        path = root / f"slot-{slot}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        if first is None:
            first = (path, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                os.close(fd)
                if first is not None and first[1] != fd:
                    os.close(first[1])
                raise
            if first[1] != fd:
                os.close(fd)
            continue
        if first[1] != fd:
            os.close(first[1])
        return Lease(slot, path, fd)
    assert first is not None
    fcntl.flock(first[1], fcntl.LOCK_EX)
    return Lease(1, first[0], first[1])


def _run(run: Callable[..., Any], argv: Sequence[str], **kwargs: Any) -> Any:
    result = run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
        **kwargs,
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, argv)
    return result


def tool_env(profile: MobileProfile, base: Mapping[str, str]) -> dict[str, str]:
    """Return the configured Android and Java environment for device commands."""
    android_home = str(profile.android_home)
    paths = (
        profile.android_home / "platform-tools",
        profile.android_home / "emulator",
        profile.android_home / "cmdline-tools/latest/bin",
    )
    inherited_path = base.get("PATH", "")
    path = os.pathsep.join(
        [*(str(item) for item in paths), *([inherited_path] if inherited_path else [])]
    )
    return {
        **base,
        "ANDROID_HOME": android_home,
        "ANDROID_SDK_ROOT": android_home,
        "JAVA_HOME": str(profile.java_home),
        "PATH": path,
    }


def _version(value: Any) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", str(value)))


def _runtime_version(value: Any) -> int:
    # CoreSimulator encodes major.minor.patch as 0xMMMMmmpp.
    major, minor, patch = (*_version(value), 0, 0, 0)[:3]
    return (major << 16) | (minor << 8) | patch


def _runtime_bound(device_type: Mapping[str, Any], key: str, default: int) -> int:
    value = device_type.get(key)
    if isinstance(value, int):
        return value
    value = device_type.get(f"{key}String")
    return _runtime_version(value) if value else default


def _ios(held: Lease, run: Callable[..., Any]) -> str:
    name = f"autop-ios-{held.slot}"
    devices = json.loads(
        _run(run, ["xcrun", "simctl", "list", "devices", "-j"]).stdout
    ).get("devices", {})
    for group in devices.values() if isinstance(devices, dict) else ():
        for device in group if isinstance(group, list) else ():
            if device.get("name") == name and device.get("isAvailable", True):
                udid = str(device["udid"])
                if device.get("state") != "Shutdown":
                    _run(run, ["xcrun", "simctl", "shutdown", udid])
                _run(run, ["xcrun", "simctl", "erase", udid])
                return udid

    types = json.loads(
        _run(run, ["xcrun", "simctl", "list", "devicetypes", "-j"]).stdout
    ).get("devicetypes", [])
    iphones = [
        item
        for item in types
        if isinstance(item, dict)
        and "iPhone" in str(item.get("name", ""))
        and item.get("isAvailable", True)
        and item.get("identifier")
    ]
    runtimes = json.loads(
        _run(run, ["xcrun", "simctl", "list", "runtimes", "-j"]).stdout
    ).get("runtimes", [])
    ios = [
        item
        for item in runtimes
        if isinstance(item, dict)
        and item.get("isAvailable") is True
        and (
            item.get("platform") == "iOS" or ".iOS-" in str(item.get("identifier", ""))
        )
        and item.get("identifier")
    ]
    if not iphones or not ios:
        raise ValueError("no available iPhone device type or iOS runtime")
    pairs = (
        (device_type, runtime)
        for device_type in iphones
        for runtime in ios
        if _runtime_bound(device_type, "minRuntimeVersion", 0)
        <= _runtime_version(runtime.get("version") or runtime["identifier"])
        <= _runtime_bound(device_type, "maxRuntimeVersion", 0xFFFFFFFF)
    )
    pair = max(
        pairs,
        key=lambda pair: (
            _runtime_version(pair[1].get("version") or pair[1]["identifier"]),
            _version(pair[0].get("name")),
        ),
        default=None,
    )
    if pair is None:
        raise ValueError("no compatible iPhone device type and iOS runtime")
    device_type, runtime = pair
    udid = _run(
        run,
        [
            "xcrun",
            "simctl",
            "create",
            name,
            str(device_type["identifier"]),
            str(runtime["identifier"]),
        ],
    ).stdout.strip()
    if not udid:
        raise ValueError("simctl create returned no simulator id")
    return udid


def _android_image(profile: MobileProfile) -> str:
    abi = (
        "arm64-v8a" if platform.machine().lower() in {"arm64", "aarch64"} else "x86_64"
    )
    root = profile.android_home / "system-images"
    images = [
        path
        for path in root.glob(f"android-*/google_apis/{abi}")
        if path.is_dir() and path.parent.parent.name.removeprefix("android-").isdigit()
    ]
    api = (
        max(
            images,
            key=lambda path: int(path.parent.parent.name.removeprefix("android-")),
        ).parent.parent.name.removeprefix("android-")
        if images
        else ANDROID_API
    )
    return f"system-images;android-{api};google_apis;{abi}"


def _android_avd_home(env: Mapping[str, str]) -> pathlib.Path:
    configured = env.get("ANDROID_AVD_HOME")
    if configured:
        avd_home = pathlib.Path(configured).expanduser()
    elif env.get("ANDROID_EMULATOR_HOME"):
        avd_home = pathlib.Path(env["ANDROID_EMULATOR_HOME"]).expanduser() / "avd"
    elif env.get("ANDROID_USER_HOME"):
        avd_home = pathlib.Path(env["ANDROID_USER_HOME"]).expanduser() / "avd"
    elif env.get("ANDROID_SDK_HOME"):
        avd_home = pathlib.Path(env["ANDROID_SDK_HOME"]).expanduser() / ".android/avd"
    else:
        home = env.get("HOME") or pathlib.Path.home()
        avd_home = pathlib.Path(home).expanduser() / ".android/avd"
    return avd_home.resolve()


def _android_avd_dir(name: str, env: Mapping[str, str]) -> pathlib.Path:
    avd_home = _android_avd_home(env)

    ini = avd_home / f"{name}.ini"
    target = avd_home / f"{name}.avd"
    try:
        for line in ini.read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "path" and value.strip():
                target = pathlib.Path(value.strip()).expanduser()
                break
    except OSError:
        pass
    if not target.is_absolute() or target.name != f"{name}.avd":
        raise ValueError(f"unexpected Android virtual device path: {target}")
    return target


def _wipe_android_data(name: str, env: Mapping[str, str]) -> None:
    """Remove generated AVD state while preserving its reusable definition."""
    avd_dir = _android_avd_dir(name, env)
    if not avd_dir.is_dir():
        return
    for filename in (
        "cache.img",
        "cache.img.qcow2",
        "sdcard.img",
        "sdcard.img.qcow2",
        "userdata-qemu.img",
        "userdata-qemu.img.qcow2",
    ):
        (avd_dir / filename).unlink(missing_ok=True)
    snapshots = avd_dir / "snapshots"
    if snapshots.exists():
        shutil.rmtree(snapshots)


def _attached_android_serials(
    run: Callable[..., Any], env: Mapping[str, str]
) -> set[str]:
    result = _run(run, ["adb", "devices"], env=dict(env))
    return {line.split()[0] for line in result.stdout.splitlines()[1:] if line.split()}


def _android_owner(
    run: Callable[..., Any], serial: str, env: Mapping[str, str]
) -> str | None:
    if serial not in _attached_android_serials(run, env):
        return None
    result = _run(run, ["adb", "-s", serial, "emu", "avd", "name"], env=dict(env))
    names = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip() and line.strip() != "OK"
    ]
    if len(names) != 1:
        raise ValueError(f"could not determine Android virtual device on {serial}")
    return names[0]


def _stop_android(
    run: Callable[..., Any], serial: str, name: str, env: Mapping[str, str]
) -> None:
    owner = _android_owner(run, serial, env)
    if owner is None:
        return
    if owner != name:
        raise ValueError(
            f"{serial} belongs to Android virtual device {owner}, not {name}"
        )
    _run(run, ["adb", "-s", serial, "emu", "kill"], env=dict(env))
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while _android_owner(run, serial, env) == name:
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(["adb", "devices"], TIMEOUT_SECONDS)
        time.sleep(0.1)


def _android(
    held: Lease,
    profile: MobileProfile,
    run: Callable[..., Any],
    env: Mapping[str, str],
) -> str:
    name = f"autop-android-{held.slot}"
    serial = f"emulator-{5554 + 2 * (held.slot - 1)}"
    avds = _run(
        run, ["avdmanager", "list", "avd", "-c"], env=dict(env)
    ).stdout.splitlines()
    _stop_android(run, serial, name, env)
    if name not in {line.strip() for line in avds}:
        _run(
            run,
            [
                "avdmanager",
                "create",
                "avd",
                "-n",
                name,
                "-k",
                _android_image(profile),
                "-d",
                "pixel_7",
            ],
            input="no\n",
            env=dict(env),
        )
    else:
        _wipe_android_data(name, env)
    return name


def prepare(
    held: Lease,
    capabilities: Sequence[str],
    profile: MobileProfile,
    *,
    run: Callable[..., Any] = subprocess.run,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Create missing slot devices and return only successfully prepared vars."""
    process_env = os.environ if env is None else env
    prepared = {"AUTOP_DEVICE_SLOT": str(held.slot)}
    if "mobile-ios" in capabilities:
        try:
            prepared["AUTOP_IOS_SIMULATOR_UDID"] = _ios(held, run)
        except Exception as exc:  # noqa: BLE001 - one platform never fails the job
            log.warning(
                "mobile device slot %s: iOS preparation failed: %r", held.slot, exc
            )
    if "mobile-android" in capabilities:
        try:
            # Pin one location for avdmanager, reuse cleanup and the agent's emulator.
            avd_home = str(_android_avd_home(process_env))
            process_env = {**process_env, "ANDROID_AVD_HOME": avd_home}
            name = _android(held, profile, run, process_env)
            port = 5554 + 2 * (held.slot - 1)
            prepared.update(
                AUTOP_ANDROID_AVD=name,
                AUTOP_ANDROID_EMULATOR_PORT=str(port),
                ANDROID_SERIAL=f"emulator-{port}",
                ANDROID_AVD_HOME=avd_home,
            )
        except Exception as exc:  # noqa: BLE001 - one platform never fails the job
            log.warning(
                "mobile device slot %s: Android preparation failed: %r",
                held.slot,
                exc,
            )
    return prepared


def release(
    held: Lease,
    env: Mapping[str, str],
    *,
    run: Callable[..., Any] = subprocess.run,
    process_env: Mapping[str, str] | None = None,
) -> None:
    """Wipe prepared devices, logging cleanup failures, then release the slot."""
    commands: list[list[str]] = []
    udid = env.get("AUTOP_IOS_SIMULATOR_UDID")
    if udid:
        commands.extend(
            (["xcrun", "simctl", "shutdown", udid], ["xcrun", "simctl", "erase", udid])
        )
    try:
        for argv in commands:
            try:
                _run(
                    run,
                    argv,
                    env=dict(os.environ if process_env is None else process_env),
                )
            except Exception as exc:  # noqa: BLE001 - cleanup never changes outcome
                log.warning("mobile device cleanup failed for %s: %r", argv[0], exc)
        serial = env.get("ANDROID_SERIAL")
        name = env.get("AUTOP_ANDROID_AVD")
        if serial and name:
            try:
                _stop_android(
                    run,
                    serial,
                    name,
                    os.environ if process_env is None else process_env,
                )
            except Exception as exc:  # noqa: BLE001 - cleanup never changes outcome
                log.warning("mobile device cleanup failed for adb: %r", exc)
    finally:
        held.close()
