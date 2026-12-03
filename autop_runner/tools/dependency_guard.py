"""Serialize dependency installs and stop installers that go silent.

This module is launched only by receiver-created ``pnpm``/``npm``/``pip``
wrappers.  It deliberately proxies the real command's streams rather than
capturing them: the coding runtime still receives normal tool output, while a
silent store-lock wait cannot consume the full agent wall-clock budget.
"""

from __future__ import annotations

import fcntl
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

INSTALL_IDLE_TIMEOUT_EXIT = 124
INSTALL_LOCK_TIMEOUT_EXIT = 75
_INSTALLERS = frozenset({"pnpm", "npm", "pip", "pip3"})
_INSTALL_SUBCOMMANDS = frozenset({"install", "i", "ci"})


def is_dependency_install(executable: str, arguments: list[str]) -> bool:
    """Whether one wrapped package-manager invocation mutates dependencies."""
    name = Path(executable).name.lower()
    return name in _INSTALLERS and any(
        argument.lower() in _INSTALL_SUBCOMMANDS for argument in arguments
    )


def _lock(lock_path: Path, wait_seconds: float):
    """Acquire one machine-local advisory lock without waiting forever."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def _forward(stream, chunk: bytes) -> None:
    stream.buffer.write(chunk)
    stream.buffer.flush()


def run_install(
    command: list[str],
    *,
    lock_path: Path,
    idle_timeout_seconds: float,
    lock_wait_seconds: float,
) -> int:
    """Run an already-recognized install under the shared lock and idle cap."""
    handle = _lock(lock_path, lock_wait_seconds)
    if handle is None:
        print("autop: dependency install lock wait timed out", file=sys.stderr)
        return INSTALL_LOCK_TIMEOUT_EXIT
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        selector = selectors.DefaultSelector()
        assert process.stdout is not None and process.stderr is not None
        selector.register(process.stdout, selectors.EVENT_READ, sys.stdout)
        selector.register(process.stderr, selectors.EVENT_READ, sys.stderr)
        last_output = time.monotonic()
        idle = False
        while selector.get_map():
            remaining = max(
                0.0, idle_timeout_seconds - (time.monotonic() - last_output)
            )
            for key, _events in selector.select(timeout=min(0.1, remaining)):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                _forward(key.data, chunk)
                last_output = time.monotonic()
            if time.monotonic() - last_output >= idle_timeout_seconds:
                idle = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (PermissionError, ProcessLookupError):
                    # Some constrained test/host environments forbid a
                    # process-group signal even to the direct child. The
                    # child kill still releases the serialized install lock.
                    process.kill()
                # Descendants can retain an inherited pipe after the direct
                # installer exits. Do not wait for their EOF after the bounded
                # idle deadline has expired.
                break
        selector.close()
        if idle:
            process.stdout.close()
            process.stderr.close()
        process.wait()
        if idle:
            elapsed = max(0, round(idle_timeout_seconds))
            print(
                f"autop: dependency install idle timeout after {elapsed}s",
                file=sys.stderr,
            )
            return INSTALL_IDLE_TIMEOUT_EXIT
        return process.returncode
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def main(argv: list[str]) -> int:
    """Run the real executable directly unless this is an install form."""
    if len(argv) < 3:
        return 2
    executable, raw_lock_path, raw_idle_seconds, *arguments = argv
    if not is_dependency_install(executable, arguments):
        os.execv(executable, [executable, *arguments])
    try:
        idle_seconds = float(raw_idle_seconds)
    except ValueError:
        return 2
    return run_install(
        [executable, *arguments],
        lock_path=Path(raw_lock_path),
        idle_timeout_seconds=max(0.01, idle_seconds),
        lock_wait_seconds=max(0.0, idle_seconds * 2),
    )


if __name__ == "__main__":  # pragma: no cover - exercised through wrappers
    raise SystemExit(main(sys.argv[1:]))
