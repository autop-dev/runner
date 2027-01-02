"""Protocol client + worker loop against the fake plane (no network, no CLI)."""

from __future__ import annotations

import json
import stat
import threading
import time

import pytest

from autop_runner import gitenv
from autop_runner.client import (
    Incompatible,
    PlaneClient,
    PlaneError,
    StaleLease,
    Unauthorized,
    check_url,
)
from autop_runner.protocol import CONTROL, PROTOCOL_MAX
from autop_runner.worker import (
    EXIT_INCOMPATIBLE,
    EXIT_UNAUTHORIZED,
    LeaseSession,
    Outcome,
    Worker,
    _Budget,
)
from tests.fakeplane import BOT_IDENTITY, CREDENTIAL, ENROLL, FakePlane

REPORT = {
    "name": "mini",
    "os": "darwin",
    "arch": "arm64",
    "labels": [],
    "max_concurrent_jobs": 1,
    "repos_ready": ["acme/api"],
    "runtimes_ready": ["claude"],
}


def client(plane: FakePlane, token: str = CREDENTIAL) -> PlaneClient:
    return PlaneClient("https://api.autop.test", token, transport=plane.transport())


def worker(plane: FakePlane, **kw) -> Worker:
    return Worker(client(plane), REPORT, sleep=lambda _: None, **kw)


# ── client ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://api.autop.dev", True),
        ("http://127.0.0.1:8000", True),
        ("http://localhost:8000/", True),
        ("http://api.autop.dev", False),
        ("ftp://x", False),
        ("api.autop.dev", False),
    ],
)
def test_tls_is_required_except_loopback(url, ok):
    if ok:
        assert check_url(url) == url.rstrip("/")
    else:
        with pytest.raises(ValueError):
            check_url(url)


def test_enrollment_switches_to_the_issued_credential_once():
    plane = FakePlane()
    c = client(plane, ENROLL)
    reg = c.register(REPORT)
    assert reg["enrolled"] is True and "credential" not in reg
    assert c.token == CREDENTIAL
    assert c.register(REPORT).get("enrolled") is None
    with pytest.raises(Unauthorized):
        client(plane, ENROLL).register(REPORT)  # one-time
    assert CREDENTIAL not in repr(c)


def test_incompatible_protocol_is_typed():
    with pytest.raises(Incompatible) as exc:
        client(FakePlane(plane_range=(PROTOCOL_MAX + 1, PROTOCOL_MAX + 2))).register(
            REPORT
        )
    assert (exc.value.plane_min, exc.value.plane_max) == (
        PROTOCOL_MAX + 1,
        PROTOCOL_MAX + 2,
    )
    assert str(exc.value).endswith("; upgrade autop-runner")


# ── worker ───────────────────────────────────────────────────────────────────


def test_noop_job_runs_end_to_end():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=0)
    assert worker(plane).run(max_jobs=1) == 0
    report = plane.terminal[f"att-{job}"]
    assert report["action"] == "complete"
    assert report["outcome"] == {"result": "noop", "runner_name": "mini"}
    kinds = [e["kind"] for e in plane.events[f"att-{job}"]]
    assert kinds == ["progress", "summary"]
    assert [e["sequence"] for e in plane.events[f"att-{job}"]] == [1, 2]


def test_requested_failure_is_reported_as_failure():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=0, fail=True)
    worker(plane).run(max_jobs=1)
    assert plane.terminal[f"att-{job}"]["action"] == "fail"


def test_unsafe_repository_refusal_reports_fixed_reason_and_key(tmp_path):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    (metadata / "config").write_text(
        '[remote "origin"]\nuploadpack = /secret/program\n'
    )

    def refuse(session):
        gitenv.refuse_unsafe_local_config(tmp_path)
        raise AssertionError("unsafe checkout reached executor")

    plane = FakePlane()
    job = plane.add_job(kind="implement")
    worker(plane, executors={"implement": refuse}).run(max_jobs=1)
    report = plane.terminal[f"att-{job}"]
    assert report["action"] == "fail"
    assert report["outcome"] == {
        "reason": "unsafe repository configuration: remote.origin.uploadpack",
        "runner_name": "mini",
    }


def test_unknown_kind_is_abandoned_effect_free():
    plane = FakePlane()
    job = plane.add_job(kind="implement")
    worker(plane).run(max_jobs=1)
    report = plane.terminal[f"att-{job}"]
    assert report["action"] == "abandon" and report["effect_free"] is True


def test_outage_during_claim_retries_with_the_same_request_id():
    """A claim whose response was lost must be replayed, not re-issued: the
    plane returns the same lease for the same request id."""
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    plane.down_for = 3  # register gets 503s first, then claims
    worker(plane).run(max_jobs=1)
    claim_ids = [b["request_id"] for p, b in plane.requests if p == "/claim"]
    assert len(set(claim_ids)) == 1
    assert len(plane.terminal) == 1


def test_stop_during_a_registration_outage_exits_cleanly():
    """SIGTERM (drain) while the plane is unreachable must end the process —
    found by the phase-6 container drain test, where `compose stop` waited
    out its whole grace period because registration retried forever."""
    plane = FakePlane()
    plane.down_for = 10_000
    w = Worker(client(plane), REPORT, sleep=lambda _: w.stop.set())
    assert w.run() == 0
    assert len(plane.requests) <= 2
    assert plane.terminal == {}


def test_backoff_real_sleep_is_interrupted_by_stop():
    from autop_runner.worker import Backoff

    stop = threading.Event()
    backoff = Backoff(time.sleep, cap=60)
    backoff.delay = 30
    threading.Timer(0.1, stop.set).start()
    started = time.monotonic()
    backoff.wait(stop)
    assert time.monotonic() - started < 5


def test_cancel_seen_on_heartbeat_abandons_the_job():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=10)
    plane.cancel = True
    started = time.monotonic()
    worker(plane).run(max_jobs=1)
    assert time.monotonic() - started < 5
    report = plane.terminal[f"att-{job}"]
    assert report["action"] == "abandon"
    assert report["effect_free"] is True


def test_drain_request_stops_claiming():
    plane = FakePlane()
    plane.drain = True
    plane.add_job()
    w = worker(plane)
    assert w.run() == 0
    assert w.stop.is_set()
    assert plane.terminal == {}


def test_local_stop_lets_running_work_finish():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=1)
    w = worker(plane)
    threading.Timer(0.3, w.stop.set).start()
    w.run()
    assert plane.terminal[f"att-{job}"]["action"] == "complete"


def test_a_lost_lease_reports_nothing_further():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=3)
    plane.stale.add(f"att-{job}")
    worker(plane).run(max_jobs=1)
    assert plane.terminal == {}
    assert plane.events == {}


def test_sequence_gap_resends_from_the_expected_sequence():
    plane = FakePlane()
    job = plane.add_job(duration_seconds=0)
    plane.gap_once = f"att-{job}"
    worker(plane).run(max_jobs=1)
    assert [e["sequence"] for e in plane.events[f"att-{job}"]] == [1, 2]


def test_revoked_credential_and_incompatible_plane_exit_with_codes():
    assert (
        worker(
            FakePlane(),
        ).run(max_jobs=0)
        == 0
    )
    bad = Worker(client(FakePlane(), "autop_runner_revoked"), REPORT, sleep=lambda _: 0)
    assert bad.run() == EXIT_UNAUTHORIZED
    assert (
        worker(FakePlane(plane_range=(PROTOCOL_MAX + 1, PROTOCOL_MAX + 1))).run()
        == EXIT_INCOMPATIBLE
    )


def test_events_and_outcomes_are_redacted_at_the_source():
    plane = FakePlane()
    secret = "ghs_" + "x" * 36

    def leaky(session: LeaseSession) -> Outcome:
        session.emit("log", line=f"token={secret}", own=CREDENTIAL)
        return Outcome(
            "failed", {"stderr": f"fatal: https://x-access-token:{secret}@github.com"}
        )

    job = plane.add_job(kind="leaky")
    worker(plane, executors={"leaky": leaky}).run(max_jobs=1)
    sent = str(plane.events) + str(plane.terminal)
    assert secret not in sent and CREDENTIAL not in sent
    assert "[redacted]" in sent
    assert plane.terminal[f"att-{job}"]["action"] == "fail"


def test_executor_crash_is_a_failure_not_a_dead_runner():
    plane = FakePlane()

    def boom(_session):
        raise RuntimeError("secret-bearing message ghp_" + "y" * 36)

    job = plane.add_job(kind="boom")
    plane.add_job(duration_seconds=0)
    worker(
        plane,
        executors={
            "boom": boom,
            "noop": __import__("autop_runner.worker", fromlist=["run_noop"]).run_noop,
        },
    ).run(max_jobs=2)
    assert plane.terminal[f"att-{job}"]["outcome"] == {
        "error": "RuntimeError",
        "runner_name": "mini",
    }
    assert len(plane.terminal) == 2


def test_stale_lease_is_typed():
    plane = FakePlane()
    job = plane.add_job()
    c = client(plane)
    packet = c.claim(wait_seconds=0, request_id="r-1234567")["job"]
    plane.stale.add(packet["attempt_id"])
    with pytest.raises(StaleLease) as exc:
        c.heartbeat(packet)
    assert exc.value.reason == "superseded"
    _ = job


def test_events_are_delivered_while_the_job_is_still_running():
    plane = FakePlane()
    seen_mid_job = threading.Event()

    def chatty(session: LeaseSession) -> Outcome:
        session.emit("progress", message="step 1")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if plane.events.get(session.job["attempt_id"]):
                seen_mid_job.set()
                break
            time.sleep(0.05)
        return Outcome("succeeded")

    plane.add_job(kind="chatty")
    worker(plane, executors={"chatty": chatty}).run(max_jobs=1)
    assert seen_mid_job.is_set()  # flushed by the heartbeat tick, not at the end


def test_protocol_bounds_are_16_to_40():
    """Spec 027 S2.4 (FR-007, FR-012): the claim reply carries `git_identity`
    from 16, so the runner neither offers nor accepts anything below it; 18
    adds the register's runtime_auth (spec 029), 19 the `project_audit` kind
    (control spec 035), 22 `review_arbitration` (control spec 045), 23 the
    `authoring_turn` kind (spec 042 S6.6), 27 `runner_runtimes` (spec 065), and
    28 bounded epic context (spec 071), 29 comment interpretation (spec 074),
    30 pre-review coverage fields (spec 077), 31 direct epic implement packets
    (spec 078), 32 pinned review specs, 33 read-only sibling repositories
    (spec 079), 34 guard refusals (spec 086) with the mobile runner's tools
    (spec 087 US5), 35 release-ready blockers (control spec 098), 36 authoring
    proposal item assignees (control spec 099), 37 universal pre-review
    effort (control spec 101), 38 `pre_review_follows` (control C101), 39
    the solo runner profile (control spec 106), and 40 the recorded Solo
    GitHub repository (control spec 107)."""
    from autop_runner.protocol import PROTOCOL_MIN

    assert (PROTOCOL_MIN, PROTOCOL_MAX) == (16, 40)


@pytest.mark.parametrize(("version", "present"), [(33, False), (34, True)])
def test_guard_refusals_are_sent_only_at_protocol_34(version, present):
    plane = FakePlane(plane_range=(16, version))

    def guarded(_session):
        return Outcome(
            "failed",
            {
                "run": {
                    "autop_blockers": [{"guard": "codex-git"}],
                    "autop_blockers_total": 1,
                }
            },
        )

    job = plane.add_job(kind="guarded")
    worker(plane, executors={"guarded": guarded}).run(max_jobs=1)
    run = plane.terminal[f"att-{job}"]["outcome"]["run"]
    assert ("autop_blockers" in run) is present
    assert ("autop_blockers_total" in run) is present


def test_the_sampler_posts_every_thirty_seconds_at_protocol_21_and_not_below(
    tmp_path, monkeypatch
):
    from autop_runner import load
    from autop_runner.protocol import RUNNER_LOAD

    assert load.LOAD_INTERVAL_SECONDS == 30
    monkeypatch.setattr(load, "LOAD_INTERVAL_SECONDS", 0.01)
    for protocol in (RUNNER_LOAD, PROTOCOL_MAX):
        sampled = threading.Event()
        plane = FakePlane(plane_range=(16, protocol))
        plane.add_job()
        w = worker(
            plane,
            execution="container",
            state_dir=tmp_path / "state",
            repos_dir=tmp_path / "repos",
        )
        post = w.client.load

        def record(source, sample, post=post, sampled=sampled, w=w):
            post(source, sample)
            sampled.set()
            w.stop.set()

        def after_sample(_session, sampled=sampled):
            assert sampled.wait(2)
            return Outcome("succeeded")

        w.client.load = record
        w.executors = {"noop": after_sample}
        assert w.run(max_jobs=1) == 0
        assert len([path for path, _ in plane.requests if path == "/claim"]) == 1
        assert len(plane.loads) == 1
        assert plane.loads[0]["source"] == "runner"

    older = FakePlane(plane_range=(16, RUNNER_LOAD - 1))
    older.add_job(duration_seconds=0)
    assert worker(older).run(max_jobs=1) == 0
    assert len([path for path, _ in older.requests if path == "/claim"]) == 1
    assert older.loads == []

    refused = FakePlane(plane_range=(1, 15))
    assert worker(refused).run() == EXIT_INCOMPATIBLE
    threading.Event().wait(0.03)
    assert refused.loads == []


def test_a_failed_sample_post_is_logged_and_the_loop_continues(tmp_path, caplog):
    from autop_runner import load

    class Halt:
        def __init__(self):
            self.done = False
            self.waits: list[int] = []

        def is_set(self):
            return self.done

        def set(self):
            self.done = True

        def wait(self, seconds):
            self.waits.append(seconds)

    halt = Halt()

    class Client:
        def __init__(self):
            self.calls = 0

        def load(self, source, sample):
            self.calls += 1
            assert source == "runner"
            assert set(sample) == {"at", "cpu", "mem", "disk"}
            if self.calls == 1:
                raise RuntimeError("private detail")
            halt.set()

    client = Client()
    w = Worker(
        client,
        REPORT,
        execution="direct-host",
        state_dir=tmp_path / "state",
        repos_dir=tmp_path / "repos",
    )
    caplog.set_level("WARNING", logger="autop.runner")
    w._loads(halt)
    assert halt.waits == [load.LOAD_INTERVAL_SECONDS] * 2
    assert client.calls == 2
    assert "load sample failed: RuntimeError" in caplog.text
    assert "private detail" not in caplog.text


@pytest.mark.parametrize("plane_max", [1, 12, 14, 15])
def test_a_plane_older_than_16_drains_the_runner_before_any_claim(plane_max):
    """Spec 027 S2.4: a plane that cannot name the identity answers 426, and
    the runner drains instead of claiming jobs it would refuse one by one."""
    plane = FakePlane(plane_range=(1, plane_max))
    job = plane.add_job(duration_seconds=0)
    with pytest.raises(Incompatible) as exc:
        client(plane).register(REPORT)
    assert (exc.value.plane_min, exc.value.plane_max) == (1, plane_max)
    assert "upgrade the plane first" in str(exc.value)
    assert worker(plane).run() == EXIT_INCOMPATIBLE
    assert plane.claim_protocols == [] and plane.terminal == {}
    assert [j["job_id"] for j in plane.queue] == [job]


def test_the_protocol_16_runner_claims_every_gated_packet():
    """Every feature gate below the floor is open: legacy, spec-input (12) and
    approval-gate (14) packets are all claimable at the negotiated 16."""
    from autop_runner.protocol import APPROVAL_GATE, FLOWS, SPEC_INPUTS

    assert SPEC_INPUTS == 12 and APPROVAL_GATE == 14
    assert {"implement", "issue_mention", "retro", "pre_review"} <= set(FLOWS)
    plane = FakePlane()
    plane.claim_gate = True
    legacy = plane.add_job(duration_seconds=0)
    expanded = plane.add_job(duration_seconds=0, min_protocol=SPEC_INPUTS)
    gated = plane.add_job(kind="pr_review", approval_gate="should", min_protocol=14)
    runner = client(plane)
    assert runner.register(REPORT)["protocol"] == 16
    claimed = [
        runner.claim(wait_seconds=0, request_id=f"c-{n}")["job"]["job_id"]
        for n in range(3)
    ]
    assert claimed == [legacy, expanded, gated]
    assert plane.claim_protocols == [16, 16, 16]


def test_a_job_without_git_identity_is_abandoned_effect_free():
    """Spec 027 S2.3 (FR-011): refused before the executor (and so any
    worktree, token or agent) is touched; the worker claims again."""
    plane = FakePlane()
    plane.git_identity = None
    first = plane.add_job(kind="spy")
    second = plane.add_job(kind="spy")
    called: list[str] = []

    def spy(session: LeaseSession) -> Outcome:
        called.append(session.job["job_id"])
        return Outcome("succeeded")

    worker(plane, executors={"spy": spy}).run(max_jobs=2)
    for job in (first, second):
        report = plane.terminal[f"att-{job}"]
        assert report["action"] == "abandon" and report["effect_free"] is True
        assert report["outcome"] == {"reason": "no git identity"}
    assert called == [] and plane.tokens == []
    assert len([p for p, _ in plane.requests if p == "/claim"]) >= 2
    # A partial identity is no identity either.
    for ident in (
        "bot",
        {"name": "n"},
        {"name": "", "email": "e@x"},
        {"name": 1, "email": "e"},
    ):
        plane.git_identity = ident
        job = plane.add_job(kind="spy")
        worker(plane, executors={"spy": spy}).run(max_jobs=1)
        assert plane.terminal[f"att-{job}"]["outcome"] == {"reason": "no git identity"}
    assert called == []
    plane.git_identity = {"name": "Acme", "email": "bot@acme.example"}
    job = plane.add_job(kind="spy")
    worker(plane, executors={"spy": spy}).run(max_jobs=1)
    assert called == [job] and plane.terminal[f"att-{job}"]["action"] == "complete"


# ── a reclaimed job whose older attempt is still running (web#23) ───────────


class _Session:
    """Stands in for `LeaseSession`: no heartbeats, `finish` echoes the state."""

    def __init__(self, _client, job, _sleep):
        self.job = job
        self.lost = threading.Event()
        self.drain = threading.Event()

    def start(self) -> None:
        pass

    def _lose(self) -> None:
        self.lost.set()

    def finish(self, outcome):
        return outcome.state


def _reclaim_world(monkeypatch, *, stops: bool):
    import autop_runner.worker as worker_mod

    monkeypatch.setattr(worker_mod, "LeaseSession", _Session)
    events: list[str] = []
    first_running = threading.Event()

    def executor(session):
        if not first_running.is_set():
            first_running.set()
            # The superseded agent unwinds only once told its lease is gone;
            # a stuck one ignores that and holds the worktree a while longer.
            if stops:
                session.lost.wait(5)
            else:
                time.sleep(0.5)
            events.append("first-stopped")
            return Outcome("failed", {})
        events.append("second-ran")
        return Outcome("succeeded", {})

    w = Worker(object(), REPORT, executors={"implement": executor})
    job = {"job_id": "j-1", "kind": "implement", "git_identity": BOT_IDENTITY}
    results: dict[str, object] = {}
    t = threading.Thread(target=lambda: results.setdefault("first", w.execute(job)))
    t.start()
    assert first_running.wait(5)
    results["second"] = w.execute(dict(job))
    t.join(5)
    return events, results, w


def test_a_reclaimed_job_stops_its_older_attempt_and_waits_for_it(monkeypatch):
    events, results, w = _reclaim_world(monkeypatch, stops=True)
    assert events == ["first-stopped", "second-ran"]
    assert results["second"] == "succeeded"
    assert w._live == {}


def test_an_older_attempt_that_never_stops_hands_the_claim_back(monkeypatch):
    import autop_runner.worker as worker_mod

    monkeypatch.setattr(worker_mod, "STALE_ATTEMPT_WAIT_SECONDS", 0.05)
    events, results, _w = _reclaim_world(monkeypatch, stops=False)
    assert "second-ran" not in events
    assert results["second"] == "abandoned"


def test_different_jobs_never_wait_for_each_other(monkeypatch):
    import autop_runner.worker as worker_mod

    monkeypatch.setattr(worker_mod, "LeaseSession", _Session)
    release = threading.Event()
    started = threading.Event()

    def executor(session):
        if session.job["job_id"] == "a":
            started.set()
            release.wait(5)
        return Outcome("succeeded", {})

    w = Worker(object(), REPORT, executors={"implement": executor})
    t = threading.Thread(
        target=w.execute,
        args=({"job_id": "a", "kind": "implement", "git_identity": BOT_IDENTITY},),
    )
    t.start()
    assert started.wait(5)
    assert (
        w.execute({"job_id": "b", "kind": "implement", "git_identity": BOT_IDENTITY})
        == "succeeded"
    )
    release.set()
    t.join(5)


# ── login probes (spec 029 US2) ──────────────────────────────────────────────


def probed_worker(plane, cli, now, execution="container"):
    from autop_runner.executor.agentprobe import Prober
    from autop_runner.executor.settings import RuntimeSettings

    prober = Prober(
        ["claude", "codex"],
        RuntimeSettings.from_env({}),
        {},
        run=cli,
        clock=lambda: now[0],
    )

    def report():
        ready, auth = prober.snapshot()
        return {
            **REPORT,
            "runtimes_ready": [r for r in ("claude", "codex") if r in ready],
            "runtime_auth": auth,
        }

    w = Worker(
        client(plane),
        report,
        sleep=lambda _: None,
        prober=prober,
        execution=execution,
    )
    return w, prober


def registrations(plane):
    return [body for path, body in plane.requests if path == "/register"]


def test_protocol_max_covers_runtime_auth():
    # 18 added runtime_auth (spec 029); 19 the project_audit kind (spec 035).
    assert PROTOCOL_MAX >= 18


def test_a_failed_probe_is_left_out_of_the_registration():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    cli = FakeCli(codex=(1, "", "401 Unauthorized"))
    w, _ = probed_worker(plane, cli, [1_000.0])
    assert w.run(max_jobs=1) == 0
    (body,) = registrations(plane)
    assert body["runtimes_ready"] == ["claude"]
    assert body["runtime_auth"]["claude"]["state"] == "ok"
    assert body["runtime_auth"]["codex"] == {
        "state": "failed",
        "checked_at": "1970-01-01T00:16:40+00:00",
        "detail": "401 Unauthorized",
    }
    # Probed before registering: both calls precede the registration.
    assert [argv[0] for argv, _ in cli.calls] == ["claude", "codex"]


def test_a_recovered_probe_re_registers_with_the_runtime():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    cli = FakeCli(codex=(1, "", "401 Unauthorized"))
    w, _ = probed_worker(plane, cli, now)
    w.run(max_jobs=1)
    cli.answers["codex"] = (0, "ok", "")
    now[0] += 299
    w.probe_due(now[0])
    assert len(registrations(plane)) == 1  # not yet due
    now[0] += 1  # the failed interval
    w.probe_due(now[0])
    assert [argv[0] for argv, _ in cli.calls] == ["claude", "codex", "codex"]
    second = registrations(plane)[-1]
    assert len(registrations(plane)) == 2
    assert second["runtimes_ready"] == ["claude", "codex"]
    assert second["runtime_auth"]["codex"]["state"] == "ok"
    assert w.registration["capabilities"]["runtimes"] == ["claude", "codex"]


def test_an_unchanged_probe_sends_no_registration():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    cli = FakeCli()
    w, _ = probed_worker(plane, cli, now)
    w.run(max_jobs=1)
    now[0] += 3_600  # the healthy interval
    w.probe_due(now[0])
    assert len(cli.calls) == 4 and len(registrations(plane)) == 1
    # A failing answer at the next healthy probe re-registers without it.
    cli.answers["codex"] = (1, "", "Not logged in")
    now[0] += 3_600
    w.probe_due(now[0])
    assert len(registrations(plane)) == 2
    last = registrations(plane)[-1]
    assert last["runtimes_ready"] == ["claude"]
    assert last["runtime_auth"]["codex"]["detail"] == "Not logged in"


def test_an_inconclusive_probe_re_registers_with_readiness_unchanged():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    cli = FakeCli()
    w, _ = probed_worker(plane, cli, now)
    w.run(max_jobs=1)
    # ok → inconclusive: the state changed, so it registers; codex stays ready.
    cli.answers["codex"] = (1, "", "503 Service Unavailable")
    now[0] += 3_600
    w.probe_due(now[0])
    assert len(registrations(plane)) == 2
    second = registrations(plane)[-1]
    assert second["runtimes_ready"] == ["claude", "codex"]
    assert second["runtime_auth"]["codex"]["state"] == "inconclusive"
    # inconclusive → inconclusive: nothing changed, nothing sent.
    now[0] += 3_600
    w.probe_due(now[0])
    assert len(registrations(plane)) == 2
    # inconclusive → ok: the state changed back, so it registers again.
    cli.answers["codex"] = (0, "ok", "")
    now[0] += 3_600
    w.probe_due(now[0])
    assert len(registrations(plane)) == 3
    third = registrations(plane)[-1]
    assert third["runtimes_ready"] == ["claude", "codex"]
    assert third["runtime_auth"]["codex"]["state"] == "ok"


def test_all_runtimes_failed_registers_none_logs_remedies_and_keeps_probing(
    caplog,
):
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    secret = "sk-ant-oat01-" + "q" * 40
    cli = FakeCli(
        claude=(1, f"Invalid API key {secret}\nsecond line", ""),
        codex=(1, "", "401 Unauthorized"),
    )
    w, prober = probed_worker(plane, cli, now)
    with caplog.at_level("INFO", logger="autop.runner"):
        assert w.run(max_jobs=1) == 0  # online: it still claims and runs
    (body,) = registrations(plane)
    assert body["runtimes_ready"] == []
    assert [t["action"] for t in plane.terminal.values()] == ["complete"]
    remedies = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("fix: autop agent auth claude" in m for m in remedies)
    assert any("fix: autop agent auth codex" in m for m in remedies)
    assert secret not in caplog.text and "second line" not in caplog.text
    now[0] += 300  # the failed interval
    assert prober.due(now[0]) == ["claude", "codex"]
    w.probe_due(now[0])
    assert len(cli.calls) == 4 and len(registrations(plane)) == 1


@pytest.mark.parametrize(
    "execution, claude_fix, codex_fix",
    [
        (
            "container",
            "fix: install claude in the runner image, then autop agent auth claude",
            "fix: install codex in the runner image, then autop agent auth codex",
        ),
        (
            "direct-host",
            "fix: install claude on the runner host, then sign in with `claude`"
            " then /login on the runner host",
            "fix: install codex on the runner host, then sign in with"
            " `codex login` on the runner host",
        ),
    ],
)
def test_all_binaries_missing_at_start_logs_install_and_login_remedies(
    caplog, execution, claude_fix, codex_fix
):
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    cli = FakeCli(claude=FileNotFoundError("claude"), codex=FileNotFoundError("codex"))
    w, prober = probed_worker(plane, cli, now, execution=execution)
    with caplog.at_level("INFO", logger="autop.runner"):
        assert w.run(max_jobs=1) == 0
    (body,) = registrations(plane)
    assert body["runtimes_ready"] == []
    remedies = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(claude_fix in m for m in remedies)
    assert any(codex_fix in m for m in remedies)
    now[0] += 300  # the failed interval
    assert prober.due(now[0]) == ["claude", "codex"]


def test_an_older_plane_negotiates_16_and_the_field_is_ignored():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, 16))
    plane.add_job(duration_seconds=0)
    w, _ = probed_worker(plane, FakeCli(codex=(1, "", "401")), [1_000.0])
    assert w.run(max_jobs=1) == 0
    assert w.registration["protocol"] == 16
    (body,) = registrations(plane)
    assert body["protocol_max"] == PROTOCOL_MAX
    assert set(body["runtime_auth"]) == {"claude", "codex"}
    assert [t["action"] for t in plane.terminal.values()] == ["complete"]


def test_a_dict_report_without_a_prober_registers_as_today():
    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    assert worker(plane).run(max_jobs=1) == 0
    (body,) = registrations(plane)
    assert "runtime_auth" not in body and body["runtimes_ready"] == ["claude"]


def test_a_failed_re_registration_is_sent_again_on_the_next_tick():
    from autop_runner.client import PlaneError
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    now = [1_000.0]
    cli = FakeCli()
    w, _ = probed_worker(plane, cli, now)
    w.run(max_jobs=1)
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    now[0] += 3_600
    real = w.client.register

    def refuse(report):
        raise PlaneError("plane said no")

    w.client.register = refuse
    with pytest.raises(PlaneError):
        w.probe_due(now[0])
    w.client.register = real
    sent = len(registrations(plane))
    w.probe_due(now[0] + 15)  # the next tick: nothing due, nothing sent
    assert len(registrations(plane)) == sent
    now[0] += 300  # the failed interval: codex is probed and the change sent
    w.probe_due(now[0])
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]
    assert registrations(plane)[-1]["runtime_auth"]["codex"]["state"] == "failed"
    w.probe_due(now[0] + 300)  # sent: an unchanged probe sends nothing more
    assert len(registrations(plane)) == sent + 1


def test_a_drain_during_the_startup_probes_exits_before_registering():
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    w, _ = probed_worker(plane, FakeCli(), [1_000.0])
    w.prober.run = lambda argv, **kw: (w.stop.set(), FakeCli()(argv, **kw))[1]
    assert w.run() == 0
    assert registrations(plane) == []


# ── login faults (spec 029 US3) ──────────────────────────────────────────────


def test_terminal_reports_carry_the_runner_name():
    plane = FakePlane()
    done = plane.add_job(duration_seconds=0)
    failed = plane.add_job(duration_seconds=0, fail=True)
    unknown = plane.add_job(kind="implement")
    worker(plane).run(max_jobs=3)
    for job in (done, failed, unknown):
        assert plane.terminal[f"att-{job}"]["outcome"]["runner_name"] == "mini"


def _fault_world(after_fault):
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    first, second = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, _prober = probed_worker(plane, cli, [1_000.0])
    seen = {}

    def executor(session):
        if session.job["job_id"] == first:
            cli.answers["codex"] = after_fault
            return Outcome(
                "failed",
                {
                    "pre_review": {
                        "run": {"subtype": "provider_auth_fault", "provider": "codex"}
                    }
                },
            )
        seen["calls"] = [argv[0] for argv, _ in cli.calls]
        seen["registrations"] = len(registrations(plane))
        return Outcome("succeeded", {})

    w.executors = {"implement": executor}
    assert w.run(max_jobs=2) == 0
    return plane, w, seen, (first, second)


def test_a_provider_auth_fault_re_probes_before_the_next_claim(caplog):
    caplog.set_level("WARNING", logger="autop.runner")
    plane, _w, seen, (first, _second) = _fault_world((1, "", "401 Unauthorized"))
    # The fault's terminal report went out, then codex was probed again and
    # the runner re-registered without it — all before the second job ran.
    assert plane.terminal[f"att-{first}"]["action"] == "fail"
    assert seen["calls"] == ["claude", "codex", "codex"]
    assert seen["registrations"] == 2
    body = registrations(plane)[-1]
    assert body["runtimes_ready"] == ["claude"]
    assert body["runtime_auth"]["codex"]["detail"] == "401 Unauthorized"
    assert "provider login fault on codex: re-probed → failed" in caplog.text


def test_a_passing_re_probe_keeps_the_runtime_and_logs_a_transient_fault(caplog):
    caplog.set_level("WARNING", logger="autop.runner")
    _plane, _w, seen, _jobs = _fault_world((0, "ok", ""))
    assert seen["calls"] == ["claude", "codex", "codex"]
    assert seen["registrations"] == 1
    assert "re-probed → ok (transient)" in caplog.text


def test_a_failing_re_probe_never_holds_the_terminal_report(caplog):
    plane = FakePlane()
    job = plane.add_job(kind="implement")

    class Boom:
        changed = False

        def probe_all(self, stop=None):
            return {}

        def failed(self):
            return []

        def due(self, now):
            return []

        def probe(self, runtime):
            raise RuntimeError("probe crashed")

    fault = {"run": {"subtype": "provider_auth_fault", "provider": "codex"}}
    w = worker(
        plane,
        executors={"implement": lambda s: Outcome("failed", fault)},
        prober=Boom(),
    )
    assert w.run(max_jobs=1) == 0
    assert plane.terminal[f"att-{job}"]["action"] == "fail"
    assert "login re-probe of codex failed" in caplog.text


def test_a_crashed_re_probe_holds_claims_until_a_re_probe_answers(caplog):
    # Spec 029 FR-013: a re-probe that crashed proved nothing; the next claim
    # waits for one that answers, and the registration carries that answer.
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    first, second = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    answers = [RuntimeError("probe crashed"), RuntimeError("probe crashed")]
    fault = {"run": {"subtype": "provider_auth_fault", "provider": "codex"}}
    seen = {}

    def executor(session):
        if session.job["job_id"] == first:
            cli.answers["codex"] = (1, "", "401 Unauthorized")
            real = prober.run

            def flaky(argv, **kw):
                if answers:
                    cli.calls.append((list(argv), kw))
                    raise answers.pop(0)
                return real(argv, **kw)

            prober.run = flaky
            return Outcome("failed", fault)
        seen["calls"] = [argv[0] for argv, _ in cli.calls]
        return Outcome("succeeded", {})

    w.executors = {"implement": executor}
    assert w.run(max_jobs=2) == 0
    # Two crashed re-probes, then one that answers `failed`, all before the
    # second claim; the withdrawal it sends lands before that claim too.
    assert seen["calls"] == ["claude", "codex", "codex", "codex", "codex"]
    paths = [path for path, _ in plane.requests if path != "/heartbeat"]
    claims = [i for i, path in enumerate(paths) if path == "/claim"]
    landed = [i for i, path in enumerate(paths) if path == "/register"]
    assert len(claims) == 2 and len(landed) == 2 and landed[1] < claims[1]
    body = registrations(plane)[-1]
    assert body["runtimes_ready"] == ["claude"]
    assert body["runtime_auth"]["codex"]["state"] == "failed"
    assert plane.terminal[f"att-{second}"]["action"] == "complete"
    assert not w._recheck and w._owed is None
    assert caplog.text.count("login re-probe of codex failed") == 2
    assert "re-probed → failed" in caplog.text


def test_a_refused_re_registration_after_a_fault_is_owed(caplog):
    from autop_runner.client import Refused
    from tests.test_agentprobe import FakeCli

    _plane, w, _seen, _jobs = _fault_world((1, "", "401 Unauthorized"))
    w.client.register = lambda body: (_ for _ in ()).throw(Refused("no"))
    w.prober.run = FakeCli()  # the re-probe now passes: a change to register
    w._reprobe("codex")
    assert w._owed is not None
    assert "login re-probe of codex failed" in caplog.text


def test_a_refused_withdrawal_holds_the_next_claim_until_it_lands(caplog):
    # Spec 029 FR-013 / SC-001: the plane refused the re-registration that
    # withdraws codex; no claim may go out while it still offers codex.
    from autop_runner.client import Refused
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    first, second = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, _prober = probed_worker(plane, cli, [1_000.0])
    real = w.client.register
    refusals = [Refused("plane said no")]

    def register(body):
        if len(registrations(plane)) == 1 and refusals:
            plane.requests.append(("/register-refused", body))
            raise refusals.pop()
        return real(body)

    w.client.register = register
    fault = {"run": {"subtype": "provider_auth_fault", "provider": "codex"}}

    def executor(session):
        if session.job["job_id"] == first:
            cli.answers["codex"] = (1, "", "401 Unauthorized")
            return Outcome("failed", fault)
        return Outcome("succeeded", {})

    w.executors = {"implement": executor}
    assert w.run(max_jobs=2) == 0
    paths = [path for path, _ in plane.requests if path != "/heartbeat"]
    refused = paths.index("/register-refused")
    claims = [i for i, path in enumerate(paths) if path == "/claim"]
    landed = [i for i, path in enumerate(paths) if path == "/register"][1]
    # The second claim waits for the withdrawal to land after its refusal.
    assert len(claims) == 2 and refused < landed < claims[1]
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]
    assert plane.terminal[f"att-{second}"]["action"] == "complete"
    assert w._owed is None
    assert "owed re-registration refused" not in caplog.text


def test_a_refused_owed_registration_retries_before_any_claim(caplog):
    from autop_runner.client import Refused
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    w, _prober = probed_worker(plane, FakeCli(), [1_000.0])
    w._owed = 1_000.0
    real, tries = w.client.register, []

    def register(body):
        tries.append(body)
        if len(tries) < 3:
            raise Refused("plane said no")
        return real(body)

    w.client.register = register
    w.registration = {"claim_wait_seconds": 0}
    w._loop(_Budget(1))
    assert len(tries) == 3 and w._owed is None
    assert [path for path, _ in plane.requests][:2] == ["/register", "/claim"]
    assert "owed re-registration refused; holding claims" in caplog.text


def test_a_re_probe_registration_waits_for_one_in_flight():
    # Spec 029 SC-001: the probe thread and a claim thread's re-probe both
    # register; the newer body goes out after the older one, never beside it.
    from tests.test_agentprobe import FakeCli

    cli = FakeCli()
    w, prober = probed_worker(FakePlane(plane_range=(1, PROTOCOL_MAX)), cli, [1_000.0])
    prober.probe_all()
    sent, entered, release = [], threading.Event(), threading.Event()

    def register(body):
        sent.append(body["runtimes_ready"])
        if len(sent) == 1:
            entered.set()
            release.wait(5)
        return {"runner_id": "r"}

    w.client.register = register
    first = threading.Thread(target=w.register)
    first.start()
    assert entered.wait(5)
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    second = threading.Thread(target=w._reprobe, args=("codex",))
    second.start()
    second.join(0.2)
    assert sent == [["claude", "codex"]]  # the re-probe's body waits its turn
    release.set()
    first.join(5)
    second.join(5)
    assert sent == [["claude", "codex"], ["claude"]]
    assert not prober.changed


def test_a_re_probe_waits_for_a_registration_that_already_carries_its_state():
    # Spec 029 FR-013: a periodic registration snapshots the re-probe's
    # failed state (clearing `changed`) while its request is still in flight;
    # the re-probe must not return — letting the next claim go out — until
    # that request lands.
    from tests.test_agentprobe import FakeCli

    cli = FakeCli()
    w, prober = probed_worker(FakePlane(plane_range=(1, PROTOCOL_MAX)), cli, [1_000.0])
    prober.probe_all()
    sent, entered, release = [], threading.Event(), threading.Event()

    def register(body):
        sent.append(body["runtimes_ready"])
        entered.set()
        release.wait(5)
        return {"runner_id": "r"}

    w.client.register = register
    periodic = threading.Thread(target=w.register)
    probe = prober.probe

    def probe_then_periodic_snapshot(runtime):
        state = probe(runtime)
        periodic.start()  # snapshots the failed state, then blocks in flight
        assert entered.wait(5)
        return state

    prober.probe = probe_then_periodic_snapshot
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    reprobe = threading.Thread(target=w._reprobe, args=("codex",))
    reprobe.start()
    reprobe.join(0.2)
    assert not prober.changed and sent == [["claude"]]
    assert reprobe.is_alive()  # no claim while the withdrawal is in flight
    release.set()
    periodic.join(5)
    reprobe.join(5)
    assert not reprobe.is_alive()
    assert sent == [["claude"]]  # the landed registration covered it


def test_a_concurrent_claim_waits_for_a_fault_re_probe_and_its_withdrawal():
    # Spec 029 FR-013: while one claim thread re-probes a faulted runtime,
    # another must not claim on the readiness the plane still holds.
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    prober.probe_all()
    w.registration = {"claim_wait_seconds": 0}
    probing, release = threading.Event(), threading.Event()
    probe = prober.probe

    def held_probe(runtime):
        probing.set()
        release.wait(5)
        return probe(runtime)

    prober.probe = held_probe
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    reprobe = threading.Thread(target=w._reprobe, args=("codex",))
    reprobe.start()
    assert probing.wait(5)
    claimer = threading.Thread(target=w._loop, args=(_Budget(1),))
    claimer.start()
    claimer.join(0.2)
    assert claimer.is_alive()
    assert [path for path, _ in plane.requests] == []  # no claim mid-probe
    release.set()
    reprobe.join(5)
    claimer.join(5)
    paths = [path for path, _ in plane.requests if path != "/heartbeat"]
    assert paths[:2] == ["/register", "/claim"]
    assert registrations(plane)[0]["runtimes_ready"] == ["claude"]


def test_a_newer_debt_survives_an_owed_registration_that_lands_first():
    # Spec 029 SC-001: an owed registration lands, then a concurrent
    # withdrawal is refused; its debt must hold the claim until it lands.
    from autop_runner.client import Refused
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    plane.add_job(duration_seconds=0)
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    prober.probe_all()
    w.registration = {"claim_wait_seconds": 0}
    w._owed = 1_000.0
    real_client, real_register = w.client.register, w.register
    withdrawn = threading.Event()

    def client_register(body):
        if threading.current_thread() is reprobe:
            plane.requests.append(("/register-refused", body))
            raise Refused("plane said no")
        return real_client(body)

    def register():
        landed = real_register()
        if threading.current_thread() is claimer and not withdrawn.is_set():
            # Landed: the withdrawal is now taken, refused and owed.
            cli.answers["codex"] = (1, "", "401 Unauthorized")
            reprobe.start()
            reprobe.join(5)
            withdrawn.set()
        return landed

    w.client.register, w.register = client_register, register
    reprobe = threading.Thread(target=w._reprobe, args=("codex",))
    claimer = threading.Thread(target=w._loop, args=(_Budget(1),))
    claimer.start()
    claimer.join(5)
    assert withdrawn.is_set() and not claimer.is_alive()
    paths = [path for path, _ in plane.requests if path != "/heartbeat"]
    assert paths[:4] == ["/register", "/register-refused", "/register", "/claim"]
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]
    assert w._owed is None


def test_a_claim_past_the_gate_waits_for_a_fault_reported_before_it_is_sent():
    # Spec 029 FR-013: one claim thread passes the gate, then another reports
    # a login fault and starts its re-probe before the first sends its claim;
    # that claim must wait for the probe and the withdrawal.
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    faulted, _next = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    prober.probe_all()
    w.registration = {"claim_wait_seconds": 0}
    job = w.client.claim(wait_seconds=0, request_id="claim-b")["job"]
    assert job["job_id"] == faulted
    fault = {"run": {"subtype": "provider_auth_fault", "provider": "codex"}}
    w.executors = {"implement": lambda s: Outcome("failed", fault)}
    probing, release = threading.Event(), threading.Event()
    probe = prober.probe

    def held_probe(runtime):
        probing.set()
        release.wait(5)
        return probe(runtime)

    prober.probe = held_probe
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    reporter = threading.Thread(target=w.execute, args=(job,))
    settle, faulting = w._settle_owed, threading.Event()

    def settle_then_fault():
        admitted = settle()
        if threading.current_thread() is claimer and not faulting.is_set():
            faulting.set()
            reporter.start()  # B reports its fault and starts re-probing
            assert probing.wait(5)
        return admitted

    w._settle_owed = settle_then_fault
    start = len(plane.requests)
    claimer = threading.Thread(target=w._loop, args=(_Budget(1),))
    claimer.start()
    claimer.join(0.2)
    assert plane.terminal[f"att-{faulted}"]["action"] == "fail"
    assert claimer.is_alive()
    sent = [path for path, _ in plane.requests[start:] if path != "/heartbeat"]
    assert "/claim" not in sent  # no claim between the report and the probe
    release.set()
    reporter.join(5)
    claimer.join(5)
    assert not claimer.is_alive()
    paths = [path for path, _ in plane.requests[start:] if path != "/heartbeat"]
    assert paths.index("/register") < paths.index("/claim")
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]


def test_a_fault_reported_after_the_gate_admits_a_claim_waits_for_it():
    # Spec 029 FR-013: one claim thread passes the gate check, then another
    # reports a login fault before the claim is sent; the report waits for
    # that claim to land, so no claim goes out between it and its re-probe.
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    faulted, _next = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    prober.probe_all()
    w.registration = {"claim_wait_seconds": 0}
    job = w.client.claim(wait_seconds=0, request_id="claim-b")["job"]
    assert job["job_id"] == faulted
    fault = {"run": {"subtype": "provider_auth_fault", "provider": "codex"}}
    w.executors = {
        "implement": lambda s: Outcome(
            "failed" if s.job["job_id"] == faulted else "succeeded",
            fault if s.job["job_id"] == faulted else {},
        )
    }
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    reporter = threading.Thread(target=w.execute, args=(job,))
    real_claim, seen = w.client.claim, {}

    def claim(**kwargs):
        if threading.current_thread() is claimer and not seen:
            reporter.start()  # B reports its fault between gate and send
            reporter.join(0.2)
            seen["held"] = reporter.is_alive()
            seen["reported"] = f"att-{faulted}" in plane.terminal
        return real_claim(**kwargs)

    w.client.claim = claim
    start = len(plane.requests)
    claimer = threading.Thread(target=w._loop, args=(_Budget(1),))
    claimer.start()
    claimer.join(5)
    reporter.join(5)
    assert not claimer.is_alive() and not reporter.is_alive()
    assert seen == {"held": True, "reported": False}
    paths = [path for path, _ in plane.requests[start:] if path != "/heartbeat"]
    claimed = paths.index("/claim")
    reported = next(i for i, p in enumerate(paths) if p.endswith("/fail"))
    assert claimed < reported < paths.index("/register")
    assert paths.count("/claim") == 1
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]
    assert w._claiming == 0 and w._reprobing == 0


def test_a_lost_claim_reply_held_by_a_concurrent_fault_is_replayed():
    # Constitution III: the plane leased a job but the claim's reply was lost;
    # a concurrent login fault holds the retry. The next claim must replay the
    # same request id and run that lease, never orphan it for a fresh claim.
    from autop_runner.client import PlaneUnavailable
    from tests.test_agentprobe import FakeCli

    plane = FakePlane(plane_range=(1, PROTOCOL_MAX))
    leased, other = plane.add_job(kind="implement"), plane.add_job(kind="implement")
    cli = FakeCli()
    w, prober = probed_worker(plane, cli, [1_000.0])
    prober.probe_all()
    w.registration = {"claim_wait_seconds": 0}
    ran = []
    w.executors = {
        "implement": lambda s: (ran.append(s.job["job_id"]), Outcome("succeeded", {}))[
            1
        ]
    }
    real_claim, ids = w.client.claim, []
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    reprobe = threading.Thread(target=w._reprobe, args=("codex",))

    def claim(**kwargs):
        ids.append(kwargs["request_id"])
        reply = real_claim(**kwargs)
        if len(ids) == 1:
            reprobe.start()  # a fault is marked while this claim is in flight
            deadline = time.monotonic() + 5
            while not w._reprobing and time.monotonic() < deadline:
                time.sleep(0.01)
            raise PlaneUnavailable("reply lost")
        return reply

    w.client.claim = claim
    w._loop(_Budget(1))
    reprobe.join(5)
    assert len(ids) == 2 and ids[0] == ids[1]
    assert ran == [leased]
    assert plane.terminal[f"att-{leased}"]["action"] == "complete"
    assert f"att-{other}" not in plane.terminal
    paths = [path for path, _ in plane.requests if path != "/heartbeat"]
    assert paths[:3] == ["/claim", "/register", "/claim"]
    assert registrations(plane)[-1]["runtimes_ready"] == ["claude"]


# ── control requests (control spec 028 US2) ──────────────────────────────────

UPGRADE = {"action": "upgrade", "mode": "safe", "version": "0.3.0"}
RESTART = {"action": "restart", "mode": "force", "version": None}


def _control_world(tmp_path, control, sleeps=None):
    plane = FakePlane()
    plane.control_requested = control
    w = worker(plane, state_dir=tmp_path)
    if sleeps is not None:
        w.sleep = sleeps.append
    return plane, w, tmp_path / "control-request.json"


def _paths(plane, path):
    return [i for i, (p, _) in enumerate(plane.requests) if p == path]


def _speak_control(monkeypatch, plane):
    """Negotiate protocol CONTROL, as a runner and plane past US1 do."""
    monkeypatch.setattr("autop_runner.client.PROTOCOL_MAX", CONTROL)
    plane.plane_range = (16, CONTROL)


def test_a_control_request_finishes_running_jobs_before_the_marker(tmp_path, caplog):
    """S2.1: two jobs running when a third slot's claim carries the request;
    no slot claims again, both report under their leases, and only then the
    marker and `waiting`."""
    caplog.set_level("INFO", logger="autop.runner")
    plane = FakePlane()
    plane.slots = 3
    first, second = plane.add_job(kind="hold"), plane.add_job(kind="hold")
    both, marker = threading.Barrier(2, timeout=5), tmp_path / "control-request.json"
    running, lock, calls = threading.Event(), threading.Lock(), []
    seen: list[tuple[bool, bool]] = []

    def hold(session):
        if both.wait() == 0:  # both slots are executing: open the third claim
            plane.control_requested = UPGRADE
            running.set()
        # The idle slot's claim carried the request while this job runs.
        assert w.stop.wait(5)
        attempt = f"att-{session.job['job_id']}"
        seen.append((marker.exists(), attempt in plane.terminal))
        return Outcome("succeeded", {"result": "held"})

    w = worker(plane, executors={"hold": hold}, state_dir=tmp_path)
    real = w.client.claim

    def claim(**kw):
        with lock:
            calls.append(kw)
            n = len(calls)
        if n == 3:  # the idle slot asks only once both jobs are running
            assert running.wait(5)
        return real(**kw)

    w.client.claim = claim
    plane.control_state = {"state": "waiting"}
    plane.on_control = w.signalled.set  # the helper's stop, after `waiting`
    assert w.run() == 0
    assert seen == [(False, False), (False, False)]
    assert {plane.terminal[f"att-{j}"]["action"] for j in (first, second)} == {
        "complete"
    }
    assert len(_paths(plane, "/claim")) == 3  # two jobs, then the request
    finishes = [i for i, (p, _) in enumerate(plane.requests) if p.endswith("/complete")]
    assert len(finishes) == 2 and max(finishes) < min(_paths(plane, "/control"))
    record = json.loads(marker.read_text())
    assert {k: record[k] for k in ("action", "mode", "version")} == UPGRADE
    assert record["runner_id"] == "runner-1" and record["written_at"]
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert CREDENTIAL not in marker.read_text()
    assert plane.control_reports[0] == {"state": "waiting"}
    assert (
        "Autop asked this runner to upgrade to 0.3.0; finishing current jobs and "
        "claiming nothing new" in caplog.text
    )
    assert "waiting for the host helper to upgrade to 0.3.0" in caplog.text


def test_a_slot_paused_past_its_stop_check_sends_no_claim(tmp_path, monkeypatch):
    """FR-010: one slot passes its stop check and pauses before its claim;
    the other's claim carries the request meanwhile. The paused slot resumes
    into a set stop and sends nothing."""
    plane, w, marker = _control_world(tmp_path, UPGRADE)
    _speak_control(monkeypatch, plane)
    plane.slots = 2
    real, lock, calls = w._claim, threading.Lock(), []

    def claim(wait, request_id):
        with lock:
            calls.append(request_id)
            first = len(calls) == 1
        if first:  # paused until the other slot has read the request
            assert w.stop.wait(5)
        return real(wait, request_id)

    w._claim = claim
    assert w.run() == 0
    assert len(calls) == 2
    assert len(_paths(plane, "/claim")) == 1  # only the claim that asked
    assert w._claiming == 0
    assert plane.control_reports == [{"state": "waiting"}]
    assert not marker.exists()


def test_an_admitted_slot_paused_before_its_send_claims_nothing_after_the_request(
    tmp_path, monkeypatch
):
    """FR-010: both slots reach their claim together; the first admitted
    pauses before it sends. The other's claim cannot carry the request in
    that pause and leave the paused slot to send after it: one claim goes
    out, it carries the request, and the other slot sends nothing."""
    plane, w, marker = _control_world(tmp_path, UPGRADE)
    _speak_control(monkeypatch, plane)
    plane.slots = 2
    together = threading.Barrier(2, timeout=5)
    real_claim, real_send = w._claim, w.client.claim
    lock, sent, slots = threading.Lock(), [], []

    def claim(wait, request_id):
        slots.append(request_id)
        together.wait()  # both slots are claiming at once
        return real_claim(wait, request_id)

    def send(**kw):
        with lock:
            sent.append(kw["request_id"])
            first = len(sent) == 1
        if first:  # admitted, paused before the send
            w.stop.wait(0.5)
        return real_send(**kw)

    w._claim, w.client.claim = claim, send
    assert w.run() == 0
    assert len(slots) == 2
    assert len(sent) == 1
    assert len(_paths(plane, "/claim")) == 1  # only the claim that asked
    assert w.control == UPGRADE and w._claiming == 0
    assert plane.control_reports == [{"state": "waiting"}]
    assert not marker.exists()


def test_the_waiting_runner_reposts_waiting_and_never_claims(tmp_path):
    """S2.2: one `waiting` per claim interval while the record is in flight."""
    sleeps: list[float] = []
    plane, w, marker = _control_world(tmp_path, RESTART, sleeps)
    plane.add_job()
    plane.control_state = {"state": "waiting"}
    plane.control_replies = [{"state": "requested"}, {"state": "running"}]

    def report():
        if len(plane.control_reports) == 4:
            w.signalled.set()

    plane.on_control = report
    assert w.run() == 0
    assert len(_paths(plane, "/claim")) == 1  # only the claim that asked
    assert plane.control_reports == [{"state": "waiting"}] * 4
    # Each reply in flight waits an interval; the helper's stop lands
    # during the fourth report, which then exits at once.
    assert sleeps == [30] * 3
    assert plane.queue and plane.terminal == {}
    assert marker.exists()


@pytest.mark.parametrize("state", [None, "succeeded", "failed", "cancelled"])
def test_a_withdrawn_request_removes_the_marker_and_exits_zero(tmp_path, state):
    """S2.2: a terminal or absent record ends the wait so the restarted
    container claims normally."""
    plane, w, marker = _control_world(tmp_path, UPGRADE, [])
    plane.control_replies = [{"state": "waiting"}]
    plane.control_state = {"state": state}
    assert w.run() == 0
    assert len(plane.control_reports) == 2
    assert not marker.exists()
    assert len(_paths(plane, "/claim")) == 1


def test_sigterm_while_waiting_keeps_the_marker(tmp_path):
    """S2.2: the helper's `compose stop` wakes the real idle wait at once."""
    plane = FakePlane()
    plane.control_requested = RESTART
    plane.control_state = {"state": "waiting"}
    w = Worker(client(plane), REPORT, sleep=time.sleep, state_dir=tmp_path)

    def sigterm():
        w.stop.set()
        w.signalled.set()

    plane.on_control = lambda: threading.Timer(0.2, sigterm).start()
    started = time.monotonic()
    assert w.run() == 0
    assert time.monotonic() - started < 5  # not the 30 s claim interval
    assert (tmp_path / "control-request.json").exists()
    assert len(plane.control_reports) == 1


def test_an_unreachable_plane_keeps_the_runner_waiting(tmp_path):
    """S2.3: failed reports retry with the capped backoff; no claim, no exit."""
    sleeps: list[float] = []
    plane, w, marker = _control_world(tmp_path, UPGRADE, sleeps)
    plane.control_state = {"state": "waiting"}

    def report():
        if len(plane.control_reports) == 1:
            plane.down_for = 4
        else:
            w.signalled.set()

    plane.on_control = report
    assert w.run() == 0
    assert sleeps == [30, 1, 2, 4, 8]  # interval, backoff; then the stop
    assert len(_paths(plane, "/control")) == 6
    assert len(plane.control_reports) == 2
    assert len(_paths(plane, "/claim")) == 1
    assert marker.exists()


def test_a_reply_without_the_key_changes_nothing(tmp_path):
    """S2.4: a plane below 20 never sends the key; the worker runs as today."""
    plane = FakePlane()
    job = plane.add_job(duration_seconds=0)
    w = worker(plane, state_dir=tmp_path)
    assert w.run(max_jobs=1) == 0
    assert plane.terminal[f"att-{job}"]["action"] == "complete"
    assert w.control is None
    assert _paths(plane, "/control") == []
    assert list(tmp_path.iterdir()) == []


def test_claims_stay_concurrent_below_protocol_20(tmp_path):
    """S2.4/FR-012: below 20 no reply carries the key, so idle slots claim
    at once as today: a slow claim holds no other slot."""
    plane = FakePlane()
    plane.slots = 2
    w = worker(plane, state_dir=tmp_path)
    real = w.client.claim
    together = threading.Barrier(2, timeout=5)
    met: list[str] = []

    def send(**kw):
        try:
            together.wait()  # both slots' claims are in flight at once
            met.append(kw["request_id"])
        finally:
            w.stop.set()
        return real(**kw)

    w.client.claim = send
    assert w.run() == 0
    assert w.registration["protocol"] < CONTROL
    assert len(met) == 2
    assert w.control is None


@pytest.mark.parametrize("refusal", ["unauthorized", "incompatible"])
def test_sigterm_during_a_refused_report_exits_zero_keeping_the_marker(
    tmp_path, refusal
):
    """S2.2: a SIGTERM that lands while a `waiting` report is refused with
    401 or 426 still exits 0 and leaves the marker for the helper."""
    plane, w, marker = _control_world(tmp_path, RESTART, [])

    def report(state, **detail):
        w.signal_received()  # the helper's stop, during the report
        if refusal == "unauthorized":
            raise Unauthorized("the runner credential was rejected; re-enroll")
        raise Incompatible(1, 2)

    w.client.control_report = report
    assert w.run() == 0
    assert json.loads(marker.read_text())["action"] == "restart"
    assert len(_paths(plane, "/claim")) == 1


def test_a_refused_report_keeps_waiting(tmp_path):
    """A plane refusal other than 401/426 leaves the runner idle."""
    sleeps: list[float] = []
    plane, w, marker = _control_world(tmp_path, UPGRADE, sleeps)
    plane.control_state = {"state": None}
    real, calls = w.client.control_report, []

    def report(state, **detail):
        calls.append(state)
        if len(calls) == 1:
            raise PlaneError("Autop answered 404 for /control")
        return real(state, **detail)

    w.client.control_report = report
    assert w.run() == 0
    assert calls == ["waiting", "waiting"] and sleeps == [30]
    assert not marker.exists()  # withdrawn after the refusal
    assert list(tmp_path.iterdir()) == []


def test_the_marker_is_a_fresh_0600_record_over_an_old_one(tmp_path):
    """Renamed into place: never half written, never an old file's mode."""
    plane, w, marker = _control_world(tmp_path, RESTART, [])
    marker.write_text("{}")
    marker.chmod(0o644)
    part = tmp_path / ".control-request.json.part"  # left by a crash
    part.write_text("")
    part.chmod(0o644)
    plane.control_state = {"state": "waiting"}
    plane.on_control = w.signalled.set
    assert w.run() == 0
    assert json.loads(marker.read_text())["action"] == "restart"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["control-request.json"]


@pytest.mark.parametrize("reply", [{}, None, {"state": "paused"}, ["waiting"]])
def test_an_unreadable_reply_keeps_the_runner_waiting(tmp_path, reply):
    """FR-011: only a terminal record or `{"state": null}` ends the wait; a
    body that is neither keeps the marker and reports again next interval."""
    sleeps: list[float] = []
    plane, w, marker = _control_world(tmp_path, UPGRADE, sleeps)
    real, calls = w.client.control_report, []

    def report(state, **detail):
        calls.append(state)
        if len(calls) == 2:
            w.signalled.set()  # the helper's stop
            return real(state, **detail)
        return reply

    w.client.control_report = report
    assert w.run() == 0
    assert calls == ["waiting", "waiting"] and sleeps == [30]
    assert marker.exists()
    assert len(_paths(plane, "/claim")) == 1


def test_a_control_request_stops_claiming_before_it_is_logged(tmp_path, caplog):
    """FR-010: `stop` is set before the log line is written, so no finished
    slot can claim again while it is."""
    import logging

    caplog.set_level("INFO", logger="autop.runner")
    plane, w, _ = _control_world(tmp_path, UPGRADE, [])
    plane.control_state = {"state": None}
    seen: list[bool] = []

    class Spy(logging.Filter):
        def filter(self, record):
            if record.msg.startswith("Autop asked this runner to"):
                seen.append(w.stop.is_set())
            return True

    spy, logger = Spy(), logging.getLogger("autop.runner")
    logger.addFilter(spy)
    try:
        assert w.run() == 0
    finally:
        logger.removeFilter(spy)
    assert seen == [True]


@pytest.mark.parametrize("state", [None, "succeeded", "failed", "cancelled"])
def test_sigterm_racing_a_terminal_reply_keeps_the_marker(tmp_path, state):
    """S2.2: SIGTERM that lands while the report is in flight wins over the
    reply it returns; the helper stopping the runner reads the marker."""
    plane, w, marker = _control_world(tmp_path, UPGRADE, [])
    plane.control_state = {"state": state}
    plane.on_control = w.signalled.set  # before the terminal reply is read
    assert w.run() == 0
    assert marker.exists()
    assert len(plane.control_reports) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_sigterm_racing_the_marker_cleanup_keeps_the_marker(
    tmp_path, monkeypatch, when
):
    """S2.2: SIGTERM lands after the terminal reply passed the signal check,
    just before or just after the unlink; the helper still reads the marker."""
    import pathlib

    plane, w, marker = _control_world(tmp_path, UPGRADE, [])
    plane.control_state = {"state": "succeeded"}
    real, hits = pathlib.Path.unlink, []

    def unlink(self, missing_ok=False):
        if self == marker and when == "before":
            hits.append(w._signalled())
            w.signal_received()
        real(self, missing_ok=missing_ok)
        if self == marker and when == "after":
            hits.append(w._signalled())
            w.signal_received()

    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    assert w.run() == 0
    assert hits == [False]  # past the check: only the cleanup can see it
    assert json.loads(marker.read_text())["action"] == "upgrade"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["control-request.json"]


def test_sigterm_after_the_cleanup_returned_restores_the_marker(tmp_path):
    """S2.2: the handler itself restores a cleared marker, so a SIGTERM
    between the cleanup's last check and the process exit still keeps it."""
    plane, w, marker = _control_world(tmp_path, RESTART, [])
    plane.control_state = {"state": None}
    assert w.run() == 0
    assert not marker.exists()
    w.signal_received()
    assert json.loads(marker.read_text())["action"] == "restart"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["control-request.json"]


def test_sigterm_without_a_marker_writes_none(tmp_path):
    """No control request, or one never cleared: the handler writes nothing."""
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    w = worker(plane, state_dir=tmp_path)
    assert w.run(max_jobs=1) == 0
    w.signal_received()
    assert list(tmp_path.iterdir()) == []
