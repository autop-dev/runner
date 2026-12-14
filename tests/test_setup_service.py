import os
import pathlib
import plistlib
import re
import shlex
import shutil
import subprocess

import pytest

from autop_runner.setup import service
from autop_runner.setup.layout import layout


def test_launchd_plist_is_valid_and_declares_direct_host(tmp_path):
    spot = layout("direct-host", root=tmp_path / ".autop")
    text = service.launchd_plist(
        spot,
        autop=tmp_path / "bin" / "autop",
        url="https://api.autop.test",
        home=tmp_path,
    )
    parsed = plistlib.loads(text.encode())
    assert parsed["Label"] == service.LAUNCHD_LABEL
    assert parsed["ProgramArguments"][:3] == [
        str(tmp_path / "bin" / "autop"),
        "runner",
        "run",
    ]
    assert parsed["EnvironmentVariables"]["AUTOP_EXECUTION"] == "direct-host"
    assert parsed["EnvironmentVariables"]["AUTOP_URL"] == "https://api.autop.test"
    assert parsed["RunAtLoad"] is True


def test_systemd_unit_names_the_binary_and_the_config(tmp_path):
    spot = layout("direct-host", root=tmp_path / ".autop")
    text = service.systemd_unit(
        spot, autop=tmp_path / "bin" / "autop", url="https://api.autop.test"
    )
    assert f"ExecStart={tmp_path / 'bin' / 'autop'} runner run" in text
    assert 'Environment="AUTOP_EXECUTION=direct-host"' in text
    assert "KillSignal=SIGTERM" in text
    assert "TimeoutStopSec=3900" in text  # 65 minutes, as the container's grace period


def test_the_launchd_path_is_a_real_home_because_launchd_expands_nothing(tmp_path):
    """launchd does not expand variables in EnvironmentVariables, so a literal
    `$HOME` made the first PATH element dead — and ~/.local/bin is exactly where
    the installer puts the agent CLIs."""
    spot = layout("direct-host", root=tmp_path / ".autop")
    text = service.launchd_plist(
        spot,
        autop=tmp_path / "bin" / "autop",
        url="https://api.autop.test",
        home=tmp_path,
    )
    path = plistlib.loads(text.encode())["EnvironmentVariables"]["PATH"]
    assert path.split(":")[0] == str(tmp_path / ".local" / "bin")
    assert "$" not in path


def test_both_units_pass_the_config_on_argv_and_set_no_dead_variable(tmp_path):
    """Nothing reads AUTOP_CONFIG; the config path has to be in the argv the
    unit execs, not in an environment variable no code looks at."""
    spot = layout("direct-host", root=tmp_path / ".autop")
    autop = tmp_path / "bin" / "autop"
    plist = service.launchd_plist(
        spot, autop=autop, url="https://api.autop.test", home=tmp_path
    )
    assert plistlib.loads(plist.encode())["ProgramArguments"] == [
        str(autop),
        "runner",
        "run",
        "--config",
        str(spot.config),
    ]
    unit = service.systemd_unit(spot, autop=autop, url="https://api.autop.test")
    assert f"ExecStart={autop} runner run --config {spot.config}" in unit
    for text in (plist, unit):
        assert "AUTOP_CONFIG" not in text


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_install_writes_the_unit_and_loads_it(tmp_path, system):
    spot = layout("direct-host", root=tmp_path / ".autop")
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")

    path = service.install(
        spot,
        autop=tmp_path / "bin" / "autop",
        url="https://api.autop.test",
        system=system,
        home=tmp_path,
        run=run,
    )
    assert path.exists()
    loader = "launchctl" if system == "Darwin" else "systemctl"
    assert any(loader in argv[0] for argv in calls)


def test_boot_notes_never_promise_what_the_installer_cannot_do():
    container_mac = service.boot_notes("Darwin", mode="container")
    assert any("Colima" in note or "Docker Desktop" in note for note in container_mac)
    container_linux = service.boot_notes("Linux", mode="container")
    assert any("systemctl enable docker" in note for note in container_linux)
    host_linux = service.boot_notes("Linux", mode="direct-host")
    assert any("enable-linger" in note for note in host_linux)


def test_helper_plist_is_valid_and_runs_the_helper(tmp_path):
    autop = tmp_path / "bin" / "autop"
    text = service.helper_plist(
        autop=autop, home=tmp_path / "autop", user_home=tmp_path
    )
    parsed = plistlib.loads(text.encode())
    assert parsed["Label"] == service.HELPER_LABEL == "dev.autop.helper"
    assert parsed["ProgramArguments"] == [
        str(autop),
        "runner",
        "helper",
        "--home",
        str(tmp_path / "autop"),
    ]
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] is True
    assert parsed["ThrottleInterval"] == 60
    assert parsed["ProcessType"] == "Background"
    log = str(tmp_path / "Library" / "Logs" / "autop-helper.log")
    assert parsed["StandardOutPath"] == parsed["StandardErrorPath"] == log
    assert service.helper_log("Darwin", tmp_path) == log
    path = parsed["EnvironmentVariables"]["PATH"]
    assert path.split(":")[0] == str(tmp_path / ".local" / "bin")
    assert "$" not in path
    assert "sudo" not in text
    plutil = shutil.which("plutil")
    if plutil:
        rendered = tmp_path / "dev.autop.helper.plist"
        rendered.write_text(text)
        done = subprocess.run(
            [plutil, "-lint", str(rendered)], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stdout + done.stderr


# The directives `helper_unit` may use, by section (systemd.unit(5),
# systemd.service(5), systemd.exec(5)): a typo or a misplaced key fails here.
_UNIT_KEYS = {
    "Unit": {"Description", "Documentation"},
    "Service": {
        "Type",
        "Environment",
        "ExecStart",
        "Restart",
        "RestartSec",
        "NoNewPrivileges",
    },
    "Install": {"WantedBy"},
}


def _parse_unit(text: str) -> dict[str, dict[str, str]]:
    """systemd.syntax(7): every line blank, a `#`/`;` comment, a `[Section]`
    header, or `Key=value` inside a section; no key twice in this unit."""
    sections: dict[str, dict[str, str]] = {}
    current = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped[0] in "#;":
            continue
        assert not line.endswith("\\"), f"line {number}: continuation"
        if header := re.fullmatch(r"\[([A-Za-z]+)\]", stripped):
            current = header.group(1)
            assert current not in sections, f"line {number}: [{current}] twice"
            sections[current] = {}
            continue
        entry = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)=(.*)", line)
        assert entry and current is not None, f"line {number}: {line!r}"
        key, value = entry.groups()
        assert key not in sections[current], f"line {number}: {key} twice"
        sections[current][key] = value
    return sections


def _exec_argv(value: str) -> list[str]:
    """An `ExecStart=` value as systemd splits it: quoted words, with `%%` and
    `$$` read as a literal `%` and `$` (systemd.service(5) "Command lines");
    no specifier may expand inside the paths."""
    assert "%" not in value.replace("%%", ""), "unescaped %"
    words = shlex.split(value, posix=True)
    return [w.replace("%%", "%").replace("$$", "$") for w in words]


@pytest.mark.parametrize("home_name", ["autop", "my 100% $HOME"])
def test_helper_unit_parses_and_runs_the_helper_on_the_home(tmp_path, home_name):
    autop = tmp_path / "bin" / "autop"
    home = tmp_path / home_name
    text = service.helper_unit(autop=autop, home=home)
    unit = _parse_unit(text)
    assert list(unit) == ["Unit", "Service", "Install"]
    for section, keys in unit.items():
        assert set(keys) <= _UNIT_KEYS[section], section
    service_ = unit["Service"]
    assert _exec_argv(service_["ExecStart"]) == [
        str(autop),
        "runner",
        "helper",
        "--home",
        str(home),  # a space stays one word; specifiers stay literal
    ]
    assert service_["Type"] == "simple"
    assert service_["Restart"] == "always"
    assert service_["RestartSec"] == "15"
    assert service_["NoNewPrivileges"] == "true"
    # `%h` is the one specifier meant to expand: the user's home.
    assert shlex.split(service_["Environment"]) == [
        "PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin"
    ]
    assert unit["Install"] == {"WantedBy": "default.target"}
    assert "sudo" not in text
    assert service.helper_log("Linux", tmp_path) == "journalctl --user -u autop-helper"
    analyze = shutil.which("systemd-analyze")
    if analyze and home_name == "autop":
        autop.parent.mkdir(parents=True)
        autop.write_text("#!/bin/sh\n")
        autop.chmod(0o755)
        rendered = tmp_path / service.HELPER_UNIT
        rendered.write_text(text)
        done = subprocess.run(
            [analyze, "--user", "verify", str(rendered)],
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize(
    "docker",
    ["/snap/bin/docker", "{home}/.docker/bin/docker", "/opt/my 100% $docker/docker"],
)
def test_the_helper_path_leads_with_the_docker_setup_resolved(tmp_path, system, docker):
    """A `docker` on no fixed list (`/snap/bin`, Docker Desktop's
    `~/.docker/bin`) is the one the helper's restarts run."""
    docker = pathlib.Path(docker.format(home=tmp_path))
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")

    path = service.install_helper(
        autop=tmp_path / "bin" / "autop",
        home=tmp_path / "autop",
        system=system,
        user_home=tmp_path,
        docker=docker,
        run=run,
    )
    text = path.read_text()
    if system == "Darwin":
        dirs = plistlib.loads(text.encode())["EnvironmentVariables"]["PATH"]
        assert dirs.split(":") == [
            str(docker.parent),
            str(tmp_path / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    else:
        env = _parse_unit(text)["Service"]["Environment"]
        (assignment,) = shlex.split(env)
        dirs = assignment.removeprefix("PATH=").replace("%%", "%")
        assert "%" not in assignment.replace("%%", "").replace("%h", "")
        assert dirs.split(":") == [
            str(docker.parent),
            "%h/.local/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
    assert all(argv[0] != "sudo" for argv in calls)


def _helper_dirs(system: str, user_home: pathlib.Path, docker) -> list[str]:
    """The helper's `PATH` entries, `%h` written out as systemd would."""
    if system == "Darwin":
        text = service.helper_plist(
            autop=user_home / "autop",
            home=user_home,
            user_home=user_home,
            docker=docker,
        )
        dirs = plistlib.loads(text.encode())["EnvironmentVariables"]["PATH"]
    else:
        text = service.helper_unit(
            autop=user_home / "autop",
            home=user_home,
            docker=docker,
            user_home=user_home,
        )
        (assignment,) = shlex.split(_parse_unit(text)["Service"]["Environment"])
        dirs = assignment.removeprefix("PATH=").replace("%h", str(user_home))
    return dirs.split(":")


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_a_docker_already_on_the_helper_path_is_promoted_ahead_of_competitors(
    tmp_path, system
):
    """Setup resolved `docker` in a listed directory while every other listed
    directory holds a competing `docker`: the helper's `PATH` still finds the
    one setup ran, whatever position its directory had, listed once."""
    base = _helper_dirs(system, tmp_path, None)
    root = tmp_path / "root"
    for d in base:
        found = root / d.lstrip("/") / "docker"
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_text("#!/bin/sh\n")
        found.chmod(0o755)
    for listed in base:
        dirs = _helper_dirs(system, tmp_path, pathlib.Path(listed) / "docker")
        assert dirs[0] == listed
        assert sorted(dirs) == sorted(base)
        search = os.pathsep.join(str(root / d.lstrip("/")) for d in dirs)
        assert shutil.which("docker", path=search) == str(
            root / listed.lstrip("/") / "docker"
        )


def test_a_docker_not_found_or_first_on_the_helper_path_changes_nothing(tmp_path):
    base = service.helper_unit(autop=tmp_path / "autop", home=tmp_path)
    assert (
        service.helper_unit(autop=tmp_path / "autop", home=tmp_path, docker=None)
        == base
    )
    plist = service.helper_plist(
        autop=tmp_path / "autop", home=tmp_path, user_home=tmp_path
    )
    assert plist == service.helper_plist(
        autop=tmp_path / "autop",
        home=tmp_path,
        user_home=tmp_path,
        docker=tmp_path / ".local" / "bin" / "docker",
    )


def test_the_unit_parser_refuses_what_systemd_would_not_read():
    for bad in (
        "Description=before any section\n",
        "[Unit]\nDescription x\n",
        "[Unit]\nDescription=a\nDescription=b\n",
        "[Unit]\n[Unit]\n",
    ):
        with pytest.raises(AssertionError):
            _parse_unit(bad)
    with pytest.raises(AssertionError):
        _exec_argv('"/bin/autop" --home "/a/100% b"')


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_install_helper_bootstraps_or_enables_the_unit(tmp_path, system):
    calls: list[list[str]] = []
    logs = tmp_path / "Library" / "Logs"
    logs_at_bootstrap: list[bool] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if "bootstrap" in argv:
            logs_at_bootstrap.append(logs.is_dir())
        return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")

    path = service.install_helper(
        autop=tmp_path / "bin" / "autop",
        home=tmp_path / "autop",
        system=system,
        user_home=tmp_path,
        run=run,
    )
    assert path.exists()
    if system == "Darwin":
        assert path == tmp_path / "Library" / "LaunchAgents" / "dev.autop.helper.plist"
        assert calls == [
            ["id", "-u"],
            ["launchctl", "bootout", "gui/501/dev.autop.helper"],
            ["launchctl", "bootstrap", "gui/501", str(path)],
        ]
        # launchd cannot open the log, so cannot start the job, without it.
        assert logs_at_bootstrap == [True]
    else:
        assert not logs.exists()
        assert (
            path == tmp_path / ".config" / "systemd" / "user" / "autop-helper.service"
        )
        assert calls == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "autop-helper.service"],
        ]
    assert all(argv[0] != "sudo" for argv in calls)


@pytest.mark.parametrize(
    ("system", "failing"),
    [("Darwin", "bootstrap"), ("Linux", "daemon-reload"), ("Linux", "enable")],
)
def test_install_helper_raises_when_the_supervisor_does_not_take_the_unit(
    tmp_path, monkeypatch, system, failing
):
    monkeypatch.setattr(service, "BOOTSTRAP_RETRY_SECONDS", 0)

    def run(argv, **kwargs):
        if failing in argv:
            err = "Bootstrap failed: 5: Input/output error\n"
            return subprocess.CompletedProcess(argv, 5, stdout="", stderr=err)
        return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")

    with pytest.raises(service.SupervisorFailed, match="Input/output error"):
        service.install_helper(
            autop=tmp_path / "bin" / "autop",
            home=tmp_path / "autop",
            system=system,
            user_home=tmp_path,
            run=run,
        )


def test_bootstrap_retries_while_launchd_finishes_the_bootout(tmp_path, monkeypatch):
    """An upgrade reloads a running helper: launchd answers 5 until the
    bootout completes, then takes the job."""
    monkeypatch.setattr(service, "BOOTSTRAP_RETRY_SECONDS", 0)
    answers = iter((5, 5, 0))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if "bootstrap" in argv:
            code = next(answers)
            err = "Bootstrap failed: 5: Input/output error\n" if code else ""
            return subprocess.CompletedProcess(argv, code, stdout="", stderr=err)
        return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")

    path = service.install_helper(
        autop=tmp_path / "bin" / "autop",
        home=tmp_path / "autop",
        system="Darwin",
        user_home=tmp_path,
        run=run,
    )
    assert path.exists()
    assert sum("bootstrap" in argv for argv in calls) == 3


def test_a_failed_bootout_is_not_a_failure(tmp_path):
    """Nothing loaded yet is the first install's normal case."""

    def run(argv, **kwargs):
        code = 3 if "bootout" in argv else 0
        return subprocess.CompletedProcess(argv, code, stdout="501\n", stderr="")

    path = service.install_helper(
        autop=tmp_path / "bin" / "autop",
        home=tmp_path / "autop",
        system="Darwin",
        user_home=tmp_path,
        run=run,
    )
    assert path.exists()


LAUNCHD_RUNNING = (
    "gui/501/dev.autop.runner = {\n\tactive count = 1\n\tstate = running\n"
)
LAUNCHD_IDLE = (
    "gui/501/dev.autop.runner = {\n\tactive count = 0\n\tstate = not running\n"
)


@pytest.mark.parametrize(
    ("system", "answer", "stopped"),
    [
        ("Linux", (3, "inactive\n"), True),
        ("Linux", (3, "failed\n"), True),
        ("Linux", (0, "active\n"), False),
        ("Linux", (0, "deactivating\n"), False),
        ("Linux", (1, ""), False),  # no user bus: unreadable is not stopped
        ("Linux", OSError("systemctl"), False),
        ("Darwin", (113, ""), True),  # booted out
        ("Darwin", (0, LAUNCHD_IDLE), True),  # drained with kill SIGTERM
        ("Darwin", (0, LAUNCHD_RUNNING), False),
        ("Darwin", (0, ""), False),
        ("Darwin", (5, ""), False),
        ("Darwin", OSError("launchctl"), False),
    ],
)
def test_stopped_fails_closed_on_the_supervisors_answer(
    tmp_path, system, answer, stopped
):
    """A direct-host package is only replaced once the supervisor says no
    runner process is alive; any other answer keeps it in place."""
    unit = service._unit(system, tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("")
    asked: list[list[str]] = []

    def run(argv, **kwargs):
        if argv == ["id", "-u"]:
            return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")
        asked.append(list(argv))
        if isinstance(answer, OSError):
            raise answer
        code, out = answer
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    assert service.stopped(system, home=tmp_path, state=tmp_path, run=run) is stopped
    assert asked == [
        ["launchctl", "print", "gui/501/dev.autop.runner"]
        if system == "Darwin"
        else ["systemctl", "--user", "is-active", "autop-runner.service"]
    ]


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_stopped_without_a_unit_asks_nothing(tmp_path, system):
    def run(argv, **kwargs):
        raise AssertionError(argv)

    assert service.stopped(system, home=tmp_path, state=tmp_path, run=run) is True


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize(
    ("recorded", "alive", "stopped"),
    [
        ("4242", True, False),  # started by hand, no unit: still running
        ("4242", False, True),  # crashed: the pid left behind is no process
        ("not a pid", False, False),  # unreadable: not proof it drained
        ("0", False, False),
    ],
)
def test_stopped_reads_the_pid_an_unmanaged_runner_records(
    tmp_path, system, recorded, alive, stopped
):
    """A runner started with `autop runner run` has no unit to ask: the pid it
    records while it runs is the evidence, read before (and without) any
    supervisor."""
    (tmp_path / service.PID_FILE_NAME).write_text(recorded)
    asked: list[int] = []

    def run(argv, **kwargs):
        raise AssertionError(argv)

    def is_alive(pid):
        asked.append(pid)
        return alive

    assert (
        service.stopped(system, home=tmp_path, state=tmp_path, run=run, alive=is_alive)
        is stopped
    )
    assert asked == ([4242] if recorded == "4242" else [])


def test_a_live_unmanaged_pid_wins_over_a_stopped_unit(tmp_path):
    unit = service._unit("Linux", tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("")
    (tmp_path / service.PID_FILE_NAME).write_text("4242")

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")

    assert (
        service.stopped(
            "Linux", home=tmp_path, state=tmp_path, run=run, alive=lambda _pid: True
        )
        is False
    )


@pytest.mark.parametrize(
    ("system", "answer", "expected"),
    [
        ("Darwin", (0, LAUNCHD_RUNNING), "process running"),
        ("Darwin", (0, LAUNCHD_IDLE), "launchctl kickstart gui/$(id -u)/dev.autop"),
        ("Darwin", (113, ""), "launchctl bootstrap gui/$(id -u) "),
        ("Darwin", (5, ""), "process unknown"),
        ("Darwin", OSError("launchctl"), "process unknown"),
        ("Linux", (0, "active\n"), "process running"),
        ("Linux", (3, "inactive\n"), "systemctl --user start autop-runner"),
        ("Linux", (0, "deactivating\n"), "process unknown"),
    ],
)
def test_process_line_names_the_state_and_the_start_command(
    tmp_path, system, answer, expected
):
    """A stray SIGTERM drains the runner, exits 0 and is not restarted: status
    must report it stopped, and never claim more than the supervisor said."""
    unit = service._unit(system, tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("")

    def run(argv, **kwargs):
        if argv == ["id", "-u"]:
            return subprocess.CompletedProcess(argv, 0, stdout="501\n", stderr="")
        if isinstance(answer, OSError):
            raise answer
        code, out = answer
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    line = service.process_line(system, home=tmp_path, state=tmp_path, run=run)
    assert expected in line
    assert ("STOPPED" in line) is (not expected.startswith("process"))


@pytest.mark.parametrize(
    ("recorded", "alive", "expected"),
    [
        ("4242", True, "process running (pid 4242)"),
        ("4242", False, "AUTOP_EXECUTION=direct-host autop runner run"),
        ("not a pid", False, "process unknown"),
        ("0", False, "process unknown"),
    ],
)
def test_process_line_reads_the_recorded_pid(tmp_path, recorded, alive, expected):
    (tmp_path / service.PID_FILE_NAME).write_text(recorded)

    def run(argv, **kwargs):
        raise AssertionError(argv)

    assert expected in service.process_line(
        "Darwin", home=tmp_path, state=tmp_path, run=run, alive=lambda _pid: alive
    )


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize(
    "recorded", [b"\xff", b"999999999999999999999999999999"], ids=["utf8", "overflow"]
)
def test_unusable_pid_is_unknown_and_blocks_upgrade(
    tmp_path, monkeypatch, system, recorded
):
    pid_file = tmp_path / service.PID_FILE_NAME
    pid_file.write_bytes(recorded)

    def kill(pid, signal):
        assert recorded != b"\xff", "Invalid UTF-8 must not reach the process probe"
        assert pid == int(recorded) and signal == 0
        raise OverflowError("Python int too large to convert to C long")

    def run(argv, **kwargs):
        raise AssertionError(
            f"An unusable pid must not fall back to the supervisor: {argv}"
        )

    monkeypatch.setattr(service.os, "kill", kill)
    assert service.process_line(system, home=tmp_path, state=tmp_path, run=run) == (
        f"process unknown (no usable pid in {pid_file})"
    )
    assert service.stopped(system, home=tmp_path, state=tmp_path, run=run) is False
