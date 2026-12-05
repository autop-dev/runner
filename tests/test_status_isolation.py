from __future__ import annotations

import json

import pytest

from autop_runner import cli, isolation


@pytest.fixture
def config_file(valid_config, tmp_path):
    path = tmp_path / "runner.json"
    path.write_text(json.dumps(valid_config))
    return path


def test_status_reports_separate_account_for_an_isolated_container(
    config_file, capsys, monkeypatch
):
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    isolation.record(config_file.parent, isolation.Isolation("separate", 1001, 20))

    assert cli.main(["runner", "status", "--config", str(config_file)]) == 0

    out = capsys.readouterr().out
    assert "agent isolation: separate account" in out
    assert "runner credential and process are separated from agent CLI accounts" in out
    assert json.loads((config_file.parent / "isolation.json").read_text()) == {
        "mode": "separate"
    }


@pytest.mark.parametrize("execution", ("direct-host", "container"))
def test_status_reports_shared_account_and_names_container_mode(
    config_file, capsys, monkeypatch, execution
):
    monkeypatch.setenv("AUTOP_EXECUTION", execution)
    env = {"AUTOP_ALLOW_SHARED_ACCOUNT": "1"} if execution == "container" else {}
    isolation.start(execution, env, state_dir=config_file.parent)

    assert cli.main(["runner", "status", "--config", str(config_file)]) == 0

    out = capsys.readouterr().out
    assert "agent isolation: shared account" in out
    assert "container mode with agent-account isolation is the isolated option" in out
    assert json.loads((config_file.parent / "isolation.json").read_text()) == {
        "mode": "shared"
    }


def test_status_without_achieved_state_does_not_trust_isolation_environment(
    config_file, capsys, monkeypatch
):
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    monkeypatch.setenv("AUTOP_RUNNER_UID", "501")
    monkeypatch.setenv("AUTOP_RUNNER_GID", "20")
    monkeypatch.setenv("AUTOP_AGENT_UID", "1001")

    assert cli.main(["runner", "status", "--config", str(config_file)]) == 0

    assert "agent isolation: shared account" in capsys.readouterr().out


def test_direct_host_status_does_not_trust_a_leftover_isolated_compose_file(
    valid_config, tmp_path, capsys, monkeypatch
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    config_file = state_dir / "runner.json"
    config_file.write_text(json.dumps(valid_config))
    runner_host = tmp_path / "runner-host"
    runner_host.mkdir()
    (runner_host / "compose.yml").write_text(
        "services:\n"
        "  runner:\n"
        "    environment:\n"
        "      AUTOP_RUNNER_UID: 501\n"
        "      AUTOP_RUNNER_GID: 20\n"
        "      AUTOP_AGENT_UID: 1001\n"
    )
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")

    assert cli.main(["runner", "status", "--config", str(config_file)]) == 0

    assert "agent isolation: shared account" in capsys.readouterr().out


def test_the_docs_state_each_modes_boundary():
    for path in ("README.md", "deploy/INSTALL.md"):
        text = " ".join(open(path).read().lower().split())  # noqa: SIM115
        assert "security boundary" in text
        assert "separate os accounts" in text
        assert "direct-host" in text and "shared account" in text
        assert (
            "docker desktop" in text
            and "do not enforce per-account permissions" in text
        )
        assert "credential" in text and "off bind mounts" in text


def test_report_sent_to_the_plane_is_unchanged(config_file, monkeypatch):
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    cfg = cli.RunnerConfig.load(config_file)
    before = cli.report(cfg, state_dir=config_file.parent)
    isolation.record(config_file.parent, isolation.Isolation("separate", 1001, 20))

    assert cli.report(cfg, state_dir=config_file.parent) == before
    assert "isolation" not in before
