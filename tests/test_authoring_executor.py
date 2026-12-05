"""`authoring_turn` on the runner, end to end (spec 042 US6, S6.1-S6.6).

Real pieces: git (a bare control origin, the customer's clone), the worktree
plumbing, the per-job token broker and `gh` shim, the worker's lease session.
Faked: the agent CLI (scripted by `SCENARIO`), `gh` and the plane.
"""

from __future__ import annotations

import json
import os
import pathlib
import time
from types import SimpleNamespace

import pytest

from autop_runner import protocol
from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import authoring, gitops, runtime_prep
from autop_runner.executor.registry import build_executors
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.conftest import git_metadata
from tests.fakeplane import CREDENTIAL, FakePlane
from tests.test_pr_flows import git, script

SID = "s1"
BRANCH = f"authoring/{SID}"
BODY = (  # ~20 KiB
    "A line of the issue body, long enough to matter.\n" * 420
    + "\n## Size budget\nupper bound <= 40\n"
)
ROUTE = {
    "flow": "issue_authoring",
    "full": {"provider": "claude", "model": "opus", "max_turns": 40, "effort": "high"},
}

FAKE_AGENT = r"""#!{python}
import json, os, pathlib, sys, subprocess, time
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("run-*.json")))
keys = ("AUTOP_GH_MODE", "AUTOP_PUSH_REFS", "AUTOP_TOKEN_SOCKET", "GH_TOKEN",
        "TMPDIR", "TMP", "TEMP")
(log / f"run-{{n}}.json").write_text(json.dumps({{
    "argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt,
    "env": {{k: os.environ.get(k) for k in keys}},
    "scratch_exists": pathlib.Path(os.environ["TMPDIR"]).is_dir(),
    "branch": subprocess.run(["git", "branch", "--show-current"],
                             capture_output=True, text=True).stdout.strip(),
}}))
scenario = os.environ["SCENARIO"]
resumed = "--resume" in sys.argv
codex = sys.argv[1:2] == ["exec"]
def emit(evt): print(json.dumps(evt), flush=True)
def finish(text):
    if codex:
        emit({{"type": "item.completed",
               "item": {{"type": "agent_message", "text": text}}}})
        emit({{"type": "turn.completed", "usage": {{"input_tokens": 1}}}})
    else:
        emit({{"type": "result", "subtype": "success", "result": text,
               "num_turns": 2}})
    sys.exit(0)
ask = "Which repositories?\n```json\n" + json.dumps(
    {{"kind": "ask", "reply": "x", "choices": ["app", "web"],
      "provider_session": "made-up", "extra": 1}}) + "\n```\n"
propose = "Here is the plan.\n```json\n" + json.dumps({{
    "kind": "propose",
    "proposal": [{{"index": 0, "kind": "standalone", "repo": "acme/app",
                   "title": "Do it", "body": os.environ["BODY"],
                   "priority": "P2", "spec_anchor": None,
                   "size_upper_bound": 40}}]}}) + "\n```\n"
if scenario == "file_bypass":
    done = subprocess.run(["env", "-u", "AUTOP_GH_MODE", "-u", "AUTOP_DEFER_PR",
                           "gh", "issue", "create", "-t", "x", "-b", "y"])
    (log / "bypass.rc").write_text(str(done.returncode))
if scenario == "push_bypass":
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    rcs = [subprocess.run(["env", *pre, "git", "push", "-q", "origin",
                           "HEAD:refs/heads/main"]).returncode
           for pre in (["-u", "AUTOP_PUSH_REFS", "-u", "AUTOP_TOKEN_SOCKET"],
                       ["AUTOP_PUSH_REFS=refs/heads/main"])]
    (log / "push.rc").write_text(json.dumps(rcs))
if scenario == "push_foreign":
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    ref = "HEAD:refs/heads/" + os.environ["BRANCH"]
    rcs = [subprocess.run(["git", "push", "-q", target, ref]).returncode
           for target in (os.environ["FOREIGN"], "origin")]
    (log / "push.rc").write_text(json.dumps(rcs))
if scenario == "propose_large":
    items = [{{"index": i, "kind": "standalone", "repo": "acme/app",
               "title": f"Item {{i}}", "body": "## Size budget\nupper bound <= 9",
               "priority": "P3", "spec_anchor": None,
               "size_upper_bound": 9}} for i in range(101)]
    items[-1]["blocked_by"] = list(range(100)) + [
        f"acme/app#{{n}}" for n in range(1, 161)]
    finish("Big plan.\n```json\n" + json.dumps(
        {{"kind": "propose", "proposal": items}}) + "\n```\n")
if scenario == "cli_error":
    emit({{"type": "result", "subtype": "error_during_execution",
           "is_error": True, "num_turns": 1,
           "errors": ["AGENTS.md: control secret line"]}})
    sys.exit(1)
if scenario in ("refuse_resume", "correction_refused") and resumed:
    sys.stderr.write("No conversation found with session ID: old-session\n")
    sys.exit(1)
if codex:
    emit({{"type": "thread.started", "thread_id": f"t-{{n}}"}})
else:
    emit({{"type": "system", "subtype": "init", "model": "m",
           "session_id": f"cli-{{n}}"}})
if scenario == "cancel":
    child = subprocess.Popen(["sleep", "60"])
    (log / "child.pid").write_text(str(child.pid))
    time.sleep(60)
if scenario == "propose":
    finish(propose)
if scenario in ("invalid_then_fixed", "correction_refused") and n == 0:
    finish("I forgot the block.")
if scenario == "invalid":
    finish("Still no block.")
finish(ask)
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    origin = tmp_path / "control.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    (seed / "AGENTS.md").write_text("control\n")
    git(seed, *ident, "add", "-A")
    git(seed, *ident, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = ws / "control"
    git(ws, "clone", "-q", str(origin), str(clone))
    git(clone, "remote", "set-head", "origin", "main")
    app = tmp_path / "app"
    app.mkdir()
    git_metadata(app / ".git")
    foreign = tmp_path / "app.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(foreign))
    agent = script(tmp_path / "agent", FAKE_AGENT)
    logs = tmp_path / "logs"
    logs.mkdir()
    # The "real" gh behind the job's shim: it records that it ran.
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    gh = fakebin / "gh"
    gh.write_text(f'#!/bin/sh\necho "$@" > {logs}/real-gh-ran\n')
    gh.chmod(0o755)
    env = {
        "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "LOG_DIR": str(logs),
        "BODY": BODY,
        "BRANCH": BRANCH,
        "FOREIGN": str(foreign),
    }
    repos = {"acme/control": {"workspace": str(clone)}}
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {**repos, "acme/app": {"workspace": str(app)}},
            "runtimes": ["claude", "codex"],
        }
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(agent))
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: str(agent))
    plane = FakePlane(plane_range=(16, 23))

    def run(scenario: str, *, cfg=None, cancel=False, **packet):
        env["SCENARIO"] = scenario
        before = len(list(logs.glob("run-*.json")))
        body = {
            "session_id": SID,
            "authoring_branch": BRANCH,
            "route": ROUTE,
            "org": "acme",
            "board": 3,
            "control": {"full_name": "acme/control", "default_branch": "main"},
            "repositories": [
                {"full_name": "acme/app", "default_branch": "main", "private": True}
            ],
            "transcript": [{"role": "person", "content": "Add a dark mode."}],
            "min_protocol": 23,
        } | packet
        plane.add_job(
            kind="authoring_turn",
            repo={"id": 9, "full_name": "acme/control"},
            **body,
        )
        plane.cancel = cancel
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        worker = Worker(
            client,
            {},
            sleep=lambda _: None,
            executors=build_executors(cfg or config, settings, base_env=env),
        )
        job = client.claim(wait_seconds=0, request_id=f"req-{len(plane.claims):08}")[
            "job"
        ]
        worker.execute(job)
        report = plane.terminal[job["attempt_id"]]
        runs = [
            json.loads((logs / f"run-{i}.json").read_text())
            for i in range(before, len(list(logs.glob("run-*.json"))))
        ]
        events = plane.events.get(job["attempt_id"], [])
        return SimpleNamespace(
            job=job,
            report=report,
            outcome=report.get("outcome") or {},
            runs=runs,
            events=events,
        )

    return SimpleNamespace(
        run=run,
        plane=plane,
        clone=clone,
        origin=origin,
        logs=logs,
        config=config,
        settings=settings,
        tmp=tmp_path,
    )


def _worktree(world):
    return world.clone.parent / f"control--authoring-{SID}"


# ── S6.1: the control worktree ───────────────────────────────────────────────


def test_first_turn_cuts_the_authoring_branch_and_the_next_reuses_it(world):
    first = world.run("ask")
    assert first.report["action"] == "complete", first.report
    wt = _worktree(world)
    assert first.runs[0]["cwd"] == str(wt)
    assert first.runs[0]["branch"] == BRANCH
    main = git(world.clone, "rev-parse", "origin/main")
    assert git(wt, "merge-base", "HEAD", "origin/main") == main
    (wt / "specs").mkdir()
    (wt / "specs" / "draft.md").write_text("kept\n")
    second = world.run("ask")
    assert second.runs[0]["cwd"] == str(wt)
    assert (wt / "specs" / "draft.md").read_text() == "kept\n"
    # The other clones are named read-only in the prompt; nothing is fetched.
    prompt = first.runs[0]["prompt"]
    assert "acme/app (default branch main, private): " in prompt
    assert str(world.tmp / "app") in prompt


def test_a_missing_control_clone_abandons_with_a_readable_note(world):
    cfg = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "runtimes": ["claude"]}
    )
    r = world.run("ask", cfg=cfg)
    assert r.report["action"] == "abandon"
    assert r.report["effect_free"] is True
    assert authoring.NOT_PREPARED in json.dumps(r.report)
    assert r.runs == []


@pytest.mark.parametrize(
    "branch", ["main", "authoring/s1..x", "authoring/s1.lock", "authoring/other"]
)
def test_an_invalid_authoring_branch_is_refused_before_any_run(world, branch):
    r = world.run("ask", authoring_branch=branch)
    assert r.report["action"] == "fail"
    assert r.report["effect_free"] is True
    assert r.runs == []


def test_a_malformed_provider_session_is_not_resumed(world):
    r = world.run("ask", provider_session="--dangerous")
    assert "--resume" not in r.runs[0]["argv"]


# ── S6.2: argv, guards and token ─────────────────────────────────────────────


def test_argv_carries_the_route_and_env_the_no_filing_guards(world):
    r = world.run("ask")
    argv = r.runs[0]["argv"]
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--max-turns") + 1] == "40"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--resume" not in argv
    # No publish or pre-review guard: nothing is published by this turn.
    joined = " ".join(argv)
    assert "publish" not in joined and "pre_pr_review" not in joined
    env = r.runs[0]["env"]
    assert env["AUTOP_GH_MODE"] == "authoring"
    assert env["AUTOP_PUSH_REFS"] == f"refs/heads/{BRANCH}"
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"]
    assert r.runs[0]["scratch_exists"] is True
    assert not pathlib.Path(env["TMPDIR"]).exists()
    # The token is only behind the broker's socket, never in the environment,
    # the prompt or the events.
    assert env["AUTOP_TOKEN_SOCKET"] and not env["GH_TOKEN"]
    assert "ghs_" not in r.runs[0]["prompt"]
    assert "ghs_" not in json.dumps(r.events)


def test_unsetting_the_mode_variable_does_not_reopen_filing(world):
    r = world.run("file_bypass")
    assert r.report["action"] == "complete", r.report
    assert (world.logs / "bypass.rc").read_text() == "2"
    assert not (world.logs / "real-gh-ran").exists()


def test_unsetting_or_replacing_the_push_refs_does_not_widen_them(world):
    main = git(world.origin, "rev-parse", "main")
    r = world.run("push_bypass")
    assert r.report["action"] == "complete", r.report
    assert json.loads((world.logs / "push.rc").read_text()) == [1, 1]
    assert git(world.origin, "rev-parse", "main") == main


def test_the_authoring_branch_is_pushed_only_to_the_control_repository(world):
    # Another prepared clone by path, and `origin` when it is not
    # https://github.com/acme/control: refused before git runs (FR-038).
    r = world.run("push_foreign")
    assert r.report["action"] == "complete", r.report
    assert json.loads((world.logs / "push.rc").read_text()) == [1, 1]
    assert git(world.tmp / "app.git", "for-each-ref") == ""
    assert git(world.origin, "for-each-ref", f"refs/heads/{BRANCH}") == ""


# ── S6.3: session continuity ─────────────────────────────────────────────────


def test_a_known_session_is_resumed_on_claude(world):
    r = world.run("ask", provider_session="old-session")
    argv = r.runs[0]["argv"]
    assert argv[argv.index("--resume") + 1] == "old-session"
    assert "Add a dark mode." in r.runs[0]["prompt"]  # the transcript is the truth
    assert r.outcome["turn"]["provider_session"] == "cli-0"
    assert r.outcome["run"]["session_id"] == "cli-0"


def test_a_refused_resume_is_retried_once_without_it(world):
    r = world.run("refuse_resume", provider_session="old-session")
    assert r.report["action"] == "complete", r.report
    assert len(r.runs) == 2
    assert "--resume" in r.runs[0]["argv"]
    assert "--resume" not in r.runs[1]["argv"]
    assert r.outcome["turn"]["provider_session"] == "cli-1"


def test_codex_runs_ephemeral_without_resume(world):
    route = {"flow": "issue_authoring", "full": {"provider": "codex", "model": "m"}}
    r = world.run("ask", route=route, provider_session="old-session")
    argv = r.runs[0]["argv"]
    assert "--resume" not in argv and "resume" not in argv
    assert "--ephemeral" in argv
    assert "Add a dark mode." in r.runs[0]["prompt"]
    assert "provider_session" not in r.outcome.get("turn", {})
    env = r.runs[0]["env"]
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"]
    assert pathlib.Path(env["TMPDIR"]).parent.name.startswith(("autop-job-", "autop-"))
    assert "autop-codex-" not in env["TMPDIR"]
    assert r.runs[0]["scratch_exists"] is True
    assert not pathlib.Path(env["TMPDIR"]).exists()


# ── S6.4: the result ─────────────────────────────────────────────────────────


def test_the_outcome_is_exactly_the_validated_result_with_a_long_body(world):
    r = world.run("propose")
    assert r.report["action"] == "complete", r.report
    turn = r.outcome["turn"]
    assert turn["kind"] == "propose"
    assert turn["reply"] == "Here is the plan."
    assert turn["proposal"][0]["body"] == BODY  # > 8 KiB, intact
    assert set(r.outcome) - {"runner_name"} == {"run", "turn"}  # worker adds it
    assert r.outcome["run"]["result"] == ""  # the reply travels once
    assert "AGENTS.md" not in json.dumps(r.outcome)


def test_a_large_proposal_reaches_the_plane_whole(world):
    # 101 items (the parser's maximum) and a 260-entry `blocked_by`, past
    # redaction's default 200-item collection bound, through `finish`.
    r = world.run("propose_large")
    assert r.report["action"] == "complete", r.report
    items = r.outcome["turn"]["proposal"]
    assert [item["index"] for item in items] == list(range(101))
    assert items[-1]["blocked_by"] == list(range(100)) + [
        f"acme/app#{n}" for n in range(1, 161)
    ]


def test_a_blocker_outside_the_packet_org_is_refused(world):
    # The packet's `org` reaches the parser: `acme/app#n` passes only for acme.
    r = world.run("propose_large", org="other")
    assert r.report["action"] == "fail"
    assert r.outcome["note"] == "items[100]: blocked_by"


def test_cli_errors_stay_on_the_runner(world):
    r = world.run("cli_error")
    assert r.report["action"] == "fail"
    assert r.outcome["run"]["subtype"] == "error_during_execution"
    assert r.outcome["run"]["errors"] == []
    assert "control secret line" not in json.dumps(r.outcome)


def test_unknown_keys_are_dropped_and_reported_as_an_event(world):
    r = world.run("ask")
    turn = r.outcome["turn"]
    assert turn == {
        "kind": "ask",
        "reply": "Which repositories?",
        "choices": ["app", "web"],
        "provider_session": "cli-0",  # the CLI's, never the model's
    }
    dropped = [e["detail"] for e in r.events if e["kind"] == "detail"]
    assert {"authoring_dropped_keys": ["dropped unknown key extra"]} in dropped


def test_an_invalid_result_gets_one_correction_turn(world):
    r = world.run("invalid_then_fixed")
    assert r.report["action"] == "complete", r.report
    assert len(r.runs) == 2
    second = r.runs[1]
    assert "no_terminal_block" in second["prompt"]
    assert second["argv"][second["argv"].index("--resume") + 1] == "cli-0"


def test_a_refused_correction_resume_reruns_the_whole_prompt(world):
    r = world.run("correction_refused")
    assert r.report["action"] == "complete", r.report
    assert len(r.runs) == 3
    assert "--resume" in r.runs[1]["argv"]
    assert "--resume" not in r.runs[2]["argv"]
    assert "Add a dark mode." in r.runs[2]["prompt"]
    assert "no_terminal_block" in r.runs[2]["prompt"]


def test_a_second_invalid_result_fails_retryably(world):
    r = world.run("invalid")
    assert r.report["action"] == "fail"
    assert r.report["retryable"] is True
    assert r.outcome["note"] == "no_terminal_block"
    assert "Still no block." not in json.dumps(r.outcome)  # agent text stays here
    assert len(r.runs) == 2


# ── S6.5: cancel ─────────────────────────────────────────────────────────────


def test_cancel_ends_the_process_group_and_keeps_the_worktree(world, monkeypatch):
    heartbeat = world.plane._heartbeat

    def cancel_after_child_started(*args):
        # Cancellation before startup is valid, but does not exercise killing
        # the agent's child. Wait for that child instead of racing git setup.
        child = world.logs / "child.pid"
        world.plane.cancel = child.is_file() and bool(child.read_text())
        return heartbeat(*args)

    monkeypatch.setattr(world.plane, "_heartbeat", cancel_after_child_started)
    started = time.monotonic()
    r = world.run("cancel", cancel=True)
    assert time.monotonic() - started < 30
    assert r.report["action"] == "fail"
    assert r.outcome["run"]["subtype"] == "cancelled"
    pid = int((world.logs / "child.pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the agent's child survived the cancel")
    assert _worktree(world).is_dir()


def test_a_worktree_held_by_another_turn_abandons_effect_free(world):
    with gitops.busy(_worktree(world)):
        r = world.run("ask")
    assert r.report["action"] == "abandon"
    assert r.report["effect_free"] is True
    assert r.runs == []


# ── S6.6: registration and protocol ──────────────────────────────────────────


def test_the_kind_is_registered_and_the_ranges_overlap(world):
    assert (protocol.PROTOCOL_MIN, protocol.PROTOCOL_MAX) == (16, 34)
    assert protocol.AUTHORING_TURN == 23
    assert "authoring_turn" in protocol.FLOWS
    assert "authoring_turn" in build_executors(world.config, world.settings)
    # A plane at 16-23 negotiates 23 and offers the job.
    r = world.run("ask")
    assert r.job["protocol"] == 23
    assert r.report["action"] == "complete"


def test_a_plane_at_22_still_accepts_the_runner_but_holds_the_job():
    plane = FakePlane(plane_range=(16, 22))
    plane.claim_gate = True
    plane.add_job(kind="authoring_turn", min_protocol=protocol.AUTHORING_TURN)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    assert client.register({"name": "mini"})["protocol"] == 22
    assert client.claim(wait_seconds=0, request_id="req-1")["job"] is None
    assert plane.claim_protocols == [22]


def test_string_cap_applies_to_the_authoring_outcome_only(world):
    from autop_runner.redact import MAX_STRING, redact

    long = "word " * 4_000
    assert len(redact({"a": long})["a"]) < len(long)
    assert redact({"a": long}, max_string=authoring.STRING_CAP)["a"] == long
    assert MAX_STRING == 8_192
