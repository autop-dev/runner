import subprocess

from autop_runner.setup import preflight


class FakeRun:
    """Records argv and answers from a scripted table."""

    def __init__(self, table: dict[str, tuple[int, str]]):
        self.table = table
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        code, out = self.table.get(" ".join(argv), (127, ""))
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")


DOCKER_OK = {
    "docker version --format {{.Server.Version}}": (0, "27.3.1\n"),
    "docker compose version --short": (0, "2.29.1\n"),
}


def test_container_mode_is_satisfied_by_docker_and_compose():
    checks = preflight.checks(
        "container", run=FakeRun(DOCKER_OK), system="Darwin", machine="arm64", euid=501
    )
    assert [c.name for c in checks if not c.ok] == []


def test_old_compose_is_named_as_the_unmet_requirement():
    table = dict(DOCKER_OK, **{"docker compose version --short": (0, "2.20.0\n")})
    failed = [
        c
        for c in preflight.checks(
            "container", run=FakeRun(table), system="Linux", machine="x86_64", euid=1000
        )
        if not c.ok
    ]
    assert [c.name for c in failed] == ["compose"]
    assert "2.24" in failed[0].detail


def test_root_and_unsupported_platforms_fail_before_anything_else():
    as_root = preflight.checks(
        "container", run=FakeRun(DOCKER_OK), system="Linux", machine="x86_64", euid=0
    )
    assert [c.name for c in as_root if not c.ok] == ["user"]
    windows = preflight.checks(
        "container",
        run=FakeRun(DOCKER_OK),
        system="Windows",
        machine="x86_64",
        euid=1000,
    )
    assert [c.name for c in windows if not c.ok] == ["platform"]


def test_direct_host_wants_git_and_gh_not_docker(monkeypatch):
    monkeypatch.setattr(
        preflight.shutil,
        "which",
        lambda name: None if name == "gh" else f"/usr/bin/{name}",
    )
    run = FakeRun({})
    failed = [
        c
        for c in preflight.checks(
            "direct-host", run=run, system="Darwin", machine="arm64", euid=501
        )
        if not c.ok
    ]
    assert [c.name for c in failed] == ["gh"]
    assert run.calls == []


def test_unmet_message_lists_every_failure_once():
    table = dict(DOCKER_OK, **{"docker version --format {{.Server.Version}}": (1, "")})
    checks = preflight.checks(
        "container", run=FakeRun(table), system="Linux", machine="x86_64", euid=1000
    )
    message = preflight.unmet_message(checks)
    assert "docker" in message
    assert message.count("docker") == 1


def test_a_refused_socket_names_the_docker_group():
    def run(argv, **kwargs):
        if argv[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="permission denied while trying to connect to the Docker "
                "daemon socket at unix:///var/run/docker.sock\n",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="2.29.1\n", stderr="")

    result = preflight.checks(
        "container", run=run, system="Linux", machine="x86_64", euid=1000, env={}
    )
    (docker,) = [c for c in result if c.name == "docker"]
    assert not docker.ok
    assert "usermod -aG docker" in docker.detail
    assert "not installed" not in docker.detail
    assert not any(c.name == "engine" for c in result)  # nothing to identify


def test_a_refused_socket_off_linux_is_not_the_docker_group():
    def run(argv, **_kw):
        if argv[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="permission denied while trying to connect to the Docker "
                "daemon socket\n",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="2.29.1\n", stderr="")

    result = preflight.checks(
        "container", run=run, system="Darwin", machine="arm64", euid=501, env={}
    )
    (docker,) = [c for c in result if c.name == "docker"]
    assert not docker.ok and "usermod" not in docker.detail


def test_the_checked_line_names_the_engine():
    table = dict(
        DOCKER_OK,
        **{
            "docker context show": (0, "colima\n"),
            "docker context inspect colima --format {{.Endpoints.docker.Host}}": (
                0,
                "unix:///Users/a/.colima/default/docker.sock\n",
            ),
        },
    )
    result = preflight.checks(
        "container",
        run=FakeRun(table),
        system="Darwin",
        machine="arm64",
        euid=501,
        env={},
    )
    assert all(c.ok for c in result)
    assert "Colima (profile default)" in preflight.met_message(result)
    assert preflight.engine_of(result).colima_profile == "default"
