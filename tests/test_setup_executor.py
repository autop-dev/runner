"""``setup_turn`` on the runner, end to end (spec 044 US4, S4.1-S4.6)."""

from __future__ import annotations

import json
import os
import shlex
import threading
import time
from types import SimpleNamespace

import pytest

from autop_runner import protocol
from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.executor import gitops, runtime_prep, setup
from autop_runner.executor.registry import build_executors
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane
from tests.test_pr_flows import git, script

SID = "s1"
BRANCH = f"setup/{SID}"
ROUTE = {
    "flow": "issue_authoring",
    "full": {
        "provider": "claude",
        "model": "opus",
        "max_turns": 40,
        "effort": "high",
    },
}

FAKE_AGENT = r"""#!{python}
import json, os, pathlib, subprocess, sys, time
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("run-*.json")))
keys = [k for k in os.environ
        if k.startswith(("AUTOP_", "AUTOPILOT_", "GIT_CONFIG_"))
        or k in ("GH_TOKEN", "GITHUB_TOKEN", "AUTOP_TOKEN_SOCKET")]
worktrees = {{}}
for value in os.environ.get("EXPECT_WTS", "").split(os.pathsep):
    path = pathlib.Path(value)
    worktrees[value] = {{
        "exists": path.is_dir(),
        "branch": subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path,
            capture_output=True, text=True).stdout.strip() if path.is_dir() else "",
        "head": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path,
            capture_output=True, text=True).stdout.strip() if path.is_dir() else "",
    }}
(log / f"run-{{n}}.json").write_text(json.dumps({{
    "argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt,
    "env": {{k: os.environ.get(k) for k in keys}}, "worktrees": worktrees,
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
ask = "I need one detail.\n```json\n" + json.dumps({{
    "kind": "ask", "reply": "x", "choices": ["A", "B"], "extra": 1,
}}) + "\n```\n"
plan = "Draft ready.\n```json\n" + json.dumps({{
    "kind": "plan", "writes": [{{
        "index": 0, "kind": "file", "repo": "acme/app",
        "path": "AGENTS.md", "content": "# App\n", "replaces": False,
        "commands": [
            {{"name": "pass", "command": "test -f README.md && printf %s \"$COMMAND_OUTPUT\""}},
            {{"name": "fail", "command": "exit 7"}},
            {{"name": "slow", "command": "sleep 30"}},
        ],
        "pr": {{"title": "docs: add agent guide", "body": "Adds guidance."}},
    }}],
}}) + "\n```\n"
control_plan = "Control draft ready.\n```json\n" + json.dumps({{
    "kind": "plan", "writes": [{{
        "index": 0, "kind": "file", "repo": "acme/control",
        "path": "AGENTS.md", "content": "# Control\n", "replaces": False,
        "commands": [{{
            "name": "control-check",
            "command": (
                "test -f README.md && test "
                "\"$(git rev-parse --abbrev-ref HEAD)\" = setup/s1"
            ),
        }}],
        "pr": {{"title": "docs: add control guide", "body": "Adds guidance."}},
    }}],
}}) + "\n```\n"
if scenario == "refuse_resume" and resumed:
    sys.stderr.write("No conversation found with session ID: old-session\n")
    sys.exit(1)
if codex:
    emit({{"type": "thread.started", "thread_id": f"thread-{{n}}"}})
else:
    emit({{"type": "system", "subtype": "init", "model": "m",
           "session_id": f"cli-{{n}}"}})
if scenario == "cancel":
    child = subprocess.Popen(["sleep", "60"])
    (log / "child.pid").write_text(str(child.pid))
    time.sleep(60)
if scenario == "invalid_then_fixed" and n == 0:
    finish("I forgot the block.")
if scenario == "invalid":
    finish("Still no block.")
finish(control_plan if scenario == "control_plan" else
       plan if scenario in ("plan", "invalid_then_fixed") else ask)
"""


def _clone(tmp_path, name):
    origin = tmp_path / f"{name}.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / f"{name}-seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text(f"{name}\n")
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    git(seed, *ident, "add", "-A")
    git(seed, *ident, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "ws" / name
    git(clone.parent, "clone", "-q", str(origin), str(clone))
    git(clone, "remote", "set-head", "origin", "main")
    return origin, clone


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "ws").mkdir()
    control_origin, control = _clone(tmp_path, "control")
    app_origin, app = _clone(tmp_path, "app")
    lib_origin, lib = _clone(tmp_path, "lib")
    agent = script(tmp_path / "agent", FAKE_AGENT)
    logs = tmp_path / "logs"
    logs.mkdir()
    control_worktree = control.parent / f"{control.name}--setup-{SID}"
    worktree_paths = [
        app.parent / f"{app.name}--setup-{SID}",
        lib.parent / f"{lib.name}--setup-{SID}",
    ]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "LOG_DIR": str(logs),
        "EXPECT_WTS": os.pathsep.join(map(str, [control_worktree, *worktree_paths])),
        "COMMAND_OUTPUT": "VERIFICATION-RAW-OUTPUT",
        "AUTOP_RUNNER_TOKEN": "runner-secret",
        "AUTOP_TOKEN_SOCKET": "/tmp/should-not-survive",
        "AUTOP_EXTRA": "remove-me",
        "GH_TOKEN": "github-secret",
        "GITHUB_TOKEN": "github-secret-2",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "bad",
    }
    mappings = {
        "acme/control": {"workspace": str(control)},
        "acme/app": {"workspace": str(app)},
        "acme/lib": {"workspace": str(lib)},
    }

    def config_for(*names):
        return RunnerConfig.from_dict(
            {
                "schema_version": 1,
                "name": "mini",
                "repos": {name: mappings[name] for name in names},
                "runtimes": ["claude", "codex"],
            }
        )

    config = config_for(*mappings)
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(agent))
    monkeypatch.setattr(runtime_prep, "resolve_agent_bin", lambda *a: str(agent))
    monkeypatch.setattr(setup, "COMMAND_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(setup, "VERIFY_BUDGET_SECONDS", 2.0)
    calls = []
    real_sh = gitops.sh

    def recorded_sh(argv, *args, **kwargs):
        calls.append(tuple(argv))
        return real_sh(argv, *args, **kwargs)

    monkeypatch.setattr(gitops, "sh", recorded_sh)
    plane = FakePlane(plane_range=(16, 25))

    def run(scenario="ask", *, cfg=None, cancel=False, **packet):
        env["SCENARIO"] = scenario
        before = len(list(logs.glob("run-*.json")))
        body = {
            "session_id": SID,
            "route": ROUTE,
            "org": "acme",
            "control": {"full_name": "acme/control", "default_branch": "main"},
            "repos": [
                {"full_name": "acme/app", "default_branch": "main"},
                {"full_name": "acme/lib", "default_branch": "main"},
            ],
            "facts": {
                "control_repo": {"files": {"AGENTS.md": False}},
                "repositories": [
                    {"full_name": "acme/app", "files": {"AGENTS.md": False}},
                    {"full_name": "acme/lib", "files": {"AGENTS.md": False}},
                ],
            },
            "transcript": [{"role": "person", "content": "SETUP-TRANSCRIPT-PRIVATE"}],
            "min_protocol": protocol.SETUP_TURN,
        }
        body.update(packet)
        plane.add_job(
            kind="setup_turn",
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
        return SimpleNamespace(
            job=job,
            report=report,
            outcome=report.get("outcome") or {},
            runs=runs,
            events=plane.events.get(job["attempt_id"], []),
        )

    return SimpleNamespace(
        run=run,
        plane=plane,
        config=config,
        config_for=config_for,
        settings=settings,
        env=env,
        logs=logs,
        calls=calls,
        control=control,
        app=app,
        lib=lib,
        origins=(control_origin, app_origin, lib_origin),
        control_worktree=control_worktree,
        worktrees=worktree_paths,
        tmp=tmp_path,
    )


def _verify_env(world):
    """The scrubbed environment a direct `_verify` call runs with."""
    return {"PATH": os.environ["PATH"], "HOME": str(world.tmp)}


# S4.1: prepared clones and disposable, local-only worktrees.


def test_product_worktrees_use_the_local_default_branch_and_are_removed(world):
    result = world.run()
    assert result.report["action"] == "complete", result.report
    seen = result.runs[0]["worktrees"]
    for clone, path in zip((world.app, world.lib), world.worktrees, strict=True):
        assert seen[str(path)] == {
            "exists": True,
            "branch": BRANCH,
            "head": git(clone, "rev-parse", "origin/main"),
        }
    assert all(not path.exists() for path in world.worktrees)
    assert all(
        git(clone, "branch", "--list", BRANCH) == "" for clone in (world.app, world.lib)
    )


def test_missing_control_clone_abandons_effect_free(world):
    result = world.run(cfg=world.config_for("acme/app", "acme/lib"))
    assert result.report["action"] == "abandon"
    assert result.report["effect_free"] is True
    assert setup.NOT_PREPARED in json.dumps(result.report)
    assert result.runs == []


def test_busy_product_worktree_abandons_and_removes_any_prior_tree(world):
    with gitops.busy(world.worktrees[1]):
        result = world.run()
    assert result.report["action"] == "abandon"
    assert result.report["effect_free"] is True
    assert result.runs == []
    assert all(not path.exists() for path in world.worktrees)
    assert not world.control_worktree.exists()


def test_partial_worktree_add_failure_removes_tree_and_branch(world, monkeypatch):
    real_sh = gitops.sh
    partial = []

    def fail_after_add(argv, *args, **kwargs):
        result = real_sh(argv, *args, **kwargs)
        if argv[:3] == ["git", "worktree", "add"] and kwargs.get("cwd") == str(
            world.app
        ):
            # A process failure after Git registered the tree and branch,
            # without configuring an executable hook that hygiene must refuse.
            assert result.returncode == 0 and world.worktrees[0].exists()
            partial.append(world.worktrees[0])
            result.returncode = 1
            result.stderr = "simulated failure after worktree registration"
        return result

    monkeypatch.setattr(gitops, "sh", fail_after_add)

    result = world.run()

    assert result.report["action"] == "fail"
    assert result.report["retryable"] is True
    assert partial == [world.worktrees[0]]
    assert result.runs == []
    assert not world.worktrees[0].exists()
    assert git(world.app, "branch", "--list", BRANCH) == ""
    assert not world.control_worktree.exists()
    assert git(world.control, "branch", "--list", BRANCH) == ""


def test_missing_product_and_missing_origin_ref_are_not_prepared(world):
    git(world.lib, "update-ref", "-d", "refs/remotes/origin/main")
    result = world.run(
        repos=[
            {"full_name": "acme/app", "default_branch": "main"},
            {"full_name": "acme/lib", "default_branch": "main"},
            {"full_name": "acme/missing", "default_branch": "main"},
        ]
    )
    prompt = result.runs[0]["prompt"]
    assert f"- acme/app: {world.worktrees[0]}" in prompt
    assert "- acme/lib: not prepared" in prompt
    assert "- acme/missing: not prepared" in prompt
    assert not world.worktrees[1].exists()


def test_setup_never_fetches_commits_or_pushes_and_leaves_clean_clones(world):
    clones = (world.control, world.app, world.lib)
    before = [
        (git(repo, "log", "--format=%H"), git(repo, "for-each-ref")) for repo in clones
    ]
    origin_refs = [git(origin, "for-each-ref") for origin in world.origins]
    result = world.run()
    assert result.report["action"] == "complete"
    after = [
        (git(repo, "log", "--format=%H"), git(repo, "for-each-ref")) for repo in clones
    ]
    assert after == before
    assert [git(origin, "for-each-ref") for origin in world.origins] == origin_refs
    assert all(gitops.wt_status_entries(str(repo)) == [] for repo in clones)
    assert not any(
        call[:2] in {("git", "fetch"), ("git", "commit"), ("git", "push")}
        for call in world.calls
    )


def test_remove_worktree_logs_failures_and_never_raises(world, monkeypatch, caplog):
    calls = []

    def fail_then_refuse(argv, **_kwargs):
        calls.append(argv)
        if argv[1:3] == ["worktree", "remove"]:
            raise OSError("git unavailable")
        return SimpleNamespace(returncode=1, stderr="still checked out")

    monkeypatch.setattr(gitops, "sh", fail_then_refuse)
    gitops.remove_worktree(world.app, world.worktrees[0], BRANCH, {})
    assert [call[1] for call in calls] == ["worktree", "branch"]
    assert "git unavailable" in caplog.text
    assert "still checked out" in caplog.text


# S4.2: route argv and credential-free environment.


def test_route_argv_has_stream_json_and_no_publish_guards_or_credentials(
    world, monkeypatch
):
    monkeypatch.setattr(
        TokenBroker,
        "__enter__",
        lambda self: pytest.fail("setup started a token broker"),
    )
    result = world.run()
    argv = result.runs[0]["argv"]
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--max-turns") + 1] == "40"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--resume" not in argv
    assert "publish" not in " ".join(argv)
    assert "pre_pr_review" not in " ".join(argv)
    assert result.runs[0]["env"] == {}
    assert world.plane.tokens == []


# S4.3: session continuity.


def test_claude_resumes_a_known_session_and_keeps_the_transcript(world):
    result = world.run(provider_session="old-session")
    argv = result.runs[0]["argv"]
    assert argv[argv.index("--resume") + 1] == "old-session"
    assert "SETUP-TRANSCRIPT-PRIVATE" in result.runs[0]["prompt"]
    assert result.outcome["turn"]["provider_session"] == "cli-0"


def test_refused_resume_retries_once_without_it(world):
    result = world.run("refuse_resume", provider_session="old-session")
    assert result.report["action"] == "complete", result.report
    assert len(result.runs) == 2
    assert "--resume" in result.runs[0]["argv"]
    assert "--resume" not in result.runs[1]["argv"]


def test_codex_is_ephemeral_and_never_resumes(world):
    route = {"flow": "issue_authoring", "full": {"provider": "codex", "model": "m"}}
    result = world.run(route=route, provider_session="old-session")
    argv = result.runs[0]["argv"]
    assert "--resume" not in argv and "resume" not in argv
    assert "--ephemeral" in argv
    assert result.runs[0]["env"] == {}
    assert "provider_session" not in result.outcome["turn"]


# S4.4: parse, correction and receiver-owned verification.


def test_plan_commands_record_pass_fail_and_timeout_without_output(world, monkeypatch):
    # Allow fast subprocesses to start on a busy test host while still timing
    # out the scripted command that sleeps for 30 seconds.
    monkeypatch.setattr(setup, "COMMAND_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr(setup, "VERIFY_BUDGET_SECONDS", 10.0)
    result = world.run("plan")
    assert result.report["action"] == "complete", result.report
    turn = result.outcome["turn"]
    checks = turn["writes"][0]["verification"]
    assert [(item["name"], item["exit_status"], item["note"]) for item in checks] == [
        ("pass", 0, ""),
        ("fail", 7, ""),
        ("slow", None, "timeout"),
    ]
    assert checks[2]["seconds"] >= 0
    wire = json.dumps(result.outcome)
    assert "SETUP-TRANSCRIPT-PRIVATE" not in wire
    assert str(world.tmp) not in wire
    details = [event["detail"] for event in result.events if event["kind"] == "detail"]
    verified = [detail for detail in details if "setup_verification" in detail]
    assert len(verified) == 3
    assert "VERIFICATION-RAW-OUTPUT" not in json.dumps(result.events)
    assert "VERIFICATION-RAW-OUTPUT" not in wire


def test_control_repository_commands_use_a_disposable_worktree(world):
    before = (git(world.control, "rev-parse", "HEAD"), git(world.control, "status"))

    result = world.run("control_plan")

    assert result.report["action"] == "complete", result.report
    check = result.outcome["turn"]["writes"][0]["verification"][0]
    assert (check["exit_status"], check["note"]) == (0, "")
    assert result.runs[0]["worktrees"][str(world.control_worktree)]["exists"] is True
    assert not world.control_worktree.exists()
    assert git(world.control, "branch", "--list", BRANCH) == ""
    assert (
        git(world.control, "rev-parse", "HEAD"),
        git(world.control, "status"),
    ) == before


def test_missing_worktree_and_exhausted_budget_are_attached_as_notes(
    world, monkeypatch
):
    abort = threading.Event()
    plan = {
        "writes": [
            {
                "repo": "acme/missing",
                "commands": [{"name": "missing", "command": "echo no"}],
            },
            {
                "repo": "acme/app",
                "commands": [{"name": "late", "command": "echo no"}],
            },
        ]
    }
    monkeypatch.setattr(setup, "VERIFY_BUDGET_SECONDS", 0.0)
    setup._verify(plan, {"acme/app": world.app}, _verify_env(world), abort)
    assert plan["writes"][0]["verification"][0]["note"] == "not_prepared"
    assert plan["writes"][1]["verification"][0]["note"] == "budget"


def test_invalid_result_gets_one_correction_turn_and_second_failure_is_retryable(world):
    fixed = world.run("invalid_then_fixed")
    assert fixed.report["action"] == "complete", fixed.report
    assert len(fixed.runs) == 2
    assert "no_terminal_block" in fixed.runs[1]["prompt"]
    assert fixed.runs[1]["argv"][fixed.runs[1]["argv"].index("--resume") + 1] == "cli-0"

    failed = world.run("invalid")
    assert failed.report["action"] == "fail"
    assert failed.report["retryable"] is True
    assert failed.outcome["note"] == "no_terminal_block"
    assert "Still no block" not in json.dumps(failed.outcome)
    assert all(not path.exists() for path in world.worktrees)


@pytest.mark.parametrize("corrected", [False, True])
def test_verification_overflow_gets_one_correction_before_commands_run(
    world, monkeypatch, corrected
):
    prompts = []
    raw = {
        "kind": "plan",
        "reply": "Ready.",
        "writes": [
            {
                "index": 0,
                "kind": "file",
                "repo": "acme/app",
                "path": "AGENTS.md",
                "content": "# App\n",
                "replaces": False,
                "commands": [{"name": "x" * 60_000, "command": "true"}] * 5,
                "pr": {"title": "docs: guide", "body": "Guide"},
            }
        ],
    }

    def run_agent(_cwd, prompt, **_kwargs):
        prompts.append(prompt)
        value = (
            {"kind": "ask", "reply": "Which checks?"}
            if corrected and len(prompts) == 2
            else raw
        )
        return setup.RunOutcome(
            ok=True,
            result="```json\n" + json.dumps(value) + "\n```",
            subtype="success",
            session_id="cli-0",
        )

    monkeypatch.setattr(setup, "run_agent", run_agent)
    monkeypatch.setattr(
        setup, "_verify", lambda *args: pytest.fail("oversized plan verified")
    )
    result = world.run()
    assert len(prompts) == 2
    assert "total_too_large" in prompts[1]
    if corrected:
        assert result.report["action"] == "complete"
        assert result.outcome["turn"]["kind"] == "ask"
    else:
        assert result.report["action"] == "fail"
        assert result.report["retryable"] is True
        assert result.outcome["note"] == "total_too_large"
        assert "turn" not in result.outcome
    assert all(not path.exists() for path in world.worktrees)
    assert not world.control_worktree.exists()


@pytest.mark.parametrize("extra_bytes,accepted", [(0, True), (1, False)])
def test_final_verified_result_size_checked_after_provider_session(
    world, monkeypatch, extra_bytes, accepted
):
    def verify(plan, *_args):
        plan["writes"][0]["verification"] = [{"note": ""}]
        # cli-0 is attached only after verification; make the completed turn
        # exactly the limit or one byte beyond it.
        final = {**plan, "provider_session": "cli-0"}
        size = len(json.dumps(final, ensure_ascii=False).encode())
        plan["writes"][0]["verification"][0]["note"] = "x" * (
            setup.setup_turn.MAX_TOTAL_BYTES - size + extra_bytes
        )

    monkeypatch.setattr(setup, "_verify", verify)
    result = world.run("plan")
    if accepted:
        assert result.report["action"] == "complete"
    else:
        assert result.report["action"] == "fail"
        assert result.report["retryable"] is True
        assert result.outcome["note"] == "total_too_large"
        assert "turn" not in result.outcome
    assert all(not path.exists() for path in world.worktrees)
    assert not world.control_worktree.exists()


# S4.5: cancellation owns and removes every process/worktree.


def test_cancel_ends_agent_group_and_removes_worktrees(world, monkeypatch):
    heartbeat = world.plane._heartbeat

    def cancel_after_child_started(*args):
        child = world.logs / "child.pid"
        world.plane.cancel = child.is_file() and bool(child.read_text())
        return heartbeat(*args)

    monkeypatch.setattr(world.plane, "_heartbeat", cancel_after_child_started)
    started = time.monotonic()
    result = world.run("cancel", cancel=True)
    assert time.monotonic() - started < 30
    assert result.report["action"] == "fail"
    assert result.outcome["run"]["subtype"] == "cancelled"
    _assert_gone(int((world.logs / "child.pid").read_text()))
    assert all(not path.exists() for path in world.worktrees)
    assert not world.control_worktree.exists()


def test_completed_and_cancelled_verifications_leave_no_background_child(
    world, monkeypatch
):
    monkeypatch.setattr(setup, "COMMAND_TIMEOUT_SECONDS", 5.0)
    earlier_pid_file = world.logs / "earlier-verification-child.pid"
    active_pid_file = world.logs / "active-verification-child.pid"
    plan = {
        "writes": [
            {
                "repo": "acme/app",
                "commands": [
                    {
                        "name": "background",
                        "command": (
                            f"sleep 60 & echo $! > {shlex.quote(str(earlier_pid_file))}"
                        ),
                    },
                    {
                        "name": "slow",
                        "command": (
                            f"sleep 60 & echo $! > {shlex.quote(str(active_pid_file))}; "
                            "wait"
                        ),
                    },
                ],
            }
        ]
    }
    abort = threading.Event()
    thread = threading.Thread(
        target=setup._verify,
        args=(plan, {"acme/app": world.app}, _verify_env(world), abort),
    )
    thread.start()
    for _ in range(100):
        if active_pid_file.exists():
            break
        time.sleep(0.02)
    else:
        pytest.fail("verification command did not start")
    _assert_gone(int(earlier_pid_file.read_text()))
    abort.set()
    thread.join(5)
    assert not thread.is_alive()
    checks = plan["writes"][0]["verification"]
    assert [(item["exit_status"], item["note"]) for item in checks] == [
        (0, ""),
        (None, "cancelled"),
    ]
    _assert_gone(int(active_pid_file.read_text()))


def _assert_gone(pid):
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    pytest.fail(f"process {pid} survived cancellation")


# S4.6: registration and protocol range.


def test_setup_kind_is_registered_at_protocol_25(world):
    assert (protocol.PROTOCOL_MIN, protocol.PROTOCOL_MAX) == (16, 40)
    assert protocol.SETUP_TURN == 25
    assert "setup_turn" in protocol.FLOWS
    assert "setup_turn" in build_executors(world.config, world.settings)
    result = world.run()
    assert result.job["protocol"] == 25
    assert result.report["action"] == "complete"
