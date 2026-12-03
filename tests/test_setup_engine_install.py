import pathlib
import subprocess

import pytest

from autop_runner.setup import engine_install

DEBIAN = 'PRETTY_NAME="Debian GNU/Linux 12"\nID=debian\n'
UBUNTU = 'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n'
MINT = "ID=linuxmint\nID_LIKE='ubuntu debian'\n"
FEDORA = "NAME=Fedora\nID=fedora\n"
RHEL = 'ID="rhel"\nID_LIKE="fedora"\n'
ARCH = "ID=arch\n"


def _run(code, stdout=""):
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")

    run.calls = calls
    return run


@pytest.mark.parametrize(
    ("which", "code", "stdout", "expected"),
    [
        ({}, 0, "27.3.1\n", "no-cli"),
        ({"docker": "/usr/local/bin/docker"}, 1, "", "no-daemon"),
        ({"docker": "/usr/local/bin/docker"}, 0, "\n", "no-daemon"),
        ({"docker": "/usr/local/bin/docker"}, 0, "27.3.1\n", "ok"),
    ],
)
def test_situation(which, code, stdout, expected):
    run = _run(code, stdout)
    assert engine_install.situation(which=which.get, run=run) == expected
    # Without a CLI there is nothing to ask the daemon.
    assert (run.calls == []) is (expected == "no-cli")


def test_situation_survives_a_cli_that_cannot_start():
    def run(argv, **kwargs):
        raise OSError("exec format error")

    which = {"docker": "/usr/local/bin/docker"}.get
    assert engine_install.situation(which=which, run=run) == "no-daemon"


def test_homebrew_and_its_prefix_are_asked_not_assumed():
    assert engine_install.homebrew({}.get) is None
    brew = {"brew": "/usr/local/bin/brew"}.get
    assert engine_install.homebrew(brew) == pathlib.Path("/usr/local/bin/brew")
    run = _run(0, "/usr/local\n")
    assert engine_install.brew_prefix(run) == pathlib.Path("/usr/local")
    assert run.calls == [["brew", "--prefix"]]
    assert engine_install.brew_prefix(_run(1)) is None


@pytest.mark.parametrize(
    ("release", "major"), [("14.5", 14), ("13.0.1", 13), ("12.7", 12), ("", 0)]
)
def test_macos_major(release, major):
    assert engine_install.macos_major(lambda: (release, ("", "", ""), "")) == major


def test_docker_desktop_installed(tmp_path):
    assert not engine_install.docker_desktop_installed(tmp_path / "Docker.app")
    (tmp_path / "Docker.app").mkdir()
    assert engine_install.docker_desktop_installed(tmp_path / "Docker.app")
    assert engine_install.launch_docker_desktop_argv() == ["open", "-a", "Docker"]


def test_macos_plan_on_13_or_newer_uses_vz_and_mounts_the_root_only():
    home = pathlib.Path("/Users/alice/autop")
    plan = engine_install.macos_plan(home=home, cpu=3, memory=4, macos_major=14)
    assert plan[0] == ["brew", "install", "colima", "docker", "docker-compose"]
    assert plan[1] == [
        "colima", "start", "-p", "default",
        "--mount", "/Users/alice/autop:w",
        "--cpu", "3", "--memory", "4",
        "--vm-type", "vz", "--mount-type", "virtiofs",
    ]  # fmt: skip
    assert not any(a in {"~", "~:w"} or a.startswith("~/") for a in plan[1])


def test_macos_plan_before_13_keeps_colimas_default_vm_type():
    home = pathlib.Path("/Users/alice/autop")
    start = engine_install.macos_plan(home=home, cpu=3, memory=4, macos_major=12)[1]
    assert "--vm-type" not in start and "--mount-type" not in start
    assert start[start.index("--mount") + 1] == "/Users/alice/autop:w"
    bare = engine_install.macos_plan(home=home, cpu=None, memory=None, macos_major=14)
    assert "--cpu" not in bare[1] and "--memory" not in bare[1]


def test_manual_commands_put_the_plugin_link_between_install_and_start():
    plan = engine_install.macos_plan(
        home=pathlib.Path("/Users/alice/autop"), cpu=3, memory=4, macos_major=14
    )
    lines = engine_install.manual_commands(plan)
    assert lines[0] == "brew install colima docker docker-compose"
    assert lines[1] == "mkdir -p ~/.docker/cli-plugins"
    assert "$(brew --prefix)/opt/docker-compose/bin/docker-compose" in lines[3]
    assert lines[4].startswith("colima start -p default --mount /Users/alice/autop:w")


def _paste_link_lines(tmp_path):
    """Run the printed plugin lines as an operator would, in bash, with HOME
    and a `brew` that names `tmp_path/brew` as its prefix."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "brew").write_text(f"#!/bin/sh\necho {tmp_path / 'brew'}\n")
    (bin_dir / "brew").chmod(0o755)
    plan = engine_install.macos_plan(
        home=tmp_path / "autop", cpu=None, memory=None, macos_major=14
    )
    lines = engine_install.manual_commands(plan)[1:4]
    done = subprocess.run(
        ["bash", "-c", "set -e\n" + "\n".join(lines)],
        env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return tmp_path / ".docker" / "cli-plugins" / "docker-compose"


@pytest.mark.parametrize("existing", ["dangling", "older", None])
def test_the_printed_link_lines_replace_a_dangling_or_older_link(tmp_path, existing):
    # FR-039: pasted over a stale link (or none), `ln` still leaves Homebrew's.
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    if existing == "older":
        (tmp_path / "compose-2.23").write_text("#!/bin/sh\n")
        (plugins / "docker-compose").symlink_to(tmp_path / "compose-2.23")
    elif existing == "dangling":
        (plugins / "docker-compose").symlink_to(tmp_path / "gone" / "docker-compose")
    link = _paste_link_lines(tmp_path)
    target = tmp_path / "brew" / "opt" / "docker-compose" / "bin" / "docker-compose"
    assert link.is_symlink() and pathlib.Path(link.readlink()) == target
    assert existing != "older" or (tmp_path / "compose-2.23").exists()


def test_the_printed_link_lines_move_a_plugin_file_aside(tmp_path):
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    (plugins / "docker-compose").write_text("#!/bin/sh\nold\n")
    link = _paste_link_lines(tmp_path)
    assert link.is_symlink()
    moved = list((tmp_path / ".docker").glob("docker-compose.old.*"))
    assert [m.read_text() for m in moved] == ["#!/bin/sh\nold\n"]


def test_the_printed_link_lines_honour_docker_config(tmp_path, monkeypatch):
    # FR-036: the CLI finds plugins under `$DOCKER_CONFIG/cli-plugins` when
    # it is set, never under `~/.docker` then; a space in it stays one word.
    custom = tmp_path / "docker config"
    monkeypatch.setenv("DOCKER_CONFIG", str(custom))
    lines = engine_install.manual_commands(
        engine_install.macos_plan(
            home=tmp_path / "autop", cpu=None, memory=None, macos_major=14
        )
    )
    assert lines[1] == f"mkdir -p '{custom}'/cli-plugins"
    assert not any("~/.docker" in line for line in lines)
    _paste_link_lines(tmp_path)
    link = custom / "cli-plugins" / "docker-compose"
    target = tmp_path / "brew" / "opt" / "docker-compose" / "bin" / "docker-compose"
    assert link.is_symlink() and pathlib.Path(link.readlink()) == target
    assert not (tmp_path / ".docker").exists()


def test_link_compose_plugin_links_under_docker_config(tmp_path, monkeypatch):
    # FR-036: `DOCKER_CONFIG` selects the directory the CLI reads plugins from.
    custom = tmp_path / "elsewhere"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOCKER_CONFIG", str(custom))
    link = engine_install.link_compose_plugin(tmp_path / "brew", run=_run(1))
    assert link == custom / "cli-plugins" / "docker-compose"
    assert str(link.readlink()).startswith(str(tmp_path / "brew"))
    assert not (tmp_path / ".docker").exists()
    monkeypatch.delenv("DOCKER_CONFIG")
    assert engine_install.docker_config_dir() == tmp_path / ".docker"


def test_link_compose_plugin_points_under_the_prefix(tmp_path):
    prefix = tmp_path / "homebrew"
    link = engine_install.link_compose_plugin(prefix, tmp_path / ".docker")
    assert link == tmp_path / ".docker" / "cli-plugins" / "docker-compose"
    assert link.is_symlink()
    target = prefix / "opt" / "docker-compose" / "bin" / "docker-compose"
    assert pathlib.Path(link.readlink()) == target


def test_link_compose_plugin_replaces_a_stale_link(tmp_path):
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    (plugins / "docker-compose").symlink_to(tmp_path / "gone" / "docker-compose")
    link = engine_install.link_compose_plugin(tmp_path / "brew", tmp_path / ".docker")
    assert str(link.readlink()).startswith(str(tmp_path / "brew"))


def test_link_compose_plugin_leaves_a_real_plugin_alone(tmp_path):
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    (plugins / "docker-compose").write_text("#!/bin/sh\n")
    run = _run(0, "2.30.0\n")
    link = engine_install.link_compose_plugin(
        tmp_path / "brew", tmp_path / ".docker", run=run
    )
    assert run.calls == [[str(link), "version", "--short"]]
    assert not link.is_symlink()
    assert link.read_text() == "#!/bin/sh\n"


@pytest.mark.parametrize(("code", "stdout"), [(0, "2.23.0\n"), (1, "")])
def test_link_compose_plugin_replaces_an_older_link(tmp_path, code, stdout):
    # US5-1: an existing Compose 2.23 (or one that does not answer) would be
    # found before Homebrew's and fail preflight's 2.24 floor.
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    old = tmp_path / "compose-2.23"
    old.write_text("#!/bin/sh\n")
    (plugins / "docker-compose").symlink_to(old)
    link = engine_install.link_compose_plugin(
        tmp_path / "brew", tmp_path / ".docker", run=_run(code, stdout)
    )
    assert pathlib.Path(link.readlink()) == (
        tmp_path / "brew" / "opt" / "docker-compose" / "bin" / "docker-compose"
    )
    assert old.read_text() == "#!/bin/sh\n"  # only the link went


def test_link_compose_plugin_moves_an_older_file_aside(tmp_path):
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    (plugins / "docker-compose").write_text("compose 2.23\n")
    link = engine_install.link_compose_plugin(
        tmp_path / "brew", tmp_path / ".docker", run=_run(0, "2.23.0\n")
    )
    assert str(link.readlink()).startswith(str(tmp_path / "brew"))
    kept = tmp_path / ".docker" / "docker-compose.old"
    assert kept.read_text() == "compose 2.23\n"
    assert sorted(p.name for p in plugins.iterdir()) == ["docker-compose"]


def test_link_compose_plugin_keeps_every_earlier_backup(tmp_path):
    docker = tmp_path / ".docker"
    plugins = docker / "cli-plugins"
    plugins.mkdir(parents=True)
    for version in ("2.21", "2.22", "2.23"):
        link = plugins / "docker-compose"
        if link.is_symlink():
            link.unlink()
        link.write_text(f"compose {version}\n")
        engine_install.link_compose_plugin(
            tmp_path / "brew", docker, run=_run(0, f"{version}.0\n")
        )
    assert (docker / "docker-compose.old").read_text() == "compose 2.21\n"
    assert (docker / "docker-compose.old.1").read_text() == "compose 2.22\n"
    assert (docker / "docker-compose.old.2").read_text() == "compose 2.23\n"


TAIL = [
    "sudo usermod -aG docker $USER",
    "sudo systemctl enable --now docker",
]


@pytest.mark.parametrize(
    ("release", "marker"),
    [
        (DEBIAN, "https://download.docker.com/linux/debian"),
        (UBUNTU, "https://download.docker.com/linux/ubuntu"),
        (MINT, "https://download.docker.com/linux/ubuntu"),
        (FEDORA, "--from-repofile=https://download.docker.com/linux/fedora"),
        (RHEL, "--add-repo https://download.docker.com/linux/rhel"),
        ("ID=centos\n", "--add-repo https://download.docker.com/linux/centos"),
        ("ID=nobara\nID_LIKE=fedora\n", "linux/fedora/docker-ce.repo"),
        ('ID=rocky\nID_LIKE="rhel centos fedora"\n', "linux/rhel/docker-ce.repo"),
        (ARCH, "https://docs.docker.com/engine/install/"),
        ("", "https://docs.docker.com/engine/install/"),
    ],
)
def test_linux_commands_per_family(release, marker, monkeypatch):
    # Text only: nothing is executed while building it.
    monkeypatch.setattr(subprocess, "run", pytest.fail)
    lines = engine_install.linux_commands(release)
    assert any(marker in line for line in lines)
    assert lines[-3:-1] == TAIL
    assert "log out and back in" in lines[-1]
    if release in (DEBIAN, UBUNTU, MINT):
        assert any("apt-get install" in line and "docker-ce" in line for line in lines)
    if "dnf" in " ".join(lines):
        assert any(line.startswith("sudo dnf install") for line in lines)


def test_homebrew_hint_names_the_install_line():
    hint = engine_install.homebrew_hint()
    assert any("https://brew.sh" in line for line in hint)
    assert any("Homebrew/install/HEAD/install.sh" in line for line in hint)
    assert any("Colima (open source, installed with Homebrew)" in line for line in hint)


@pytest.mark.parametrize("major", [12, 13, 15])
def test_no_argv_the_module_builds_starts_with_sudo(major):
    plan = engine_install.macos_plan(
        home=pathlib.Path("/Users/alice/autop"), cpu=2, memory=4, macos_major=major
    )
    argvs = [*plan, engine_install.launch_docker_desktop_argv()]
    assert all(argv and argv[0] != "sudo" for argv in argvs)
    assert not any("sudo" in arg for argv in argvs for arg in argv)


def test_linux_commands_for_an_installed_cli_skip_the_install(monkeypatch):
    lines = engine_install.linux_commands(UBUNTU, installed=True)
    assert lines[:2] == TAIL
    assert not any("apt-get" in line for line in lines)


def test_link_compose_plugin_leaves_a_working_link_alone(tmp_path):
    plugins = tmp_path / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    real = tmp_path / "compose-2.30"
    real.write_text("#!/bin/sh\n")
    (plugins / "docker-compose").symlink_to(real)
    link = engine_install.link_compose_plugin(
        tmp_path / "brew", tmp_path / ".docker", run=_run(0, "2.30.0\n")
    )
    assert link.readlink() == real


FEDORA_REPO = "https://download.docker.com/linux/fedora/docker-ce.repo"
DNF4 = f"sudo dnf config-manager --add-repo {FEDORA_REPO}"
DNF5 = f"sudo dnf config-manager addrepo --from-repofile={FEDORA_REPO}"


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("ID=fedora\nVERSION_ID=40\n", DNF4),
        ("ID=fedora\nVERSION_ID=39\n", DNF4),
        ("ID=fedora\nVERSION_ID=41\n", DNF5),
        ('ID=fedora\nVERSION_ID="42"\n', DNF5),
        (
            "ID=nobara\nID_LIKE=fedora\nVERSION_ID=40\n",
            f"if dnf --version | grep -q '^dnf5'; then {DNF5}; else {DNF4}; fi",
        ),
    ],
)
def test_fedora_repo_line_matches_its_dnf(release, expected):
    # dnf5 (Fedora 41+) has `addrepo --from-repofile`; dnf4 has `--add-repo`.
    lines = engine_install.linux_commands(release)
    assert lines[1] == expected


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ({}, False),
        ({"docker": "/usr/bin/docker"}, False),
        ({"docker": "/usr/bin/docker", "dockerd": "/usr/bin/dockerd"}, True),
    ],
)
def test_engine_installed_needs_the_daemon_binary(found, expected):
    assert engine_install.engine_installed(found.get) is expected
