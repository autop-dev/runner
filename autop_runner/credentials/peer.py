"""Identify the process connected to a local Unix socket."""

from __future__ import annotations

import socket
import struct
import subprocess
import sys
from collections.abc import Collection
from pathlib import Path


def peer_pid(conn: socket.socket) -> int | None:
    """Return the connecting process id on Linux or macOS, else ``None``."""
    try:
        if sys.platform.startswith("linux"):
            credentials = conn.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            pid, _uid, _gid = struct.unpack("3i", credentials)
            return pid
        if sys.platform == "darwin":
            # macOS exposes LOCAL_PEERPID at the SOL_LOCAL level.  Python does
            # not define these constants on every supported build.
            value = conn.getsockopt(0, 2, struct.calcsize("i"))
            return struct.unpack("i", value)[0]
    except (AttributeError, OSError, struct.error):
        return None
    return None


def parent_pid(pid: int) -> int | None:
    """Return a live process's parent id, failing closed when unreadable."""
    if pid <= 1:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        parent = int(stat[stat.rfind(b")") + 2 :].split()[1])
    except (IndexError, OSError, ValueError):
        try:
            result = subprocess.run(
                ["/bin/ps", "-o", "ppid=", "-p", str(pid)],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1,
            )
            parent = int(result.stdout.strip()) if result.returncode == 0 else 0
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    return parent if parent > 0 else None


def registered_ancestor(pid: int | None, roots: Collection[int]) -> int | None:
    """Return the registered root in ``pid``'s ancestry, if it is live.

    Shell tools may start a new process session, so a session id alone cannot
    identify every process owned by the agent. Unix peer credentials supply
    the starting pid; following PPIDs keeps the extension within that agent's
    process tree and fails closed on an unreadable or cyclic chain.
    """
    current = pid
    registered = frozenset(roots)
    if not registered:
        return None
    seen: set[int] = set()
    while current is not None and current > 0 and current not in seen:
        if current in registered:
            return current
        seen.add(current)
        current = parent_pid(current)
    return None
