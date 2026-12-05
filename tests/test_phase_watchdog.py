"""Shell-phase stall watchdog: the core's tests, ported.

Source: example-org/autopilot-core@829afa7 tests/test_run_outcome.py and
tests/test_agent_providers.py (a7a5bd3 #502, 8197c16 #517). Fake timers fire
by hand; no test sleeps or spawns a real process. Adaptations: secrets are
token-shaped (the runner redacts credential shapes, not configured env
values), the wrapper is `autop-tool-output`, and the Codex descendant kill is
limited to the agent's own process group.
"""

from __future__ import annotations

import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from autop_runner.executor import phase_watchdog, runtime, runtime_prep, telemetry
from autop_runner.executor.external import external_event
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.phase_watchdog import ShellPhaseWatchdog
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.telemetry import ListSink
from autop_runner.tools import tool_output

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


SECRET = "ghp_" + "s" * 36


class RecordedTimer:
    """A timer that never fires by itself; tests call `callback` by hand."""

    def __init__(self, interval, callback):
        self.interval = interval
        self.callback = callback
        self.function = callback
        self.cancelled = False
        RecordedTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


@pytest.fixture
def timers(monkeypatch):
    RecordedTimer.made = []
    monkeypatch.setattr(phase_watchdog.threading, "Timer", RecordedTimer)
    return RecordedTimer.made


@pytest.fixture
def killed(monkeypatch):
    groups = []
    monkeypatch.setattr(
        phase_watchdog.os, "killpg", lambda pgid, sig: groups.append((pgid, sig))
    )
    return groups


def _watchdog(**kw) -> ShellPhaseWatchdog:
    return ShellPhaseWatchdog(SimpleNamespace(pid=4242), idle_timeout_seconds=300, **kw)


# ── the watchdog itself ──────────────────────────────────────────────────────


def test_kills_the_process_group_and_keeps_bounded_redacted_evidence(timers, killed):
    watchdog = _watchdog()
    watchdog.start("shell-1", f"pnpm test --token={SECRET}")
    for number in range(25):
        watchdog.output("shell-1", f"output {number} {SECRET}")
    timers[-1].callback()

    assert watchdog.timed_out.is_set()
    assert killed == [(4242, signal.SIGKILL)]
    assert watchdog.stall_seconds == 300
    assert watchdog.stalled_command == "pnpm test --token=[REDACTED]"
    assert watchdog.stalled_output.splitlines() == [
        f"output {number} [REDACTED]" for number in range(5, 25)
    ]


def test_a_matching_result_cancels_the_pending_timer(timers, killed):
    watchdog = _watchdog()
    watchdog.start("shell-1", "pnpm test")
    watchdog.output("shell-1", "completed normally")
    watchdog.finish(("shell-1",))
    timers[-1].callback()

    assert timers[-1].cancelled is True
    assert not watchdog.timed_out.is_set()
    assert killed == []


def test_output_from_a_previous_command_is_not_reused(timers, killed):
    watchdog = _watchdog()
    watchdog.start("shell-1", "ruff check .")
    watchdog.output("shell-1", "All checks passed!")
    watchdog.finish(("shell-1",))
    watchdog.start("shell-2", "pytest -q")
    timers[-1].callback()

    assert watchdog.stalled_command == "pytest -q"
    assert watchdog.stalled_output == ""


def test_matching_output_rearms_only_the_current_deadline(timers, killed):
    watchdog = _watchdog()
    watchdog.start("shell-1", "pnpm test")
    watchdog.output("shell-1", "downloaded package metadata")
    timers[0].callback()  # stale: replaced by the output's deadline

    assert timers[0].cancelled is True
    assert not watchdog.timed_out.is_set()
    assert killed == []

    timers[1].callback()
    assert watchdog.timed_out.is_set()
    assert killed == [(4242, signal.SIGKILL)]


def test_blank_output_does_not_rearm(timers, killed):
    watchdog = _watchdog()
    watchdog.start("shell-1", "pnpm test")
    watchdog.output("shell-1", "  \n")
    assert len(timers) == 1
    timers[0].callback()
    assert watchdog.timed_out.is_set()


def test_output_from_another_shell_cannot_mask_a_silent_one(timers, killed):
    watchdog = _watchdog()
    watchdog.start("pnpm-1", "pnpm test")
    watchdog.start("other-tool", "ruff check .")
    watchdog.output("other-tool", "All checks passed")

    assert len(timers) == 3
    assert not timers[0].cancelled
    assert timers[1].cancelled is True

    timers[0].callback()
    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_command == "pnpm test"
    assert killed == [(4242, signal.SIGKILL)]


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(phase_watchdog, "_activity_clock", fake)
    return fake


def test_codex_working_beside_a_yielded_silent_command_is_not_a_stall(
    timers, killed, clock
):
    """R030 (example-mail/mail-web#1381, #1362): Codex left a silent
    test-database server running and kept running gates beside it."""
    watchdog = _watchdog(await_command_completion=True, concurrent_commands=True)
    watchdog.runtime_activity()
    watchdog.start("server-1", "node /tmp/schema-gen/server.cjs")
    clock.now += 200
    watchdog.runtime_activity()  # the agent started its next gate
    clock.now += 100
    timers[-1].callback()

    assert not watchdog.timed_out.is_set()
    assert killed == []
    assert timers[-1].interval == 300 and not timers[-1].cancelled


def test_codex_goes_quiet_with_the_silent_command_then_it_stalls(
    monkeypatch, timers, killed, clock
):
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: False)
    watchdog = _watchdog(await_command_completion=True, concurrent_commands=True)
    watchdog.runtime_activity()
    watchdog.start("pnpm-1", "pnpm test")
    clock.now += 300
    timers[-1].callback()

    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_command == "pnpm test"
    assert killed == [(4242, signal.SIGKILL)]


def test_claude_keeps_the_core_rule_despite_runtime_activity(timers, killed, clock):
    watchdog = _watchdog()
    watchdog.start("pnpm-1", "pnpm test")
    watchdog.runtime_activity()
    timers[-1].callback()

    assert watchdog.timed_out.is_set()
    assert killed == [(4242, signal.SIGKILL)]


def test_codex_items_are_runtime_activity_but_command_updates_are_not():
    calls = []
    phase = SimpleNamespace(
        start=lambda i, c: calls.append(("start", i)),
        output=lambda i, o: calls.append(("output", i)),
        finish=lambda ids: calls.append(("finish", tuple(ids))),
        runtime_activity=lambda: calls.append(("activity",)),
    )
    state = {"last_gate": "", "errors": [], "result": "", "turns": 0}
    events = [
        {
            "type": "item.started",
            "item": {"type": "command_execution", "id": "c1", "command": "node s.cjs"},
        },
        {
            "type": "item.updated",
            "item": {
                "type": "command_execution",
                "id": "c1",
                "command": "node s.cjs",
                "aggregated_output": "listening",
            },
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "id": "m1", "text": "Gate running."},
        },
    ]
    for event in events:
        external_event("codex", event, state, None, None, phase)

    assert calls == [("activity",), ("start", "c1"), ("output", "c1"), ("activity",)]


def test_cancel_after_a_missing_codex_completion_forces_the_group_kill(
    monkeypatch, timers, killed
):
    """An exited Codex stream cannot cancel its only forced kill."""
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: True)
    watchdog = _watchdog(await_command_completion=True)
    watchdog.start("shell-1", "pnpm test")
    timers[-1].callback()
    assert killed == []  # descendants first; the runtime may still report
    assert watchdog._timeout_complete.is_set()
    assert not watchdog._runtime_stop_complete.is_set()

    watchdog.cancel()
    assert timers[-1].interval == phase_watchdog.COMPLETION_GRACE_SECONDS
    assert timers[-1].cancelled is True
    assert killed == [(4242, signal.SIGKILL)]


@pytest.mark.parametrize("error", [TypeError, PermissionError, RuntimeError])
def test_a_failed_descendant_kill_finishes_expiry_and_cancel(
    monkeypatch, timers, killed, error
):
    def fail(pid):
        assert pid == 4242
        raise error("descendant kill failed")

    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", fail)
    watchdog = _watchdog(await_command_completion=True)
    watchdog.start("shell-1", "pnpm test")
    watchdog.output("shell-1", "last command output")

    with pytest.raises(error, match="descendant kill failed"):
        timers[-1].callback()

    # Assert before cancel so a regression fails instead of hanging the suite.
    assert watchdog._timeout_complete.is_set()
    assert watchdog._runtime_stop_complete.is_set()
    watchdog.cancel()
    assert killed == [(4242, signal.SIGKILL)]
    assert watchdog.stalled_command == "pnpm test"
    assert watchdog.stalled_output == "last command output"


@pytest.mark.parametrize("stage", ["construct", "start"])
def test_a_failed_completion_timer_still_stops_the_runtime(
    monkeypatch, timers, killed, stage
):
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: True)
    watchdog = _watchdog(await_command_completion=True)
    watchdog.start("shell-1", "pnpm test")

    def fail(*args):
        raise RuntimeError("completion timer failed")

    if stage == "construct":
        monkeypatch.setattr(phase_watchdog.threading, "Timer", fail)
    else:
        monkeypatch.setattr(RecordedTimer, "start", fail)

    with pytest.raises(RuntimeError, match="completion timer failed"):
        timers[0].callback()

    assert watchdog._timeout_complete.is_set()
    assert watchdog._runtime_stop_complete.is_set()
    watchdog.cancel()
    assert killed == [(4242, signal.SIGKILL)]


def test_expiry_and_cancel_finish_even_when_both_group_and_process_kills_fail(
    monkeypatch, timers
):
    def fail_group(pid, sig):
        raise PermissionError("group kill failed")

    def fail_process():
        raise RuntimeError("process kill failed")

    monkeypatch.setattr(phase_watchdog.os, "killpg", fail_group)
    watchdog = ShellPhaseWatchdog(
        SimpleNamespace(pid=4242, kill=fail_process), idle_timeout_seconds=300
    )
    watchdog.start("shell-1", "pnpm test")

    with pytest.raises(RuntimeError, match="process kill failed"):
        timers[0].callback()

    assert watchdog._timeout_complete.is_set()
    assert watchdog._runtime_stop_complete.is_set()
    watchdog.cancel()


def test_the_codex_completion_after_the_kill_supplies_the_output(
    monkeypatch, timers, killed
):
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: True)
    watchdog = _watchdog(await_command_completion=True)
    watchdog.start("shell-1", "pnpm test")
    timers[-1].callback()
    watchdog.output("shell-1", "still waiting")
    watchdog.finish(("shell-1",))

    assert watchdog.stalled_output == "still waiting"
    assert killed == [(4242, signal.SIGKILL)]


def test_descendant_kill_stays_inside_the_agents_process_tree(monkeypatch):
    """Codex survives to publish output; all descendants are stopped even if
    one changed groups, while an unrelated process is outside the PPID tree."""
    monkeypatch.setattr(phase_watchdog.shutil, "which", lambda *a, **k: "/bin/ps")

    class Process:
        returncode = 0

        def communicate(self, timeout):
            assert timeout == 5
            # pid ppid pgid: 5002 left the group (setsid); 6000 is unrelated.
            return (
                "4242 1 4242\n5000 4242 4242\n5001 5000 4242\n"
                "5002 5000 5002\n6000 1 6000\n",
                "",
            )

    seen = []
    monkeypatch.setattr(
        phase_watchdog,
        "_PS_POPEN",
        lambda argv, **kwargs: seen.append((argv, kwargs)) or Process(),
    )
    signalled = []
    monkeypatch.setattr(
        phase_watchdog.os, "kill", lambda pid, sig: signalled.append((pid, sig))
    )

    assert phase_watchdog.kill_process_descendants(4242) is True
    assert seen[0][0] == ["/bin/ps", "-axo", "pid=,ppid=,pgid="]
    assert sorted(signalled) == [
        (5000, signal.SIGKILL),
        (5001, signal.SIGKILL),
        (5002, signal.SIGKILL),
    ]


def test_descendant_kill_falls_back_on_unreadable_ps(monkeypatch):
    monkeypatch.setattr(phase_watchdog.shutil, "which", lambda *a, **k: "/bin/ps")

    class Process:
        returncode = 1

        def communicate(self, timeout):
            return "", "denied"

    monkeypatch.setattr(phase_watchdog, "_PS_POPEN", lambda argv, **kwargs: Process())
    assert phase_watchdog.kill_process_descendants(4242) is False


# ── a silent wait on a backgrounded gate (R042) ──────────────────────────────


@pytest.mark.parametrize(
    "command,pid",
    [
        ("/usr/bin/bash -c 'tail --pid=76309 -f /dev/null'", 76309),
        ("tail -f /dev/null --pid 812", 812),
        ("bash -lc 'while kill -0 812 2>/dev/null; do sleep 5; done'", 812),
        ("while kill -0 812; do sleep 0.5; done", 812),
        ("tail --pid=812 -f build.log", None),  # output it follows is its own
        ("tail --pid=1 -f /dev/null", None),
        ("tail --pid=812 -f /dev/null; rm -rf x", None),
        ("while kill -0 812; do make; done", None),
        ("pytest -v", None),
    ],
)
def test_only_a_pure_wait_names_an_awaited_process(command, pid):
    assert phase_watchdog.awaited_pid(command) == pid


@pytest.fixture
def cpu(monkeypatch):
    """The awaited tree's CPU seconds per `ps` sample (None: process gone)."""
    samples = []
    monkeypatch.setattr(phase_watchdog, "process_tree_cpu", lambda pid: samples.pop(0))
    return samples


def test_a_wait_on_a_busy_gate_is_not_a_stall(timers, killed, cpu):
    """shop-api#429: Codex backgrounded a ~5-minute pytest and blocked on
    `tail --pid`; the silent wait hit the 300 s deadline as the suite ended."""
    watchdog = _watchdog()
    watchdog.start("wait-1", "/usr/bin/bash -c 'tail --pid=76309 -f /dev/null'")
    cpu.extend([120.0, 260.5])
    timers[-1].callback()
    timers[-1].callback()

    assert not watchdog.timed_out.is_set()
    assert killed == []
    assert len(timers) == 3 and timers[-1].interval == 300


def test_a_wait_on_a_hung_gate_still_stalls(timers, killed, cpu):
    watchdog = _watchdog()
    watchdog.start("wait-1", "tail --pid=76309 -f /dev/null")
    cpu.extend([40.0, 40.0])
    timers[-1].callback()  # first deadline: a live tree that ran counts once
    timers[-1].callback()  # no CPU since: hung

    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_command == "tail --pid=76309 -f /dev/null"
    assert killed == [(4242, signal.SIGKILL)]


def test_a_wait_on_a_gone_process_stalls(timers, killed, cpu):
    watchdog = _watchdog()
    watchdog.start("wait-1", "tail --pid=76309 -f /dev/null")
    cpu.append(None)
    timers[-1].callback()
    assert watchdog.timed_out.is_set()


def test_another_silent_command_never_samples_a_process(timers, killed, cpu):
    watchdog = _watchdog()
    watchdog.start("pnpm-1", "pnpm test")
    timers[-1].callback()  # `cpu` is empty: a sample would raise
    assert watchdog.timed_out.is_set()


def test_the_awaited_tree_sums_descendants_and_reads_both_ps_formats(
    monkeypatch,
):
    monkeypatch.setattr(phase_watchdog.shutil, "which", lambda *a, **k: "/bin/ps")
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        # pid ppid time: 701 is the awaited wrapper, 702/703 its pytest tree
        # (Linux `[dd-]hh:mm:ss`, macOS `m:ss.cc`); 800 is unrelated.
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="701 1 00:00:01\n702 701 1-00:02:03\n703 702 0:04.50\n"
            "800 1 10:00:00\nbad line\n",
            stderr="",
        )

    monkeypatch.setattr(phase_watchdog.subprocess, "run", fake_run)
    assert phase_watchdog.process_tree_cpu(701) == 1 + 86400 + 123 + 4.5
    assert phase_watchdog.process_tree_cpu(999) is None
    assert seen["argv"] == ["/bin/ps", "-axo", "pid=,ppid=,time="]


# ── the wrapper's progress marker (8197c16) ──────────────────────────────────


def _wrapped(tmp_path, command=("pnpm", "test")):
    return tool_output.progress_path(tmp_path, list(command))


def test_marker_growth_rearms_a_wrapped_command(tmp_path, timers, killed):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("pnpm-1", "autop-tool-output pnpm test")
    marker = _wrapped(tmp_path)
    marker.write_text("111:18")
    tool_output.progress_output_path(marker, "111:18").write_text("working\n")
    watchdog.refresh_captured_output("pnpm-1")

    assert [t.interval for t in timers] == [300, 300]
    assert timers[0].cancelled is True
    watchdog.refresh_captured_output("pnpm-1")  # unchanged marker: no re-arm
    assert len(timers) == 2


def test_marker_growth_older_than_the_stall_window_does_not_rearm(
    tmp_path, timers, killed, monkeypatch
):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("pytest-1", "autop-tool-output pytest -v")
    marker = _wrapped(tmp_path, ("pytest", "-v"))
    marker.write_text("111:18")
    evidence = tool_output.progress_output_path(marker, "111:18")
    evidence.write_text("tests/test_hang.py::test_stops")
    monkeypatch.setattr(phase_watchdog.time, "time", lambda: 1_000)
    phase_watchdog.os.utime(evidence, (700, 700))

    timers[0].callback()

    assert len(timers) == 1
    assert watchdog.timed_out.is_set()
    assert watchdog.pytest_test == "tests/test_hang.py::test_stops"


def test_a_killed_wrapper_leaves_its_partial_output_as_evidence(
    tmp_path, timers, killed
):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("pnpm-1", "autop-tool-output pnpm test")
    marker = _wrapped(tmp_path)
    marker.write_text("222:31")
    tool_output.progress_output_path(marker, "222:31").write_text(
        f"resolving deps\nwaiting on {SECRET}\n"
    )
    watchdog.refresh_captured_output("pnpm-1")
    timers[-1].callback()

    assert watchdog.stalled_output == "resolving deps\nwaiting on [REDACTED]"


def test_a_previous_wrappers_leftover_output_is_not_reused(tmp_path, timers, killed):
    """The command hash is stable across retries: a marker version from before
    this tool started is an earlier killed wrapper's evidence, not this one's
    (the core proved it with two real wrapper processes)."""
    marker = _wrapped(tmp_path)
    marker.write_text("111:22")
    tool_output.progress_output_path(marker, "111:22").write_text(
        "started durable work\n"
    )
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("shell-1", "autop-tool-output pnpm test")
    timers[-1].callback()
    assert watchdog.stalled_output == ""


def test_overlapping_identical_commands_stay_ambiguous(tmp_path, timers, killed):
    """A shared marker never becomes the surviving command's evidence."""
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("pnpm-1", "autop-tool-output pnpm test")
    watchdog.start("pnpm-2", "autop-tool-output pnpm test")
    marker = _wrapped(tmp_path)
    marker.write_text("123:18")
    tool_output.progress_output_path(marker, "123:18").write_text("first output\n")
    watchdog.finish(("pnpm-1",))
    watchdog.refresh_captured_output("pnpm-2")
    assert len(timers) == 2  # no re-arm from an ambiguous marker
    timers[1].callback()

    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_output == ""


def test_the_wrapper_publishes_progress_and_its_partial_log(tmp_path, monkeypatch):
    raw = b"first\n\xffsecond\n"
    seen = {}

    class FakeStdout:
        remaining = raw

        def read1(self, _size):
            chunk, FakeStdout.remaining = FakeStdout.remaining, b""
            return chunk

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self):
            return 3

    def fake_popen(args, **kwargs):
        seen.update(kwargs, args=args)
        return FakeProcess()

    monkeypatch.setattr(tool_output.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_MAX_BYTES", "8")

    assert tool_output.main(["command"]) == 3
    assert seen["args"] == ["command"]
    assert seen["stderr"] is subprocess.STDOUT
    evidence = next(p for p in tmp_path.glob("*.log") if ".progress-" not in p.name)
    assert evidence.read_bytes() == raw
    marker = tool_output.progress_path(tmp_path, ["command"])
    assert marker.read_text().endswith(f":{len(raw)}")
    # The partial log is removed once the command finished normally.
    assert not list(tmp_path.glob(".progress-*.log"))


def test_truncated_and_repeated_results_name_the_absolute_evidence_path(
    tmp_path, monkeypatch
):
    """atc#50: a bare evidence name outside the worktree sent the agent on a
    `find /` hunt that stalled the shell phase; the marker carries the path."""
    monkeypatch.chdir(tmp_path)
    capture = tool_output.OutputCapture(
        tool_output.pathlib.Path("evidence"), max_bytes=256, head_bytes=32
    )
    output = "line\n" * 200

    truncated = capture.capture(["cmd"], output)
    repeated = capture.capture(["cmd"], output)

    location = str((tmp_path / "evidence" / truncated.evidence.name).resolve())
    assert truncated.truncated
    assert f"[autop output truncated; evidence: {location}]" in truncated.text
    assert repeated.text == f"[autop identical result; evidence: {location}]\n"


def test_progress_output_path_refuses_a_malformed_marker(tmp_path):
    with pytest.raises(ValueError):
        tool_output.progress_output_path(tmp_path / ".progress-x", "../etc:1")


# ── stream feeds ─────────────────────────────────────────────────────────────


def _bash(tool_id: str, command: str) -> dict:
    return {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": "Bash",
                    "input": {"command": command},
                }
            ]
        },
    }


@pytest.mark.parametrize("runtime_name", ["claude", "codex"])
@pytest.mark.parametrize("has_pytest_watchdog", [False, True])
def test_pytest_uses_both_the_phase_and_absolute_gate_watchdogs(
    runtime_name, has_pytest_watchdog
):
    phase_starts, gate_starts = [], []
    phase = SimpleNamespace(
        start=lambda i, c: phase_starts.append((i, c)), runtime_activity=lambda: None
    )
    gate = (
        SimpleNamespace(start=lambda i: gate_starts.append(i))
        if has_pytest_watchdog
        else None
    )
    if runtime_name == "claude":
        telemetry.track_event(
            _bash("pytest-1", "pytest -q"), None, {}, {}, {}, gate, phase
        )
    else:
        external_event(
            "codex",
            {
                "type": "item.started",
                "item": {
                    "type": "command_execution",
                    "id": "pytest-1",
                    "command": "pytest -q",
                },
            },
            {"last_gate": "", "errors": []},
            None,
            gate,
            phase,
        )
    assert phase_starts == [("pytest-1", "pytest -q")]
    assert gate_starts == (["pytest-1"] if has_pytest_watchdog else [])


def test_gate_timeout_snapshot_names_unfinished_test_and_bounds_redacts_tail(
    tmp_path, timers, killed, monkeypatch
):
    watchdog = _watchdog(progress_directory=tmp_path)
    command = ("pytest", "-v")
    watchdog.start("pytest-1", "autop-tool-output pytest -v")
    marker = _wrapped(tmp_path, command)
    marker.write_text("222:99")
    evidence = tool_output.progress_output_path(marker, "222:99")
    evidence.write_text(
        "tests/test_ok.py::test_done PASSED\n"
        f"token={SECRET}\n"
        "tests/test_hang.py::test_stops"
    )
    monkeypatch.setattr(phase_watchdog.time, "time", lambda: 1_000)
    phase_watchdog.os.utime(evidence, (877, 877))

    watchdog.snapshot("pytest-1")

    assert watchdog.pytest_test == "tests/test_hang.py::test_stops"
    assert watchdog.stall_seconds == 123
    assert SECRET not in watchdog.stalled_output
    assert "token=[REDACTED]" in watchdog.stalled_output
    assert len(watchdog.stalled_output.splitlines()) <= 20


def test_claude_tool_results_feed_only_their_own_tool():
    calls = []
    phase = SimpleNamespace(
        output=lambda i, v: calls.append(("output", i, v)),
        finish=lambda ids: calls.append(("finish", tuple(ids))),
    )
    telemetry.track_event(
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "a", "content": "one"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "b",
                        "content": ["two", {"type": "text", "text": "three"}, {}],
                    },
                ]
            },
        },
        None,
        {},
        {},
        {},
        None,
        phase,
    )
    assert calls == [
        ("output", "a", "one"),
        ("output", "b", "two"),
        ("output", "b", "three"),
        ("finish", ("a", "b")),
    ]


# ── run_agent, Claude ────────────────────────────────────────────────────────


class _Stream:
    """A stdout that yields lines and runs a callback at given positions."""

    def __init__(self, lines, after=None):
        self.lines, self.after = lines, after or {}

    def __iter__(self):
        for index, line in enumerate(self.lines):
            yield line
            if index in self.after:
                self.after[index]()


def _popen(monkeypatch, stream, stderr="", seen=None):
    from tests.conftest import FakePopen

    def popen(cmd, **kwargs):
        if seen is not None:
            seen.update(kwargs, cmd=cmd)
        proc = FakePopen(stderr=stderr, returncode=-9)
        proc.stdout = stream
        return proc

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)


def _line(event) -> str:
    import json

    return json.dumps(event) + "\n"


def _run(settings, tmp_path, **kw):
    kw.setdefault("max_turns", 10)
    kw.setdefault("model", "opus")
    kw.setdefault("env", {"PATH": "/usr/bin"})
    kw.setdefault("timeout_seconds", 3600)
    return run_agent(tmp_path, "implement", settings=settings, **kw)


def test_claude_pnpm_stall_is_a_typed_redacted_outcome(
    monkeypatch, timers, killed, settings, tmp_path
):
    _popen(
        monkeypatch,
        _Stream(
            [_line(_bash("pnpm-1", f"pnpm test --token={SECRET}"))],
            {0: lambda: timers[1].callback()},
        ),
    )
    outcome = _run(settings, tmp_path)

    assert [t.interval for t in timers] == [3600, 300]
    assert outcome.subtype == "phase_stall" and not outcome.ok
    assert outcome.phase_stall_seconds == 300
    assert outcome.phase_stall_command == "pnpm test --token=[REDACTED]"
    assert killed == [(4242, signal.SIGKILL)]
    assert (settings.runs_dir / outcome.dump).exists()  # the full log stays local
    assert outcome.headline() == (
        "Shell phase stalled after 300s without observable command output — "
        "stopped `pnpm test --token=[REDACTED]`. "
        "No command output was captured to identify the cause."
    )


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize(
    "output_kind", ["quiet", "evicted", "preferred", "fallback", "other_gate"]
)
def test_phase_stall_reads_pytest_record_for_outcome_and_recovery(
    monkeypatch, timers, killed, settings, tmp_path, provider, output_kind
):
    from autop_runner.executor.pre_review_outcome import (
        fix_failure_reason,
        fix_public_diagnostic,
    )
    from autop_runner.tools.verification_guard import launch_path
    from tests.conftest import FakePopen

    monkeypatch.setattr(
        runtime_prep, "resolve_agent_bin", lambda *a: f"/mock/{provider}"
    )
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: False)
    now = [0]
    monkeypatch.setattr(phase_watchdog, "_activity_clock", lambda: now[0])
    command = ["pytest", "-q" if output_kind == "quiet" else "-v"]
    if output_kind == "other_gate":
        command = ["pnpm", "test"]
    shell = "autop-tool-output " + " ".join(command)
    event = (
        _bash("gate-1", shell)
        if provider == "claude"
        else {
            "type": "item.started",
            "item": {"id": "gate-1", "type": "command_execution", "command": shell},
        }
    )
    node = f"tests/test_hang.py::test_stops[{SECRET}]"

    def popen(_cmd, **kwargs):
        progress = Path(kwargs["env"]["AUTOP_PYTEST_PROGRESS_PATH"])
        output_dir = Path(kwargs["env"]["AUTOP_TOOL_OUTPUT_DIR"])
        launch_path(output_dir, "gate-1").touch()

        def stall():
            if output_kind != "fallback":
                progress.write_text(node)
            marker = tool_output.progress_path(output_dir, command)
            marker.write_text("222:100")
            evidence = tool_output.progress_output_path(marker, "222:100")
            tail = ""
            if output_kind == "evicted":
                tail = node + "\n" + "waiting\n" * 25
            elif output_kind == "preferred":
                tail = "tests/test_old.py::test_previous"
            elif output_kind == "fallback":
                tail = node
            evidence.write_text(tail)
            phase_watchdog.os.utime(evidence, (1, 1))
            now[0] = 301
            next(t for t in timers if t.interval == 300).callback()

        proc = FakePopen(returncode=-9)
        proc.stdout = _Stream([_line(event)], {0: stall})
        return proc

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    outcome = _run(
        settings,
        tmp_path,
        provider=provider,
        sink=ListSink(),
        evidence_key="pytest-stall",
        test_gate_timeout_seconds=1800,
    )

    assert outcome.subtype == "phase_stall"
    assert outcome.phase_stall_seconds == 300
    assert killed == [(4242, signal.SIGKILL)]
    assert len(outcome.phase_stall_output.splitlines()) <= 20
    if output_kind == "other_gate":
        assert outcome.pytest_test == ""
        assert "test_stops" not in outcome.headline()
        return
    expected = "tests/test_hang.py::test_stops[[REDACTED]]"
    assert outcome.pytest_test == expected
    assert outcome.to_wire()["pytest_test"] == expected
    assert expected in outcome.headline()
    assert expected in fix_failure_reason(outcome)
    assert expected in fix_public_diagnostic(outcome)
    assert SECRET not in repr(outcome.to_wire())
    if output_kind in {"quiet", "evicted"}:
        assert "test_stops" not in outcome.phase_stall_output
    if output_kind == "evicted":
        assert outcome.phase_stall_output.splitlines() == ["waiting"] * 20
    if output_kind == "preferred":
        assert outcome.phase_stall_output == "tests/test_old.py::test_previous"


def test_the_stall_setting_sets_the_deadline(
    monkeypatch, timers, killed, settings, tmp_path
):
    import dataclasses

    _popen(monkeypatch, _Stream([_line(_bash("pnpm-1", "pnpm test"))]))
    _run(dataclasses.replace(settings, phase_stall_timeout_seconds=45), tmp_path)
    assert [t.interval for t in timers] == [3600, 45]


@pytest.mark.parametrize(
    "noise",
    [
        # Claude's periodic Bash heartbeat carries no command output.
        [
            {
                "type": "tool_progress",
                "tool_use_id": "pnpm-1",
                "tool_name": "Bash",
                "heartbeat": True,
                "elapsed_time_seconds": elapsed,
            }
            for elapsed in range(30, 300, 30)
        ],
        # An assistant status frame is not output from the shell.
        [
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "Waiting for the command."}]
                },
            }
        ],
    ],
    ids=["tool_progress", "assistant_text"],
)
def test_runtime_chatter_does_not_hide_a_silent_claude_phase(
    monkeypatch, timers, killed, settings, tmp_path, noise
):
    lines = [_line(_bash("pnpm-1", "pnpm test")), *map(_line, noise)]
    _popen(
        monkeypatch,
        _Stream(lines, {len(lines) - 1: lambda: timers[1].callback()}),
        stderr="runtime diagnostic\n",
    )
    outcome = _run(settings, tmp_path)

    assert [t.interval for t in timers] == [3600, 300]
    assert outcome.subtype == "phase_stall"
    assert outcome.phase_stall_command == "pnpm test"
    assert outcome.stderr_tail == "runtime diagnostic\n"
    assert killed == [(4242, signal.SIGKILL)]


@pytest.mark.parametrize("heartbeat", [False, True])
def test_claude_tool_progress_rearms_from_the_wrappers_captured_output(
    monkeypatch, timers, killed, settings, tmp_path, heartbeat
):
    """A tracked run gets `autop-tool-output`; a `tool_progress` frame samples
    its marker, and only marker growth re-arms the phase."""
    capture_dir = settings.runs_dir / "tool-output" / "job-1"
    capture_dir.mkdir(parents=True)
    phase_watchdog.launch_path(capture_dir, "pnpm-1").touch()

    def grow():
        tool_output.progress_path(capture_dir, ["pnpm", "test"]).write_text("7:18")

    def fire():
        timers[1].callback()  # stale after the re-arm
        timers[2].callback()

    lines = [
        _line(_bash("pnpm-1", "autop-tool-output pnpm test")),
        _line(
            {
                "type": "tool_progress",
                "tool_use_id": "pnpm-1-heartbeat-0" if heartbeat else "pnpm-1",
                "parent_tool_use_id": "pnpm-1" if heartbeat else None,
                "heartbeat": heartbeat,
                "tool_name": "Bash",
                "elapsed_time_seconds": 300,
            }
        ),
    ]
    _popen(monkeypatch, _Stream(lines, {0: grow, 1: fire}))
    outcome = _run(settings, tmp_path, sink=ListSink(), evidence_key="job-1")

    assert [t.interval for t in timers] == [3600, 300, 300]
    assert timers[1].cancelled is True
    assert outcome.subtype == "phase_stall"
    assert outcome.phase_stall_command == "autop-tool-output pnpm test"
    assert killed == [(4242, signal.SIGKILL)]


def test_a_finished_command_leaves_no_watchdog_behind(
    monkeypatch, timers, killed, settings, tmp_path
):
    lines = [
        _line(_bash("pnpm-1", "pnpm test")),
        _line(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "pnpm-1",
                            "content": "ok",
                        }
                    ]
                },
            }
        ),
        _line({"type": "result", "subtype": "success", "result": "done"}),
    ]
    _popen(monkeypatch, _Stream(lines, {2: lambda: timers[1].callback()}))
    outcome = _run(settings, tmp_path)
    assert outcome.subtype == "success"
    assert killed == []


def test_every_agent_environment_is_non_interactive(
    monkeypatch, timers, killed, settings, tmp_path
):
    seen = {}
    _popen(monkeypatch, _Stream([]), seen=seen)
    _run(settings, tmp_path, env={"PATH": "/usr/bin", "CI": "false"})
    assert seen["env"]["CI"] == "true"


# ── run_agent, Codex ─────────────────────────────────────────────────────────


def _codex(monkeypatch):
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/mock/codex")


def test_codex_pnpm_stall_keeps_the_output_its_completion_reports(
    monkeypatch, timers, killed, settings, tmp_path
):
    _codex(monkeypatch)
    stopped = []
    monkeypatch.setattr(
        phase_watchdog,
        "kill_process_descendants",
        lambda pid: stopped.append(pid) or True,
    )
    command = f"pnpm test --token={SECRET}"
    lines = [
        _line(
            {
                "type": "item.started",
                "item": {
                    "type": "command_execution",
                    "id": "pnpm-1",
                    "command": command,
                },
            }
        ),
        _line(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "id": "pnpm-1",
                    "command": command,
                    "aggregated_output": f"still waiting {SECRET}",
                },
            }
        ),
    ]
    _popen(
        monkeypatch,
        _Stream(
            lines,
            {0: lambda: next(t for t in timers if t.interval == 300).callback()},
        ),
    )
    outcome = _run(settings, tmp_path, provider="codex", model="gpt-5.6-terra")

    assert outcome.subtype == "phase_stall"
    assert outcome.phase_stall_seconds == 300
    assert outcome.phase_stall_command == "pnpm test --token=[REDACTED]"
    assert outcome.phase_stall_output == "still waiting [REDACTED]"
    assert stopped == [4242]
    assert killed == [(4242, signal.SIGKILL)]


def test_codex_command_output_rearms_only_its_own_phase(
    monkeypatch, timers, killed, settings, tmp_path
):
    _codex(monkeypatch)
    monkeypatch.setattr(phase_watchdog, "kill_process_descendants", lambda pid: False)
    lines = [
        _line(
            {
                "type": "item.started",
                "item": {
                    "type": "command_execution",
                    "id": "pnpm-1",
                    "command": "pnpm install",
                },
            }
        ),
        _line({"type": "turn.completed", "usage": {}}),
        _line(
            {
                "type": "item.updated",
                "item": {
                    "type": "command_execution",
                    "id": "pnpm-1",
                    "output": "resolved 1 package",
                },
            }
        ),
    ]

    def fire():
        timers[1].callback()
        timers[2].callback()

    _popen(monkeypatch, _Stream(lines, {2: fire}), stderr="runtime diagnostic\n")
    outcome = _run(settings, tmp_path, provider="codex", model="gpt-5.6-terra")

    assert [t.interval for t in timers] == [3600, 300, 300]
    assert timers[1].cancelled is True
    assert outcome.subtype == "phase_stall"
    assert outcome.phase_stall_command == "pnpm install"
    assert outcome.phase_stall_output == "resolved 1 package"
    assert outcome.stderr_tail == "runtime diagnostic\n"
    assert killed == [(4242, signal.SIGKILL)]


# ── the outcome ──────────────────────────────────────────────────────────────


def test_the_wire_outcome_redacts_and_keeps_the_last_twenty_lines():
    outcome = RunOutcome(
        False,
        "shell phase stalled",
        subtype="phase_stall",
        phase_stall_seconds=300,
        phase_stall_command=f"pnpm test --token={SECRET}",
        phase_stall_output="\n".join(f"line {n} {SECRET}" for n in range(25)),
        stdout_tail='{"type":"assistant"} transcript',
    )
    wire = outcome.to_wire(cap=10)

    assert "Shell phase stalled after 300s" in wire["headline"]
    assert wire["phase_stall_command"] == "pnpm test --token=[REDACTED]"
    assert wire["phase_stall_output"].splitlines() == [
        f"line {n} [REDACTED]" for n in range(5, 25)
    ]
    assert SECRET not in repr(wire)
    assert "stdout_tail" not in wire  # transcript stays on the machine


def test_the_headline_cannot_mention_or_forge_markers():
    """Autop: the headline reaches a GitHub comment via the plane's hand-off."""
    headline = RunOutcome(
        False,
        "x",
        subtype="phase_stall",
        phase_stall_seconds=300,
        phase_stall_command="echo `@octocat`",
        phase_stall_output="ping @octocat\n<!-- autop-marker -->",
    ).headline()
    assert "@octocat" not in headline
    assert "<!--" not in headline
    assert headline.count("`") == 2  # only the command's own code span


def test_an_implausible_stall_duration_never_reaches_the_plane():
    wire = RunOutcome(
        False, "x", subtype="phase_stall", phase_stall_seconds=10**9
    ).to_wire()
    assert wire["phase_stall_seconds"] == 0
    assert "after 300s" in wire["headline"]


def test_the_stall_timeout_is_an_autop_setting():
    from autop_runner.executor.settings import RuntimeSettings

    assert RuntimeSettings.from_env({}).phase_stall_timeout_seconds == 300
    env = {"AUTOP_PHASE_STALL_TIMEOUT_SECONDS": "120"}
    assert RuntimeSettings.from_env(env).phase_stall_timeout_seconds == 120
    for bad in ("0", "-5", "soon"):
        env = {"AUTOP_PHASE_STALL_TIMEOUT_SECONDS": bad}
        assert RuntimeSettings.from_env(env).phase_stall_timeout_seconds == 300
    # The core's name is not read (D19).
    env = {"AUTOPILOT_PHASE_STALL_TIMEOUT_SECONDS": "5"}
    assert RuntimeSettings.from_env(env).phase_stall_timeout_seconds == 300


def test_foreground_verification_keeps_the_configured_deadlines(
    monkeypatch, timers, killed, settings, tmp_path
):
    """008-foreground-verification: refusing detached verification adds no
    keepalive and moves no deadline. A silent foreground wrapped command whose
    runtime only reports heartbeats still stalls at the configured limit, under
    the configured job deadline."""
    import dataclasses

    from autop_runner.executor.settings import RuntimeSettings

    defaults = RuntimeSettings.from_env({})
    assert defaults.phase_stall_timeout_seconds == 300
    assert defaults.job_timeout_seconds == 60 * 60
    command = "CI=true autop-tool-output pnpm test"
    heartbeat = {
        "type": "tool_progress",
        "tool_use_id": "pnpm-1",
        "tool_name": "Bash",
        "heartbeat": True,
        "elapsed_time_seconds": 30,
    }
    lines = [_line(_bash("pnpm-1", command)), _line(heartbeat)]
    _popen(monkeypatch, _Stream(lines, {1: lambda: timers[1].callback()}))
    configured = dataclasses.replace(settings, phase_stall_timeout_seconds=45)
    outcome = _run(configured, tmp_path, timeout_seconds=900)

    assert [t.interval for t in timers] == [900, 45]
    assert outcome.subtype == "phase_stall" and not outcome.ok
    assert outcome.phase_stall_seconds == 45
    assert outcome.phase_stall_command == command
    assert killed == [(4242, signal.SIGKILL)]


def test_queued_skill_sibling_has_no_shell_deadline_until_admitted(
    tmp_path, timers, killed
):
    watchdog = _watchdog(progress_directory=tmp_path, launch_directory=tmp_path)
    watchdog.start("queued", "git diff; cat file")
    watchdog.start("review-tests", "autop-tool-output pnpm test")
    queued_poll, tests_poll = timers
    phase_watchdog.launch_path(tmp_path, "review-tests").touch()
    tests_poll.callback()
    test_deadline = timers[-1]
    assert test_deadline.interval == 300
    for _ in range(4):
        queued_poll.callback()
        queued_poll = timers[-1]
    assert not watchdog.timed_out.is_set()
    assert killed == []
    marker = _wrapped(tmp_path)
    marker.write_text("222:31")
    test_deadline.callback()  # actual test output re-arms its own deadline
    assert not watchdog.timed_out.is_set()
    phase_watchdog.launch_path(tmp_path, "queued").touch()
    queued_poll.callback()
    assert timers[-1].interval == 300
    timers[-1].callback()  # admitted but silent now really stalls
    assert watchdog.stalled_command == "git diff; cat file"
    assert killed == [(4242, signal.SIGKILL)]


def test_queued_tool_completion_cancels_admission_poll(tmp_path, timers, killed):
    watchdog = _watchdog(launch_directory=tmp_path)
    watchdog.start("queued", "cat file")
    watchdog.finish(["queued"])
    timers[0].callback()
    assert len(timers) == 1
    assert killed == []
