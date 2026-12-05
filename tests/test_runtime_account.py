from __future__ import annotations

import dataclasses
import pathlib
import shutil
import signal
import stat
import sys
from types import SimpleNamespace

import pytest

from autop_runner import isolation
from autop_runner.credentials import env as credential_env
from autop_runner.credentials.broker import TokenBroker
from autop_runner.executor import agentprobe, phase_watchdog, transport
from autop_runner.executor.agentprobe import Prober
from autop_runner.executor.phase_watchdog import ShellPhaseWatchdog
from autop_runner.executor.runtime import run_agent
from autop_runner.isolation import Isolation

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


SEPARATE = Isolation("separate", agent_uid=1001, gid=20)
CHILD = {"user": 1001, "group": 20, "extra_groups": [20, 0], "umask": 0o002}
_HOST_IS_LINUX = sys.platform.startswith("linux")


def _directory_mode(linux_mode: int) -> int:
    """Darwin strips setgid in /tmp; isolated production runs on Linux."""
    return linux_mode if _HOST_IS_LINUX else linux_mode & ~stat.S_ISGID


def test_agent_and_probe_spawn_with_the_agent_account_and_group(
    claude_popen, settings, tmp_path
):
    isolated = dataclasses.replace(settings, isolation=SEPARATE)
    spawned = claude_popen()
    outcome = run_agent(
        tmp_path,
        "work",
        settings=isolated,
        max_turns=1,
        model="opus",
        env={"PATH": "/usr/bin"},
    )
    probe_calls = []
    prober = Prober(
        ["claude"],
        isolated,
        {"PATH": "/usr/bin"},
        run=lambda *args, **kwargs: (
            probe_calls.append(kwargs)
            or SimpleNamespace(returncode=0, stdout="ok", stderr="")
        ),
    )
    prober.probe("claude")

    assert outcome.ok
    assert {key: spawned[key] for key in CHILD} == CHILD
    assert {key: probe_calls[0][key] for key in CHILD} == CHILD


def test_the_agent_environment_never_holds_the_runner_credential(
    claude_popen, settings, tmp_path
):
    spawned = claude_popen()
    secret = "runner-secret"
    outcome = run_agent(
        tmp_path,
        "work",
        settings=dataclasses.replace(settings, isolation=SEPARATE),
        max_turns=1,
        model="opus",
        env=credential_env.scrubbed({"PATH": "/usr/bin", "AUTOP_RUNNER_TOKEN": secret}),
    )

    assert outcome.ok
    assert "AUTOP_RUNNER_TOKEN" not in spawned["env"]
    assert secret not in repr(spawned["env"])


def test_the_socket_admits_the_shared_group_when_isolated(monkeypatch):
    monkeypatch.setattr(credential_env.shutil, "which", lambda *_args, **_kw: None)
    broker = TokenBroker(SimpleNamespace(), {"job_id": "job-1"}, isolation=SEPARATE)
    try:
        env = credential_env.job_env(broker, {"PATH": "/usr/bin"})
        bin_dir = broker.dir / "bin"
        assert stat.S_IMODE(broker.dir.stat().st_mode) == _directory_mode(0o2750)
        assert stat.S_IMODE(broker.socket_path.stat().st_mode) == 0o660
        assert stat.S_IMODE(bin_dir.stat().st_mode) == 0o750
        assert stat.S_IMODE((bin_dir / "gh").stat().st_mode) == 0o750
        assert env["AUTOP_TOKEN_SOCKET"] == str(broker.socket_path)
    finally:
        broker._sock.close()
        shutil.rmtree(broker.dir, ignore_errors=True)


@dataclasses.dataclass(frozen=True)
class _Account:
    uid: int
    gid: int
    groups: frozenset[int]
    umask: int


@dataclasses.dataclass(frozen=True)
class _Entry:
    uid: int
    gid: int
    mode: int


class _PermissionCheckout:
    """Unix permission-enforcing fake for a clone or linked worktree."""

    def __init__(self, kind: str, owner: _Account):
        self.kind = kind
        self.root = self._create(owner, 0o777)

    @staticmethod
    def _create(account: _Account, requested_mode: int) -> _Entry:
        return _Entry(account.uid, account.gid, requested_mode & ~account.umask)

    def _require(self, entry: _Entry, account: _Account, permissions: int) -> None:
        if account.uid == entry.uid:
            shift = 6
        elif entry.gid in account.groups:
            shift = 3
        else:
            shift = 0
        if (entry.mode >> shift) & permissions != permissions:
            raise PermissionError(f"uid {account.uid} cannot mutate {self.kind}")

    def create_entries(self, account: _Account) -> tuple[_Entry, _Entry]:
        self._require(self.root, account, 0o3)  # write and search the checkout
        directory = self._create(account, 0o777)
        self._require(directory, account, 0o3)
        return directory, self._create(account, 0o666)

    def modify_and_remove(
        self, directory: _Entry, path: _Entry, account: _Account
    ) -> None:
        self._require(path, account, 0o2)  # modify the file
        self._require(directory, account, 0o3)  # remove the file
        self._require(self.root, account, 0o3)  # remove the directory


def _production_accounts(monkeypatch) -> tuple[Isolation, _Account, _Account]:
    calls = {}
    monkeypatch.setattr(isolation, "_current", isolation.SHARED)
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation.os, "getuid", lambda: 0)
    monkeypatch.setattr(
        isolation.os, "setgroups", lambda groups: calls.update(groups=groups)
    )
    monkeypatch.setattr(
        isolation.os, "setresgid", lambda gid, *_: calls.update(gid=gid), raising=False
    )
    monkeypatch.setattr(
        isolation.os, "setresuid", lambda uid, *_: calls.update(uid=uid), raising=False
    )
    monkeypatch.setattr(isolation, "_prctl", lambda *_: None)
    monkeypatch.setattr(isolation, "_capset", lambda: None)
    monkeypatch.setattr(isolation.os, "umask", lambda umask: calls.update(umask=umask))
    boundary = isolation.start(
        "container",
        {
            "AUTOP_RUNNER_UID": "501",
            "AUTOP_RUNNER_GID": "20",
            "AUTOP_AGENT_UID": "1001",
        },
    )
    child = boundary.child_kwargs()
    runner = _Account(
        calls["uid"], calls["gid"], frozenset(calls["groups"]), calls["umask"]
    )
    agent = _Account(
        child["user"],
        child["group"],
        frozenset(child["extra_groups"]),
        child["umask"],
    )
    return boundary, runner, agent


class _PermissionBroker(_PermissionCheckout):
    """Apply production directory modes to renames without switching host UIDs."""

    def __init__(self, owner: _Account):
        super().__init__("broker", owner)
        self.owner = owner

    def rename(
        self, source: pathlib.Path, destination: pathlib.Path, account: _Account
    ) -> None:
        # Rename needs write/search on both parents, regardless of child modes.
        for parent in (source.parent, destination.parent):
            entry = _Entry(
                self.owner.uid, self.owner.gid, stat.S_IMODE(parent.stat().st_mode)
            )
            self._require(entry, account, 0o3)
        source.rename(destination)


@pytest.mark.parametrize("shim_directory", ("bin", "git-core"))
def test_an_agent_cannot_replace_broker_shim_directories(
    monkeypatch, tmp_path, shim_directory
):
    boundary, runner, agent = _production_accounts(monkeypatch)
    real_core = tmp_path / "real-git-core"
    real_core.mkdir()
    monkeypatch.setattr(
        credential_env.shutil,
        "which",
        lambda command, **_kw: f"/usr/bin/{command}",
    )
    monkeypatch.setattr(credential_env, "_exec_path", lambda _: str(real_core))
    permissions = _PermissionBroker(runner)
    with TokenBroker(
        SimpleNamespace(),
        {"job_id": "job-1"},
        isolation=boundary,
        push_scratch=True,
    ) as broker:
        credential_env.job_env(broker, {"PATH": "/usr/bin"})
        protected = broker.dir / shim_directory
        scratch = pathlib.Path(broker.scratch)
        assert stat.S_IMODE(protected.stat().st_mode) == 0o750
        assert stat.S_IMODE(scratch.stat().st_mode) == _directory_mode(0o2770)
        original = (protected / "git").read_text()
        replacement = scratch / "replacement"
        replacement.mkdir()
        (replacement / "git").write_text("agent-controlled code")

        # The agent can stage scratch content, but cannot move a shim aside or
        # install its own directory at the runner's trusted command path.
        staged = scratch / "staged"
        permissions.rename(replacement, staged, agent)
        with pytest.raises(PermissionError):
            permissions.rename(protected, scratch / "old-shims", agent)
        with pytest.raises(PermissionError):
            permissions.rename(staged, protected, agent)
        assert (protected / "git").read_text() == original

        # The owner still has write access to maintain and clean up its shims.
        moved = broker.dir / "moved-shims"
        permissions.rename(protected, moved, runner)
        permissions.rename(moved, protected, runner)


@pytest.mark.parametrize("checkout_kind", ("clone", "worktree"))
def test_checkout_entries_are_mutable_in_both_account_directions(
    monkeypatch, checkout_kind
):
    boundary, runner, agent = _production_accounts(monkeypatch)
    assert runner.uid != agent.uid
    assert runner.gid == agent.gid
    assert credential_env.gitenv.shared_repository_config(boundary.separate) == [
        ("core.sharedRepository", "group")
    ]
    outsider = _Account(2002, 2002, frozenset({2002}), 0o022)
    checkout = _PermissionCheckout(checkout_kind, runner)
    for creator, other in ((runner, agent), (agent, runner)):
        directory, path = checkout.create_entries(creator)
        with pytest.raises(PermissionError):
            checkout.modify_and_remove(directory, path, outsider)
        checkout.modify_and_remove(directory, path, other)


def test_an_isolated_stall_timeout_uses_the_agent_account(monkeypatch):
    signals = []
    monkeypatch.setattr(
        Isolation,
        "signal_process_group",
        lambda self, pid, sig: signals.append((self, pid, sig)),
    )
    watchdog = ShellPhaseWatchdog(
        SimpleNamespace(pid=4242), idle_timeout_seconds=300, isolation=SEPARATE
    )

    watchdog._stop_runtime()

    assert signals == [(SEPARATE, 4242, signal.SIGKILL)]


@pytest.mark.parametrize("kind", ("phase", "gate"))
def test_merged_watchdogs_clean_descendants_under_the_agent_account(monkeypatch, kind):
    calls = []
    module = phase_watchdog if kind == "phase" else transport
    monkeypatch.setattr(
        module,
        "kill_process_descendants",
        lambda pid, *, isolation: calls.append(("descendants", pid, isolation)) or True,
    )
    monkeypatch.setattr(
        Isolation,
        "signal_process_group",
        lambda self, pid, sig: calls.append(("group", pid, self)),
    )
    proc = SimpleNamespace(pid=4242)
    if kind == "phase":
        watchdog = ShellPhaseWatchdog(
            proc, idle_timeout_seconds=300, isolation=SEPARATE
        )
        watchdog._stop_runtime()
    else:
        watchdog = transport.PytestGateWatchdog(
            proc,
            started_at=0,
            timeout_seconds=600,
            gate_timeout_seconds=300,
            isolation=SEPARATE,
            on_timeout=lambda tool_id: calls.append(("snapshot", tool_id)),
        )
        watchdog._timers["gate"] = SimpleNamespace()
        watchdog._fire("gate", 0)
        assert calls.pop(0) == ("snapshot", "gate")
        watchdog.cancel()
    assert calls == [("descendants", 4242, SEPARATE), ("group", 4242, SEPARATE)]


def test_an_isolated_login_probe_timeout_uses_the_agent_account(monkeypatch, settings):
    killed = []
    spawned = {}

    class ProbeProcess:
        pid = 4343
        returncode = -signal.SIGKILL

        def communicate(self, timeout=None):
            if timeout is not None:
                raise agentprobe.subprocess.TimeoutExpired(["codex"], timeout)
            return "", ""

    monkeypatch.setattr(
        agentprobe.subprocess,
        "Popen",
        lambda argv, **kwargs: spawned.update(kwargs) or ProbeProcess(),
    )
    monkeypatch.setattr(
        Isolation,
        "kill_process",
        lambda self, proc: killed.append((self, proc.pid)),
    )
    prober = Prober(
        ["codex"], dataclasses.replace(settings, isolation=SEPARATE), {"PATH": ""}
    )

    result = prober.probe("codex")

    assert result.state == "failed"
    assert killed == [(SEPARATE, 4343)]
    assert {key: spawned[key] for key in CHILD} == CHILD
