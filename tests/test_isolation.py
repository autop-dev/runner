from __future__ import annotations

import errno
import logging
import pathlib
import signal
from types import SimpleNamespace

import pytest

from autop_runner import cli, isolation, proclimits

IDS = {
    "AUTOP_RUNNER_UID": "501",
    "AUTOP_RUNNER_GID": "20",
    "AUTOP_AGENT_UID": "1001",
}


def test_root_with_ids_drops_to_the_runner_account_keeping_two_capabilities(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="autop.runner")
    calls = []
    monkeypatch.setattr(isolation, "_current", isolation.SHARED)
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation.os, "getuid", lambda: 0)
    monkeypatch.setattr(
        isolation.os, "setgroups", lambda groups: calls.append(("groups", groups))
    )
    monkeypatch.setattr(
        isolation.os,
        "setresgid",
        lambda *ids: calls.append(("gid", ids)),
        raising=False,
    )
    monkeypatch.setattr(
        isolation.os,
        "setresuid",
        lambda *ids: calls.append(("uid", ids)),
        raising=False,
    )
    monkeypatch.setattr(
        isolation,
        "_prctl",
        lambda option, value: calls.append(("prctl", option, value)),
    )
    monkeypatch.setattr(isolation, "_capset", lambda: calls.append(("capset",)))
    monkeypatch.setattr(
        isolation.os, "umask", lambda mode: calls.append(("umask", mode))
    )

    result = isolation.start("container", IDS)

    assert result == isolation.Isolation("separate", 1001, 20)
    assert calls == [
        ("groups", [20, 0]),
        ("gid", (20, 20, 20)),
        ("prctl", isolation.PR_SET_KEEPCAPS, 1),
        ("uid", (501, 501, 501)),
        ("prctl", isolation.PR_SET_KEEPCAPS, 0),
        ("capset",),
        ("prctl", isolation.PR_SET_DUMPABLE, 0),
        ("umask", 0o002),
    ]
    assert "agent isolation: separate account" in caplog.text


@pytest.mark.parametrize(
    "uid, env",
    [
        (501, {**IDS, "AUTOP_ALLOW_SHARED_ACCOUNT": "1"}),
        (0, {"AUTOP_ALLOW_SHARED_ACCOUNT": "1"}),
    ],
)
def test_without_root_or_ids_the_runner_is_unchanged_and_logs_shared(
    monkeypatch, caplog, uid, env
):
    caplog.set_level(logging.INFO, logger="autop.runner")
    monkeypatch.setattr(isolation, "_current", isolation.SHARED)
    monkeypatch.setattr(isolation.os, "getuid", lambda: uid)
    changed = []
    monkeypatch.setattr(isolation.os, "setgroups", lambda *_: changed.append(True))
    monkeypatch.setattr(isolation.os, "umask", lambda mode: changed.append(mode))

    assert isolation.start("container", env) == isolation.SHARED
    assert changed == []
    assert "agent isolation: shared account" in caplog.text


def test_container_shared_account_refuses_without_opt_in(monkeypatch):
    monkeypatch.setattr(isolation.os, "getuid", lambda: 1000)
    with pytest.raises(
        isolation.SharedAccountError, match="autop runner setup"
    ) as error:
        isolation.start("container", {})
    assert "AUTOP_ALLOW_SHARED_ACCOUNT" in str(error.value)


@pytest.mark.parametrize("allowed", [False, True])
def test_equal_account_uids_never_claim_separate_isolation(
    monkeypatch, caplog, allowed
):
    monkeypatch.setattr(isolation.os, "getuid", lambda: 0)
    env = {**IDS, "AUTOP_AGENT_UID": IDS["AUTOP_RUNNER_UID"]}
    if allowed:
        env["AUTOP_ALLOW_SHARED_ACCOUNT"] = "1"
        assert isolation.start("container", env) == isolation.SHARED
        assert "shared account explicitly allowed" in caplog.text
    else:
        with pytest.raises(isolation.SharedAccountError):
            isolation.start("container", env)
    assert "separate account" not in caplog.text


def test_opt_in_starts_with_warning(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="autop.runner")
    monkeypatch.setattr(isolation.os, "getuid", lambda: 1000)
    assert (
        isolation.start("container", {"AUTOP_ALLOW_SHARED_ACCOUNT": "1"})
        == isolation.SHARED
    )
    assert "shared account explicitly allowed" in caplog.text


def test_checked_in_compose_separates_accounts():
    compose = (pathlib.Path(__file__).parents[1] / "deploy" / "compose.yml").read_text()
    assert 'user: "0:0"' in compose
    assert "cap_drop: [ALL]" in compose
    assert "cap_add: [SETUID, SETGID]" in compose
    assert 'security_opt: ["no-new-privileges:true"]' in compose
    assert "AUTOP_RUNNER_UID:" in compose
    assert "AUTOP_RUNNER_GID:" in compose
    assert "AUTOP_AGENT_UID:" in compose


def test_isolated_termination_signals_from_the_agent_account(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(isolation.subprocess, "run", run)
    separate = isolation.Isolation("separate", agent_uid=1001, gid=20)

    separate.signal_process_group(4242, signal.SIGKILL)

    argv, kwargs = calls[0]
    assert argv[-3:] == ["group", "4242", str(signal.SIGKILL)]
    assert kwargs["env"] == {}
    assert {key: kwargs[key] for key in ("user", "group", "extra_groups", "umask")} == {
        "user": 1001,
        "group": 20,
        "extra_groups": [20, 0],
        "umask": 0o002,
    }


def test_isolated_termination_preserves_missing_process_errors(monkeypatch):
    monkeypatch.setattr(
        isolation.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=errno.ESRCH),
    )

    with pytest.raises(ProcessLookupError):
        isolation.Isolation("separate", 1001, 20).signal_process(4242, signal.SIGKILL)


def test_a_failed_drop_step_exits_before_the_plane(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    monkeypatch.setattr(
        isolation,
        "start",
        lambda *_, **__: (_ for _ in ()).throw(
            isolation.IsolationError("set runner user")
        ),
    )
    contacted = []
    monkeypatch.setattr(cli, "_client", lambda *_: contacted.append(True))

    result = cli.cmd_run(
        SimpleNamespace(credential_file=tmp_path / "missing", once=True),
        tmp_path / "missing-config",
    )

    assert result == 1
    assert not contacted
    assert "set runner user" in capsys.readouterr().out


def test_the_runner_marks_itself_non_dumpable(monkeypatch):
    calls = []
    monkeypatch.setattr(proclimits.resource, "getrlimit", lambda *_: (1, 2))
    monkeypatch.setattr(proclimits.resource, "setrlimit", lambda *_: None)
    monkeypatch.setattr(
        proclimits, "_prctl", lambda option, value: calls.append((option, value))
    )
    monkeypatch.setattr(proclimits.sys, "platform", "linux")

    proclimits.disable_core_dumps()

    assert calls == [(isolation.PR_SET_DUMPABLE, 0)]
