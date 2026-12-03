"""Prompt hand-off to the child CLI, stdin feeding, and the pytest-gate watchdog.

Ported from dispatcher.py `_PromptTransport` / `_prompt_transport` (9353),
`_feed_stdin` (9410), `_is_stdin_invocation_fault` /
`_stdin_invocation_fault_outcome` (9439), `_PytestGateWatchdog` (9160),
`_implement_test_gate_timeout_seconds` (9152), `_last_runtime_state` (9329).
Only change: the transport mode comes from `RuntimeSettings.prompt_transport`
instead of `config.PROMPT_TRANSPORT`.

The gate watchdog carries core b998e0b (#422): each run gets a private
progress-file path (`AUTOP_PYTEST_PROGRESS_PATH`); at the kill the watchdog
reads the last started test id from it (bounded, redacted, never blocking)
and `cancel()` waits for that snapshot, closing the timer/EOF race. The core
wrote the file from its own repository's conftest hook; the runner cannot
inject one into a customer repository cleanly (see `PYTEST_PROGRESS_ENV`), so
the id is present only where the repository's own hook writes it.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import signal
import stat
import threading
import time
from collections.abc import Callable
from contextlib import suppress

from autop_runner.executor.diagnostics import bounded_diagnostic
from autop_runner.executor.outcome import PYTEST_PROGRESS_MAX_CHARS, RunOutcome
from autop_runner.executor.phase_watchdog import kill_process_descendants
from autop_runner.isolation import SHARED, Isolation

# The only prompt-related strings permitted in argv: fixed text, never an
# interpolated PR, issue, or agent prompt.
KIMI_PROMPT_POINTER = "Read the task from this private prompt file: {path}"
GEMINI_PROMPT_SENTINEL = "Read the task from standard input."

IMPLEMENT_TEST_GATE_FRACTION = 0.75
IMPLEMENT_TIMEOUT_HANDOFF_SECONDS = 5 * 60
STDIN_READ_SYMPTOM = "reading additional input from stdin"
# The private per-run path a repository's pytest hook may write the started
# node id to (the core's PYTEST_AUTOPILOT_PROGRESS_PATH, renamed per D19).
# Not injected as a plugin: `PYTEST_PLUGINS` plus a runner `PYTHONPATH` entry
# breaks the customer's own gate wherever the repository sets PYTHONPATH
# itself (the plugin import then fails before any test runs).
PYTEST_PROGRESS_ENV = "AUTOP_PYTEST_PROGRESS_PATH"
PYTEST_PROGRESS_FILE = "pytest-progress"


def implement_test_gate_timeout_seconds(timeout_seconds: int) -> int:
    """Reserve a hand-off window from one implement deadline."""
    total = max(1, timeout_seconds)
    by_fraction = max(1, round(total * IMPLEMENT_TEST_GATE_FRACTION))
    reserve = min(IMPLEMENT_TIMEOUT_HANDOFF_SECONDS, max(1, total // 4))
    return max(1, min(by_fraction, total - reserve))


@dataclasses.dataclass(frozen=True)
class PromptTransport:
    """Prompt hand-off for one child process."""

    argv_tail: list[str]
    stdin_payload: bytes | None


def prompt_transport(
    provider: str,
    prompt: str,
    temp_path: pathlib.Path | None = None,
    *,
    mode: str = "stdin",
) -> PromptTransport:
    """Keep externally authored prompt bytes out of argv by default.

    Kimi Code has no stdin input mode, so its fixed pointer names a private
    per-run file that is cleaned up with the caller's TemporaryDirectory.
    """
    if mode == "argv":
        # Legacy escape hatch, byte-for-byte the historical argv.
        if provider in ("codex", "claude"):
            return PromptTransport([prompt], None)
        return PromptTransport(["-p", prompt], None)

    payload = prompt.encode("utf-8")
    if provider == "claude":
        return PromptTransport([], payload)
    if provider == "codex":
        # Explicit, so a future CLI default cannot stop reading stdin.
        return PromptTransport(["-"], payload)
    if provider == "gemini":
        return PromptTransport(["-p", GEMINI_PROMPT_SENTINEL], payload)
    if provider != "kimi" or temp_path is None:
        raise ValueError(f"unsupported prompt transport provider: {provider}")

    prompt_dir = temp_path / "prompt"
    prompt_dir.mkdir(mode=0o700)
    prompt_dir.chmod(0o700)
    prompt_path = prompt_dir / "prompt.md"
    # O_EXCL + explicit mode: the mode holds under a permissive umask, and a
    # stale file is never silently reused.
    fd = os.open(prompt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(payload)
    prompt_path.chmod(0o600)
    return PromptTransport(
        [
            "-p",
            KIMI_PROMPT_POINTER.format(path=prompt_path.resolve()),
            "--add-dir",
            str(prompt_dir.resolve()),
        ],
        None,
    )


def feed_stdin(proc, payload: bytes) -> threading.Thread:
    """Write one prompt in the background so a non-reader cannot hold a job."""

    def feed() -> None:
        stdin = None
        try:
            stdin = proc.stdin
            # Popen is text=True; its buffer writes the precise UTF-8 bytes.
            getattr(stdin, "buffer", stdin).write(payload)
        except (AttributeError, BrokenPipeError, OSError) as exc:
            feeder.error = exc
        finally:
            if stdin is not None:
                try:
                    stdin.close()
                except (BrokenPipeError, OSError) as exc:
                    if feeder.error is None:
                        feeder.error = exc

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.error = None  # type: ignore[attr-defined]
    feeder.start()
    return feeder


def is_stdin_invocation_fault(returncode, stdout: str, stderr: str) -> bool:
    """Recognise the narrow headless-stdin SIGTERM failure signature."""
    return (
        returncode == -signal.SIGTERM
        and STDIN_READ_SYMPTOM in f"{stdout}\n{stderr}".casefold()
    )


def stdin_invocation_fault_outcome(
    *,
    returncode: int | None,
    stderr: str,
    dump: str,
    started_at: float,
    turns: int = 0,
    errors: tuple = (),
    last_gate: str = "",
    last_state: str = "",
    provider_retry_at: float | None = None,
) -> RunOutcome:
    """Receiver-measured evidence for a process blocked on stdin."""
    return RunOutcome(
        False,
        "headless runtime waited for stdin before SIGTERM",
        subtype="invocation_fault",
        turns=turns,
        returncode=returncode,
        errors=errors,
        stderr_tail=stderr[-2000:],
        last_gate=last_gate,
        dump=dump,
        last_state=last_state,
        provider_retry_at=provider_retry_at,
        elapsed_seconds=max(0, round(time.monotonic() - started_at)),
    )


def last_runtime_state(lines: list[str]) -> str:
    """A compact, structured timeout breadcrumb without copying agent prose."""
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        fields = [
            str(event.get("type") or "runtime event"),
            str(
                event.get("subtype")
                or event.get("kind")
                or event.get("status")
                or event.get("role")
                or ""
            ),
        ]
        return " ".join(part for part in fields if part)[:160]
    return "no structured runtime event captured"


def pytest_progress(path: pathlib.Path | None) -> str:
    """One best-effort, untrusted node id from the active pytest run (core
    b998e0b `_pytest_progress`). Non-blocking and no-follow: the file lives
    where the agent can write, so a FIFO or symlink must not stall or
    redirect the read."""
    if path is None:
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            value = os.read(fd, PYTEST_PROGRESS_MAX_CHARS + 1)
        finally:
            os.close(fd)
        return bounded_diagnostic(value, PYTEST_PROGRESS_MAX_CHARS)
    except Exception:  # noqa: BLE001 — agent-written diagnostic must not defeat timeout
        return ""


class PytestGateWatchdog:
    """Kill a run whose test command is still active at its smaller deadline.

    Tool-use IDs make command completion observable; one lock keeps a late
    timer from killing an agent after its matching tool result arrived. The
    receiver snapshots the runtime's PPID tree before killing its process
    group, so descendants that created another session cannot survive timeout
    recovery in the worktree.
    """

    def __init__(
        self,
        proc,
        *,
        started_at: float,
        timeout_seconds: int,
        gate_timeout_seconds: int,
        progress_path: pathlib.Path | None = None,
        isolation: Isolation = SHARED,
        on_timeout: Callable[[str], None] | None = None,
    ):
        self._proc = proc
        self._started_at = started_at
        self._timeout_seconds = timeout_seconds
        self._gate_timeout_seconds = gate_timeout_seconds
        self._progress_path = progress_path
        self._isolation = isolation
        self._on_timeout = on_timeout
        self._lock = threading.Lock()
        self._timers: dict[str, threading.Timer] = {}
        self._started: dict[str, float] = {}
        self.timed_out = threading.Event()
        self._timeout_complete = threading.Event()
        self.timeout_at: float | None = None
        self.gate_elapsed_seconds = 0
        self.pytest_test = ""

    def start(self, tool_id) -> None:
        if not isinstance(tool_id, str) or not tool_id:
            return
        started = time.monotonic()
        reserve = min(
            IMPLEMENT_TIMEOUT_HANDOFF_SECONDS, max(1, self._timeout_seconds // 4)
        )
        deadline = min(
            started + self._gate_timeout_seconds,
            self._started_at + self._timeout_seconds - reserve,
        )
        delay = max(0.01, deadline - started)
        with self._lock:
            if tool_id in self._timers or self.timed_out.is_set():
                return
            timer = threading.Timer(delay, lambda: self._fire(tool_id, started))
            self._timers[tool_id] = timer
            self._started[tool_id] = started
        timer.start()

    def finish(self, tool_ids) -> None:
        if not isinstance(tool_ids, set | list | tuple):
            return
        with self._lock:
            timers = [
                self._timers.pop(tool_id)
                for tool_id in tool_ids
                if isinstance(tool_id, str) and tool_id in self._timers
            ]
            for tool_id in tool_ids:
                self._started.pop(tool_id, None)
        for timer in timers:
            timer.cancel()

    def _fire(self, tool_id: str, started: float) -> None:
        with self._lock:
            if tool_id not in self._timers or self.timed_out.is_set():
                return
            self._timers.pop(tool_id, None)
            self._started.pop(tool_id, None)
            self.timeout_at = time.monotonic()
            self.gate_elapsed_seconds = max(0, round(self.timeout_at - started))
            self.timed_out.set()
        try:
            if self._on_timeout is not None:
                # Diagnostics are best effort and must never defeat the kill.
                with suppress(Exception):
                    self._on_timeout(tool_id)
            with suppress(Exception):
                if self._isolation.separate:
                    kill_process_descendants(self._proc.pid, isolation=self._isolation)
                else:
                    kill_process_descendants(self._proc.pid)
            # The stream can close between the locked transition and the
            # signal; with no process group left there is nothing to stop.
            with suppress(ProcessLookupError):
                self._isolation.signal_process_group(self._proc.pid, signal.SIGKILL)
            pytest_test = pytest_progress(self._progress_path)
            with self._lock:
                self.pytest_test = pytest_test
        finally:
            # b998e0b: EOF can race this timer after SIGKILL; completion is
            # published only once the snapshot is ready for the outcome.
            self._timeout_complete.set()

    def cancel(self) -> None:
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            self._started.clear()
        for timer in timers:
            timer.cancel()
        if self.timed_out.is_set():
            self._timeout_complete.wait()
