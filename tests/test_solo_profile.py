"""The operator's profile fences registration and runner Git transport."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from autop_runner import cli, credstore, gitenv
from autop_runner.client import PlaneClient, ProfileMismatch
from autop_runner.credentials.env import FORGE_GIT_DIR, job_env
from autop_runner.executor.runtime import run_agent
from autop_runner.protocol import SOLO_RUNNER
from autop_runner.worker import EXIT_INCOMPATIBLE, Worker
from tests.fakeplane import CREDENTIAL, ENROLL, FakePlane


@pytest.fixture
def runner(tmp_path, monkeypatch):
    config = tmp_path / "runner.json"
    config.write_text(
        json.dumps(
            {"schema_version": 1, "name": "test-runner", "max_concurrent_jobs": 1}
        )
    )
    credential = tmp_path / "runner-credential.json"
    credstore.save(
        credential, credstore.Credential("http://localhost", "runner-1", CREDENTIAL)
    )
    plane = FakePlane()
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "cloud")
    monkeypatch.setattr(cli.signal, "signal", lambda *_: None)
    monkeypatch.setattr(
        cli,
        "_client",
        lambda url, token, **kwargs: PlaneClient(
            url, token, transport=plane.transport(), **kwargs
        ),
    )

    def start():
        return cli.main(
            [
                "runner",
                "run",
                "--once",
                "--config",
                str(config),
                "--credential-file",
                str(credential),
            ]
        )

    return plane, start


def git_config(env):
    return {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }


def test_default_is_cloud_and_git_env_is_unchanged(runner):
    plane, start = runner
    plane.add_job(duration_seconds=0)

    assert start() == 0
    assert [result["action"] for result in plane.terminal.values()] == ["complete"]
    assert "profile" not in plane.requests[0][1]
    assert plane.claim_protocols == [16]
    env = gitenv.runner_git_env({"AUTOP_PROFILE": "solo", "GIT_ALLOW_PROTOCOL": "file"})
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert git_config(env) == dict(gitenv.HARDENING)
    assert git_config(env)["protocol.file.allow"] == "never"


def test_solo_runner_stops_on_a_cloud_plane(runner, monkeypatch, caplog):
    plane, start = runner
    monkeypatch.setenv("AUTOP_PROFILE", "solo")
    plane.add_job(duration_seconds=0)

    assert start() == EXIT_INCOMPATIBLE
    assert "runner profile 'solo' does not match plane profile 'cloud'" in caplog.text
    assert [path for path, _ in plane.requests] == ["/register"]


def test_cloud_runner_stops_on_a_solo_plane(runner, caplog):
    plane, start = runner
    plane.profile = "solo"
    plane.plane_range = (SOLO_RUNNER, SOLO_RUNNER)
    plane.add_job(duration_seconds=0)

    assert start() == EXIT_INCOMPATIBLE
    assert "runner profile 'cloud' does not match plane profile 'solo'" in caplog.text
    assert [path for path, _ in plane.requests] == ["/register"]


def test_solo_git_env_allows_file_and_no_network(runner, monkeypatch, tmp_path):
    plane, start = runner
    plane.profile = "solo"
    plane.plane_range = (SOLO_RUNNER, SOLO_RUNNER)
    plane.add_job(duration_seconds=0)
    monkeypatch.setenv("AUTOP_PROFILE", "solo")
    assert start() == 0
    assert plane.claim_protocols == [SOLO_RUNNER]

    env = gitenv.runner_git_env({**os.environ, "AUTOP_PROFILE": "cloud"})
    assert env["GIT_ALLOW_PROTOCOL"] == "file"
    assert git_config(env) == {
        **dict(gitenv.HARDENING),
        "protocol.file.allow": "always",
    }
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], env=env, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "ls-remote", str(bare)], env=env, check=True, capture_output=True
    )
    refused = subprocess.run(
        ["git", "ls-remote", "https://127.0.0.1:1/example.git"],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert refused.returncode != 0
    assert "transport 'https' not allowed" in refused.stderr


@pytest.mark.parametrize("profile", ["bogus", ""])
def test_unknown_profile_is_a_start_error(runner, monkeypatch, capsys, profile):
    plane, start = runner
    monkeypatch.setenv("AUTOP_PROFILE", profile)

    assert start() == 1
    assert f"unknown AUTOP_PROFILE {profile!r}" in capsys.readouterr().out
    assert plane.requests == []


@pytest.mark.parametrize("profile", ["cloud", "solo"])
def test_agent_env_has_no_forge_git_dir(
    monkeypatch, tmp_path, settings, claude_popen, profile
):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", profile)
    git_dir = str(tmp_path / "plane.git")
    broker = SimpleNamespace(
        job={"repo": {"full_name": "local/example", "git_dir": git_dir}},
        dir=tmp_path,
        socket_path=tmp_path / "token.sock",
        audit_repo=None,
        read_repos=(),
        solo_gh_repo="",
    )
    env = job_env(broker, {"PATH": "", FORGE_GIT_DIR: "/inherited.git"})
    assert env.get(FORGE_GIT_DIR) == (git_dir if profile == "solo" else None)

    seen = claude_popen()
    assert run_agent(
        tmp_path, "test", settings=settings, max_turns=1, model="sonnet", env=env
    ).ok
    assert FORGE_GIT_DIR not in seen["env"]
    assert seen["env"]["AUTOP_TOKEN_SOCKET"] == str(broker.socket_path)
    assert env.get(FORGE_GIT_DIR) == (git_dir if profile == "solo" else None)


def test_mismatched_enrollment_does_not_adopt_the_credential():
    plane = FakePlane(profile="solo")
    client = PlaneClient("http://localhost", ENROLL, transport=plane.transport())
    try:
        with pytest.raises(ProfileMismatch):
            client.register({"name": "test-runner"})
        assert client.token == ENROLL
    finally:
        client.close()


def test_profile_mismatch_on_refresh_stops_the_worker():
    plane = FakePlane()
    client = PlaneClient("http://localhost", CREDENTIAL, transport=plane.transport())
    try:
        worker = Worker(client, {"name": "test-runner"})
        worker.register()
        plane.profile = "solo"
        with pytest.raises(ProfileMismatch):
            worker.register()
        assert worker.stop.is_set()
        assert worker.exit_code == EXIT_INCOMPATIBLE
    finally:
        client.close()
