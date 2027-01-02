import stat
import subprocess

from autop_runner import cli, credstore, isolation
from autop_runner.setup import container, helper, isolation_migrate, wizard
from autop_runner.setup.layout import compose_yaml, layout, runner_json, write_private

IMAGE = "ghcr.io/autop-dev/runner@sha256:" + "a" * 64
TOKEN = "autop_runner_" + "s" * 40


def _spot(tmp_path):
    return layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")


def _save(path):
    credstore.save(
        path,
        credstore.Credential("https://api.autop.test", "runner-1", TOKEN),
    )


def _migration_run(calls):
    def run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return run


def test_compose_starts_as_root_with_only_setuid_and_setgid(tmp_path):
    spot = _spot(tmp_path)
    text = compose_yaml(
        spot,
        image_ref=IMAGE,
        repos_dir=tmp_path / "autop" / "repos",
        uid=501,
        gid=20,
        agent_env=tmp_path / "agent.env",
    )
    assert 'user: "0:0"' in text
    assert "cap_drop: [ALL]" in text
    assert "cap_add: [SETUID, SETGID]" in text
    assert 'security_opt: ["no-new-privileges:true"]' in text
    assert 'AUTOP_RUNNER_UID: "501"' in text
    assert 'AUTOP_RUNNER_GID: "20"' in text
    assert 'AUTOP_AGENT_UID: "1001"' in text
    assert f"path: {spot.runner_env}" in text
    assert text.index(str(tmp_path / "agent.env")) < text.index(str(spot.runner_env))
    volumes = text.split("    volumes:\n", 1)[1]
    assert str(spot.host_state) not in volumes


def test_compose_chooses_a_distinct_agent_uid_when_the_runner_is_1001(tmp_path):
    spot = _spot(tmp_path)
    text = compose_yaml(
        spot,
        image_ref=IMAGE,
        repos_dir=tmp_path / "autop" / "repos",
        uid=1001,
        gid=20,
        agent_env=tmp_path / "agent.env",
    )
    assert 'AUTOP_RUNNER_UID: "1001"' in text
    assert 'AUTOP_AGENT_UID: "1002"' in text


def test_enrollment_writes_the_credential_only_outside_the_mounts(
    tmp_path, monkeypatch
):
    spot = _spot(tmp_path)
    write_private(
        spot.config,
        runner_json(name="runner-1", max_concurrent_jobs=1, repos={}, runtimes=[]),
    )

    class Client:
        url = "https://api.autop.test"
        token = TOKEN

        def register(self, _report):
            return {"enrolled": True, "runner_id": "runner-1"}

        def close(self):
            pass

    monkeypatch.setattr(wizard, "_client", lambda _url, _token, **_: Client())
    answers = wizard.Answers(url=Client.url, mode="container")
    wizard._enroll_here(answers, spot, "autop_enroll_once")
    isolation_migrate.write_runner_env(spot)

    assert spot.credential.parent == spot.host_state
    assert spot.runner_env is not None and spot.runner_env.parent == spot.host_state
    assert not (spot.state / "runner-credential.json").exists()
    assert stat.S_IMODE(spot.credential.stat().st_mode) == 0o600
    assert stat.S_IMODE(spot.runner_env.stat().st_mode) == 0o600
    assert TOKEN in spot.runner_env.read_text()


def test_upgrade_moves_the_credential_and_fixes_ownership_keeping_logins(tmp_path):
    spot = _spot(tmp_path)
    assert spot.agent_home is not None and spot.codex_home is not None
    spot.agent_home.mkdir(parents=True)
    spot.codex_home.mkdir(parents=True)
    (spot.agent_home / "login.json").write_text("claude-login")
    (spot.codex_home / "auth.json").write_text("codex-login")
    legacy = spot.state / "runner-credential.json"
    _save(legacy)
    repos = tmp_path / "autop" / "repos"
    repos.mkdir(parents=True)
    assert spot.compose is not None
    spot.compose.parent.mkdir(parents=True, exist_ok=True)
    spot.compose.write_text(
        compose_yaml(
            spot,
            image_ref=IMAGE,
            repos_dir=repos,
            uid=1001,
            gid=20,
            agent_env=tmp_path / "agent.env",
        )
    )
    calls = []

    isolation_migrate.migrate(
        spot,
        image_ref=IMAGE,
        repos_dir=repos,
        uid=1001,
        gid=20,
        run=_migration_run(calls),
    )

    assert not legacy.exists() and spot.credential.exists()
    assert (spot.agent_home / "login.json").read_text() == "claude-login"
    assert (spot.codex_home / "auth.json").read_text() == "codex-login"
    [(argv, _kwargs)] = calls
    assert argv[:2] == ["docker", "run"]
    assert argv.count("--cap-drop") == 1 and "ALL" in argv
    assert {argv[i + 1] for i, value in enumerate(argv) if value == "--cap-add"} == {
        "CHOWN",
        "FOWNER",
        "DAC_OVERRIDE",
    }
    assert TOKEN not in " ".join(argv)
    assert argv[-2:] == ["1002", "20"]
    script = argv[argv.index("-c") + 1]
    assert "find /migration/repos -ignore_readdir_race" in script
    assert 'git -c "safe.directory=$repo" -C "$repo" config' in script
    provider = container.agent_argv(spot, "codex", "login", tty=True)
    assert provider[provider.index("--user") + 1] == ":".join(argv[-2:])
    assert (spot.host_state / isolation_migrate.MARKER).exists()


def test_a_failed_upgrade_restores_compose_and_credential(tmp_path):
    spot = _spot(tmp_path)
    _save(spot.credential)
    assert spot.runner_env is not None
    isolation_migrate.write_runner_env(spot)
    write_private(spot.host_state / isolation_migrate.MARKER, "1\n")
    previous = spot.host_state / helper.BACKUP
    previous.write_text('user: "501:20"\ncap_drop: [ALL]\n')

    isolation_migrate.undo(spot, previous)

    legacy = spot.state / "runner-credential.json"
    assert legacy.exists() and not spot.credential.exists()
    assert not spot.runner_env.exists()
    assert not (spot.host_state / isolation_migrate.MARKER).exists()
    assert 'user: "501:20"' in previous.read_text()


def test_host_commands_read_the_moved_credential(tmp_path, monkeypatch, capsys):
    spot = _spot(tmp_path)
    _save(spot.credential)
    write_private(
        spot.config,
        runner_json(name="runner-1", max_concurrent_jobs=1, repos={}, runtimes=[]),
    )
    seen = []

    def client(url, token, **_options):
        seen.append((url, token))
        return object()

    host_helper = helper.Helper(spot, home=spot.state.parent, client=client)
    assert host_helper._plane() is not None
    assert seen == [("https://api.autop.test", TOKEN)]

    monkeypatch.setattr(cli, "layout", lambda _mode: spot)
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", tmp_path / "default-runner.json")
    assert cli.cmd_status(cli.DEFAULT_CONFIG) == 0
    assert f"credential {spot.credential}: present" in capsys.readouterr().out


def test_status_reports_shared_account_and_restored_credential_after_rollback(
    tmp_path, monkeypatch, capsys
):
    spot = _spot(tmp_path)
    _save(spot.credential)
    write_private(
        spot.config,
        runner_json(name="runner-1", max_concurrent_jobs=1, repos={}, runtimes=[]),
    )
    isolation_migrate.write_runner_env(spot)
    previous = spot.host_state / helper.BACKUP
    previous.write_text('user: "501:20"\ncap_drop: [ALL]\n')
    isolation.record(spot.state, isolation.Isolation("separate", 1001, 20))

    isolation_migrate.undo(spot, previous)

    legacy = spot.state / "runner-credential.json"
    assert legacy.exists() and not spot.credential.exists()
    monkeypatch.setattr(cli, "layout", lambda _mode: spot)
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", tmp_path / "default-runner.json")
    assert cli.main(["runner", "status"]) == 0
    output = capsys.readouterr().out
    assert f"credential {legacy}: present" in output
    assert f"config {spot.config}: ok" in output
    assert "agent isolation: shared account" in output
    assert "agent isolation: separate account" not in output
    assert (
        "container mode with agent-account isolation is the isolated option" in output
    )
    assert TOKEN not in output


def test_rollback_to_isolated_compose_preserves_recorded_isolation(tmp_path):
    spot = _spot(tmp_path)
    _save(spot.credential)
    spot.state.mkdir(parents=True, exist_ok=True)
    isolation.record(spot.state, isolation.Isolation("separate", 1001, 20))
    previous = spot.host_state / helper.BACKUP
    previous.write_text('AUTOP_AGENT_UID: "1001"\n')

    isolation_migrate.undo(spot, previous)

    assert cli._isolation_mode(spot.state) == "separate"
    assert spot.credential.exists()
    assert not (spot.state / "runner-credential.json").exists()


def test_the_migration_is_idempotent(tmp_path):
    spot = _spot(tmp_path)
    legacy = spot.state / "runner-credential.json"
    _save(legacy)
    repos = tmp_path / "autop" / "repos"
    calls = []
    for _ in range(2):
        isolation_migrate.migrate(
            spot,
            image_ref=IMAGE,
            repos_dir=repos,
            uid=501,
            gid=20,
            run=_migration_run(calls),
        )
    assert len(calls) == 1
    assert not legacy.exists() and spot.credential.exists()


def test_the_clones_mode_walk_tolerates_an_entry_that_vanishes(tmp_path, monkeypatch):
    repos = tmp_path / "repos"
    repos.mkdir()
    vanished = repos / "vanished.txt"
    kept = repos / "kept.txt"
    vanished.write_text("gone")
    kept.write_text("kept")
    real_chmod = isolation_migrate.os.chmod

    def chmod(path, mode, **kwargs):
        if path == vanished:
            vanished.unlink()
            raise FileNotFoundError(path)
        return real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(isolation_migrate.os, "chmod", chmod)
    isolation_migrate._make_group_writable(repos)

    assert not vanished.exists()
    assert stat.S_IMODE(kept.stat().st_mode) & 0o060 == 0o060
