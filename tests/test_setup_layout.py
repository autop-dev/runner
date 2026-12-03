import dataclasses
import json
import pathlib
import stat

import pytest

from autop_runner.config import RunnerConfig
from autop_runner.setup import layout as L


def test_layout_keeps_container_and_host_state_apart(tmp_path):
    container = L.layout("container", root=tmp_path / ".autop", home=tmp_path / "a")
    host = L.layout("direct-host", root=tmp_path / ".autop", home=tmp_path / "a")
    assert container.state == tmp_path / "a" / "runner"
    assert container.config == container.state / "runner.json"
    assert container.credential == container.host_state / "runner-credential.json"
    assert container.runner_env == container.host_state / "runner.env"
    assert container.compose == container.host_state / "compose.yml"
    assert container.agent_home == container.state / "agent-home"
    assert container.codex_home == container.state / "codex-home"
    assert host.state == tmp_path / ".autop"
    assert host.config == tmp_path / ".autop" / "runner.json"
    assert host.credential == tmp_path / ".autop" / "runner-credential.json"
    assert host.runner_env is None
    assert host.compose is None
    # No identity path in either layout: the plane names it per job (FR-014).
    fields = {f.name for f in dataclasses.fields(L.Spot)}
    assert not {name for name in fields if "git" in name or "identity" in name}
    assert L.LEGACY_GITCONFIG_NAME == "gitconfig"


def test_the_default_home_is_autop_and_the_legacy_state_is_remembered():
    assert pathlib.Path("~/autop").expanduser() == L.HOME
    assert L.layout("container").state == L.HOME / "runner"
    assert L.layout("direct-host").state == L.ROOT  # unchanged
    assert L.LEGACY_STATE == L.ROOT / "container"


def test_compose_binds_only_the_state_the_agent_homes_and_the_clones(tmp_path):
    spot = L.layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
    repos = tmp_path / "autop" / "repos"
    text = L.compose_yaml(
        spot,
        image_ref="ghcr.io/autop-dev/runner@sha256:" + "a" * 64,
        repos_dir=repos,
        uid=501,
        gid=20,
        agent_env=tmp_path / "agent.env",
    )
    volumes = text.split("    volumes:\n")[1].split("    network_mode")[0]
    sources = [
        line.strip()[2:].split(":")[0]
        for line in volumes.splitlines()
        if line.strip().startswith("- ")
    ]
    assert sorted(sources) == sorted(
        [str(spot.state), str(spot.agent_home), str(spot.codex_home), str(repos)]
    )
    assert all(
        not spot.host_state.is_relative_to(pathlib.Path(source)) for source in sources
    )
    assert "source:" not in volumes
    assert ".gitconfig" not in text  # nothing of the host's git configuration


def test_runner_json_round_trips_through_the_real_config_loader(tmp_path):
    workspace = tmp_path / "repos" / "atc-alpha"
    workspace.mkdir(parents=True)
    text = L.runner_json(
        name="macmini-1",
        max_concurrent_jobs=2,
        repos={"autop-dev/atc-alpha": workspace},
        runtimes=["claude"],
        repos_dir=tmp_path / "repos",
    )
    assert json.loads(text)["schema_version"] == 1
    path = tmp_path / "runner.json"
    path.write_text(text)
    cfg = RunnerConfig.load(path)
    assert cfg.name == "macmini-1"
    assert cfg.repos[0].full_name == "autop-dev/atc-alpha"
    assert cfg.repos[0].workspace == workspace
    assert cfg.runtimes == ("claude",)
    assert cfg.repos_dir == tmp_path / "repos"


def test_write_private_is_0600_in_a_0700_directory(tmp_path):
    target = tmp_path / "state" / "runner.json"
    L.write_private(target, "{}\n")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    L.write_private(target, '{"again": true}\n')  # idempotent
    assert target.read_text() == '{"again": true}\n'


def test_compose_yaml_pins_the_digest_and_starts_for_the_account_drop(tmp_path):
    spot = L.layout("container", root=tmp_path / ".autop")
    text = L.compose_yaml(
        spot,
        image_ref="ghcr.io/autop-dev/runner@sha256:" + "a" * 64,
        repos_dir=tmp_path / "repos",
        uid=501,
        gid=20,
        agent_env=tmp_path / "agent.env",
    )
    assert "sha256:" + "a" * 64 in text
    assert ":latest" not in text
    assert 'user: "0:0"' in text
    assert "group_add:" not in text
    assert "cap_drop: [ALL]" in text
    assert "cap_add: [SETUID, SETGID]" in text
    assert 'AUTOP_RUNNER_UID: "501"' in text
    assert 'AUTOP_RUNNER_GID: "20"' in text
    assert 'AUTOP_AGENT_UID: "1001"' in text
    assert f"path: {spot.runner_env}" in text
    assert f"{tmp_path / 'repos'}:{tmp_path / 'repos'}" in text
    assert "AUTOP_EXECUTION: container" in text
    assert "stop_grace_period: 65m" in text
    assert str(spot.agent_home) in text  # bind mount, not a named volume
    assert "volumes:\n  agent-home" not in text


def test_compose_yaml_accepts_a_bare_local_image_id(tmp_path):
    """`--build` has no registry digest to pin, but an image id names exact
    bytes on this machine, so it pins at least as tightly."""
    spot = L.layout("container", root=tmp_path / ".autop")
    image_id = "sha256:" + "d" * 64
    text = L.compose_yaml(
        spot,
        image_ref=image_id,
        repos_dir=tmp_path / "repos",
        uid=501,
        gid=20,
        agent_env=tmp_path / "agent.env",
    )
    assert image_id in text
    assert ":latest" not in text


def test_compose_yaml_refuses_a_floating_tag(tmp_path):
    spot = L.layout("container", root=tmp_path / ".autop")
    with pytest.raises(ValueError, match="digest"):
        L.compose_yaml(
            spot,
            image_ref="ghcr.io/autop-dev/runner:0.1.0",
            repos_dir=tmp_path / "repos",
            uid=501,
            gid=20,
            agent_env=tmp_path / "agent.env",
        )


@pytest.mark.parametrize(
    "image_ref",
    [
        "autop/runner:local",
        "sha256:" + "d" * 63,  # not an image id: one hex digit short
        "sha256:" + "z" * 64,  # not hex
        "",
    ],
)
def test_compose_yaml_refuses_anything_that_is_not_a_digest_or_an_image_id(
    tmp_path, image_ref
):
    spot = L.layout("container", root=tmp_path / ".autop")
    with pytest.raises(ValueError, match="digest"):
        L.compose_yaml(
            spot,
            image_ref=image_ref,
            repos_dir=tmp_path / "repos",
            uid=501,
            gid=20,
            agent_env=tmp_path / "agent.env",
        )


def test_compose_refuses_a_repo_mount_exposing_host_execution_records(tmp_path):
    spot = L.layout("container", home=tmp_path / "autop")
    with pytest.raises(ValueError, match="host helper directory"):
        L.compose_yaml(
            spot,
            image_ref="sha256:" + "a" * 64,
            repos_dir=tmp_path,
            uid=501,
            gid=20,
            agent_env=tmp_path / "agent.env",
        )
