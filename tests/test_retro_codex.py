"""Native app-server seam, with a fake CLI and no network/model calls."""

from __future__ import annotations

import json
import os
import sys

import pytest

from autop_runner.client import PlaneClient
from autop_runner.executor import retro, retro_codex
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

FAKE = r"""#!PYTHON
import json, os, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli " + os.environ.get("VERSION", "0.160.0"))
    sys.exit(0)
logs = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(logs.glob("argv-*.json")))
(logs / f"argv-{n}.json").write_text(json.dumps(sys.argv))
(logs / f"env-{n}.json").write_text(json.dumps(sorted(os.environ)))
(logs / f"cwd-{n}.txt").write_text(os.getcwd())
mode = os.environ.get("SCENARIO", "ok")
answers = json.loads(os.environ["ANSWERS"])
def emit(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    with (logs / f"rpc-{n}.jsonl").open("a") as f:
        f.write(line)
    method, p = msg.get("method"), msg.get("params", {})
    result = {}
    if method == "initialize":
        result = {"userAgent": "codex/0.160.0"}
    elif method == "mcpServerStatus/list":
        result = {"data": [{"name": "github"}], "nextCursor": None}
        if p.get("threadId"):
            result["data"] = [{"name": "github", "runtimeStatus": "disabled",
                               "tools": {}, "resources": [], "resourceTemplates": []}]
            if mode == "mcp":
                result["data"] = [{"name": "unexpected"}]
            if mode == "mcp_connected":
                result["data"][0]["runtimeStatus"] = "connected"
            if mode == "mcp_cached":
                result["data"][0]["tools"] = {"shell": {}}
            if mode == "mcp_resource":
                result["data"][0]["resources"] = [{"uri": "file:///secret"}]
    elif method == "thread/start":
        result = {"model": p["model"], "modelProvider": p["modelProvider"], "thread": {
            "id": "thread-1", "ephemeral": True,
            "environments": [{"environmentId": "local"}] if mode == "environment" else [],
        }}
        if mode == "missing_environment":
            del result["thread"]["environments"]
        if mode == "wrong_model":
            result["model"] = "gpt-6-luna"
        if mode == "wrong_provider":
            result["modelProvider"] = "local"
    elif method == "turn/start":
        result = {"turn": {"id": "turn-1", "status": "inProgress"}}
    if "id" in msg:
        emit({"id": msg["id"], "result": result})
    if method == "turn/start":
        if mode == "rerouted":
            emit({"method": "model/rerouted", "params": {"toModel": "gpt-6-luna"}})
            continue
        if mode == "warning":
            emit({"method": "configWarning", "params": {"summary": "managed override"}})
            continue
        if mode == "userns":
            emit({"method": "configWarning", "params": {"summary": USERNS}})
        if mode == "hang":
            continue
        if mode == "request":
            emit({"id": "server-1", "method": "item/commandExecution/requestApproval",
                  "params": {}})
            continue
        if mode == "tool":
            emit({"method": "item/started", "params": {"item": {"type": "commandExecution"}}})
            continue
        emit({"method": "thread/tokenUsage/updated", "params": {
            "tokenUsage": {"total": {"inputTokens": 100, "outputTokens": 20,
                                    "cachedInputTokens": 10}}}})
        emit({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "phase": "final_answer",
            "text": answers[min(n, len(answers)-1)],
        }}})
        emit({"method": "turn/completed", "params": {"turn": {
            "id": "turn-1", "status": "failed" if mode == "failed" else "completed",
            "error": {"message": "model unavailable"} if mode == "failed" else None,
        }}})
"""


@pytest.fixture
def run(tmp_path):
    cli = tmp_path / "codex"
    cli.write_text(
        FAKE.replace("#!PYTHON", "#!" + sys.executable).replace(
            "USERNS", repr(retro_codex.CONTAINER_SANDBOX_WARNING)
        )
    )
    cli.chmod(0o700)
    logs = tmp_path / "logs"
    logs.mkdir()

    def go(
        answers=("[]",), *, scenario="ok", extra_args=(), version="0.160.0", timeout=10
    ):
        settings = RuntimeSettings(
            state_dir=tmp_path / "state",
            claude_bin=str(cli),
            provider_bins={"codex": str(cli)},
            job_timeout_seconds=timeout,
        )
        env = {
            "PATH": os.environ["PATH"],
            "LOG_DIR": str(logs),
            "ANSWERS": json.dumps(answers),
            "SCENARIO": scenario,
            "VERSION": version,
            "GH_TOKEN": "must-not-reach-the-analyst",
            "AUTOP_RUNNER_TOKEN": "must-not-reach-the-analyst",
            "GIT_CONFIG_COUNT": "1",
            "GIT_DIR": "/must-not-access/repo/.git",
            "GIT_WORK_TREE": "/must-not-access/repo",
            "AUTOP_TOKEN_SOCKET": "must-not-reach-the-analyst",
        }
        plane = FakePlane()
        plane.add_job(
            kind="retro",
            evidence={"incidents": [{"reason": "flaky"}]},
            allowed_repos=["acme/control"],
            min_protocol=7,
            route={
                "flow": "retro",
                "full": {
                    "provider": "codex",
                    "model": "gpt-6-astra",
                    "effort": "high",
                    "max_turns": 8,
                    "extra_args": list(extra_args),
                },
            },
        )
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        worker = Worker(
            client,
            {},
            sleep=lambda _: None,
            executors={"retro": retro.make_retro_executor(settings, env)},
        )
        job = client.claim(wait_seconds=0, request_id="req-retro-0001")["job"]
        worker.execute(job)
        return plane.terminal[job["attempt_id"]], logs

    return go


def _rpc(logs, n=0):
    return [json.loads(x) for x in (logs / f"rpc-{n}.jsonl").read_text().splitlines()]


def test_astra_runs_without_an_environment_or_github_credentials(run):
    report, logs = run()
    assert report["action"] == "complete" and report["outcome"]["proposals"] == []
    argv = json.loads((logs / "argv-0.json").read_text())
    assert argv[1:4] == ["app-server", "--listen", "stdio://"]
    assert "features.hooks=false" in argv and 'web_search="disabled"' in argv
    assert "features.apps=false" in argv and "features.plugins=false" in argv
    assert not any("dangerously" in arg for arg in argv)
    env = json.loads((logs / "env-0.json").read_text())
    assert not {
        "GH_TOKEN",
        "AUTOP_RUNNER_TOKEN",
        "GIT_CONFIG_COUNT",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "AUTOP_TOKEN_SOCKET",
    } & set(env)
    messages = _rpc(logs)
    start = next(m["params"] for m in messages if m.get("method") == "thread/start")
    assert start["model"] == "gpt-6-astra" and start["ephemeral"] is True
    assert start["environments"] == [] and start["dynamicTools"] == []
    assert start["config"]["mcp_servers"]["github"]["enabled"] is False
    turn = next(m["params"] for m in messages if m.get("method") == "turn/start")
    assert turn["environments"] == [] and turn["effort"] == "high"
    assert '"reason":"flaky"' in turn["input"][0]["text"]
    assert not os.path.exists((logs / "cwd-0.txt").read_text())


def test_astra_strict_json_retry_still_fingerprints_proposals(run):
    proposal = {
        "title": "Cap retries",
        "body": "Problem, evidence, change.",
        "repo": "acme/control",
    }
    report, logs = run(["not JSON", json.dumps([proposal])])
    assert report["action"] == "complete"
    assert report["outcome"]["proposals"][0]["fingerprint"].startswith("sha256:")
    turn = next(m for m in _rpc(logs, 1) if m.get("method") == "turn/start")
    assert "strict JSON format reminder" in turn["params"]["input"][0]["text"]


@pytest.mark.parametrize(
    "scenario",
    [
        "environment",
        "missing_environment",
        "wrong_model",
        "wrong_provider",
        "mcp",
        "mcp_connected",
        "mcp_cached",
        "mcp_resource",
    ],
)
def test_isolation_must_be_acknowledged_before_evidence_is_sent(run, scenario):
    report, logs = run(scenario=scenario)
    assert report["action"] == "fail" and report["effect_free"] is True
    assert not any(m.get("method") == "turn/start" for m in _rpc(logs))
    assert report["outcome"]["run"]["subtype"] == "analyst_isolation_failed"


@pytest.mark.parametrize("scenario", ["request", "tool", "rerouted", "warning"])
def test_unexpected_tool_activity_aborts_instead_of_approving_it(run, scenario):
    report, logs = run(scenario=scenario)
    assert report["action"] == "fail"
    assert report["outcome"]["run"]["subtype"] == "analyst_isolation_failed"
    assert not any(m.get("id") == "server-1" for m in _rpc(logs))


def test_arguments_and_old_clis_are_refused_before_starting_the_server(run):
    report, logs = run(extra_args=["--enable", "shell_tool"])
    assert report["action"] == "fail" and not list(logs.glob("argv-*.json"))
    report, logs = run(version="0.159.0")
    assert report["action"] == "fail" and not list(logs.glob("argv-*.json"))


def test_unavailable_model_is_a_failure_not_a_provider_fallback(run):
    report, logs = run(scenario="failed")
    assert (
        report["action"] == "fail" and "model unavailable" in report["outcome"]["note"]
    )
    assert len(list(logs.glob("argv-*.json"))) == 1


def test_timeout_kills_a_stalled_analyst(run):
    report, _ = run(scenario="hang", timeout=1)
    assert report["action"] == "fail"
    assert report["outcome"]["run"]["subtype"] == "timeout"


def test_a_config_warning_names_itself_in_the_failure(run):
    """web#1380's follow-ups (2026-10-22) failed as a bare "The agent reported
    analyst_isolation_failed": Codex's warning was that bubblewrap was not on
    PATH, and neither the headline nor the note carried it."""
    report, _ = run(scenario="warning")
    assert report["outcome"]["run"]["subtype"] == "analyst_isolation_failed"
    assert "managed override" in json.dumps(report["outcome"])


def test_the_container_accepts_only_codexs_user_namespace_warning(run, monkeypatch):
    """Docker's default seccomp profile denies user namespaces, so Codex's
    bubblewrap sandbox cannot start in the runner container. There the
    container is the boundary and the analyst stays tool-free, so that one
    warning is accepted (operator choice, R035); any other still fails."""
    monkeypatch.setenv("AUTOP_EXECUTION", "container")
    report, _ = run(scenario="userns")
    assert report["action"] != "fail"
    report, _ = run(scenario="warning")
    assert report["outcome"]["run"]["subtype"] == "analyst_isolation_failed"


def test_a_direct_host_still_refuses_the_user_namespace_warning(run, monkeypatch):
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    report, _ = run(scenario="userns")
    assert report["outcome"]["run"]["subtype"] == "analyst_isolation_failed"
