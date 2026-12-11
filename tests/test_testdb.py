"""The runner's disposable test PostgreSQL (control C99): config, setup
persistence, container compose rendering and the direct-host lifecycle."""

import json
import subprocess

import pytest

from autop_runner import testdb
from autop_runner.config import ConfigError, RunnerConfig, TestPostgres
from autop_runner.setup import layout as L
from autop_runner.setup.wizard import Answers, chosen_test_postgres

BASE = {"schema_version": 1, "name": "r1", "max_concurrent_jobs": 2}
ATC = TestPostgres("ATC_TEST_DATABASE_URL")


def test_config_reads_the_exported_variable_name():
    cfg = RunnerConfig.from_dict(
        {**BASE, "test_postgres": {"env": "ATC_TEST_DATABASE_URL"}}
    )
    assert cfg.test_postgres == ATC
    assert RunnerConfig.from_dict(BASE).test_postgres is None


@pytest.mark.parametrize(
    "raw",
    [
        True,
        {},
        {"env": "lower_case"},
        {"env": "AUTOP_URL"},
        {"env": "GIT_DIR"},
        {"env": "GH_HOST"},
        {"env": "GITHUB_API"},
        {"env": "DB_PASSWORD"},
        {"env": "MY_TOKEN_URL"},
        {"env": "A" * 65},
    ],
)
def test_config_refuses_malformed_or_credential_shaped_names(raw):
    with pytest.raises(ConfigError, match="test_postgres"):
        RunnerConfig.from_dict({**BASE, "test_postgres": raw})


def test_runner_json_round_trips_the_choice(tmp_path):
    text = L.runner_json(
        name="r1", max_concurrent_jobs=2, repos={}, runtimes=[], test_postgres=ATC
    )
    assert json.loads(text)["test_postgres"] == {"env": "ATC_TEST_DATABASE_URL"}
    assert RunnerConfig.from_dict(json.loads(text)).test_postgres == ATC
    plain = L.runner_json(name="r1", max_concurrent_jobs=2, repos={}, runtimes=[])
    assert "test_postgres" not in json.loads(plain)


def _old(test_postgres=None):
    return RunnerConfig.from_dict(
        {**BASE, **({"test_postgres": {"env": test_postgres}} if test_postgres else {})}
    )


def test_a_rerun_or_upgrade_keeps_the_previous_choice():
    # The wizard rewrites runner.json on every run, upgrades included.
    answers = Answers(url="https://api.autop.test")
    assert chosen_test_postgres(answers, _old("ATC_TEST_DATABASE_URL")) == ATC
    assert chosen_test_postgres(answers, _old()) is None
    assert chosen_test_postgres(answers, None) is None


def test_flags_set_or_clear_the_choice():
    on = Answers(url="https://api.autop.test", test_postgres_env="APP_TEST_DB_URL")
    assert chosen_test_postgres(on, _old("ATC_TEST_DATABASE_URL")) == TestPostgres(
        "APP_TEST_DB_URL"
    )
    off = Answers(url="https://api.autop.test", no_test_postgres=True)
    assert chosen_test_postgres(off, _old("ATC_TEST_DATABASE_URL")) is None


def _compose(tmp_path, test_postgres=None):
    spot = L.layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    return L.compose_yaml(
        spot,
        image_ref="ghcr.io/autop-dev/runner@sha256:" + "a" * 64,
        repos_dir=tmp_path / "autop" / "repos",
        uid=501,
        gid=20,
        agent_env=tmp_path / "agent.env",
        test_postgres=test_postgres,
    )


def test_compose_without_the_database_is_unchanged(tmp_path):
    text = _compose(tmp_path)
    assert "    network_mode: bridge\n" in text
    assert "test-postgres" not in text and "networks" not in text
    assert "\n\n    volumes:" not in text and "$" not in text
    assert text.endswith('max-file: "5"\n')


def test_compose_with_the_database_isolates_it_on_an_internal_network(tmp_path):
    text = _compose(tmp_path, ATC)
    runner, rest = text.split("\n  test-postgres:\n")
    assert "network_mode" not in runner
    assert "    networks: [egress, testdb]\n" in runner
    assert (
        '      ATC_TEST_DATABASE_URL: "postgresql://autop:autop@test-postgres:5432/'
        'atc_test"\n    volumes:'
    ) in runner
    assert "condition: service_healthy" in runner
    service, networks = rest.split("\nnetworks:\n")
    assert "    networks: [testdb]\n" in service
    assert "ports" not in service and "      - /var/lib/postgresql/data\n" in service
    assert "  testdb:\n    internal: true\n" in networks


class Docker:
    """Answers `docker` argv by its leading subcommand, recording every call."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        answer = self.answers.get(argv[1], (0, ""))
        rc, out = answer() if callable(answer) else answer
        return subprocess.CompletedProcess(argv, rc, out, "boom\n" if rc else "")


URL = "postgresql://autop:autop@127.0.0.1:54329/atc_test"


def test_a_missing_container_is_created_on_localhost_only():
    docker = Docker(inspect=(1, ""))
    assert testdb.ensure(run=docker, sleep=lambda _: None) == URL
    created = docker.calls[1]
    assert created == testdb.run_argv()
    assert "127.0.0.1:54329:5432" in created and "--tmpfs" in created
    assert docker.calls[2][:3] == ["docker", "exec", testdb.CONTAINER]


def test_a_stopped_container_is_started_and_a_running_one_left_alone():
    stopped = Docker(inspect=(0, "false\n"))
    assert testdb.ensure(run=stopped, sleep=lambda _: None) == URL
    assert stopped.calls[1] == ["docker", "start", testdb.CONTAINER]
    running = Docker(inspect=(0, "true\n"))
    assert testdb.ensure(run=running, sleep=lambda _: None) == URL
    assert [call[1] for call in running.calls] == ["inspect", "exec"]


def test_readiness_is_polled_then_given_up():
    answers = iter([(1, ""), (1, ""), (0, "")])
    docker = Docker(inspect=(0, "true\n"), exec=lambda: next(answers))
    assert testdb.ensure(run=docker, sleep=lambda _: None) == URL
    never = Docker(inspect=(0, "true\n"), exec=(1, ""))
    assert testdb.ensure(run=never, sleep=lambda _: None) is None


@pytest.mark.parametrize(
    "docker",
    [
        Docker(inspect=(1, ""), run=(125, "")),
        Docker(inspect=(0, "false\n"), start=(1, "")),
    ],
)
def test_docker_failures_degrade_to_no_database(docker):
    assert testdb.ensure(run=docker, sleep=lambda _: None) is None


def test_no_docker_binary_degrades_to_no_database():
    def missing(argv, **kwargs):
        raise FileNotFoundError("docker")

    assert testdb.ensure(run=missing, sleep=lambda _: None) is None


def test_apply_exports_only_for_a_configured_direct_host_runner():
    env = {}
    assert testdb.apply(ATC, "direct-host", env, provide=lambda: URL) == URL
    assert env == {"ATC_TEST_DATABASE_URL": URL}
    for cfg, mode in ((None, "direct-host"), (ATC, "container")):
        env = {}
        assert testdb.apply(cfg, mode, env, provide=lambda: URL) is None
        assert env == {}


def test_apply_keeps_an_operator_value_and_skips_without_docker():
    env = {"ATC_TEST_DATABASE_URL": "postgresql://own"}
    assert testdb.apply(ATC, "direct-host", env, provide=lambda: URL) == (
        "postgresql://own"
    )
    assert env["ATC_TEST_DATABASE_URL"] == "postgresql://own"
    env = {}
    assert testdb.apply(ATC, "direct-host", env, provide=lambda: None) is None
    assert env == {}
