"""Claude heartbeat identity and per-command output attribution (control C13)."""

import errno
import sys
import tempfile
from types import SimpleNamespace

import pytest

from autop_runner.executor import phase_watchdog, telemetry
from autop_runner.tools import tool_output


@pytest.fixture
def watchdog(tmp_path, monkeypatch):
    timers, killed = [], []

    class Timer:
        def __init__(self, interval, callback):
            self.callback = callback
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(phase_watchdog.threading, "Timer", Timer)
    monkeypatch.setattr(phase_watchdog.os, "killpg", lambda *args: killed.append(args))
    watch = phase_watchdog.ShellPhaseWatchdog(
        SimpleNamespace(pid=4242),
        idle_timeout_seconds=300,
        progress_directory=tmp_path,
    )
    return watch, timers, killed


def heartbeat(watch, **fields):
    telemetry.track_event(
        {
            "type": "tool_progress",
            "tool_name": "Bash",
            "heartbeat": True,
            **fields,
        },
        None,
        {},
        {},
        {},
        None,
        watch,
    )


def test_pytest_output_keeps_running_past_first_deadline_then_silence_stops_it(
    watchdog, tmp_path
):
    watch, timers, killed = watchdog
    command = [".venv/bin/pytest", "-q"]
    watch.start(
        "pytest-1", "ATC_TEST_DATABASE_URL=local autop-tool-output .venv/bin/pytest -q"
    )
    marker = tool_output.progress_path(tmp_path, command)
    for index in range(12):
        marker.write_text(f"7:{index + 1}")
        heartbeat(
            watch,
            tool_use_id=f"pytest-1-heartbeat-{index}",
            parent_tool_use_id="pytest-1",
            elapsed_time_seconds=30 * (index + 1),
        )
        assert len(timers) == index + 2
        timers[-2].callback()  # superseded timer cannot kill ongoing tests
        assert not watch.timed_out.is_set()
        assert killed == []
    heartbeat(watch, tool_use_id="pytest-1-heartbeat-12", parent_tool_use_id="pytest-1")
    assert len(timers) == 13  # elapsed heartbeat without output cannot re-arm
    timers[-1].callback()
    assert watch.timed_out.is_set()
    assert len(killed) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"tool_use_id": "other-heartbeat-0", "parent_tool_use_id": "other"},
        {"tool_use_id": "pytest-1-heartbeat-0", "parent_tool_use_id": []},
        {"tool_use_id": "pytest-1-heartbeat-0", "parent_tool_use_id": ""},
        {"tool_use_id": "pytest-1-heartbeat-0"},
        {"tool_use_id": "other", "parent_tool_use_id": "pytest-1", "heartbeat": False},
        # A real active tool's id wins over its enclosing agent/task parent.
        {"tool_use_id": "other", "parent_tool_use_id": "pytest-1"},
    ],
)
def test_unrelated_or_malformed_progress_cannot_extend_a_command(
    watchdog, tmp_path, fields
):
    watch, timers, killed = watchdog
    watch.start("pytest-1", "autop-tool-output .venv/bin/pytest -q")
    watch.start("other", "sleep 600")
    tool_output.progress_path(tmp_path, [".venv/bin/pytest", "-q"]).write_text("7:18")
    heartbeat(watch, **fields)
    assert len(timers) == 2
    # The event cannot attribute output, but the deadline's own marker check
    # can. Subsequent malformed/unrelated events still cannot extend silence.
    timers[0].callback()
    assert not watch.timed_out.is_set()
    assert len(timers) == 3
    heartbeat(watch, **fields)
    assert len(timers) == 3
    timers[-1].callback()
    assert watch.timed_out.is_set()
    assert len(killed) == 1


def test_deadline_checks_real_output_without_runtime_heartbeats(watchdog, tmp_path):
    watch, timers, killed = watchdog
    watch.start("pytest-1", "autop-tool-output .venv/bin/pytest -v")
    marker = tool_output.progress_path(tmp_path, [".venv/bin/pytest", "-v"])
    for index in range(3):
        marker.write_text(f"7:{index + 1}")
        timers[-1].callback()
        assert not watch.timed_out.is_set()
        assert killed == []
    timers[-1].callback()  # no new output: a genuinely silent command still stops
    assert watch.timed_out.is_set()
    assert len(killed) == 1


def test_unwritable_evidence_dir_still_prints_and_keeps_status(
    tmp_path, monkeypatch, capsys
):
    evidence = tmp_path / "not-a-directory"
    evidence.write_text("blocks evidence directory creation")
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(evidence))
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_MAX_BYTES", "256")
    command = [
        sys.executable,
        "-c",
        "import sys; print('head'); print('error: failed'); print('tail'); sys.exit(7)",
    ]

    assert tool_output.main(command) == 7
    output = capsys.readouterr().out
    assert "head" in output and "error: failed" in output and "tail" in output
    assert "[autop evidence not saved: EEXIST]" in output
    assert len(output.encode()) <= 256


def test_progress_write_failure_still_prints_and_keeps_status(
    tmp_path, monkeypatch, capsys
):
    class FullProgressFile:
        def open(self, *_args, **_kwargs):
            return self

        def write(self, _chunk):
            raise OSError(errno.ENOSPC, "no space left on device")

        def close(self):
            pass

        def unlink(self, *, missing_ok):
            pass

    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_MAX_BYTES", "256")
    monkeypatch.setattr(
        tool_output,
        "progress_output_path",
        lambda _marker, _version: FullProgressFile(),
    )
    command = [
        sys.executable,
        "-c",
        "import sys; print('head'); print('error: failed'); print('tail'); sys.exit(7)",
    ]

    assert tool_output.main(command) == 7
    output = capsys.readouterr().out
    assert "head" in output and "error: failed" in output and "tail" in output
    assert "[autop evidence not saved: ENOSPC]" in output
    assert len(output.encode()) <= 256


def test_summary_write_failure_still_prints_and_keeps_status(
    tmp_path, monkeypatch, capsys
):
    real_mkstemp = tempfile.mkstemp

    def fail_summary_tempfile(*args, **kwargs):
        if kwargs.get("prefix") == ".summary.json.":
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_MAX_BYTES", "256")
    monkeypatch.setattr(tool_output.tempfile, "mkstemp", fail_summary_tempfile)
    command = [
        sys.executable,
        "-c",
        "print('child output'); raise SystemExit(7)",
    ]

    assert tool_output.main(command) == 7
    output = capsys.readouterr().out
    assert "child output" in output
    assert "[autop evidence not saved: ENOSPC]" in output
    assert len(output.encode()) <= 256
