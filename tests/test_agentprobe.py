"""Spec 029 US2: the worker's login probe (fake CLIs, no live process)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import threading

from autop_runner.executor.agentprobe import Prober
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.setup import agentauth

TOKEN = "sk-ant-oat01-" + "s" * 40


class FakeCli:
    """Answers each runtime's probe from a table; records every call."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        runtime = next(r for r in agentauth.PROBES if argv[0].endswith(r))
        answer = self.answers.get(runtime, (0, "ok", ""))
        if isinstance(answer, BaseException):
            raise answer
        code, out, err = answer
        return subprocess.CompletedProcess(argv, code, out, err)


def settings(**env) -> RuntimeSettings:
    return RuntimeSettings.from_env({"AUTOP_STATE": "/tmp/autop-test", **env})


def prober(cli, runtimes=("claude", "codex"), clock=lambda: 1_000.0, **env):
    return Prober(list(runtimes), settings(**env), {"HOME": "/h"}, run=cli, clock=clock)


def test_probe_argv_is_the_agent_status_probe_with_the_configured_binary():
    cli = FakeCli()
    p = prober(
        cli,
        AUTOP_CLAUDE_BIN="/opt/bin/claude",
        AUTOP_CODEX_BIN="/opt/bin/codex",
    )
    p.probe_all()
    (claude, kw), (codex, _) = cli.calls
    assert claude == ["/opt/bin/claude", *agentauth.PROBES["claude"][1:]]
    assert codex == ["/opt/bin/codex", *agentauth.PROBES["codex"][1:]]
    assert kw["stdin"] is subprocess.DEVNULL and kw["capture_output"] is True
    assert kw["text"] is True and kw["errors"] == "replace"
    assert kw["timeout"] == agentauth.CHECK_TIMEOUT == 180
    assert kw["env"]["HOME"] == "/h"  # the environment jobs run with
    cwd = pathlib.Path(kw["cwd"])
    assert cwd.name.startswith("autop-probe-") and not cwd.exists()  # removed
    # Without overrides the provider's own name is the binary.
    default = FakeCli()
    prober(default, runtimes=("gemini",)).probe_all()
    assert default.calls[0][0] == list(agentauth.PROBES["gemini"])


def test_a_401_answer_is_failed_with_one_redacted_line():
    cli = FakeCli(codex=(1, "", "noise\nunexpected status 401 Unauthorized\nmore"))
    p = prober(cli)
    p.probe_all()
    assert p.states["codex"].state == "failed"
    assert p.states["codex"].detail == "unexpected status 401 Unauthorized"
    assert p.states["codex"].checked_at == "1970-01-01T00:16:40+00:00"
    assert p.ready() == ["claude"] and p.failed() == ["codex"]


def test_a_claude_error_result_is_failed_even_with_exit_zero():
    out = json.dumps({"type": "result", "is_error": True, "result": "Invalid API key"})
    p = prober(FakeCli(claude=(0, out, "")))
    assert p.probe("claude").state == "failed"
    assert p.ready() == ["codex"]


def test_a_network_error_is_inconclusive_and_keeps_readiness():
    cli = FakeCli(codex=(1, "", "error sending request: connection refused"))
    p = prober(cli)
    p.probe_all()
    # Never conclusively probed: still ready, nothing changed.
    assert p.states["codex"].state == "inconclusive"
    assert p.ready() == ["claude", "codex"]
    p.report()
    # After a conclusive failure, an inconclusive answer keeps it failed.
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    p.probe("codex")
    p.report()
    cli.answers["codex"] = (1, "", "503 Service Unavailable")
    assert p.probe("codex").state == "inconclusive"
    # Readiness stays as it was; the reported state changed (FR-008).
    assert p.ready() == ["claude"] and p.changed
    p.report()
    cli.answers["codex"] = (1, "", "429 Too Many Requests")
    p.probe("codex")
    assert not p.changed  # inconclusive again: nothing to report


def test_claude_weekly_quota_does_not_remove_a_healthy_runtime():
    cli = FakeCli()
    p = prober(cli)
    p.probe_all()
    p.report()
    cli.answers["claude"] = (
        1,
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "api_error_status": 429,
                "api_error": "usage_limit_reached",
                "result": "You've hit your weekly limit",
            }
        ),
        "",
    )
    assert p.probe("claude").state == "inconclusive"
    assert p.ready() == ["claude", "codex"]
    assert p.failed() == []
    assert p.changed


def test_a_hung_probe_fails_after_the_timeout():
    p = prober(FakeCli(codex=subprocess.TimeoutExpired(["codex"], 180)))
    state = p.probe("codex")
    assert (state.state, state.detail) == ("failed", "no answer within 180s")


def test_a_missing_binary_is_failed():
    p = prober(FakeCli(codex=FileNotFoundError("codex")))
    assert p.probe("codex").detail == "binary not found"
    assert p.failed() == ["codex"]
    assert p.remedy("codex", "direct-host") == (
        "install codex on the runner host, then sign in with `codex login` on the"
        " runner host"
    )
    assert p.remedy("codex", "container") == (
        "install codex in the runner image, then autop agent auth codex"
    )


def test_a_binary_the_os_refuses_to_start_is_failed_not_a_crash():
    p = prober(FakeCli(codex=PermissionError(13, "Permission denied")))
    state = p.probe("codex")
    assert (state.state, state.detail) == (
        "failed",
        "could not run codex: Permission denied",
    )


def test_due_honours_both_intervals_and_clamps():
    now = [1_000.0]
    cli = FakeCli(codex=(1, "", "401"))
    p = prober(cli, clock=lambda: now[0])
    assert p.due(now[0]) == ["claude", "codex"]  # never probed
    p.probe_all()
    assert p.due(1_000.0 + 299) == []
    assert p.due(1_000.0 + 300) == ["codex"]  # failed interval
    assert p.due(1_000.0 + 3_600) == ["claude", "codex"]  # healthy interval
    custom = settings(
        AUTOP_AGENT_PROBE_INTERVAL_SECONDS="600",
        AUTOP_AGENT_PROBE_FAILED_INTERVAL_SECONDS="120",
    )
    assert custom.agent_probe_interval_seconds == 600
    assert custom.agent_probe_failed_interval_seconds == 120
    clamped = settings(
        AUTOP_AGENT_PROBE_INTERVAL_SECONDS="999999",
        AUTOP_AGENT_PROBE_FAILED_INTERVAL_SECONDS="5",
    )
    assert clamped.agent_probe_interval_seconds == 86_400
    assert clamped.agent_probe_failed_interval_seconds == 60  # clamped (FR-005)
    low = settings(
        AUTOP_AGENT_PROBE_INTERVAL_SECONDS="0",
        AUTOP_AGENT_PROBE_FAILED_INTERVAL_SECONDS="-30",
    )
    assert low.agent_probe_interval_seconds == 60
    assert low.agent_probe_failed_interval_seconds == 60
    junk = settings(AUTOP_AGENT_PROBE_INTERVAL_SECONDS="hourly")
    assert junk.agent_probe_interval_seconds == 3_600  # not a number: default
    default = settings()
    assert default.agent_probe_interval_seconds == 3_600
    assert default.agent_probe_failed_interval_seconds == 300


def test_report_clears_changed():
    cli = FakeCli(codex=(1, "", "401"))
    p = prober(cli)
    p.probe_all()
    assert p.changed
    report = p.report()
    assert not p.changed
    assert report["codex"] == {
        "state": "failed",
        "checked_at": "1970-01-01T00:16:40+00:00",
        "detail": "401",
    }
    assert report["claude"]["state"] == "ok" and report["claude"]["detail"] == ""
    p.probe_all()  # the same answers: nothing changed
    assert not p.changed
    cli.answers["codex"] = (0, "ok", "")
    p.probe("codex")
    assert p.changed and p.ready() == ["claude", "codex"]


def test_no_secret_shaped_text_survives():
    noisy = "\n".join(
        [f"line {i} {TOKEN}" for i in range(50)]
        + [f"401 Unauthorized: bad token {TOKEN} AIzaSyD-abcdefgh " + "y" * 900]
    )
    p = prober(FakeCli(codex=(1, noisy, noisy)))
    p.probe_all()
    sent = json.dumps(p.report())
    assert TOKEN not in sent and "sk-ant" not in sent and "AIzaSy" not in sent
    assert "line 3" not in sent  # one line, not the output
    assert len(p.states["codex"].detail) <= 300
    assert not hasattr(p, "stdout") and "stdout" not in vars(p)


def test_remedy_names_the_container_and_host_commands():
    p = prober(FakeCli(codex=(1, "", "401")))
    p.probe_all()
    assert p.remedy("codex", "container") == "autop agent auth codex"
    assert p.remedy("claude", "container") == "autop agent auth claude"
    assert (
        p.remedy("codex", "direct-host")
        == "sign in with `codex login` on the runner host"
    )
    assert p.remedy("claude", "direct-host") == (
        "sign in with `claude` then /login on the runner host"
    )
    assert p.remedy("codex", "") == "sign codex in on the runner"


def test_a_runtime_without_a_probe_is_reported_failed_and_not_ready():
    cli = FakeCli()
    p = prober(cli, runtimes=("claude", "kimi"))
    states = p.probe_all()
    assert [argv[0] for argv, _ in cli.calls] == ["claude"]  # nothing run
    assert set(states) == {"claude", "kimi"}
    assert p.report()["kimi"] == {
        "state": "failed",
        "checked_at": "1970-01-01T00:16:40+00:00",
        "detail": "no login probe for kimi",
    }
    assert p.ready() == ["claude"] and p.failed() == ["kimi"]
    assert p.remedy("kimi", "container") == "remove kimi from the runner's runtimes"
    p.probe_all()  # the same answer: nothing changed, still nothing run
    assert not p.changed and len(cli.calls) == 2


def test_the_probe_reads_no_credential_file(monkeypatch):
    opened: list[str] = []
    real_open = open

    def spy(path, *a, **kw):
        opened.append(os.fspath(path))
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", spy)
    prober(FakeCli()).probe_all()
    assert opened == []


def test_the_probe_env_is_scrubbed_like_a_jobs():
    cli = FakeCli()
    env = {
        "HOME": "/h",
        "PATH": "/bin",
        "CLAUDE_CODE_OAUTH_TOKEN": "provider-login-untouched",
        "AUTOP_RUNNER_TOKEN": "autop_runner_" + "r" * 30,
        "GH_TOKEN": "ghp_" + "g" * 36,
        "GIT_DIR": "/elsewhere",
    }
    Prober(["codex"], settings(), env, run=cli).probe_all()
    sent = cli.calls[0][1]["env"]
    assert {k: sent[k] for k in ("HOME", "PATH", "CLAUDE_CODE_OAUTH_TOKEN")} == {
        "HOME": "/h",
        "PATH": "/bin",
        "CLAUDE_CODE_OAUTH_TOKEN": "provider-login-untouched",
    }
    assert not {"AUTOP_RUNNER_TOKEN", "GH_TOKEN", "GIT_DIR"} & set(sent)
    assert sent["GIT_TERMINAL_PROMPT"] == "0"  # as a job's git


def test_a_set_stop_skips_the_remaining_probes():
    import threading

    stop = threading.Event()

    def run(argv, **kw):
        stop.set()  # a drain arrives during the first probe
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    p = Prober(["claude", "codex"], settings(), {}, run=run)
    assert list(p.probe_all(stop)) == ["claude"]


def test_a_record_racing_a_registration_snapshot_waits_and_stays_owed():
    # Spec 029 SC-001: a claim thread's fault re-probe can record while the
    # probe thread takes a registration snapshot. The record waits for it, so
    # the ready list and the states agree, and the failure stays a change.
    cli = FakeCli()
    p = prober(cli)
    p.probe_all()
    p.snapshot()
    cli.answers["codex"] = (1, "", "401 Unauthorized")
    recorder = threading.Thread(target=p.probe, args=("codex",))
    ready = p.ready

    def racing_ready():
        recorder.start()
        recorder.join(0.2)
        assert recorder.is_alive()  # held off until the snapshot is taken
        return ready()

    p.ready = racing_ready
    runtimes, auth = p.snapshot()
    recorder.join(5)
    assert runtimes == ["claude", "codex"] and auth["codex"]["state"] == "ok"
    assert p.changed  # the failure recorded after the snapshot is still owed
    p.ready = ready
    runtimes, auth = p.snapshot()
    assert runtimes == ["claude"] and auth["codex"]["state"] == "failed"


def test_an_overtaken_probe_never_overwrites_a_newer_answer():
    # Spec 029 SC-001: a periodic probe that started before the login lapsed
    # can finish after a fault re-probe of the same runtime recorded `failed`;
    # its stale `ok` is dropped, so the lapsed runtime is never re-advertised.
    release, entered = threading.Event(), threading.Event()
    lapsed = FakeCli(codex=(1, "", "401 Unauthorized"))

    def cli(argv, **kw):
        if threading.current_thread().name == "periodic":
            entered.set()
            assert release.wait(5)
            return subprocess.CompletedProcess(argv, 0, "ok", "")
        return lapsed(argv, **kw)

    p = prober(cli)
    periodic = threading.Thread(target=p.probe, args=("codex",), name="periodic")
    periodic.start()
    assert entered.wait(5)
    assert p.probe("codex").state == "failed"  # the fault re-probe
    p.snapshot()
    release.set()
    periodic.join(5)
    assert not periodic.is_alive()
    assert p.states["codex"].state == "failed"
    assert p.ready() == ["claude"] and p.failed() == ["codex"]
    assert not p.changed  # the dropped answer is no change to register


def test_a_failed_answer_overtaken_by_an_inconclusive_one_still_withdraws():
    # Spec 029 SC-001: a periodic probe that started after the fault re-probe
    # finishes first, inconclusive; the re-probe's later `failed` is still the
    # newest conclusive answer, so the lapsed runtime stops being advertised.
    release, entered = threading.Event(), threading.Event()

    def cli(argv, **kw):
        if threading.current_thread().name == "fault":
            entered.set()
            assert release.wait(5)
            return subprocess.CompletedProcess(argv, 1, "", "401 Unauthorized")
        return subprocess.CompletedProcess(argv, 1, "", "503 Service Unavailable")

    p = prober(FakeCli())
    assert p.probe("codex").state == "ok"  # the last conclusive answer
    p.snapshot()
    p.run = cli
    answer = {}
    fault = threading.Thread(
        target=lambda: answer.update(state=p.probe("codex").state), name="fault"
    )
    fault.start()
    assert entered.wait(5)
    assert p.probe("codex").state == "inconclusive"  # the newer periodic probe
    p.snapshot()
    release.set()
    fault.join(5)
    assert not fault.is_alive()
    assert answer["state"] == "failed"
    assert p.states["codex"].state == "failed"
    assert p.ready() == ["claude"] and p.failed() == ["codex"]
    assert p.changed  # the withdrawal is a change to register
    # A conclusive answer newer than it still wins over the stale one.
    late, started = threading.Event(), threading.Event()

    def slow(argv, **kw):
        if threading.current_thread().name == "stale":
            started.set()
            assert late.wait(5)
            return subprocess.CompletedProcess(argv, 1, "", "401 Unauthorized")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    p.run = slow
    stale = threading.Thread(target=p.probe, args=("codex",), name="stale")
    stale.start()
    assert started.wait(5)
    assert p.probe("codex").state == "ok"
    late.set()
    stale.join(5)
    assert p.states["codex"].state == "ok" and p.ready() == ["claude", "codex"]
