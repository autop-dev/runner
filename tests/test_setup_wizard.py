import dataclasses
import errno
import functools
import io
import itertools
import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys

import pytest

from autop_runner import cli
from autop_runner.client import PlaneClient, PlaneError
from autop_runner.config import git_read_env
from autop_runner.setup import engine_install, wizard
from tests.fakeplane import ENROLL, FakePlane
from tests.probe_sh import run_on_host

DIGEST_REF = "ghcr.io/autop-dev/runner@sha256:" + "c" * 64
# What `--build` pins to: a locally built image has no registry digest, only an id.
IMAGE_ID = "sha256:" + "d" * 64
REGISTERED = "registered: repos=['autop-dev/atc-alpha'] runtimes=['claude']"
DESKTOP_INFO = (
    "Docker Desktop\tdocker-desktop\t8\t8221675520\t[name=seccomp]\t/var/lib/docker"
)


def probe_like_a_container(argv):
    """`docker run` of the root probe, played on the host: the bind sources
    are the host directories, so a marker the wizard did not place reads as
    MISSING and the `.w` files land where the wizard looks for them."""
    sources = [argv[i + 1].rsplit(":", 1)[0] for i, a in enumerate(argv) if a == "-v"]
    lines = []
    for source, marker, tag in zip(sources, argv[-2:], ("state", "repos"), strict=True):
        directory = pathlib.Path(source)
        if not (directory / marker).is_file():
            lines.append(f"MISSING {tag}")
            continue
        lines.append(f"OK {tag}")
        (directory / f"{marker}.w").touch()
        lines.append(f"OK-W {tag}")
    out = "\n".join(lines) + "\n"
    return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")


def agent_probe_like_a_container(argv):
    """Play the one-volume account probe on the host."""
    source = pathlib.Path(argv[argv.index("-v") + 1].rsplit(":", 1)[0])
    marker = argv[-1]
    if not (source / marker).is_file():
        return subprocess.CompletedProcess(argv, 0, stdout="UNREADABLE agent\n")
    (source / f"{marker}.w").touch()
    return subprocess.CompletedProcess(argv, 0, stdout="OK agent\n")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A whole fake machine: a plane, a docker, no tty, and an empty HOME."""
    fake = FakePlane()
    fake.offer = {
        "name": "macmini-1",
        "max_concurrent_jobs": 1,
        "policy": {"repos": ["autop-dev/atc-alpha"], "runtimes": ["claude"]},
        "protocol_min": 16,
        "protocol_max": 16,
    }
    monkeypatch.setattr(
        wizard,
        "_client",
        lambda url, token, **kwargs: PlaneClient(
            url, token, transport=fake.transport(), **kwargs
        ),
    )
    real_migrate = wizard.isolation_migrate.migrate

    def migrate_without_docker(spot, **kwargs):
        def done(argv, **_run_kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        real_migrate(spot, **{**kwargs, "run": done})
        os.chmod(spot.agent_home, 0o770)
        os.chmod(spot.codex_home, 0o770)

    monkeypatch.setattr(wizard.isolation_migrate, "migrate", migrate_without_docker)
    calls: list[dict] = []

    def run(argv, **kwargs):
        calls.append({"argv": list(argv), **kwargs})
        text = " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            if "autop-isolation-migrate" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if wizard.container.AGENT_MOUNT_PROBE_SCRIPT in argv:
                return agent_probe_like_a_container(argv)
            return probe_like_a_container(argv)
        if text == "docker context show":
            return subprocess.CompletedProcess(argv, 0, stdout="desktop-linux\n")
        if argv[:3] == ["docker", "context", "inspect"]:
            sock = "unix:///Users/alice/.docker/run/docker.sock\n"
            return subprocess.CompletedProcess(argv, 0, stdout=sock)
        if argv[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(argv, 0, stdout=DESKTOP_INFO + "\n")
        if "{{.Server.Platform.Name}}" in text:
            platform_name = "Docker Desktop 4.34.2 (167172)\n"
            return subprocess.CompletedProcess(argv, 0, stdout=platform_name)
        if "{{.Server.Version}}" in text:
            return subprocess.CompletedProcess(argv, 0, stdout="27.3.1\n", stderr="")
        if text == "docker compose version --short":
            return subprocess.CompletedProcess(argv, 0, stdout="2.29.1\n", stderr="")
        if "RepoDigests" in text:
            return subprocess.CompletedProcess(
                argv, 0, stdout=DIGEST_REF + "\n", stderr=""
            )
        if "{{.Id}}" in text:
            return subprocess.CompletedProcess(
                argv, 0, stdout=IMAGE_ID + "\n", stderr=""
            )
        if argv[:2] == ["docker", "compose"] and "ps" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="c0ffee\n", stderr="")
        if "{{.State.StartedAt}}" in text:
            started = "2026-10-08T10:00:00.123456789Z\n"
            return subprocess.CompletedProcess(argv, 0, stdout=started, stderr="")
        if "logs" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=REGISTERED + "\n", stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    # This user's `colima` CLI keeps its profiles here, not in the real HOME.
    monkeypatch.setenv("COLIMA_HOME", str(tmp_path / ".colima"))
    # The helper's LaunchAgent / user unit lands under HOME (control spec 028
    # US6), and an upgrade asks whether a direct-host runner is alive under
    # `~`: never the real one's unit.
    monkeypatch.setenv("HOME", str(tmp_path))
    clones = tmp_path / "repos"
    (clones / "atc-alpha").mkdir(parents=True)
    agent_env = tmp_path / "config" / "autop" / "agent.env"
    agent_env.parent.mkdir(parents=True)
    agent_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-existing\n")
    agent_env.chmod(0o600)
    return {
        "plane": fake,
        "run": run,
        "calls": calls,
        "home": tmp_path,
        "clones": clones,
        "agent_env": agent_env,
    }


def answers(machine, **over):
    return dataclasses.replace(
        wizard.Answers(
            url="https://api.autop.test",
            mode="container",
            token=ENROLL,
            repos_dir=machine["clones"],
            agent_env=machine["agent_env"],
            root=machine["home"] / ".autop",
            home=machine["home"] / "autop",
            image="ghcr.io/autop-dev/runner:0.1.0",
            assume_yes=True,
        ),
        **over,
    )


def spot_of(machine):
    return wizard.layout(
        "container", root=machine["home"] / ".autop", home=machine["home"] / "autop"
    )


def test_setup_writes_config_and_compose_then_enrolls_and_starts(machine, capsys):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    config = json.loads(spot.config.read_text())
    assert config["name"] == "macmini-1"
    # No generated mappings: every clone is origin-verified by discovery under
    # `repos_dir`; explicit `repos` entries are an operator override only.
    assert config["repos"] == {}
    assert config["repos_dir"] == str(machine["clones"])
    assert config["runtimes"] == ["claude"]
    assert config["max_concurrent_jobs"] == 1
    assert stat.S_IMODE(spot.config.stat().st_mode) == 0o600
    assert "sha256:" + "c" * 64 in spot.compose.read_text()
    order = [" ".join(c["argv"]) for c in machine["calls"]]
    assert any("docker pull" in c for c in order)
    assert any(path == "/register" for path, _ in machine["plane"].requests)
    assert any(c.endswith("up -d") for c in order)
    out = capsys.readouterr().out
    assert "registered" in out
    assert "macmini-1" in out
    # Without a terminal every long step is one start and one finish line.
    assert "Pull ghcr.io/autop-dev/runner:0.1.0..." in out
    assert "Enroll this machine: done in" in out
    assert "Start the runner: done in" in out
    assert "Wait for the runner to register" in out


def test_setup_creates_repos_dir_but_leaves_cloning_to_the_plane(machine, capsys):
    """A policy repo with no clone must not trigger `git clone` — the plane
    clones it after the runner registers (D74) — but the wizard still makes
    `repos_dir` itself when it is missing (see `_write`'s mkdir). This is the
    directory the operator named, not a clone, so it stays empty."""
    repos_dir = machine["home"] / "fresh-repos"
    assert not repos_dir.exists()
    given = answers(machine, repos_dir=repos_dir)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    assert not any(c["argv"][:2] == ["git", "clone"] for c in machine["calls"])
    assert repos_dir.is_dir()
    assert list(repos_dir.iterdir()) == []  # the plane clones, not the wizard
    out = capsys.readouterr().out
    assert "1 repository not cloned yet" in out
    assert "autop-dev/atc-alpha" in out
    assert str(repos_dir) in out


def test_setup_reports_the_plural_when_several_repos_are_missing(machine, capsys):
    machine["plane"].offer["policy"]["repos"] = [
        "autop-dev/atc-alpha",
        "autop-dev/atc-beta",
    ]
    repos_dir = machine["home"] / "fresh-repos"
    given = answers(machine, repos_dir=repos_dir)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    assert "2 repositories not cloned yet" in out
    assert "autop-dev/atc-alpha" in out
    assert "autop-dev/atc-beta" in out
    assert str(repos_dir) in out


def test_setup_resolves_a_relative_repos_dir(machine, monkeypatch):
    monkeypatch.chdir(machine["home"])  # a relative answer must not escape it
    given = answers(machine, repos_dir=pathlib.Path("relative-repos"))
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    config = json.loads(spot_of(machine).config.read_text())
    assert config["repos_dir"] == str(machine["home"] / "relative-repos")


def test_setup_aborts_cleanly_when_repos_dir_cannot_be_created(machine, capsys):
    repos_dir = machine["home"] / "blocked"
    repos_dir.write_text("a file, not a directory")
    given = answers(machine, repos_dir=repos_dir)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 1
    assert not spot_of(machine).config.exists()
    out = capsys.readouterr().out
    assert str(repos_dir) in out
    assert "setup:" in out


def test_a_read_only_clones_dir_is_a_probe_failure_with_the_engines_remedy(
    machine, capsys
):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    repos_dir = machine["home"] / "readonly"
    repos_dir.mkdir(mode=0o500)
    given = answers(machine, repos_dir=repos_dir)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 3
    spot = spot_of(machine)
    assert not spot.config.exists() and not spot.compose.exists()
    assert machine["plane"].requests == []  # the token was never used
    assert not any(wizard.container.PROBE_SCRIPT in c["argv"] for c in machine["calls"])
    out = capsys.readouterr().out
    assert f"{repos_dir} is not writable by your user on this host" in out
    assert "Docker Desktop 4.34.2" in out
    assert "Settings → Resources → File sharing" in out
    assert f"sudo chown -R $(id -u):$(id -g) {repos_dir}" in out
    assert "rm -rf" not in out


def test_a_marker_the_host_refuses_is_a_probe_failure_not_a_config_error(
    machine, monkeypatch, capsys
):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    repos_dir = machine["home"] / "readonly"
    repos_dir.mkdir(mode=0o500)
    # Passed when the root was prepared, refused when the marker is placed.
    monkeypatch.setattr(
        wizard, "_prepare_root", lambda spot, _repos: wizard.make_private(spot.state)
    )
    given = answers(machine, repos_dir=repos_dir)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 3
    spot = spot_of(machine)
    assert not spot.config.exists() and machine["plane"].requests == []
    assert not any(wizard.container.PROBE_SCRIPT in c["argv"] for c in machine["calls"])
    assert _leftover_markers(spot.state, repos_dir) == []
    out = capsys.readouterr().out
    assert f"{repos_dir} is not writable by your user on this host" in out
    assert "File sharing" in out and "chown" in out


class _FullDisk:
    """A marker file whose write or close fails as a full disk would."""

    def __init__(self, fh, fail_on):
        self._fh, self._fail_on = fh, fail_on

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def write(self, text):
        if self._fail_on == "write":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return self._fh.write(text)

    def close(self):
        self._fh.close()
        if self._fail_on == "close":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


@pytest.mark.parametrize("fail_on", ["write", "close"])
def test_a_marker_the_disk_cannot_hold_is_a_probe_failure_and_is_removed(
    machine, monkeypatch, capsys, fail_on
):
    markers = set()
    real_open, real_fdopen = os.open, os.fdopen

    def tracked_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if pathlib.Path(path).name.startswith(".autop-probe-"):
            markers.add(fd)
        return fd

    def fdopen(fd, *args, **kwargs):
        fh = real_fdopen(fd, *args, **kwargs)
        return _FullDisk(fh, fail_on) if fd in markers else fh

    monkeypatch.setattr(wizard.os, "open", tracked_open)
    monkeypatch.setattr(wizard.os, "fdopen", fdopen)
    given = answers(machine)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 3
    spot = spot_of(machine)
    assert markers  # the marker was really placed before the disk refused it
    assert not spot.config.exists() and machine["plane"].requests == []
    assert not any(wizard.container.PROBE_SCRIPT in c["argv"] for c in machine["calls"])
    assert _leftover_markers(spot.state, machine["clones"]) == []
    out = capsys.readouterr().out
    assert f"{spot.state} is not writable by your user on this host" in out
    assert "Docker Desktop 4.34.2" in out and "File sharing" in out


def test_the_enrollment_token_never_reaches_argv_env_output_or_files(
    machine, capsys, caplog
):
    with caplog.at_level("DEBUG"):
        assert (
            wizard.run_setup(
                answers(machine), run=machine["run"], sleep=lambda _s: None
            )
            == 0
        )
    seen = capsys.readouterr()
    for call in machine["calls"]:
        assert ENROLL not in " ".join(call["argv"])
        env = call.get("env") or {}
        assert ENROLL not in json.dumps({k: str(v) for k, v in env.items()})
    assert ENROLL not in seen.out + seen.err + caplog.text
    assert "\r" not in seen.out and "\x1b" not in seen.out
    spot = spot_of(machine)
    assert ENROLL not in spot.config.read_text() + spot.compose.read_text()


def test_a_failed_step_prints_its_cross_line_then_the_setup_message(
    machine, capsys, monkeypatch
):
    def fail(*_args, **_kwargs):
        raise PlaneError("enrollment token expired")

    monkeypatch.setattr(wizard, "_enroll_here", fail)

    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 1
    )
    out = capsys.readouterr().out
    failed = out.index("Enroll this machine: failed after")
    assert out.index("setup: enrollment token expired") > failed
    assert ENROLL not in out


def test_the_resume_hint_is_a_complete_command(machine, capsys, monkeypatch):
    def fail(*_args, **_kwargs):
        raise PlaneError("boom")

    monkeypatch.setattr(wizard, "_enroll_here", fail)

    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 1
    )
    out = capsys.readouterr().out
    home = machine["home"] / "autop"  # not the default, so the hint names it
    assert (
        f"run `autop runner setup --url https://api.autop.test --home {home}` again"
        in out
    )
    assert "--execution" not in out
    hint = wizard._resume(answers(machine, mode="direct-host", home=wizard.HOME))
    assert (
        "`autop runner setup --url https://api.autop.test --execution direct-host`"
        in hint
    )


def test_the_resume_hint_quotes_a_url_the_shell_would_split(machine):
    url = "https://api.autop.test/x?a=1&b=$(id) c"
    hint = wizard._resume(answers(machine, url=url, home=wizard.HOME))
    command = hint.split("`")[1]
    assert shlex.split(command) == ["autop", "runner", "setup", "--url", url]


def test_yes_on_a_terminal_prints_plain_step_lines(machine, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    term = Terminal()
    monkeypatch.setattr(sys, "stdout", term)
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    out = term.getvalue()
    assert "\r" not in out and "\x1b" not in out
    assert "Start the runner..." in out
    assert "Start the runner: done in" in out


def test_a_second_run_skips_enrollment_when_a_credential_exists(machine):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    machine["calls"].clear()
    assert (
        wizard.run_setup(
            answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
        )
        == 0
    )
    assert not any("enroll" in c["argv"] for c in machine["calls"])


def test_a_rerun_without_a_token_plans_from_the_discovered_clones(machine, capsys):
    """The wizard no longer writes mappings, so a re-run (credential present,
    no token, hence no plane offer) takes its repo list from what discovery
    finds under the old config's `repos_dir` -- and never asks."""
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    clone = machine["clones"] / "atc-alpha"
    env = git_read_env()
    for argv in (
        ["git", "init", "-q"],
        ["git", "remote", "add", "origin", "https://github.com/autop-dev/atc-alpha"],
    ):
        subprocess.run(argv, cwd=clone, check=True, capture_output=True, env=env)
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    capsys.readouterr()
    given = answers(machine, token=None)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    assert "repos autop-dev/atc-alpha" in out
    assert json.loads(spot.config.read_text())["repos"] == {}


def test_a_rerun_without_a_repos_dir_answer_keeps_the_configured_one(
    machine, capsys, monkeypatch
):
    """`--upgrade --yes` on an installed machine must not quietly move the
    clones to `~/autop/repos`: the old config's `repos_dir` wins over the
    default, and the rest of the path (no mappings, the "not cloned yet"
    note) is the same as when it is answered."""
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    (machine["clones"] / "atc-alpha").rmdir()  # not cloned (yet)
    # A regression would fall back to `~/autop/repos` and create it: keep
    # that inside tmp_path, not the developer's home.
    monkeypatch.setenv("HOME", str(machine["home"]))
    capsys.readouterr()
    given = answers(machine, token=None, repos_dir=None, upgrade=True)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    config = json.loads(spot.config.read_text())
    assert config["repos_dir"] == str(machine["clones"])
    assert config["repos"] == {}
    out = capsys.readouterr().out
    assert f"into {machine['clones']} after the runner registers" in out


def _pre_repos_dir_install(machine, monkeypatch, mappings):
    """An installed runner whose config predates `repos_dir`: explicit
    mappings only, a credential, and a HOME that keeps any fallback inside
    tmp_path."""
    monkeypatch.setenv("HOME", str(machine["home"]))
    spot = spot_of(machine)
    spot.config.parent.mkdir(parents=True, exist_ok=True)
    spot.credential.parent.mkdir(parents=True, exist_ok=True)
    spot.config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "macmini-1",
                "labels": [],
                "max_concurrent_jobs": 1,
                "repos": {k: {"workspace": str(v)} for k, v in mappings.items()},
                "runtimes": ["claude"],
            }
        )
    )
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    given = answers(machine, token=None, repos_dir=None, upgrade=True)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    return json.loads(spot.config.read_text())


def test_upgrade_derives_repos_dir_from_the_old_mappings(machine, monkeypatch):
    base = machine["home"] / "x" / "repos"
    config = _pre_repos_dir_install(
        machine,
        monkeypatch,
        {"acme/app": base / "app", "acme/api": base / "api"},
    )
    assert config["repos_dir"] == str(base)
    assert config["repos"] == {}  # discovery finds both under repos_dir


def test_upgrade_keeps_a_mapping_outside_the_derived_repos_dir(machine, monkeypatch):
    """`repos_dir` is the common parent of the mappings' parents when a mapping
    sits directly in it; one that does not stays an explicit override, since
    discovery only looks at direct children."""
    base = machine["home"] / "x" / "repos"
    nested = base / "vendor" / "lib"
    config = _pre_repos_dir_install(
        machine,
        monkeypatch,
        {"acme/app": base / "app", "acme/lib": nested},
    )
    assert config["repos_dir"] == str(base)
    assert config["repos"] == {"acme/lib": {"workspace": str(nested)}}


def test_upgrade_with_unrelated_mappings_falls_back_and_says_why(
    machine, monkeypatch, capsys
):
    a = machine["home"] / "a" / "app"
    b = machine["home"] / "b" / "api"
    config = _pre_repos_dir_install(
        machine, monkeypatch, {"acme/app": a, "acme/api": b}
    )
    assert config["repos_dir"] == str(machine["home"] / "autop" / "repos")
    assert config["repos"] == {
        "acme/api": {"workspace": str(b)},
        "acme/app": {"workspace": str(a)},
    }
    assert "do not share one parent directory" in capsys.readouterr().out


def test_build_pins_the_compose_file_to_the_local_image_id(
    machine, monkeypatch, capsys, tmp_path
):
    """A local build is never pulled and has no registry digest; the compose
    file pins its image id instead — and the operator is told a silent,
    minutes-long build has started."""
    checkout = tmp_path / "checkout"
    (checkout / "deploy").mkdir(parents=True)
    (checkout / "deploy" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    monkeypatch.chdir(checkout)
    given = answers(machine, build=True, image=None)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    order = [" ".join(c["argv"]) for c in machine["calls"]]
    assert any("docker build" in c for c in order)
    assert not any("docker pull" in c for c in order)
    assert IMAGE_ID in spot_of(machine).compose.read_text()
    out = capsys.readouterr().out
    assert str(checkout) in out
    assert f"Build the runner image from {checkout}: done in" in out


def test_build_outside_a_checkout_says_so_instead_of_failing_at_docker(
    machine, monkeypatch, capsys, tmp_path
):
    """The build context is the working directory, so `--build` anywhere else
    produced a bare `docker build failed:`."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    code = wizard.run_setup(
        answers(machine, build=True, image=None),
        run=machine["run"],
        sleep=lambda _s: None,
    )
    assert code == 1
    out = capsys.readouterr().out
    assert str(elsewhere / "deploy" / "Dockerfile") in out
    assert "autop-dev/runner" in out
    assert "no checkout" in out
    assert not any("build" in c["argv"] for c in machine["calls"])
    # Caught beside preflight, so the machine looks exactly as it did before.
    assert not spot_of(machine).config.exists()


def test_preflight_says_what_it_verified_so_an_install_log_records_it(machine, capsys):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("Checked:"))
    assert "platform " in line
    assert "not root" in line
    assert "docker 27.3.1" in line
    assert "compose 2.29.1" in line


@pytest.mark.parametrize(
    ("enrolled_mode", "wanted_mode"),
    [("container", "direct-host"), ("direct-host", "container")],
)
def test_switching_execution_mode_says_the_credential_is_per_mode(
    machine, monkeypatch, capsys, enrolled_mode, wanted_mode
):
    """Per-mode layouts (D64) mean the other mode's credential cannot be used;
    without this the operator only sees 'token cannot be read'."""
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    other = wizard.layout(
        enrolled_mode,
        root=machine["home"] / ".autop",
        home=machine["home"] / "autop",
    )
    other.credential.parent.mkdir(parents=True, exist_ok=True)
    other.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    other.credential.chmod(0o600)

    code = wizard.run_setup(
        answers(machine, mode=wanted_mode, token=None),
        run=machine["run"],
        sleep=lambda _s: None,
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "per execution mode" in out
    assert str(other.credential) in out
    assert "new enrollment token" in out


def test_agent_homes_are_group_writable_but_runner_state_stays_private(machine):
    """Agent homes are shared by the two accounts; runner state stays 0700."""
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    assert not (machine["home"] / ".autop").exists()
    assert spot.state == machine["home"] / "autop" / "runner"
    assert stat.S_IMODE(spot.state.stat().st_mode) == 0o700
    assert stat.S_IMODE(spot.agent_home.stat().st_mode) == 0o770
    assert stat.S_IMODE(spot.codex_home.stat().st_mode) == 0o770


@pytest.mark.parametrize(
    ("system", "drain"),
    [
        ("Darwin", "launchctl kill SIGTERM gui/$(id -u)/dev.autop.runner"),
        ("Linux", "systemctl --user stop autop-runner"),
    ],
)
def test_a_direct_host_install_is_told_how_to_drain_and_remove_itself(
    machine, monkeypatch, capsys, system, drain
):
    """The drain command existed only in a comment inside a file the operator is
    told not to hand-edit."""
    monkeypatch.setenv("HOME", str(machine["home"]))  # launchd/systemd unit paths
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(wizard.platform, "system", lambda: system)
    assert (
        wizard.run_setup(
            answers(machine, mode="direct-host"),
            run=machine["run"],
            sleep=lambda _s: None,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert f"drain       {drain}" in out
    assert "upgrade     autop runner setup --upgrade" in out
    remove = "launchctl bootout" if system == "Darwin" else "systemctl --user disable"
    assert remove in out
    assert "revoke the runner in the console" in out


def test_upgrade_drains_repins_and_starts_without_a_token(machine):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    machine["calls"].clear()
    spot.compose.write_text("the compose file the running runner started on\n")
    at_stop: list[str] = []

    def run(argv, **kwargs):
        if argv[-1:] == ["stop"]:
            at_stop.append(spot.compose.read_text())
        return machine["run"](argv, **kwargs)

    given = dataclasses.replace(answers(machine), token=None, upgrade=True)
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0

    order = [" ".join(c["argv"]) for c in machine["calls"]]
    # Drain first, then re-pin: the pull may come earlier (it does not touch
    # the running container), the compose rewrite may not.
    assert at_stop == ["the compose file the running runner started on\n"]
    assert DIGEST_REF in spot.compose.read_text()
    assert any(c.endswith("up -d") for c in order)
    # argv elements, not the joined string: a tmp_path whose name contains
    # "enroll" would otherwise match every `docker compose -f <path>` call.
    assert not any("enroll" in c["argv"] for c in machine["calls"])


def _helper_unit(home, system):
    if system == "Darwin":
        return home / "Library" / "LaunchAgents" / "dev.autop.helper.plist"
    return home / ".config" / "systemd" / "user" / "autop-helper.service"


def _helper_installs(calls):
    return [
        i
        for i, c in enumerate(calls)
        if c["argv"][-1].endswith(("dev.autop.helper.plist", "autop-helper.service"))
    ]


# What each installer prints (spec 028 Assumptions) and where it keeps its
# venvs; the running interpreter's prefix decides which one owns the command.
_OWNERS = {
    "uv": ("/opt/uv/tools/autop-runner", ("uv",)),
    "pipx": ("/home/op/.local/pipx/venvs/autop-runner", ("pipx",)),
    "venv": (str(wizard.selfupdate.VENV), ()),
    "unknown": ("/src/runner/.venv", ("uv", "pipx")),  # a developer checkout
}


def _owned_by(machine, monkeypatch, kind):
    """The real `selfupdate.detect` against scripted `uv`/`pipx` answers."""
    prefix, tools = _OWNERS[kind]
    monkeypatch.setattr(
        wizard.selfupdate,
        "detect",
        functools.partial(
            wizard.selfupdate.detect,
            prefix=prefix,
            which=lambda name: f"/usr/local/bin/{name}" if name in tools else None,
        ),
    )
    answers_ = {
        ("uv", "tool", "list"): "autop-runner v0.2.2\n- autop\n",
        ("uv", "tool", "dir"): "/opt/uv/tools\n",
        ("pipx", "list", "--short"): "autop-runner 0.2.2\n",
        ("pipx", "environment", "--value", "PIPX_LOCAL_VENVS"): (
            "/home/op/.local/pipx/venvs\n"
        ),
    }

    def run(argv, **kwargs):
        if tuple(argv) in answers_:
            machine["calls"].append({"argv": list(argv), **kwargs})
            out = answers_[tuple(argv)]
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        return machine["run"](argv, **kwargs)

    return run


@pytest.mark.parametrize("kind", ["uv", "pipx", "venv", "unknown"])
def test_a_container_install_writes_helper_json_and_installs_the_helper(
    machine, monkeypatch, capsys, kind
):
    run = _owned_by(machine, monkeypatch, kind)
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 0
    spot = spot_of(machine)
    path = spot.host_state / "helper.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    record = json.loads(path.read_text())
    assert json.loads((spot.state / "helper.json").read_text()) == {"installer": kind}
    assert record["installer"] == kind
    assert record["autop"] == str(wizard._autop_path())
    assert record["version"] == wizard.__version__
    assert record["installed_at"].endswith("+00:00")
    assert record["previous"] is None
    system = wizard.platform.system()
    unit = _helper_unit(machine["home"], system)
    assert unit.is_file()
    assert str(machine["home"] / "autop") in unit.read_text()
    calls = machine["calls"]
    up = max(i for i, c in enumerate(calls) if c["argv"][-2:] == ["up", "-d"])
    installs = _helper_installs(calls)
    assert len(installs) == 1
    assert installs[0] > up  # after the runner has started
    assert all(c["argv"][0] != "sudo" for c in calls)
    out = capsys.readouterr().out
    log = wizard.service.helper_log(system, machine["home"])
    assert f"  helper      {unit} · log {log}" in out
    assert "Install the runner helper" in out


def test_the_helper_unit_keeps_the_docker_setup_resolved_outside_the_fixed_path(
    machine, monkeypatch
):
    """Docker Desktop's `~/.docker/bin` is on no fixed list: the helper must
    run the `docker` setup ran with, or no restart can execute."""
    docker = machine["home"] / ".docker" / "bin" / "docker"
    real = wizard.shutil.which
    monkeypatch.setattr(
        wizard.shutil,
        "which",
        lambda name, *a, **k: str(docker) if name == "docker" else real(name, *a, **k),
    )
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    text = _helper_unit(machine["home"], wizard.platform.system()).read_text()
    assert f"{docker.parent}:" in text


def test_a_helper_the_supervisor_refuses_fails_setup_instead_of_reporting_it(
    machine, capsys
):
    def run(argv, **kwargs):
        if argv[:1] in (["launchctl"], ["systemctl"]) and "bootout" not in argv:
            err = "Failed to connect to bus: No medium found\n"
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=err)
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == (
        wizard.EXIT_CONFIG
    )
    out = capsys.readouterr().out
    assert "setup: `" in out
    assert "No medium found" in out
    assert "helper      " not in out


def test_under_the_helpers_upgrade_the_unit_is_written_but_not_reloaded(
    machine, monkeypatch
):
    """The helper running an unattended upgrade is the service a reload would
    kill (control spec 028 US7); it re-executes itself instead."""
    monkeypatch.setenv(wizard.helper.UNATTENDED, "1")
    run = machine["run"]
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 0
    system = wizard.platform.system()
    assert _helper_unit(machine["home"], system).is_file()
    # systemd's `enable --now` leaves the running helper alone; launchd's
    # `bootout` would not.
    assert len(_helper_installs(machine["calls"])) == (system != "Darwin")
    assert not any(c["argv"][:2] == ["launchctl", "bootout"] for c in machine["calls"])
    record = json.loads((spot_of(machine).host_state / "helper.json").read_text())
    assert record["version"] == wizard.__version__


def test_a_direct_host_install_installs_no_helper(machine, monkeypatch, capsys):
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    assert (
        wizard.run_setup(
            answers(machine, mode="direct-host"),
            run=machine["run"],
            sleep=lambda _s: None,
        )
        == 0
    )
    assert _helper_installs(machine["calls"]) == []
    assert not list(machine["home"].rglob("helper.json"))
    for system in ("Darwin", "Linux"):
        assert not _helper_unit(machine["home"], system).exists()
    out = capsys.readouterr().out
    assert "helper      " not in out
    assert "Install the runner helper" not in out


def test_a_rerun_rewrites_helper_json_keeping_previous(machine, monkeypatch):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)
    previous = {"version": "0.2.1", "image": DIGEST_REF}
    path = spot.host_state / "helper.json"
    path.write_text(
        json.dumps(
            {
                "installer": "pipx",
                "autop": "/old/bin/autop",
                "version": "0.2.1",
                "installed_at": "2026-10-01T00:00:00+00:00",
                "previous": previous,
            }
        )
    )
    monkeypatch.setattr(wizard, "_autop_path", lambda: pathlib.Path("/new/bin/autop"))
    monkeypatch.setattr(wizard, "__version__", "9.9.9")
    run = _owned_by(machine, monkeypatch, "uv")
    machine["calls"].clear()
    given = dataclasses.replace(
        answers(machine), token=None, upgrade=True, no_self_update=True
    )
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    record = json.loads(path.read_text())
    assert record["autop"] == "/new/bin/autop"
    assert record["version"] == "9.9.9"
    assert record["installer"] == "uv"
    assert record["previous"] == previous
    assert record["installed_at"] != "2026-10-01T00:00:00+00:00"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    unit = _helper_unit(machine["home"], wizard.platform.system())
    assert "/new/bin/autop" in unit.read_text()
    assert len(_helper_installs(machine["calls"])) == 1


def test_an_older_plane_falls_back_to_asking(machine):
    machine["plane"].offer = None
    given = answers(
        machine, name="hand-named", repos=["autop-dev/atc-alpha"], runtimes=["claude"]
    )
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    assert json.loads(spot_of(machine).config.read_text())["name"] == "hand-named"


def test_unmet_prerequisites_exit_3_and_write_nothing(machine, monkeypatch):
    monkeypatch.setattr(
        wizard.preflight,
        "checks",
        lambda mode, **kw: [
            wizard.preflight.Check("docker", False, "Docker is not installed")
        ],
    )
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 3
    )
    assert not spot_of(machine).config.exists()


def test_a_token_that_is_not_an_enrollment_token_is_refused(machine):
    assert (
        wizard.run_setup(
            answers(machine, token="autop_runner_wrong"),
            run=machine["run"],
            sleep=lambda _s: None,
        )
        == 1
    )
    assert not spot_of(machine).config.exists()


def test_cli_exposes_setup(monkeypatch):
    seen = {}

    def fake_run_setup(given, **kwargs):
        seen["answers"] = given
        return 0

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)
    assert (
        cli.main(["runner", "setup", "--url", "https://api.autop.test", "--yes"]) == 0
    )
    assert seen["answers"].url == "https://api.autop.test"
    assert seen["answers"].assume_yes is True
    assert seen["answers"].mode == "container"


# ── spec 022 US2: one engine-visible root, migration; spec 027 US3: no identity


def _enroll_file(spot):
    spot.credential.parent.mkdir(parents=True, exist_ok=True)
    spot.credential.write_text(
        json.dumps(
            {
                "url": "https://api.autop.test",
                "runner_id": "r-1",
                "token": "autop_runner_x",
            }
        )
    )
    spot.credential.chmod(0o600)


def test_a_machine_without_a_git_identity_installs_under_yes(
    machine, monkeypatch, capsys
):
    """S3.1 (FR-013): no `user.name` or `user.email` anywhere; `--yes` asks
    for neither and completes, and nothing identity-shaped is written."""
    home = machine["home"] / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # no ~/.gitconfig at all
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    spot = spot_of(machine)
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    out = capsys.readouterr().out
    assert "Commit name" not in out and "Commit email" not in out
    assert "commit identity" not in out.lower()
    assert not (spot.state / "gitconfig").exists()
    assert ".gitconfig" not in spot.compose.read_text()


def test_a_legacy_gitconfig_is_removed_with_one_line(machine, capsys):
    """S3.3 (FR-015): the identity an earlier release rendered into the state
    directory is removed, and one printed line names it."""
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    legacy.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n")
    legacy.chmod(0o600)
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    assert not legacy.exists()
    lines = [
        line for line in capsys.readouterr().out.splitlines() if str(legacy) in line
    ]
    assert lines == [
        f"Removed {legacy}: the commit identity now comes from Autop with each job."
    ]


def test_a_failed_probe_leaves_a_legacy_gitconfig_for_the_installed_runner(
    machine, capsys
):
    """The installed runner's compose file still binds it until the rewrite:
    a run that stops at the probe must leave that runner able to restart."""
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    legacy.write_text("[user]\n\tname = Old\n")

    def phantom(argv):
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    code = wizard.run_setup(
        answers(machine), run=_colima(machine, phantom), sleep=lambda _s: None
    )
    assert code == 3
    assert legacy.read_text() == "[user]\n\tname = Old\n"
    assert "Removed" not in capsys.readouterr().out


def test_a_legacy_gitconfig_stays_until_the_container_is_recreated(machine):
    """A run that fails after the compose rewrite but before `compose up`
    leaves the old container bound to the file: it stays for the next run."""
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    legacy.write_text("[user]\n\tname = Old\n")

    def run(argv, **kwargs):
        if argv[:2] == ["docker", "compose"] and "up" in argv:
            assert legacy.exists()  # still there while the old container runs
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom\n")
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 1
    assert spot.compose.exists() and ".gitconfig" not in spot.compose.read_text()
    assert legacy.read_text() == "[user]\n\tname = Old\n"


def test_a_legacy_gitconfig_goes_once_recreated_even_if_registration_fails(
    machine, monkeypatch, capsys
):
    """FR-015: once `compose up` has recreated the container, nothing binds
    the file any more; a runner that then never registers does not keep it."""
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    legacy.write_text("[user]\n\tname = Old\n")

    def never(spot, **kwargs):
        raise wizard.container.NotRegistered("the runner did not register")

    monkeypatch.setattr(wizard.container, "wait_registered", never)
    code = wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
    assert code == wizard.EXIT_CONFIG
    assert not legacy.exists()
    out = capsys.readouterr().out
    assert f"Removed {legacy}: " in out
    assert "setup: the runner did not register" in out


def test_a_legacy_gitconfig_that_cannot_be_removed_fails_setup(
    machine, monkeypatch, capsys
):
    """FR-015: setup does not report success while the file is left behind;
    it names the file and the remedy, and a re-run resumes."""
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    legacy.write_text("[user]\n\tname = Old\n")
    real_unlink = pathlib.Path.unlink

    def refuse(self, *args, **kwargs):
        if self == legacy:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", refuse)
    code = wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
    assert code == wizard.EXIT_CONFIG
    assert legacy.exists()
    out = capsys.readouterr().out
    assert f"setup: cannot remove {legacy}: " in out and "Permission denied" in out
    assert "remove it yourself and re-run" in out
    assert "run `" in out and "again to resume" in out


@pytest.mark.parametrize("shape", ["directory", "symlink"])
def test_only_a_regular_legacy_gitconfig_is_removed(machine, capsys, shape):
    spot = spot_of(machine)
    spot.state.mkdir(parents=True, mode=0o700)
    legacy = spot.state / "gitconfig"
    if shape == "directory":
        legacy.mkdir()
    else:
        target = machine["home"] / "elsewhere"
        target.write_text("kept\n")
        legacy.symlink_to(target)
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    assert legacy.is_dir() if shape == "directory" else legacy.is_symlink()
    assert "Removed" not in capsys.readouterr().out


def _legacy_install(machine):
    legacy = machine["home"] / ".autop" / "container"
    legacy.mkdir(parents=True)
    (legacy / "runner.json").write_text(
        wizard.runner_json(
            name="macmini-1",
            max_concurrent_jobs=1,
            repos={},
            runtimes=["claude"],
            repos_dir=machine["clones"],
        )
    )
    (legacy / "compose.yml").write_text("name: autop-runner\n")
    (legacy / "agent-home").mkdir()
    _enroll_file(
        dataclasses.replace(
            spot_of(machine), credential=legacy / "runner-credential.json"
        )
    )
    return legacy


@pytest.mark.parametrize("explicit_repos_dir", [True, False])
def test_a_legacy_install_is_moved_after_a_drain(machine, capsys, explicit_repos_dir):
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    code = wizard.run_setup(
        answers(
            machine,
            token=None,
            repos_dir=machine["clones"] if explicit_repos_dir else None,
        ),
        run=_shared_install_docker(machine, legacy),
        sleep=lambda _s: None,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"Moving the runner state from {legacy} to {spot.state}" in out
    assert "Drain the running runner" in out
    order = [c["argv"] for c in machine["calls"]]
    stop = ["docker", "stop", "--time", "3900", "a" * 64]
    assert stop in order
    up = ["docker", "compose", "-f", str(spot.compose), "up", "-d"]
    assert order.index(stop) < order.index(up)
    assert not legacy.exists()
    assert json.loads(spot.credential.read_text())["token"] == "autop_runner_x"
    assert (spot.agent_home).is_dir()
    assert stat.S_IMODE(spot.state.stat().st_mode) == 0o700
    # The moved credential is reused: no token, no enrollment.
    assert not any("enroll" in argv for argv in order)
    assert "Keeping the runner credential" in out
    assert ".gitconfig" not in spot.compose.read_text()
    assert json.loads(spot.config.read_text())["repos_dir"] == str(machine["clones"])
    assert f"{machine['clones']}:{machine['clones']}" in spot.compose.read_text()
    assert not (machine["home"] / "autop" / "repos").exists()


def test_both_layouts_present_uses_the_new_one_and_names_the_old(machine, capsys):
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    spot.state.mkdir(parents=True)
    _enroll_file(spot)
    given = answers(machine, token=None, name="macmini-2", repos=["a/b"])
    code = wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None)
    assert code == 0
    assert json.loads(spot.config.read_text())["name"] == "macmini-2"
    out = capsys.readouterr().out
    line = f"{legacy} is an older install left in place; {spot.state} is used."
    assert out.count(line) == 1
    assert "Moving the runner state" not in out
    assert legacy.is_dir()
    assert not any(str(legacy) in " ".join(c["argv"]) for c in machine["calls"])


def test_direct_host_never_migrates_the_container_state(machine, monkeypatch):
    legacy = _legacy_install(machine)
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(wizard, "_enroll_here", lambda *a: None)
    wizard.run_setup(
        answers(machine, mode="direct-host"),
        run=machine["run"],
        sleep=lambda _s: None,
    )
    assert (legacy / "runner.json").exists()
    assert not spot_of(machine).state.exists()
    assert not any(
        "stop" in c["argv"] and str(legacy) in " ".join(c["argv"])
        for c in machine["calls"]
    )


def test_home_appears_in_the_summary_and_resume_hint(machine, capsys):
    home = machine["home"] / "work" / "autop"
    given = answers(machine, home=home, repos_dir=None)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    assert f"  home        {home}" in out
    assert f"  upgrade     autop runner setup --upgrade --home {home}" in out
    spot = wizard.layout("container", home=home)
    assert spot.config.exists()
    # The clones default to <home>/repos.
    assert json.loads(spot.config.read_text())["repos_dir"] == str(
        (home / "repos").resolve()
    )
    assert f"--home {home}" in wizard._resume(given)
    assert "--home" not in wizard._resume(answers(machine, home=wizard.HOME))


def test_a_failed_migration_move_aborts_with_a_way_forward(
    machine, monkeypatch, capsys
):
    legacy = _legacy_install(machine)
    _rename_fails(monkeypatch, legacy, errno.EROFS, "read-only file system")
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 1
    out = capsys.readouterr().out
    assert f"cannot move {legacy}" in out
    assert "read-only file system" in out
    assert (legacy / "runner.json").exists()


def _rename_fails(monkeypatch, legacy, code, message):
    """`os.rename` of the legacy directory fails with `code`; any other rename
    (the staging directory's, the atomic writes') still happens."""
    real = os.rename

    def rename(src, dst):
        if pathlib.Path(src) == legacy:
            raise OSError(code, message)
        real(src, dst)

    monkeypatch.setattr(wizard.os, "rename", rename)


def test_a_cross_filesystem_migration_copies_then_publishes(
    machine, monkeypatch, capsys
):
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    _rename_fails(monkeypatch, legacy, errno.EXDEV, "cross-device link")
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 0
    assert not legacy.exists()
    assert not _stagings(spot)
    assert json.loads(spot.credential.read_text())["token"] == "autop_runner_x"
    assert spot.agent_home.is_dir()
    assert not any("enroll" in c["argv"] for c in machine["calls"])


def test_a_cross_filesystem_migration_aborts_while_the_old_path_remains(
    machine, monkeypatch, capsys
):
    """FR-016: the old path no longer existing is part of the move; a copy
    whose source cannot be removed is reported as a failed migration, and
    nothing is started from it."""
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    _rename_fails(monkeypatch, legacy, errno.EXDEV, "cross-device link")
    real_rmtree = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if pathlib.Path(path) == legacy:
            raise OSError(errno.EACCES, "permission denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(wizard.shutil, "rmtree", rmtree)
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 1
    out = capsys.readouterr().out
    assert f"cannot remove {legacy}" in out
    assert "permission denied" in out
    assert legacy.exists()
    assert not _stagings(spot)
    copied = spot.state / "runner-credential.json"
    assert json.loads(copied.read_text())["token"] == "autop_runner_x"
    assert stat.S_IMODE(spot.state.stat().st_mode) == 0o700
    assert not any("up" in c["argv"] for c in machine["calls"])


def _stagings(spot):
    return sorted(spot.state.parent.glob(spot.state.name + ".migrating-*"))


def test_a_cross_filesystem_copy_never_touches_a_directory_it_did_not_make(
    machine, monkeypatch
):
    """An unrelated `<home>/runner.migrating` keeps its contents, whether the
    copy succeeds or fails: the staging directory is a fresh name."""
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    spot.state.parent.mkdir(parents=True, exist_ok=True)
    unrelated = spot.state.with_name("runner.migrating")
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("mine")
    _rename_fails(monkeypatch, legacy, errno.EXDEV, "cross-device link")
    real_copy2 = shutil.copy2

    def fail(src, dst, *args, **kwargs):
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(wizard.shutil, "copy2", fail)
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 1
    assert (unrelated / "keep.txt").read_text() == "mine"
    assert not _stagings(spot)

    monkeypatch.setattr(wizard.shutil, "copy2", real_copy2)
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 0
    assert (unrelated / "keep.txt").read_text() == "mine"
    assert not _stagings(spot)
    assert not legacy.exists()


def test_a_cross_filesystem_copy_lands_only_in_a_private_directory(
    machine, monkeypatch
):
    """Constitution II: under a permissive umask, the credential is never
    copied into a directory others can enter — the staging directory is 0700
    before the first copy, and stays so while the copy runs."""
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    os.chmod(legacy, 0o755)
    _rename_fails(monkeypatch, legacy, errno.EXDEV, "cross-device link")
    seen = []

    def guarded(real):
        def copy(src, dst, *args, **kwargs):
            (staging,) = _stagings(spot)
            assert pathlib.Path(dst).parent == staging
            assert stat.S_IMODE(staging.stat().st_mode) == 0o700
            seen.append(pathlib.Path(dst).name)
            result = real(src, dst, *args, **kwargs)
            assert stat.S_IMODE(staging.stat().st_mode) == 0o700
            return result

        return copy

    monkeypatch.setattr(wizard.shutil, "copy2", guarded(shutil.copy2))
    monkeypatch.setattr(wizard.shutil, "copytree", guarded(shutil.copytree))
    old_umask = os.umask(0o022)
    try:
        code = wizard.run_setup(
            answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
        )
    finally:
        os.umask(old_umask)
    assert code == 0
    assert "runner-credential.json" in seen
    assert stat.S_IMODE(spot.state.stat().st_mode) == 0o700
    assert json.loads(spot.credential.read_text())["token"] == "autop_runner_x"


def test_a_copy_failing_part_way_leaves_no_destination_and_retries(
    machine, monkeypatch, capsys
):
    """A partial `<home>/runner` would be taken for the active install on the
    next run, skipping the migration (FR-016)."""
    legacy = _legacy_install(machine)
    spot = spot_of(machine)
    _rename_fails(monkeypatch, legacy, errno.EXDEV, "cross-device link")
    real_copy2 = shutil.copy2

    def copy_then_fail(src, dst, *args, **kwargs):
        real_copy2(src, dst, *args, **kwargs)
        if pathlib.Path(src).name == "runner-credential.json":
            assert pathlib.Path(dst).exists()  # copying had begun
            raise OSError(errno.ENOSPC, "no space left on device")
        return dst

    monkeypatch.setattr(wizard.shutil, "copy2", copy_then_fail)
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 1
    assert "no space left on device" in capsys.readouterr().out
    assert not spot.state.exists()
    assert not _stagings(spot)
    assert (legacy / "runner-credential.json").exists()

    # The next run still sees only the legacy install, and migrates it.
    monkeypatch.setattr(wizard.shutil, "copy2", real_copy2)
    code = wizard.run_setup(
        answers(machine, token=None), run=machine["run"], sleep=lambda _s: None
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"Moving the runner state from {legacy} to {spot.state}" in out
    assert "Keeping the runner credential" in out
    assert not legacy.exists()
    assert not _stagings(spot)


# ── US3: engine identification and the root probe ────────────────────────────


def _probe_calls(machine):
    return [
        c
        for c in machine["calls"]
        if c["argv"][:2] == ["docker", "run"]
        and wizard.container.PROBE_SCRIPT in c["argv"]
    ]


def _leftover_markers(*directories):
    return [
        p.name
        for d in directories
        if d.exists()
        for p in d.iterdir()
        if p.name.startswith(".autop-probe-")
    ]


def test_the_probe_runs_before_the_token_and_before_any_config_file(machine):
    spot = spot_of(machine)
    seen: dict = {}

    def run(argv, **kwargs):
        if argv[:2] == ["docker", "run"]:
            seen["config"] = spot.config.exists()
            seen["compose"] = spot.compose.exists()
            seen["plane"] = list(machine["plane"].requests)
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 0
    assert seen["config"] is False and seen["compose"] is False
    assert seen["plane"] == []  # no enrollment read before the probe passed
    order = [c["argv"] for c in machine["calls"]]
    probed = next(i for i, a in enumerate(order) if a[:2] == ["docker", "run"])
    pulled = next(i for i, a in enumerate(order) if a[:2] == ["docker", "pull"])
    assert pulled < probed
    assert machine["plane"].requests[0][0] == "/enrollment"
    assert _leftover_markers(spot.state, machine["clones"]) == []


def test_agent_mount_preflight_fails_before_an_installed_runner_is_drained(
    machine, capsys
):
    spot = spot_of(machine)
    assert spot.compose is not None
    spot.compose.parent.mkdir(parents=True, exist_ok=True)
    spot.compose.write_text("existing compose\n")

    def run(argv, **kwargs):
        if (
            argv[:2] == ["docker", "run"]
            and wizard.container.AGENT_MOUNT_PROBE_SCRIPT in argv
        ):
            machine["calls"].append({"argv": list(argv), **kwargs})
            return subprocess.CompletedProcess(
                argv, 0, stdout="UNREADABLE agent\n", stderr=""
            )
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    assert not any(
        call["argv"][:2] == ["docker", "compose"] and "stop" in call["argv"]
        for call in machine["calls"]
    )
    assert not any(call["argv"][:2] == ["docker", "stop"] for call in machine["calls"])
    out = capsys.readouterr().out
    assert "Docker Desktop 4.34.2 cannot provide a bind mount" in out
    assert "stopped before draining" in out
    assert "direct-host uses this user's shared account" in out


def _interactive_events(machine, monkeypatch):
    """An operator at a terminal: every hidden prompt and every probe run is
    recorded in order, and the token is typed at the prompt."""
    events: list[str] = []

    def secret(self, question):
        events.append(f"secret {question}")
        return ENROLL

    monkeypatch.setattr(wizard.Prompter, "secret", secret)
    monkeypatch.setattr(
        wizard.Prompter,
        "open",
        classmethod(
            lambda cls, *, assume_yes: cls(
                interactive=True, reader=io.StringIO(""), writer=io.StringIO()
            )
        ),
    )
    return events


def test_an_interactive_run_asks_for_the_token_only_after_the_probe(
    machine, monkeypatch
):
    events = _interactive_events(machine, monkeypatch)

    def probe(argv):
        events.append("probe")
        return probe_like_a_container(argv)

    code = wizard.run_setup(
        answers(machine, token=None, assume_yes=False),
        run=_colima(machine, probe),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert events == ["probe", "secret Enrollment token"]
    assert machine["plane"].requests[0][0] == "/enrollment"


def test_an_interactive_run_never_asks_for_the_token_when_the_probe_fails(
    machine, monkeypatch
):
    events = _interactive_events(machine, monkeypatch)

    def phantom(argv):
        events.append("probe")
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    spot = spot_of(machine)
    code = wizard.run_setup(
        answers(machine, token=None, assume_yes=False),
        run=_colima(machine, phantom),
        sleep=lambda _s: None,
    )
    assert code == 3
    assert events == ["probe"]  # no token prompt after the failed probe
    assert machine["plane"].requests == []
    assert not spot.config.exists() and not spot.compose.exists()


PROJECTS_YAML = """\
# Number of CPUs to be allocated to the virtual machine.
# Default: 2
cpu: 2
memory: 2
vmType: vz
mountType: virtiofs
# Colima default behaviour: $HOME is mounted writable.
mounts:
  - location: ~/Projects
    writable: true
docker: {}
"""


SHARED_DISCOVERY = [
    "docker",
    "ps",
    "--all",
    "--quiet",
    "--no-trunc",
    "--filter",
    "label=com.docker.compose.project=autop-runner",
    "--filter",
    "label=com.docker.compose.service=runner",
]


def _colima(
    machine,
    probe,
    *,
    yaml=PROJECTS_YAML,
    running="",
    status="Running",
    profile="default",
    context="colima",
    listing=None,
):
    """Colima as the engine: its socket and `docker info` name, the profile's
    `colima.yaml` (`~/Projects` writable), `colima list --json` (`listing`, or
    the profile alone sized as `docker info` says), and every
    `colima`/`brew`/`docker ps` call recorded."""
    profile_dir = machine["home"] / ".colima" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    if yaml is not None:
        (profile_dir / "colima.yaml").write_text(yaml)

    def run(argv, **kwargs):
        text = " ".join(argv)
        # `docker ps`, or `docker -H <socket> ps` before a context exists.
        ps = argv[0] == "docker" and "ps" in argv[1:4]
        if argv[:2] == ["docker", "run"] and wizard.container.PROBE_SCRIPT in argv:
            machine["calls"].append({"argv": list(argv), **kwargs})
            return probe(argv)
        if argv[0] in {"colima", "brew"} or ps:
            machine["calls"].append({"argv": list(argv), **kwargs})
        if text == "colima list --json":
            entries = listing or [
                {"name": profile, "status": status, "cpus": 4, "memory": 8000000000}
            ]
            lines = "".join(json.dumps(e) + "\n" for e in entries)
            return subprocess.CompletedProcess(argv, 0, stdout=lines)
        if ps:
            # This fixture has no existing runner install. The migration query
            # selects runner IDs; the Colima restart query lists all names.
            output = "" if argv == SHARED_DISCOVERY else running
            return subprocess.CompletedProcess(argv, 0, stdout=output)
        if argv[0] in {"colima", "brew"}:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if text == "docker context show":
            return subprocess.CompletedProcess(argv, 0, stdout=context + "\n")
        if argv[:3] == ["docker", "context", "inspect"]:
            sock = f"unix://{machine['home']}/.colima/{profile}/docker.sock\n"
            return subprocess.CompletedProcess(argv, 0, stdout=sock)
        if argv[:2] == ["docker", "info"]:
            info = "Ubuntu 24.04.4 LTS\tcolima\t4\t8000000000\t[]\t/var/lib/docker"
            return subprocess.CompletedProcess(argv, 0, stdout=info + "\n")
        if "{{.Server.Platform.Name}}" in text:
            return subprocess.CompletedProcess(
                argv, 0, stdout="Docker Engine - Community\n"
            )
        return machine["run"](argv, **kwargs)

    return run


def test_a_probe_failure_exits_3_without_a_token_or_config_file(machine, capsys):
    def phantom(argv):
        # The VM made its own empty directory: no marker in it.
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    spot = spot_of(machine)
    code = wizard.run_setup(
        answers(machine), run=_colima(machine, phantom), sleep=lambda _s: None
    )
    assert code == 3
    assert machine["plane"].requests == []  # the token was never used
    assert not spot.config.exists() and not spot.compose.exists()
    assert not (spot.state / "gitconfig").exists()
    assert _leftover_markers(spot.state, machine["clones"]) == []
    out = capsys.readouterr().out
    assert f"{spot.state} is not visible to Colima (profile default)" in out
    assert f"--mount {machine['home'] / 'autop'}:w" in out
    assert f"colima ssh -- sudo rm -rf {spot.state}" in out
    assert "no configuration file was written" in out
    assert "autop runner setup --url https://api.autop.test" in out
    assert not any("enroll" in c["argv"] for c in machine["calls"])


def _real_probe(machine, before=None, after=None):
    """`machine`'s docker, with the probe's own script run on the host."""

    def run(argv, **kwargs):
        if argv[:2] != ["docker", "run"] or wizard.container.PROBE_SCRIPT not in argv:
            return machine["run"](argv, **kwargs)
        machine["calls"].append({"argv": list(argv), **kwargs})
        sources = [
            pathlib.Path(argv[i + 1].rsplit(":", 1)[0])
            for i, a in enumerate(argv)
            if a == "-v"
        ]
        markers = list(zip(sources, argv[-2:], strict=True))
        if before:
            before(markers)
        try:
            return run_on_host(argv)
        finally:
            if after:
                after(markers)

    return run


def test_the_real_probe_script_passes_on_a_root_the_engine_sees(machine):
    spot = spot_of(machine)
    modes = []

    def placed(markers):
        modes.extend(stat.S_IMODE((d / m).stat().st_mode) for d, m in markers)

    run = _real_probe(machine, before=placed)
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 0
    assert modes == [0o600, 0o600]  # private markers, read inside
    assert _leftover_markers(spot.state, machine["clones"]) == []
    assert spot.compose.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes through any mode")
def test_the_real_probe_script_fails_on_a_read_only_mount(machine, capsys):
    # The engine shows the clones directory read-only; the host's is writable.
    spot = spot_of(machine)
    run = _real_probe(
        machine,
        before=lambda _m: machine["clones"].chmod(0o500),
        after=lambda _m: machine["clones"].chmod(0o700),
    )
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert f"shows {machine['clones']}" in out
    assert "cannot write a file there that you own" in out
    assert machine["plane"].requests == []
    assert not spot.config.exists() and not spot.compose.exists()
    assert not (spot.state / "gitconfig").exists()
    assert _leftover_markers(spot.state, machine["clones"]) == []


def test_a_probe_that_writes_files_this_user_does_not_own_fails(
    machine, monkeypatch, capsys
):
    real_getuid = os.getuid
    probe_ran = []

    def probe(argv):
        probe_ran.append(True)
        return probe_like_a_container(argv)

    # The container's files appear owned by someone else on the host.
    monkeypatch.setattr(wizard.os, "getuid", lambda: real_getuid() + 1)
    code = wizard.run_setup(
        answers(machine), run=_colima(machine, probe), sleep=lambda _s: None
    )
    assert probe_ran and code == 3
    out = capsys.readouterr().out
    assert "cannot write" in out and "owned by uid" in out
    assert _leftover_markers(spot_of(machine).state, machine["clones"]) == []


def test_a_written_file_that_cannot_be_removed_keeps_the_diagnosis(
    machine, monkeypatch, capsys
):
    # A badly mapped mount hands the written-back file to another uid, and a
    # sticky clones directory then refuses to let this user remove it.
    real_getuid = os.getuid
    real_unlink = pathlib.Path.unlink

    def unlink(self, missing_ok=False):
        if self.name.startswith(".autop-probe-") and self.name.endswith(".w"):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(wizard.os, "getuid", lambda: real_getuid() + 1)
    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    spot = spot_of(machine)
    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "Traceback" not in out
    # The diagnosis and its remedy first, then what was left, then the resume.
    diagnosis = out.index("cannot write a file there that you own")
    assert "owned by uid" in out
    stuck = [
        p for d in (spot.state, machine["clones"]) for p in d.glob(".autop-probe-*.w")
    ]
    assert len(stuck) == 2
    for path in stuck:
        assert f"The probe could not remove {path} (Operation not permitted)" in out
        assert f"sudo rm -f {path}" in out
        assert diagnosis < out.index(str(path) + " (Operation")
    assert out.rindex("autop runner setup --url https://api.autop.test") > max(
        out.index(f"sudo rm -f {p}") for p in stuck
    )
    # The private markers themselves were still removed.
    assert not [
        p
        for d in (spot.state, machine["clones"])
        for p in d.glob(".autop-probe-*")
        if not p.name.endswith(".w")
    ]
    assert machine["plane"].requests == []
    assert not spot.config.exists() and not spot.compose.exists()
    assert not (spot.state / "gitconfig").exists()


def test_a_denied_mount_is_explained_for_docker_desktop(machine, capsys):
    spot = spot_of(machine)

    def run(argv, **kwargs):
        if argv[:2] == ["docker", "run"] and wizard.container.PROBE_SCRIPT in argv:
            machine["calls"].append({"argv": list(argv), **kwargs})
            return subprocess.CompletedProcess(
                argv,
                125,
                stdout="",
                stderr="docker: Error response from daemon: Mounts denied: "
                f"The path {spot.state} is not shared from the host and is not "
                "known to Docker.\n",
            )
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert f"Docker Desktop 4.34.2 refused to mount {spot.state}" in out
    assert "Settings → Resources → File sharing" in out
    assert "`--home` under a shared directory (/Users on macOS)" in out
    assert machine["plane"].requests == []
    assert not spot.config.exists()
    assert _leftover_markers(spot.state, machine["clones"]) == []


def test_build_probes_the_local_image_id(machine, monkeypatch, tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "deploy").mkdir(parents=True)
    (checkout / "deploy" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    monkeypatch.chdir(checkout)
    given = answers(machine, build=True, image=None)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    (probe,) = _probe_calls(machine)
    assert probe["argv"][probe["argv"].index("-c") - 1] == IMAGE_ID


def test_direct_host_runs_no_engine_calls(machine, monkeypatch):
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(wizard.platform, "system", lambda: "Linux")
    given = answers(machine, mode="direct-host")
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    assert not [c for c in machine["calls"] if c["argv"][:1] == ["docker"]]


def test_an_in_container_missing_config_is_translated(machine, capsys):
    def run(argv, **kwargs):
        if argv[-2:] == ["up", "-d"]:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="config file not found: /home/autop/.autop/runner.json\n",
                stderr="",
            )
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 1
    out = capsys.readouterr().out
    state = spot_of(machine).state
    line = next(ln for ln in out.splitlines() if "does not see" in ln)
    assert f"The container does not see {state}" in line
    assert "mounts changed since the probe passed" in line
    assert "autop runner setup --url https://api.autop.test" in line
    assert out.index("does not see") < out.index("Nothing already done is lost")


def test_the_checked_line_names_the_engine(machine, capsys):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    line = next(
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Checked:")
    )
    assert "Docker Desktop 4.34.2" in line


def test_a_written_file_missing_on_the_host_never_prints_rm_rf(machine, capsys):
    def probe(argv):
        done = probe_like_a_container(argv)
        for written in spot_of(machine).state.glob(".autop-probe-*.w"):
            written.unlink()  # diverted: the container wrote somewhere else
        return done

    code = wizard.run_setup(
        answers(machine), run=_colima(machine, probe), sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "not on the host" in out and "rm -rf" not in out


def _answering(lines):
    """A probe container that prints `lines`, writing back the `.w` file of
    each `OK-W` it reports, so cleanup is checked on what it left."""

    def probe(argv):
        sources = [
            argv[i + 1].rsplit(":", 1)[0] for i, a in enumerate(argv) if a == "-v"
        ]
        pairs = zip(sources, argv[-2:], strict=True)
        tags = dict(zip(("state", "repos"), pairs, strict=True))
        for line in lines:
            if line.startswith("OK-W "):
                source, marker = tags[line.split()[1]]
                (pathlib.Path(source) / f"{marker}.w").touch()
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(lines) + "\n")

    return probe


@pytest.mark.parametrize(
    ("lines", "where", "says"),
    [
        (["UNREADABLE state"], "state", "cannot read the private file"),
        (
            ["OK state", "OK-W state", "UNREADABLE repos"],
            "repos",
            "cannot read the private file",
        ),
        (
            ["OK state", "UNWRITABLE state"],
            "state",
            "cannot write a file there that you own",
        ),
        (
            ["OK state", "OK-W state", "OK repos", "UNWRITABLE repos"],
            "repos",
            "cannot write a file there that you own",
        ),
    ],
)
def test_a_seen_but_unusable_root_exits_3_with_its_cause(
    machine, capsys, lines, where, says
):
    # S3.7: the engine sees the directory but cannot read, match or write it.
    spot = spot_of(machine)
    path = {"state": spot.state, "repos": machine["clones"]}[where]
    code = wizard.run_setup(
        answers(machine), run=_colima(machine, _answering(lines)), sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert f"Colima (profile default) shows {path}" in out and says in out
    assert f"--mount {machine['home'] / 'autop'}:w" in out
    assert "rm -rf" not in out  # the container read the marker: the host's own
    assert "no configuration file was written" in out
    assert "autop runner setup --url https://api.autop.test" in out
    assert machine["plane"].requests == []  # the token was never used
    assert not any("enroll" in c["argv"] for c in machine["calls"])
    assert not spot.config.exists() and not spot.compose.exists()
    assert not (spot.state / "gitconfig").exists()
    leftovers = [
        p.name
        for d in (spot.state, machine["clones"])
        for p in d.iterdir()
        if p.name.startswith(".autop-probe-")
    ]
    assert leftovers == []  # markers and written-back files alike


@pytest.mark.parametrize(
    "said",
    [
        "error: config file not found: /home/autop/.autop",
        "error: cannot read /home/autop/.autop/runner.json: Permission denied",
    ],
)
def test_a_start_that_never_registers_explains_the_unseen_state(
    machine, monkeypatch, capsys, said
):
    # S3.10 on the start path: either diagnostic survives the 90s wait.
    def run(argv, **kwargs):
        if "logs" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=said + "\n", stderr="")
        return machine["run"](argv, **kwargs)

    monkeypatch.setattr(
        wizard.container,
        "wait_registered",
        functools.partial(
            wizard.container.wait_registered, clock=itertools.count(0, 100).__next__
        ),
    )
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 1
    out = capsys.readouterr().out
    assert said in out  # the in-container line, kept
    state = spot_of(machine).state
    line = next(ln for ln in out.splitlines() if "does not see" in ln)
    assert f"The container does not see {state}" in line
    assert "re-run `autop runner setup --url https://api.autop.test" in line


# ── Colima (US4) ─────────────────────────────────────────────────────────────


def _scripted(monkeypatch, script, *, which=None):
    """An operator at a terminal typing `script`; `which` answers for `brew`
    and `colima` (none installed by default, so the host never leaks in)."""
    writer = io.StringIO()
    monkeypatch.setattr(
        wizard.Prompter,
        "open",
        classmethod(
            lambda cls, *, assume_yes: cls(
                interactive=True, reader=io.StringIO(script), writer=writer
            )
        ),
    )
    found = which or {}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: found.get(name))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    return writer


def _engine_calls(machine):
    """Colima changes, its all-container listing, and the mount probe.

    Filtered installation discovery is a separate read, not a VM restart step.
    """
    return [
        c["argv"]
        for c in machine["calls"]
        if (c["argv"][0] in {"colima", "brew"} and c["argv"][:2] != ["colima", "list"])
        or (
            c["argv"][:2] == ["docker", "run"]
            and wizard.container.PROBE_SCRIPT in c["argv"]
        )
        or (c["argv"][:2] == ["docker", "ps"] and c["argv"] != SHARED_DISCOVERY)
    ]


def _fails_once():
    seen = []

    def probe(argv):
        seen.append(argv)
        if len(seen) == 1:
            return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")
        return probe_like_a_container(argv)

    return probe


def test_a_colima_probe_failure_under_yes_prints_the_proposal_and_exits_3(
    machine, capsys
):
    def phantom(argv):
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    home = machine["home"]
    code = wizard.run_setup(
        answers(machine), run=_colima(machine, phantom), sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    config = home / ".colima" / "default" / "colima.yaml"
    assert f"Colima profile default mounts, from {config}:" in out
    assert f"  {home / 'Projects'} (writable)" in out
    assert f"--home {home / 'Projects' / 'autop'}" in out
    assert "colima stop -p default" in out
    assert (
        f"colima start -p default --mount {home / 'Projects'}:w "
        f"--mount {home / 'autop'}:w --mount {machine['clones']}:w"
    ) in out
    assert f"--mount {home}:w" not in out  # never ~
    assert f"colima ssh -- sudo rm -rf {spot_of(machine).state}" in out
    # --yes never restarts: no colima command ran.
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))
    assert machine["plane"].requests == []


def test_a_consented_restart_stops_starts_with_all_mounts_and_reprobes(
    machine, monkeypatch
):
    writer = _scripted(monkeypatch, "1\n")
    home = machine["home"]
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once()),
        sleep=lambda _s: None,
    )
    assert code == 0
    said = writer.getvalue()
    assert "How do you want to proceed?" in said
    assert f"1) Add {home / 'autop'} and {machine['clones']} to Colima's mounts" in said
    assert f"2) Use --home {home / 'Projects' / 'autop'}" in said
    assert "3) Stop here" in said
    calls = _engine_calls(machine)
    assert [argv[:2] for argv in calls] == [
        ["docker", "run"],
        ["docker", "ps"],
        ["colima", "stop"],
        ["colima", "start"],
        ["docker", "run"],
    ]
    assert calls[2] == ["colima", "stop", "-p", "default"]
    assert calls[3] == [
        "colima",
        "start",
        "-p",
        "default",
        "--mount",
        f"{home / 'Projects'}:w",
        "--mount",
        f"{home / 'autop'}:w",
        "--mount",
        f"{machine['clones']}:w",
    ]
    assert spot_of(machine).config.exists()


def test_running_containers_require_a_second_confirmation(machine, monkeypatch):
    writer = _scripted(monkeypatch, "1\nn\n")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once(), running="autop-runner\npostgres\n"),
        sleep=lambda _s: None,
    )
    assert code == 3
    said = writer.getvalue()
    assert "Restarting Colima stops: autop-runner, postgres. Continue? [y/N]" in said
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))
    assert not spot_of(machine).config.exists()
    assert machine["plane"].requests == []


def test_choosing_home_inside_a_writable_mount_reenters_the_root_steps(
    machine, monkeypatch
):
    _scripted(monkeypatch, "2\n")
    inside = machine["home"] / "Projects" / "autop"
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once()),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))
    assert (inside / "runner" / "runner.json").is_file()
    assert not spot_of(machine).config.exists()


def test_a_remote_daemon_named_colima_is_never_restarted(machine, monkeypatch):
    # `docker ps` would list the remote daemon's containers, while `colima
    # stop -p default` stops this machine's profile (FR-029, FR-033).
    writer = _scripted(monkeypatch, "1\ny\n")
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setenv("DOCKER_HOST", "ssh://alice@build-box")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once()),
        sleep=lambda _s: None,
    )
    assert code == 3
    assert "How do you want to proceed?" not in writer.getvalue()
    assert [a[:2] for a in _engine_calls(machine)] == [["docker", "run"]]
    assert not spot_of(machine).config.exists()


def test_a_remote_daemon_named_colima_is_never_resized(machine, monkeypatch):
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    writer = _scripted(monkeypatch, "y\n")
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    said = writer.getvalue()
    assert "recommended 7 CPUs / 12 GiB" in said
    assert "Restart Colima profile" not in said
    assert [a[:2] for a in _engine_calls(machine)] == [["docker", "run"]]


def test_the_resource_note_names_both_numbers(machine, monkeypatch, capsys):
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    out = capsys.readouterr().out
    # `docker info`: 4 CPUs, 8000000000 bytes (7.45 GiB).
    assert (
        "Colima profile default has 4 CPUs / 7.45 GiB; 5 job(s) at a time: "
        "recommended 7 CPUs / 12 GiB"
    ) in out
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))


def test_an_accepted_resize_restarts_with_the_mounts_and_resources(
    machine, monkeypatch
):
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    writer = _scripted(monkeypatch, "y\n")
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    # The question names the immediate restart and the sizes it applies.
    assert (
        "Restart Colima profile default now with 7 CPUs / 12 GiB, keeping its mounts?"
    ) in writer.getvalue()
    start = next(a for a in _engine_calls(machine) if a[:2] == ["colima", "start"])
    assert start[-4:] == ["--cpu", "7", "--memory", "12"]
    assert ["--mount", f"{machine['home'] / 'Projects'}:w"] == start[4:6]
    # The restarted VM is probed again before anything is written.
    assert [a[:2] for a in _engine_calls(machine)] == [
        ["docker", "run"],
        ["docker", "ps"],
        ["colima", "stop"],
        ["colima", "start"],
        ["docker", "run"],
    ]


def test_a_resize_restart_that_loses_the_root_stops_before_any_write(
    machine, monkeypatch
):
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    _scripted(monkeypatch, "y\n")
    seen = []

    def sees_then_loses(argv):
        seen.append(argv)
        if len(seen) == 1:
            return probe_like_a_container(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, sees_then_loses),
        sleep=lambda _s: None,
    )
    assert code == 3
    assert len(seen) == 2
    spot = spot_of(machine)
    assert not spot.config.exists() and not spot.compose.exists()
    assert not (spot.state / "gitconfig").exists()
    assert not any("enroll" in c["argv"] for c in machine["calls"])
    assert [path for path, _ in machine["plane"].requests] == ["/enrollment"]


def test_memory_just_below_the_recommendation_still_gets_the_note(
    machine, monkeypatch, capsys
):
    # 11.6 GiB rounds to the recommended 12 GiB; the bytes are still short.
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    listing = [
        {"name": "default", "status": "Running", "cpus": 8, "memory": 12455405158}
    ]
    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, probe_like_a_container, listing=listing),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert (
        "Colima profile default has 8 CPUs / 11.59 GiB; 5 job(s) at a time: "
        "recommended 8 CPUs / 12 GiB"
    ) in capsys.readouterr().out


def test_a_cpu_resize_never_shrinks_a_fractional_memory(machine, monkeypatch):
    # 2 CPUs / 7.45 GiB against 3 CPUs / 4 GiB for one job: `--memory 8`, not 7.
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    _scripted(monkeypatch, "y\n")
    listing = [
        {"name": "default", "status": "Running", "cpus": 2, "memory": 8000000000}
    ]
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container, listing=listing),
        sleep=lambda _s: None,
    )
    assert code == 0
    start = next(a for a in _engine_calls(machine) if a[:2] == ["colima", "start"])
    assert start[-4:] == ["--cpu", "3", "--memory", "8"]


def test_the_named_profile_entry_sizes_the_resource_note(machine, monkeypatch, capsys):
    # `DOCKER_HOST` names profile work among several; its own list entry
    # (2 CPUs / 2 GiB), not default's nor `docker info`'s, is the one compared.
    home = machine["home"]
    monkeypatch.setenv("DOCKER_HOST", f"unix://{home}/.colima/work/docker.sock")
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    monkeypatch.setattr(os, "cpu_count", lambda: 10)
    listing = [
        {"name": "default", "status": "Running", "cpus": 8, "memory": 16 << 30},
        {"name": "work", "status": "Running", "cpus": 2, "memory": 2 << 30},
    ]
    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, probe_like_a_container, profile="work", listing=listing),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert (
        "Colima profile work has 2 CPUs / 2 GiB; 5 job(s) at a time: "
        "recommended 7 CPUs / 12 GiB"
    ) in capsys.readouterr().out
    assert any(c["argv"] == ["colima", "list", "--json"] for c in machine["calls"])


def test_the_named_profile_configuration_is_the_one_proposed(
    machine, monkeypatch, capsys
):
    home = machine["home"]
    monkeypatch.setenv("DOCKER_HOST", f"unix://{home}/.colima/work/docker.sock")

    def phantom(argv):
        return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")

    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, phantom, profile="work"),
        sleep=lambda _s: None,
    )
    assert code == 3
    out = capsys.readouterr().out
    config = home / ".colima" / "work" / "colima.yaml"
    assert f"Colima profile work mounts, from {config}:" in out
    assert f"colima stop -p work` then `colima start -p work --mount {home}" in out


# Colima and the Docker CLI it serves (without `docker` the install path runs).
COLIMA_CLI = {
    "colima": "/opt/homebrew/bin/colima",
    "docker": "/opt/homebrew/bin/docker",
}


def test_a_stopped_colima_is_started_on_consent(machine, monkeypatch):
    _scripted(monkeypatch, "\n", which=COLIMA_CLI)
    started = []
    inner = _colima(machine, probe_like_a_container, status="Stopped")

    def run(argv, **kwargs):
        if argv[:2] == ["colima", "start"]:
            started.append(list(argv))
        if "{{.Server.Version}}" in " ".join(argv) and not started:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    assert started == [["colima", "start", "-p", "default"]]


def test_a_stopped_default_colima_is_started_from_the_default_context(
    machine, monkeypatch
):
    # No DOCKER_HOST and the `default` context: the default profile (S4.6).
    _scripted(monkeypatch, "\n", which=COLIMA_CLI)
    started = []
    inner = _colima(
        machine, probe_like_a_container, status="Stopped", context="default"
    )

    def run(argv, **kwargs):
        if argv[:2] == ["colima", "start"]:
            started.append(list(argv))
        if "{{.Server.Version}}" in " ".join(argv) and not started:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    assert started == [["colima", "start", "-p", "default"]]


def test_a_stopped_colima_named_by_docker_host_is_started_on_consent(
    machine, monkeypatch
):
    _scripted(monkeypatch, "\n", which=COLIMA_CLI)
    monkeypatch.setenv(
        "DOCKER_HOST", f"unix://{machine['home']}/.colima/work/docker.sock"
    )
    started = []
    inner = _colima(machine, probe_like_a_container, profile="work", status="Stopped")

    def run(argv, **kwargs):
        if argv[:2] == ["colima", "start"]:
            started.append(list(argv))
        if "{{.Server.Version}}" in " ".join(argv) and not started:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    assert started == [["colima", "start", "-p", "work"]]


@pytest.mark.parametrize(
    "host",
    [
        "unix:///Users/bob/.colima/default/docker.sock",
        "ssh://alice@build-box/Users/alice/.colima/default/docker.sock",
        "tcp://10.0.0.5:2375/.colima/default/docker.sock",
    ],
)
def test_a_docker_host_that_is_not_this_users_colima_is_not_started(
    machine, monkeypatch, capsys, host
):
    # `colima start -p default` would start this user's profile, not the
    # engine DOCKER_HOST names (FR-033): preflight's unmet message stands.
    writer = _scripted(monkeypatch, "y\n", which=COLIMA_CLI)
    monkeypatch.setenv("DOCKER_HOST", host)
    inner = _colima(machine, probe_like_a_container, status="Stopped")

    def run(argv, **kwargs):
        if "{{.Server.Version}}" in " ".join(argv):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    assert "Start profile" not in writer.getvalue()
    assert not any(a[:2] == ["colima", "start"] for a in _engine_calls(machine))


def test_a_stopped_colima_is_not_started_under_yes(machine, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: f"/usr/bin/{name}")
    inner = _colima(machine, probe_like_a_container, status="Stopped")

    def run(argv, **kwargs):
        if "{{.Server.Version}}" in " ".join(argv):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    assert "Docker is not installed or its daemon is not running" in (
        capsys.readouterr().out
    )
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))


@pytest.mark.parametrize(("typed", "runs"), [("y\n", True), ("n\n", False)])
def test_autostart_is_offered_and_run_only_on_consent(
    machine, monkeypatch, typed, runs
):
    brew = {"brew": "/opt/homebrew/bin/brew", "colima": "/opt/homebrew/bin/colima"}
    writer = _scripted(monkeypatch, typed, which=brew)
    monkeypatch.setattr(wizard.platform, "system", lambda: "Darwin")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert "Start Colima at login with `brew services start colima`?" in (
        writer.getvalue()
    )
    brews = [a for a in _engine_calls(machine) if a[0] == "brew"]
    assert brews[0] == ["brew", "services", "list"]
    assert (["brew", "services", "start", "colima"] in brews) is runs


@pytest.mark.parametrize(
    "host", ["tcp://10.0.0.5:2375", "unix:///Users/bob/.colima/default/docker.sock"]
)
def test_autostart_is_not_offered_for_a_colima_that_is_not_this_users(
    machine, monkeypatch, host
):
    # `brew services start colima` starts this user's default profile, not
    # the daemon the runner was set up on (FR-032, FR-033).
    brew = {"brew": "/opt/homebrew/bin/brew", "colima": "/opt/homebrew/bin/colima"}
    writer = _scripted(monkeypatch, "y\n", which=brew)
    monkeypatch.setattr(wizard.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("DOCKER_HOST", host)
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert "Start Colima at login" not in writer.getvalue()
    assert not any(a[0] == "brew" for a in _engine_calls(machine))


def test_autostart_under_yes_only_prints_the_hint(machine, monkeypatch, capsys):
    brew = {"brew": "/opt/homebrew/bin/brew", "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    monkeypatch.setattr(wizard.platform, "system", lambda: "Darwin")
    code = wizard.run_setup(
        answers(machine),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    assert "`brew services start colima`" in capsys.readouterr().out
    assert not any(a[0] == "brew" for a in _engine_calls(machine))


def test_no_restart_is_offered_without_a_colima_yaml(machine, monkeypatch):
    writer = _scripted(monkeypatch, "1\n")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once(), yaml=None),
        sleep=lambda _s: None,
    )
    assert code == 3
    assert "to Colima's mounts and restart it" not in writer.getvalue()
    assert "Use --home" not in writer.getvalue()  # the parse guessed the mounts
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))


def test_an_accepted_resize_never_shrinks_the_larger_dimension(machine, monkeypatch):
    # 4 CPUs already, short on memory for 5 jobs on a 4-CPU host: --cpu stays 4.
    machine["plane"].offer["max_concurrent_jobs"] = 5
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 24)
    _scripted(monkeypatch, "y\n")
    monkeypatch.setattr(os, "cpu_count", lambda: 3)
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    start = next(a for a in _engine_calls(machine) if a[:2] == ["colima", "start"])
    assert start[-4:] == ["--cpu", "4", "--memory", "12"]


def test_a_root_with_a_space_is_asked_for_again_on_colima(machine, monkeypatch):
    # A probe that would pass (a parent mount covering it) is never reached:
    # the spaced root is refused before any directory or probe (S4.8).
    home = machine["home"]
    spaced, good = home / "My autop", home / "autop"
    writer = _scripted(monkeypatch, f"{home / 'still spaced'}\n{good}\n")
    code = wizard.run_setup(
        answers(machine, assume_yes=False, home=spaced),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 0
    said = writer.getvalue()
    assert f"cannot mount a path that contains a space: {spaced}" in said
    assert said.count("Root directory without spaces (empty to stop): ") == 2
    assert f"cannot mount a path that contains a space: {home / 'still spaced'}" in said
    assert not any(argv[0] == "colima" for argv in _engine_calls(machine))
    probes = [a for a in _engine_calls(machine) if a[:2] == ["docker", "run"]]
    assert probes and not any(str(spaced) in " ".join(a) for a in probes)
    assert (good / "runner" / "runner.json").is_file()
    assert not spaced.exists()


def test_a_root_with_a_space_is_refused_under_yes_on_colima(machine, capsys):
    spaced = machine["home"] / "My autop"
    code = wizard.run_setup(
        answers(machine, home=spaced),
        run=_colima(machine, probe_like_a_container),
        sleep=lambda _s: None,
    )
    assert code == 3
    out = capsys.readouterr().out
    assert f"cannot mount a path that contains a space: {spaced}" in out
    assert not any(a[:2] == ["docker", "run"] for a in _engine_calls(machine))
    assert not spaced.exists()
    assert machine["plane"].requests == []


def test_a_failed_probe_offers_a_restart_with_nothing_to_add(machine, monkeypatch):
    # `mounts: []` means `~` writable: the parse says the root is covered, the
    # probe says it is not. The restart repeats Colima's defaults: no --mount.
    writer = _scripted(monkeypatch, "1\n")
    code = wizard.run_setup(
        answers(machine, assume_yes=False),
        run=_colima(machine, _fails_once(), yaml="mounts: []\n"),
        sleep=lambda _s: None,
    )
    assert code == 0
    said = writer.getvalue()
    assert "1) Restart Colima so the VM picks up its mounts" in said
    assert "2) Stop here" in said
    calls = _engine_calls(machine)
    assert [argv[:2] for argv in calls] == [
        ["docker", "run"],
        ["docker", "ps"],
        ["colima", "stop"],
        ["colima", "start"],
        ["docker", "run"],
    ]
    assert calls[3] == ["colima", "start", "-p", "default"]
    assert spot_of(machine).config.exists()


def test_an_empty_answer_for_a_root_without_spaces_stops(machine, monkeypatch):
    _scripted(monkeypatch, "\n")
    spaced = machine["home"] / "My autop"
    code = wizard.run_setup(
        answers(machine, assume_yes=False, home=spaced),
        run=_colima(machine, _fails_once()),
        sleep=lambda _s: None,
    )
    assert code == 3
    assert machine["plane"].requests == []


BREW = {"brew": "/opt/homebrew/bin/brew"}
REAL_LINK = engine_install.link_compose_plugin
BREW_LINE = ["brew", "install", "colima", "docker", "docker-compose"]


def _no_engine(
    machine,
    monkeypatch,
    *,
    until,
    fail=None,
    system="Darwin",
    status="Running",
    profile="default",
    context="colima",
):
    """No daemon answers until `until` (an argv prefix) has run; then Colima
    (or, for `open -a Docker`, Docker Desktop) is the engine. Every call is
    recorded in order; `fail` names an argv prefix that exits 1."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(wizard.platform, "system", lambda: system)
    monkeypatch.setattr(wizard.platform, "mac_ver", lambda: ("14.5", ("", "", ""), ""))
    monkeypatch.setattr(wizard, "_host_mem_gib", lambda run: 16)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    linked = []
    monkeypatch.setattr(
        wizard.engine_install,
        "link_compose_plugin",
        lambda prefix, docker_dir=None, **_kw: linked.append(prefix),
    )
    monkeypatch.setattr(
        wizard.engine_install, "docker_desktop_installed", lambda: until[0] == "open"
    )
    inner = (
        machine["run"]
        if until[0] == "open"
        else _colima(
            machine,
            probe_like_a_container,
            status=status,
            profile=profile,
            context=context,
        )
    )
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        seen.append(list(argv))
        if fail and argv[: len(fail)] == fail:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="==> Downloading\nError: no bottle\n"
            )
        if argv == ["brew", "--prefix"]:
            return subprocess.CompletedProcess(argv, 0, stdout="/opt/homebrew\n")
        started = any(a[: len(until)] == until for a in seen)
        if "{{.Server.Version}}" in " ".join(argv) and not started:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no daemon")
        return inner(argv, **kwargs)

    return run, seen, linked


def _index(seen, prefix, start=0):
    return next(
        i for i, a in enumerate(seen) if i >= start and a[: len(prefix)] == prefix
    )


def test_a_missing_engine_on_macos_is_installed_on_consent(machine, monkeypatch):
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, seen, linked = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    said = writer.getvalue()
    assert "Install Colima (open source, installed with Homebrew)" in said
    prefix = _index(seen, ["brew", "--prefix"])
    install = _index(seen, BREW_LINE, prefix)
    start = _index(seen, ["colima", "start"], install)
    version = _index(seen, ["docker", "version"], start)
    engine = _index(seen, ["docker", "context", "show"], version)
    probe = _index(seen, ["docker", "run"], engine)
    assert prefix < install < start < version < engine < probe
    home = str(machine["home"] / "autop")
    assert seen[start] == [
        "colima", "start", "-p", "default", "--mount", f"{home}:w",
        "--cpu", "3", "--memory", "4", "--vm-type", "vz", "--mount-type", "virtiofs",
    ]  # fmt: skip
    assert linked == [pathlib.Path("/opt/homebrew")]
    # FR-036: every install step reports progress, the plugin link included.
    steps = [
        "Install Colima, Docker and Compose: done in",
        "Link the Compose plugin: done in",
        "Start Colima profile default: done in",
    ]
    assert [said.index(step) for step in steps] == sorted(
        said.index(step) for step in steps
    )
    assert spot_of(machine).config.exists()
    assert not any(a[0] == "sudo" for a in seen)


def test_an_older_compose_plugin_is_replaced_by_homebrews(machine, monkeypatch):
    # US5-1 / FR-036: no `docker` CLI and a Compose 2.23 plugin already in
    # ~/.docker/cli-plugins; the CLI would find it before Homebrew's.
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    monkeypatch.setattr(wizard.engine_install, "link_compose_plugin", REAL_LINK)
    monkeypatch.setenv("HOME", str(machine["home"]))
    plugins = machine["home"] / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    old = machine["home"] / "compose-2.23"
    old.write_text("#!/bin/sh\n")
    (plugins / "docker-compose").symlink_to(old)
    homebrews = pathlib.Path("/opt/homebrew/opt/docker-compose/bin/docker-compose")

    def compose(argv, **kwargs):
        if argv in (
            [str(plugins / "docker-compose"), "version", "--short"],
            ["docker", "compose", "version", "--short"],
        ):
            target = (plugins / "docker-compose").readlink()
            found = "2.29.1\n" if target == homebrews else "2.23.0\n"
            return subprocess.CompletedProcess(argv, 0, stdout=found, stderr="")
        return run(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=compose, sleep=lambda _s: None
    )
    assert code == 0, writer.getvalue()
    assert BREW_LINE in seen
    assert (plugins / "docker-compose").readlink() == homebrews
    assert old.exists()
    assert spot_of(machine).config.exists()


def test_the_compose_plugin_is_linked_under_docker_config(machine, monkeypatch):
    # FR-036: with `DOCKER_CONFIG` set the CLI reads plugins from there only;
    # the plugin linked under `~/.docker` would leave `docker compose` unknown.
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, _, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    monkeypatch.setattr(wizard.engine_install, "link_compose_plugin", REAL_LINK)
    monkeypatch.setenv("HOME", str(machine["home"]))
    custom = machine["home"] / "dockercfg"
    monkeypatch.setenv("DOCKER_CONFIG", str(custom))
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0
    homebrews = pathlib.Path("/opt/homebrew/opt/docker-compose/bin/docker-compose")
    assert (custom / "cli-plugins" / "docker-compose").readlink() == homebrews
    assert not (machine["home"] / ".docker" / "cli-plugins").exists()


def test_yes_without_install_engine_exits_3_and_names_the_flag(
    machine, monkeypatch, capsys
):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert "pass --install-engine to let setup install Colima" in out
    assert not any(a[0] in {"brew", "colima", "open"} for a in seen)
    assert not spot_of(machine).config.exists()


def test_yes_with_install_engine_installs_without_asking(machine, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, linked = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Install Colima (open source" not in out  # nothing was asked
    assert BREW_LINE in seen
    assert any(a[:2] == ["colima", "start"] for a in seen)
    assert linked == [pathlib.Path("/opt/homebrew")]


def test_no_homebrew_prints_the_commands_and_exits_3(machine, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None)
    run, seen, linked = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "Homebrew/install/HEAD/install.sh" in out
    assert "  brew install colima docker docker-compose" in out
    home = machine["home"] / "autop"
    assert f"  colima start -p default --mount {home}:w" in out
    assert not any(a[0] in {"brew", "colima"} for a in seen)
    assert linked == []


def test_linux_prints_commands_and_never_runs_sudo(
    machine, monkeypatch, capsys, tmp_path
):
    release = tmp_path / "os-release"
    release.write_text("ID=ubuntu\nID_LIKE=debian\n")
    monkeypatch.setattr(wizard.engine_install, "OS_RELEASE", release)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None)
    run, seen, _ = _no_engine(
        machine, monkeypatch, until=["colima", "start"], system="Linux"
    )
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "https://download.docker.com/linux/ubuntu" in out
    assert "  sudo usermod -aG docker $USER" in out
    assert "  sudo systemctl enable --now docker" in out
    assert not any("sudo" in a for a in seen)
    assert not any(a[0] in {"brew", "colima", "apt-get", "dnf"} for a in seen)


def test_docker_desktop_is_launched_and_waited_for(machine, monkeypatch):
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["open", "-a", "Docker"])
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    said = writer.getvalue()
    assert "Docker Desktop is installed but not running. Start it?" in said
    assert "Start Docker Desktop" in said
    launch = _index(seen, ["open", "-a", "Docker"])
    assert _index(seen, ["docker", "version"], launch) > launch
    assert not any(a[0] in {"brew", "colima"} for a in seen)


def test_docker_desktop_that_never_answers_exits_3_naming_it(machine, monkeypatch):
    writer = _scripted(monkeypatch, "y\n")
    run, _, _ = _no_engine(machine, monkeypatch, until=["open", "-a", "Docker"])
    monkeypatch.setattr(wizard.container, "wait_daemon", lambda run, sleep: False)
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    assert "Docker Desktop did not answer within 120 s" in writer.getvalue()
    assert not spot_of(machine).config.exists()


def test_a_failed_brew_install_prints_the_manual_commands_and_exits_3(
    machine, monkeypatch
):
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, seen, linked = _no_engine(
        machine, monkeypatch, until=["colima", "start"], fail=BREW_LINE
    )
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    said = writer.getvalue()
    assert "Install Colima, Docker and Compose: failed after" in said
    assert "setup: brew install failed: Error: no bottle" in said
    assert "  brew install colima docker docker-compose" in said
    assert "  mkdir -p ~/.docker/cli-plugins" in said
    assert not any(a[:2] == ["colima", "start"] for a in seen)
    assert linked == []
    assert not spot_of(machine).config.exists()


def test_a_failed_plugin_link_reports_the_step_and_exits_3(machine, monkeypatch):
    # FR-036 / FR-043: the link is a step of its own, with its failure line.
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])

    def refused(prefix, docker_dir=None, **_kw):
        raise PermissionError("~/.docker is not writable")

    monkeypatch.setattr(wizard.engine_install, "link_compose_plugin", refused)
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    said = writer.getvalue()
    assert "Link the Compose plugin: failed after" in said
    assert "setup: linking the Compose plugin failed: ~/.docker is not" in said
    assert "  mkdir -p ~/.docker/cli-plugins" in said
    assert BREW_LINE in seen
    assert not any(a[:2] == ["colima", "start"] for a in seen)
    assert not spot_of(machine).config.exists()


def test_a_failed_colima_start_prints_the_manual_commands_and_exits_3(
    machine, monkeypatch
):
    writer = _scripted(monkeypatch, "y\n", which=BREW)
    run, _, _ = _no_engine(
        machine, monkeypatch, until=["never"], fail=["colima", "start"]
    )
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    said = writer.getvalue()
    assert "Start Colima profile default: failed after" in said
    assert "setup: colima start failed: Error: no bottle" in said
    assert "  colima start -p default --mount" in said


def test_a_declined_install_prints_the_commands_and_runs_nothing(machine, monkeypatch):
    writer = _scripted(monkeypatch, "n\n", which=BREW)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    assert "  brew install colima docker docker-compose" in writer.getvalue()
    assert not any(a[0] in {"brew", "colima"} for a in seen)


def test_a_refused_socket_is_not_an_engine_install(machine, monkeypatch, capsys):
    # Installed and running, refusing this user: the group remedy, no install.
    monkeypatch.setattr(wizard.platform, "system", lambda: "Linux")

    def run(argv, **kwargs):
        if "{{.Server.Version}}" in " ".join(argv):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=wizard.preflight.REFUSED + " the socket"
            )
        return machine["run"](argv, **kwargs)

    monkeypatch.setattr(wizard.preflight.platform, "system", lambda: "Linux")
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "the Docker daemon refuses this user" in out
    assert "systemctl enable" not in out


def test_an_existing_colima_profile_is_started_as_is(machine, monkeypatch):
    # `--mount` would replace the profile's own mounts (US4 proposes later).
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima", "docker": "/x/docker"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0
    assert [a for a in seen if a[:2] == ["colima", "start"]] == [
        ["colima", "start", "-p", "default"]
    ]
    assert BREW_LINE not in seen  # installed: nothing to install


@pytest.mark.parametrize("cli", [True, False])
def test_install_engine_starts_the_profile_the_docker_context_names(
    machine, monkeypatch, capsys, cli
):
    # FR-037: `--yes --install-engine` with the `colima-work` context and its
    # profile stopped. The daemon `docker` asks is profile work's, so that is
    # the profile started (and given the root when the CLI is installed too);
    # `default` is never touched.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    if cli:
        brew["docker"] = "/x/docker"
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, _ = _no_engine(
        machine,
        monkeypatch,
        until=["colima", "start", "-p", "work"],
        status="Stopped",
        profile="work",
        context="colima-work",
    )
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0, capsys.readouterr().out
    starts = [a for a in seen if a[:2] == ["colima", "start"]]
    assert [a[:4] for a in starts] == [["colima", "start", "-p", "work"]]
    assert not any("default" in a for a in seen if a[0] == "colima")
    if cli:
        assert starts == [["colima", "start", "-p", "work"]]
        assert BREW_LINE not in seen
    else:
        assert f"{machine['home'] / 'autop'}:w" in starts[0]
        assert _index(seen, BREW_LINE) < seen.index(starts[0])
    assert spot_of(machine).config.exists()


def test_an_existing_colima_profile_declined_at_a_terminal_is_not_asked_again(
    machine, monkeypatch
):
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima", "docker": "/x/docker"}
    writer = _scripted(monkeypatch, "n\n", which=brew)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 3
    assert "Install Colima" not in writer.getvalue()
    assert not any(a[:2] in (["colima", "start"], ["brew", "install"]) for a in seen)


def test_an_existing_colima_profile_without_the_docker_cli_installs_it(
    machine, monkeypatch
):
    # FR-036: Colima alone answers nothing; the CLI and Compose come first.
    # FR-037: the profile keeps its own mounts, adds the root writable, keeps
    # its VM type and is never sized below what it has.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, linked = _no_engine(machine, monkeypatch, until=["colima", "start"])
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0
    install = _index(seen, BREW_LINE)
    # Running: stopped first, or the start's flags would be ignored.
    stop = _index(seen, ["colima", "stop", "-p", "default"], install)
    start = _index(seen, ["colima", "start"], stop)
    home = machine["home"]
    assert seen[start] == [
        "colima", "start", "-p", "default",
        "--mount", f"{home / 'Projects'}:w", "--mount", f"{home / 'autop'}:w",
        "--cpu", "4", "--memory", "8", "--vm-type", "vz", "--mount-type", "virtiofs",
    ]  # fmt: skip
    assert linked == [pathlib.Path("/opt/homebrew")]


def test_an_existing_colima_without_the_root_mounts_it_under_install_engine(
    machine, monkeypatch, capsys
):
    # FR-037: `--yes --install-engine`, a default profile sharing only
    # `~/Projects` and no Docker CLI. The probe sees the root only once Colima
    # was started with it writable; setup then continues to the end.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, linked = _no_engine(
        machine, monkeypatch, until=["colima", "start"], status="Stopped"
    )
    root = f"{machine['home'] / 'autop'}:w"

    def shared_only_when_mounted(argv, **kwargs):
        mounted = any(a[:2] == ["colima", "start"] and root in a for a in seen)
        if argv[:2] == ["docker", "run"] and not mounted:
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")
        return run(argv, **kwargs)

    code = wizard.run_setup(
        answers(machine, install_engine=True),
        run=shared_only_when_mounted,
        sleep=lambda _s: None,
    )
    assert code == 0, capsys.readouterr().out
    start = _index(seen, ["colima", "start"], _index(seen, BREW_LINE))
    assert seen[start][seen[start].index(root) - 1] == "--mount"
    assert f"{machine['home'] / 'Projects'}:w" in seen[start]
    assert seen[start][-4:] == ["--vm-type", "vz", "--mount-type", "virtiofs"]
    assert _index(seen, ["docker", "run"]) > start
    assert linked == [pathlib.Path("/opt/homebrew")]
    assert spot_of(machine).config.exists()
    assert not any(a[:2] == ["colima", "stop"] for a in seen)


def _colima_vm(run, seen, root, *, ps=None):
    """Colima as it behaves: `colima start` on a running VM changes nothing
    (its flags are ignored), so the probe sees the root only after a start
    with it that ran while the VM was stopped. `ps` answers `docker -H … ps`
    (None: the socket refuses)."""
    vm = {"running": True, "mounted": False}

    def colima_vm(argv, **kwargs):
        if argv[:2] == ["colima", "stop"]:
            vm["running"] = False
        elif argv[:2] == ["colima", "start"]:
            if not vm["running"]:
                vm["mounted"] = root in argv
            vm["running"] = True
        elif argv[:2] == ["docker", "-H"] and "ps" in argv:
            seen.append(list(argv))
            if ps is None:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="refused")
            return subprocess.CompletedProcess(argv, 0, stdout=ps, stderr="")
        elif argv[:2] == ["docker", "run"] and not vm["mounted"]:
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="MISSING state\n")
        return run(argv, **kwargs)

    return colima_vm


def test_a_running_colima_without_the_docker_cli_is_stopped_to_mount_the_root(
    machine, monkeypatch, capsys
):
    # FR-037: a running default profile sharing only `~/Projects`, no Docker
    # CLI. Colima would ignore a start's `--mount` on the running VM; with no
    # container in it, setup stops it, starts it with the root, and the probe
    # sees the root.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    root = f"{machine['home'] / 'autop'}:w"
    code = wizard.run_setup(
        answers(machine, install_engine=True),
        run=_colima_vm(run, seen, root, ps=""),
        sleep=lambda _s: None,
    )
    assert code == 0, capsys.readouterr().out
    install = _index(seen, BREW_LINE)
    sock = f"unix://{machine['home'] / '.colima' / 'default' / 'docker.sock'}"
    listed = _index(seen, ["docker", "-H", sock, "ps"], install)
    stop = _index(seen, ["colima", "stop", "-p", "default"], listed)
    start = _index(seen, ["colima", "start"], stop)
    assert root in seen[start]
    assert _index(seen, ["docker", "run"]) > start
    assert spot_of(machine).config.exists()


@pytest.mark.parametrize("ps", ["web\ndb\n", None])
def test_a_running_colima_with_containers_is_not_stopped_under_yes(
    machine, monkeypatch, capsys, ps
):
    # US4's second consent: containers in the VM (or none listed, because
    # its socket refused) are never stopped under `--yes`. Nothing is started
    # on a VM that would ignore the flags; the commands to finish are printed.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    root = f"{machine['home'] / 'autop'}:w"
    code = wizard.run_setup(
        answers(machine, install_engine=True),
        run=_colima_vm(run, seen, root, ps=ps),
        sleep=lambda _s: None,
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "was not restarted to mount the root" in out
    assert "  colima stop -p default" in out
    assert BREW_LINE in seen
    assert not any(a[:2] in (["colima", "stop"], ["colima", "start"]) for a in seen)
    assert not spot_of(machine).config.exists()


def test_a_colima_profile_with_a_vm_type_gets_no_vm_flags_before_macos_13(
    machine, monkeypatch, capsys
):
    # FR-044: the profile's `vmType: vz` is not repeated as `--vm-type` (nor
    # its `--mount-type`) on macOS 12; Colima keeps what the profile has.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, _ = _no_engine(
        machine, monkeypatch, until=["colima", "start"], status="Stopped"
    )
    monkeypatch.setattr(wizard.platform, "mac_ver", lambda: ("12.7", ("", "", ""), ""))
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 0, capsys.readouterr().out
    start = seen[_index(seen, ["colima", "start"], _index(seen, BREW_LINE))]
    assert "--vm-type" not in start and "--mount-type" not in start
    assert f"{machine['home'] / 'autop'}:w" in start


def test_a_stopped_colima_without_the_docker_cli_is_installed_not_started(
    machine, monkeypatch
):
    # Starting the profile alone would wait 120 s for a `docker` that is absent.
    writer = _scripted(
        monkeypatch, "y\n", which={**BREW, "colima": "/opt/homebrew/bin/colima"}
    )
    run, seen, linked = _no_engine(
        machine, monkeypatch, until=["colima", "start"], status="Stopped"
    )
    code = wizard.run_setup(
        answers(machine, assume_yes=False), run=run, sleep=lambda _s: None
    )
    assert code == 0
    said = writer.getvalue()
    assert "Colima is installed but not running" not in said
    assert "Install Colima (open source, installed with Homebrew)" in said
    assert _index(seen, BREW_LINE) < _index(seen, ["colima", "start"])
    starts = [a for a in seen if a[:2] == ["colima", "start"]]
    assert len(starts) == 1
    assert f"{machine['home'] / 'autop'}:w" in starts[0]
    assert linked == [pathlib.Path("/opt/homebrew")]


def test_a_docker_host_that_does_not_answer_installs_nothing(
    machine, monkeypatch, capsys
):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")
    code = wizard.run_setup(
        answers(machine, install_engine=True), run=run, sleep=lambda _s: None
    )
    assert code == 3
    assert "DOCKER_HOST=tcp://10.0.0.5:2375 does not answer" in capsys.readouterr().out
    assert not any(a[0] in {"brew", "colima", "open"} for a in seen)


def test_a_root_with_a_space_is_refused_before_any_install(
    machine, monkeypatch, capsys
):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    spaced = machine["home"] / "My autop"
    code = wizard.run_setup(
        answers(machine, install_engine=True, home=spaced),
        run=run,
        sleep=lambda _s: None,
    )
    assert code == 3
    assert "cannot mount a path that contains a space" in capsys.readouterr().out
    assert not any(a[0] in {"brew", "colima"} for a in seen)


def test_yes_with_a_docker_host_names_the_flag(machine, monkeypatch, capsys):
    # FR-042: `--yes` alone names the flag, which cannot help here.
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert "--install-engine does not apply while DOCKER_HOST is set" in out
    assert not any(a[0] in {"brew", "colima", "open"} for a in seen)


def test_yes_with_a_spaced_root_names_the_flag(machine, monkeypatch, capsys):
    # FR-042: `--yes` alone names the flag, which cannot help here.
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: BREW.get(name))
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    spaced = machine["home"] / "My autop"
    code = wizard.run_setup(
        answers(machine, home=spaced), run=run, sleep=lambda _s: None
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert "cannot mount a path that contains a space" in out
    assert "--install-engine does not apply to a root with a space" in out
    assert not any(a[0] in {"brew", "colima"} for a in seen)


@pytest.mark.parametrize("install_engine", [True, False])
def test_an_unreadable_colima_profile_installs_nothing(
    machine, monkeypatch, capsys, install_engine
):
    # FR-037: a default profile whose `colima.yaml` is not read exactly (a
    # flow-style `mounts:`) and no Docker CLI. Its mounts cannot be repeated
    # and a bare start leaves the root unshared: nothing is installed or
    # started; the commands, the root's mount and `--edit` are printed.
    brew = {**BREW, "colima": "/opt/homebrew/bin/colima"}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: brew.get(name))
    run, seen, linked = _no_engine(machine, monkeypatch, until=["colima", "start"])
    config = machine["home"] / ".colima" / "default" / "colima.yaml"
    config.write_text("mounts: [{location: ~/Projects, writable: true}]\n")
    code = wizard.run_setup(
        answers(machine, install_engine=install_engine),
        run=run,
        sleep=lambda _s: None,
    )
    assert code == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert f"{config} is missing or not read exactly" in out
    assert f"adding {machine['home'] / 'autop'} under `mounts:`" in out
    assert "  brew install colima docker docker-compose" in out
    assert "  colima stop -p default" in out
    assert "  colima start -p default --edit" in out
    flag = "--install-engine does not apply to a profile setup cannot read"
    assert (flag in out) is not install_engine
    assert not any(a[:2] in (["brew", "install"], ["colima", "start"]) for a in seen)
    assert not any(a[:2] == ["colima", "stop"] for a in seen)
    assert linked == []
    assert not spot_of(machine).config.exists()


def test_linux_with_a_stopped_daemon_prints_only_the_enable_lines(
    machine, monkeypatch, capsys, tmp_path
):
    release = tmp_path / "os-release"
    release.write_text("ID=debian\n")
    monkeypatch.setattr(wizard.engine_install, "OS_RELEASE", release)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: f"/usr/bin/{name}")
    run, _, _ = _no_engine(
        machine, monkeypatch, until=["colima", "start"], system="Linux"
    )
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "  sudo systemctl enable --now docker" in out
    assert "apt-get" not in out


def test_linux_with_only_the_docker_cli_prints_the_engine_install(
    machine, monkeypatch, capsys, tmp_path
):
    # `docker-ce-cli` alone: no `dockerd`, no service to enable yet.
    release = tmp_path / "os-release"
    release.write_text("ID=debian\n")
    monkeypatch.setattr(wizard.engine_install, "OS_RELEASE", release)
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **kw: {"docker": "/usr/bin/docker"}.get(name)
    )
    run, _, _ = _no_engine(
        machine, monkeypatch, until=["colima", "start"], system="Linux"
    )
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "https://download.docker.com/linux/debian" in out
    assert "apt-get install -y docker-ce" in out
    assert "  sudo systemctl enable --now docker" in out


def test_yes_on_linux_names_the_flag(machine, monkeypatch, capsys, tmp_path):
    release = tmp_path / "os-release"
    release.write_text("ID=ubuntu\nID_LIKE=debian\n")
    monkeypatch.setattr(wizard.engine_install, "OS_RELEASE", release)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None)
    run, seen, _ = _no_engine(
        machine, monkeypatch, until=["colima", "start"], system="Linux"
    )
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert "--install-engine does not apply on Linux: setup never runs sudo" in out
    assert not any("sudo" in a for a in seen)


def test_yes_without_homebrew_names_the_flag(machine, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None)
    run, seen, _ = _no_engine(machine, monkeypatch, until=["colima", "start"])
    assert wizard.run_setup(answers(machine), run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Docker is not installed or its daemon is not running" in out
    assert "Homebrew/install/HEAD/install.sh" in out
    assert "--install-engine needs Homebrew: install it, then pass the flag" in out
    assert not any(a[0] in {"brew", "colima"} for a in seen)


# ── provider-independent installation (C65 supersedes R009's setup gate) ────


@pytest.mark.parametrize("upgrade", [False, True])
@pytest.mark.parametrize("has_login", [False, True])
def test_setup_starts_without_provider_calls_or_auth_prompts(
    machine, monkeypatch, capsys, upgrade, has_login
):
    from autop_runner.setup import agentauth

    def forbidden(*args, **kwargs):
        pytest.fail("setup must not probe or authenticate a provider")

    monkeypatch.setattr(agentauth, "check", forbidden)
    monkeypatch.setattr(agentauth, "authorize", forbidden)
    machine["plane"].offer["policy"]["runtimes"] = ["claude", "codex", "gemini"]
    if not has_login:
        machine["agent_env"].unlink()
    given = answers(machine)
    if upgrade:
        assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
        spot = spot_of(machine)
        spot.credential.write_text(
            json.dumps(
                {
                    "url": "https://api.autop.test",
                    "runner_id": "r-1",
                    "token": "autop_runner_x",
                }
            )
        )
        spot.credential.chmod(0o600)
        given = dataclasses.replace(given, token=None, upgrade=True)
        machine["calls"].clear()
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    order = [c["argv"] for c in machine["calls"]]
    assert any(argv[-2:] == ["up", "-d"] for argv in order)
    assert not any(
        "--entrypoint" in argv
        and argv[argv.index("--entrypoint") + 1] in agentauth.PROVIDERS
        for argv in order
    )
    spot = spot_of(machine)
    assert "/home/autop/.codex" in spot.compose.read_text()
    assert stat.S_IMODE(spot.codex_home.stat().st_mode) == 0o770
    out = capsys.readouterr().out
    assert "Check the claude login" not in out
    assert "Sign claude in now?" not in out
    assert "autop agent status --home" in out
    assert "autop agent auth <provider> --home" in out
    assert "sk-ant-existing" not in out


def test_setup_creates_the_env_file_docker_requires(machine):
    machine["agent_env"].unlink()
    given = answers(machine)
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    assert stat.S_IMODE(machine["agent_env"].stat().st_mode) == 0o600
    assert str(machine["agent_env"]) in spot_of(machine).compose.read_text()


# ── spec 028 US5: `--upgrade` upgrades the installed command first ───────────

UV_LIST = "autop-runner v0.2.2\n- autop\n"
NEWER = "99.0.0"


def _installed(machine):
    """A container install with a credential, as an upgrade finds it."""
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    spot = spot_of(machine)
    spot.credential.write_text(
        json.dumps(
            {"url": "https://api.autop.test", "runner_id": "r-1", "token": "autop_rt"}
        )
    )
    spot.credential.chmod(0o600)
    machine["calls"].clear()


def _installers(machine, monkeypatch, *, uv_list=UV_LIST, uv_install_fails=False):
    """uv on the machine (listing `uv_list`), and an `execv` that records."""
    monkeypatch.setattr(
        wizard.selfupdate,
        "detect",
        functools.partial(
            wizard.selfupdate.detect,
            prefix="/opt/uv/tools/autop-runner",
            which=lambda name: f"/usr/local/bin/{name}",
        ),
    )
    execs: list[tuple[str, list[str]]] = []

    def execv(path, argv):
        execs.append((path, argv))
        raise SystemExit(0)

    monkeypatch.setattr(
        wizard.selfupdate,
        "reexec",
        functools.partial(wizard.selfupdate.reexec, execv=execv),
    )

    def run(argv, **kwargs):
        if argv[:1] in (["uv"], ["pipx"]):
            machine["calls"].append({"argv": list(argv), **kwargs})
            if argv == ["uv", "tool", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=uv_list, stderr="")
            if argv == ["uv", "tool", "dir"]:
                return subprocess.CompletedProcess(argv, 0, stdout="/opt/uv/tools\n")
            if argv[:3] == ["uv", "tool", "install"] and uv_install_fails:
                cause = "error: No solution found when resolving autop-runner\n"
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr=cause)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return machine["run"](argv, **kwargs)

    return run, execs


def _argvs(machine):
    return [c["argv"] for c in machine["calls"]]


def test_upgrade_runs_the_installer_then_reexecs_with_no_self_update(
    machine, monkeypatch
):
    run, execs = _installers(machine, monkeypatch)
    home = str(machine["home"] / "autop")
    original = [
        *("/old/bin/autop", "runner", "setup", "--upgrade", "--yes"),
        *("--url", "https://api.autop.test", "--home", home),
        *("--to-version", NEWER, "--image", "ghcr.io/autop-dev/runner:0.1.0"),
    ]
    monkeypatch.setattr(sys, "argv", original)
    monkeypatch.setattr(
        wizard.selfupdate.shutil,
        "which",
        lambda name: "/new/bin/autop" if name == "autop" else None,
    )
    given = answers(machine, token=None, upgrade=True, to_version=NEWER)
    with pytest.raises(SystemExit):
        wizard.run_setup(given, run=run, sleep=lambda _s: None)

    assert _argvs(machine) == [
        ["uv", "tool", "list"],
        ["uv", "tool", "dir"],
        [
            *("uv", "tool", "install", "--force", "--refresh", "--quiet"),
            f"autop-runner=={NEWER}",
        ],
    ]
    # The `autop` on PATH, every original flag unchanged, then the opt-out.
    assert execs == [
        ("/new/bin/autop", ["/new/bin/autop", *original[1:], "--no-self-update"])
    ]
    # No sudo, and the token is in no argv.
    assert not any(argv[0] == "sudo" for argv in _argvs(machine))
    assert not any("autop_enroll" in " ".join(argv) for argv, _ in execs)


def test_setup_reexec_scrubs_handoff_before_children(machine, monkeypatch, capsys):
    assert (
        wizard.run_setup(answers(machine), run=machine["run"], sleep=lambda _s: None)
        == 0
    )
    original_credential = wizard.credstore.load(spot_of(machine).credential, env={})
    original_reexec = wizard.selfupdate.reexec
    run, _ = _installers(machine, monkeypatch)
    handoff = {}

    def execve(path, argv, env):
        assert argv[1:3] == ["runner", "setup"]
        handoff.update(env)
        raise SystemExit(0)

    monkeypatch.setattr(
        wizard.selfupdate,
        "reexec",
        functools.partial(original_reexec, autop="/new/bin/autop", execve=execve),
    )
    monkeypatch.setattr(sys, "argv", ["autop", "runner", "setup", "--upgrade"])
    given = answers(machine, token=None, upgrade=True)
    with pytest.raises(SystemExit):
        wizard.run_setup(given, run=run, sleep=lambda _s: None)
    assert handoff["AUTOP_RUNNER_TOKEN"] == original_credential.token
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", handoff["AUTOP_RUNNER_TOKEN"])
    monkeypatch.setenv("AUTOP_URL", handoff["AUTOP_URL"])
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "spent-enrollment-token")
    machine["calls"].clear()
    machine["plane"].requests.clear()

    def checked_run(argv, **kwargs):
        for env in (os.environ, kwargs.get("env") or os.environ):
            assert "AUTOP_RUNNER_TOKEN" not in env
            assert "AUTOP_ENROLL_TOKEN" not in env
        return machine["run"](argv, **kwargs)

    assert (
        wizard.run_setup(
            dataclasses.replace(given, no_self_update=True),
            run=checked_run,
            sleep=lambda _s: None,
        )
        == 0
    )
    assert any(argv[:2] == ["docker", "version"] for argv in _argvs(machine))
    assert "AUTOP_RUNNER_TOKEN" not in os.environ
    assert "AUTOP_ENROLL_TOKEN" not in os.environ
    credential = wizard.credstore.load(spot_of(machine).credential, env={})
    assert credential == original_credential
    assert machine["plane"].requests == []  # no second enrollment or token read
    client = wizard._client(credential.url, credential.token)
    try:
        assert client.control_state() == {"state": None}
    finally:
        client.close()
    assert machine["plane"].auth_headers[-1] == f"Bearer {credential.token}"
    assert credential.token not in capsys.readouterr().out


def test_setup_scrubs_environment_without_losing_enrollment_answer(
    machine, monkeypatch
):
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "unrelated-runner-token")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", ENROLL)
    given = answers(machine, token=os.environ["AUTOP_ENROLL_TOKEN"])

    def checked_run(argv, **kwargs):
        env = kwargs.get("env") or os.environ
        assert "AUTOP_RUNNER_TOKEN" not in env
        assert "AUTOP_ENROLL_TOKEN" not in env
        return machine["run"](argv, **kwargs)

    assert wizard.run_setup(given, run=checked_run, sleep=lambda _s: None) == 0
    assert spot_of(machine).credential.is_file()
    assert any(path == "/register" for path, _ in machine["plane"].requests)


def test_a_version_mismatch_after_reexec_exits_1_before_preflight(
    machine, monkeypatch, capsys
):
    run, execs = _installers(machine, monkeypatch)
    given = answers(
        machine, token=None, upgrade=True, to_version=NEWER, no_self_update=True
    )
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 1
    out = capsys.readouterr().out
    assert (
        f"setup: autop {wizard.__version__} is running but version {NEWER} was "
        "requested; the upgrade did not install it"
    ) in out
    # Nothing ran: no installer, no preflight, no drain, nothing written.
    assert _argvs(machine) == []
    assert execs == []
    assert not spot_of(machine).config.exists()


def test_an_already_current_install_says_so_and_continues(machine, monkeypatch, capsys):
    _installed(machine)
    run, execs = _installers(machine, monkeypatch)
    current = wizard.__version__
    given = answers(machine, token=None, upgrade=True, to_version=current)
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    assert out.count(f"autop {current} is already installed.") == 1
    assert execs == []
    assert not any(argv[:3] == ["uv", "tool", "install"] for argv in _argvs(machine))
    # The drain, re-pin and restart as before.
    assert any(argv[-1:] == ["stop"] for argv in _argvs(machine))
    assert any(argv[-2:] == ["up", "-d"] for argv in _argvs(machine))


def test_an_unknown_installer_prints_the_manual_commands_and_continues(
    machine, monkeypatch, capsys
):
    _installed(machine)
    run, execs = _installers(machine, monkeypatch, uv_list="ruff v0.6.9\n")
    given = answers(machine, token=None, upgrade=True)
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    for command in wizard.selfupdate.MANUAL:
        assert f"  {command}\n" in out
    assert execs == []
    # Once for the self-update, once for the helper's record: reads only.
    assert [a for a in _argvs(machine) if a[0] in ("uv", "pipx")] == [
        ["uv", "tool", "list"],
        ["pipx", "list", "--short"],
    ] * 2
    assert any(argv[-1:] == ["stop"] for argv in _argvs(machine))
    assert any(argv[-2:] == ["up", "-d"] for argv in _argvs(machine))


def test_an_unknown_installer_with_a_requested_version_still_upgrades_the_image(
    machine, monkeypatch, capsys
):
    _installed(machine)
    run, execs = _installers(machine, monkeypatch, uv_list="ruff v0.6.9\n")
    given = answers(machine, token=None, upgrade=True, to_version=NEWER)
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    for command in wizard.selfupdate.MANUAL:
        assert f"  {command}\n" in out
    # Nothing here could install the requested version: no version guard.
    assert "was requested" not in out
    assert execs == []
    assert not any(argv[1:3] == ["tool", "install"] for argv in _argvs(machine))
    assert any(argv[-1:] == ["stop"] for argv in _argvs(machine))
    assert any(argv[-2:] == ["up", "-d"] for argv in _argvs(machine))


def test_an_installer_failure_exits_3_without_draining(machine, monkeypatch, capsys):
    _installed(machine)
    run, execs = _installers(machine, monkeypatch, uv_install_fails=True)
    given = answers(machine, token=None, upgrade=True, to_version=NEWER)
    compose = spot_of(machine).compose.read_text()
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Upgrade the autop command with uv: failed after" in out
    assert (
        "setup: uv upgrade failed: error: No solution found when resolving autop-runner"
    ) in out
    assert (
        "Upgrade the command by hand: uv tool install --force --refresh --quiet "
        f"autop-runner=={NEWER}"
    ) in out
    assert execs == []
    assert not any(argv[0] == "docker" for argv in _argvs(machine))
    assert spot_of(machine).compose.read_text() == compose


def test_an_unpinned_upgrade_never_installs_an_older_command(
    machine, monkeypatch, capsys
):
    """R039: right after a release PyPI's CDN can still serve an index
    without it; the unpinned `uv tool install --force --refresh autop-runner`
    then reinstalled 0.2.22 over 0.2.23 and pinned 0.2.22's image
    (2026-10-22). The spec floors at the running version, and an index that
    offers nothing at or above it leaves this command in place."""
    _installed(machine)
    run, execs = _installers(machine, monkeypatch, uv_install_fails=True)
    given = answers(machine, token=None, upgrade=True)
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    install = next(a for a in _argvs(machine) if a[:3] == ["uv", "tool", "install"])
    assert install[-1] == f"autop-runner>={wizard.__version__}"
    assert (
        f"setup: no autop newer than {wizard.__version__} could be installed"
    ) in out
    assert execs == []
    # The image upgrade still runs with this command.
    assert any(argv[0] == "docker" for argv in _argvs(machine))


DIRECT_HOST_QUERY = {
    "Darwin": ["launchctl", "print", "gui/0/dev.autop.runner"],
    "Linux": ["systemctl", "--user", "is-active", "autop-runner.service"],
}
DIRECT_HOST_STOPPED = {
    "Darwin": (0, "gui/0/dev.autop.runner = {\n\tstate = not running\n"),
    "Linux": (3, "inactive\n"),
}
DIRECT_HOST_RUNNING = {
    "Darwin": (0, "gui/0/dev.autop.runner = {\n\tstate = running\n"),
    "Linux": (0, "active\n"),
}


def _direct_host_installed(machine, monkeypatch, system):
    """A direct-host install with its unit written, as an upgrade finds it."""
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setattr(
        wizard.preflight.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(wizard.platform, "system", lambda: system)
    given = answers(machine, mode="direct-host")
    assert wizard.run_setup(given, run=machine["run"], sleep=lambda _s: None) == 0
    machine["calls"].clear()
    return given


def _supervisor(machine, run, system, answer):
    """`run` with the host supervisor answering the unit's state `answer`."""

    def answering(argv, **kwargs):
        if list(argv) != DIRECT_HOST_QUERY[system]:
            return run(argv, **kwargs)
        machine["calls"].append({"argv": list(argv), **kwargs})
        if isinstance(answer, OSError):
            raise answer
        code, out = answer
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    return answering


def _host_argvs(machine):
    return [a for a in _argvs(machine) if a[:2] != ["id", "-u"]]


def _drained_or_started(argvs):
    """Any supervisor call that stops or starts the runner."""
    return [
        a
        for a in argvs
        if (
            a[:1] == ["launchctl"]
            and a[1] in ("bootout", "bootstrap", "kill", "kickstart")
        )
        or (
            a[:2] == ["systemctl", "--user"]
            and a[2] in ("stop", "start", "restart", "kill")
        )
    ]


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_a_direct_host_upgrade_of_a_stopped_runner_runs_the_installer(
    machine, monkeypatch, system
):
    """FR-020 holds for a direct-host install too, once its supervisor says no
    runner process (whose jobs run from the package) is alive."""
    given = _direct_host_installed(machine, monkeypatch, system)
    run, execs = _installers(machine, monkeypatch)
    run = _supervisor(machine, run, system, DIRECT_HOST_STOPPED[system])
    original = ["/old/bin/autop", "runner", "setup", "--upgrade", "--yes"]
    monkeypatch.setattr(sys, "argv", original)
    upgrade = dataclasses.replace(given, upgrade=True, to_version=NEWER)
    with pytest.raises(SystemExit):
        wizard.run_setup(upgrade, run=run, sleep=lambda _s: None)

    assert _host_argvs(machine) == [
        ["uv", "tool", "list"],
        ["uv", "tool", "dir"],
        DIRECT_HOST_QUERY[system],
        [
            *("uv", "tool", "install", "--force", "--refresh", "--quiet"),
            f"autop-runner=={NEWER}",
        ],
    ]
    assert [argv for _path, argv in execs] == [
        [execs[0][0], *original[1:], "--no-self-update"]
    ]


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize("state", ["running", "unreadable", "unanswered"])
def test_a_running_direct_host_runner_is_neither_upgraded_nor_drained(
    machine, monkeypatch, capsys, system, state
):
    """Its jobs run from the package: while the supervisor says (or cannot say
    otherwise) that the runner is alive, the installer never runs, and the
    wizard exits 3 without draining it."""
    given = _direct_host_installed(machine, monkeypatch, system)
    run, execs = _installers(machine, monkeypatch)
    answer = {
        "running": DIRECT_HOST_RUNNING[system],
        "unreadable": (1, ""),
        "unanswered": OSError("no supervisor"),
    }[state]
    run = _supervisor(machine, run, system, answer)
    upgrade = dataclasses.replace(given, upgrade=True, to_version=NEWER)
    capsys.readouterr()
    assert wizard.run_setup(upgrade, run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "setup: the direct-host runner is running" in out
    drain = wizard._host_drain(system)
    assert (
        f"Drain it (`{drain}`, or `autop runner drain` if it was started by "
        "hand), then run `autop runner setup --url "
        "https://api.autop.test --execution direct-host "
        f"--home {given.home} --upgrade --to-version {NEWER}` again."
    ) in out
    assert _host_argvs(machine) == [
        ["uv", "tool", "list"],
        ["uv", "tool", "dir"],
        DIRECT_HOST_QUERY[system],
    ]
    assert execs == []


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize("runner", ["unit", "by-hand"])
def test_a_container_upgrade_never_replaces_a_live_direct_host_runners_package(
    machine, monkeypatch, capsys, system, runner
):
    """The package is shared: a container upgrade on a machine that also runs
    a direct-host runner (its unit active, or one started by hand that only
    left its pid) neither runs the installer nor touches the container."""
    _installed(machine)
    monkeypatch.setattr(wizard.platform, "system", lambda: system)
    run, execs = _installers(machine, monkeypatch)
    if runner == "unit":
        unit = wizard.service._unit(system, machine["home"])
        unit.parent.mkdir(parents=True, exist_ok=True)  # the helper's unit dir
        unit.write_text("")
        run = _supervisor(machine, run, system, DIRECT_HOST_RUNNING[system])
    else:
        state = wizard.layout("direct-host", root=machine["home"] / ".autop").state
        state.mkdir(parents=True, exist_ok=True)
        (state / wizard.service.PID_FILE_NAME).write_text(str(os.getpid()))
    compose = spot_of(machine).compose.read_text()
    given = answers(machine, token=None, upgrade=True, to_version=NEWER)
    capsys.readouterr()
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "setup: the direct-host runner is running" in out
    assert "`autop runner drain` if it was started by hand" in out
    assert _host_argvs(machine) == [
        ["uv", "tool", "list"],
        ["uv", "tool", "dir"],
        *([DIRECT_HOST_QUERY[system]] if runner == "unit" else []),
    ]
    assert execs == []
    assert spot_of(machine).compose.read_text() == compose


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_a_direct_host_installer_failure_exits_3_without_draining(
    machine, monkeypatch, capsys, system
):
    """S5.5 holds for a direct-host install: nothing stops or starts its
    runner on the way to exit 3."""
    given = _direct_host_installed(machine, monkeypatch, system)
    run, execs = _installers(machine, monkeypatch, uv_install_fails=True)
    run = _supervisor(machine, run, system, DIRECT_HOST_STOPPED[system])
    upgrade = dataclasses.replace(given, upgrade=True, to_version=NEWER)
    capsys.readouterr()
    assert wizard.run_setup(upgrade, run=run, sleep=lambda _s: None) == 3
    out = capsys.readouterr().out
    assert "Upgrade the autop command with uv: failed after" in out
    assert "setup: uv upgrade failed: error: No solution found" in out
    assert "Upgrade the command by hand: uv tool install" in out
    argvs = _host_argvs(machine)
    assert argvs[2] == DIRECT_HOST_QUERY[system]
    assert argvs[3][:3] == ["uv", "tool", "install"] and len(argvs) == 4
    assert _drained_or_started(argvs) == []
    assert execs == []


def test_a_direct_host_upgrade_without_an_installer_says_to_drain_first(
    machine, monkeypatch, capsys
):
    given = _direct_host_installed(machine, monkeypatch, "Linux")
    run, execs = _installers(machine, monkeypatch, uv_list="ruff v0.6.9\n")
    upgrade = dataclasses.replace(given, upgrade=True)
    capsys.readouterr()
    assert wizard.run_setup(upgrade, run=run, sleep=lambda _s: None) == 0
    out = capsys.readouterr().out
    assert "so it is not upgraded. Drain the runner (`systemctl --user stop" in out
    for command in wizard.selfupdate.MANUAL:
        assert f"  {command}\n" in out
    assert execs == []
    assert _drained_or_started(_argvs(machine)) == []


def test_no_self_update_skips_the_step(machine, monkeypatch):
    _installed(machine)
    run, execs = _installers(machine, monkeypatch)
    given = answers(machine, token=None, upgrade=True, no_self_update=True)
    assert wizard.run_setup(given, run=run, sleep=lambda _s: None) == 0
    assert execs == []
    # No installer runs; only the helper's record reads which one owns the
    # command (S6.6: the re-executed command records it).
    assert [a for a in _argvs(machine) if a[0] in ("uv", "pipx")] == [
        ["uv", "tool", "list"],
        ["uv", "tool", "dir"],
    ]
    record = json.loads((spot_of(machine).host_state / "helper.json").read_text())
    assert record["installer"] == "uv"
    assert any(argv[-1:] == ["stop"] for argv in _argvs(machine))


def _shared_install_docker(machine, state, *, fail=False):
    def run(argv, **kwargs):
        if argv == SHARED_DISCOVERY:
            machine["calls"].append({"argv": argv})
            return subprocess.CompletedProcess(
                argv, int(fail), stdout="a" * 64, stderr=""
            )
        if "{{json .Mounts}}" in argv:
            machine["calls"].append({"argv": argv})
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    [
                        {
                            "Type": "bind",
                            "Source": str(state),
                            "Destination": "/home/autop/.autop",
                        }
                    ]
                ),
                stderr="",
            )
        return machine["run"](argv, **kwargs)

    return run


@pytest.mark.parametrize("old_compose", [True, False])
def test_shared_compose_upgrade_checks_agent_mount_before_drain_then_root_probe(
    machine, old_compose
):
    _installed(machine)
    spot = spot_of(machine)
    old = spot.state / "compose.yml"
    spot.compose.rename(old)
    old.write_text("untrusted compose must never execute")
    if not old_compose:
        old.unlink()
    machine["calls"].clear()
    assert (
        wizard.run_setup(
            answers(machine, token=None, upgrade=True),
            run=_shared_install_docker(machine, spot.state),
            sleep=lambda _: None,
        )
        == 0
    )
    order = _argvs(machine)
    drain = ["docker", "stop", "--time", "3900", "a" * 64]
    assert drain in order
    account_probe = next(
        i
        for i, argv in enumerate(order)
        if wizard.container.AGENT_MOUNT_PROBE_SCRIPT in argv
    )
    root_probe = next(
        i for i, argv in enumerate(order) if wizard.container.PROBE_SCRIPT in argv
    )
    assert account_probe < order.index(drain) < root_probe
    assert not any(str(old) in argv for argv in order)
    if old_compose:
        assert old.read_text() == "untrusted compose must never execute"
    assert spot.compose.exists()


def test_shared_compose_failed_discovery_cannot_write_or_probe(machine):
    spot = spot_of(machine)
    spot.state.mkdir(parents=True)
    old = spot.state / "compose.yml"
    old.write_text("untrusted")
    assert (
        wizard.run_setup(
            answers(machine),
            run=_shared_install_docker(machine, spot.state, fail=True),
            sleep=lambda _: None,
        )
        != 0
    )
    assert not spot.compose.exists()
    assert not spot.config.exists()
    assert any(
        wizard.container.AGENT_MOUNT_PROBE_SCRIPT in argv for argv in _argvs(machine)
    )
    assert not any(wizard.container.PROBE_SCRIPT in argv for argv in _argvs(machine))
    assert old.read_text() == "untrusted"
