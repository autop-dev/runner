"""Codex/Gemini runtimes: argv, prompt transport, guards, stream normalisation.

Ported from example-org/autopilot-core@48839d0 tests/test_prompt_transport.py (codex and
gemini cases) and tests/test_agent_providers.py (guard wrappers), with the
runner's adaptations (Kimi refused, D34).
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess

import pytest

from autop_runner.executor import external, pre_review, runtime, runtime_prep
from autop_runner.executor.external import guard_script
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.telemetry import ListSink

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


CODEX_STREAM = (
    json.dumps({"type": "thread.started", "thread_id": "t-1"})
    + "\n"
    + json.dumps(
        {
            "type": "item.started",
            "item": {"id": "c1", "type": "command_execution", "command": "pytest -q"},
        }
    )
    + "\n"
    + json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "All done."},
        }
    )
    + "\n"
    + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7}})
    + "\n"
)
GEMINI_STREAM = (
    json.dumps({"type": "message", "role": "assistant", "content": "Hi."})
    + "\n"
    + json.dumps(
        {"type": "result", "stats": {"input_tokens": 3, "models": {"g-2": {}}}}
    )
    + "\n"
)
TELEMETRY_KEYS = {
    "model",
    "session_id",
    "num_turns",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "duration_ms",
}


def _external(monkeypatch, claude_popen, settings, tmp_path, provider, stdout, **kw):
    monkeypatch.setattr(
        runtime_prep, "resolve_agent_bin", lambda *a: f"/bin/{provider}"
    )
    spawned = claude_popen(stdout=stdout)
    # The external module spawns through the same subprocess module object.
    outcome = run_agent(
        tmp_path,
        "the prompt ✓",
        settings=settings,
        max_turns=5,
        model="m",
        provider=provider,
        env={"PATH": "/usr/bin"},
        **kw,
    )
    return outcome, spawned


def test_codex_uses_explicit_stdin_dash_and_preserves_telemetry(
    monkeypatch, claude_popen, settings, tmp_path
):
    sink = ListSink()
    outcome, spawned = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", CODEX_STREAM, sink=sink
    )
    assert outcome.ok and outcome.result == "All done."
    assert outcome.turns == 1 and outcome.last_gate == "pytest"
    # Spec 073: the stream's last named event, so one Codex turn that worked
    # is never mistaken for a session that never started.
    assert outcome.first_event_type == "thread.started"
    assert outcome.last_event_type == "turn.completed"
    cmd = spawned["cmd"]
    assert cmd[:2] == ["/bin/codex", "exec"] and cmd[-1] == "-"
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd
    assert "the prompt ✓" not in cmd
    assert "the prompt ✓".encode() in spawned["stdin_payload"]
    assert sink.updates[0] == {"model": "m"}
    assert len(sink.updates) == 3
    assert all(set(row) == TELEMETRY_KEYS for row in sink.updates[1:])
    assert sink.updates[1]["session_id"] == "t-1"
    assert sink.updates[1]["num_turns"] == 0
    assert sink.updates[1]["input_tokens"] == 0
    assert sink.updates[2]["num_turns"] == 1
    assert sink.updates[2]["input_tokens"] == 7
    assert sink.merged()["session_id"] == "t-1"
    assert "Bash pytest -q" in sink.lines


def test_external_agent_waits_for_its_session_registration_before_starting(
    monkeypatch, registered_session_popen, settings, tmp_path
):
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/bin/codex")
    spawned = registered_session_popen(external, stdout=CODEX_STREAM)

    outcome = run_agent(
        tmp_path,
        "the prompt",
        settings=settings,
        max_turns=5,
        model="m",
        provider="codex",
        env={"PATH": "/usr/bin"},
    )

    assert outcome.ok
    assert spawned["registered_before_release"] is True
    assert spawned["released"] is True
    assert spawned["forgotten"] is True
    assert spawned["cmd"][5:7] == ["/bin/codex", "exec"]


def test_external_telemetry_is_sent_only_when_it_changes(
    monkeypatch, claude_popen, settings, tmp_path
):
    events = [{"type": "thread.started", "thread_id": "t-1"}]
    events.extend(
        {
            "type": "item.updated",
            "item": {
                "id": "c1",
                "type": "command_execution",
                "command": "printf output",
                "aggregated_output": "output"[:index],
            },
        }
        for index in range(1, 6)
    )
    events.append(
        {
            "type": "item.completed",
            "item": {
                "id": "c1",
                "type": "command_execution",
                "command": "printf output",
                "aggregated_output": "output",
            },
        }
    )
    stream = "".join(json.dumps(event) + "\n" for event in events)
    sink = ListSink()

    _outcome, _ = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", stream, sink=sink
    )

    assert len(sink.updates) == 2
    assert sink.lines == ["Bash printf output"] * 6


def test_external_identical_turns_each_send_a_row(
    monkeypatch, claude_popen, settings, tmp_path
):
    usage = {"input_tokens": 7, "output_tokens": 2}
    events = [
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "turn.completed", "usage": usage},
        {"type": "turn.completed", "usage": usage},
    ]
    stream = "".join(json.dumps(event) + "\n" for event in events)
    sink = ListSink()

    _outcome, _ = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", stream, sink=sink
    )

    stream_updates = sink.updates[1:]
    assert len(stream_updates) == 3
    assert all(set(row) == TELEMETRY_KEYS for row in stream_updates)
    first_turn, second_turn = stream_updates[-2:]
    assert first_turn["num_turns"] == 1
    assert second_turn["num_turns"] == 2
    assert {**first_turn, "num_turns": 2} == second_turn


@pytest.mark.parametrize(
    "provider,stream", [("codex", CODEX_STREAM), ("gemini", GEMINI_STREAM)]
)
def test_tracked_external_runs_watch_their_own_captured_output(
    monkeypatch, claude_popen, settings, tmp_path, provider, stream
):
    original = external.ShellPhaseWatchdog
    seen = {}

    def watchdog(proc, **kwargs):
        seen.update(kwargs)
        return original(proc, **kwargs)

    monkeypatch.setattr(external, "ShellPhaseWatchdog", watchdog)
    outcome, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        provider,
        stream,
        sink=ListSink(),
        evidence_key="job-verified",
    )
    assert outcome.ok
    assert seen["progress_directory"] == pathlib.Path(
        spawned["env"]["AUTOP_TOOL_OUTPUT_DIR"]
    )
    assert seen["progress_directory"].name == "job-verified"


def test_external_runs_record_their_first_stream_event(
    monkeypatch, claude_popen, settings, tmp_path
):
    """Core a7d0b2e (#470): an external runtime names its first event too."""
    outcome, _ = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", CODEX_STREAM
    )
    assert outcome.first_event_type == "thread.started"
    sink = ListSink()
    outcome, _ = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "codex",
        "{bad\n" + CODEX_STREAM,
        sink=sink,
    )
    assert outcome.first_event_type == "malformed"
    assert sink.updates[0] == {"model": "m"}
    assert len(sink.updates) == 3
    assert all(set(row) == TELEMETRY_KEYS for row in sink.updates[1:])
    assert sink.updates[1]["session_id"] == "t-1"
    assert sink.updates[1]["num_turns"] == 0
    assert sink.updates[1]["input_tokens"] == 0
    assert sink.updates[2]["num_turns"] == 1
    assert sink.updates[2]["input_tokens"] == 7


def test_codex_review_only_is_read_only(monkeypatch, claude_popen, settings, tmp_path):
    _, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "codex",
        CODEX_STREAM,
        review_only=True,
    )
    assert "--sandbox" in spawned["cmd"] and "read-only" in spawned["cmd"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in spawned["cmd"]


def test_codex_effort_max_clamped_to_xhigh(
    monkeypatch, claude_popen, settings, tmp_path
):
    outcome, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "codex",
        CODEX_STREAM,
        effort="max",
    )
    monkeypatch.setattr(pre_review, "_provider_cli_version", lambda *a: "codex 1")
    record = pre_review._custom_engine_record(
        FlowRoute.from_wire(
            {
                "flow": "pre_review",
                "full": {"provider": "claude", "model": "m", "effort": "max"},
            }
        ),
        settings,
        {"PATH": "/usr/bin"},
        tmp_path,
        provider="codex",
    )

    assert outcome.ok
    assert 'model_reasoning_effort="xhigh"' in spawned["cmd"]
    assert record["effort"] == "max" and record["native"] == "xhigh"


def test_gemini_effort_ignored_and_reported(
    monkeypatch, claude_popen, settings, tmp_path
):
    outcome, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "gemini",
        GEMINI_STREAM,
        effort="high",
    )
    monkeypatch.setattr(pre_review, "_provider_cli_version", lambda *a: "gemini 1")
    record = pre_review._custom_engine_record(
        FlowRoute.from_wire(
            {
                "flow": "pre_review",
                "full": {"provider": "claude", "model": "m", "effort": "high"},
            }
        ),
        settings,
        {"PATH": "/usr/bin"},
        tmp_path,
        provider="gemini",
    )

    assert outcome.ok
    assert not any("effort" in arg for arg in spawned["cmd"])
    assert record["effort"] == "high" and record["native"] == "ignored"


@pytest.mark.parametrize("review_only", [False, True])
def test_codex_cannot_replace_job_paths_with_login_or_snapshot_state(
    monkeypatch, claude_popen, settings, tmp_path, review_only
):
    """Repair and review launches must keep credentials and progress wrappers.

    Route arguments cannot undo the policy. No shell environment filtering is
    relaxed: the fix changes shell startup, not provider credential handling.
    """
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/bin/codex")
    spawned = claude_popen(stdout=CODEX_STREAM)
    outcome = external.run_external_agent(
        "codex",
        tmp_path,
        "repair",
        settings=settings,
        max_turns=5,
        model="m",
        effort=None,
        extra_args=[
            "-c",
            "allow_login_shell=true",
            "-c",
            "features.shell_snapshot=true",
        ],
        env={"PATH": "/job/credentials/bin:/job/output/bin:/usr/bin"},
        sink=None,
        review_only=review_only,
    )
    assert outcome.ok
    cmd = spawned["cmd"]
    overrides = dict(
        cmd[i + 1].split("=", 1) for i, arg in enumerate(cmd) if arg == "-c"
    )
    assert overrides == {
        "allow_login_shell": "false",
        "features.shell_snapshot": "false",
    }
    assert spawned["env"]["PATH"].endswith(
        "/job/credentials/bin:/job/output/bin:/usr/bin"
    )
    assert cmd[-1] == "-"


def test_gemini_uses_fixed_sentinel_and_stdin(
    monkeypatch, claude_popen, settings, tmp_path
):
    sink = ListSink()
    outcome, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "gemini",
        GEMINI_STREAM,
        sink=sink,
    )
    assert outcome.ok and outcome.result == "Hi."
    assert spawned["cmd"][1:3] == ["-p", "Read the task from standard input."]
    assert spawned["stdin_payload"] == "the prompt ✓".encode()
    assert len(sink.updates) == 2
    assert sink.updates[0] == {"model": "m"}
    row = sink.updates[1]
    assert sink.updates == [{"model": "m"}, row]
    assert row["input_tokens"] == 3
    assert row["model"] == "g-2"
    assert row["num_turns"] == 1


def test_external_spawn_exports_the_wall_clock_deadline(
    monkeypatch, claude_popen, settings, tmp_path
):
    monkeypatch.setattr(runtime.time, "time", lambda: 2_000.2)
    _, spawned = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", "", timeout_seconds=45
    )
    assert spawned["env"]["AUTOP_RUN_DEADLINE"] == "2045"


def test_external_runs_get_git_and_gh_guard_wrappers_first_on_path(
    monkeypatch, claude_popen, settings, tmp_path
):
    _, spawned = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", CODEX_STREAM
    )
    first = spawned["env"]["PATH"].split(os.pathsep)
    assert any(p.endswith("/bin") and "autop-codex-" in p for p in first)


def test_external_run_uses_a_private_scratch_directory(monkeypatch, settings, tmp_path):
    from tests.conftest import FakePopen

    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/bin/codex")
    seen = {}

    def popen(_cmd, **kwargs):
        env = kwargs["env"]
        scratch = pathlib.Path(env["TMPDIR"])
        seen.update(
            env=env,
            scratch=scratch,
            exists=scratch.is_dir(),
            mode=stat.S_IMODE(scratch.stat().st_mode),
        )
        return FakePopen(CODEX_STREAM)

    monkeypatch.setattr(external.subprocess, "Popen", popen)
    outcome = external.run_external_agent(
        "codex",
        tmp_path,
        "test",
        settings=settings,
        max_turns=1,
        model="m",
        effort=None,
        extra_args=[],
        env={"PATH": "/usr/bin"},
        sink=None,
    )

    assert outcome.ok
    assert seen["env"]["TMPDIR"] == seen["env"]["TMP"] == seen["env"]["TEMP"]
    assert seen["exists"] is True and seen["mode"] == 0o700
    assert not seen["scratch"].exists()


def test_external_run_uses_an_explicit_scratch_as_given(
    monkeypatch, claude_popen, settings, tmp_path
):
    scratch = tmp_path / "caller's scratch"
    scratch.mkdir()
    outcome, spawned = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "codex",
        CODEX_STREAM,
        scratch=str(scratch),
    )

    assert outcome.ok
    assert spawned["env"]["TMPDIR"] == str(scratch)
    assert spawned["env"]["TMP"] == str(scratch)
    assert spawned["env"]["TEMP"] == str(scratch)
    assert scratch.is_dir()


def test_kimi_is_refused_without_reading_its_key(
    monkeypatch, claude_popen, settings, tmp_path
):
    monkeypatch.setenv("MOONSHOT_API_KEY", "must-not-be-read")
    outcome, spawned = _external(
        monkeypatch, claude_popen, settings, tmp_path, "kimi", ""
    )
    assert outcome.subtype == "spawn_failed" and "not supported" in outcome.result
    assert "cmd" not in spawned


def _guard(
    tmp_path, real_body: str, provider: str, *args, block_project=False, scratch=""
):
    real = tmp_path / f"real-{provider}"
    real.write_text(f"#!/bin/sh\n{real_body}\n")
    real.chmod(0o755)
    wrapper = tmp_path / provider
    wrapper.write_text(
        guard_script(str(real), provider, scratch=scratch, block_project=block_project)
    )
    wrapper.chmod(0o755)
    return subprocess.run([str(wrapper), *args], capture_output=True, text=True)


def test_git_guard_denies_force_push_and_push_to_main(tmp_path):
    for args in (
        ["push", "--force"],
        ["push", "-f", "origin", "x"],
        ["push", "--force-with-lease=x"],
        ["push", "origin", "main"],
    ):
        result = _guard(tmp_path, "echo ran", "git", *args)
        assert result.returncode == 126 and "autop:" in result.stderr, args
    assert (
        _guard(tmp_path, "echo ran", "git", "push", "origin", "feat/x").stdout
        == "ran\n"
    )


def _real_git() -> str:
    return shutil.which("git", path=os.defpath) or "git"


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_real_git(), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _guarded_push_world(tmp_path: pathlib.Path):
    scratch = tmp_path / "scratch dir 'fixed"
    scratch.mkdir()
    destination = scratch / "target.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(destination))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "file").write_text("content\n")
    _git(work, "add", "file")
    _git(
        work,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=Test",
        "commit",
        "-qm",
        "base",
    )
    wrapper = tmp_path / "guard-git"
    wrapper.write_text(
        guard_script(_real_git(), "git", scratch=os.path.realpath(scratch))
    )
    wrapper.chmod(0o755)
    return scratch, destination, work, wrapper


@pytest.mark.parametrize("kind", ["remote", "instead_of", "path", "file", "force"])
def test_git_guard_allows_pushes_wholly_inside_scratch(tmp_path, kind):
    _scratch, destination, work, wrapper = _guarded_push_world(tmp_path)
    if kind == "instead_of":
        _git(work, "config", f"url.{destination}.insteadOf", "scratch:")
        _git(work, "remote", "add", "origin", "scratch:")
        args = ["push", "origin", "main"]
    elif kind in {"remote", "force"}:
        _git(work, "remote", "add", "origin", str(destination))
        force = ["--force"] if kind == "force" else []
        args = ["push", *force, "origin", "main"]
    elif kind == "file":
        args = ["push", destination.as_uri(), "main"]
    else:
        args = ["push", str(destination), "main"]

    result = subprocess.run(
        [str(wrapper), *args], cwd=work, capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
    assert _git(destination, "rev-parse", "main").stdout.strip()


@pytest.mark.parametrize(
    "kind", ["https", "scp", "outside", "symlink", "mixed", "changed_tmpdir"]
)
def test_git_guard_refuses_pushes_not_wholly_inside_scratch(tmp_path, kind):
    scratch, destination, work, wrapper = _guarded_push_world(tmp_path)
    outside = tmp_path / "outside.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(outside))
    env = None
    if kind == "https":
        remote = "https://github.com/autop-dev/runner.git"
    elif kind == "scp":
        remote = "git@github.com:autop-dev/runner.git"
    elif kind == "symlink":
        remote = str(scratch / "escape.git")
        pathlib.Path(remote).symlink_to(outside)
    else:
        remote = str(outside)
    _git(work, "remote", "add", "origin", remote)
    if kind == "mixed":
        _git(work, "remote", "set-url", "--add", "--push", "origin", str(destination))
        _git(work, "remote", "set-url", "--add", "--push", "origin", str(outside))
    if kind == "changed_tmpdir":
        env = {**os.environ, "TMPDIR": str(outside)}

    result = subprocess.run(
        [str(wrapper), "push", "origin", "main"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 126
    assert result.stderr == "autop: push to main denied\n"


def test_git_guard_refuses_force_push_outside_scratch(tmp_path):
    _scratch, _destination, work, wrapper = _guarded_push_world(tmp_path)
    outside = tmp_path / "outside.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(outside))

    result = subprocess.run(
        [str(wrapper), "push", "--force", str(outside), "main"],
        cwd=work,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 126
    assert result.stderr == "autop: force-push denied\n"


def test_git_guard_refuses_a_literal_scratch_path_rewritten_outside(tmp_path):
    _scratch, destination, work, wrapper = _guarded_push_world(tmp_path)
    outside = tmp_path / "outside.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(outside))
    _git(work, "config", f"url.{outside}.pushInsteadOf", str(destination))

    result = subprocess.run(
        [str(wrapper), "push", "--force", str(destination), "main"],
        cwd=work,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 126
    assert result.stderr == "autop: force-push denied\n"


def test_gh_guard_denies_restricted_and_mutating_calls(tmp_path):
    denied = (
        ["pr", "merge", "1"],
        ["secret", "set", "X"],
        ["auth", "token"],
        ["api", "graphql", "-f", "q=1"],
        ["api", "-X", "POST", "repos/o/r/issues"],
        ["api", "--method=DELETE", "x"],
        ["api", "-XPATCH", "x"],
    )
    for args in denied:
        assert _guard(tmp_path, "echo ran", "gh", *args).returncode == 126, args
    assert _guard(tmp_path, "echo ran", "gh", "pr", "view", "1").stdout == "ran\n"
    assert (
        _guard(
            tmp_path, "echo ran", "gh", "project", "list", block_project=True
        ).returncode
        == 126
    )
    assert _guard(tmp_path, "echo ran", "gh", "project", "list").stdout == "ran\n"


def test_external_pytest_watchdog_retains_active_test_diagnostics(
    monkeypatch, settings, tmp_path
):
    """Core b998e0b (#422) with d0aed3e (#442): Codex gets the same progress
    path and snapshot; the monotonic clock is frozen so the fake timer's
    one-second interval is exact on every Python."""
    import pathlib
    import signal

    from tests.conftest import FakePopen

    ticks = iter((10.0, 20.0, 21.0))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks, 21.0))

    class GateTimer:
        def __init__(self, interval, function):
            self.interval, self.function = interval, function

        def start(self):
            if self.interval == 1:
                self.function()

        def cancel(self):
            pass

    monkeypatch.setattr(runtime.threading, "Timer", GateTimer)
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/mock/codex")
    killed = []
    monkeypatch.setattr(runtime.os, "killpg", lambda *a: killed.append(a))

    def popen(_cmd, **kwargs):
        progress = pathlib.Path(kwargs["env"]["AUTOP_PYTEST_PROGRESS_PATH"])
        assert progress.parent.name.startswith("autop-codex-")
        progress.write_text("tests/test_hang.py::test_stops\n")
        return FakePopen(
            stdout='{"type":"item.started","item":{"type":"command_execution",'
            '"id":"pytest-1","command":"pytest -q"}}\n'
            "pytest still running: captured external diagnostic tail\n",
            returncode=-9,
        )

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    outcome = run_agent(
        tmp_path,
        "do it",
        settings=settings,
        provider="codex",
        max_turns=10,
        model="gpt-5.6-terra",
        env={"PATH": "/usr/bin"},
        timeout_seconds=3600,
        test_gate_timeout_seconds=1,
    )

    assert outcome.subtype == "gate_timeout"
    assert outcome.gate_elapsed_seconds == 1
    assert outcome.pytest_test == "tests/test_hang.py::test_stops"
    assert "captured external diagnostic tail" in outcome.stdout_tail
    assert killed == [(4242, signal.SIGKILL)]


def test_an_external_repair_run_can_keep_its_success_dump(
    monkeypatch, claude_popen, settings, tmp_path
):
    """Core 23baf41 (#423) for the non-Claude runtimes: the flag keeps the
    full stream locally even when the process succeeded."""
    outcome, _ = _external(
        monkeypatch,
        claude_popen,
        settings,
        tmp_path,
        "codex",
        CODEX_STREAM,
        capture_run_dump=True,
    )
    assert outcome.ok and outcome.dump
    assert "All done." in (settings.runs_dir / outcome.dump).read_text()
    outcome, _ = _external(
        monkeypatch, claude_popen, settings, tmp_path, "codex", CODEX_STREAM
    )
    assert outcome.dump == ""


def test_a_codex_401_stream_is_a_provider_auth_fault(
    monkeypatch, claude_popen, settings, tmp_path
):
    # spec 029 US3: Codex's reconnects end in a 401 error event; the run is a
    # login fault naming the runtime, not a generic execution error.
    from autop_runner.executor.routing import AgentConfig, FlowRoute, run_flow_agent

    stream = (
        json.dumps({"type": "thread.started", "thread_id": "t-1"})
        + "\n"
        + json.dumps(
            {
                "type": "error",
                "message": "unexpected status 401 Unauthorized: Missing bearer "
                "or basic authentication in header",
            }
        )
        + "\n"
        + json.dumps({"type": "turn.failed", "error": {"message": "401 Unauthorized"}})
        + "\n"
    )
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/bin/codex")
    claude_popen(stdout=stream, returncode=1)
    route = FlowRoute("pr_review", full=AgentConfig(provider="codex", model="m"))
    outcome = run_flow_agent(
        route, tmp_path, "review", settings=settings, env={"PATH": "/usr/bin"}
    )
    assert not outcome.ok
    assert outcome.subtype == "provider_auth_fault"
    assert outcome.provider == "codex"
    assert "401 Unauthorized" in outcome.terminal_reason
    assert "\n" not in outcome.terminal_reason
    assert outcome.headline().startswith("Provider login refused (codex): ")


def test_a_codex_flagged_turn_stream_is_a_provider_refusal(
    monkeypatch, claude_popen, settings, tmp_path
):
    from autop_runner.executor.routing import AgentConfig, FlowRoute, run_flow_agent

    message = (
        "This content was flagged for possible cybersecurity risk. "
        "Please revise the request."
    )
    stream = (
        json.dumps({"type": "thread.started", "thread_id": "t-1"})
        + "\n"
        + json.dumps({"type": "error", "message": message})
        + "\n"
        + json.dumps({"type": "turn.failed", "error": {"message": message}})
        + "\n"
    )
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: "/bin/codex")
    claude_popen(stdout=stream, returncode=1)
    route = FlowRoute("pr_review", full=AgentConfig(provider="codex", model="m"))

    outcome = run_flow_agent(
        route, tmp_path, "review", settings=settings, env={"PATH": "/usr/bin"}
    )

    assert outcome.subtype == "provider_refusal"
    assert outcome.provider == "codex"
    assert outcome.result == "provider refused the request as a content-safety risk"
    assert outcome.errors == ()
    assert (
        outcome.headline() == "Provider refused the request as a content-safety risk."
    )


def test_an_earlier_codex_flag_does_not_override_a_message_less_terminal_failure(
    monkeypatch, claude_popen, settings, tmp_path
):
    from autop_runner.executor.routing import AgentConfig, FlowRoute, run_flow_agent

    stream = (
        json.dumps({"type": "thread.started", "thread_id": "t-1"})
        + "\n"
        + json.dumps(
            {
                "type": "error",
                "message": (
                    "This content was flagged for possible cybersecurity risk. "
                    "Please revise the request."
                ),
            }
        )
        + "\n"
        + json.dumps({"type": "turn.failed"})
        + "\n"
    )
    monkeypatch.setattr(
        runtime_prep,
        "resolve_agent_bin",
        lambda _settings, provider, _env: f"/bin/{provider}",
    )
    claude_popen(stdout=stream, returncode=1)
    popen = runtime.subprocess.Popen
    calls = []

    def record_popen(cmd, **kwargs):
        calls.append(cmd)
        return popen(cmd, **kwargs)

    monkeypatch.setattr(runtime.subprocess, "Popen", record_popen)
    route = FlowRoute(
        "pr_review",
        full=AgentConfig(provider="codex", model="m"),
        fallbacks=(AgentConfig(provider="claude", model="opus"),),
    )

    outcome = run_flow_agent(
        route, tmp_path, "review", settings=settings, env={"PATH": "/usr/bin"}
    )

    assert outcome.subtype == "error_during_execution"
    assert outcome.terminal_reason == ""
    assert len(calls) == 1
