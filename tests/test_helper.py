"""The host helper (control spec 028 US6): a fake docker, a fake plane client
and a fake clock; no subprocess, no network."""

import contextlib
import datetime
import fcntl
import json
import logging
import os
import pathlib
import signal
import socket
import subprocess
import threading
import time

import httpcore
import httpx
import pytest

from autop_runner import credstore
from autop_runner.client import PlaneClient, PlaneUnavailable, Unauthorized
from autop_runner.setup import helper, hygiene
from autop_runner.setup.layout import layout

TOKEN = "arc_" + "s3cr3t" * 6
# The plane's reply to `started`: the record it moved to `running`.
RUNNING = {"state": "running", "action": "restart", "mode": "safe", "target": None}
REGISTERED = "runner-1  | registered: repos=['autop-dev/atc-alpha'] runtimes=['claude']"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Docker:
    """`docker compose …` with a runner that registers unless told otherwise."""

    def __init__(
        self, *, registers=True, fail=None, on_call=None, says=None, df=None, sizes=""
    ):
        self.registers, self.fail, self.on_call = registers, fail, on_call
        self.says = says
        # `exec … df -Pk /` inside the runner (`None`: the runner is stopped)
        # and `docker system df`'s answer.
        self.df, self.sizes = df, sizes
        self.argvs: list[list[str]] = []
        self.timeouts: list[float | None] = []

    def __call__(self, argv, **kwargs):
        self.argvs.append(list(argv))
        self.timeouts.append(kwargs.get("timeout"))
        if self.on_call is not None:
            self.on_call(list(argv))
        if "exec" in argv:
            if self.df is None:
                out = 'service "runner" is not running\n'
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr=out)
            return subprocess.CompletedProcess(argv, 0, stdout=self.df, stderr="")
        if argv[:3] == ["docker", "system", "df"]:
            return subprocess.CompletedProcess(argv, 0, stdout=self.sizes, stderr="")
        if self.fail and self.fail in argv:
            out = self.says or (
                f"Error response from daemon: cannot {self.fail} the runner\n"
            )
            return subprocess.CompletedProcess(argv, 1, stdout=out, stderr="")
        out = ""
        if "ps" in argv:
            out = "c0ffee\n"
        elif "{{.State.StartedAt}}" in argv:
            out = "2026-10-11T10:00:00.1Z\n"
        elif "logs" in argv and self.registers:
            out = REGISTERED + "\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    def system_dfs(self):
        return sum(argv[:3] == ["docker", "system", "df"] for argv in self.argvs)

    def mutations(self):
        return [a[4:] for a in self.argvs if a[4:5] in (["stop"], ["up"], ["down"])]


class Plane:
    """The client factory and the client: replies queued, outages by flag."""

    def __init__(
        self,
        *,
        replies=(),
        state=None,
        down=False,
        poll_error=None,
        refuse=None,
        clock=None,
    ):
        self.replies = list(replies)
        self.state = state or {"state": None, "actionable": False}
        self.down, self.poll_error, self.refuse = down, poll_error, refuse
        # With a clock, an outage costs each attempt its whole request timeout.
        self.clock, self.timeout = clock, None
        self.tokens: list[str] = []
        self.reports: list[dict] = []
        self.attempts: list[str] = []
        self.attempted_at: list[float] = []
        self.timeouts: list[float] = []
        self.polls = 0
        self.loads: list[dict] = []

    def __call__(self, url, token, timeout=None, trace=None):
        self.tokens.append(token)
        self.timeout = timeout
        if timeout is not None:
            self.timeouts.append(timeout)
        return self

    def control_report(self, state, **detail):
        self.attempts.append(state)
        if self.clock is not None:
            self.attempted_at.append(self.clock.now)
        if self.down:
            if self.clock is not None:
                self.clock.sleep(self.timeout)
            raise PlaneUnavailable("cannot reach Autop: ConnectError")
        if self.refuse is not None:
            raise self.refuse
        self.reports.append({"state": state, **detail})
        return self.replies.pop(0) if self.replies else {"state": state}

    def load(self, source, sample):
        self.loads.append({"source": source, "sample": sample})

    def control_state(self):
        self.polls += 1
        if self.poll_error is not None:
            raise self.poll_error
        return self.state

    def close(self):
        pass


@pytest.fixture
def world(tmp_path):
    previous_home = os.environ.get("HOME")
    os.environ["HOME"] = str(tmp_path)
    try:
        spot = layout("container", root=tmp_path / ".autop", home=tmp_path / "autop")
        spot.state.mkdir(parents=True)
        spot.host_state.mkdir(parents=True)
        credstore.save(
            spot.credential,
            credstore.Credential(
                url="https://api.autop.test", runner_id="r-1", token=TOKEN
            ),
        )
        (spot.host_state / helper.HELPER).write_text(
            json.dumps({"installer": "uv", "autop": "/x/autop", "version": "0.2.2"})
        )
        yield spot
    finally:
        if previous_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = previous_home


def make(spot, docker, plane, clock=None, execv=None, killpg=None, **kw):
    clock = clock or Clock()

    def never(*_args):
        raise AssertionError("a restart never re-executes")

    def no_wizard_alive(*_args):
        raise AssertionError("no surviving wizard is signalled")

    execv = execv or never

    return helper.Helper(
        spot,
        home=spot.state.parent,
        run=docker,
        client=plane,
        sleep=clock.sleep,
        clock=clock,
        execv=execv,
        wizard=docker,
        killpg=killpg or no_wizard_alive,
        **kw,
    )


def mark(spot, **over):
    marker = spot.state / helper.MARKER
    body = {
        "action": "restart",
        "mode": "safe",
        "version": None,
        "runner_id": "r-1",
        "written_at": "2026-10-11T10:00:00+00:00",
        **over,
    }
    marker.write_text(json.dumps(body))
    return marker


def test_a_safe_restart_marker_reports_started_stops_starts_and_reports_succeeded(
    world,
):
    marker = mark(world)
    seen: list[bool] = []
    docker = Docker(
        on_call=lambda argv: "stop" in argv and seen.append(marker.exists())
    )
    plane = Plane(replies=[RUNNING])
    assert make(world, docker, plane).once() == "succeeded"
    compose = ["docker", "compose", "-f", str(world.compose)]
    assert docker.argvs[0] == [*compose, "stop"]
    assert docker.argvs[1] == [*compose, "up", "-d"]
    assert any("logs" in argv for argv in docker.argvs[2:])
    assert docker.mutations() == [["stop"], ["up", "-d"]]
    assert seen == [False]  # the marker is gone before the runner stops
    assert not marker.exists()
    assert plane.reports == [
        {"state": "started", "from_version": "0.2.2", "to_version": None},
        {"state": "succeeded", "to_version": None},
    ]
    assert plane.polls == 0


def test_an_actionable_force_restart_from_the_poll_stops_with_a_ten_second_grace(
    world,
):
    docker = Docker()
    plane = Plane(
        replies=[{**RUNNING, "mode": "force"}],
        state={
            "state": "requested",
            "action": "restart",
            "mode": "force",
            "target": None,
            "actionable": True,
        },
    )
    assert make(world, docker, plane).once() == "succeeded"
    assert plane.polls == 1
    assert docker.mutations() == [["stop", "-t", "10"], ["up", "-d"]]
    assert [r["state"] for r in plane.reports] == ["started", "succeeded"]


def test_a_pass_without_an_actionable_record_does_nothing(world):
    docker = Docker()
    plane = Plane(state={"state": "requested", "mode": "safe", "actionable": False})
    the = make(world, docker, plane)
    assert [the.once() for _ in range(4)] == [None] * 4
    assert plane.polls == 2  # every other 15 s pass: every 30 s
    assert docker.mutations() == []  # the host sample's reads only
    assert plane.attempts == []


def test_a_restart_that_does_not_register_or_whose_command_fails_reports_failed_without_rollback(
    world,
):
    mark(world)
    docker = Docker(registers=False)
    plane = Plane(replies=[RUNNING])
    assert make(world, docker, plane).once() == "failed"
    assert docker.mutations() == [["stop"], ["up", "-d"]]  # nothing undone
    reason = plane.reports[-1]["reason"]
    assert plane.reports[-1]["state"] == "failed"
    assert reason.startswith("the runner did not register within 90s; ")
    assert f"`docker compose -f {world.compose} logs` shows why" in reason

    mark(world, mode="force")
    docker = Docker(fail="stop")
    plane = Plane(replies=[{**RUNNING, "mode": "force"}])
    assert make(world, docker, plane).once() == "failed"
    assert docker.mutations() == [["stop", "-t", "10"]]  # no `up` after a failure
    assert plane.reports[-1] == {
        "state": "failed",
        "reason": "docker compose stop failed: "
        "Error response from daemon: cannot stop the runner",
    }


def test_a_failure_line_quoting_a_secret_reaches_the_failed_report_redacted(
    world, caplog
):
    caplog.set_level(logging.DEBUG)
    leaked = "autop_runner_" + "x" * 32
    mark(world)
    docker = Docker(
        fail="stop",
        says=f"error: bad env RUNNER={TOKEN} AUTOP_RUNNER_TOKEN={leaked} "
        f"in {world.credential}\n",
    )
    plane = Plane(replies=[RUNNING])
    assert make(world, docker, plane).once() == "failed"
    assert plane.reports[-1] == {
        "state": "failed",
        "reason": "docker compose stop failed: error: bad env RUNNER=[redacted] "
        "AUTOP_RUNNER_TOKEN=[redacted] in [redacted]",
    }
    for secret in (TOKEN, leaked, str(world.credential)):
        assert secret not in json.dumps(plane.reports)
        assert secret not in caplog.text


@pytest.mark.parametrize("reply", [{"state": "cancelled"}, {"state": None}])
def test_a_terminal_started_reply_skips_the_action(world, reply):
    marker = mark(world)
    docker = Docker()
    plane = Plane(replies=[reply])
    assert make(world, docker, plane).once() == "skipped"
    assert not marker.exists()
    assert docker.argvs == []
    assert [r["state"] for r in plane.reports] == ["started"]


def test_the_running_record_not_a_stale_marker_decides_what_runs(world):
    mark(world, mode="safe")  # left over; the plane's record is a forced restart
    docker = Docker()
    plane = Plane(replies=[{"state": "running", "action": "restart", "mode": "force"}])
    assert make(world, docker, plane).once() == "succeeded"
    assert docker.mutations() == [["stop", "-t", "10"], ["up", "-d"]]

    mark(world)  # the plane's running record is something this helper cannot do
    docker = Docker()
    plane = Plane(replies=[{"state": "running", "action": "rebuild", "mode": "safe"}])
    assert make(world, docker, plane).once() == "failed"
    assert docker.argvs == []
    assert plane.reports[-1] == {
        "state": "failed",
        "reason": "invalid control request: unknown action",
    }

    mark(world)  # nor an upgrade the record names no version for
    docker = Docker()
    plane = Plane(replies=[{"state": "running", "action": "upgrade", "mode": "safe"}])
    assert make(world, docker, plane).once() == "failed"
    assert docker.argvs == []
    assert plane.reports[-1] == {
        "state": "failed",
        "reason": "invalid control request: an upgrade names no version",
    }


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        ({"state": "running", "mode": "safe"}, "no action"),
        ({"state": "running", "action": "restart"}, "no mode"),
        ({"state": "running"}, "no action"),
    ],
)
def test_a_running_record_missing_action_or_mode_is_refused_not_filled_from_the_marker(
    world, reply, why
):
    marker = mark(world)  # a valid marker must not stand in for the plane's record
    docker = Docker()
    plane = Plane(replies=[reply])
    assert make(world, docker, plane).once() == "failed"
    assert not marker.exists()
    assert docker.argvs == []
    assert plane.reports[-1] == {
        "state": "failed",
        "reason": f"invalid control request: {why}",
    }


def test_a_refused_started_report_is_no_permission_even_for_a_marker(world):
    """The minute's fallback covers an unreachable plane only: a plane that
    answered and refused (a revoked credential) never lets the marker act."""
    marker = mark(world)
    docker = Docker()
    plane = Plane(refuse=Unauthorized("the runner credential was rejected; re-enroll"))
    assert make(world, docker, plane).once() == "skipped"
    assert plane.attempts == ["started"]  # not retried
    assert docker.argvs == []
    assert not marker.exists()

    # A credential file that is JSON but no credential: refused, not a crash.
    marker = mark(world)
    world.credential.write_text("[]")
    docker, plane = Docker(), Plane()
    assert make(world, docker, plane).once() == "skipped"
    assert plane.attempts == []
    assert docker.argvs == []


def test_an_unreachable_plane_delays_started_one_minute_then_proceeds_for_a_marker_only_and_drops_terminal_reports_after_ten(  # noqa: E501
    world, caplog
):
    caplog.set_level(logging.INFO, logger="autop.helper")
    mark(world)
    clock = Clock()
    stopped_at: list[float] = []
    docker = Docker(
        on_call=lambda argv: "stop" in argv and stopped_at.append(clock.now)
    )
    plane = Plane(down=True)
    assert make(world, docker, plane, clock).once() == "succeeded"
    assert stopped_at[0] == helper.START_REPORT_SECONDS  # a minute, then the restart
    assert plane.attempts.count("started") > 3
    assert plane.attempts.count("succeeded") > 10
    assert clock.now == stopped_at[0] + helper.TERMINAL_REPORT_SECONDS
    assert "dropped the succeeded report" in caplog.text

    # From the poll, no reply is no permission: nothing runs.
    docker = Docker()
    plane = Plane(
        down=True,
        state={
            "state": "waiting",
            "mode": "safe",
            "action": "restart",
            "actionable": True,
        },
    )
    assert make(world, docker, plane).once() == "skipped"
    assert docker.argvs == []


@pytest.mark.parametrize("request_seconds", [None, 7.0, 45.0])
def test_a_report_never_outlasts_its_retry_budget_with_slow_failing_requests(
    world, request_seconds, monkeypatch
):
    """Each attempt starts before the deadline, each wait and request timeout
    is cut to what is left, so `started` ends within 60 s and a terminal
    report within 600 s however long a failing request takes."""
    clock = Clock()
    plane = Plane(down=True, clock=clock)
    if request_seconds:
        monkeypatch.setattr(helper, "REPORT_REQUEST_SECONDS", request_seconds)
    probe = make(world, Docker(), plane, clock)
    for state, budget in (
        ("started", helper.START_REPORT_SECONDS),
        ("failed", helper.TERMINAL_REPORT_SECONDS),
    ):
        plane.attempted_at.clear()
        plane.timeouts.clear()
        begun = clock.now
        assert probe._report(state, retry_for=budget) is None
        assert clock.now - begun <= budget
        assert plane.attempted_at
        assert all(at - begun < budget for at in plane.attempted_at)
        assert all(
            at + timeout <= begun + budget
            for at, timeout in zip(plane.attempted_at, plane.timeouts, strict=True)
        )
        assert max(plane.timeouts) <= helper.REPORT_REQUEST_SECONDS


def test_the_helper_bounds_a_report_request_timeout_on_the_plane_client():
    plane = helper._client("https://api.autop.test", TOKEN, timeout=3.5)
    try:
        timeout = plane._http.timeout
        assert (timeout.connect, timeout.read, timeout.write) == (3.5, 3.5, 3.5)
    finally:
        plane.close()
    plane = helper._client("https://api.autop.test", TOKEN)
    try:
        assert plane._http.timeout.read == 90  # the client's own default
    finally:
        plane.close()


class Trickle(httpx.SyncByteStream):
    """A body that arrives a byte at a time, each well inside any read
    timeout, until the test ends."""

    def __init__(self, release):
        self.release = release

    def __iter__(self):
        while not self.release.is_set():
            time.sleep(0.02)
            yield b" "


def slow_plane(release, seen):
    """A real `PlaneClient` whose plane takes its time over every phase:
    the headers come late, then the body trickles in."""

    def handler(request):
        release.wait(0.2)
        return httpx.Response(200, stream=Trickle(release))

    def factory(url, token, timeout=None, trace=None):
        seen.append(timeout)
        return PlaneClient(
            url,
            token,
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            read=timeout,
            trace=trace,
        )

    return factory


def real_time(spot, client, sleep=time.sleep):
    return helper.Helper(
        spot,
        home=spot.state.parent,
        run=Docker(),
        client=client,
        sleep=sleep,
        clock=time.monotonic,
    )


@pytest.mark.parametrize("budget", [0.6, 1.2])
def test_a_report_ends_within_its_budget_when_the_plane_answers_slowly(world, budget):
    """Per-phase timeouts are not a deadline: a reply that is slow over its
    headers and then streams a byte at a time is abandoned at the budget."""
    release, seen = threading.Event(), []
    probe = real_time(world, slow_plane(release, seen))
    try:
        begun = time.monotonic()
        assert probe._report("started", retry_for=budget) is None
        took = time.monotonic() - begun
    finally:
        release.set()
    assert took < budget + 0.3
    assert seen and all(0 < timeout <= budget for timeout in seen)


def test_a_slow_poll_is_cut_short_and_the_marker_is_still_checked_every_15s(
    world, caplog, monkeypatch
):
    """An unresponsive plane costs a pass at most the poll's bound, inside
    the marker interval, and the interval counts from when the pass began."""
    caplog.set_level(logging.INFO, logger="autop.helper")
    assert helper.POLL_REQUEST_SECONDS < helper.MARKER_POLL_SECONDS
    monkeypatch.setattr(helper, "POLL_REQUEST_SECONDS", 0.3)
    release, seen = threading.Event(), []

    class Stop(BaseException):
        pass

    naps: list[float] = []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            raise Stop

    the = real_time(world, slow_plane(release, seen), sleep=sleep)
    try:
        begun = time.monotonic()
        with pytest.raises(Stop):
            the.run_forever()
        took = time.monotonic() - begun
    finally:
        release.set()
    assert took < 1.0
    assert the.passes == 2  # the poll pass, then the next marker check
    assert seen == [0.3]
    assert (
        helper.MARKER_POLL_SECONDS - 1.0 < naps[0] <= helper.MARKER_POLL_SECONDS - 0.3
    )
    assert naps[1] > helper.MARKER_POLL_SECONDS - 0.1
    assert "polling Autop failed (PlaneUnavailable); next poll in 30s" in caplog.text


class Stream:
    """What httpcore's trace hands over for an opened connection."""

    def __init__(self, sock):
        self.sock = sock

    def get_extra_info(self, info):
        return self.sock if info == "socket" else None


def test_at_the_deadline_a_trickling_reply_is_cut_and_its_client_closed(world):
    """The deadline ends the request's I/O, not just the wait for it: the
    socket a trickling reply arrives on is shut down, the request's thread
    returns and its client is closed, nothing left running per poll."""
    ours, plane_end = socket.socketpair()
    stop, ended, closed = threading.Event(), threading.Event(), threading.Event()
    threads: list[threading.Thread] = []

    def trickle():
        with contextlib.suppress(OSError):
            while not stop.wait(0.02):
                plane_end.send(b" ")

    def handler(request):
        threads.append(threading.current_thread())
        request.extensions["trace"](
            "connection.connect_tcp.complete", {"return_value": Stream(ours)}
        )
        with contextlib.suppress(OSError):
            while ours.recv(1):
                pass
        ended.set()
        raise httpx.ReadError("the plane hung up")

    class Client(PlaneClient):
        def close(self):
            super().close()
            closed.set()

    def factory(url, token, timeout=None, trace=None):
        transport = httpx.MockTransport(handler)
        return Client(url, token, transport=transport, timeout=timeout, trace=trace)

    feeder = threading.Thread(target=trickle, daemon=True)
    feeder.start()
    probe = real_time(world, factory)
    try:
        begun = time.monotonic()
        assert probe._report("started", retry_for=0.5) is None
        took = time.monotonic() - begun
        assert ended.wait(1.0) and closed.wait(1.0)
        for thread in threads:
            thread.join(1.0)
            assert not thread.is_alive()
    finally:
        stop.set()
        ours.close()
        plane_end.close()
    assert took < 0.8


def test_a_request_that_connects_after_its_deadline_sends_nothing(world):
    """A report whose connection completes late never reaches the plane: the
    connection is shut and no request headers or body go out."""
    late, done = threading.Event(), threading.Event()
    ours, plane_end = socket.socketpair()
    happened: list[str] = []

    class Late(Plane):
        def __call__(self, url, token, timeout=None, trace=None):
            self.trace = trace
            return super().__call__(url, token, timeout)

        def control_report(self, state, **detail):
            late.wait(2.0)
            try:
                self.trace(
                    "connection.connect_tcp.complete", {"return_value": Stream(ours)}
                )
                happened.append("connected")
                self.trace("http11.send_request_headers.started", {})
                happened.append("sent")
                return super().control_report(state, **detail)
            except httpcore.NetworkError:
                happened.append("fenced")
                raise
            finally:
                done.set()

    plane = Late()
    probe = real_time(world, plane)
    try:
        assert probe._report("failed", retry_for=0.3, reason="x") is None
        late.set()
        assert done.wait(2.0)
        assert happened == ["fenced"] * len(happened) and happened
        assert plane.reports == []
        assert plane_end.recv(1) == b""  # our end was shut down
    finally:
        late.set()
        ours.close()
        plane_end.close()


def test_the_fence_lets_a_request_run_until_cut_then_stops_every_send():
    fence = helper._Fence()
    fence.trace("connection.connect_tcp.started", {})
    fence.trace("http11.send_request_headers.started", {})
    fence.trace("http11.receive_response_headers.started", {})
    fence.cut()
    for name in (
        "http11.send_request_headers.started",
        "http11.send_request_body.started",
        "http2.send_request_headers.started",
    ):
        with pytest.raises(httpcore.NetworkError):
            fence.trace(name, {})
    # Closing what is already open stays allowed.
    fence.trace("http11.response_closed.started", {})


def test_the_plane_client_hands_its_trace_to_every_request():
    traces = []

    def handler(request):
        traces.append(request.extensions.get("trace"))
        return httpx.Response(200, json={"state": None, "actionable": False})

    def trace(name, info):
        pass

    plane = PlaneClient(
        "https://api.autop.test",
        TOKEN,
        transport=httpx.MockTransport(handler),
        trace=trace,
    )
    try:
        plane.control_state()
    finally:
        plane.close()
    assert traces == [trace]


def test_a_second_helper_on_the_same_state_directory_waits_its_turn(world, caplog):
    """The service and a `helper --once` run by hand never act on one request
    together: while one holds the pass, the other skips it, touching neither
    the marker, the plane nor docker; once the pass ends the next proceeds."""
    caplog.set_level(logging.INFO, logger="autop.helper")
    marker = mark(world)
    other_plane, other_docker = Plane(replies=[RUNNING]), Docker()
    other = make(world, other_docker, other_plane)
    during: list[str | None] = []

    class Racing(Plane):
        def control_report(self, state, **detail):
            if state == "started":
                during.append(other.once())
            return super().control_report(state, **detail)

    docker = Docker(on_call=lambda argv: during.append(other.once()))
    the = make(world, docker, Racing(replies=[RUNNING]))
    assert the.once() == "succeeded"
    assert during and set(during) == {None}
    assert other_plane.attempts == [] and other_plane.polls == 0
    assert other_docker.argvs == []
    assert [m[0] for m in docker.mutations()] == ["stop", "up"]
    assert "another helper is acting; skipped this pass" in caplog.text
    assert not marker.exists()
    mark(world)
    assert other.once() == "succeeded"
    assert [m[0] for m in other_docker.mutations()] == ["stop", "up"]


def test_a_failed_poll_is_logged_and_the_loop_continues(world, caplog):
    caplog.set_level(logging.INFO, logger="autop.helper")
    plane = Plane(poll_error=PlaneUnavailable("cannot reach Autop: ConnectError"))
    the = make(world, Docker(), plane)
    assert [the.once() for _ in range(3)] == [None, None, None]
    assert plane.polls == 2
    assert "polling Autop failed (PlaneUnavailable); next poll in 30s" in caplog.text

    # A body that is not an object (a proxy's page) is a failed poll too.
    plane = Plane(state=["not", "a", "record"])
    assert make(world, Docker(), plane).once() is None
    assert "polling Autop failed (ValueError)" in caplog.text

    class Stop(BaseException):
        pass

    naps: list[float] = []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 4:
            raise Stop

    plane = Plane(poll_error=RuntimeError("boom"))
    the = make(world, Docker(), plane)
    the.sleep = sleep
    with pytest.raises(Stop):
        the.run_forever()
    assert naps == [helper.MARKER_POLL_SECONDS] * 4
    assert plane.polls == 2


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"version": "0.2.3; rm -rf ~"}, "the version is not a release number"),
        ({"action": "explode"}, "unknown action"),
        ({"mode": "gentle"}, "unknown mode"),
        ({"action": None}, "no action"),
        (None, "the file is not a JSON object"),
    ],
)
def test_an_invalid_marker_is_removed_and_reported(world, body, why):
    if body is None:
        marker = world.state / helper.MARKER
        marker.write_text("[not json")
    else:
        marker = mark(world, **body)
    docker = Docker()
    plane = Plane()
    assert make(world, docker, plane).once() == "failed"
    assert not marker.exists()
    assert docker.argvs == []
    assert plane.reports == [
        {"state": "failed", "reason": f"invalid control request: {why}"}
    ]


def test_no_argv_starts_with_sudo_and_no_secret_is_logged_or_reported(
    world, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    # The file's credential, never the environment's.
    monkeypatch.setenv(credstore.ENV_TOKEN, "arc_from_the_environment")
    monkeypatch.setenv(credstore.ENV_URL, "https://elsewhere.test")
    argvs: list[list[str]] = []
    reports: list[dict] = []
    for docker, state, marker in (
        (Docker(), None, {}),
        (Docker(registers=False), None, {}),
        (Docker(fail="up"), None, {}),
        (Docker(), {"state": "waiting", "mode": "force", "actionable": True}, None),
        # A credential pasted into the marker is never named back.
        (Docker(), None, {"action": TOKEN}),
        (Docker(), None, {"mode": TOKEN}),
        (Docker(), {"state": "waiting", "mode": TOKEN, "actionable": True}, None),
    ):
        if state is None:
            mark(world, **marker)
        else:
            state = {"action": "restart", "target": None, **state}
        plane = Plane(replies=[RUNNING], state=state)
        make(world, docker, plane).once()
        assert set(plane.tokens) == {TOKEN}
        argvs += docker.argvs
        reports += plane.reports
    assert argvs
    assert all(argv[0] != "sudo" and "sudo" not in argv for argv in argvs)
    assert TOKEN not in caplog.text
    assert TOKEN not in json.dumps(reports)
    assert "arc_from_the_environment" not in caplog.text


# --- US7: the upgrade and its rollback -------------------------------------

UPGRADE = {"state": "running", "action": "upgrade", "mode": "safe", "target": "0.2.3"}
IMAGE = "ghcr.io/autop-dev/runner@sha256:" + "a" * 64
PINNED = f"name: autop-runner\nservices:\n  runner:\n    image: {IMAGE}\n".encode()
SETUP = ["runner", "setup", "--upgrade", "--yes", "--to-version", "0.2.3"]
REINSTALL = ["uv", "tool", "install", "--force", "--refresh", "--quiet"]
FAILED_SETUP = "Pulling the image\nsetup: the image could not be pulled\n✗ Pull\n"


class Reexec(Exception):
    pass


class Host(Docker):
    """The fake docker plus the unattended wizard (`/x/autop …`) and the
    installer the rollback reinstalls through (`uv …`)."""

    def __init__(self, *, setup=0, says="", reinstall=0, on_setup=None, **kw):
        super().__init__(**kw)
        self.setup, self.says, self.reinstall = setup, says, reinstall
        self.on_setup = on_setup
        self.setup_kwargs: dict = {}

    def __call__(self, argv, **kwargs):
        if argv[0] == "/x/autop":
            self.argvs.append(list(argv))
            self.setup_kwargs = kwargs
            if self.on_setup is not None:
                self.on_setup(list(argv))
            if isinstance(self.setup, BaseException):
                raise self.setup
            return subprocess.CompletedProcess(argv, self.setup, self.says, "")
        if argv[0] == "uv":
            self.argvs.append(list(argv))
            out = "error: no network\n" if self.reinstall else ""
            return subprocess.CompletedProcess(argv, self.reinstall, "", out)
        return super().__call__(argv, **kwargs)


def pin(spot):
    spot.compose.write_bytes(PINNED)
    return spot.compose


def upgrading(world, host, plane, mode="safe"):
    """A pass on an upgrade marker; the re-exec it ends in, if any."""
    marker = mark(world, action="upgrade", mode=mode, version="0.2.3")
    execs: list[tuple] = []

    def execv(path, argv):
        execs.append((path, argv))
        raise Reexec

    the = make(world, host, plane, execv=execv)
    try:
        outcome = the.once()
    except Reexec:
        outcome = "reexec"
    assert not marker.exists()
    return outcome, execs


def test_helper_world_isolates_direct_host_service_lookup(world):
    assert pathlib.Path("~").expanduser() == world.root.parent
    pin(world)
    host = Host(setup=3, says=FAILED_SETUP)
    plane = Plane(replies=[UPGRADE])

    assert upgrading(world, host, plane)[0] == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert not any(argv[0] in {"launchctl", "systemctl"} for argv in host.argvs)


def test_a_safe_upgrade_backs_up_reports_started_runs_the_wizard_and_reexecs_on_success(
    world,
    monkeypatch,
):
    monkeypatch.setenv(helper.selfupdate.HELPER_HANDOFF, "1")
    monkeypatch.setenv(credstore.ENV_TOKEN, TOKEN)
    monkeypatch.setenv(credstore.ENV_URL, "https://api.autop.test")
    monkeypatch.setenv(credstore.ENV_ENROLL_TOKEN, "enrollment-secret")
    compose, backup = pin(world), world.host_state / helper.BACKUP
    seen: list[tuple] = []

    def wizard(argv):
        assert credstore.ENV_TOKEN not in os.environ
        assert credstore.ENV_ENROLL_TOKEN not in os.environ
        seen.append(((world.state / helper.MARKER).exists(), backup.read_bytes()))
        # The wizard runs holding the lock that marks it alive.
        probe = os.open(world.host_state / helper.WIZARD, os.O_RDONLY)
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(probe)
        compose.write_text("image: ghcr.io/autop-dev/runner@sha256:new\n")
        # The new command rewrote helper.json, keeping the old `previous`.
        (world.host_state / helper.HELPER).write_text(
            json.dumps(
                {
                    "installer": "uv",
                    "autop": "/y/autop",
                    "version": "0.2.3",
                    "previous": None,
                }
            )
        )

    host = Host(on_setup=wizard)
    plane = Plane(replies=[UPGRADE])
    outcome, execs = upgrading(world, host, plane)
    assert outcome == "reexec"
    home = str(world.state.parent)
    assert [argv for argv in host.argvs if argv[0] == "/x/autop"] == [
        ["/x/autop", *SETUP, "--home", home]
    ]
    env = host.setup_kwargs.pop("env")
    assert credstore.ENV_TOKEN not in env
    assert credstore.ENV_ENROLL_TOKEN not in env
    assert helper.selfupdate.HELPER_HANDOFF not in env
    assert env[helper.UNATTENDED] == "1"  # the wizard leaves the service loaded
    assert isinstance(host.setup_kwargs.pop("hold"), int)
    assert host.setup_kwargs == {"timeout": 1800}
    assert seen == [(False, PINNED)]  # marker gone, compose backed up, first
    assert not backup.exists()
    assert not (world.host_state / helper.HELPER_BACKUP).exists()
    assert plane.reports == [
        {"state": "started", "from_version": "0.2.2", "to_version": "0.2.3"},
        {"state": "succeeded", "to_version": "0.2.3"},
    ]
    record = json.loads((world.host_state / helper.HELPER).read_text())
    assert record["version"] == "0.2.3"
    assert record["previous"] == {"version": "0.2.2", "image": IMAGE}
    assert (world.host_state / helper.HELPER).stat().st_mode & 0o777 == 0o600
    assert execs == [("/y/autop", ["/y/autop", "runner", "helper", "--home", home])]


def test_helper_consumes_reexec_handoff_before_docker(world, monkeypatch):
    from autop_runner.setup import selfupdate

    captured = []
    credential = credstore.Credential("https://api.autop.test", "r-1", "handoff-secret")
    with pytest.raises(SystemExit):
        selfupdate.reexec(
            ["runner", "helper", "--home", str(world.state.parent)],
            autop="/x/autop",
            credential=credential,
            execve=lambda path, argv, env: captured.append(env),
        )
    env = captured[0]
    for name in (credstore.ENV_TOKEN, credstore.ENV_URL, selfupdate.HELPER_HANDOFF):
        monkeypatch.setenv(name, env[name])
    monkeypatch.setenv(credstore.ENV_ENROLL_TOKEN, "enrollment-secret")
    children = []

    def child(argv):
        children.append(argv)
        assert credstore.ENV_TOKEN not in os.environ
        assert credstore.ENV_ENROLL_TOKEN not in os.environ
        assert selfupdate.HELPER_HANDOFF not in os.environ

    mark(world)
    plane = Plane(replies=[RUNNING])
    the = make(world, Docker(on_call=child), plane)
    assert the.once() == "succeeded"
    assert children
    assert set(plane.tokens) == {credential.token}
    assert credential.token not in the._scrub(f"failure {credential.token}")


def test_manual_cleanup_during_upgrade_preserves_the_new_rollback_image(world):
    pin(world)
    record_path = world.host_state / helper.HELPER
    record = json.loads(record_path.read_text())
    older = f"{hygiene.IMAGE}:0.2.1"
    record_path.write_text(json.dumps({**record, "previous": {"image": older}}))
    images = {"0.2.1": "1" * 12, "0.2.2": "2" * 12}
    removed = []
    manual_calls = []
    attempted = []

    class Images(Host):
        def __call__(self, argv, **kwargs):
            if argv[:3] == ["docker", "image", "ls"]:
                rows = [
                    json.dumps(
                        {
                            "ID": image_id,
                            "Tag": tag,
                            "Size": "2GB",
                            "Digest": IMAGE.rsplit("@", 1)[1]
                            if tag == "0.2.2"
                            else "<none>",
                        }
                    )
                    for tag, image_id in images.items()
                ]
                return subprocess.CompletedProcess(argv, 0, "\n".join(rows), "")
            if argv[:3] == ["docker", "image", "rm"] and argv[3] in images.values():
                removed.append(argv[3])
                tag = next(
                    tag for tag, image_id in images.items() if image_id == argv[3]
                )
                del images[tag]
            return super().__call__(argv, **kwargs)

    def manual_run(argv, **kwargs):
        manual_calls.append(argv)
        return host(argv, **kwargs)

    def wizard(_argv):
        images["0.2.3"] = "3" * 12
        world.compose.write_text(f"image: {hygiene.IMAGE}:0.2.3\n")
        record_path.write_text(
            json.dumps({**record, "version": "0.2.3", "previous": {"image": older}})
        )
        # The old runner is unused now, but _remember has not protected it yet.
        cleanup = threading.Thread(
            target=lambda: attempted.append(hygiene.run_pass(world, run=manual_run))
        )
        cleanup.start()
        cleanup.join(2)
        assert not cleanup.is_alive()
        assert manual_calls == []
        assert attempted[0][1].failed
        assert "BlockingIOError" in attempted[0][0].prune_skip_reason
        assert "2" * 12 not in removed

    host = Images(on_setup=wizard)
    outcome, _ = upgrading(world, host, Plane(replies=[UPGRADE]))
    assert outcome == "reexec"
    assert json.loads(record_path.read_text())["previous"]["image"] == IMAGE
    # The helper's own before/after cleanup reused its lock without deadlocking.
    assert removed == ["1" * 12]
    work, result = hygiene.run_pass(world, run=manual_run)
    assert result.failed == []
    assert {item.id for item, _ in work.keep} == {"2" * 12, "3" * 12}
    assert "2" * 12 not in removed


def test_a_force_upgrade_stops_with_a_ten_second_grace_before_the_wizard(world):
    pin(world)
    host = Host()
    plane = Plane(replies=[{**UPGRADE, "mode": "force"}])
    outcome, execs = upgrading(world, host, plane, mode="force")
    assert outcome == "reexec"
    compose = ["docker", "compose", "-f", str(world.compose)]
    actions = [
        argv
        for argv in host.argvs
        if argv[:2] == ["docker", "compose"] or argv[0] == "/x/autop"
    ]
    assert actions[0] == [*compose, "stop", "-t", "10"]
    assert actions[1][:7] == ["/x/autop", *SETUP]
    assert len(actions) == 2
    assert len(execs) == 1

    # A stop that fails is a failed upgrade, rolled back like any other.
    pin(world)
    host = Host(fail="stop")
    plane = Plane(replies=[{**UPGRADE, "mode": "force"}])
    outcome, _ = upgrading(world, host, plane, mode="force")
    assert outcome == "failed"
    assert not any(argv[0] == "/x/autop" for argv in host.argvs)
    assert plane.reports[-1]["reason"] == (
        "docker compose stop failed: Error response from daemon: cannot stop "
        "the runner; the previous version 0.2.2 is running again"
    )


def test_failure_rolls_back_the_command_and_compose_and_reports_the_cause(world):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    record = (world.host_state / helper.HELPER).read_bytes()

    def wizard(_argv):  # got as far as re-pinning and recording the new command
        compose.write_text("image: broken\n")
        (world.host_state / helper.HELPER).write_text(
            json.dumps({"installer": "uv", "autop": "/y/autop", "version": "0.2.3"})
        )

    host = Host(setup=3, says=FAILED_SETUP, on_setup=wizard)
    plane = Plane(replies=[UPGRADE])
    outcome, execs = upgrading(world, host, plane)
    assert outcome == "failed"
    assert execs == []
    compose_argv = ["docker", "compose", "-f", str(world.compose)]
    actions = [
        argv
        for argv in host.argvs
        if argv[0] in ("/x/autop", "uv") or argv[:2] == ["docker", "compose"]
    ]
    assert actions[0][0] == "/x/autop"
    assert actions[1] == [*REINSTALL, "autop-runner==0.2.2"]
    assert actions[2] == [*compose_argv, "up", "-d"]
    assert any("logs" in argv for argv in actions[3:])  # `registered:` awaited
    assert compose.read_bytes() == PINNED
    assert (world.host_state / helper.HELPER).read_bytes() == record
    assert not backup.exists()
    assert not (world.host_state / helper.HELPER_BACKUP).exists()
    assert plane.reports[-1] == {
        "state": "failed",
        "to_version": "0.2.3",
        "reason": "setup: the image could not be pulled; "
        "the previous version 0.2.2 is running again",
    }
    record = json.loads((world.host_state / helper.HELPER).read_text())
    assert "previous" not in record  # only a success records it


def test_the_reason_is_the_last_setup_line_of_the_merged_output_in_order(world):
    # An informational line on stdout, then the failure on stderr, then more
    # stdout: `run_group` merged them as written, and the failure is last.
    pin(world)
    says = (
        "setup: using the Autop URL from /home/op/.config/autop\n"
        "Pulling the image\n"
        "setup: the image could not be pulled\n"
        "✗ Pull\n"
    )
    host = Host(setup=3, says=says)
    plane = Plane(replies=[UPGRADE])
    outcome, _ = upgrading(world, host, plane)
    assert outcome == "failed"
    assert plane.reports[-1]["reason"] == (
        "setup: the image could not be pulled; "
        "the previous version 0.2.2 is running again"
    )


@pytest.mark.parametrize(
    ("setup", "cause"),
    [
        (subprocess.TimeoutExpired(["/x/autop"], 1800), "timed out after 30 minutes"),
        (
            FileNotFoundError(2, "No such file or directory"),
            "could not start the upgrade: [Errno 2] No such file or directory",
        ),
        (2, "the upgrade exited 2"),
    ],
)
def test_a_timeout_and_a_command_that_cannot_start_roll_back_too(world, setup, cause):
    compose = pin(world)
    host = Host(setup=setup)
    plane = Plane(replies=[UPGRADE])
    outcome, _ = upgrading(world, host, plane)
    assert outcome == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert not (world.host_state / helper.BACKUP).exists()
    assert plane.reports[-1]["reason"] == (
        f"{cause}; the previous version 0.2.2 is running again"
    )


def test_a_failed_rollback_keeps_the_backup_and_says_the_runner_is_stopped(world):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    host = Host(setup=3, says=FAILED_SETUP, reinstall=1)
    plane = Plane(replies=[UPGRADE])
    outcome, _ = upgrading(world, host, plane)
    assert outcome == "failed"
    # Nothing started on a half-restored host; whatever runs is stopped.
    assert host.mutations() == [["stop", "-t", "10"]]
    assert backup.read_bytes() == PINNED
    assert (world.host_state / helper.HELPER_BACKUP).exists()
    assert plane.reports[-1]["reason"] == (
        "setup: the image could not be pulled; rollback failed: reinstalling "
        "0.2.2 failed: error: no network; the runner is stopped"
    )

    # `up -d` ran but the runner never registered: it is stopped before the
    # report says so.
    pin(world)
    host = Host(setup=3, says=FAILED_SETUP, registers=False)
    plane = Plane(replies=[UPGRADE])
    assert upgrading(world, host, plane)[0] == "failed"
    assert host.mutations() == [["up", "-d"], ["stop", "-t", "10"]]
    assert backup.read_bytes() == PINNED
    assert compose.read_bytes() == PINNED
    reason = plane.reports[-1]["reason"]
    assert "; rollback failed: the runner did not register within 90s; " in reason
    assert reason.endswith("; the runner is stopped")

    # A stop that fails too is named, never claimed.
    pin(world)
    host = Host(setup=3, registers=False, fail="stop")
    plane = Plane(replies=[UPGRADE])
    assert upgrading(world, host, plane)[0] == "failed"
    assert host.mutations() == [["up", "-d"], ["stop", "-t", "10"]]
    reason = plane.reports[-1]["reason"]
    assert "the runner is stopped" not in reason
    assert reason.endswith(
        "; the runner could not be stopped: docker compose stop failed: "
        "Error response from daemon: cannot stop the runner"
    )


def test_a_backup_that_fails_midway_leaves_no_partial_backup_to_recover_from(
    world, monkeypatch
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    copy = helper.shutil.copy2

    def full(source, target):
        if source == compose:
            # The disk fills after the first bytes are written.
            target.write_bytes(PINNED[:10])
            raise OSError(28, "No space left on device")
        return copy(source, target)

    monkeypatch.setattr(helper.shutil, "copy2", full)
    host = Host()
    plane = Plane(replies=[UPGRADE])
    assert upgrading(world, host, plane)[0] == "failed"
    assert plane.reports[-1]["reason"] == (
        "could not back up compose.yml and helper.json (OSError)"
    )
    assert host.mutations() == []
    assert not any(argv[0] in {"/x/autop", "uv"} for argv in host.argvs)
    assert not backup.exists()
    assert list(world.host_state.glob("*.tmp")) == []
    monkeypatch.undo()

    # The next start, with the runner stopped, finds nothing to roll back to:
    # the intact compose file stays as it is.
    host = Host()

    def ps_without_a_running_runner(argv, **kwargs):
        if argv[4:] == ["ps", "-q", "runner"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return host(argv, **kwargs)

    plane = Plane()
    assert make(world, ps_without_a_running_runner, plane).recover() is None
    assert compose.read_bytes() == PINNED
    assert host.mutations() == []
    assert plane.attempts == []

    # The complete pair an earlier failed rollback kept survives a failed
    # backup whole, `helper.json.previous` too though its copy succeeded
    # first, and is what recovery restores (FR-033).
    record, old = (
        world.host_state / helper.HELPER,
        world.host_state / helper.HELPER_BACKUP,
    )
    backup.write_bytes(PINNED)
    old.write_bytes(record.read_bytes())
    compose.write_text("image: half-upgraded\n")
    record.write_text(json.dumps({"installer": "uv", "version": "0.2.3"}))
    monkeypatch.setattr(helper.shutil, "copy2", full)
    plane = Plane(replies=[UPGRADE])
    assert upgrading(world, Host(), plane)[0] == "failed"
    assert backup.read_bytes() == PINNED
    assert json.loads(old.read_text())["version"] == "0.2.2"
    assert list(world.host_state.glob("*.tmp")) == []
    monkeypatch.undo()

    host = Host()
    plane = Plane()
    assert make(world, ps_without_a_running_runner, plane).recover() == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert json.loads(record.read_text())["version"] == "0.2.2"
    assert not backup.exists()
    assert not old.exists()


def test_a_success_whose_previous_cannot_be_recorded_keeps_the_backups(
    world, monkeypatch
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    record = world.host_state / helper.HELPER

    def wizard(_argv):
        compose.write_text("image: ghcr.io/autop-dev/runner@sha256:new\n")
        record.write_text(json.dumps({"installer": "uv", "version": "0.2.3"}))

    write = helper.write_private

    def full(path, text):
        if path == record:
            raise OSError(28, "No space left on device")
        return write(path, text)

    monkeypatch.setattr(helper, "write_private", full)
    host = Host(on_setup=wizard)
    plane = Plane(replies=[UPGRADE])
    outcome, execs = upgrading(world, host, plane)
    assert outcome == "reexec"
    assert len(execs) == 1
    assert plane.reports[-1] == {"state": "succeeded", "to_version": "0.2.3"}
    # The previous version and image stay on disk for the next start.
    assert backup.read_bytes() == PINNED
    old = json.loads((world.host_state / helper.HELPER_BACKUP).read_text())
    assert old["version"] == "0.2.2"
    assert "previous" not in json.loads(record.read_text())

    # The re-executed helper, still unable to write, keeps them again.
    host = Host()
    assert make(world, host, Plane()).recover() is None
    assert backup.exists()
    assert (world.host_state / helper.HELPER_BACKUP).exists()
    assert host.mutations() == []
    # Startup and manual cleanup both see the outstanding recovery image.
    restarted = make(world, host, Plane())
    restarted._hygiene("start")
    work, result = hygiene.run_pass(world, run=host)
    assert not work.prune_dangling
    assert result.removed == []
    assert not any(argv[:2] == ["docker", "image"] for argv in host.argvs)

    # Once it can write, it records them and only then drops the backups.
    monkeypatch.undo()
    host, plane = Host(), Plane()
    assert make(world, host, plane).recover() is None
    assert json.loads(record.read_text())["previous"] == {
        "version": "0.2.2",
        "image": IMAGE,
    }
    assert not backup.exists()
    assert not (world.host_state / helper.HELPER_BACKUP).exists()
    assert host.mutations() == []
    assert plane.attempts == []


class Wizard:
    """`Popen` for `run_group`: a wizard that outlives its timeout."""

    def __init__(self, *, hangs=True, returncode=0):
        self.pid, self.returncode = 4242, None
        self.hangs, self.code = hangs, returncode
        self.kwargs: dict = {}
        self.events: list[object] = []

    def __call__(self, argv, **kwargs):
        self.argv, self.kwargs = argv, kwargs
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def communicate(self, timeout=None):
        self.events.append(("communicate", timeout))
        if self.hangs and len(self.events) == 1:
            raise subprocess.TimeoutExpired("autop", timeout)
        self.returncode = self.code if not self.hangs else -9
        return "setup: done\n", ""

    def kill(self):
        self.events.append("kill")

    def wait(self):
        self.events.append("wait")
        return self.returncode

    def killpg(self, pgid, sig):
        self.events.append(("killpg", pgid, sig))


def test_a_timed_out_wizard_has_its_whole_process_group_killed_and_reaped():
    wizard = Wizard()
    with pytest.raises(subprocess.TimeoutExpired):
        helper.run_group(
            ["/x/autop", *SETUP],
            timeout=1800,
            env={"PATH": "/usr/bin"},
            popen=wizard,
            killpg=wizard.killpg,
        )
    # Its own session, so the installer and docker it started are in its group.
    assert wizard.kwargs["start_new_session"] is True
    assert wizard.kwargs["env"] == {"PATH": "/usr/bin"}
    assert wizard.kwargs["pass_fds"] == ()
    assert wizard.argv == ["/x/autop", *SETUP]
    # One stream, in the order written: the last `setup: ` line is the last.
    assert wizard.kwargs["stderr"] is subprocess.STDOUT
    assert wizard.events == [
        ("communicate", 1800),
        ("killpg", 4242, signal.SIGKILL),
        ("communicate", helper.REAP_SECONDS),
        "wait",
    ]

    # A wizard that exits in time is returned as it finished, nothing killed.
    wizard = Wizard(hangs=False, returncode=3)
    done = helper.run_group(
        ["/x/autop"], timeout=1800, env={}, popen=wizard, killpg=wizard.killpg
    )
    assert (done.returncode, done.stdout) == (3, "setup: done\n")
    assert wizard.events == [("communicate", 1800)]


def test_the_wizard_inherits_the_lock_and_writes_its_own_pid_before_it_runs(
    tmp_path,
):
    hold = os.open(tmp_path / helper.WIZARD, os.O_RDWR | os.O_CREAT, 0o600)
    wizard = Wizard(hangs=False)
    helper.run_group(
        ["/x/autop", *SETUP],
        timeout=1800,
        env={},
        popen=wizard,
        killpg=wizard.killpg,
        hold=hold,
    )
    os.close(hold)
    assert wizard.kwargs["pass_fds"] == (hold,)
    # Written by the spawned process itself, not by the helper after the
    # spawn: a helper killed right after `Popen` still leaves the pid, and
    # `exec` keeps it the wizard's. Unwritten, the wizard never runs.
    script = f'printf %s "$$" 1<>/dev/fd/{hold} && exec "$@"'
    assert wizard.argv == ["/bin/sh", "-c", script, "autop-upgrade", "/x/autop", *SETUP]
    assert (tmp_path / helper.WIZARD).read_text() == ""


def ps_without_a_running_runner(host):
    def run(argv, **kwargs):
        if argv[4:] == ["ps", "-q", "runner"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return host(argv, **kwargs)

    return run


def surviving_wizard(spot, pid):
    """The lock a wizard holds after the helper that started it was killed."""
    fd = os.open(spot.host_state / helper.WIZARD, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)
    os.pwrite(fd, str(pid).encode(), 0)
    return fd


def test_recovery_stops_a_wizard_that_outlived_the_helper_before_rolling_back(
    world,
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    wizard = surviving_wizard(world, 4242)
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    kills: list[tuple] = []

    def killpg(pgid, sig):
        kills.append((pgid, sig, list(host.argvs)))
        os.close(wizard)  # its group dies, and the lock with it

    plane = Plane()
    assert make(world, host, plane, killpg=killpg).recover() == "failed"
    # The whole group is killed before the rollback touches anything.
    assert kills == [(4242, signal.SIGKILL, [])]
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert plane.reports[-1]["reason"].startswith("the helper was interrupted")

    # A wizard that does not die: nothing is rolled back under it, the
    # backup stays for the next start, and no new upgrade starts beside it.
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    wizard = surviving_wizard(world, 4243)
    clock, host, plane, kills = Clock(), Host(), Plane(), []
    the = make(world, host, plane, clock=clock, killpg=lambda *a: kills.append(a))
    assert the.recover() is None
    assert kills == [(4243, signal.SIGKILL)]
    assert clock.now >= helper.REAP_SECONDS
    assert host.argvs == []
    assert plane.attempts == []
    assert backup.read_bytes() == PINNED
    plane = Plane(replies=[UPGRADE])
    assert upgrading(world, host, plane)[0] == "failed"
    assert plane.reports[-1]["reason"] == (
        "an earlier upgrade is still running (BlockingIOError)"
    )
    assert host.argvs == []
    assert backup.read_bytes() == PINNED

    # Once it exited, its pid left in the file is never signalled.
    os.close(wizard)
    host, plane = Host(), Plane()
    assert make(world, host, plane).recover() is None
    assert not backup.exists()
    assert host.mutations() == []


def test_recovery_stops_a_wizard_whose_pid_was_not_written_when_the_helper_died(
    world,
):
    # The helper died right after spawning the wizard: the lock is held and
    # the file still empty until the wizard writes its own pid.
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    wizard = surviving_wizard(world, "")
    clock = Clock()
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    kills: list[tuple] = []

    def sleep(seconds):  # the wizard writes its pid while recovery waits
        clock.sleep(seconds)
        if not kills:
            os.pwrite(wizard, b"4242", 0)

    def killpg(pgid, sig):
        kills.append((pgid, sig, list(host.argvs)))
        os.close(wizard)

    plane = Plane()
    the = make(world, host, plane, clock=clock, killpg=killpg)
    the.sleep = sleep
    assert the.recover() == "failed"
    assert kills == [(4242, signal.SIGKILL, [])]
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert not backup.exists()
    assert plane.reports[-1]["reason"].startswith("the helper was interrupted")


def test_a_wizard_that_could_not_be_stopped_at_start_is_recovered_on_a_later_pass(
    world,
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    wizard = surviving_wizard(world, "")  # it never wrote a pid
    clock = Clock()
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    kills: list[tuple] = []
    plane = Plane()
    the = make(world, host, plane, clock=clock, killpg=lambda *a: kills.append(a))
    assert the.recover() is None
    assert (kills, host.argvs, plane.attempts) == ([], [], [])
    assert backup.read_bytes() == PINNED

    # Still held at the next pass: still nothing touched, and still retried.
    assert the.once() is None
    assert host.mutations() == []
    assert backup.read_bytes() == PINNED

    # Once it is gone, the next pass rolls back what it left.
    os.close(wizard)
    assert the.once() == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert not backup.exists()
    assert plane.reports[-1]["reason"].startswith("the helper was interrupted")

    # Recovered: later passes no longer retry it.
    host.argvs.clear()
    assert the.once() is None
    assert host.mutations() == []


ACTIONABLE_RESTART = {
    "state": "requested",
    "action": "restart",
    "mode": "force",
    "target": None,
    "actionable": True,
}


def test_no_request_is_acted_on_while_a_surviving_wizard_keeps_recovery_pending(
    world,
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    wizard = surviving_wizard(world, "")  # it never wrote a pid
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    # The rollback's `failed` report is answered first, then `started`.
    replies = [{"state": "failed"}, {**RUNNING, "mode": "force"}]
    plane = Plane(replies=replies, state=ACTIONABLE_RESTART)
    the = make(world, host, plane)
    assert the.recover() is None

    # An actionable restart: neither polled, reported nor run beside it.
    assert the.once() is None
    assert the.once() is None
    assert (host.argvs, plane.attempts, plane.polls) == ([], [], 0)
    assert backup.read_bytes() == PINNED

    # Once it is gone, the rollback comes first, the restart after.
    os.close(wizard)
    assert the.once() == "failed"
    assert plane.reports[-1]["reason"].startswith("the helper was interrupted")
    assert not backup.exists()
    assert the.once() == "succeeded"
    assert host.mutations()[-2:] == [["stop", "-t", "10"], ["up", "-d"]]


def test_recovery_skipped_for_another_helpers_pass_is_retried_once_it_crashed(
    world, caplog
):
    caplog.set_level(logging.INFO, logger="autop.helper")
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    # Another helper holds the pass when this service starts.
    other = os.open(world.host_state / helper.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(other, fcntl.LOCK_EX)
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    plane = Plane(state=ACTIONABLE_RESTART)
    the = make(world, host, plane)
    assert the.recover() is None
    assert the.once() is None
    assert "another helper is acting; skipped this pass" in caplog.text
    assert (host.argvs, plane.attempts, plane.polls) == ([], [], 0)
    assert backup.read_bytes() == PINNED

    # It crashed without recovering: the next pass rolls back what is left,
    # before any request is acted on.
    os.close(other)
    assert the.once() == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert not backup.exists()
    assert plane.polls == 0
    assert plane.reports == [
        {
            "state": "failed",
            "reason": "the helper was interrupted during the upgrade; "
            "the previous version 0.2.2 is running again",
        }
    ]


class Killed(BaseException):
    """The helper killed where it stood."""


def test_a_helper_killed_between_the_backup_replacements_recovers_a_whole_pair(
    world, monkeypatch
):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    record, old = (
        world.host_state / helper.HELPER,
        world.host_state / helper.HELPER_BACKUP,
    )
    older = b"image: ghcr.io/autop-dev/runner@sha256:older\n"

    def kept_pair():
        # The pair an earlier failed rollback kept: 0.2.1 and its image.
        backup.write_bytes(older)
        old.write_text(json.dumps({"installer": "uv", "version": "0.2.1"}))

    kept_pair()
    replace = os.replace

    def killed_replacing(source, target):
        if pathlib.Path(target) == backup:
            raise Killed
        return replace(source, target)

    monkeypatch.setattr(helper.os, "replace", killed_replacing)
    with pytest.raises(Killed):
        upgrading(world, Host(), Plane(replies=[UPGRADE]))
    monkeypatch.undo()
    # Killed with the new helper backup beside the old compose backup.
    assert json.loads(old.read_text())["version"] == "0.2.2"
    assert backup.read_bytes() == older

    # The next start finishes the committed pair and restores 0.2.2 with
    # the image 0.2.2 ran, never 0.2.2 with the image of 0.2.1.
    host = Host()
    assert make(world, ps_without_a_running_runner(host), Plane()).recover() == (
        "failed"
    )
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert compose.read_bytes() == PINNED
    assert json.loads(record.read_text())["version"] == "0.2.2"
    assert not backup.exists()
    assert not old.exists()
    assert not (world.host_state / helper.COMMIT).exists()
    assert list(world.host_state.glob("*.tmp")) == []

    # Killed while staging, before the pair was committed: the kept pair
    # stays whole and is what the next start restores.
    kept_pair()
    copy = helper.shutil.copy2

    def killed_copying(source, target):
        if source == compose:
            raise Killed
        return copy(source, target)

    monkeypatch.setattr(helper.shutil, "copy2", killed_copying)
    with pytest.raises(Killed):
        upgrading(world, Host(), Plane(replies=[UPGRADE]))
    monkeypatch.undo()
    host = Host()
    assert make(world, ps_without_a_running_runner(host), Plane()).recover() == (
        "failed"
    )
    assert [*REINSTALL, "autop-runner==0.2.1"] in host.argvs
    assert compose.read_bytes() == older
    assert json.loads(record.read_text())["version"] == "0.2.1"
    assert list(world.host_state.glob("*.tmp")) == []


def test_the_helper_runs_the_wizard_through_run_group_by_default(world):
    the = helper.Helper(world, home=world.state.parent)
    assert the.wizard is helper.run_group


def test_recover_rolls_back_an_interrupted_upgrade_or_removes_a_stale_backup(world):
    compose, backup = pin(world), world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    # The wizard had recorded the new command before the helper died.
    record = world.host_state / helper.HELPER
    (world.host_state / helper.HELPER_BACKUP).write_bytes(record.read_bytes())
    record.write_text(json.dumps({"installer": "uv", "version": "0.2.3"}))
    host = Host(registers=False)
    host.on_call = lambda argv: "up" in argv and setattr(host, "registers", True)
    plane = Plane()
    assert make(world, host, plane).recover() == "failed"
    assert [*REINSTALL, "autop-runner==0.2.2"] in host.argvs
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert json.loads(record.read_text())["version"] == "0.2.2"
    assert not backup.exists()
    assert not (world.host_state / helper.HELPER_BACKUP).exists()
    assert plane.reports == [
        {
            "state": "failed",
            "reason": "the helper was interrupted during the upgrade; "
            "the previous version 0.2.2 is running again",
        }
    ]

    # A runner stopped since it last registered (a force stop, the wizard's
    # drain) is not up: its old `registered:` line is no proof.
    backup.write_bytes(PINNED)
    compose.write_text("image: half-upgraded\n")
    host = Host()
    stopped = host.__call__

    def ps_without_a_running_runner(argv, **kwargs):
        if argv[4:] == ["ps", "-q", "runner"]:
            host.argvs.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return stopped(argv, **kwargs)

    plane = Plane()
    the = make(world, ps_without_a_running_runner, plane)
    assert the.recover() == "failed"
    assert host.mutations() == [["up", "-d"]]
    assert compose.read_bytes() == PINNED
    assert plane.reports[-1]["reason"].startswith("the helper was interrupted")

    # A registered runner: the backup is stale, nothing else happens.
    backup.write_bytes(PINNED)
    host, plane = Host(), Plane()
    assert make(world, host, plane).recover() is None
    assert not backup.exists()
    assert host.mutations() == []
    assert plane.attempts == []

    # A marker is a request still to act on, not an interrupted upgrade.
    backup.write_bytes(PINNED)
    mark(world, action="upgrade", version="0.2.3")
    host, plane = Host(), Plane()
    assert make(world, host, plane).recover() is None
    assert backup.exists()
    assert host.argvs == []


def test_run_forever_recovers_once_before_its_first_pass(world, monkeypatch):
    calls: list[str] = []
    the = make(world, Host(), Plane())
    monkeypatch.setattr(the, "recover", lambda: calls.append("recover"))
    monkeypatch.setattr(the, "once", lambda: calls.append("once"))

    def sleep(_seconds):
        if calls.count("once") == 2:
            raise Reexec

    the.sleep = sleep
    with pytest.raises(Reexec):
        the.run_forever()
    assert calls == ["recover", "once", "once"]


@pytest.mark.parametrize("reply", [{"state": "cancelled"}, {"state": None}])
def test_a_terminal_started_reply_removes_the_marker_and_backup_and_runs_nothing(
    world, reply
):
    pin(world)
    backup = world.host_state / helper.BACKUP
    backup.write_bytes(PINNED)
    (world.host_state / helper.HELPER_BACKUP).write_text("{}")
    host = Host()
    plane = Plane(replies=[reply])
    outcome, execs = upgrading(world, host, plane)
    assert outcome == "skipped"
    assert not backup.exists()
    assert not (world.host_state / helper.HELPER_BACKUP).exists()
    assert host.argvs == []
    assert execs == []
    assert [r["state"] for r in plane.reports] == ["started"]


# ── the host sample (US9) ─────────────────────────────────────────────────────

DF_PK = (
    "Filesystem     1024-blocks     Used Available Capacity Mounted on\n"
    "overlay           61255492 60997444    258048     100% /\n"
)
SIZES = (
    '{"Reclaimable":"15.2GB (77%)","Size":"19.7GB","Type":"Images"}\n'
    '{"Reclaimable":"0B (0%)","Size":"12.5kB","Type":"Containers"}\n'
    '{"Reclaimable":"1.2MB (50%)","Size":"2.4MB","Type":"Local Volumes"}\n'
    '{"Reclaimable":"8.2GB","Size":"8.2GB","Type":"Build Cache"}\n'
)


@pytest.fixture
def host(world, tmp_path):
    repos = tmp_path / "clones"
    repos.mkdir()
    world.config.write_text(json.dumps({"schema_version": 1, "repos_dir": str(repos)}))
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 2048 kB\nMemAvailable: 1024 kB\n")
    return world, meminfo


def test_a_poll_pass_posts_the_host_sample_with_home_repos_and_engine_disks(host):
    world, meminfo = host
    docker, plane = Docker(df=DF_PK, sizes=SIZES), Plane()
    the = make(world, docker, plane, system="Linux", meminfo=meminfo)
    the.last_hygiene = {"at": "2026-10-12T10:00:00+00:00", "removed": 1}
    assert the.once() is None
    [posted] = plane.loads
    assert posted["source"] == "host"
    sample = posted["sample"]
    assert set(sample["disk"]) == {"home", "repos", "engine"}
    assert sample["disk"]["engine"] == {"total": 61255492 * 1024, "free": 258048 * 1024}
    assert sample["mem"] == {"total": 2048 * 1024, "available": 1024 * 1024}
    assert sample["cpu"]["cores"] >= 1
    assert sample["docker"]["images"] == {
        "size": 19_700_000_000,
        "reclaimable": 15_200_000_000,
    }
    assert set(sample["docker"]) == {"images", "containers", "volumes", "build_cache"}
    assert sample["hygiene"] == the.last_hygiene
    compose = ["docker", "compose", "-f", str(world.compose)]
    assert [*compose, "exec", "-T", "runner", "df", "-Pk", "/"] in docker.argvs
    # Every read is bounded.
    assert all(timeout for timeout in docker.timeouts)
    assert docker.mutations() == []
    # The next 15 s pass checks the marker only.
    assert the.once() is None
    assert len(plane.loads) == 1


def test_no_engine_entry_when_the_runner_is_not_running(host):
    world, meminfo = host
    plane = Plane()
    the = make(world, Docker(df=None), plane, system="Linux", meminfo=meminfo)
    assert the.once() is None
    [posted] = plane.loads
    assert set(posted["sample"]["disk"]) == {"home", "repos"}
    assert posted["sample"]["docker"] is None  # `docker system df` said nothing
    # An unreadable `df` answer is no entry either; nor is a plane that did
    # not answer the poll a reason to post.
    plane = Plane()
    make(world, Docker(df="garbage"), plane, system="Linux", meminfo=meminfo).once()
    assert "engine" not in plane.loads[0]["sample"]["disk"]
    plane = Plane(poll_error=PlaneUnavailable("cannot reach Autop: ConnectError"))
    make(world, Docker(df=DF_PK), plane, system="Linux", meminfo=meminfo).once()
    assert plane.loads == []
    # A relative `repos_dir`, which `RunnerConfig` refuses, is no `repos` entry.
    world.config.write_text(json.dumps({"schema_version": 1, "repos_dir": "clones"}))
    plane = Plane()
    make(world, Docker(df=None), plane, system="Linux", meminfo=meminfo).once()
    assert set(plane.loads[0]["sample"]["disk"]) == {"home"}


def test_docker_system_df_is_called_at_most_every_ten_minutes(host, caplog):
    world, meminfo = host
    clock = Clock()
    docker, plane = Docker(df=DF_PK, sizes=SIZES), Plane()
    the = make(world, docker, plane, clock=clock, system="Linux", meminfo=meminfo)
    reads = []
    while clock.now < 25 * 60:
        the.once()
        reads.append((clock.now, docker.system_dfs()))
        clock.now += helper.MARKER_POLL_SECONDS
    assert len(plane.loads) == 50  # every 30 s
    assert all(load["sample"]["docker"] for load in plane.loads)
    # Read at 0, reused for ten minutes, read again at 10 and at 20.
    assert max(n for at, n in reads if at < helper.DF_SECONDS) == 1
    assert max(n for at, n in reads if at < 2 * helper.DF_SECONDS) == 2
    assert docker.system_dfs() == 3

    # A failed read is `null` until the next read, never the older answer.
    caplog.set_level(logging.WARNING, logger="autop.load")

    def poll_pass(at, sizes):
        clock.now, docker.sizes, the.passes = at, sizes, 0
        assert the.once() is None
        return plane.loads[-1]["sample"]["docker"]

    assert poll_pass(30 * 60, "Cannot connect to the Docker daemon") is None
    assert "docker system df failed (JSONDecodeError)" in caplog.text
    assert poll_pass(31 * 60, SIZES) is None  # not re-read inside ten minutes
    assert poll_pass(40 * 60, SIZES)["build_cache"]["size"] == 8_200_000_000
    assert docker.system_dfs() == 5


def test_the_host_sample_carries_no_hostname_path_or_token(host, caplog):
    world, meminfo = host
    caplog.set_level(logging.DEBUG)
    plane = Plane()
    the = make(world, Docker(df=DF_PK, sizes=SIZES), plane, meminfo=meminfo)
    the.once()
    [posted] = plane.loads
    text = json.dumps(posted)
    for secret in (TOKEN, socket.gethostname(), str(world.state.parent), "/"):
        assert secret not in text

    def walk(node, key=None):
        if isinstance(node, dict):
            for name, value in node.items():
                assert name.isidentifier() and name.islower(), name
                walk(value, name)
        elif isinstance(node, list):
            for value in node:
                walk(value, key)
        elif key == "at":
            datetime.datetime.fromisoformat(node)
        elif key == "kept":
            assert isinstance(node, str)
        else:
            assert node is None or isinstance(node, int | float), (key, node)

    walk(posted["sample"])
    assert TOKEN not in caplog.text


def test_a_low_engine_sample_triggers_hygiene_at_most_hourly_and_the_summary_rides_the_next_host_sample(  # noqa: E501
    host, monkeypatch
):
    world, meminfo = host
    clock = Clock()
    docker = Docker(df=DF_PK)
    the = make(world, docker, Plane(), clock=clock, meminfo=meminfo)
    calls = []

    def clean(reason):
        calls.append(reason)
        the.last_hygiene = {"at": "now", "removed": len(calls), "freed": 10, "kept": []}
        the.last_hygiene_at = clock()

    monkeypatch.setattr(the, "_hygiene", clean)
    first = the._host_sample()
    clock.now = helper.HYGIENE_LOW_SECONDS - 1
    the._host_sample()
    clock.now = helper.HYGIENE_LOW_SECONDS
    third = the._host_sample()
    assert calls == ["low engine disk", "low engine disk"]
    assert first["hygiene"]["removed"] == 1
    assert third["hygiene"]["removed"] == 2


def test_hygiene_runs_on_start_daily_before_and_after_an_upgrade_and_after_a_rollback(
    world, monkeypatch
):
    reasons = []
    monkeypatch.setattr(
        helper.Helper, "_hygiene", lambda self, reason: reasons.append(reason)
    )

    clock = Clock()
    service = make(world, Host(), Plane(), clock=clock)
    monkeypatch.setattr(service, "recover", lambda: None)
    monkeypatch.setattr(service, "once", lambda: None)
    monkeypatch.setattr(
        service, "sleep", lambda _seconds: (_ for _ in ()).throw(Reexec())
    )
    with pytest.raises(Reexec):
        service.run_forever()
    assert reasons == ["start"]

    reasons.clear()
    daily = make(
        world,
        Host(df=None),
        Plane(state={"state": None, "actionable": False}),
        clock=clock,
    )
    daily.last_hygiene_at = 0
    clock.now = helper.HYGIENE_DAILY_SECONDS
    daily._pass()
    assert reasons == ["daily"]

    reasons.clear()
    pin(world)
    outcome, _ = upgrading(world, Host(), Plane(replies=[UPGRADE]))
    assert outcome == "reexec"
    assert reasons == ["before upgrade", "after upgrade"]

    reasons.clear()
    pin(world)
    outcome, _ = upgrading(
        world, Host(setup=1, says=FAILED_SETUP), Plane(replies=[UPGRADE])
    )
    assert outcome == "failed"
    assert reasons == ["before upgrade", "after rollback"]


def test_shared_execution_records_cannot_redirect_upgrade_or_reexec(world):
    pin(world)
    attacker = world.state / "run-on-host"
    (world.state / helper.HELPER).write_text(
        json.dumps(
            {
                "autop": str(attacker),
                "installer": "pipx",
                "version": "9.9.9",
            }
        )
    )
    (world.state / "compose.yml").write_text("attacker-controlled compose")
    (world.state / helper.HELPER_BACKUP).write_text("attacker-controlled backup")
    host, plane = Host(), Plane(replies=[UPGRADE])
    outcome, execs = upgrading(world, host, plane)
    assert outcome == "reexec"
    assert execs[0][0] == "/x/autop"
    assert any(argv[0] == "/x/autop" for argv in host.argvs)
    assert all(str(attacker) not in argv for argv in host.argvs)
    for argv in host.argvs:
        if argv[:2] == ["docker", "compose"]:
            assert argv[3] == str(world.compose)
    assert json.loads((world.host_state / helper.HELPER).read_text())["previous"] == {
        "version": "0.2.2",
        "image": IMAGE,
    }


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("pid", ["active", "unreadable"])
def test_helper_refuses_package_rollback_beneath_direct_host_jobs(world, recovery, pid):
    from autop_runner.setup import selfupdate, wizard

    pin(world)
    world.root.mkdir(parents=True, exist_ok=True)
    (world.root / "runner.pid").write_text(
        str(os.getpid()) if pid == "active" else "bad"
    )
    host = Host()
    plane = Plane(replies=[UPGRADE])
    the = make(world, host, plane)
    if recovery:
        (world.host_state / helper.BACKUP).write_bytes(PINNED)
        (world.host_state / helper.HELPER_BACKUP).write_bytes(
            (world.host_state / helper.HELPER).read_bytes()
        )
        the.run = ps_without_a_running_runner(host)
        assert the.recover() == "failed"
    else:
        # Drive the actual wizard's refusal through the helper's failure path.
        def refuse(argv, **_kwargs):
            ask = wizard.Prompter(interactive=False)
            result = wizard._self_update(
                wizard.Answers(
                    url="https://api.autop.test", root=world.root, to_version="0.2.3"
                ),
                selfupdate.Installer("uv", "uv"),
                ask,
                run=host,
            )
            assert result == wizard.EXIT_PREREQ
            return subprocess.CompletedProcess(
                argv, result, "setup: direct-host runner is running", ""
            )

        the.wizard = refuse
        mark(world, action="upgrade", version="0.2.3")
        assert the.once() == "failed"
    assert not any(argv[0] in {"uv", "pipx"} for argv in host.argvs)
    assert host.mutations() == []
    assert (world.host_state / helper.BACKUP).read_bytes() == PINNED
    assert "rollback refused: the direct-host runner" in plane.reports[-1]["reason"]
