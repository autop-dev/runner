"""The worker's login probe: each configured runtime proves its login (spec 029).

The probe is the call `autop agent status` makes (`agentauth.PROBES`), run the
way a job runs its CLI — the configured binary, this process's environment, a
throwaway working directory — at start, every healthy interval while the
login passes and every failed interval while it fails. Only the exit code,
stdout and stderr are read, and they are reduced to a state and one redacted
line inside `probe` (FR-007): nothing else of the answer is kept, logged or
sent. A runtime is advertised while its last *conclusive* probe passed; an
inconclusive answer (network, 5xx, rate limit) leaves readiness as it was. Any
change of a runtime's reported state, inconclusive included, is a change the
worker registers (FR-008). A configured runtime `autop agent status` has no
probe for (`kimi`, which the runner refuses, D34) cannot prove a login: it is
reported `failed` without running anything and is never advertised (FR-005).
"""

from __future__ import annotations

import dataclasses
import datetime
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress

from autop_runner.credentials.env import scrubbed
from autop_runner.executor.provider_auth import classify_probe, redacted_line
from autop_runner.setup import agentauth

# The provider's own login command, for a runner on the host (direct-host).
HOST_LOGIN = {
    "claude": "`claude` then /login",
    "codex": "`codex login`",
    "gemini": "`gemini`",
}


@dataclasses.dataclass(frozen=True)
class ProbeState:
    state: str  # ok | failed | inconclusive
    checked_at: str
    detail: str


class Prober:
    def __init__(
        self,
        runtimes: Sequence[str],
        settings,
        env: Mapping[str, str],
        *,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        clock: Callable[[], float] = time.time,
    ):
        self.runtimes = list(runtimes)
        # The variables a job's CLI never sees (`credentials.env.job_env`):
        # git overrides and the runner's own and GitHub credentials.
        self.env = scrubbed(env)
        self.settings, self.run, self.clock = settings, run, clock
        self.states: dict[str, ProbeState] = {}
        self._conclusive: dict[str, str] = {}  # runtime → last ok | failed
        self._at: dict[str, float] = {}  # runtime → clock() of its last probe
        # runtime → ticket of the last probe started / recorded: a probe that
        # started before the recorded one is stale and never overwrites it.
        self._started: dict[str, int] = {}
        self._recorded: dict[str, int] = {}
        # runtime → ticket of the last conclusive answer recorded: a newer
        # inconclusive one carries no readiness, so it never drops it.
        self._decided: dict[str, int] = {}
        self.changed = False
        # The probe thread and a claim thread's fault re-probe both record;
        # a registration snapshot must never interleave with a record.
        self._lock = threading.Lock()

    def argv(self, runtime: str) -> list[str]:
        cli, *args = agentauth.PROBES[runtime]
        if runtime == "claude":
            binary = self.settings.claude_bin
        else:
            binary = self.settings.provider_bins.get(runtime, runtime)
        return [binary or cli, *args]

    def _run_probe(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if not self.settings.isolation.separate or self.run is not subprocess.run:
            return self.run(argv, **kwargs)
        timeout = kwargs.pop("timeout")
        kwargs.pop("capture_output")
        kwargs.pop("check")
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                self.settings.isolation.kill_process(proc)
            stdout, stderr = proc.communicate()
            raise subprocess.TimeoutExpired(
                argv, timeout, output=stdout, stderr=stderr
            ) from None
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)

    def probe(self, runtime: str) -> ProbeState:
        with self._lock:
            ticket = self._started[runtime] = self._started.get(runtime, 0) + 1
        if runtime not in agentauth.PROBES:
            return self._record(
                runtime, ticket, "failed", f"no login probe for {runtime}"
            )
        workdir = tempfile.mkdtemp(prefix="autop-probe-")
        if self.settings.isolation.separate:
            os.chmod(workdir, 0o2770)
        timed_out = missing = False
        refused = ""  # the OS refused to start it (not executable, …)
        returncode, stdout, stderr = 1, "", ""
        argv = self.argv(runtime)
        try:
            done = self._run_probe(
                argv,
                cwd=workdir,
                env=dict(self.env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=agentauth.CHECK_TIMEOUT,
                **self.settings.isolation.child_kwargs(),
            )
            returncode, stdout, stderr = done.returncode, done.stdout, done.stderr
        except subprocess.TimeoutExpired:
            timed_out = True
        except FileNotFoundError:
            missing = True
        except OSError as exc:
            refused = f"could not run {argv[0]}: {exc.strerror or type(exc).__name__}"
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        state, detail = classify_probe(
            runtime,
            returncode,
            stdout or "",
            stderr or "",
            timed_out=timed_out,
            missing_binary=missing,
        )
        if refused:
            state, detail = "failed", redacted_line(refused)
        return self._record(runtime, ticket, state, detail)

    def _record(self, runtime: str, ticket: int, state: str, detail: str) -> ProbeState:
        """Record a probe's answer unless a later-started probe of the same
        runtime already recorded one (a periodic probe overtaken by a fault
        re-probe): then the newer state stands and is returned. A conclusive
        answer overtaken only by inconclusive ones is still recorded: they
        left readiness as it was, so it is the newest readiness (SC-001)."""
        now = self.clock()
        checked_at = datetime.datetime.fromtimestamp(now, datetime.UTC).isoformat(
            timespec="seconds"
        )
        result = ProbeState(state, checked_at, detail)
        with self._lock:
            if ticket < self._recorded.get(runtime, 0) and (
                state == "inconclusive" or ticket < self._decided.get(runtime, 0)
            ):
                return self.states[runtime]
            self._recorded[runtime] = max(ticket, self._recorded.get(runtime, 0))
            previous = self.states.get(runtime)
            if previous is None or previous.state != state:
                self.changed = True
            self.states[runtime], self._at[runtime] = result, now
            if state != "inconclusive":
                self._conclusive[runtime] = state
                self._decided[runtime] = ticket
        return result

    def probe_all(self, stop=None) -> dict[str, ProbeState]:
        """Probe every runtime in turn; a set `stop` event skips the rest."""
        return {
            runtime: self.probe(runtime)
            for runtime in self.runtimes
            if stop is None or not stop.is_set()
        }

    def ready(self) -> list[str]:
        """Runtimes whose last conclusive probe passed, or that never had one."""
        return [r for r in self.runtimes if self._conclusive.get(r, "ok") == "ok"]

    def failed(self) -> list[str]:
        return [r for r in self.runtimes if self._conclusive.get(r) == "failed"]

    def snapshot(self) -> tuple[list[str], dict[str, dict[str, str]]]:
        """`ready()` and the `runtime_auth` registration field, read together
        under the lock that guards a record; taking it clears `changed`, so a
        state recorded after it is a change still owed."""
        with self._lock:
            self.changed = False
            return self.ready(), {
                runtime: dataclasses.asdict(state)
                for runtime, state in self.states.items()
            }

    def report(self) -> dict[str, dict[str, str]]:
        """The `runtime_auth` registration field; reporting clears `changed`."""
        return self.snapshot()[1]

    def due(self, now: float) -> list[str]:
        healthy = self.settings.agent_probe_interval_seconds
        failing = self.settings.agent_probe_failed_interval_seconds
        due = []
        for runtime in self.runtimes:
            last = self._at.get(runtime)
            failed = self._conclusive.get(runtime) == "failed"
            if last is None or now - last >= (failing if failed else healthy):
                due.append(runtime)
        return due

    def remedy(self, runtime: str, execution: str) -> str:
        if runtime not in agentauth.PROBES:
            return f"remove {runtime} from the runner's runtimes"
        if execution == "container":
            login = f"autop agent auth {runtime}"
        elif execution == "direct-host" and runtime in HOST_LOGIN:
            login = f"sign in with {HOST_LOGIN[runtime]} on the runner host"
        else:
            login = f"sign {runtime} in on the runner"
        state = self.states.get(runtime)
        if state is not None and state.detail == "binary not found":
            # Installing is not enough: the new CLI still needs its login
            # (US2 scenario 8 names the login command for every failure).
            where = (
                "in the runner image"
                if execution == "container"
                else "on the runner host"
            )
            return f"install {self.argv(runtime)[0]} {where}, then {login}"
        return login
