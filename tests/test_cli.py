import json
import pathlib
import stat
import subprocess

import pytest

from autop_runner import __version__, cli, credstore, isolation
from autop_runner.cli import main
from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig, git_read_env
from autop_runner.protocol import (
    APPROVAL_GATE,
    PROTOCOL_MAX,
    PROTOCOL_MIN,
    RUNNER_CONTROL,
)
from autop_runner.setup import helper, hygiene
from autop_runner.setup.layout import HOME as SETUP_HOME
from autop_runner.setup.layout import runner_json


@pytest.fixture(autouse=True)
def _allow_shared_container_for_legacy_cli_fixtures(monkeypatch):
    monkeypatch.setenv("AUTOP_ALLOW_SHARED_ACCOUNT", "1")


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


@pytest.mark.parametrize("order", ["before", "after"])
def test_runner_status_with_valid_config(
    valid_config, tmp_path, capsys, monkeypatch, order
):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    monkeypatch.setenv("AUTOP_RUNNER_TOKEN", "should-never-print")
    argv = (
        ["runner", "--config", str(path), "status"]
        if order == "before"
        else ["runner", "status", "--config", str(path)]
    )
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert f"protocol {PROTOCOL_MIN}..{PROTOCOL_MAX}" in out
    # Control spec 018 US2-S5: the pr_review approval gate is protocol 14 (13
    # was taken on main by C39's repair-spec staging first).
    assert APPROVAL_GATE == 14 <= PROTOCOL_MAX
    assert "AUTOP_RUNNER_TOKEN set" in out
    assert "should-never-print" not in out
    assert "autop-dev/example: ready" in out


def test_protocol_range_includes_ci_classification(valid_config, tmp_path, capsys):
    # atc's CI_CLASSIFICATION (control spec 020): ci_fix may report ci_failure.
    # Spec 027 raised the minimum to 16 (git_identity), past it; spec 029 the
    # maximum to 18 (register carries runtime_auth); 17 adds the
    # `epic_human_followups` kind (control spec 023); 19 the `project_audit`
    # kind (control spec 035); 22 `review_arbitration` (control spec 045); 23
    # the `authoring_turn` kind (spec 042); 25 the `setup_turn` kind (spec 044);
    # 27 carries the claiming runner's offered runtimes (control spec 065); 28
    # bounded epic context (control spec 071); 29 unified comment interpretation;
    # 30 optional pre-review coverage fields (control spec 077); 31 direct epic
    # implement packets (control spec 078); 32 pinned review specs; 33 read-only
    # sibling repos (spec 079); 34 guard refusals in run outcomes (spec 086)
    # and the mobile runner's ready tools and inventory (spec 087 US5); 35 a
    # release-ready implementation blocker (control spec 098); 36 authoring
    # proposal items may carry assignees (control spec 099); 37 universal
    # pre-review effort (control spec 101).
    assert (PROTOCOL_MIN, PROTOCOL_MAX) == (16, 39)
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    assert main(["runner", "--config", str(path), "status"]) == 0
    assert "protocol 16..39" in capsys.readouterr().out


def test_runner_control_gate_is_20():
    assert RUNNER_CONTROL == 20 <= PROTOCOL_MAX


def test_runner_status_lists_discovered_repos_and_repos_dir(
    valid_config, tmp_path, capsys
):
    """Real, local, offline `git init`/`remote add` -- see the comment at the
    top of tests/test_config.py."""
    repos = tmp_path / "repos"
    clone = repos / "app"
    clone.mkdir(parents=True)
    env = git_read_env()  # an inherited GIT_DIR must not redirect `git init`
    subprocess.run(
        ["git", "init", "-q"], cwd=clone, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/acme/app.git"],
        cwd=clone,
        check=True,
        capture_output=True,
        env=env,
    )
    valid_config["repos_dir"] = str(repos)
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    assert main(["runner", "--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "repo acme/app: ready (discovered)" in out
    assert f"repos_dir {repos}" in out


def test_runner_status_labels_a_mapping_without_a_clone(valid_config, tmp_path, capsys):
    empty = tmp_path / "ws" / "empty"
    empty.mkdir()
    valid_config["repos"]["acme/empty"] = {"workspace": str(empty)}
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    assert main(["runner", "--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "repo acme/empty: not a clone" in out
    assert "repo autop-dev/example: ready" in out


def test_runner_status_with_broken_config_exits_1(tmp_path, capsys):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps({"schema_version": 1, "name": "BAD"}))
    assert main(["runner", "--config", str(path), "status"]) == 1
    assert "name" in capsys.readouterr().out


@pytest.fixture
def plane(monkeypatch):
    from tests.fakeplane import FakePlane

    fake = FakePlane()
    monkeypatch.setattr(
        cli,
        "_client",
        lambda url, token, **kwargs: PlaneClient(
            url, token, transport=fake.transport(), **kwargs
        ),
    )
    return fake


@pytest.fixture(autouse=True)
def probes(monkeypatch):
    """`runner run` probes every configured runtime's login (spec 029): here
    against a fake CLI that answers ok, never a real provider."""
    from autop_runner.executor import agentprobe

    built: list = []

    class FakeProber(agentprobe.Prober):
        def __init__(self, runtimes, settings, env, **kw):
            def run(argv, **_kw):
                return subprocess.CompletedProcess(argv, 0, "ok", "")

            super().__init__(runtimes, settings, env, run=run)
            built.append(self)

    monkeypatch.setattr(agentprobe, "Prober", FakeProber)
    return built


@pytest.fixture
def config_file(valid_config, tmp_path):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    return path


def test_enroll_saves_the_credential_0600_and_never_prints_it(
    plane, config_file, tmp_path, capsys, monkeypatch
):
    from tests.fakeplane import CREDENTIAL, ENROLL

    cred = tmp_path / "state" / "cred.json"
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", ENROLL)
    argv = [
        "runner",
        "enroll",
        "--config",
        str(config_file),
        "--url",
        "https://api.autop.test",
        "--credential-file",
        str(cred),
    ]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "enrolled runner runner-1" in out
    assert CREDENTIAL not in out and ENROLL not in out
    assert stat.S_IMODE(cred.stat().st_mode) == 0o600
    assert json.loads(cred.read_text())["token"] == CREDENTIAL
    # The one-time token is spent.
    assert main(argv) == 4


def test_manual_compose_enrollment_keeps_credentials_off_mounts(
    plane, config_file, tmp_path, capsys, monkeypatch
):
    from tests.fakeplane import CREDENTIAL, ENROLL

    home = tmp_path / "autop"
    state = home / "runner"
    state.mkdir(parents=True)
    config = state / "runner.json"
    config.write_bytes(config_file.read_bytes())
    host = home / "runner-host"
    credential = host / "runner-credential.json"
    runner_env = host / "runner.env"
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: ENROLL)
    assert (
        main(
            [
                "runner",
                "enroll",
                "--config",
                str(config),
                "--credential-file",
                str(credential),
                "--runner-env-file",
                str(runner_env),
                "--url",
                "https://api.autop.test",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert CREDENTIAL not in output and ENROLL not in output
    assert stat.S_IMODE(host.stat().st_mode) == 0o700
    for path in (credential, runner_env):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (state / "runner-credential.json").exists()
    assert not (state / "runner.env").exists()

    compose = (pathlib.Path(__file__).parents[1] / "deploy" / "compose.yml").read_text()
    service = compose.split("services:\n", 1)[1]
    env_files = service.split("    env_file:\n", 1)[1].split("    environment:", 1)[0]
    assert "${AUTOP_RUNNER_ENV_FILE:-${HOME}/autop/runner-host/runner.env}" in env_files
    assert env_files.index("AUTOP_AGENT_ENV_FILE") < env_files.index(
        "AUTOP_RUNNER_ENV_FILE"
    )
    assert env_files.rstrip().endswith("required: true")
    volumes = service.split("    volumes:\n", 1)[1].split("    network_mode:", 1)[0]
    assert "runner-host" not in volumes and "AUTOP_RUNNER_ENV_FILE" not in volumes

    # Simulate Docker's env-file handoff and the runner's first credential load.
    for line in runner_env.read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    loaded = credstore.load(state / "runner-credential.json")
    assert loaded.token == CREDENTIAL
    assert "AUTOP_RUNNER_TOKEN" not in cli.os.environ
    assert "AUTOP_RUNNER_TOKEN" not in git_read_env()


def test_container_enrollment_enters_runner_account_before_state_access(
    plane, config_file, tmp_path, monkeypatch
):
    from tests.fakeplane import ENROLL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", ENROLL)
    entered = []
    # Only the CLI's root check is mocked; restore getuid when it enters
    # isolation so private config ownership checks see the real test user.
    getuid = cli.os.getuid
    monkeypatch.setattr(cli.os, "getuid", lambda: 0)

    def start(mode):
        entered.append(mode)
        monkeypatch.setattr(cli.os, "getuid", getuid)

    monkeypatch.setattr(isolation, "start", start)
    load = RunnerConfig.load

    def config_load(path):
        assert entered == ["container"]
        return load(path)

    monkeypatch.setattr(RunnerConfig, "load", config_load)
    save = credstore.save

    def credential_save(path, cred):
        assert entered == ["container"]
        save(path, cred)

    monkeypatch.setattr(credstore, "save", credential_save)
    cred = tmp_path / "runner-owned" / "credential.json"
    assert (
        main(
            [
                "runner",
                "enroll",
                "--config",
                str(config_file),
                "--url",
                "https://api.autop.test",
                "--credential-file",
                str(cred),
            ]
        )
        == 0
    )
    assert stat.S_IMODE(cred.stat().st_mode) == 0o600


def test_enroll_rejects_non_tokens_and_plain_http(
    config_file, tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "hunter2")
    assert (
        main(
            [
                "runner",
                "enroll",
                "--config",
                str(config_file),
                "--url",
                "https://x.test",
            ]
        )
        == 1
    )
    monkeypatch.setenv("AUTOP_ENROLL_TOKEN", "autop_enroll_" + "z" * 40)
    assert (
        main(
            [
                "runner",
                "enroll",
                "--config",
                str(config_file),
                "--url",
                "http://api.autop.dev",
            ]
        )
        == 1
    )
    assert "https" in capsys.readouterr().out


def test_run_once_executes_a_job(plane, config_file, tmp_path, monkeypatch):
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")

    cred = tmp_path / "cred.json"
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    plane.add_job(duration_seconds=0)
    argv = [
        "runner",
        "run",
        "--once",
        "--config",
        str(config_file),
        "--credential-file",
        str(cred),
    ]
    assert main(argv) == 0
    assert [t["action"] for t in plane.terminal.values()] == ["complete"]
    assert not (tmp_path / "runner.pid").exists()  # cleaned up


def _run_argv(config_file, cred):
    return [
        "runner",
        "run",
        "--config",
        str(config_file),
        "--credential-file",
        str(cred),
    ]


@pytest.mark.parametrize("value", [None, "", "host", "Container"])
def test_run_requires_an_explicit_execution_mode(
    value, config_file, tmp_path, capsys, monkeypatch
):
    """FR-026: container is the default install; direct-host is opt-in. Without
    a declared mode, `run` refuses before touching the credential or network."""
    if value is not None:
        monkeypatch.setenv("AUTOP_EXECUTION", value)
    assert main(_run_argv(config_file, tmp_path / "absent.json")) == 1
    out = capsys.readouterr().out
    assert "AUTOP_EXECUTION=direct-host" in out
    assert "credential" not in out  # refused before reading it


def test_direct_host_opt_in_warns(plane, config_file, tmp_path, capsys, monkeypatch):
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    cred = tmp_path / "cred.json"
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    plane.add_job(duration_seconds=0)
    assert main([*_run_argv(config_file, cred), "--once"]) == 0
    assert "WARNING: direct-host execution" in capsys.readouterr().err


def test_status_names_a_docker_hosted_runner_when_the_host_has_no_config(
    tmp_path, capsys, monkeypatch
):
    """Control C77: `autop runner setup` puts the runner in Docker; the host
    then has no config or credential, and `status` must say the runner is the
    container rather than read as nothing installed."""
    from autop_runner import cli

    monkeypatch.setattr(
        cli,
        "docker_runner_containers",
        lambda run=None: ["autop-runner-runner-1: Up 22 hours"],
    )
    assert main(["runner", "status", "--config", str(tmp_path / "missing.json")]) == 0
    out = capsys.readouterr().out
    assert "config file not found" in out
    assert "container autop-runner-runner-1: Up 22 hours" in out
    assert "docker logs autop-runner-runner-1" in out


def test_status_without_a_container_still_fails_on_a_missing_config(
    tmp_path, capsys, monkeypatch
):
    from autop_runner import cli

    monkeypatch.setattr(cli, "docker_runner_containers", lambda run=None: [])
    assert main(["runner", "status", "--config", str(tmp_path / "missing.json")]) == 1
    assert "container autop-runner" not in capsys.readouterr().out


def test_docker_runner_containers_filters_by_name_or_image():
    from autop_runner import cli

    class Done:
        stdout = (
            "autop-runner-runner-1\tUp 22 hours\tghcr.io/autop-dev/runner\n"
            "pg\tUp 2 hours\tpostgres:17\n"
            "custom\tUp 1 hour\tghcr.io/autop-dev/runner:0.2.15\n"
        )

    assert cli.docker_runner_containers(lambda *a, **k: Done()) == [
        "autop-runner-runner-1: Up 22 hours",
        "custom: Up 1 hour",
    ]

    def boom(*a, **k):
        raise OSError("no docker")

    assert cli.docker_runner_containers(boom) == []


def test_container_status_with_installed_config_omits_process_line(
    tmp_path, capsys, monkeypatch
):
    from autop_runner import cli
    from autop_runner.setup.layout import layout as real_layout

    root = tmp_path / ".autop"
    home = tmp_path / "autop"
    container = real_layout("container", root=root, home=home)
    container.state.mkdir(parents=True)
    container.config.write_text(
        runner_json(name="container", max_concurrent_jobs=1, repos={}, runtimes=[])
    )
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    monkeypatch.setattr(
        cli,
        "layout",
        lambda mode: real_layout(mode, root=root, home=home),
    )
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", container.config)

    assert main(["runner", "status"]) == 0
    out = capsys.readouterr().out
    assert "execution container" in out
    assert "\nprocess " not in out  # Docker's to report, not this host's units


def test_direct_host_status_with_custom_config_omits_process_line(
    config_file, capsys, monkeypatch
):
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")

    assert main(["runner", "status", "--config", str(config_file)]) == 0
    out = capsys.readouterr().out
    assert "execution direct-host" in out
    assert "\nprocess " not in out  # A custom config names no installed service


def test_direct_host_status_ignores_stale_container_state(
    tmp_path, capsys, monkeypatch
):
    from autop_runner import cli
    from autop_runner.setup.layout import layout as real_layout

    root = tmp_path / ".autop"
    home = tmp_path / "autop"
    direct = real_layout("direct-host", root=root, home=home)
    stale = real_layout("container", root=root, home=home)
    direct.state.mkdir(parents=True)
    direct.config.write_text(
        runner_json(name="host", max_concurrent_jobs=1, repos={}, runtimes=[])
    )
    stale.state.mkdir(parents=True)
    stale.config.write_text(
        runner_json(name="stale", max_concurrent_jobs=1, repos={}, runtimes=[])
    )
    isolation.record(stale.state, isolation.Isolation("separate", 1001, 20))
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    monkeypatch.setattr(
        cli,
        "layout",
        lambda mode: real_layout(mode, root=root, home=home),
    )
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", direct.config)
    asked = []
    monkeypatch.setattr(
        cli.service,
        "process_line",
        lambda system, *, home, state: asked.append(state) or "process STOPPED",
    )

    assert cli.cmd_status(direct.config) == 0
    out = capsys.readouterr().out
    assert asked == [direct.state] and "process STOPPED" in out
    assert "name=host" in out and "name=stale" not in out
    assert "agent isolation: shared account" in out
    assert "agent isolation: separate account" not in out


def test_run_refuses_a_world_readable_credential(
    config_file, tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    cred = tmp_path / "cred.json"
    credstore.save(cred, credstore.Credential("https://x.test", "r", "t"))
    cred.chmod(0o644)
    assert (
        main(
            [
                "runner",
                "run",
                "--config",
                str(config_file),
                "--credential-file",
                str(cred),
            ]
        )
        == 1
    )
    assert "chmod 600" in capsys.readouterr().out


def test_drain_without_a_running_runner(tmp_path, capsys):
    assert main(["runner", "drain", "--credential-file", str(tmp_path / "c.json")]) == 1
    assert "no running runner" in capsys.readouterr().out


def test_drain_signals_the_recorded_pid(tmp_path, monkeypatch):
    (tmp_path / "runner.pid").write_text("4242")
    sent = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    assert main(["runner", "drain", "--credential-file", str(tmp_path / "c.json")]) == 0
    assert sent == [(4242, cli.signal.SIGTERM)]


def test_unknown_group_is_rejected():
    with pytest.raises(SystemExit) as exc:
        main(["frobnicate"])
    assert exc.value.code == 2


def _setup_layouts(monkeypatch, tmp_path):
    from autop_runner.setup import layout as setup_layout

    monkeypatch.setattr(
        cli,
        "layout",
        # Never the real ~/autop, whatever --home says.
        lambda mode, home: setup_layout.layout(
            mode, root=tmp_path, home=tmp_path / "autop"
        ),
    )
    monkeypatch.setattr(cli, "LEGACY_STATE", tmp_path / "container")
    monkeypatch.delenv("AUTOP_URL", raising=False)
    seen = []
    monkeypatch.setattr(cli, "run_setup", lambda answers: seen.append(answers) or 0)
    return seen


def test_setup_reuses_the_url_from_an_existing_credential(
    tmp_path, monkeypatch, capsys
):
    seen = _setup_layouts(monkeypatch, tmp_path)
    path = tmp_path / "runner-credential.json"  # the direct-host layout
    credstore.save(
        path, credstore.Credential("https://api.autop.test", "r-1", "autop_rt_x")
    )
    assert main(["runner", "setup", "--yes"]) == 0
    assert seen[0].url == "https://api.autop.test"
    out = capsys.readouterr().out
    assert f"setup: using the Autop URL from {path}" in out
    assert "autop_rt_x" not in out


def test_setup_prefers_the_credential_of_the_mode_being_set_up(
    tmp_path, monkeypatch, capsys
):
    seen = _setup_layouts(monkeypatch, tmp_path)
    home = ["--home", str(tmp_path / "autop")]
    for path, url in (
        (tmp_path / "container" / "runner-credential.json", "https://l.autop.test"),
        (tmp_path / "runner-credential.json", "https://d.autop.test"),
    ):
        credstore.save(path, credstore.Credential(url, "r-1", "autop_rt_x"))
    # A container install not yet moved under --home is still found.
    assert main(["runner", "setup", "--yes", *home]) == 0
    new = tmp_path / "autop" / "runner-host" / "runner-credential.json"
    credstore.save(new, credstore.Credential("https://c.autop.test", "r-1", "x"))
    # The new location wins over the legacy one, and the mode being set up wins.
    assert main(["runner", "setup", "--yes", *home]) == 0
    assert main(["runner", "setup", "--yes", "--execution", "direct-host", *home]) == 0
    assert [a.url for a in seen] == [
        "https://l.autop.test",
        "https://c.autop.test",
        "https://d.autop.test",
    ]


def test_setup_passes_home(tmp_path, monkeypatch):
    seen = _setup_layouts(monkeypatch, tmp_path)
    url = ["--url", "https://api.autop.test", "--yes"]
    assert main(["runner", "setup", *url]) == 0
    assert main(["runner", "setup", *url, "--home", str(tmp_path / "w")]) == 0
    assert seen[0].home == SETUP_HOME
    assert seen[1].home == tmp_path / "w"


def test_setup_passes_install_engine(tmp_path, monkeypatch):
    seen = _setup_layouts(monkeypatch, tmp_path)
    url = ["--url", "https://api.autop.test", "--yes"]
    assert main(["runner", "setup", *url]) == 0
    assert main(["runner", "setup", *url, "--install-engine"]) == 0
    assert seen[0].install_engine is False
    assert seen[1].install_engine is True


def test_setup_passes_to_version_and_no_self_update(tmp_path, monkeypatch):
    seen = _setup_layouts(monkeypatch, tmp_path)
    url = ["--url", "https://api.autop.test", "--yes", "--upgrade"]
    assert main(["runner", "setup", *url]) == 0
    assert main(["runner", "setup", *url, "--to-version", "0.2.3"]) == 0
    assert main(["runner", "setup", *url, "--no-self-update"]) == 0
    assert (seen[0].to_version, seen[0].no_self_update) == (None, False)
    assert (seen[1].to_version, seen[1].no_self_update) == ("0.2.3", False)
    assert (seen[2].to_version, seen[2].no_self_update) == (None, True)


def test_setup_without_any_url_still_fails(tmp_path, monkeypatch, capsys):
    seen = _setup_layouts(monkeypatch, tmp_path)
    assert main(["runner", "setup", "--yes"]) == 1
    assert seen == []
    assert "setup: pass --url or set AUTOP_URL" in capsys.readouterr().out


def test_report_filters_runtimes_by_the_prober_and_carries_states(valid_config):
    from autop_runner.config import RunnerConfig

    class Prober:
        def snapshot(self):
            return ["codex"], {"claude": {"state": "failed"}, "codex": {"state": "ok"}}

    cfg = RunnerConfig.from_dict({**valid_config, "runtimes": ["claude", "codex"]})
    plain = cli.report(cfg)
    assert plain["runtimes_ready"] == ["claude", "codex"]
    assert "runtime_auth" not in plain
    probed = cli.report(cfg, Prober())
    assert probed["runtimes_ready"] == ["codex"]
    assert probed["runtime_auth"]["claude"] == {"state": "failed"}


def test_report_carries_execution_and_helper(valid_config, tmp_path, monkeypatch):
    from autop_runner.config import RunnerConfig

    cfg = RunnerConfig.from_dict(valid_config)
    state = tmp_path / "state"
    state.mkdir()
    helper_file = state / cli.HELPER_FILE
    monkeypatch.setenv("AUTOP_EXECUTION", "container")

    for installer in ("uv", "pipx", "venv"):
        helper_file.write_text(json.dumps({"installer": installer}))
        body = cli.report(cfg, state_dir=state)
        assert body["execution"] == "container"
        assert body["helper"] is True

    for content in (
        json.dumps({"installer": "unknown"}),
        json.dumps({"installer": []}),
        json.dumps({"installer": {}}),
        "{",
        "[]",
    ):
        helper_file.write_text(content)
        assert cli.report(cfg, state_dir=state)["helper"] is False

    helper_file.unlink()
    assert cli.report(cfg, state_dir=state)["helper"] is False
    assert cli.report(cfg, state_dir=tmp_path / "missing")["helper"] is False

    helper_file.write_text(json.dumps({"installer": "uv"}))
    read_text = type(helper_file).read_text

    def unreadable(path, *args, **kwargs):
        if path == helper_file:
            raise PermissionError("unreadable")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(helper_file), "read_text", unreadable)
        assert cli.report(cfg, state_dir=state)["helper"] is False

    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    body = cli.report(cfg, state_dir=state)
    assert body["execution"] == "direct-host"
    assert body["helper"] is False


def test_run_builds_a_prober_from_the_configured_runtimes(
    plane, config_file, tmp_path, monkeypatch, probes
):
    from autop_runner import worker as worker_module
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    monkeypatch.setenv("AUTOP_AGENT_PROBE_INTERVAL_SECONDS", "900")
    configured_file = json.loads(config_file.read_text())
    configured_file["mobile"] = {
        "android_home": str(tmp_path / "android"),
        "java_home": str(tmp_path / "java"),
        "flutter": "3.24.3",
    }
    config_file.write_text(json.dumps(configured_file))
    seen = {}
    real = worker_module.Worker

    class SpyWorker(real):
        def __init__(self, *a, **kw):
            seen.update(kw)
            super().__init__(*a, **kw)

    monkeypatch.setattr(cli, "Worker", SpyWorker)
    cred = tmp_path / "cred.json"
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    plane.add_job(duration_seconds=0)
    assert main([*_run_argv(config_file, cred), "--once"]) == 0
    (prober,) = probes
    configured = json.loads(config_file.read_text())["runtimes"]
    assert prober.runtimes == configured
    assert prober.settings.agent_probe_interval_seconds == 900
    assert prober.settings.mobile == RunnerConfig.load(config_file).mobile
    assert seen["prober"] is prober and seen["execution"] == "container"
    assert seen["repos_dir"] == RunnerConfig.load(config_file).repos_dir
    body = next(b for path, b in plane.requests if path == "/register")
    assert body["runtimes_ready"] == configured
    assert set(body["runtime_auth"]) == set(configured)
    assert body["execution"] == "container"
    assert body["helper"] is False


def test_run_passes_the_state_dir_to_the_report(
    plane, config_file, tmp_path, monkeypatch, probes
):
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / cli.HELPER_FILE).write_text(json.dumps({"installer": "uv"}))
    cred = state / "cred.json"
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    calls, bodies = [], []
    real_report = cli.report

    def report(cfg, prober=None, *, state_dir=None):
        calls.append((prober, state_dir))
        return real_report(cfg, prober, state_dir=state_dir)

    class SpyWorker:
        def __init__(self, _client, build_report, **_kwargs):
            self.build_report = build_report

        def run(self, *, max_jobs=None):
            bodies.extend((self.build_report(), self.build_report()))
            return 0

        def signal_received(self):
            pass

    monkeypatch.setattr(cli, "report", report)
    monkeypatch.setattr(cli, "Worker", SpyWorker)
    assert main([*_run_argv(config_file, cred), "--once"]) == 0
    (prober,) = probes
    assert calls == [(prober, state), (prober, state)]
    assert [body["helper"] for body in bodies] == [True, True]


def test_run_passes_the_state_dir_and_the_handler_sets_signalled(
    plane, config_file, tmp_path, monkeypatch, probes
):
    """Control spec 028 S2.2: the marker goes next to the credential, and
    SIGTERM ends the idle wait as well as claiming."""
    import signal

    from autop_runner import worker as worker_module
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    built, handlers = [], {}
    real = worker_module.Worker

    class SpyWorker(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            built.append((self, kw))

    monkeypatch.setattr(cli, "Worker", SpyWorker)
    monkeypatch.setattr(signal, "signal", lambda sig, fn: handlers.setdefault(sig, fn))
    state = tmp_path / "state"
    cred = state / "cred.json"
    state.mkdir(mode=0o700)
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    plane.add_job(duration_seconds=0)
    assert main([*_run_argv(config_file, cred), "--once"]) == 0
    ((w, kw),) = built
    assert kw["state_dir"] == state
    assert not w.signalled.is_set()
    handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert w.stop.is_set() and w.signalled.wait(5)  # set off the signal frame


@pytest.mark.parametrize("state", [None, "succeeded"])
def test_sigterm_before_its_event_wakes_still_keeps_the_marker(
    plane, config_file, tmp_path, monkeypatch, probes, state
):
    """Control spec 028 S2.2 through the installed handler: SIGTERM lands
    while the report is in flight and the thread that wakes `signalled` has
    not run yet; the terminal reply read next still keeps the marker."""
    import signal

    from autop_runner import worker as worker_module
    from tests.fakeplane import CREDENTIAL

    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    handlers, held = {}, []

    class Thread:
        """The claim slot runs inline; every other thread (the waker of
        `signalled` included) is started but never gets to run."""

        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            if self.target.__name__ == "_loop":
                self.target(*self.args)
            else:
                held.append(self.target)

        def join(self):
            pass

    monkeypatch.setattr(signal, "signal", lambda sig, fn: handlers.setdefault(sig, fn))
    monkeypatch.setattr(worker_module.threading, "Thread", Thread)
    state_dir = tmp_path / "state"
    cred = state_dir / "cred.json"
    state_dir.mkdir(mode=0o700)
    credstore.save(
        cred, credstore.Credential("https://api.autop.test", "r", CREDENTIAL)
    )
    plane.control_requested = {"action": "upgrade", "mode": "safe", "version": "1"}
    plane.control_state = {"state": state}
    plane.on_control = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert main([*_run_argv(config_file, cred), "--once"]) == 0
    assert (state_dir / "control-request.json").exists()
    assert len(plane.control_reports) == 1
    (waker,) = [t for t in held if t.__name__ == "set"]
    assert not waker.__self__.is_set()  # the Event never woke: the flag held


@pytest.mark.parametrize(
    ("outcome", "code"),
    [("succeeded", 0), ("skipped", 0), (None, 0), ("failed", 1)],
)
def test_runner_helper_once_dispatches_and_maps_the_outcome_to_an_exit_code(
    tmp_path, monkeypatch, outcome, code
):
    built = []

    class FakeHelper:
        def __init__(self, spot, *, home):
            built.append((spot, home))

        def once(self):
            return outcome

        def run_forever(self):
            raise AssertionError("--once runs one pass")

    monkeypatch.setattr(cli, "Helper", FakeHelper)
    assert (
        main(["runner", "helper", "--home", str(tmp_path / "autop"), "--once"]) == code
    )
    spot, home = built[0]
    assert home == tmp_path / "autop"
    assert spot.mode == "container"
    assert spot.state == tmp_path / "autop" / "runner"
    assert (
        spot.credential == tmp_path / "autop" / "runner-host" / "runner-credential.json"
    )
    # The worker writes the marker the helper reads: one name on both sides.
    assert helper.MARKER == cli.MARKER_FILE


def test_runner_clean_dry_run_prints_the_plan_and_removes_nothing(
    tmp_path, monkeypatch, capsys
):
    old = hygiene.Image("1" * 12, "0.2.1", "sha256:" + "a" * 64, 42)
    current = hygiene.Image("2" * 12, "0.2.2", "sha256:" + "b" * 64, 43)
    monkeypatch.setattr(
        cli.hygiene,
        "plan",
        lambda *_args, **_kwargs: hygiene.Plan(
            [old], [(current, "pinned")], ["c" * 12]
        ),
    )
    monkeypatch.setattr(
        cli.hygiene,
        "apply",
        lambda *_args, **_kwargs: pytest.fail("dry-run must not apply the plan"),
    )
    assert main(["runner", "clean", "--home", str(tmp_path), "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"remove 0.2.1 {'1' * 12} 42 bytes",
        f"keep 0.2.2 {'2' * 12} 43 bytes (pinned)",
        f"prune dangling images (--filter dangling=true, --filter label={hygiene.LABEL})",
        f"container {'c' * 12}",
    ]


def test_runner_clean_dry_run_prints_why_dangling_prune_is_skipped(
    tmp_path, monkeypatch, capsys
):
    current = hygiene.Image("2" * 12, "0.2.2", "sha256:" + "b" * 64, 43)
    monkeypatch.setattr(
        cli.hygiene,
        "plan",
        lambda *_args, **_kwargs: hygiene.Plan(
            [],
            [(current, "current image unresolved")],
            [],
            prune_dangling=False,
            prune_skip_reason="current image unresolved",
        ),
    )
    monkeypatch.setattr(
        cli.hygiene,
        "apply",
        lambda *_args, **_kwargs: pytest.fail("dry-run must not apply the plan"),
    )

    assert main(["runner", "clean", "--home", str(tmp_path), "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"keep 0.2.2 {'2' * 12} 43 bytes (current image unresolved)",
        "skip dangling image prune (current image unresolved)",
    ]


def test_runner_clean_exit_code_follows_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cli.hygiene, "plan", lambda *_args, **_kwargs: hygiene.Plan([], [], [])
    )
    outcomes = iter(
        [hygiene.Result([], 0, [], []), hygiene.Result([], 0, [], ["failed"])]
    )
    monkeypatch.setattr(cli.hygiene, "apply", lambda *_args, **_kwargs: next(outcomes))
    argv = ["runner", "clean", "--home", str(tmp_path)]
    assert main(argv) == 0
    assert main(argv) == 1


def test_runner_clean_prints_an_in_use_keep_reason(tmp_path, monkeypatch, capsys):
    old = hygiene.Image("1" * 12, "0.2.1", "sha256:" + "a" * 64, 42)
    monkeypatch.setattr(
        cli.hygiene, "plan", lambda *_args, **_kwargs: hygiene.Plan([old], [], [])
    )
    monkeypatch.setattr(
        cli.hygiene,
        "apply",
        lambda *_args, **_kwargs: hygiene.Result(
            [],
            0,
            ["0.2.1: conflict: image is being used by running container xyz"],
            [old.id],
        ),
    )

    assert main(["runner", "clean", "--home", str(tmp_path)]) == 1
    assert (
        "keep 0.2.1: conflict: image is being used by running container xyz"
        in capsys.readouterr().out.splitlines()
    )
