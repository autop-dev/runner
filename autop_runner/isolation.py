"""Container account isolation for the runner and the agents it starts."""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import pathlib
import signal
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass

log = logging.getLogger("autop.runner")

PR_SET_DUMPABLE = 4
PR_SET_KEEPCAPS = 8
_LINUX_CAPABILITY_VERSION_3 = 0x20080522
_CAP_SETGID = 6
_CAP_SETUID = 7
_SIGNAL_HELPER = (
    "import os,sys;"
    "fn=os.killpg if sys.argv[1]=='group' else os.kill;"
    "\ntry: fn(int(sys.argv[2]),int(sys.argv[3]))"
    "\nexcept OSError as exc: os._exit(exc.errno or 1)"
)


class IsolationError(RuntimeError):
    """A named privilege-drop step failed."""

    def __init__(self, step: str):
        self.step = step
        super().__init__(f"agent isolation failed at {step}")


class SharedAccountError(IsolationError):
    def __init__(self):
        self.step = "shared account"
        RuntimeError.__init__(
            self,
            "container cannot separate runner and agent accounts; run `autop runner "
            "setup` or set AUTOP_ALLOW_SHARED_ACCOUNT=1 to accept the risk",
        )


@dataclass(frozen=True)
class Isolation:
    mode: str
    agent_uid: int | None = None
    gid: int | None = None

    @property
    def separate(self) -> bool:
        return self.mode == "separate"

    def child_kwargs(self) -> dict[str, object]:
        """Account arguments accepted by ``subprocess.Popen``/``run``."""
        if not self.separate:
            return {}
        assert self.agent_uid is not None and self.gid is not None
        return {
            "user": self.agent_uid,
            "group": self.gid,
            "extra_groups": [self.gid, 0],
            "umask": 0o002,
        }

    def _signal_as_agent(self, pid: int, sig: int, *, group: bool) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-c",
                _SIGNAL_HELPER,
                "group" if group else "process",
                str(pid),
                str(sig),
            ],
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            **self.child_kwargs(),
        )
        if completed.returncode:
            error = completed.returncode if completed.returncode > 0 else errno.EIO
            raise OSError(error, os.strerror(error))

    def signal_process(self, pid: int, sig: int) -> None:
        """Signal an agent-owned process from an account allowed to do so."""
        if self.separate:
            self._signal_as_agent(pid, sig, group=False)
        else:
            os.kill(pid, sig)

    def signal_process_group(self, pid: int, sig: int) -> None:
        """Signal an agent-owned process group from the agent account."""
        if self.separate:
            self._signal_as_agent(pid, sig, group=True)
        else:
            os.killpg(pid, sig)

    def kill_process(self, proc) -> None:
        if self.separate:
            self.signal_process(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


SHARED = Isolation("shared")
_current = SHARED


class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


def current() -> Isolation:
    return _current


def record(state_dir, boundary: Isolation) -> None:
    """Record only the achieved local boundary for ``runner status``."""
    path = state_dir / "isolation.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"mode": boundary.mode}) + "\n")
    temporary.replace(path)


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _prctl(option: int, value: int) -> None:
    if _libc().prctl(option, value, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _capset() -> None:
    header = _CapHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    mask = (1 << _CAP_SETGID) | (1 << _CAP_SETUID)
    data = (_CapData * 2)(_CapData(mask, mask, 0), _CapData(0, 0, 0))
    if _libc().capset(ctypes.byref(header), ctypes.byref(data)) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _step(name: str, call, *args) -> None:
    try:
        call(*args)
    except (OSError, ValueError) as exc:
        raise IsolationError(name) from exc


def _account_ids(env: Mapping[str, str]) -> tuple[int, int, int] | None:
    names = ("AUTOP_RUNNER_UID", "AUTOP_RUNNER_GID", "AUTOP_AGENT_UID")
    raw = tuple(env.get(name, "").strip() for name in names)
    if not all(raw):
        return None
    try:
        values = tuple(int(value) for value in raw)
    except ValueError as exc:
        raise IsolationError("read account ids") from exc
    if any(value < 0 for value in values):
        raise IsolationError("read account ids")
    return values  # type: ignore[return-value]


def start(
    execution: str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    state_dir: pathlib.Path | None = None,
) -> Isolation:
    """Enter the runner account before any configuration or credential read."""
    global _current
    env = os.environ if env is None else env
    execution = execution or env.get("AUTOP_EXECUTION", "")
    ids = _account_ids(env) if execution == "container" and os.getuid() == 0 else None
    if ids is not None and ids[0] == ids[2]:
        # Equal UIDs are the same security principal, whatever their names.
        ids = None
    if ids is None:
        if execution == "container" and env.get("AUTOP_ALLOW_SHARED_ACCOUNT") != "1":
            raise SharedAccountError()
        _current = SHARED
        if state_dir is not None:
            _step("record isolation mode", record, state_dir, _current)
        if execution == "container":
            log.warning(
                "agent isolation: shared account explicitly allowed by "
                "AUTOP_ALLOW_SHARED_ACCOUNT=1"
            )
        else:
            log.info("agent isolation: shared account")
        return _current

    runner_uid, gid, agent_uid = ids
    if not sys.platform.startswith("linux"):
        raise IsolationError("platform support")
    _step("set supplementary groups", os.setgroups, [gid, 0])
    _step("set runner group", os.setresgid, gid, gid, gid)
    _step("keep capabilities", _prctl, PR_SET_KEEPCAPS, 1)
    _step("set runner user", os.setresuid, runner_uid, runner_uid, runner_uid)
    _step("stop keeping capabilities", _prctl, PR_SET_KEEPCAPS, 0)
    _step("limit capabilities", _capset)
    _step("mark runner non-dumpable", _prctl, PR_SET_DUMPABLE, 0)
    os.umask(0o002)
    _current = Isolation("separate", agent_uid, gid)
    if state_dir is not None:
        _step("record isolation mode", record, state_dir, _current)
    log.info("agent isolation: separate account")
    return _current
