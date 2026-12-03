import pathlib
import subprocess

import pytest

from autop_runner.setup import engine, preflight

HOME = pathlib.Path("/Users/alice/autop")
STATE = HOME / "runner"
REPOS = HOME / "repos"


class FakeRun:
    """Records argv and answers from a scripted table (127 for anything else)."""

    def __init__(self, table: dict[str, str]):
        self.table = table
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        key = " ".join(argv)
        for prefix, out in self.table.items():
            if key.startswith(prefix):
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(argv, 127, stdout="", stderr="")


def facts(
    context, endpoint, system, name, platform, security="[]", root="/x", parts=""
):
    return {
        "docker context show": f"{context}\n",
        "docker context inspect": f"{endpoint}\n",
        "docker info": f"{system}\t{name}\t4\t8000000000\t{security}\t{root}\n",
        "docker version --format {{.Server.Platform.Name}}": f"{platform}\n",
        "docker version --format {{range .Server.Components}}": parts,
    }


ROWS = [
    (
        "docker-desktop",
        facts(
            "desktop-linux",
            "unix:///Users/alice/.docker/run/docker.sock",
            "Docker Desktop",
            "docker-desktop",
            "Docker Desktop 4.34.2 (167172)",
        ),
        {},
        "docker-desktop",
        "Docker Desktop 4.34.2",
    ),
    (
        "colima-default",
        facts(
            "colima",
            "unix:///Users/alice/.colima/default/docker.sock",
            "Ubuntu 24.04.4 LTS",
            "colima",
            "Docker Engine - Community",
        ),
        {},
        "colima",
        "Colima (profile default)",
    ),
    (
        "colima-named",
        facts(
            "colima-work",
            "unix:///Users/alice/.colima/work/docker.sock",
            "Ubuntu 24.04.4 LTS",
            "colima-work",
            "Docker Engine - Community",
        ),
        {},
        "colima",
        "Colima (profile work)",
    ),
    (
        "orbstack",
        facts(
            "orbstack",
            "unix:///Users/alice/.orbstack/run/docker.sock",
            "OrbStack",
            "orbstack",
            "Docker Engine - Community",
        ),
        {},
        "orbstack",
        "OrbStack",
    ),
    (
        "rancher-desktop",
        facts(
            "rancher-desktop",
            "unix:///Users/alice/.rd/docker.sock",
            "Rancher Desktop WSL Distribution",
            "lima-rancher-desktop",
            "Docker Engine - Community",
        ),
        {},
        "rancher-desktop",
        "Rancher Desktop",
    ),
    (
        "rootless",
        facts(
            "rootless",
            "unix:///run/user/1000/docker.sock",
            "Ubuntu 24.04 LTS",
            "host",
            "Docker Engine - Community",
            security="[name=seccomp,profile=builtin name=rootless name=cgroupns]",
        ),
        {},
        "docker-engine-rootless",
        "Docker Engine (rootless)",
    ),
    (
        "snap",
        facts(
            "default",
            "unix:///var/run/docker.sock",
            "Ubuntu Core 22",
            "host",
            "Docker Engine - Community",
            root="/var/snap/docker/common/var-lib-docker",
        ),
        {},
        "docker-engine-snap",
        "Docker Engine (snap)",
    ),
    (
        "podman",
        facts(
            "default",
            "unix:///run/user/1000/podman/podman.sock",
            "fedora",
            "host",
            "Podman Engine",
        ),
        {},
        "podman",
        "Podman",
    ),
    (
        "engine",
        facts(
            "default",
            "unix:///var/run/docker.sock",
            "Ubuntu 24.04 LTS",
            "host",
            "Docker Engine - Community",
        ),
        {},
        "docker-engine",
        "Docker Engine",
    ),
    (
        "docker-host-override",
        facts(
            "desktop-linux",
            "unix:///Users/alice/.docker/run/docker.sock",
            "Ubuntu 24.04.4 LTS",
            "colima-work",
            "Docker Engine - Community",
        ),
        {"DOCKER_HOST": "unix:///Users/alice/.colima/work/docker.sock"},
        "colima",
        "Colima (profile work)",
    ),
]


@pytest.mark.parametrize(
    ("table", "env", "kind", "label"),
    [row[1:] for row in ROWS],
    ids=[row[0] for row in ROWS],
)
def test_identification_table(table, env, kind, label):
    found = engine.identify(run=FakeRun(table), env=env)
    assert (found.kind, found.label) == (kind, label)
    assert found.docker_host_override is bool(env)
    if env:
        assert found.endpoint == env["DOCKER_HOST"]
        assert "DOCKER_HOST overrides context desktop-linux" in found.found
    else:
        assert found.found == label
    assert found.ncpu == 4 and found.mem_bytes == 8000000000


def test_unanswered_reads_are_plain_docker_engine():
    found = engine.identify(run=FakeRun({}), env={})
    assert (found.kind, found.label) == ("docker-engine", "Docker Engine")


def _engine(kind, label, profile=None):
    # A Colima socket under a home with no `colima.yaml`: the parse is hermetic.
    socket = f"unix:///nowhere/.colima/{profile}/docker.sock" if profile else ""
    return engine.Engine(kind, label, endpoint=socket, colima_profile=profile)


@pytest.mark.parametrize(
    ("kind", "label", "action"),
    [
        ("docker-desktop", "Docker Desktop 4.34.2", "Resources → File sharing"),
        (
            "colima",
            "Colima (profile default)",
            # No `colima.yaml` under /nowhere: edited, never replaced.
            "`colima stop -p default` then `colima start -p default --edit`",
        ),
        ("rancher-desktop", "Rancher Desktop", "shared directories"),
        ("docker-engine-snap", "Docker Engine (snap)", "home confinement"),
        ("orbstack", "OrbStack", f"Make {HOME} visible and writable to OrbStack"),
        ("docker-engine", "Docker Engine", f"Make {HOME} visible"),
    ],
)
def test_each_remedy_names_the_directory_engine_action_and_home(kind, label, action):
    profile = "default" if kind == "colima" else None
    text = engine.remedy(
        _engine(kind, label, profile),
        engine.ProbeFailure(STATE, "not-visible"),
        home=HOME,
        state=STATE,
        repos_dir=REPOS,
    )
    assert f"{STATE} is not visible to {label}" in text
    assert action in text
    assert "--home" in text
    assert "no configuration file was written" in text


def test_the_colima_remedy_prints_the_phantom_cleanup_line():
    text = engine.remedy(
        _engine("colima", "Colima (profile default)", "default"),
        engine.ProbeFailure(STATE, "not-visible"),
        home=HOME,
        state=STATE,
        repos_dir=pathlib.Path("/Volumes/data/clones"),
    )
    assert f"colima ssh -- sudo rm -rf {STATE}" in text
    assert f"only when `colima ssh -- ls -la {STATE}` shows it root-owned" in text
    assert "printed, not run" in text
    # Clones outside the root; no `colima.yaml` to rebuild, so no `--mount`.
    assert "/Volumes/data/clones under `mounts:` as writable entries" in text
    assert "--mount" not in text
    assert "--home /nowhere/autop" in text  # inside the implicit home mount
    named = engine.remedy(
        _engine("colima", "Colima (profile work)", "work"),
        engine.ProbeFailure(STATE, "not-visible"),
        home=HOME,
        state=STATE,
        repos_dir=REPOS,
    )
    assert f"colima ssh -p work -- sudo rm -rf {STATE}" in named
    assert "colima stop -p work" in named


@pytest.mark.parametrize(
    ("cause", "detail", "says"),
    [
        ("unreadable", "", "cannot read the private file"),
        ("unwritable", "", "cannot write"),
        ("mounts-denied", "Mounts denied: x", "refused to mount"),
    ],
)
def test_each_cause_is_named(cause, detail, says):
    text = engine.remedy(
        _engine("docker-engine", "Docker Engine"),
        engine.ProbeFailure(REPOS, cause, detail),
        home=HOME,
        state=STATE,
        repos_dir=REPOS,
    )
    assert says in text and str(REPOS) in text


def test_podmans_check_is_not_ok():
    table = facts("default", "unix:///x/podman.sock", "fedora", "h", "Podman Engine")
    table.update(
        {
            "docker version --format {{.Server.Version}}": "5.2.0\n",
            "docker compose version --short": "2.29.1\n",
        }
    )
    result = preflight.checks(
        "container",
        run=FakeRun(table),
        system="Linux",
        machine="x86_64",
        euid=1000,
        env={},
    )
    (check,) = [c for c in result if c.name == "engine"]
    assert not check.ok
    assert "Podman" in check.detail and "Colima" in check.detail
    assert preflight.engine_of(result).kind == "podman"


def test_a_hostname_saying_podman_is_still_docker_engine():
    table = facts("default", "unix:///var/run/docker.sock", "Ubuntu", "podman-ci", "")
    assert engine.identify(run=FakeRun(table), env={}).kind == "docker-engine"


def test_a_probe_that_could_not_run_is_not_told_to_share_directories():
    text = engine.remedy(
        _engine("docker-desktop", "Docker Desktop 4.34.2"),
        engine.ProbeFailure(STATE, "run-failed", "No such image"),
        home=HOME,
        state=STATE,
        repos_dir=REPOS,
    )
    assert "File sharing" not in text and "No such image" in text


@pytest.mark.parametrize(
    "mounts",
    [
        "mounts: [{location: ~/src, writable: true}]\n",
        "mounts:\n  - location: /data\n    mountPoint: /mnt/data\n    writable: true\n",
    ],
)
def test_an_inexact_colima_yaml_gets_no_mount_replacing_command(tmp_path, mounts):
    profile = tmp_path / ".colima" / "default"
    profile.mkdir(parents=True)
    (profile / "colima.yaml").write_text(mounts)
    text = engine.remedy(
        engine.Engine(
            "colima",
            "Colima (profile default)",
            endpoint=f"unix://{profile}/docker.sock",
            colima_profile="default",
        ),
        engine.ProbeFailure(STATE, "not-visible"),
        home=HOME,
        state=STATE,
        repos_dir=REPOS,
    )
    assert "--mount" not in text
    assert "keeping every mount above" not in text
    assert "`colima stop -p default` then `colima start -p default --edit`" in text
    assert f"add {HOME} under `mounts:` as writable entries" in text
    assert "keeping every entry already there" in text


def test_a_seen_but_unreadable_state_gets_no_rm_rf_and_paths_are_quoted():
    spaced = pathlib.Path("/Volumes/My Drive/autop")
    text = engine.remedy(
        _engine("colima", "Colima (profile default)", "default"),
        engine.ProbeFailure(spaced / "runner", "unreadable"),
        home=spaced,
        state=spaced / "runner",
        repos_dir=spaced / "repos",
    )
    assert "rm -rf" not in text
    # Lima cannot mount it at all (S4.8): no mount line, the limitation instead.
    assert "--mount" not in text
    assert "cannot mount a path that contains a space: /Volumes/My Drive/autop" in text
    gone = engine.remedy(
        _engine("colima", "Colima (profile default)", "default"),
        engine.ProbeFailure(spaced / "runner", "not-visible"),
        home=spaced,
        state=spaced / "runner",
        repos_dir=spaced / "repos",
    )
    assert "colima ssh -- sudo rm -rf '/Volumes/My Drive/autop/runner'" in gone


@pytest.mark.parametrize(
    ("kind", "label"),
    [("rancher-desktop", "Rancher Desktop"), ("docker-engine", "Docker Engine")],
)
def test_clones_outside_the_root_are_named_in_every_remedy(kind, label):
    outside = pathlib.Path("/data/clones")
    text = engine.remedy(
        _engine(kind, label),
        engine.ProbeFailure(outside, "not-visible"),
        home=HOME,
        state=STATE,
        repos_dir=outside,
    )
    assert f"{HOME} and {outside}" in text


@pytest.mark.parametrize(
    ("endpoint", "kind"),
    [
        ("unix:///Users/podman/.colima/default/docker.sock", "colima"),
        ("unix:///Users/podman/.docker/run/docker.sock", "docker-engine"),
        ("unix:///home/podman/.orbstack/run/docker.sock", "orbstack"),
    ],
)
def test_a_user_named_podman_keeps_their_engine(endpoint, kind):
    # FR-017: only Podman's own socket names Podman, not a path segment.
    table = facts("default", endpoint, "Ubuntu 24.04.4 LTS", "host", "")
    assert engine.identify(run=FakeRun(table), env={}).kind == kind


@pytest.mark.parametrize(
    "endpoint",
    [
        "unix:///run/podman/podman.sock",
        "unix:///var/folders/x/T/podman/podman-machine-default-api.sock",
        "ssh://core@localhost:50123/run/user/501/podman/podman.sock",
    ],
)
def test_podmans_own_sockets_name_podman(endpoint):
    table = facts("default", endpoint, "fedora", "host", "linux/amd64/fedora-40")
    assert engine.identify(run=FakeRun(table), env={}).kind == "podman"


def test_podmans_compat_platform_name_is_still_podman_by_its_socket():
    # Podman's compat API reports a distro platform name, not "Podman".
    table = facts(
        "default",
        "unix:///run/user/1000/podman/podman.sock",
        "fedora",
        "host",
        "linux/amd64/fedora-40",
    )
    assert engine.identify(run=FakeRun(table), env={}).kind == "podman"


@pytest.mark.parametrize(
    ("endpoint", "parts", "root"),
    [
        # Podman's compat socket at Docker's own path: only its component says so.
        ("unix:///var/run/docker.sock", "Podman Engine\nConmon\n", "/x"),
        # A TCP endpoint whose component list could not be read: its storage does.
        ("tcp://10.0.0.5:2375", "", "/var/lib/containers/storage"),
    ],
)
def test_podman_behind_a_generic_endpoint_is_refused(endpoint, parts, root):
    table = facts(
        "default",
        endpoint,
        "fedora",
        "host",
        "linux/amd64/fedora-40",
        root=root,
        parts=parts,
    )
    table.update(
        {
            "docker version --format {{.Server.Version}}": "5.2.0\n",
            "docker compose version --short": "2.29.1\n",
        }
    )
    result = preflight.checks(
        "container",
        run=FakeRun(table),
        system="Linux",
        machine="x86_64",
        euid=1000,
        env={},
    )
    (check,) = [c for c in result if c.name == "engine"]
    assert not check.ok and "Podman" in check.detail
    assert preflight.engine_of(result).kind == "podman"


def test_docker_engines_components_are_not_podman():
    table = facts(
        "default",
        "unix:///var/run/docker.sock",
        "Ubuntu 24.04.4 LTS",
        "host",
        "Docker Engine - Community",
        root="/var/lib/docker",
        parts="Engine\ncontainerd\nrunc\ndocker-init\n",
    )
    assert engine.identify(run=FakeRun(table), env={}).kind == "docker-engine"
