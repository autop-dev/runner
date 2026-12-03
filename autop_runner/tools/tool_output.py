"""Bound and retain high-volume command results for headless agent jobs.

The provider runs this module as ``autop-tool-output COMMAND ...``.  It
keeps the complete command result on the receiver, but gives the agent a small
head/error/tail view and collapses an unchanged repeat to its first evidence
file.  ``max_bytes=0`` deliberately means no interception at all.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import tempfile

from autop_runner.credentials.refusal_log import gate_context
from autop_runner.redact import redact_text
from autop_runner.tools.verification_guard import is_test

_FAILURE_LINE = re.compile(
    r"\b(?:error|fatal|fail(?:ed|ure)?|exception|traceback)\b", re.IGNORECASE
)
_SUMMARY = "summary.json"


def progress_path(directory: pathlib.Path, command: list[str]) -> pathlib.Path:
    """Return the runner-private progress marker for one wrapped command.

    Core 8197c16 (#517): Claude's stream carries no Bash output until the tool
    returns, so the shell-phase watchdog samples this marker instead. It holds
    `<pid>:<bytes>`, never command output."""
    digest = hashlib.sha256("\0".join(command).encode()).hexdigest()[:16]
    return directory / f".progress-{digest}"


def progress_output_path(marker: pathlib.Path, marker_version: str) -> pathlib.Path:
    """Return the in-progress evidence log named by a progress marker version."""
    pid, separator, _byte_count = marker_version.partition(":")
    if not separator or not pid.isdecimal():
        raise ValueError("invalid progress marker")
    return marker.with_name(f"{marker.name}.{pid}.log")


def _record_progress(path: pathlib.Path, byte_count: int) -> None:
    """Atomically publish output growth without exposing command output."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as marker:
            marker.write(f"{os.getpid()}:{byte_count}")
        pathlib.Path(tmp_name).replace(path)
    finally:
        pathlib.Path(tmp_name).unlink(missing_ok=True)


def _clip(text: str, size: int) -> str:
    """Return at most ``size`` UTF-8 bytes without splitting a character."""
    if size <= 0:
        return ""
    return text.encode()[:size].decode(errors="ignore")


@dataclasses.dataclass(frozen=True)
class CaptureResult:
    text: str
    evidence: pathlib.Path | None
    truncated: bool
    repeated: bool
    bytes_saved: int


class OutputCapture:
    """One job's content-addressed evidence store and output budget."""

    def __init__(
        self, directory: pathlib.Path, *, max_bytes: int, head_bytes: int = 4096
    ):
        self.directory = directory
        self.max_bytes = max(0, max_bytes)
        self.head_bytes = max(0, head_bytes)

    def capture(self, command: list[str], output: str | bytes) -> CaptureResult:
        """Store ``output`` and render a compact, evidence-linked result."""
        if not self.max_bytes:
            text = (
                output.decode(errors="replace") if isinstance(output, bytes) else output
            )
            return CaptureResult(text, None, False, False, 0)
        encoded = output if isinstance(output, bytes) else output.encode()
        display = encoded.decode(errors="replace")
        digest = hashlib.sha256(
            "\0".join(command).encode() + b"\0" + encoded
        ).hexdigest()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            # A 16-hex content address is concise enough to fit in a capped reply;
            # it remains deterministic within one job's private evidence directory.
            evidence = self.directory / f"{digest[:16]}.log"
            # The directory is the runner's per-job store outside the worktree: a
            # bare name sent agents hunting with `find /` until the shell watchdog
            # stopped the job (atc#50), so markers carry the absolute, readable path.
            location = str(evidence.resolve())
            repeated = evidence.exists()
            if not repeated:
                evidence.write_bytes(encoded)
            if repeated:
                text = _clip(
                    f"[autop identical result; evidence: {location}]\n",
                    self.max_bytes,
                )
            elif len(encoded) <= self.max_bytes:
                # Replacement characters used for malformed bytes can expand when
                # re-encoded, so cap even a raw result that fit the byte budget.
                text = _clip(display, self.max_bytes)
            else:
                text = self._compact(display, location)
            saved = max(0, len(encoded) - len(text.encode()))
            self._update_summary(saved)
        except OSError as exc:
            return self._unsaved(encoded, exc)
        return CaptureResult(
            text, evidence, len(encoded) > self.max_bytes, repeated, saved
        )

    def _unsaved(self, output: str | bytes, exc: OSError) -> CaptureResult:
        encoded = output if isinstance(output, bytes) else output.encode()
        display = encoded.decode(errors="replace")
        name = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
        text = self._compact(display, name, evidence_saved=False)
        return CaptureResult(text, None, len(encoded) > self.max_bytes, False, 0)

    def _compact(self, output: str, name: str, *, evidence_saved: bool = True) -> str:
        marker = (
            f"\n[autop output truncated; evidence: {name}]\n"
            if evidence_saved
            else f"\n[autop evidence not saved: {name}]\n"
        )
        if len(marker.encode()) > self.max_bytes:
            marker = _clip("[autop truncated]\n", self.max_bytes)
        budget = max(0, self.max_bytes - len(marker.encode()))
        lines = output.splitlines(keepends=True)
        failures = [line for line in lines if _FAILURE_LINE.search(line)]
        # Error lines are disproportionately useful: reserve half the remaining
        # budget for them, then use the rest for familiar head/tail context.
        failure = _clip("".join(failures), budget // 2)
        context = max(0, budget - len(failure.encode()))
        head_size = min(self.head_bytes, context // 2)
        head = _clip(output, head_size)
        tail = _clip(
            output.encode()[-(context - len(head.encode())) :].decode(errors="ignore"),
            context,
        )
        return head + marker + failure + tail

    def _update_summary(self, saved: int) -> None:
        path = self.directory / _SUMMARY
        lock_path = self.directory / f"{_SUMMARY}.lock"
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                summary = json.loads(path.read_text()) if path.exists() else {}
            except (json.JSONDecodeError, OSError):
                summary = {}
            summary["bytes_saved"] = int(summary.get("bytes_saved", 0)) + saved
            summary["captures"] = int(summary.get("captures", 0)) + 1
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{_SUMMARY}.", suffix=".tmp", dir=self.directory
            )
            try:
                with os.fdopen(fd, "w") as tmp:
                    json.dump(summary, tmp)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                pathlib.Path(tmp_name).replace(path)
            finally:
                pathlib.Path(tmp_name).unlink(missing_ok=True)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def progress_command(command: list[str]) -> list[str]:
    """Make direct pytest invocations report each test, including old -q gates.

    Only known pytest argv is adjusted; shell scripts and other tools retain
    their arguments. Keep the original argv for watchdog marker attribution.
    """
    name = pathlib.Path(command[0]).name
    start = 1 if name in {"pytest", "py.test"} else None
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name):
        for index in range(1, len(command) - 1):
            if command[index : index + 2] == ["-m", "pytest"]:
                start = index + 2
                break
    if start is None:
        return command
    # An explicit final verbosity overrides -q and configured addopts without
    # clearing plugins or test selection. Keep positional args after -- intact.
    end = command.index("--", start) if "--" in command[start:] else len(command)
    return [*command[:end], "--verbosity=1", *command[end:]]


def gate_command(command: list[str]) -> str:
    """The bounded, redacted gate label inherited by its child tree."""
    words = command
    while words and pathlib.Path(words[0]).name in {"uv", "poetry"}:
        if words[1:2] != ["run"]:
            break
        words = words[2:]
    if not is_test(words):
        return ""
    return redact_text(shlex.join(command), max_len=200)[:200]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")
    directory = pathlib.Path(os.environ.get("AUTOP_TOOL_OUTPUT_DIR", "."))
    marker = progress_path(directory, args.command)
    child_env = {
        **os.environ,
        "PYTHONUNBUFFERED": "1",
    }
    gate = gate_command(args.command)
    if gate:
        child_env["AUTOP_GATE_COMMAND"] = gate
    with gate_context(os.environ.get("AUTOP_GUARD_LOG", ""), gate):
        return _run_command(args.command, directory, marker, child_env)


def _run_command(
    command: list[str],
    directory: pathlib.Path,
    marker: pathlib.Path,
    child_env: dict[str, str],
) -> int:
    proc = subprocess.Popen(
        progress_command(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=child_env,
    )
    output = bytearray()
    partial = progress_output_path(marker, f"{os.getpid()}:0")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        progress = partial.open("wb", buffering=0)
    except OSError as exc:
        output.extend(proc.communicate()[0])
        result = OutputCapture(
            directory,
            max_bytes=_env_int("AUTOP_TOOL_OUTPUT_MAX_BYTES", 16_384),
            head_bytes=_env_int("AUTOP_TOOL_OUTPUT_HEAD_BYTES", 4_096),
        )._unsaved(bytes(output), exc)
        print(result.text, end="")
        return proc.returncode
    # Core a7a5bd3/8197c16: unbuffered writes make every accepted chunk
    # available even if the phase watchdog SIGKILLs this wrapper (it is in
    # the agent's process group) before the command reaches EOF.
    progress_error = None
    evidence = progress
    try:
        while True:
            chunk = proc.stdout.read1(65_536)
            if not chunk:
                break
            output.extend(chunk)
            if progress_error is None:
                try:
                    evidence.write(chunk)
                    _record_progress(marker, len(output))
                except OSError as exc:
                    progress_error = exc
    finally:
        try:
            evidence.close()
        except OSError as exc:
            progress_error = progress_error or exc
    returncode = proc.wait()
    capture = OutputCapture(
        directory,
        max_bytes=_env_int("AUTOP_TOOL_OUTPUT_MAX_BYTES", 16_384),
        head_bytes=_env_int("AUTOP_TOOL_OUTPUT_HEAD_BYTES", 4_096),
    )
    result = (
        capture._unsaved(bytes(output), progress_error)
        if progress_error is not None
        else capture.capture(command, bytes(output))
    )
    with contextlib.suppress(OSError):
        partial.unlink(missing_ok=True)
    print(result.text, end="")
    return returncode


if __name__ == "__main__":  # pragma: no cover - covered through main()
    raise SystemExit(main())
