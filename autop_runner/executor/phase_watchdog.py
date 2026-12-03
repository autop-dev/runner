"""Shell-phase stall watchdog: stop an agent whose active shell goes silent.

Ported from dispatcher.py `_ShellPhaseWatchdog` and `_kill_process_descendants`
at core 829afa7, the end state of a7a5bd3 (#502: a silent `pnpm` phase held a
worker until the one-hour deadline) and 8197c16 (#517: generic runtime frames,
stderr and Claude's `tool_progress` heartbeats kept re-arming it).

Rules, unchanged from the core:

* A deadline exists only while a runtime-reported shell tool is active; each
  tool has its own. The global wall clock is never reset here.
* Only output attributed to *that* tool re-arms it: a Claude `tool_result`
  fragment, a Codex `command_execution` update with output, or growth of the
  `autop-tool-output` wrapper's progress marker sampled on a Claude
  `tool_progress` frame or at the deadline. Two in-flight identical wrapped
  commands share one marker, so neither may use it. Sequential set-up
  statements may precede the wrapper (runner R028, not in the core).
* At expiry the command (redacted, ≤500 chars) and the last 20 output lines
  (each redacted, ≤240 chars) are captured *before* the kill; `cancel()` waits
  for that snapshot so process EOF cannot overtake it.
* For Codex, which prints command output only with `item.completed`, the
  command's descendants are killed first and the runtime gets 5 s to report
  before its group is killed.
* Codex yields a long-running command and keeps working beside it (a test
  database, a gate it later polls). With `concurrent_commands`, a silent
  command is a stall only once the runtime itself has also been silent for
  the whole window: any later Codex item counts as runtime activity (runner
  R030, not in the core). Claude keeps the core rule.
* An agent that backgrounds a long gate and then blocks on it with a silent
  wait (`tail --pid=N -f /dev/null`, `while kill -0 N; do sleep …; done`)
  shows no output by design: the progress is the awaited process's. At the
  deadline such a wait re-arms while process N's tree has used more CPU
  than at the last deadline, so a 5-minute suite is not a stall but a hung
  one still is (runner R042, not in the core; shop-api#429). The
  process is only read, never signalled.

Adaptations: redaction is the runner's `diagnostics` (credential shapes,
not the core's configured env secrets), and the progress wrapper is
`autop-tool-output`.
"""

from __future__ import annotations

import collections
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress

from autop_runner.executor.diagnostics import bounded_diagnostic
from autop_runner.executor.outcome import (
    PHASE_STALL_OUTPUT_LINE_MAX_CHARS as OUTPUT_LINE_MAX_CHARS,
)
from autop_runner.executor.outcome import PHASE_STALL_OUTPUT_LINES as OUTPUT_LINES
from autop_runner.executor.outcome import gate_from_command, stall_command
from autop_runner.isolation import SHARED, Isolation
from autop_runner.tools import tool_output
from autop_runner.tools.verification_guard import launch_path

COMPLETION_GRACE_SECONDS = 5
WRAPPER_NAME = "autop-tool-output"
# R030's own clock, bound once: tests that freeze `time.monotonic` with a
# tick sequence for the job deadline must not have it consumed here.
_activity_clock = time.monotonic
_PS_POPEN = subprocess.Popen
_SHELL_PUNCTUATION = ";&|<>()\n"
_PYTEST_RESULT = re.compile(
    r"(?:^|\s)(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?:\s|\[|$)"
)


def _is_statement_separator(token: str) -> bool:
    """True for a lexer token that only ends a statement: `;`, `&&`, newline.

    The lexer groups adjacent punctuation, so `;\\n` or `&&\\n` arrive as one
    token; a lone `&` (a background job) is never a separator."""
    rest = token.replace("&&", "")
    return bool(token) and "&" not in rest and all(c in ";\n" for c in rest)


def _is_shell_operator(token: str) -> bool:
    """True for any other punctuation run: a pipe, redirection, subshell or
    background `&` (R028). Such a set-up statement is more than a plain,
    sequential command."""
    return (
        bool(token)
        and all(c in _SHELL_PUNCTUATION for c in token)
        and not _is_statement_separator(token)
    )


def _shell_statements(command: str) -> list[list[str]] | None:
    """Split one shell script into its top-level statements' words.

    A newline outside quotes separates statements like `;` does, so it is a
    token here rather than whitespace (a quoted newline stays in its word).
    Empty statements are dropped; an unparsable script yields None."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_PUNCTUATION)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    statements: list[list[str]] = [[]]
    for token in tokens:
        if _is_statement_separator(token):
            statements.append([])
        else:
            statements[-1].append(token)
    return [statement for statement in statements if statement]


_KILL_ZERO_WAIT = re.compile(
    r"\s*while\s+kill\s+-0\s+(\d+)(?:\s+2>\s*/dev/null)?\s*;\s*"
    r"do\s+sleep\s+\d+(?:\.\d+)?\s*;\s*done\s*"
)


def _unwrap_shell(command: str) -> str | None:
    """The script a known shell launcher (`bash -c '…'`, as Codex reports
    the argv) runs, or the command itself; None when unparsable."""
    for _ in range(4):
        statements = _shell_statements(command)
        if statements is None:
            return None
        if (
            len(statements) == 1
            and len(statements[0]) == 3
            and pathlib.Path(statements[0][0]).name in {"bash", "sh", "zsh", "dash"}
            and statements[0][1] in {"-c", "-lc", "-cl"}
        ):
            command = statements[0][2]
            continue
        return command
    return None


def awaited_pid(command: str) -> int | None:
    """R042: the process a pure silent wait blocks on, else None. Only the
    two exact shapes agents use; anything else keeps the plain deadline."""
    script = _unwrap_shell(command)
    if script is None:
        return None
    match = _KILL_ZERO_WAIT.fullmatch(script)
    if match:
        pid = int(match.group(1))
        return pid if pid > 1 else None
    statements = _shell_statements(script)
    if not statements or len(statements) != 1:
        return None
    words = statements[0]
    if not words or pathlib.Path(words[0]).name != "tail":
        return None
    rest = words[1:]
    pid = None
    for index, word in enumerate(rest):
        if word.startswith("--pid="):
            pid, rest = word.removeprefix("--pid="), rest[:index] + rest[index + 1 :]
            break
        if word == "--pid" and index + 1 < len(rest):
            pid, rest = rest[index + 1], rest[:index] + rest[index + 2 :]
            break
    if pid is None or not pid.isdigit() or sorted(rest) != ["-f", "/dev/null"]:
        return None
    return int(pid) if int(pid) > 1 else None


def _cpu_seconds(value: str) -> float | None:
    """`ps -o time=`: `[[dd-]hh:]mm:ss[.cc]` on Linux and macOS."""
    days, _, clock = value.rpartition("-")
    try:
        total = 0.0
        for part in clock.split(":"):
            total = total * 60 + float(part)
        return total + (float(days) * 86400 if days else 0.0)
    except ValueError:
        return None


def process_tree_cpu(root_pid: int) -> float | None:
    """CPU seconds used by `root_pid` and its descendants, or None when it is
    gone or `ps` is unusable (read-only: nothing is signalled)."""
    ps = shutil.which("ps", path=os.defpath)
    if not ps:
        return None
    try:
        result = subprocess.run(
            [ps, "-axo", "pid=,ppid=,time="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    children: dict[int, list[int]] = collections.defaultdict(list)
    cpu: dict[int, float] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        try:
            pid, parent = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        seconds = _cpu_seconds(fields[2])
        if seconds is None:
            continue
        cpu[pid] = seconds
        children[parent].append(pid)
    if root_pid not in cpu:
        return None
    total, pending, seen = 0.0, [root_pid], set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total += cpu.get(pid, 0.0)
        pending.extend(children.get(pid, ()))
    return total


def kill_process_descendants(root_pid: int, *, isolation: Isolation = SHARED) -> bool:
    """Kill every snapshotted descendant of the runtime, not the runtime.

    Codex buffers command output until its real `item.completed` event, so
    stopping the command first gives Codex a moment to report it. `ps` output
    is untrusted only in shape; anything unparsable falls back to the caller's
    immediate group kill. Following PPIDs keeps cleanup scoped to the job even
    when a gate child created a new process group or session."""
    ps = shutil.which("ps", path=os.defpath)
    if not ps:
        return False
    try:
        process = _PS_POPEN(
            [ps, "-axo", "pid=,ppid=,pgid="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, _stderr = process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return False
    except OSError:
        return False
    if process.returncode != 0:
        return False
    children: dict[int, list[int]] = collections.defaultdict(list)
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        try:
            pid, parent, _pgid = map(int, fields)
        except ValueError:
            continue
        if pid > 1 and parent > 0:
            children[parent].append(pid)
    descendants = []
    pending = list(children.get(root_pid, ()))
    seen = {root_pid}
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        descendants.append(pid)
        pending.extend(children.get(pid, ()))
    for pid in reversed(descendants):
        with suppress(OSError):
            isolation.signal_process(pid, signal.SIGKILL)
    return bool(descendants)


class ShellPhaseWatchdog:
    """Stop a runtime that goes silent while a reported shell tool is active.

    One lock makes a late completion and a timer callback mutually exclusive;
    per-tool generations make a stale timer harmless."""

    def __init__(
        self,
        proc,
        *,
        idle_timeout_seconds: int,
        await_command_completion: bool = False,
        progress_directory: pathlib.Path | None = None,
        launch_directory: pathlib.Path | None = None,
        concurrent_commands: bool = False,
        read_pytest_progress: Callable[[], str] | None = None,
        isolation: Isolation = SHARED,
    ):
        self._proc = proc
        self._concurrent_commands = concurrent_commands
        self._runtime_activity_at: float | None = None
        self._started_at: dict[str, float] = {}
        self._idle_timeout_seconds = max(1, int(idle_timeout_seconds))
        self._await_command_completion = await_command_completion
        self._progress_directory = progress_directory
        self._read_pytest_progress = read_pytest_progress
        self._launch_directory = launch_directory
        self._isolation = isolation
        self._awaiting_launch: set[str] = set()
        self._lock = threading.Lock()
        self._active: dict[str, str] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._completion_timer: threading.Timer | None = None
        self._generations: dict[str, int] = {}
        self._stalled_tool_id = ""
        self._runtime_stop_started = False
        self._descendant_cleanup_started = False
        self._output: dict[str, collections.deque[str]] = {}
        # tool id → (marker, version at start, last seen version)
        self._progress_markers: dict[
            str, tuple[pathlib.Path, str | None, str | None]
        ] = {}
        self._ambiguous_progress_tools: set[str] = set()
        # tool id → (awaited pid, its tree's CPU seconds at the last deadline)
        self._awaited: dict[str, tuple[int, float | None]] = {}
        self.timed_out = threading.Event()
        # Expiry and the deferred Codex group kill finish independently.
        self._timeout_complete = threading.Event()
        self._runtime_stop_complete = threading.Event()
        self.timeout_at: float | None = None
        self.stall_seconds = 0
        self.stalled_command = ""
        self.stalled_output = ""
        self.pytest_test = ""

    def start(self, tool_id, command) -> None:
        """Begin tracking a runtime-reported shell command."""
        if not isinstance(tool_id, str) or not tool_id or not isinstance(command, str):
            return
        with self._lock:
            if self.timed_out.is_set():
                return
            self._active[tool_id] = command
            self._started_at[tool_id] = _activity_clock()
            if (
                self._launch_directory is not None
                and not launch_path(self._launch_directory, tool_id).exists()
            ):
                self._awaiting_launch.add(tool_id)
            self._output[tool_id] = collections.deque(maxlen=OUTPUT_LINES)
            self._progress_markers.pop(tool_id, None)
            self._awaited.pop(tool_id, None)
            pid = awaited_pid(command)
            if pid is not None:
                self._awaited[tool_id] = (pid, None)
            marker = self._command_progress_marker(command)
            if marker is not None:
                baseline = self._marker_version(marker)
                overlapping = {
                    active
                    for active, (other, _base, _ver) in self._progress_markers.items()
                    if other == marker
                }
                if overlapping:
                    # The command hash identifies neither invocation; both stay
                    # ambiguous until each ends (8197c16), so one finishing
                    # never hands its marker to the other.
                    self._ambiguous_progress_tools.update(overlapping)
                    self._ambiguous_progress_tools.add(tool_id)
                self._progress_markers[tool_id] = (marker, baseline, baseline)
            old_timer, timer = self._rearm_locked(tool_id)
        if old_timer is not None:
            old_timer.cancel()
        timer.start()

    def runtime_activity(self) -> None:
        """Record that the runtime itself did something (R030): started or
        finished an item, or spoke. Only a `concurrent_commands` watchdog
        reads it, and only at a deadline; it re-arms nothing by itself."""
        with self._lock:
            self._runtime_activity_at = _activity_clock()

    def _runtime_busy_locked(self, tool_id: str) -> bool:
        """The runtime acted after it started `tool_id`, within one window:
        the command's own start is not activity beside it."""
        activity = self._runtime_activity_at
        started = self._started_at.get(tool_id)
        return (
            self._concurrent_commands
            and activity is not None
            and started is not None
            and activity > started
            and _activity_clock() - activity < self._idle_timeout_seconds
        )

    def _rearm_locked(self, tool_id: str, *, delay: float | None = None):
        """Replace one deadline while the caller holds `self._lock`."""
        old_timer = self._timers.get(tool_id)
        generation = self._generations.get(tool_id, 0) + 1
        self._generations[tool_id] = generation
        timer = threading.Timer(
            (
                1
                if tool_id in self._awaiting_launch
                else self._idle_timeout_seconds
                if delay is None
                else max(0.01, delay)
            ),
            lambda: self._fire(tool_id, generation),
        )
        self._timers[tool_id] = timer
        return old_timer, timer

    def output(self, tool_id, value) -> None:
        """Keep a redacted line tail for an active command; non-empty output
        re-arms that command's deadline in the same locked step."""
        if not isinstance(tool_id, str) or not isinstance(value, str):
            return
        timer = old_timer = None
        with self._lock:
            if tool_id not in self._active or (
                self.timed_out.is_set() and tool_id != self._stalled_tool_id
            ):
                return
            self._append_output(tool_id, value)
            if self.timed_out.is_set():
                # Codex's post-kill `item.completed` still names the stalled
                # command's buffered output (a7a5bd3).
                self.stalled_output = "\n".join(self._output.get(tool_id, ()))
            elif value.strip():
                old_timer, timer = self._rearm_locked(tool_id)
        if old_timer is not None:
            old_timer.cancel()
        if timer is not None:
            timer.start()

    def refresh_captured_output(self, tool_id, *, parent_tool_id=None) -> None:
        """Re-arm from wrapper output Claude's protocol does not show us."""
        timer = old_timer = None
        with self._lock:
            # New Claude heartbeats have their own synthetic id and identify
            # the Bash invocation as parent_tool_use_id. Prefer an actual
            # active id: older/nested events may name an enclosing task instead.
            if not isinstance(tool_id, str) or tool_id not in self._active:
                tool_id = parent_tool_id
            if not isinstance(tool_id, str):
                return
            state = self._progress_markers.get(tool_id)
            if state is None or self.timed_out.is_set():
                return
            marker, baseline, previous = state
            if not self._owns_marker_locked(tool_id, marker):
                return
            current = self._marker_version(marker)
            if current is None or current == previous:
                return
            self._progress_markers[tool_id] = (marker, baseline, current)
            age = self._progress_age(marker, current)
            if age is not None and age >= self._idle_timeout_seconds:
                # Growth occurred, but its last write is already one whole
                # window old. Keep the existing deadline so `_fire` can stop
                # it now instead of granting a second silent window.
                return
            old_timer, timer = self._rearm_locked(
                tool_id,
                delay=(None if age is None else self._idle_timeout_seconds - age),
            )
        if old_timer is not None:
            old_timer.cancel()
        timer.start()

    def _owns_marker_locked(self, tool_id: str, marker: pathlib.Path) -> bool:
        return tool_id not in self._ambiguous_progress_tools and (
            sum(other == marker for other, _b, _v in self._progress_markers.values())
            == 1
        )

    def _command_progress_marker(self, command: str) -> pathlib.Path | None:
        if self._progress_directory is None:
            return None
        # Codex reports the actual shell argv, including a quoted -c script.
        # Parse only known shell launchers; never recursively search arbitrary
        # arguments (an echo of a wrapper command is not execution evidence).
        script = _unwrap_shell(command)
        statements = None if script is None else _shell_statements(script)
        if not statements:
            return None
        # R028: sequential set-up statements (`source test.env`, `cd functions`)
        # may precede the wrapper, which must be the script's last statement:
        # they finish before it starts, so the marker it then advances is still
        # this tool's own evidence. A pipeline, redirection, subshell, command
        # substitution or background job before it keeps the plain deadline,
        # as does anything after it (`wrapper … && echo done`).
        *preamble, words = statements
        if any(
            _is_shell_operator(word)
            or "`" in word
            or "$(" in word
            or "AUTOP_TOOL_OUTPUT_DIR=" in word
            for statement in preamble
            for word in statement
        ):
            return None
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            if words[0].startswith("AUTOP_TOOL_OUTPUT_DIR="):
                # This invocation would write evidence outside our job directory.
                return None
            words.pop(0)
        if len(words) < 2 or pathlib.Path(words[0]).name != WRAPPER_NAME:
            return None
        # Agents use this runner-provided path when a login shell resets PATH.
        # Only recognize the exact executable spelling; never expand arguments
        # or arbitrary environment variables to guess the captured command.
        if words[0] in {
            "$AUTOP_TOOL_OUTPUT_DIR/bin/" + WRAPPER_NAME,
            "${AUTOP_TOOL_OUTPUT_DIR}/bin/" + WRAPPER_NAME,
        }:
            words[0] = WRAPPER_NAME
        # A command chain or expansion cannot be mapped to one literal argv.
        # Keep its ordinary inactivity deadline instead of borrowing evidence.
        if any(
            word in {";", "&", "&&", "|", "||", "<", ">", ">>", "(", ")"}
            or _is_shell_operator(word)
            or "$" in word
            or "`" in word
            for word in words
        ):
            return None
        return tool_output.progress_path(self._progress_directory, words[1:])

    @staticmethod
    def _marker_version(path: pathlib.Path) -> str | None:
        try:
            return path.read_text()
        except OSError:
            return None

    @staticmethod
    def _progress_age(marker: pathlib.Path, version: str) -> int | None:
        """Whole seconds since the wrapper last appended captured output."""
        try:
            evidence = tool_output.progress_output_path(marker, version)
            return max(0, round(time.time() - evidence.stat().st_mtime))
        except (OSError, ValueError):
            return None

    def _append_output(self, tool_id: str, value: str) -> None:
        output = self._output.get(tool_id)
        if output is None:
            return
        for line in value.splitlines():
            diagnostic = bounded_diagnostic(line, OUTPUT_LINE_MAX_CHARS)
            if diagnostic:
                output.append(diagnostic)

    def _append_captured_output(
        self, tool_id: str, *, append_to_existing: bool = False
    ) -> int | None:
        """Add a bounded tail from a wrapper killed before its final result.

        Return the age of the last captured write in seconds. The marker and
        evidence file are receiver-owned, but their content is still treated
        as untrusted and passes through `_append_output`'s redaction/bounds.
        """
        output = self._output.get(tool_id)
        state = self._progress_markers.get(tool_id)
        if output is None or (output and not append_to_existing) or state is None:
            return None
        marker, baseline, _previous = state
        if not self._owns_marker_locked(tool_id, marker):
            return None
        try:
            version = self._marker_version(marker)
            # The command hash is stable across retries, so an earlier killed
            # wrapper can leave this marker and its partial log behind; only a
            # version published after this tool started is its evidence.
            if version is None or version == baseline:
                return None
            evidence = tool_output.progress_output_path(marker, version)
            limit = OUTPUT_LINES * (OUTPUT_LINE_MAX_CHARS + 1) * 4
            with evidence.open("rb") as captured:
                modified_at = os.fstat(captured.fileno()).st_mtime
                captured.seek(0, os.SEEK_END)
                size = captured.tell()
                captured.seek(max(0, size - limit))
                tail = captured.read(limit).decode(errors="replace")
        except (OSError, ValueError):
            return None
        self._append_output(tool_id, tail)
        return max(1, round(time.time() - modified_at))

    @staticmethod
    def _unfinished_pytest(output: str) -> str:
        """Last verbose pytest node id without a terminal result token."""
        for line in reversed(output.splitlines()):
            stripped = line.strip()
            if "::" not in stripped or _PYTEST_RESULT.search(stripped):
                continue
            for word in stripped.split():
                if "::" in word:
                    return bounded_diagnostic(word.rstrip(":"), OUTPUT_LINE_MAX_CHARS)
        return ""

    def snapshot(self, tool_id: str) -> None:
        """Capture one active wrapper's diagnostic without declaring a stall.

        The gate watchdog calls this immediately before its own kill so EOF
        cannot erase the active tool or its partial log first.
        """
        with self._lock:
            if tool_id not in self._active:
                return
            self.stalled_command = stall_command(self._active[tool_id])
            has_progress_log = tool_id in self._progress_markers
            silence = self._append_captured_output(tool_id, append_to_existing=True)
            self.stalled_output = "\n".join(self._output.get(tool_id, ()))
            self.pytest_test = self._unfinished_pytest(self.stalled_output)
            started = self._started_at.get(tool_id)
            self.stall_seconds = (
                silence
                if silence is not None
                else (
                    max(0, round(_activity_clock() - started))
                    if started is not None
                    else 0
                )
                if has_progress_log
                else 0
            )

    def finish(self, tool_ids) -> None:
        """Cancel finished tools; only a matching result ends a phase."""
        if not isinstance(tool_ids, set | list | tuple):
            return
        stop_after_completion = False
        timers = []
        with self._lock:
            for tool_id in tool_ids:
                if not isinstance(tool_id, str):
                    continue
                self._active.pop(tool_id, None)
                self._started_at.pop(tool_id, None)
                self._awaiting_launch.discard(tool_id)
                self._output.pop(tool_id, None)
                self._progress_markers.pop(tool_id, None)
                self._ambiguous_progress_tools.discard(tool_id)
                self._awaited.pop(tool_id, None)
                timer = self._timers.pop(tool_id, None)
                if timer is not None:
                    timers.append(timer)
                self._generations[tool_id] = self._generations.get(tool_id, 0) + 1
                if tool_id == self._stalled_tool_id:
                    stop_after_completion = self.timed_out.is_set()
            completion_timer = None
            if stop_after_completion:
                completion_timer, self._completion_timer = self._completion_timer, None
        for timer in timers:
            timer.cancel()
        if completion_timer is not None:
            completion_timer.cancel()
        if stop_after_completion:
            self._stop_runtime()

    def _fire(self, tool_id: str, generation: int) -> None:
        # Claude can propose a Bash sibling of a foreground Skill, then queue
        # it until the Skill returns. Proposal is not shell execution. Only
        # PreToolUse admission starts its inactivity clock; the absolute job
        # deadline still bounds tools that are never admitted.
        with self._lock:
            if generation != self._generations.get(tool_id) or self.timed_out.is_set():
                return
            if tool_id in self._awaiting_launch:
                if launch_path(self._launch_directory, tool_id).exists():
                    self._awaiting_launch.discard(tool_id)
                old_timer, timer = self._rearm_locked(tool_id)
            else:
                timer = old_timer = None
        if timer is not None:
            if old_timer is not None:
                old_timer.cancel()
            timer.start()
            return
        # Codex/Gemini may emit no intermediate tool events. Check real captured
        # output at the deadline too; heartbeat presence alone never re-arms it.
        self.refresh_captured_output(tool_id)
        with self._lock:
            if (
                generation != self._generations.get(tool_id)
                or tool_id not in self._active
                or self.timed_out.is_set()
            ):
                return
            if self._runtime_busy_locked(tool_id):
                # R030: Codex yielded this command and is still working beside
                # it, so the agent is not blocked on it. Wait another window;
                # the job's wall clock still bounds a command nobody ends.
                old_timer, timer = self._rearm_locked(tool_id)
            else:
                timer = old_timer = None
        if timer is not None:
            if old_timer is not None:
                old_timer.cancel()
            timer.start()
            return
        if self._awaited_progress(tool_id, generation):
            return
        with self._lock:
            if (
                generation != self._generations.get(tool_id)
                or tool_id not in self._active
                or self.timed_out.is_set()
            ):
                return
            # Redacted here, before it can reach a log, the outcome or a
            # hand-off; the output snapshot is taken before any kill.
            self._stalled_tool_id = tool_id
            self.stalled_command = stall_command(self._active[tool_id])
            self._append_captured_output(tool_id)
            self.stalled_output = "\n".join(self._output.get(tool_id, ()))
            self.pytest_test = self._unfinished_pytest(self.stalled_output)
            if (
                self._read_pytest_progress is not None
                and gate_from_command(self._active[tool_id]) == "pytest"
            ):
                # Quiet output or a noisy test can leave no node id in the
                # bounded tail. Snapshot the hook record before cleanup.
                with suppress(Exception):
                    self.pytest_test = self._read_pytest_progress() or self.pytest_test
            self.timeout_at = time.monotonic()
            self.stall_seconds = self._idle_timeout_seconds
            self.timed_out.set()
            timers = list(self._timers.values())
            self._timers.clear()
            for active in self._active:
                self._generations[active] = self._generations.get(active, 0) + 1
        try:
            for timer in timers:
                timer.cancel()
            if self._await_command_completion and self._stop_descendants():
                grace = threading.Timer(COMPLETION_GRACE_SECONDS, self._stop_runtime)
                with self._lock:
                    if self._runtime_stop_started:
                        grace = None
                    else:
                        self._completion_timer = grace
                if grace is not None:
                    grace.start()
                return
            self._stop_runtime()
        except BaseException:
            # A failed descendant kill or grace timer must still attempt the
            # group kill, without leaving cancel() waiting on a dead thread.
            self._stop_runtime()
            raise
        finally:
            self._timeout_complete.set()

    def _awaited_progress(self, tool_id: str, generation: int) -> bool:
        """R042: re-arm a silent wait whose awaited process tree used CPU
        since the last deadline (the first deadline has no baseline, so a
        live tree that has run at all counts once). `ps` runs unlocked."""
        with self._lock:
            awaited = self._awaited.get(tool_id)
        if awaited is None:
            return False
        pid, previous = awaited
        current = process_tree_cpu(pid)
        with self._lock:
            if (
                current is None
                or generation != self._generations.get(tool_id)
                or tool_id not in self._active
                or self.timed_out.is_set()
            ):
                return False
            self._awaited[tool_id] = (pid, current)
            if not (current > previous if previous is not None else current > 0):
                return False
            old_timer, timer = self._rearm_locked(tool_id)
        if old_timer is not None:
            old_timer.cancel()
        timer.start()
        return True

    def _stop_runtime(self) -> None:
        """Kill the agent's whole process tree after evidence is captured."""
        with self._lock:
            if self._runtime_stop_started:
                return
            self._runtime_stop_started = True
        try:
            # A test runner may call setsid()/setpgid(); walk the receiver's
            # snapshotted PPID tree before the group kill so those descendants
            # cannot survive recovery in the worktree.
            self._stop_descendants()
            # start_new_session=True made the runtime its group leader: a
            # pnpm/vitest child holding a pipe must not outlive the kill.
            try:
                self._isolation.signal_process_group(self._proc.pid, signal.SIGKILL)
            except OSError:
                with suppress(OSError):
                    self._isolation.kill_process(self._proc)
        finally:
            self._runtime_stop_complete.set()

    def _stop_descendants(self) -> bool:
        with self._lock:
            if self._descendant_cleanup_started:
                return False
            self._descendant_cleanup_started = True
        return (
            kill_process_descendants(self._proc.pid, isolation=self._isolation)
            if self._isolation.separate
            else kill_process_descendants(self._proc.pid)
        )

    def cancel(self) -> None:
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            self._active.clear()
            self._started_at.clear()
            self._awaiting_launch.clear()
            self._output.clear()
            self._progress_markers.clear()
            self._ambiguous_progress_tools.clear()
            self._awaited.clear()
            for tool_id in self._generations:
                self._generations[tool_id] += 1
        for timer in timers:
            timer.cancel()
        if self.timed_out.is_set():
            self._timeout_complete.wait()
            # Expiry may have installed the grace timer while we were waiting.
            with self._lock:
                completion_timer, self._completion_timer = self._completion_timer, None
            if completion_timer is not None:
                completion_timer.cancel()
            # The stream ended without Codex's completion: force the kill now
            # rather than lose the only forced stop, and await any racing kill.
            self._stop_runtime()
            self._runtime_stop_complete.wait()
