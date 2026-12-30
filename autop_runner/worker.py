"""The claim/heartbeat/execute loop.

One `Worker` owns the process: it registers (reporting only what is ready on
this machine), then runs `slots` claim loops — `slots` is the plane's
effective concurrency for this runner. Each claimed job runs inside a
`LeaseSession`, which

* heartbeats every `heartbeat_seconds` on its own thread, surfacing the
  plane's `cancel_requested` / `drain_requested`, and marking the session
  *lost* on a stale lease so the executor stops before any further effect;
* numbers, redacts and sends events, resending from the plane's expected
  sequence on a gap;
* sends exactly one terminal report, retrying through outages (the plane
  replays a repeated report to the same answer).

Every network call is retried with capped backoff on `PlaneUnavailable`;
claims reuse their request id across retries, so a claim whose response was
lost is returned again instead of leaking a lease. `Incompatible` (426) and
`Unauthorized` stop the whole runner. Stopping (SIGTERM/SIGINT or the plane's
drain) means: claim nothing new, finish what is running, exit.

A claim reply carrying `control_requested` (an upgrade or restart, control
spec 028) stops claiming the same way, but then the worker leaves
`control-request.json` for the host helper, reports `waiting` and idles until
SIGTERM (marker kept) or the request is withdrawn (marker removed).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import logging
import os
import pathlib
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from autop_runner import gitenv, load
from autop_runner.client import (
    Incompatible,
    PlaneClient,
    PlaneError,
    PlaneUnavailable,
    ProfileMismatch,
    SequenceGap,
    StaleLease,
    Unauthorized,
)
from autop_runner.executor import provider_auth
from autop_runner.mobile import probe as mobile_probe
from autop_runner.protocol import (
    AUTHORING_TURN,
    AUTOP_BLOCKERS,
    CONTROL,
    CONTROL_NON_TERMINAL,
    CONTROL_TERMINAL,
    RUNNER_LOAD,
    SETUP_TURN,
)
from autop_runner.redact import MAX_ITEMS, MAX_STRING, redact

log = logging.getLogger("autop.runner")

EXIT_OK = 0
EXIT_UNAUTHORIZED = 4
EXIT_INCOMPATIBLE = 5


@dataclasses.dataclass(frozen=True)
class Outcome:
    state: str  # succeeded | failed | abandoned
    detail: dict[str, Any] = dataclasses.field(default_factory=dict)
    retryable: bool = False
    effect_free: bool = False
    # Per-string and per-collection redaction bounds for this outcome (spec
    # 042 S6.4); None keeps `redact.MAX_STRING` / `redact.MAX_ITEMS`. Only the
    # authoring turn sets them.
    string_cap: int | None = None
    item_cap: int | None = None


class Backoff:
    def __init__(self, sleep: Callable[[float], None], cap: float = 60.0):
        self.sleep, self.cap, self.delay = sleep, cap, 1.0

    def wait(self, stop: threading.Event | None = None) -> None:
        # A real sleep is interruptible by the stop event, so a drain during
        # an outage takes effect at once instead of after up to `cap` seconds.
        if stop is not None and self.sleep is time.sleep:
            stop.wait(self.delay)
        else:
            self.sleep(self.delay)
        self.delay = min(self.cap, self.delay * 2)

    def reset(self) -> None:
        self.delay = 1.0


def retrying(call: Callable[[], Any], stop: threading.Event, sleep) -> Any:
    """Call until it succeeds or raises something other than PlaneUnavailable.
    Gives up (returns None) only if the runner is stopping *and* the call is
    not worth finishing — callers that must finish pass a never-set event."""
    backoff = Backoff(sleep)
    while True:
        try:
            return call()
        except PlaneUnavailable as exc:
            log.warning("%s; retrying", exc)
            if stop.is_set():
                return None
            backoff.wait(stop)
            if stop.is_set():
                return None


# The periodic-probe thread wakes this often to see whether a probe is due.
PROBE_STEP_SECONDS = 15
MOBILE_PROBE_SECONDS = 600

# How long a reclaimed job waits for its own superseded attempt to unwind
# (agent process stop, worktree release) before handing the claim back.
STALE_ATTEMPT_WAIT_SECONDS = 120


class LeaseSession:
    """Everything the executor may do with its job, and nothing more."""

    def __init__(self, client: PlaneClient, job: dict[str, Any], sleep):
        self.client, self.job, self._sleep = client, job, sleep
        self._next = 1
        self._pending: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self.cancel = threading.Event()
        self.drain = threading.Event()
        self.lost = threading.Event()
        # Set on cancel or a lost lease: what a running agent watches (the
        # core's process-registry cancellation, D34).
        self.abort = threading.Event()
        self._done = threading.Event()
        self._beat = threading.Thread(target=self._heartbeats, daemon=True)

    @property
    def packet(self) -> dict[str, Any]:
        return self.job.get("packet") or {}

    def start(self) -> None:
        self._beat.start()

    def _lose(self) -> None:
        self.lost.set()
        self.abort.set()

    def lose(self) -> None:
        """The token broker's stale-lease refusal: this attempt no longer owns
        the job — the same state a stale heartbeat reaches (report nothing)."""
        log.warning("job %s: publishing token fenced; stopping it", self.job["job_id"])
        self._lose()

    def _cancel(self) -> None:
        self.cancel.set()
        self.abort.set()

    def sink(self) -> SessionSink:
        return SessionSink(self)

    def _heartbeats(self) -> None:
        interval = max(1, int(self.job.get("heartbeat_seconds") or 15))
        while not self._done.wait(interval):
            try:
                beat = self.client.heartbeat(self.job)
            except StaleLease as exc:
                log.warning("job %s: %s; stopping it", self.job["job_id"], exc)
                self._lose()
                return
            except PlaneUnavailable as exc:
                log.warning("heartbeat failed: %s", exc)
                continue  # the lease may still be live; keep trying
            if beat.get("cancel_requested"):
                self._cancel()
            if beat.get("drain_requested"):
                self.drain.set()
            # Ship buffered events each tick: live logs stay live, and a runner
            # that dies mid-job has already delivered what it said so far.
            self.flush()

    def emit(self, kind: str, **detail: Any) -> None:
        """Queue one redacted event; flushed in batches and at the end."""
        with self._lock:
            self._pending.append(
                {
                    "sequence": self._next,
                    "kind": kind,
                    "detail": redact(detail, (self.client.token,)),
                }
            )
            self._next += 1
        if len(self._pending) >= 20:
            self.flush()

    def flush(self) -> None:
        # Safe from both the executor and the heartbeat thread: the plane
        # skips sequences it already has, and the backlog is trimmed by the
        # plane's expected sequence, never by what this thread sent.
        with self._lock:
            batch = list(self._pending)
        while batch and not self.lost.is_set():
            try:
                expected = self.client.events(self.job, batch)
            except SequenceGap as gap:
                expected = gap.expected
            except StaleLease:
                self._lose()
                return
            except PlaneUnavailable:
                self._sleep(1)
                continue
            with self._lock:
                self._pending = [e for e in self._pending if e["sequence"] >= expected]
                batch = list(self._pending)
            if batch and batch[0]["sequence"] != expected:
                # The plane expects a sequence we no longer hold; nothing to
                # resend can fix that, so drop the backlog rather than spin.
                log.warning("event backlog cannot satisfy sequence %s", expected)
                with self._lock:
                    self._pending.clear()
                return

    def finish(self, outcome: Outcome) -> str | None:
        self.flush()
        self._done.set()
        if self.lost.is_set():
            return None  # someone else owns the job now; report nothing
        detail = outcome.detail
        run = detail.get("run") if isinstance(detail, dict) else None
        if int(self.job.get("protocol") or 0) < AUTOP_BLOCKERS and isinstance(
            run, dict
        ):
            run = {
                key: value
                for key, value in run.items()
                if key not in {"autop_blockers", "autop_blockers_total"}
            }
            detail = {**detail, "run": run}
        forever = threading.Event()
        try:
            return retrying(
                lambda: self.client.finish(
                    self.job,
                    outcome.state,
                    redact(
                        detail,
                        (self.client.token,),
                        max_string=outcome.string_cap or MAX_STRING,
                        max_items=outcome.item_cap or MAX_ITEMS,
                    ),
                    retryable=outcome.retryable,
                    effect_free=outcome.effect_free,
                ),
                forever,
                self._sleep,
            )
        except StaleLease as exc:
            log.warning("job %s ended elsewhere: %s", self.job["job_id"], exc)
            return None


class SessionSink:
    """The executor's `EventSink`: live run telemetry becomes protocol events
    (`detail` for job metadata, `log` for the activity feed), numbered,
    redacted and flushed each heartbeat like every other event."""

    def __init__(self, session: LeaseSession):
        self.session = session

    def update(self, **fields: Any) -> None:
        self.session.emit("detail", **fields)

    def activity(self, line: str) -> None:
        self.session.emit("log", line=line)


Executor = Callable[[LeaseSession], Outcome]


def run_noop(session: LeaseSession) -> Outcome:
    """`noop`: proves claim → heartbeat → events → complete end to end."""
    duration = float(session.packet.get("duration_seconds", 1))
    session.emit("progress", message="noop started")
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        if session.cancel.is_set() or session.lost.is_set():
            return Outcome("abandoned", {"reason": "cancelled"}, effect_free=True)
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    if session.packet.get("fail"):
        session.emit("log", message="noop asked to fail")
        return Outcome("failed", {"error": "requested failure"})
    session.emit("summary", message="noop finished")
    return Outcome("succeeded", {"result": "noop"})


EXECUTORS: dict[str, Executor] = {"noop": run_noop}


def _control_label(control: dict[str, Any]) -> str:
    """`upgrade to <version>` or the bare action: the request names nothing
    else worth logging."""
    action, version = control.get("action"), control.get("version")
    return f"{action} to {version}" if action == "upgrade" and version else str(action)


def _control_ended(reply: Any) -> bool:
    """A terminal record or `{"state": null}` (no record) ends the wait;
    anything else, `{}` or a null body included, does not (FR-011)."""
    if not isinstance(reply, dict) or "state" not in reply:
        return False
    return reply["state"] is None or reply["state"] in CONTROL_TERMINAL


def interactive_kinds(protocol: int) -> tuple[str, ...]:
    """The kinds the reserved interactive lane claims at a negotiated version.

    Spec 044 US2 (S2.6): `setup_turn` joins `authoring_turn` at 25; below it
    the lane keeps spec 042's single kind so a 23/24 plane never sees a kind
    it would refuse with 422.
    """
    if protocol >= SETUP_TURN:
        return ("authoring_turn", "setup_turn")
    return ("authoring_turn",)


class Worker:
    def __init__(
        self,
        client: PlaneClient,
        report: dict[str, Any] | Callable[[], dict[str, Any]],
        *,
        executors: dict[str, Executor] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        prober=None,
        execution: str = "",
        state_dir: pathlib.Path | None = None,
        repos_dir: pathlib.Path | None = None,
        mobile_profile=None,
        mobile_store: pathlib.Path | None = None,
        mobile_capabilities: list[tuple[str, ...]] | None = None,
        mobile_probe_lock=None,
        mobile_probe_fn=None,
        mobile_inventory_fn=None,
    ):
        self.client = client
        # Where the control marker goes: the credential's directory.
        self.state_dir = state_dir
        self.repos_dir = repos_dir
        # The plane's control request, once a claim reply carried one; set
        # by SIGTERM/SIGINT, which end the idle wait (control spec 028).
        self.control: dict[str, Any] | None = None
        self.signalled = threading.Event()
        # Set synchronously in the signal frame; `signalled` is woken off it.
        self._signal_received = False
        # The marker written and its record; once the wait's cleanup has
        # removed it, a SIGTERM's handler puts it back (control spec 028 S2.2).
        self._marker: tuple[pathlib.Path, dict[str, Any]] | None = None
        self._marker_cleared = False
        # A callable report is re-evaluated on every registration, so it
        # carries the prober's current login states (spec 029).
        self.report = report
        # Terminal reports carry it (spec 029); kept from the last
        # registration so a report never clears the prober's `changed`.
        self.name = "" if callable(report) else str(report.get("name") or "")
        self.prober, self.execution = prober, execution
        self.mobile_profile = mobile_profile
        self.mobile_store = mobile_store
        self.mobile_capabilities = mobile_capabilities
        self.mobile_probe_lock = mobile_probe_lock
        self._mobile_probe = mobile_probe_fn or mobile_probe.probe
        self._mobile_inventory = mobile_inventory_fn or mobile_probe.inventory
        self._mobile_tools: (
            tuple[tuple[str, ...], dict[str, str], dict[str, str]] | None
        ) = None
        self._mobile_probed_at: float | None = None
        self._owed: float | None = None  # when a refused registration was due
        # Bodies taken so far, and how many had been taken when the debt was
        # recorded: only a body taken after it can settle it, so a debt
        # newer than a landing registration survives it (SC-001).
        self._taken = 0
        self._owed_after = 0
        self._debt_lock = threading.Lock()
        # Re-probes in flight after a login fault: no claim goes out until
        # each one's probe and registration finish (FR-013).
        self._reprobing = 0
        # Runtimes whose fault re-probe crashed before it answered: their
        # login is still unproven, so no claim goes out until one completes.
        self._recheck: set[str] = set()
        # Claims admitted and still in flight: a fault is not marked (nor
        # reported) until each lands, so no claim is sent after its report
        # and before its re-probe (FR-013).
        self._claiming = 0
        self._gate = threading.Condition()
        # Held from a claim's stop check until its reply is read: a control
        # reply sets the stop before any other slot can check it (FR-010).
        # Only at protocol >= CONTROL; below it claims stay concurrent (FR-012).
        self._dispatch = threading.Lock()
        # The probe thread and a claim thread's re-probe both register: each
        # body goes out in the order it was taken, so the last one is newest.
        self._register_lock = threading.Lock()
        # A snapshot was taken (clearing the prober's `changed`) but its
        # registration has not landed yet: a re-probe must not claim on it.
        self._unlanded = False
        self.executors = executors or EXECUTORS
        self.sleep = sleep
        self.stop = threading.Event()
        self.exit_code = EXIT_OK
        self.registration: dict[str, Any] = {}
        # job id -> (session, finished) for every attempt this runner is
        # still executing; see `_await_stale`.
        self._live: dict[str, tuple[LeaseSession, threading.Event]] = {}
        self._live_lock = threading.Lock()

    def register(self) -> dict[str, Any] | None:
        """Register, retrying through outages until it succeeds or the runner
        is told to stop (a drain before registration is a clean exit: nothing
        was claimed, so there is nothing to finish)."""

        def send() -> dict[str, Any]:
            with self._register_lock:
                self._taken += 1
                taken = self._taken
                base = self.report() if callable(self.report) else self.report
                body = dict(base)
                if self._mobile_tools is not None:
                    ready, checks, versions = self._mobile_tools
                    body.update(
                        tools_ready=list(ready),
                        tool_checks=dict(checks),
                        tool_versions=dict(versions),
                    )
                self.name = str(body.get("name") or "")
                self._unlanded = True
                registration = self.client.register(body)
                self._unlanded = False
                with self._debt_lock:
                    if taken > self._owed_after:
                        self._owed = None
                return registration

        try:
            self.registration = retrying(send, self.stop, self.sleep) or {}
        except ProfileMismatch:
            self.exit_code = EXIT_INCOMPATIBLE
            self.stop.set()
            raise
        return self.registration or None

    def probe_due(self, now: float | None = None) -> None:
        """Probe due login and mobile state; register only when it changed."""
        prober = self.prober
        now = time.time() if now is None else now
        due = prober.due(now) if prober is not None else []
        for runtime in due:
            prober.probe(runtime)
        mobile_changed = False
        if self.mobile_profile is not None and (
            self._mobile_probed_at is None
            or now - self._mobile_probed_at >= MOBILE_PROBE_SECONDS
        ):
            mobile_changed = self._probe_mobile(now)
        # A re-registration the plane refused is owed until it lands, retried
        # every failed interval rather than every tick.
        retry_seconds = (
            prober.settings.agent_probe_failed_interval_seconds
            if prober is not None
            else MOBILE_PROBE_SECONDS
        )
        retry = self._owed is not None and (now - self._owed >= retry_seconds)
        login_changed = prober is not None and prober.changed
        if not (login_changed or mobile_changed or retry):
            return
        failed = prober.failed() if prober is not None else []
        for runtime in due:
            if runtime in failed:
                self._log_remedy(runtime)
        try:
            self.register()
        except (Unauthorized, Incompatible) as exc:
            log.error("%s", exc)
            self.exit_code = (
                EXIT_UNAUTHORIZED
                if isinstance(exc, Unauthorized)
                else EXIT_INCOMPATIBLE
            )
            self.stop.set()
            return
        except Exception:
            self._owe(now)
            raise
        if login_changed:
            log.info("login state changed: runtimes ready=%s", prober.ready())

    def _probe_mobile(self, now: float) -> bool:
        """Refresh the complete mobile report and the US4 process-local cache."""
        report = self._mobile_probe(self.mobile_profile, flutter_root=self.mobile_store)
        versions = self._mobile_inventory(
            report, self.mobile_profile, self.mobile_store
        )
        tools = (
            tuple(report.capabilities()),
            mobile_probe.checks_map(report),
            versions,
        )
        changed = tools != self._mobile_tools
        self._mobile_tools = tools
        self._mobile_probed_at = now
        if self.mobile_capabilities is not None:
            lock = self.mobile_probe_lock or contextlib.nullcontext()
            with lock:
                self.mobile_capabilities[:] = [tools[0]]
        return changed

    def _owe(self, when: float) -> None:
        """Record a registration debt that only a body taken from now on can
        settle (see `register`)."""
        with self._debt_lock:
            self._owed = when
            self._owed_after = self._taken

    def _log_remedy(self, runtime: str) -> None:
        state = self.prober.states.get(runtime)
        log.warning(
            "%s login failed: %s; fix: %s",
            runtime,
            state.detail if state else "",
            self.prober.remedy(runtime, self.execution),
        )

    def _probes(self, halt: threading.Event) -> None:
        while not (self.stop.is_set() or halt.is_set()):
            halt.wait(PROBE_STEP_SECONDS)
            if self.stop.is_set() or halt.is_set():
                return
            try:
                self.probe_due()
            except Exception:
                log.exception("periodic probe failed")

    def _loads(self, halt: threading.Event) -> None:
        """Post a process-visible sample every interval without sharing the
        claim threads. A missed sample is dropped; the next interval proceeds
        normally."""
        while not (self.stop.is_set() or halt.is_set()):
            halt.wait(load.LOAD_INTERVAL_SECONDS)
            if self.stop.is_set() or halt.is_set():
                return
            try:
                disks = load.runner_disks(
                    self.execution, self.state_dir, self.repos_dir
                )
                self.client.load("runner", load.sample(disks))
            except Exception as exc:  # noqa: BLE001 -- sampling never stops claims
                log.warning("load sample failed: %s", type(exc).__name__)

    def signal_received(self) -> None:
        """SIGTERM/SIGINT: stop claiming and end the idle wait. The receipt
        is recorded before the handler returns, so a terminal reply read
        after it can never remove the marker (control spec 028 S2.2)."""
        self._signal_received = True
        self.stop.set()
        # Set off the signal frame: an Event's lock is not reentrant, and the
        # main thread may hold it inside `signalled.wait`.
        threading.Thread(target=self.signalled.set, daemon=True).start()
        # A SIGTERM after the cleanup's last check still leaves the marker
        # for the helper; raising here would unwind the main thread anywhere.
        try:
            self._restore_marker()
        except OSError as exc:
            log.warning("could not restore the control marker: %s", exc)

    def _restore_marker(self) -> None:
        """Put a cleared marker back. Each restore writes its own part file,
        so a handler that interrupts the cleanup's restore never shares one."""
        if self._marker is None or not self._marker_cleared:
            return
        marker, record = self._marker
        fd, part = tempfile.mkstemp(
            dir=marker.parent, prefix=f".{marker.name}.", suffix=".part"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(record, fh)
            os.replace(part, marker)
        except OSError:
            pathlib.Path(part).unlink(missing_ok=True)
            raise

    def _signalled(self) -> bool:
        return self._signal_received or self.signalled.is_set()

    def run(self, *, max_jobs: int | None = None) -> int:
        """Register, then claim and execute until stopped (or `max_jobs` done)."""
        if self.prober is not None:
            self.prober.probe_all(self.stop)
            if self.stop.is_set():
                log.info("stopped before registering; nothing to drain")
                return EXIT_OK
            for runtime in self.prober.failed():
                self._log_remedy(runtime)
        if self.mobile_profile is not None:
            self._probe_mobile(time.time())
        try:
            reg = self.register()
        except Unauthorized as exc:
            log.error("%s", exc)
            return EXIT_UNAUTHORIZED
        except Incompatible as exc:
            log.error("%s", exc)
            return EXIT_INCOMPATIBLE
        if reg is None:
            log.info("stopped before registering; nothing to drain")
            return EXIT_OK
        caps = reg.get("capabilities") or {}
        log.info(
            "registered: repos=%s runtimes=%s", caps.get("repos"), caps.get("runtimes")
        )
        slots = max(1, int(caps.get("max_concurrent_jobs") or 1))
        budget = _Budget(max_jobs)
        threads = [
            threading.Thread(target=self._loop, args=(budget,), daemon=True)
            for _ in range(slots)
        ]
        # A dedicated protocol-23 lane keeps a conversation responsive even
        # while every ordinary slot is executing backlog work. The plane
        # still enforces one live interactive turn per runner across kinds.
        # A finite run (`--once`) uses ordinary claims: an empty filtered
        # poll must not reserve its last budget token and strand the
        # ordinary loop. From 25 the lane also asks for `setup_turn`; an
        # older plane rejects unknown kinds with 422, so the list is by the
        # negotiated version, never by this runner's maximum.
        if max_jobs is None and int(reg.get("protocol") or 0) >= AUTHORING_TURN:
            threads.append(
                threading.Thread(
                    target=self._loop,
                    args=(budget, list(interactive_kinds(int(reg["protocol"])))),
                    daemon=True,
                )
            )
        halt = threading.Event()
        if int(reg.get("protocol") or 0) >= RUNNER_LOAD:
            threading.Thread(target=self._loads, args=(halt,), daemon=True).start()
        if self.prober is not None or self.mobile_profile is not None:
            threading.Thread(target=self._probes, args=(halt,), daemon=True).start()
        for t in threads:
            t.start()
        try:
            for t in threads:
                t.join()
        finally:
            halt.set()
        if (
            self.control is not None
            and not self._signalled()
            and self.exit_code == EXIT_OK
        ):
            return self._await_control()
        return self.exit_code

    def _await_control(self) -> int:
        """Every job has finished: leave the marker for the host helper,
        report `waiting` every claim interval and claim nothing. SIGTERM (the
        helper stopping this runner) exits keeping the marker; a withdrawn or
        finished request exits removing it, so the restarted runner claims."""
        from autop_runner.cli import MARKER_FILE

        control = self.control or {}
        record = {
            "action": control.get("action"),
            "mode": control.get("mode"),
            "version": control.get("version"),
            "runner_id": self.registration.get("runner_id"),
            "written_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        # No state directory (an embedded worker): no helper reads a marker.
        marker = self.state_dir / MARKER_FILE if self.state_dir else None
        if marker is not None:
            # Written aside and renamed: the helper never reads half a record.
            part = marker.with_name(f".{MARKER_FILE}.part")
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(record, fh)
            os.chmod(part, 0o600)  # a leftover part file keeps its old mode
            os.replace(part, marker)
            self._marker = (marker, record)
        log.info("waiting for the host helper to %s", _control_label(control))
        wait = int(self.registration.get("claim_wait_seconds") or 30)
        while True:
            try:
                reply = retrying(
                    lambda: self.client.control_report("waiting"),
                    self.signalled,
                    self.sleep,
                )
            except (Unauthorized, Incompatible) as exc:
                log.error("%s", exc)
                # SIGTERM during the refused report still wins (S2.2).
                if self._signalled():
                    return EXIT_OK
                if isinstance(exc, Unauthorized):
                    return EXIT_UNAUTHORIZED
                return EXIT_INCOMPATIBLE
            except PlaneError as exc:
                # Any other refusal: stay idle and report again next interval.
                log.warning("%s; still waiting", exc)
                reply = {"state": "waiting"}
            # SIGTERM wins over any reply, even a terminal one that raced it:
            # the helper stopping this runner reads the marker next.
            if self._signalled():
                return EXIT_OK
            if _control_ended(reply):
                if marker is not None:
                    marker.unlink(missing_ok=True)
                    # From here a SIGTERM's handler restores the marker; one
                    # that landed between the check above and the unlink is
                    # caught by this second check.
                    self._marker_cleared = True
                    if self._signalled():
                        self._restore_marker()
                        return EXIT_OK
                log.info("the control request ended (%s); exiting", reply["state"])
                return EXIT_OK
            if not isinstance(reply, dict) or reply.get("state") not in (
                CONTROL_NON_TERMINAL
            ):
                # Neither in flight nor ended (`{}`, a null body, an unknown
                # state): never a reason to exit, so report again next interval.
                log.warning("an unreadable control reply; still waiting")
            # A real wait wakes on SIGTERM; a test's fake sleep returns.
            if self.sleep is time.sleep:
                self.signalled.wait(wait)
            else:
                self.sleep(wait)
            if self._signalled():
                return EXIT_OK

    def _loop(self, budget: _Budget, kinds: list[str] | None = None) -> None:
        wait = int(self.registration.get("claim_wait_seconds") or 30)
        # A claim the plane may have leased but whose reply never landed: a
        # hold must not orphan that lease, so the next claim replays its id.
        pending: str | None = None
        while not self.stop.is_set() and budget.take():
            if not self._settle_owed():
                budget.give_back()
                return
            request_id = pending = pending or f"claim-{uuid.uuid4()}"
            try:
                reply = retrying(
                    lambda rid=request_id: (
                        self._claim(wait, rid)
                        if kinds is None
                        else self._claim(wait, rid, kinds)
                    ),
                    self.stop,
                    self.sleep,
                )
            except _Held:
                # A fault was marked or a debt recorded since the gate let
                # this claim through: settle it, then replay the same claim.
                budget.give_back()
                continue
            except Unauthorized as exc:
                log.error("%s", exc)
                self.exit_code = EXIT_UNAUTHORIZED
                self.stop.set()
                return
            except Incompatible as exc:
                log.error("%s", exc)
                self.exit_code = EXIT_INCOMPATIBLE
                self.stop.set()
                return
            pending = None
            if reply is None:
                budget.give_back()
                return
            if reply.get("drain_requested"):
                log.info("Autop asked this runner to drain; stopping")
                self.stop.set()
                budget.give_back()
                return
            if reply.get("control_requested"):
                # `_claim` set the stop before another slot could claim.
                log.info(
                    "Autop asked this runner to %s; "
                    "finishing current jobs and claiming nothing new",
                    _control_label(self.control),
                )
                budget.give_back()
                return
            job = reply.get("job")
            if job is None:
                budget.give_back()
                continue
            self.execute(job)

    def execute(self, job: dict[str, Any]) -> str | None:
        session = LeaseSession(self.client, job, self.sleep)
        if gitenv.identity(job) is None:
            # Spec 027: without the plane's identity a commit would name this
            # machine's; refuse before a worktree, token or agent is touched.
            return session.finish(
                Outcome("abandoned", {"reason": "no git identity"}, effect_free=True)
            )
        executor = self.executors.get(job["kind"])
        if executor is None:
            # Nothing ran, so nothing happened: hand it back for a runner that
            # knows this kind.
            return session.finish(
                Outcome(
                    "abandoned",
                    {
                        "reason": f"unsupported kind {job['kind']}",
                        "runner_name": self.name,
                    },
                    effect_free=True,
                )
            )
        session.start()
        entry = (session, threading.Event())
        with self._live_lock:
            stale = self._live.get(job["job_id"])
            self._live[job["job_id"]] = entry
        try:
            if stale is not None and not self._await_stale(job, stale):
                outcome = Outcome(
                    "abandoned",
                    {
                        "reason": "worktree in use by another job: a stale "
                        "attempt of this job did not stop in time"
                    },
                    effect_free=True,
                )
            else:
                try:
                    outcome = executor(session)
                except gitenv.UnsafeRepositoryConfig as exc:
                    outcome = Outcome("failed", {"reason": str(exc)})
                except Exception as exc:
                    log.exception("job %s crashed", job["job_id"])
                    outcome = Outcome("failed", {"error": type(exc).__name__})
        finally:
            with self._live_lock:
                if self._live.get(job["job_id"]) is entry:
                    del self._live[job["job_id"]]
            entry[1].set()
        if session.drain.is_set():
            self.stop.set()
        outcome = dataclasses.replace(
            outcome, detail={**outcome.detail, "runner_name": self.name}
        )
        runtime = provider_auth.fault_runtime(outcome.detail)
        fault = bool(runtime) and self.prober is not None
        if fault:
            # Held before the report goes out, so no claim admitted after it
            # can precede the re-probe (FR-013).
            self._hold_claims()
        try:
            state = session.finish(outcome)
            log.info("job %s (%s) → %s", job["job_id"], job["kind"], state or "lost")
        finally:
            if fault:
                self._reprobe(runtime, held=True)
        return state

    def _claim(
        self, wait: int, request_id: str, kinds: list[str] | None = None
    ) -> dict[str, Any] | None:
        """Send one claim, admitted under the gate lock that marks a fault:
        a claim never goes out while a re-probe or a debt is pending, and
        each retry is admitted again. It counts as in flight until it lands,
        so a fault marked meanwhile waits for it (see `_hold_claims`). None
        once stopping. At protocol >= CONTROL one slot claims at a time, from
        its stop check until a control reply has set the stop, so no claim
        goes out after one (FR-010); below it the plane never sends one, and
        idle slots claim at once as before (FR-012)."""
        serial = int(self.registration.get("protocol") or 0) >= CONTROL
        with self._dispatch if serial else contextlib.nullcontext():
            with self._gate:
                if self.stop.is_set():
                    return None
                if self._reprobing or self._owed is not None or self._recheck:
                    raise _Held
                self._claiming += 1
            try:
                reply = self.client.claim(
                    wait_seconds=wait,
                    request_id=request_id,
                    **({"kinds": kinds} if kinds is not None else {}),
                )
                if reply and reply.get("control_requested"):
                    self.control = reply["control_requested"]
                    self.stop.set()
                return reply
            finally:
                with self._gate:
                    self._claiming -= 1
                    self._gate.notify_all()

    def _hold_claims(self) -> None:
        """Admit no new claim, then wait out every claim already admitted:
        none is sent after the fault's report and before its re-probe."""
        with self._gate:
            self._reprobing += 1
            self._gate.wait_for(lambda: not self._claiming)

    def _settle_owed(self) -> bool:
        """Claim nothing while a re-registration is owed: the plane would still
        offer a runtime whose login failed (FR-013, SC-001). Retries until it
        lands, and waits out every re-probe in flight; a re-probe that crashed
        is run again first, so the debt goes out with its answer. False when
        the runner is stopping."""
        backoff = Backoff(self.sleep)
        while True:
            with self._gate:
                while self._reprobing and not self.stop.is_set():
                    self._gate.wait(1.0)
                recheck = sorted(self._recheck)
            if self.stop.is_set():
                return False
            if recheck:
                for runtime in recheck:
                    self._reprobe(runtime)
                with self._gate:
                    crashed = bool(self._recheck)
                if crashed:
                    backoff.wait(self.stop)
                continue
            if self._owed is None:
                return True
            try:
                self.register()
            except (Unauthorized, Incompatible) as exc:
                log.error("%s", exc)
                self.exit_code = (
                    EXIT_UNAUTHORIZED
                    if isinstance(exc, Unauthorized)
                    else EXIT_INCOMPATIBLE
                )
                self.stop.set()
                return False
            except Exception:
                log.exception("owed re-registration refused; holding claims")
                backoff.wait(self.stop)
                continue
            # `register` settled the debt unless a newer one was recorded.

    def _reprobe(self, runtime: str, *, held: bool = False) -> None:
        """A job died on `runtime`'s login: prove it again before the next
        claim, and re-register at once if it no longer passes (FR-013). The
        terminal report is already sent; nothing here can hold it. A refused
        registration is owed: no claim goes out until it lands, nor while
        this runs; a probe that crashed is owed too (see `_settle_owed`).
        `held`: the caller already holds claims for it."""
        if not held:
            self._hold_claims()
        with self._gate:
            self._recheck.discard(runtime)
        probed = False
        try:
            state = self.prober.probe(runtime).state
            probed = True
            log.warning(
                "provider login fault on %s: re-probed → %s%s",
                runtime,
                state,
                " (transient)" if state == "ok" else "",
            )
            if state == "failed":
                self._log_remedy(runtime)
            # A concurrent registration may have snapshotted this state and
            # cleared `changed` while its request is still in flight: wait it
            # out under the lock, and register again unless it landed.
            with self._register_lock:
                owed = self.prober.changed or self._unlanded
            if owed:
                self.register()
        except Exception:
            if probed:
                self._owe(time.time())  # `probe_due` sends it again
            else:
                with self._gate:
                    self._recheck.add(runtime)
            log.exception("login re-probe of %s failed", runtime)
        finally:
            with self._gate:
                self._reprobing -= 1
                self._gate.notify_all()

    def _await_stale(
        self, job: dict[str, Any], stale: tuple[LeaseSession, threading.Event]
    ) -> bool:
        """A claim handed back a job this runner is still executing: its
        older attempt lost the lease (a sleep or outage expired it, and the
        plane requeued the job), but its agent may not have noticed yet and
        still holds the worktree. Re-running at once found the checkout busy
        and spent every remaining attempt in seconds (web#23). The plane
        already fenced the old attempt, so stop it and wait — the new lease
        heartbeats meanwhile — for it to release before this one starts."""
        old, finished = stale
        log.warning(
            "job %s: reclaimed while an older attempt is still running; "
            "stopping it first",
            job["job_id"],
        )
        old._lose()
        return finished.wait(STALE_ATTEMPT_WAIT_SECONDS)


class _Held(Exception):
    """A claim lost its admission: a fault re-probe or a debt is pending."""


class _Budget:
    """Optional cap on jobs to run (tests, `--once`); None = unlimited."""

    def __init__(self, limit: int | None):
        self._left = limit
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self._left is None:
                return True
            if self._left <= 0:
                return False
            self._left -= 1
            return True

    def give_back(self) -> None:
        with self._lock:
            if self._left is not None:
                self._left += 1
