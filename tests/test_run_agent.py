"""run_agent: the core's run-outcome and prompt-transport tests, ported.

Source: example-org/autopilot-core@48839d0 tests/test_run_outcome.py (run_agent cases)
and tests/test_prompt_transport.py (Claude cases). Stream fixtures are the real
event shapes the core recorded (runs #120, #62, #63). Plane-side cases
(`_finish_run`, provider-circuit classification) move with those functions.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from autop_runner.executor import runtime, telemetry
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from autop_runner.executor.phase_watchdog import ShellPhaseWatchdog
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.telemetry import ListSink
from autop_runner.executor.transport import PytestGateWatchdog
from autop_runner.tools import tool_output
from autop_runner.tools.verification_guard import launch_path

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


_MAX_TURNS_EVENT = (
    '{"type":"system","subtype":"vcs_state_changed","kind":"push",'
    '"cwd":"/w","uuid":"u1","session_id":"s1"}\n'
    '{"type":"system","subtype":"code_change_published","provider":"github",'
    '"url":"https://github.com/example-user/shop-admin/pull/63",'
    '"repo":"example-user/shop-admin","identifier":"63","uuid":"u2","session_id":"s1"}\n'
    '{"is_error":true,"num_turns":51,"subtype":"error_max_turns",'
    '"errors":["Reached maximum number of turns (50)"],"type":"result",'
    '"duration_ms":583085,"total_cost_usd":3.52}\n'
)
_SUCCESS_EVENT = '{"type":"result","subtype":"success","result":"done"}\n'
_RATE_LIMIT_EVENT = (
    '{"type":"rate_limit_event","rate_limit_info":'
    '{"status":"rejected","resetsAt":1786100000}}\n'
    '{"type":"result","subtype":"success","is_error":false,'
    '"terminal_reason":"api_error","result":"weekly limit reached"}\n'
)
_ALLOWED_RATE_LIMIT_EVENT = (
    '{"type":"rate_limit_event","rate_limit_info":'
    '{"status":"allowed","resetsAt":1786100000}}\n'
    '{"type":"result","subtype":"success","is_error":false,'
    '"terminal_reason":"api_error","result":"generic API failure"}\n'
)
_PUSH_THEN_HANG_EVENT = (
    '{"type":"system","subtype":"vcs_state_changed","kind":"push",'
    '"cwd":"/w","uuid":"u1","session_id":"s1"}\n'
)
ENV = {"PATH": "/usr/bin"}


@pytest.mark.parametrize("tracked", [True, False])
def test_claude_keeps_shells_attached_within_the_existing_job_budget(
    claude_popen, settings, tmp_path, tracked
):
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    env = {
        **ENV,
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0",
        "BASH_DEFAULT_TIMEOUT_MS": "1",
        "BASH_MAX_TIMEOUT_MS": "1",
    }
    outcome = run(
        settings,
        tmp_path,
        env=env,
        timeout_seconds=7200,
        sink=ListSink() if tracked else None,
        evidence_key="foreground",
    )
    assert outcome.ok
    assert spawned["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert spawned["env"]["BASH_DEFAULT_TIMEOUT_MS"] == "7200000"
    assert spawned["env"]["BASH_MAX_TIMEOUT_MS"] == "7200000"
    assert "foreground" in runtime.TOOL_OUTPUT_INSTRUCTION


@pytest.mark.parametrize(
    ("stall", "budget", "expected"),
    [(300, 3600, 240), (300, 100, 100), (90, 3600, 45), (1, 3600, 1)],
)
def test_review_commands_stop_before_the_stall_window(
    claude_popen, tmp_path, stall, budget, expected
):
    """R048 (shop-web#344): a reviewer's silent `find ~` outlived the 300 s
    shell-phase window, whose kill failed the whole review. Claude now stops
    the one command first and the reviewer carries on."""
    from autop_runner.executor.settings import RuntimeSettings

    settings = RuntimeSettings(
        state_dir=tmp_path / "state", phase_stall_timeout_seconds=stall
    )
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    outcome = run(
        settings,
        tmp_path,
        env=dict(ENV),
        timeout_seconds=budget,
        sink=ListSink(),
        evidence_key="review",
        review_only=True,
    )
    assert outcome.ok
    assert runtime.review_command_timeout_seconds(settings, budget) == expected
    assert spawned["env"]["BASH_DEFAULT_TIMEOUT_MS"] == str(expected * 1000)
    assert spawned["env"]["BASH_MAX_TIMEOUT_MS"] == str(expected * 1000)
    assert expected < stall or stall == 1


def test_untracked_review_still_gets_the_review_guard(claude_popen, settings, tmp_path):
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    run(settings, tmp_path, env=dict(ENV), review_only=True)
    cmd = spawned["cmd"]
    hooks = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]
    assert [h["hooks"][0]["command"] for h in hooks["PreToolUse"]][-1].endswith(
        "review_bash_guard.py"
    )


def run(settings, tmp_path, **kw):
    kw.setdefault("max_turns", 10)
    kw.setdefault("model", "opus")
    kw.setdefault("env", dict(ENV))
    prompt = kw.pop("prompt", "x")
    return run_agent(tmp_path, prompt, settings=settings, **kw)


def test_agent_removing_checkout_marker_is_refused(
    claude_popen, settings, tmp_path, monkeypatch
):
    claude_popen(stdout=_SUCCESS_EVENT)
    popen = runtime.subprocess.Popen

    def remove_marker(*args, **kwargs):
        shutil.rmtree(tmp_path / ".git")
        return popen(*args, **kwargs)

    monkeypatch.setattr(runtime.subprocess, "Popen", remove_marker)
    outcome = run(settings, tmp_path)
    assert not outcome.ok
    assert outcome.subtype == "unsafe_repository_configuration"
    assert outcome.result == "unsafe repository configuration: inspection failed"


def test_non_repository_analyst_scratch_keeps_its_outcome(
    claude_popen, settings, tmp_path
):
    shutil.rmtree(tmp_path / ".git")
    claude_popen(stdout=_SUCCESS_EVENT)
    assert run(settings, tmp_path, extra_args=["--tools", ""]).ok
    # Scratch is not a safe repository: runner Git must still refuse it.
    from autop_runner import gitenv
    from autop_runner.executor import gitops

    with pytest.raises(gitenv.UnsafeRepositoryConfig, match="inspection failed"):
        gitops.sh(["git", "fetch", "origin"], cwd=str(tmp_path))


class _ImmediateTimer:
    """Runs its callback synchronously from start(): deterministic timeouts."""

    def __init__(self, interval, function):
        self._function = function

    def start(self):
        self._function()

    def cancel(self):
        pass


# ── outcome contract ─────────────────────────────────────────────────────────


def test_outcome_unpacks_as_two_tuple(claude_popen, settings, tmp_path):
    claude_popen(stdout=_SUCCESS_EVENT)
    ok, result = run(settings, tmp_path)
    assert ok is True and result == "done"


def test_unsafe_repository_config_has_fixed_failure_outcome(
    monkeypatch, settings, tmp_path
):
    from autop_runner.executor import external

    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".git" / "config").write_text('[protocol "ext"]\n\tallow = always\n')
    monkeypatch.setattr(
        external,
        "run_external_agent",
        lambda *args, **kwargs: RunOutcome(True, "done"),
    )

    outcome = run(settings, tmp_path, provider="codex")

    assert not outcome.ok
    assert outcome.subtype == "unsafe_repository_configuration"
    assert outcome.result == "unsafe repository configuration: protocol.ext.allow"


def test_max_turns_is_exhausted_not_plain_failure(claude_popen, settings, tmp_path):
    claude_popen(stdout=_MAX_TURNS_EVENT)
    outcome = run(settings, tmp_path, max_turns=50)
    assert outcome.ok is False
    assert outcome.exhausted is True
    assert outcome.turns == 51


def test_exhausted_run_reports_what_it_landed(claude_popen, settings, tmp_path):
    claude_popen(stdout=_MAX_TURNS_EVENT)
    outcome = run(settings, tmp_path, max_turns=50)
    assert outcome.pushed is True
    assert outcome.pr == "63"


def test_run_resolves_the_authoritative_target_at_the_moment_of_each_push(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout=_MAX_TURNS_EVENT)
    resolved = []
    outcome = run(
        settings,
        tmp_path,
        max_turns=50,
        pushed_sha_resolver=lambda: resolved.append("push-event") or "pushed-sha",
    )
    assert resolved == ["push-event"]
    assert outcome.pushed_sha == "pushed-sha"


def test_push_event_carries_unverified_publication_evidence(
    claude_popen, settings, tmp_path
):
    proof = PublicationVerification(
        "unpublished_work",
        "feat/issue-377",
        pre_run_sha="a" * 40,
        expected_sha="b" * 40,
        observed_sha="a" * 40,
        pr_state="absent",
        worktree=str(tmp_path),
    )
    claude_popen(stdout=_MAX_TURNS_EVENT)
    outcome = run(settings, tmp_path, max_turns=50, publication_verifier=lambda: proof)
    assert outcome.pushed is True
    assert outcome.pushed_sha == ""
    assert outcome.publication_branch == "feat/issue-377"
    assert outcome.publication_expected_sha == "b" * 40
    assert outcome.publication_observed_sha == "a" * 40
    assert outcome.publication_pr_state == "absent"
    assert outcome.publication_verifier_attempted is True


def test_unverified_push_resumes_the_same_session_with_remaining_turns(
    monkeypatch, settings, tmp_path
):
    class Stdin(io.BytesIO):
        def close(self):
            self.closed_by_agent = True

    class Process:
        def __init__(self, stdout):
            self.stdout = io.StringIO(stdout)
            self.stderr = io.StringIO("")
            self.stdin = Stdin()
            self.returncode = 0
            self.pid = 4242
            self.killed = False

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.killed = True

    first = (
        '{"type":"system","subtype":"init","session_id":"session-377"}\n'
        '{"type":"assistant","message":{"id":"turn-1","usage":{"input_tokens":1}}}\n'
        '{"type":"system","subtype":"vcs_state_changed","kind":"push",'
        '"session_id":"session-377"}\n'
        '{"type":"result","subtype":"success","result":"ignored"}\n'
    )
    second = (
        '{"type":"system","subtype":"vcs_state_changed","kind":"push",'
        '"session_id":"session-377"}\n'
        '{"type":"result","subtype":"success","result":"published","num_turns":1}\n'
    )
    processes, commands = [], []

    def fake_popen(command, **kwargs):
        process = Process(first if not processes else second)
        processes.append(process)
        commands.append(command)
        return process

    proofs = iter(
        (
            PublicationVerification(
                "unpublished_work",
                "feat/issue-377",
                pre_run_sha="a" * 40,
                expected_sha="b" * 40,
                observed_sha="a" * 40,
                remote_branch_state="present",
                worktree=str(tmp_path),
            ),
            PublicationVerification(
                "published",
                "feat/issue-377",
                pre_run_sha="a" * 40,
                expected_sha="b" * 40,
                observed_sha="b" * 40,
                remote_branch_state="present",
                worktree=str(tmp_path),
            ),
        )
    )
    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
    outcome = run(
        settings,
        tmp_path,
        prompt="implement it",
        max_turns=3,
        publication_verifier=lambda: next(proofs),
    )
    assert outcome.ok is True
    assert processes[0].killed is True
    assert commands[1][commands[1].index("--max-turns") + 1] == "2"
    assert commands[1][commands[1].index("--resume") + 1] == "session-377"
    assert b"correctable publication error" in processes[1].stdin.getvalue()
    assert b"unpublished_work:" in processes[1].stdin.getvalue()


def test_push_event_retains_a_verifier_fault_for_terminal_recheck(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout=_MAX_TURNS_EVENT)
    outcome = run(
        settings,
        tmp_path,
        max_turns=50,
        pushed_sha_resolver=lambda: "b" * 40,
        publication_verifier=lambda: (_ for _ in ()).throw(RuntimeError("unavailable")),
    )
    assert outcome.pushed_sha == ""
    assert outcome.publication_branch == ""
    assert outcome.publication_verifier_attempted is True


def test_success_is_not_exhausted(claude_popen, settings, tmp_path):
    claude_popen(stdout=_SUCCESS_EVENT)
    outcome = run(settings, tmp_path)
    assert outcome.exhausted is False
    assert outcome.pushed is False and outcome.pr == ""


def test_claude_spawn_exports_the_wall_clock_deadline(
    monkeypatch, claude_popen, settings, tmp_path
):
    monkeypatch.setattr(runtime.time, "time", lambda: 1_000.9)
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    run(settings, tmp_path, timeout_seconds=30)
    assert spawned["env"]["AUTOP_RUN_DEADLINE"] == "1030"


def test_timeout_records_the_actual_budget_and_last_runtime_state():
    outcome = RunOutcome(
        False,
        "timeout",
        subtype="timeout",
        timeout_seconds=7200,
        last_state="assistant",
    )
    assert (
        outcome.headline()
        == "Wall-clock timeout after 7200s — the run was killed. Last state: assistant"
    )
    wire = outcome.to_wire(cap=140)
    assert wire["timeout_seconds"] == 7200 and wire["last_state"] == "assistant"


def test_run_outcome_reads_provider_retry_at_from_trusted_runtime_event(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout=_RATE_LIMIT_EVENT, returncode=1)
    assert run(settings, tmp_path).provider_retry_at == 1786100000


def test_weekly_quota_error_with_success_subtype_has_a_failure_headline(
    claude_popen, settings, tmp_path
):
    from autop_runner.executor.routing import provider_exhaustion_reason

    stream = (
        json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "rejected",
                    "resetsAt": 1792162800,
                    "rateLimitType": "seven_day",
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "terminal_reason": "api_error",
                "api_error_status": 429,
                "api_error": "usage_limit_reached",
                "result": "You've hit your weekly limit",
                "num_turns": 1,
            }
        )
        + "\n"
    )
    claude_popen(stdout=stream, returncode=1)
    outcome = run(settings, tmp_path)
    assert not outcome.ok
    assert provider_exhaustion_reason(outcome) == "rate_limit"
    assert outcome.to_wire()["provider_retry_at"] == 1792162800
    assert outcome.headline() == "Provider rate limit reached; waiting for quota reset."


def test_failed_success_subtype_never_claims_success():
    outcome = RunOutcome(False, "", subtype="success", returncode=1)
    assert outcome.headline() == "Agent failed (exit code 1; terminal subtype success)."


def test_allowed_rate_limit_timestamp_is_not_exhaustion(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout=_ALLOWED_RATE_LIMIT_EVENT, returncode=1)
    assert run(settings, tmp_path).provider_retry_at is None


def test_failed_event_accepts_retry_timestamp_from_nested_error():
    event = {"type": "turn.failed", "error": {"retry_at": 1786100001}}
    assert telemetry.runtime_provider_retry_at(event) == 1786100001


def test_nested_error_inherits_rejected_status_from_parent_event():
    event = {"type": "error", "status": "rejected", "error": {"retry_at": 1786100002}}
    assert telemetry.runtime_provider_retry_at(event) == 1786100002


def test_failed_result_accepts_result_local_retry_timestamp():
    markers = (
        {"is_error": True},
        {"subtype": "error_during_execution"},
        {"terminal_reason": "api_error"},
    )
    for offset, marker in enumerate(markers):
        event = {"type": "result", "provider_retry_at": 1786100010 + offset, **marker}
        assert telemetry.runtime_provider_retry_at(event) == 1786100010 + offset


def test_explicitly_allowed_failed_result_does_not_accept_retry_timestamp():
    event = {
        "type": "result",
        "status": "allowed",
        "is_error": True,
        "provider_retry_at": 1786100020,
    }
    assert telemetry.runtime_provider_retry_at(event) is None


def test_provider_retry_timestamp_must_be_finite_and_positive():
    for value in (None, 0, -1, float("nan"), float("inf"), "not-a-number"):
        assert telemetry.valid_provider_retry_at(value) is None
    assert telemetry.valid_provider_retry_at("1786100000") == 1786100000


def test_spawn_failure_is_a_run_outcome(monkeypatch, settings, tmp_path):
    def fake_popen(cmd, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
    outcome = run(settings, tmp_path)
    ok, result = outcome
    assert ok is False and "spawn failed" in result
    assert outcome.subtype == "spawn_failed"
    assert outcome.pushed is False and outcome.pr == ""


def test_timeout_is_a_run_outcome(monkeypatch, claude_popen, settings, tmp_path):
    monkeypatch.setattr(runtime.threading, "Timer", _ImmediateTimer)
    claude_popen(
        stdout="Reading additional input from stdin...\n",
        stderr="Reading additional input from stdin...",
        returncode=-15,
    )
    outcome = run(settings, tmp_path)
    ok, result = outcome
    assert ok is False and result == "timeout"
    assert outcome.subtype == "timeout"
    assert (settings.runs_dir / outcome.dump).exists()  # postmortem stays local


def test_timeout_carries_receiver_measured_elapsed_time(
    monkeypatch, claude_popen, settings, tmp_path
):
    monkeypatch.setattr(runtime.threading, "Timer", _ImmediateTimer)
    ticks = iter((100.2, 3700.2))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks))
    claude_popen(stdout=_SUCCESS_EVENT)
    assert run(settings, tmp_path).elapsed_seconds == 3600


def test_timeout_reports_what_it_landed(monkeypatch, claude_popen, settings, tmp_path):
    monkeypatch.setattr(runtime.threading, "Timer", _ImmediateTimer)
    claude_popen(stdout=_PUSH_THEN_HANG_EVENT)
    outcome = run(settings, tmp_path)
    assert outcome.subtype == "timeout"
    assert outcome.pushed is True and outcome.pr == ""


def test_active_pytest_gate_gets_its_own_timeout(
    monkeypatch, claude_popen, settings, tmp_path
):
    class GateTimer:
        def __init__(self, interval, function):
            self.interval, self.function = interval, function

        def start(self):
            if self.interval == 1:
                self.function()

        def cancel(self):
            pass

    monkeypatch.setattr(runtime.threading, "Timer", GateTimer)
    # Core d0aed3e (#442): the fake timer fires only for an exactly one-second
    # interval, which is derived from monotonic subtraction; freeze the run
    # start, the pytest tool start and the fire so it is exact by construction.
    ticks = iter((10.0, 20.0, 21.0))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks, 21.0))
    killed = []
    monkeypatch.setattr(
        runtime.os, "killpg", lambda pgid, sig: killed.append((pgid, sig))
    )
    spawned = claude_popen(
        stdout=(
            '{"type":"assistant","message":{"content":[{"type":"tool_use",'
            '"id":"pytest-1","name":"Bash","input":{"command":"pytest -q"}}]}}\n'
            "Reading additional input from stdin...\n"
        ),
        stderr="Reading additional input from stdin...",
        returncode=-15,
    )
    outcome = run(settings, tmp_path, timeout_seconds=3600, test_gate_timeout_seconds=1)
    assert outcome.subtype == "gate_timeout"
    assert outcome.last_gate == "pytest"
    assert outcome.timeout_seconds == 3600
    assert outcome.gate_elapsed_seconds == 1
    assert spawned["start_new_session"] is True
    assert killed == [(4242, signal.SIGKILL)]


class _GateTimer:
    """Fires only the exact one-second pytest gate interval."""

    def __init__(self, interval, function):
        self.interval, self.function = interval, function

    def start(self):
        if self.interval == 1:
            self.function()

    def cancel(self):
        pass


_PYTEST_TOOL = (
    '{"type":"assistant","message":{"content":[{"type":"tool_use",'
    '"id":"pytest-1","name":"Bash","input":{"command":"pytest -q"}}]}}\n'
)


_TREE_CHILD = r"""
import os
import pathlib
import subprocess
import sys
import time

detached = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
)
pathlib.Path(sys.argv[1]).write_text(f"{os.getpid()} {detached.pid}")
time.sleep(60)
"""

_TREE_ROOT = r"""
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[1]])
time.sleep(60)
"""


def _gate_process_tree(tmp_path):
    pids = tmp_path / "gate-pids"
    root = subprocess.Popen(
        [sys.executable, "-c", _TREE_ROOT, str(pids), _TREE_CHILD],
        start_new_session=True,
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pids.exists():
        time.sleep(0.01)
    assert pids.exists(), "gate descendants did not start"
    child, detached = map(int, pids.read_text().split())
    return root, (child, detached)


def _running(pid):
    result = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and not result.stdout.lstrip().startswith("Z")


def _await_stopped(pids):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(_running(pid) for pid in pids):
        time.sleep(0.01)
    assert not any(_running(pid) for pid in pids)


def _stop_process(proc):
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)


def _force_stop(pids):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_gate_timeout_kills_detached_descendants_but_not_unrelated_process(tmp_path):
    root, descendants = _gate_process_tree(tmp_path)
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        watchdog = PytestGateWatchdog(
            root,
            started_at=time.monotonic(),
            timeout_seconds=60,
            gate_timeout_seconds=1,
        )
        watchdog._timers["pytest-1"] = object()
        watchdog._started["pytest-1"] = time.monotonic()

        watchdog._fire("pytest-1", watchdog._started["pytest-1"])
        root.wait(timeout=5)
        _await_stopped(descendants)

        assert unrelated.poll() is None
    finally:
        _force_stop(descendants)
        _stop_process(root)
        _stop_process(unrelated)


def test_silent_gate_stall_kills_detached_descendants_but_not_unrelated_process(
    tmp_path,
):
    root, descendants = _gate_process_tree(tmp_path)
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    watchdog = ShellPhaseWatchdog(root, idle_timeout_seconds=300)
    try:
        watchdog.start("pytest-1", "autop-tool-output pytest -v")
        watchdog._fire("pytest-1", watchdog._generations["pytest-1"])
        root.wait(timeout=5)
        watchdog.cancel()
        _await_stopped(descendants)

        assert watchdog.timed_out.is_set()
        assert unrelated.poll() is None
    finally:
        watchdog.cancel()
        _force_stop(descendants)
        _stop_process(root)
        _stop_process(unrelated)


def test_pytest_gate_timeout_names_the_active_test(monkeypatch, settings, tmp_path):
    """Core b998e0b (#422): the child gets a private progress path; at the kill
    the watchdog reads the last started node id (redacted, bounded). The
    stream tail is kept for the local run log only."""
    from tests.conftest import FakePopen

    secret = "ghp_" + "p" * 36
    seen = {}

    class GateTimer(_GateTimer):
        def start(self):
            if self.interval == 1:
                seen["write_progress"]()
                self.function()

    monkeypatch.setattr(runtime.threading, "Timer", GateTimer)
    ticks = iter((10.0, 20.0, 21.0))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks, 21.0))
    monkeypatch.setattr(runtime.os, "killpg", lambda *a: None)

    def popen(cmd, **kwargs):
        progress = pathlib.Path(kwargs["env"]["AUTOP_PYTEST_PROGRESS_PATH"])
        seen["progress"] = progress
        progress.write_text(f"tests/test_hang.py::test_stops[{secret}]\n")
        output_dir = pathlib.Path(kwargs["env"]["AUTOP_TOOL_OUTPUT_DIR"])
        launch_path(output_dir, "pytest-1").touch()

        def write_progress():
            marker = tool_output.progress_path(output_dir, ["pytest", "-v"])
            marker.write_text("222:100")
            tool_output.progress_output_path(marker, "222:100").write_text(
                "tests/test_first.py::test_fails FAILED\n"
                f"token={secret}\n"
                f"tests/test_hang.py::test_stops[{secret}]"
            )

        seen["write_progress"] = write_progress
        wrapped_tool = _PYTEST_TOOL.replace(
            '"command":"pytest -q"',
            '"command":"autop-tool-output pytest -v"',
        )
        return FakePopen(
            stdout=wrapped_tool + "pytest still running: captured diagnostic tail\n",
            returncode=-9,
        )

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    outcome = run(
        settings,
        tmp_path,
        timeout_seconds=3600,
        test_gate_timeout_seconds=1,
        sink=ListSink(),
        evidence_key="gate-timeout",
    )

    assert outcome.subtype == "gate_timeout"
    assert outcome.pytest_test == "tests/test_hang.py::test_stops[[REDACTED]]"
    assert "captured diagnostic tail" in outcome.stdout_tail
    assert outcome.phase_stall_seconds >= 1
    assert "tests/test_first.py::test_fails FAILED" in outcome.phase_stall_output
    assert secret not in outcome.phase_stall_output
    assert "Last output:" in outcome.headline()
    assert seen["progress"].parent.name.startswith("autop-deps-")
    assert not seen["progress"].exists()  # the private dir is removed after
    wire = outcome.to_wire(cap=10)
    assert wire["pytest_test"] == "tests/test_hang.py::test_stops[[REDACTED]]"
    assert "stdout_tail" not in wire and secret not in repr(wire)


def test_pytest_gate_timeout_kills_even_if_the_progress_read_fails(monkeypatch):
    """An agent-written progress file cannot prevent the timeout kill."""
    from types import SimpleNamespace

    from autop_runner.executor import transport

    watchdog = transport.PytestGateWatchdog(
        SimpleNamespace(pid=4242),
        started_at=0,
        timeout_seconds=3600,
        gate_timeout_seconds=1,
        progress_path=pathlib.Path("/nonexistent"),
    )
    watchdog._timers["pytest-1"] = object()
    watchdog._started["pytest-1"] = 0
    killed = []
    monkeypatch.setattr(transport.os, "killpg", lambda *a: killed.append(a))

    def broken(*_a):
        raise ValueError("malformed agent diagnostic")

    monkeypatch.setattr(transport, "bounded_diagnostic", broken)
    watchdog._fire("pytest-1", 0)
    watchdog.cancel()  # returns: the snapshot completed (empty)

    assert watchdog.timed_out.is_set()
    assert killed == [(4242, signal.SIGKILL)]
    assert watchdog.pytest_test == ""


def test_pytest_gate_timeout_waits_for_the_progress_snapshot(
    monkeypatch, settings, tmp_path
):
    """Process EOF cannot overtake the timer's active-test diagnostic."""
    from autop_runner.executor import transport
    from tests.conftest import FakePopen

    progress_started = threading.Event()
    release = threading.Event()

    def delayed_progress(_path):
        progress_started.set()
        assert release.wait(timeout=2)
        return "tests/test_hang.py::test_stops"

    monkeypatch.setattr(transport, "pytest_progress", delayed_progress)

    class ThreadedGateTimer(_GateTimer):
        def start(self):
            if self.interval == 1:
                threading.Thread(target=self.function, daemon=True).start()
                assert progress_started.wait(timeout=1)

    monkeypatch.setattr(runtime.threading, "Timer", ThreadedGateTimer)
    ticks = iter((10.0, 20.0, 21.0))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks, 21.0))
    monkeypatch.setattr(runtime.os, "killpg", lambda *a: None)
    monkeypatch.setattr(
        runtime.subprocess,
        "Popen",
        lambda *a, **k: FakePopen(stdout=_PYTEST_TOOL, returncode=-9),
    )
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            run(settings, tmp_path, timeout_seconds=3600, test_gate_timeout_seconds=1)
        )
    )
    worker.start()
    assert progress_started.wait(timeout=1)
    worker.join(timeout=0.05)
    assert worker.is_alive()  # the run waits for the snapshot
    release.set()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert result[0].subtype == "gate_timeout"
    assert result[0].pytest_test == "tests/test_hang.py::test_stops"


def test_pytest_progress_rejects_a_fifo_without_blocking(tmp_path):
    """A child-controlled FIFO cannot strand the watchdog after its kill."""
    import os

    from autop_runner.executor import transport

    progress = tmp_path / "pytest-progress"
    os.mkfifo(progress)
    result = []
    reader = threading.Thread(
        target=lambda: result.append(transport.pytest_progress(progress)),
        daemon=True,
    )
    reader.start()
    reader.join(timeout=1)
    assert not reader.is_alive()
    assert result == [""]


def test_pytest_progress_reads_a_bounded_id_and_refuses_a_symlink(tmp_path):
    from autop_runner.executor import transport

    progress = tmp_path / "pytest-progress"
    progress.write_text("t::" + "x" * 900)
    assert len(transport.pytest_progress(progress)) == 501  # 500 + ellipsis
    link = tmp_path / "link"
    link.symlink_to(progress)
    assert transport.pytest_progress(link) == ""
    assert transport.pytest_progress(None) == ""


# ── prompt transport (Claude) ────────────────────────────────────────────────


def test_claude_delivers_utf8_prompt_on_closed_stdin_not_argv(
    claude_popen, settings, tmp_path
):
    prompt = "Implement the issue — naïve café ✓\n" + "x" * 300_000
    spawned = claude_popen()
    run(settings, tmp_path, prompt=prompt)
    assert prompt not in spawned["cmd"]
    assert spawned["stdin_payload"] == prompt.encode("utf-8")
    assert spawned["stdin_closed"] is True
    assert spawned["cmd"][:2] == [settings.claude_bin, "-p"]


def test_claude_pre_review_effort_max_argv(claude_popen, settings, tmp_path):
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    outcome = run(
        settings,
        tmp_path,
        effort="max",
        thinking_tokens=32_000,
        env={**ENV, "MAX_THINKING_TOKENS": "inherited"},
        flow="pre_review",
    )

    assert outcome.ok
    effort = spawned["cmd"].index("--effort")
    assert spawned["cmd"][effort : effort + 2] == ["--effort", "max"]
    assert "MAX_THINKING_TOKENS" not in spawned["env"]


def test_pr_review_claude_argv_has_no_effort(claude_popen, settings, tmp_path):
    spawned = claude_popen(stdout=_SUCCESS_EVENT)
    outcome = run(
        settings,
        tmp_path,
        thinking_tokens=32_000,
        flow="pr_review",
    )

    assert outcome.ok
    assert "--effort" not in spawned["cmd"]
    assert spawned["env"]["MAX_THINKING_TOKENS"] == "32000"


def test_claude_waits_for_its_session_registration_before_starting(
    registered_session_popen, settings, tmp_path
):
    spawned = registered_session_popen(runtime, stdout=_SUCCESS_EVENT)

    outcome = run(settings, tmp_path)

    assert outcome.ok
    assert spawned["registered_before_release"] is True
    assert spawned["released"] is True
    assert spawned["forgotten"] is True
    assert spawned["cmd"][5:7] == [settings.claude_bin, "-p"]


def test_legacy_argv_escape_hatch_restores_prompt_and_devnull(
    claude_popen, settings, tmp_path
):
    import dataclasses
    import subprocess

    spawned = claude_popen()
    legacy = dataclasses.replace(settings, prompt_transport="argv")
    run(legacy, tmp_path, prompt="the prompt")
    assert spawned["cmd"][2] == "the prompt"
    assert spawned["stdin"] is subprocess.DEVNULL


@pytest.mark.parametrize("prompt", ["", "   \n"])
def test_empty_prompt_is_refused_before_spawn(claude_popen, settings, tmp_path, prompt):
    spawned = claude_popen()
    outcome = run(settings, tmp_path, prompt=prompt)
    assert outcome.subtype == "spawn_failed" and "cmd" not in spawned


def test_sigterm_while_reading_stdin_is_a_timed_invocation_fault(
    claude_popen, settings, tmp_path
):
    claude_popen(
        stdout="", stderr="Error: Reading additional input from stdin", returncode=-15
    )
    outcome = run(settings, tmp_path)
    assert outcome.subtype == "invocation_fault"
    assert outcome.returncode == -15


def test_failed_run_never_persists_prompt_outside_the_child(
    claude_popen, settings, tmp_path
):
    secret_prompt = "PROMPT-CANARY-do-not-persist"
    claude_popen(stdout="garbage\n", returncode=1)
    outcome = run(settings, tmp_path, prompt=secret_prompt)
    dump = (settings.runs_dir / outcome.dump).read_text()
    assert secret_prompt not in dump


# ── runner adaptations (D33, D34) ────────────────────────────────────────────


def test_non_native_backend_is_refused_without_reading_any_key(
    claude_popen, settings, tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-be-read")
    spawned = claude_popen()
    outcome = run(settings, tmp_path, backend="deepseek")
    assert outcome.subtype == "spawn_failed" and "not supported" in outcome.result
    assert "cmd" not in spawned


def test_provider_credentials_pass_through_untouched(claude_popen, settings, tmp_path):
    spawned = claude_popen()
    run(settings, tmp_path, env={"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "customer"})
    assert spawned["env"]["ANTHROPIC_API_KEY"] == "customer"


def test_guard_budget_env_reaches_only_the_guarded_claude_run(
    claude_popen, settings, tmp_path
):
    guard = {
        "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": "o/r#b",
        "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": "/g",
    }
    spawned = claude_popen()
    run(settings, tmp_path, env={**ENV, **guard})
    assert "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE" not in spawned["env"]
    spawned = claude_popen()
    run(
        settings,
        tmp_path,
        env={**ENV, **guard},
        pre_pr_review_guard=True,
        publish_guard=True,
    )
    assert spawned["env"]["AUTOP_PRE_PR_REVIEW_GUARD_SCOPE"] == "o/r#b"
    hooks = spawned["cmd"][spawned["cmd"].index("--settings") + 1]
    assert "publish_guard.sh" in hooks and "pre_pr_review_guard.sh" in hooks


def test_tracked_runs_stream_telemetry_and_get_the_tool_output_wrapper(
    claude_popen, settings, tmp_path
):
    stream = (
        '{"type":"system","subtype":"init","model":"opus","session_id":"s9"}\n'
        '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":5,'
        '"output_tokens":2},"content":[{"type":"tool_use","name":"Bash",'
        '"input":{"command":"ruff check ."}}]}}\n' + _SUCCESS_EVENT
    )
    spawned = claude_popen(stdout=stream)
    sink = ListSink()
    outcome = run(settings, tmp_path, sink=sink, evidence_key="job-1")
    merged = sink.merged()
    assert merged["model"] == "opus" and merged["session_id"] == "s9"
    # Per-message running totals stream live; the terminal result event's own
    # totals are authoritative and overwrite them (core semantics).
    assert any(u.get("input_tokens") == 5 for u in sink.updates)
    assert sink.lines == ["$ ruff check ."]
    assert outcome.last_gate == "ruff check"
    assert "--append-system-prompt" in spawned["cmd"]
    hooks = json.loads(spawned["cmd"][spawned["cmd"].index("--settings") + 1])["hooks"]
    assert "verification_guard.py" in hooks["PreToolUse"][0]["hooks"][0]["command"]
    assert "Stop" not in hooks
    assert any(
        (pathlib.Path(entry) / "autop-tool-output").exists()
        for entry in spawned["env"]["PATH"].split(":")
    )
    assert spawned["env"]["AUTOP_GUARD_LOG"].endswith(
        "/tool-output/job-1/guard-refusals.jsonl"
    )


_FOREGROUND_CONTRACT = (
    "in the foreground",
    "`run_in_background`",
    "never append `&`",
    "set the shell tool's own timeout within its supported",
    "Claude background tasks are disabled",
    "foreground shell timeout allows the runner's remaining job budget",
    "emits its bounded result only when the command exits",
    "actual completion and exit status",
    "Never poll the wrapper's output or evidence files",
    "words such as passed, failed or error",
    "Never add fake heartbeat",
    "do not pipe it",
)


@pytest.mark.parametrize("review_only", [False, True], ids=["tracked", "review"])
def test_tracked_and_review_runtime_prompts_require_foreground_completion(
    monkeypatch, claude_popen, settings, tmp_path, review_only
):
    spawned = claude_popen()
    run(
        settings,
        tmp_path,
        sink=ListSink(),
        evidence_key="job-1",
        review_only=review_only,
    )
    cmd = spawned["cmd"]
    instruction = cmd[cmd.index("--append-system-prompt") + 1]
    assert instruction == runtime.TOOL_OUTPUT_INSTRUCTION
    for phrase in _FOREGROUND_CONTRACT:
        assert phrase in instruction
    # The review keeps the existing verification hook and no publication hook;
    # a review adds its own Bash guard after it (R048).
    hooks = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]
    guards = [h["hooks"][0]["command"] for h in hooks["PreToolUse"]]
    assert [h["matcher"] for h in hooks["PreToolUse"]] == ["Bash"] * (
        2 if review_only else 1
    )
    assert "verification_guard.py" in guards[0]
    assert any("review_bash_guard.py" in g for g in guards) is review_only
    assert "Stop" not in hooks
    assert "publish_guard.sh" not in cmd[cmd.index("--settings") + 1]

    # Other runtimes receive the same contract ahead of their prompt.
    from autop_runner.executor import external

    seen = {}

    def fake_external(provider, cwd, prompt, **kwargs):
        seen.update(provider=provider, prompt=prompt)
        return RunOutcome(True, "done")

    monkeypatch.setattr(external, "run_external_agent", fake_external)
    run(
        settings,
        tmp_path,
        prompt="review this",
        provider="codex",
        sink=ListSink(),
        evidence_key="job-2",
        review_only=review_only,
    )
    assert seen["prompt"] == runtime.TOOL_OUTPUT_INSTRUCTION + "\n\nreview this"


def test_foreground_contract_keeps_deferred_completion_tools_denied(
    claude_popen, settings, tmp_path
):
    spawned = claude_popen()
    run(settings, tmp_path, sink=ListSink(), evidence_key="job-1")
    cmd = spawned["cmd"]
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    for tool in ("Monitor", "TaskOutput", "TaskStop", "TaskCreate", "ScheduleWakeup"):
        assert tool in denied
    assert denied == settings.disallowed_tools.split(",")
    assert "--allowedTools" not in cmd


def test_cancel_kills_the_process_group_and_reports_cancelled(
    monkeypatch, settings, tmp_path
):
    class SlowProcess:
        pid = 777
        returncode = -9

        def __init__(self):
            self.stderr = io.StringIO("")
            self.stdin = io.BytesIO()
            self._release = threading.Event()

        @property
        def stdout(self):
            self._release.wait(5)  # blocks until killed
            return io.StringIO("")

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self._release.set()

    process = SlowProcess()
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: process)
    killed = []

    def killpg(pid, sig):
        killed.append((pid, sig))
        process.kill()

    monkeypatch.setattr(runtime.os, "killpg", killpg)
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    outcome = run(settings, tmp_path, cancel=cancel)
    assert outcome.subtype == "cancelled"
    assert killed == [(777, signal.SIGKILL)]


# ── first stream event (core a7d0b2e, #470) ──────────────────────────────────


def test_run_agent_captures_first_stream_event_type(claude_popen, settings, tmp_path):
    """A launch diagnostic identifies the first protocol shape without data."""
    claude_popen(
        stdout=(
            '{"type":"system","subtype":"init"}\n'
            '{"type":"assistant","message":{"usage":{"input_tokens":1}}}\n'
        )
    )
    outcome = run(settings, tmp_path)
    assert outcome.subtype == "completion_missing"
    assert outcome.first_event_type == "system"
    assert outcome.last_event_type == "assistant"
    assert outcome.to_wire()["first_event_type"] == "system"


def test_a_non_json_first_line_is_a_malformed_first_event(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout="not json\n" + _SUCCESS_EVENT)
    assert run(settings, tmp_path).first_event_type == "malformed"


def test_run_agent_redacts_token_shaped_first_stream_event_type(
    claude_popen, settings, tmp_path
):
    """A protocol-shaped credential cannot enter startup diagnostics: the
    label is redacted before it is validated."""
    secret = "ghp_1234567890abcdef"
    claude_popen(
        stdout=(
            f'{{"type":"{secret}"}}\n'
            '{"type":"assistant","message":{"usage":{"input_tokens":1}}}\n'
        )
    )
    outcome = run(settings, tmp_path)
    assert outcome.first_event_type == "untyped"
    assert telemetry.stream_event_type({"type": secret}) == "untyped"
    assert telemetry.stream_event_type([]) == "malformed"
    assert telemetry.stream_event_type({"type": 3}) == "untyped"


def test_run_agent_can_capture_full_success_stream_for_later_classification(
    claude_popen, settings, tmp_path
):
    """Core 23baf41 (#423): a caller that classifies success later (the
    pre-review repair) must not be limited to the tail; the dump stays on
    this machine and a run without the flag still writes none."""
    early_evidence = "early repair evidence that must survive"
    stream = (
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": early_evidence}]},
            }
        )
        + "\n"
        + "x" * 3_000
        + "\n"
        + json.dumps({"type": "result", "subtype": "success", "result": "done"})
        + "\n"
    )
    claude_popen(stdout=stream)
    outcome = run(settings, tmp_path, capture_run_dump=True)
    assert outcome.ok is True
    assert early_evidence not in outcome.stdout_tail
    assert early_evidence in (settings.runs_dir / outcome.dump).read_text()
    claude_popen(stdout=stream)
    assert run(settings, tmp_path).dump == ""


@pytest.mark.parametrize("callback", ["publication_verifier", "pushed_sha_resolver"])
def test_push_callback_repository_refusal_stops_agent_and_names_key(
    claude_popen, settings, tmp_path, monkeypatch, callback
):
    from autop_runner import gitenv
    from tests.conftest import FakePopen

    # The callback may inspect another repository, so the final cwd inspection
    # alone cannot recover its refusal.
    unsafe = tmp_path / "secondary"
    (unsafe / ".git").mkdir(parents=True)
    (unsafe / ".git/config").write_text(
        '[remote "origin"]\nuploadpack = /private/program\n'
    )
    stopped = []
    monkeypatch.setattr(FakePopen, "kill", lambda self: stopped.append(self.pid))
    claude_popen(stdout=_PUSH_THEN_HANG_EVENT)

    def list_config(argv, **kwargs):
        assert argv == [
            "git",
            "config",
            "--file",
            str(unsafe / ".git/config"),
            "--no-includes",
            "--null",
            "--list",
        ]
        return subprocess.CompletedProcess(
            argv, 0, b"remote.origin.uploadpack\n/private/program\0", b""
        )

    monkeypatch.setattr(gitenv.subprocess, "run", list_config)

    def refuse():
        gitenv.refuse_unsafe_local_config(unsafe)

    outcome = run(settings, tmp_path, **{callback: refuse})
    assert stopped == [4242]
    assert outcome.ok is False
    assert outcome.subtype == "unsafe_repository_configuration"
    assert outcome.result == "unsafe repository configuration: remote.origin.uploadpack"
    assert "/private/program" not in str(outcome)
