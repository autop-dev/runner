import json
import os
import subprocess
import sys

import pytest

from autop_runner.config import MobileProfile
from autop_runner.mobile import devices


@pytest.fixture(autouse=True)
def _isolated_host(monkeypatch, tmp_path):
    monkeypatch.setattr(devices.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("ANDROID_AVD_HOME", str(tmp_path / "avds"))


class Machine:
    def __init__(self):
        self.calls = []
        self.ios = {}
        self.ios_states = {}
        self.avds = set()
        self.android_running = set()
        self.android_owners = {}
        self.android_stop_polls = {}
        self.fail = set()
        self.ios_types = [
            {
                "name": "iPhone 15",
                "identifier": "iphone-15",
                "minRuntimeVersion": 1114112,
                "maxRuntimeVersion": 4294967295,
            },
            {
                "name": "iPhone 16",
                "identifier": "iphone-16",
                "minRuntimeVersion": 1179648,
                "maxRuntimeVersion": 4294967295,
            },
        ]
        self.ios_runtimes = [
            {
                "version": "17.5",
                "identifier": "ios-17",
                "platform": "iOS",
                "isAvailable": True,
            },
            {
                "version": "18.1",
                "identifier": "ios-18",
                "platform": "iOS",
                "isAvailable": True,
            },
        ]

    def run(self, argv, **kwargs):
        command = tuple(argv)
        self.calls.append((command, kwargs))
        if command in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        if command == ("xcrun", "simctl", "list", "devices", "-j"):
            body = {
                "devices": {
                    "runtime": [
                        {
                            "name": name,
                            "udid": udid,
                            "state": self.ios_states.get(name, "Shutdown"),
                            "isAvailable": True,
                        }
                        for name, udid in self.ios.items()
                    ]
                }
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
        if command == ("xcrun", "simctl", "list", "devicetypes", "-j"):
            body = {"devicetypes": self.ios_types}
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
        if command == ("xcrun", "simctl", "list", "runtimes", "-j"):
            body = {"runtimes": self.ios_runtimes}
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
        if command[:3] == ("xcrun", "simctl", "create"):
            udid = f"UDID-{command[3]}"
            self.ios[command[3]] = udid
            self.ios_states[command[3]] = "Shutdown"
            return subprocess.CompletedProcess(argv, 0, udid + "\n", "")
        if command[:3] == ("xcrun", "simctl", "shutdown"):
            name = next(name for name, udid in self.ios.items() if udid == command[3])
            if self.ios_states.get(name, "Shutdown") == "Shutdown":
                return subprocess.CompletedProcess(argv, 1, "", "already shutdown")
            self.ios_states[name] = "Shutdown"
        if command == ("avdmanager", "list", "avd", "-c"):
            return subprocess.CompletedProcess(
                argv, 0, "\n".join(sorted(self.avds)), ""
            )
        if command[:3] == ("avdmanager", "create", "avd"):
            self.avds.add(command[command.index("-n") + 1])
        if command == ("adb", "devices"):
            for serial, polls in list(self.android_stop_polls.items()):
                if polls > 0:
                    self.android_stop_polls[serial] = polls - 1
                else:
                    self.android_running.discard(serial)
                    del self.android_stop_polls[serial]
            lines = ["List of devices attached"]
            lines.extend(f"{serial}\tdevice" for serial in sorted(self.android_running))
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")
        if command[:2] == ("adb", "-s") and command[3:] == ("emu", "avd", "name"):
            owner = self.android_owners[command[2]]
            return subprocess.CompletedProcess(argv, 0, f"{owner}\nOK\n", "")
        if command[:2] == ("adb", "-s") and command[3:] == ("emu", "kill"):
            serial = command[2]
            if serial not in self.android_stop_polls:
                self.android_running.discard(serial)
        return subprocess.CompletedProcess(argv, 0, "", "")


def profile(tmp_path):
    sdk = tmp_path / "android"
    (sdk / "system-images/android-35/google_apis/x86_64").mkdir(
        parents=True, exist_ok=True
    )
    return MobileProfile(sdk, tmp_path / "java", "3.24.3")


def test_two_leases_get_distinct_slots_and_variables(tmp_path):
    machine = Machine()
    machine.ios = {"autop-ios-1": "U1", "autop-ios-2": "U2"}
    machine.avds = {"autop-android-1", "autop-android-2"}
    first = devices.lease(tmp_path, 2)
    second = devices.lease(tmp_path, 2)
    try:
        env1 = devices.prepare(
            first, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
        )
        env2 = devices.prepare(
            second, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
        )
        assert (first.slot, second.slot) == (1, 2)
        assert env1 == {
            "AUTOP_DEVICE_SLOT": "1",
            "AUTOP_IOS_SIMULATOR_UDID": "U1",
            "AUTOP_ANDROID_AVD": "autop-android-1",
            "AUTOP_ANDROID_EMULATOR_PORT": "5554",
            "ANDROID_SERIAL": "emulator-5554",
            "ANDROID_AVD_HOME": str(tmp_path / "avds"),
        }
        assert env2["AUTOP_IOS_SIMULATOR_UDID"] == "U2"
        assert env2["AUTOP_ANDROID_EMULATOR_PORT"] == "5556"
        assert env2["ANDROID_SERIAL"] == "emulator-5556"
    finally:
        first.close()
        second.close()


def test_devices_created_once_then_reused(tmp_path):
    machine = Machine()
    first = devices.lease(tmp_path, 1)
    env = devices.prepare(
        first, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
    )
    machine.ios_states["autop-ios-1"] = "Booted"
    machine.android_running = {"emulator-5554"}
    machine.android_owners = {"emulator-5554": "autop-android-1"}
    devices.release(first, env, run=machine.run)
    second = devices.lease(tmp_path, 1)
    try:
        reused = devices.prepare(
            second, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
        )
    finally:
        second.close()
    creates = [call for call, _ in machine.calls if "create" in call]
    cleanup = [
        call
        for call, _ in machine.calls
        if call[:3] in {("xcrun", "simctl", "shutdown"), ("xcrun", "simctl", "erase")}
        or call[3:] == ("emu", "kill")
    ]
    assert creates == [
        ("xcrun", "simctl", "create", "autop-ios-1", "iphone-16", "ios-18"),
        (
            "avdmanager",
            "create",
            "avd",
            "-n",
            "autop-android-1",
            "-k",
            "system-images;android-35;google_apis;x86_64",
            "-d",
            "pixel_7",
        ),
    ]
    assert cleanup == [
        ("xcrun", "simctl", "shutdown", env["AUTOP_IOS_SIMULATOR_UDID"]),
        ("xcrun", "simctl", "erase", env["AUTOP_IOS_SIMULATOR_UDID"]),
        ("adb", "-s", "emulator-5554", "emu", "kill"),
        ("xcrun", "simctl", "erase", env["AUTOP_IOS_SIMULATOR_UDID"]),
    ]
    assert reused["AUTOP_IOS_SIMULATOR_UDID"] == env["AUTOP_IOS_SIMULATOR_UDID"]


@pytest.mark.parametrize("bounds_format", ["numeric", "string"])
@pytest.mark.parametrize(
    ("minimum", "maximum", "versions", "expected"),
    [
        ("18.2.0", "65535.255.255", ["17.5", "18.1"], ("iphone-15", "ios-18.1")),
        ("17.0.0", "18.0.0", ["17.5", "18.1"], ("iphone-15", "ios-18.1")),
        ("18.1.0", "18.1.0", ["18.1"], ("iphone-16", "ios-18.1")),
        ("18.1.1", "18.1.2", ["18.1", "18.1.1"], ("iphone-16", "ios-18.1.1")),
        ("18.1.0", "18.1.1", ["18.1.1", "18.1.2"], ("iphone-15", "ios-18.1.2")),
    ],
    ids=["minimum", "maximum", "inclusive", "patch-minimum", "patch-maximum"],
)
def test_ios_creates_newest_compatible_pair(
    tmp_path, bounds_format, minimum, maximum, versions, expected
):
    machine = Machine()
    device_type = machine.ios_types[1]
    for key, version in [
        ("minRuntimeVersion", minimum),
        ("maxRuntimeVersion", maximum),
    ]:
        if bounds_format == "numeric":
            major, minor, patch = map(int, version.split("."))
            device_type[key] = major * 65536 + minor * 256 + patch
        else:
            del device_type[key]
            device_type[f"{key}String"] = version
    machine.ios_runtimes = [
        {
            "version": version,
            "identifier": f"ios-{version}",
            "platform": "iOS",
            "isAvailable": True,
        }
        for version in reversed(versions)
    ]
    # Neither unavailable runtimes nor another platform may win selection.
    machine.ios_runtimes.extend(
        [
            {
                "version": "99.0",
                "identifier": "ios-unavailable",
                "platform": "iOS",
                "isAvailable": False,
            },
            {
                "version": "99.0",
                "identifier": "tvos-99",
                "platform": "tvOS",
                "isAvailable": True,
            },
        ]
    )
    machine.ios_types.reverse()
    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held, ("mobile-ios",), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()

    assert prepared["AUTOP_IOS_SIMULATOR_UDID"] == "UDID-autop-ios-1"
    assert [call for call, _ in machine.calls if "create" in call] == [
        ("xcrun", "simctl", "create", "autop-ios-1", *expected)
    ]


def test_ios_falls_back_to_older_compatible_runtime(tmp_path):
    machine = Machine()
    machine.ios_types = [machine.ios_types[0]]
    machine.ios_types[0]["maxRuntimeVersion"] = 1115392  # 17.5.0
    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held, ("mobile-ios",), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()

    assert prepared["AUTOP_IOS_SIMULATOR_UDID"] == "UDID-autop-ios-1"
    assert [call for call, _ in machine.calls if "create" in call] == [
        ("xcrun", "simctl", "create", "autop-ios-1", "iphone-15", "ios-17")
    ]


def test_no_compatible_ios_pair_preserves_android(tmp_path, caplog):
    machine = Machine()
    machine.ios_types = [machine.ios_types[1]]
    machine.ios_runtimes = [machine.ios_runtimes[0]]
    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()

    assert "AUTOP_IOS_SIMULATOR_UDID" not in prepared
    assert prepared["AUTOP_ANDROID_AVD"] == "autop-android-1"
    assert "no compatible iPhone device type and iOS runtime" in caplog.text
    assert all(call[:3] != ("xcrun", "simctl", "create") for call, _ in machine.calls)


@pytest.mark.parametrize("command", ["shutdown", "erase"])
def test_ios_reuse_requires_successful_reset(tmp_path, caplog, command):
    machine = Machine()
    machine.ios = {"autop-ios-1": "U1"}
    machine.ios_states = {"autop-ios-1": "Booted"}
    machine.fail = {("xcrun", "simctl", command, "U1")}
    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held, ("mobile-ios",), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()

    assert prepared == {"AUTOP_DEVICE_SLOT": "1"}
    assert "iOS preparation failed" in caplog.text


@pytest.mark.parametrize(
    ("key", "suffix"),
    [
        ("ANDROID_AVD_HOME", ""),
        ("ANDROID_EMULATOR_HOME", "avd"),
        ("ANDROID_USER_HOME", "avd"),
        ("ANDROID_SDK_HOME", ".android/avd"),
        ("HOME", ".android/avd"),
    ],
)
def test_android_userdata_and_snapshots_wiped_before_reuse(tmp_path, key, suffix):
    machine = Machine()
    machine.avds = {"autop-android-1"}
    # Lower-priority overrides must not redirect cleanup away from the emulator.
    keys = [
        "ANDROID_AVD_HOME",
        "ANDROID_EMULATOR_HOME",
        "ANDROID_USER_HOME",
        "ANDROID_SDK_HOME",
        "HOME",
    ]
    process_env = {name: str(tmp_path / name) for name in keys[keys.index(key) :]}
    avd_home = tmp_path / key / suffix
    avd = avd_home / "autop-android-1.avd"
    snapshots = avd / "snapshots"
    snapshots.mkdir(parents=True)

    first = devices.lease(tmp_path, 1)
    try:
        devices.prepare(
            first,
            ("mobile-android",),
            profile(tmp_path),
            run=machine.run,
            env=process_env,
        )
    finally:
        first.close()

    userdata = avd / "userdata-qemu.img"
    userdata.write_text("first job's installed app and data")
    snapshots.mkdir(parents=True)
    (snapshots / "default_boot").write_text("first job's snapshot")

    second = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            second,
            ("mobile-android",),
            profile(tmp_path),
            run=machine.run,
            env=process_env,
        )
    finally:
        second.close()

    assert prepared["AUTOP_ANDROID_AVD"] == "autop-android-1"
    assert prepared["ANDROID_AVD_HOME"] == str(avd_home)
    assert all(
        kwargs["env"]["ANDROID_AVD_HOME"] == str(avd_home)
        for _, kwargs in machine.calls
    )
    assert not userdata.exists()
    assert not snapshots.exists()
    assert all("create" not in call for call, _ in machine.calls)


def test_android_crash_recovery_stops_survivor_before_wiping(tmp_path):
    machine = Machine()
    machine.avds = {"autop-android-1"}
    machine.android_running = {"emulator-5554"}
    machine.android_owners = {"emulator-5554": "autop-android-1"}
    machine.android_stop_polls = {"emulator-5554": 2}
    avd_home = tmp_path / "avds"
    avd = avd_home / "autop-android-1.avd"
    snapshots = avd / "snapshots"
    snapshots.mkdir(parents=True)
    userdata = avd / "userdata-qemu.img"
    userdata.write_text("previous job's installed app and data")
    (snapshots / "default_boot").write_text("previous job's snapshot")

    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held,
            ("mobile-android",),
            profile(tmp_path),
            run=machine.run,
            env={"ANDROID_AVD_HOME": str(avd_home)},
        )
    finally:
        held.close()

    adb_calls = [call for call, _ in machine.calls if call[0] == "adb"]
    assert adb_calls == [
        ("adb", "devices"),
        ("adb", "-s", "emulator-5554", "emu", "avd", "name"),
        ("adb", "-s", "emulator-5554", "emu", "kill"),
        ("adb", "devices"),
        ("adb", "-s", "emulator-5554", "emu", "avd", "name"),
        ("adb", "devices"),
    ]
    assert prepared["ANDROID_SERIAL"] == "emulator-5554"
    assert "emulator-5554" not in machine.android_running
    assert not userdata.exists()
    assert not snapshots.exists()


@pytest.mark.parametrize("avd_exists", [False, True])
def test_occupied_android_port_disables_first_use_and_reuse(
    tmp_path, caplog, avd_exists
):
    machine = Machine()
    if avd_exists:
        machine.avds = {"autop-android-1"}
    machine.android_running = {"emulator-5554"}
    machine.android_owners = {"emulator-5554": "someones-avd"}

    held = devices.lease(tmp_path, 1)
    try:
        prepared = devices.prepare(
            held, ("mobile-android",), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()

    assert prepared == {"AUTOP_DEVICE_SLOT": "1"}
    assert "belongs to Android virtual device someones-avd" in caplog.text
    assert all(call[3:] != ("emu", "kill") for call, _ in machine.calls)
    assert all("create" not in call for call, _ in machine.calls)


def test_release_does_not_kill_new_owner_of_android_port(tmp_path, caplog):
    machine = Machine()
    held = devices.lease(tmp_path, 1)
    prepared = devices.prepare(
        held, ("mobile-android",), profile(tmp_path), run=machine.run
    )
    machine.android_running = {"emulator-5554"}
    machine.android_owners = {"emulator-5554": "someones-avd"}

    devices.release(held, prepared, run=machine.run)

    assert "belongs to Android virtual device someones-avd" in caplog.text
    assert all(call[3:] != ("emu", "kill") for call, _ in machine.calls)
    assert "emulator-5554" in machine.android_running


@pytest.mark.parametrize(
    ("capability", "present", "absent", "forbidden"),
    [
        ("mobile-android", "AUTOP_ANDROID_AVD", "AUTOP_IOS_SIMULATOR_UDID", "xcrun"),
        ("mobile-ios", "AUTOP_IOS_SIMULATOR_UDID", "AUTOP_ANDROID_AVD", "avdmanager"),
    ],
)
def test_single_capability_exports_only_its_platform(
    tmp_path, capability, present, absent, forbidden
):
    machine = Machine()
    held = devices.lease(tmp_path, 1)
    try:
        env = devices.prepare(held, (capability,), profile(tmp_path), run=machine.run)
    finally:
        held.close()
    assert present in env and absent not in env
    assert all(call[0] != forbidden for call, _ in machine.calls)


def test_creation_failure_drops_platform_variables(tmp_path, caplog):
    machine = Machine()
    machine.fail = {
        ("xcrun", "simctl", "create", "autop-ios-1", "iphone-16", "ios-18"),
        (
            "avdmanager",
            "create",
            "avd",
            "-n",
            "autop-android-1",
            "-k",
            "system-images;android-35;google_apis;x86_64",
            "-d",
            "pixel_7",
        ),
    }
    held = devices.lease(tmp_path, 1)
    try:
        env = devices.prepare(
            held, ("mobile-ios", "mobile-android"), profile(tmp_path), run=machine.run
        )
    finally:
        held.close()
    assert env == {"AUTOP_DEVICE_SLOT": "1"}
    assert "iOS preparation failed" in caplog.text
    assert "Android preparation failed" in caplog.text


def test_lock_released_when_holder_process_dies(tmp_path):
    script = """
import os
import pathlib
import sys
from autop_runner.mobile import devices

devices.lease(pathlib.Path(sys.argv[1]), 1)
os._exit(0)
"""
    died = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=dict(os.environ),
        check=False,
    )
    assert died.returncode == 0
    restarted = devices.lease(tmp_path, 1)
    try:
        assert restarted.slot == 1
    finally:
        restarted.close()
