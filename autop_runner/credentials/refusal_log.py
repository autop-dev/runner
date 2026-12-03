"""Best-effort guard-refusal evidence for the current runner-owned run."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from typing import TypedDict

from autop_runner.redact import redact_text

_GATE_CONTEXT_SUFFIX = ".gate"
_GATE_CONTEXT_LIMIT = 65_536


class _GateContext(TypedDict):
    gate: str
    token: str
    owner_pid: int


def _gate_context_path(log_path: str) -> pathlib.Path:
    return pathlib.Path(log_path + _GATE_CONTEXT_SUFFIX)


def _gate_context_lock_path(log_path: str) -> pathlib.Path:
    return pathlib.Path(log_path + _GATE_CONTEXT_SUFFIX + ".lock")


def _atomic_write(path: pathlib.Path, content: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        pathlib.Path(temporary).replace(path)
    finally:
        pathlib.Path(temporary).unlink(missing_ok=True)


def _read_contexts(path: pathlib.Path) -> list[_GateContext]:
    payload = path.read_bytes()
    if len(payload) > _GATE_CONTEXT_LIMIT:
        return []
    value = json.loads(payload)
    if not isinstance(value, dict):
        return []
    raw_contexts = value.get("contexts")
    if not isinstance(raw_contexts, list):
        raw_contexts = [value]
    return [
        {
            "gate": item["gate"],
            "token": item["token"],
            "owner_pid": item["owner_pid"],
        }
        for item in raw_contexts
        if isinstance(item, dict)
        and isinstance(item.get("gate"), str)
        and isinstance(item.get("token"), str)
        and isinstance(item.get("owner_pid"), int)
        and not isinstance(item.get("owner_pid"), bool)
        and item["owner_pid"] > 0
    ]


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _parent_pid(pid: int) -> int:
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
        return int(stat[stat.rfind(")") + 2 :].split()[1])
    except (IndexError, OSError, ValueError):
        result = subprocess.run(
            ["/bin/ps", "-o", "ppid=", "-p", str(pid)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
        )
        return int(result.stdout.strip()) if result.returncode == 0 else 0


def _ancestor_pids() -> set[int]:
    ancestors: set[int] = set()
    pid = os.getpid()
    while pid > 0 and pid not in ancestors:
        ancestors.add(pid)
        pid = _parent_pid(pid)
    return ancestors


def _context_gate(log_path: str) -> str:
    try:
        contexts = _read_contexts(_gate_context_path(log_path))
        ancestors = _ancestor_pids()
        for context in reversed(contexts):
            owner_pid = context["owner_pid"]
            if owner_pid in ancestors and _process_alive(owner_pid):
                return context["gate"]
        return ""
    except (
        OSError,
        RecursionError,
        subprocess.SubprocessError,
        TypeError,
        ValueError,
    ):
        return ""


@contextlib.contextmanager
def gate_context(log_path: str, gate: str) -> Iterator[None]:
    """Best-effort process-independent context for one wrapped gate."""
    if not log_path or not gate:
        yield
        return
    path = _gate_context_path(log_path)
    lock_path = _gate_context_lock_path(log_path)
    token = secrets.token_hex(16)
    owner_pid = os.getpid()
    published = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                contexts = _read_contexts(path)
            except (OSError, RecursionError, TypeError, ValueError):
                contexts = []
            contexts = [
                context for context in contexts if _process_alive(context["owner_pid"])
            ]
            contexts.append({"gate": gate, "token": token, "owner_pid": owner_pid})
            payload = json.dumps({"contexts": contexts}).encode() + b"\n"
            _atomic_write(path, payload)
            published = True
    except (OSError, RecursionError, TypeError, ValueError):
        pass
    try:
        yield
    finally:
        if published:
            try:
                with lock_path.open("a+") as lock:
                    os.fchmod(lock.fileno(), 0o600)
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    contexts = [
                        item for item in _read_contexts(path) if item["token"] != token
                    ]
                    if not contexts:
                        path.unlink(missing_ok=True)
                    else:
                        payload = json.dumps({"contexts": contexts}).encode() + b"\n"
                        _atomic_write(path, payload)
            except (OSError, RecursionError, TypeError, ValueError):
                pass


def append_refusal(guard: str, operation: str, message: str) -> None:
    """Append one record without ever changing the guard's refusal behavior."""
    try:
        path = os.environ.get("AUTOP_GUARD_LOG", "")
        if not path:
            return
        gate = os.environ.get("AUTOP_GATE_COMMAND", "") or _context_gate(path)
        record = {
            "guard": guard[:80],
            "operation": redact_text(operation, max_len=500),
            "message": redact_text(message.rstrip("\n"), max_len=4_000),
            "gate": redact_text(gate, max_len=1_000),
        }
        line = (json.dumps(record, ensure_ascii=True) + "\n").encode()
        descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
    except Exception:  # noqa: BLE001 - telemetry must never affect the refusal
        return


def main(argv: list[str] | None = None) -> int:
    values = sys.argv[1:] if argv is None else argv
    if len(values) == 3:
        append_refusal(*values)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
