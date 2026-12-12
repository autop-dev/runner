"""The `implement` executor end to end on the runner.

Real pieces: git (a bare local origin and the customer's clone), the worktree
plumbing, the job environment with the `gh` shim and per-job token broker, the
publication verifier, preservation, and the worker's lease session. Faked: the
agent CLI (a script that behaves like `claude -p --output-format stream-json`
for one scenario), `gh` (a recorder behind the real shim), and the plane.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import gatedecl, publication
from autop_runner.executor.gatedecl import Declaration, Gate
from autop_runner.executor.implement import make_implement_executor
from autop_runner.executor.prompts import declared_gates_block
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import BOT_IDENTITY, CREDENTIAL, FakePlane

ROUTE = {
    "flow": "implement",
    "full": {"provider": "claude", "model": "opus", "max_turns": 40},
}

FAKE_CLAUDE = r"""#!{python}
import json, os, pathlib, subprocess, sys
prompt = sys.stdin.read()
scenario = os.environ["SCENARIO"]
log = pathlib.Path(os.environ["LOG_DIR"])
(log / "prompt.txt").write_text(prompt)
(log / "argv.json").write_text(json.dumps(sys.argv))
(log / "env.json").write_text(json.dumps({{k: v for k, v in os.environ.items()
    if k.startswith(("AUTOP_", "GH_", "GIT_CONFIG")) or k == "CI"}}))
def emit(evt): print(json.dumps(evt), flush=True)
emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "s-1"}})
if scenario == "login_refused":
    # How Claude Code reports a lapsed login: its own `is_error` result.
    emit({{"type": "result", "subtype": "success", "is_error": True,
           "result": "API Error: 400 status code (no body)", "num_turns": 1}})
    sys.exit(1)
def git(*a): subprocess.run(["git", *a], check=True, capture_output=True)
if scenario in ("pr", "push_only", "blocked_push", "blocked_pr", "blocked_native", "blocked_body"):
    pathlib.Path("feature.py").write_text("print('hi')\n")
    git("add", "-A"); git("commit", "-qm", "feat: the feature")
    git("push", "-q", "-u", "origin", "HEAD:refs/heads/feat/issue-7")
    emit({{"type": "system", "subtype": "vcs_state_changed", "kind": "push",
           "session_id": "s-1"}})
if scenario in ("author", "amend"):  # name someone else, then amend
    pathlib.Path("feature.py").write_text("print('hi')\n")
    git("add", "-A"); git("commit", "-q", "--author=Operator <op@home.example>",
                          "-m", "wip")
    if scenario == "amend":
        git("-c", "alias.ci=commit", "ci", "-q", "--amend", "-m", "feat: amended")
    git("push", "-q", "-u", "origin", "HEAD:refs/heads/feat/issue-7")
if scenario in ("pr", "blocked_pr", "author", "amend"):
    out = subprocess.run(["gh", "pr", "create", "--draft", "--label", "autop",
                          "--title", "t", "--body", "Closes #7"],
                         capture_output=True, text=True, check=True).stdout
    emit({{"type": "system", "subtype": "code_change_published",
           "identifier": out.rsplit("/", 1)[-1].strip()}})
if scenario == "uncommitted":
    pathlib.Path("wip.py").write_text("half\n")
if scenario == "commit_only":
    pathlib.Path("feature.py").write_text("print('hi')\n")
    git("add", "-A"); git("commit", "-qm", "feat: committed, never pushed")
if scenario == "noop_push_claim":
    emit({{"type": "system", "subtype": "vcs_state_changed", "kind": "push",
           "session_id": "s-1"}})
if scenario.startswith("blocked_"):
    state = pathlib.Path(os.environ["GH_STATE"])
    data = json.loads(state.read_text()) if state.exists() else {{}}
    if scenario == "blocked_native":
        data["dependencies"] = [[{{"state": "open", "number": 8, "labels": []}}]]
    elif scenario == "blocked_body":
        data["body"] = "Blocked-by: #8"
    else:
        data["labels"] = [{{"name": "needs-human"}}]
    state.write_text(json.dumps(data))
emit({{"type": "assistant", "message": {{"id": "m1", "usage": {{"input_tokens": 3}},
       "content": [{{"type": "text", "text": "working"}}]}}}})
emit({{"type": "result", "subtype": "success", "result": "done", "num_turns": 1}})
"""

FAKE_GH = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["GH_STATE"])
calls = json.loads(state.read_text()) if state.exists() else {{"calls": [], "prs": {{}}}}
calls.setdefault("calls", [])
calls.setdefault("prs", {{}})
calls["calls"].append({{"argv": sys.argv[1:], "token": os.environ.get("GH_TOKEN", "")}})
args = sys.argv[1:]
out = ""
if args[:2] == ["pr", "create"]:
    number = 40 + len(calls["prs"])
    head = args[args.index("--head") + 1] if "--head" in args else "feat/issue-7"
    calls["prs"][head] = number
    out = f"https://github.com/acme/app/pull/{{number}}\n"
elif args[:1] == ["api"] and args[1].endswith("/pulls"):
    head = [a for a in args if a.startswith("head=")][0].split(":", 1)[1]
    out = str(calls["prs"].get(head, "")) + "\n"
elif args[:2] == ["issue", "view"]:
    out = "Add the widget\n" if "title" in args else ""
elif args[:1] == ["api"] and "/comments" in args[1]:
    out = "[[]]"
elif args[:1] == ["api"] and "/dependencies/blocked_by" in args[1]:
    out = json.dumps(calls.get("dependencies", [[]]))
elif args[:1] == ["api"]:
    out = json.dumps({{"state": "open", "labels": calls.get("labels", []),
                      "body": calls.get("body", "")}})
state.write_text(json.dumps(calls))
sys.stdout.write(out)
"""


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def script(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def world(tmp_path, monkeypatch, fixture_file_transport):
    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("app\n")
    git(seed, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(seed, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = ws / "app"
    git(ws, "clone", "-q", str(origin), str(clone))
    git(clone, "remote", "set-head", "origin", "main")
    read_origin = tmp_path / "api.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(read_origin))
    git(seed, "remote", "add", "api", str(read_origin))
    git(seed, "push", "-q", "api", "main")
    read_clone = ws / "api"
    git(ws, "clone", "-q", str(read_origin), str(read_clone))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script(bin_dir / "gh", FAKE_GH)
    claude = script(tmp_path / "claude", FAKE_CLAUDE)
    logs = tmp_path / "logs"
    logs.mkdir()
    base_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(tmp_path / "gh.json"),
        "LOG_DIR": str(logs),
        "GIT_AUTHOR_NAME": "agent",
        "GIT_AUTHOR_EMAIL": "a@a",
        "GIT_COMMITTER_NAME": "agent",
        "GIT_COMMITTER_EMAIL": "a@a",
        "GH_TOKEN": "customer-token-must-not-reach-gh",
    }
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {
                "acme/app": {"workspace": str(clone)},
                "acme/api": {"workspace": str(read_clone)},
            },
            "runtimes": ["claude"],
        }
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(claude))
    plane = FakePlane()

    def run(scenario: str, **packet):
        base_env["SCENARIO"] = scenario
        packet = {
            "issue": {"number": 7, "body": "Do the thing"},
            "priority": "P1",
            "route": ROUTE,
            **packet,
        }
        plane.add_job(
            kind="implement", repo={"id": 1, "full_name": "acme/app"}, **packet
        )
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        worker = Worker(
            client,
            {},
            sleep=lambda _: None,
            executors={
                "implement": make_implement_executor(
                    config, settings, base_env=base_env
                )
            },
        )
        job = client.claim(wait_seconds=0, request_id=f"req-{scenario}-0001")["job"]
        worker.execute(job)
        report = plane.terminal[job["attempt_id"]]
        gh = (
            json.loads((tmp_path / "gh.json").read_text())
            if (tmp_path / "gh.json").exists()
            else {"calls": []}
        )
        return SimpleNamespace(
            report=report,
            gh=gh,
            job=job,
            events=plane.events.get(job["attempt_id"], []),
        )

    return SimpleNamespace(
        run=run,
        clone=clone,
        origin=origin,
        read_clone=read_clone,
        logs=logs,
        plane=plane,
        tmp=tmp_path,
    )


def test_agent_opens_its_pr_and_the_run_completes(world):
    r = world.run("pr")
    assert r.report["action"] == "complete", r.report
    outcome = r.report["outcome"]
    assert outcome["pr"] == 40 and outcome["branch"] == "feat/issue-7"
    assert outcome["run"]["subtype"] == "success"
    assert outcome["run"]["publication_verifier_attempted"] is True
    # The pushed commit is on origin: proof came from the remote ref.
    assert git(world.origin, "rev-parse", "feat/issue-7") == outcome["head_sha"]
    # gh ran as the job (per-job plane token), never with the customer's token.
    tokens = {c["token"] for c in r.gh["calls"]}
    assert tokens and all(t.startswith("ghs_jobtoken") for t in tokens)
    # Live telemetry reached the plane as events.
    kinds = {e["kind"] for e in r.events}
    assert {"detail", "log"} <= kinds


@pytest.mark.parametrize(
    ("scenario", "subject"),
    [("pr", "feat: the feature"), ("author", "wip"), ("amend", "feat: amended")],
)
def test_the_agent_commits_as_the_claimed_identity(world, scenario, subject):
    """Spec 027 US2 independent test (FR-008/FR-009): the fake CLI commits
    while the runner inherited `GIT_AUTHOR_*`, the machine's gitconfig names
    one person and the clone's another; every pushed commit names the claim
    reply's identity, also one made with `--author` and its amend through an
    alias."""
    (world.tmp / ".gitconfig").write_text(
        "[user]\n\tname = Machine Owner\n\temail = owner@home.example\n"
    )
    git(world.clone, "config", "user.name", "Someone Else")
    git(world.clone, "config", "user.email", "someone@else.example")
    r = world.run(scenario)
    assert r.report["action"] == "complete", r.report
    assert r.job["git_identity"] == BOT_IDENTITY
    head = r.report["outcome"]["head_sha"]
    assert git(world.origin, "rev-parse", "feat/issue-7") == head
    name, email = BOT_IDENTITY["name"], BOT_IDENTITY["email"]
    log = git(world.origin, "log", "--format=%an|%ae|%cn|%ce|%s", f"main..{head}")
    assert log == f"{name}|{email}|{name}|{email}|{subject}"


@pytest.mark.parametrize(
    ("packet", "full"),
    [
        ({}, True),  # an older plane, or a project without pre-review
        ({"pre_review_follows": True}, False),
        ({"pre_review_follows": "yes"}, True),  # malformed: keep the review
    ],
)
def test_the_coders_review_guard_follows_the_prompt(world, monkeypatch, packet, full):
    """Control C101: asking for no `/code-review` while the PreToolUse guard
    still demands one would burn the guard's denials on every draft."""
    from autop_runner.executor import implement

    real = implement.run_flow_agent
    seen = {}

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(implement, "run_flow_agent", spy)
    r = world.run("pr", **packet)
    assert r.report["action"] == "complete", r.report
    prompt = (world.logs / "prompt.txt").read_text()
    assert seen["pre_pr_review_guard"] is full
    assert seen["publish_guard"] is True
    assert ("use `/code-review high`" in prompt) is full
    assert ("do not run `/code-review`" in prompt) is not full


def test_the_prompt_is_the_core_contract_with_autop_conventions(world):
    world.run("pr")
    prompt = (world.logs / "prompt.txt").read_text()
    assert "Implement issue #7 in acme/app on `feat/issue-7`" in prompt
    assert "`gh pr create --draft --label autop …`" in prompt
    assert "<!-- autop-compliance -->" in prompt
    assert "# AUTOP TASK PACKET" in prompt
    assert "autopilot" not in prompt.lower()
    argv = json.loads((world.logs / "argv.json").read_text())
    assert "--dangerously-skip-permissions" in argv
    assert "Bash(gh project:*)" in argv[argv.index("--disallowedTools") + 1]
    env = json.loads((world.logs / "env.json").read_text())
    assert "AUTOP_TOKEN_SOCKET" in env and "GH_TOKEN" not in env
    assert env["AUTOP_PRE_PR_REVIEW_GUARD_SCOPE"] == "acme/app#feat/issue-7"
    assert "AUTOP_READ_REPOS" not in env
    assert "## Read-only repositories" not in prompt
    # Core a7a5bd3 (#502): non-interactive runs, and pnpm guidance to match.
    assert env["CI"] == "true"
    assert "--frozen-lockfile --reporter=append-only" in prompt
    assert "never start watch or dev mode" in prompt
    # Control C77 (mail-admin#94): no browser, no fake sign-in, no
    # foreground server; visual verification is pending human.
    assert "Visual verification: pending human" in prompt
    assert "No auth bypass, fake sign-in" in prompt
    assert "visual-verify" not in prompt
    assert "Do not create the draft PR until" in prompt
    assert "PR draft → PreReview and Fix → PR Ready for review" in prompt
    assert "AUTOP_DEFER_PR" not in env
    assert "Do not create a PR; the runner must complete" not in prompt


def test_read_repo_is_in_the_agent_env_and_prompt_then_removed(world):
    result = world.run("pr", read_repos=[{"repo": "acme/api", "id": 2, "ref": "main"}])

    assert result.report["action"] == "complete", result.report
    env = json.loads((world.logs / "env.json").read_text())
    entries = json.loads(env["AUTOP_READ_REPOS"])
    checkout = pathlib.Path(entries[0]["path"])
    assert entries[0]["repo"] == "acme/api"
    assert entries[0]["sha"] == git(world.read_clone, "rev-parse", "origin/main")
    assert env["AUTOP_READ_REPO_API"] == str(checkout)
    prompt = (world.logs / "prompt.txt").read_text()
    assert "## Read-only repositories" in prompt
    assert str(checkout) in prompt and entries[0]["sha"] in prompt
    assert "never modify, commit or push to them" in prompt
    assert not checkout.exists()


def test_missing_read_repo_clone_fails_before_agent(world):
    result = world.run(
        "pr", read_repos=[{"repo": "acme/missing", "id": 3, "ref": "main"}]
    )

    assert result.report["action"] == "fail"
    assert "acme/missing" in result.report["outcome"]["note"]
    assert result.report["outcome"]["setup"] == "read_repo_checkout"
    assert not (world.logs / "prompt.txt").exists()


def test_failed_agent_run_also_removes_read_checkout(world):
    result = world.run(
        "login_refused", read_repos=[{"repo": "acme/api", "id": 2, "ref": "main"}]
    )

    assert result.report["action"] == "fail"
    env = json.loads((world.logs / "env.json").read_text())
    assert not pathlib.Path(env["AUTOP_READ_REPO_API"]).exists()


def test_implement_prompt_uses_the_declared_gate_block(world, monkeypatch):
    declaration = Declaration(
        (
            Gate("lint", "ruff check .", "local", None, None),
            Gate("functions", "pytest fns", "ci", "Functions tests", None),
        )
    )
    monkeypatch.setattr(gatedecl, "load", lambda *args: (declaration, {}))

    world.run("login_refused")

    prompt = (world.logs / "prompt.txt").read_text()
    assert declared_gates_block(declaration, "main") in prompt
    assert "Run all repository gates." not in prompt
    assert "Then run all full gates once" not in prompt


def test_invalid_declaration_keeps_implement_prompt_legacy_and_reports_fact(
    world, monkeypatch
):
    fact = "invalid: gate[1].needs: unknown key"
    monkeypatch.setattr(
        gatedecl, "load", lambda *args: (None, {"gates_declaration": fact})
    )

    result = world.run("login_refused")

    prompt = (world.logs / "prompt.txt").read_text()
    assert "Run all repository gates." in prompt
    assert "Then run all full gates once" in prompt
    assert "These gates are declared in" not in prompt
    assert result.report["outcome"]["gates_declaration"] == fact


def test_pushed_work_without_a_pr_gets_a_labelled_recovery_draft(world):
    r = world.run("push_only")
    assert r.report["action"] == "complete", r.report
    assert r.report["outcome"]["pr"] == 40
    create = next(c["argv"] for c in r.gh["calls"] if c["argv"][:2] == ["pr", "create"])
    assert create[create.index("--label") + 1] == "autop"
    assert create[create.index("--title") + 1] == "Add the widget"
    note = next(c["argv"] for c in r.gh["calls"] if c["argv"][:2] == ["pr", "comment"])
    assert note[2] == "40" and "publication recovery" in note[note.index("--body") + 1]


@pytest.mark.parametrize(
    "scenario", ["blocked_push", "blocked_pr", "blocked_native", "blocked_body"]
)
def test_clean_blocked_exit_never_recovers_or_promotes_partial_work(world, scenario):
    r = world.run(scenario)
    assert r.report["action"] == "fail", r.report
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "implementation_blocked"
    assert outcome["run"]["ok"] is False
    assert any(
        word in outcome["run"]["result"] for word in ("needs-human", "dependency")
    )
    assert (world.clone.parent / "app--feat-issue-7").is_dir()
    assert git(world.origin, "rev-parse", "feat/issue-7")
    creates = [c for c in r.gh["calls"] if c["argv"][:2] == ["pr", "create"]]
    assert len(creates) == (1 if scenario == "blocked_pr" else 0)


def test_a_login_refusal_before_publication_is_an_unpublished_provider_auth_fault(
    world,
):
    # Spec 029 US3 scenario 5 (FR-012): the run is refused for want of a login
    # before anything is published; the report is an unpublished ending with
    # that subtype, and the worktree stays as unpublished endings leave it.
    r = world.run("login_refused")
    assert r.report["action"] == "fail", r.report
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "provider_auth_fault"
    assert outcome["run"]["provider"] == "claude"
    assert outcome["run"]["terminal_reason"] == "API Error: 400 status code (no body)"
    assert outcome["pr"] is None and outcome["preserved_branch"] is None
    assert outcome["resume_attempts_used"] == 0
    assert pathlib.Path(outcome["worktree_path"]).is_dir()
    assert not any(c["argv"][:2] == ["pr", "create"] for c in r.gh["calls"])
    assert git(world.origin, "branch", "--list", "feat/issue-7") == ""


def test_unpublished_work_is_preserved_and_the_run_fails(world):
    r = world.run("uncommitted")
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "publication_failed"
    assert outcome["preserved_branch"] == "feat/issue-7"
    message = git(world.origin, "log", "-1", "--format=%B", "feat/issue-7")
    assert message.startswith("chore(wip): preserve unpublished work for #7")
    # Control C77: the message names what it carries, so an invented file
    # (an auth stub rode along in mail-admin#94) is visible up front.
    assert "Files changed against" in message
    assert "A wip.py" in message


def test_clean_no_change_push_claim_never_pushes_a_preservation_branch(world):
    r = world.run("noop_push_claim")
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "publication_failed"
    assert outcome["preserved_branch"] is None
    assert "Unverified work was pushed" not in outcome["run"]["completion_detail"]
    assert git(world.origin, "branch", "--list", "feat/issue-7") == ""


def test_a_stalled_shell_phase_preserves_work_and_keeps_its_evidence(
    world, monkeypatch
):
    """Core a7a5bd3 (#502): `phase_stall` keeps its subtype (no publication
    failure rewrite) and the unfinished work is preserved like a timeout."""
    import dataclasses

    from autop_runner.executor import implement

    real = implement.run_flow_agent

    def stalled(*args, **kwargs):
        outcome = real(*args, **kwargs)  # leaves uncommitted work behind
        return dataclasses.replace(
            outcome,
            ok=False,
            result="shell phase stalled",
            subtype="phase_stall",
            phase_stall_seconds=300,
            phase_stall_command="pnpm test",
            phase_stall_output="still waiting",
        )

    monkeypatch.setattr(implement, "run_flow_agent", stalled)
    r = world.run("uncommitted")
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "phase_stall"
    assert outcome["run"]["phase_stall_command"] == "pnpm test"
    assert outcome["run"]["phase_stall_output"] == "still waiting"
    assert "stopped `pnpm test`" in outcome["run"]["headline"]
    assert outcome["preserved_branch"] == "feat/issue-7"
    assert not any(c["argv"][:2] == ["pr", "create"] for c in r.gh["calls"])


def test_the_runner_pushes_a_committed_run_itself_and_opens_the_draft(world):
    """Core b4c1b5d (#421): after the agent exits with a changed HEAD the
    runner pushes it (`--set-upstream`, never force), proves the exact remote
    ref, and the success path then recovers the missing draft PR."""
    r = world.run("commit_only")
    assert r.report["action"] == "complete", r.report
    outcome = r.report["outcome"]
    assert outcome["pr"] == 40
    run = outcome["run"]
    assert run["ok"] is True and run["pushed"] is True
    assert run["pushed_sha"] == outcome["head_sha"]
    assert run["publication_remote_branch_state"] == "present"
    assert git(world.origin, "rev-parse", "feat/issue-7") == outcome["head_sha"]
    wt = world.clone.parent / "app--feat-issue-7"
    assert outcome["worktree_path"] == str(wt)
    assert git(wt, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/feat/issue-7"
    create = next(c["argv"] for c in r.gh["calls"] if c["argv"][:2] == ["pr", "create"])
    assert create[create.index("--label") + 1] == "autop"


def test_a_job_aborted_as_the_agent_exits_is_never_published(world, monkeypatch):
    """A cancel or a lost lease owns the terminal decision: no push, no draft,
    no preservation (core `_job_was_cancelled` before receiver publication)."""
    from autop_runner.executor import implement

    real = implement.run_flow_agent

    def then_abort(*args, **kwargs):
        outcome = real(*args, **kwargs)
        kwargs["cancel"].set()  # the heartbeat learned of the cancel
        return outcome

    monkeypatch.setattr(implement, "run_flow_agent", then_abort)
    r = world.run("commit_only")
    assert r.report["action"] == "fail"
    assert r.report["outcome"]["run"]["subtype"] == "cancelled"
    heads = subprocess.run(
        ["git", "ls-remote", "--heads", str(world.origin), "feat/issue-7"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert heads == ""
    assert not any(c["argv"][:2] == ["pr", "create"] for c in r.gh["calls"])


def test_an_unchanged_ending_reports_its_local_fingerprint(world):
    """Core ca2c722 (#509): an `unchanged` publication failure carries the
    worktree evidence only the runner can read — local and remote branch
    SHAs and a digest of `git status` — in the free-form report, for the
    plane's suppression record. No git output crosses, only SHAs and a hash."""
    base = git(world.clone, "rev-parse", "HEAD")
    git(world.clone, "push", "-q", "origin", "HEAD:refs/heads/feat/issue-7")
    r = world.run("noop")
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["run"]["subtype"] == "publication_failed"
    assert outcome["run"]["result"].startswith("unchanged:")
    local = outcome["local_fingerprint"]
    assert local["branch"] == "feat/issue-7"
    assert local["branch_sha"] == base and local["remote_branch_sha"] == base
    assert local["worktree_status"] == ("clean:" + hashlib.sha256(b"").hexdigest())


def test_other_endings_read_no_fingerprint(world):
    r = world.run("uncommitted")
    assert "local_fingerprint" not in r.report["outcome"]
    r = world.run("pr")
    assert "local_fingerprint" not in r.report["outcome"]


def test_a_dirty_worktree_and_an_unreadable_remote_change_the_fingerprint(
    world, monkeypatch
):
    from autop_runner.executor import gitops

    base = git(world.clone, "rev-parse", "HEAD")
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "worktree", "add", "-q", "-b", "feat/issue-7", str(wt), base)
    (wt / "scratch.txt").write_text("x\n")
    local = gitops.local_fingerprint(world.clone, wt, "feat/issue-7")
    assert local["worktree_status"].startswith("dirty:")
    assert local["remote_branch_sha"] == ""  # absent on origin, proven
    # Not on the recorded branch: no evidence rather than a wrong one.
    assert gitops.local_fingerprint(world.clone, wt, "feat/issue-8") is None
    monkeypatch.setattr(gitops, "origin_branch_sha", lambda *a, **k: None)
    assert gitops.local_fingerprint(world.clone, wt, "feat/issue-7") is None


def test_pinned_spec_is_staged_read_only_and_out_of_the_diff(world):
    spec = {
        "ref_line": "Spec: acme/control@"
        + "a" * 40
        + ":specs/001/spec.md#user-story-2",
        "story": 2,
        "story_text": "### User Story 2 — Thing\n",
        "files": {
            "spec.md": "# spec",
            "tasks.md": "- [ ] T1 [US2] do it\n- [ ] T2 [US3]",
        },
    }
    world.run("pr", spec=spec)
    wt = world.clone.parent / "app--feat-issue-7"
    assert (wt / ".autop/spec/spec.md").read_text() == "# spec"
    assert (wt / ".autop/spec/constitution.md").read_text() == ""
    assert git(wt, "status", "--porcelain") == ""
    prompt = (world.logs / "prompt.txt").read_text()
    assert "T1 [US2] do it" in prompt and "T2 [US3]" not in prompt


def test_unreadable_issue_body_fails_closed_without_running_an_agent(world):
    r = world.run("pr", issue={"number": 7, "body": None})
    assert r.report["action"] == "fail"
    assert r.report["outcome"]["run"]["subtype"] == "spec_unresolvable"
    assert not (world.logs / "prompt.txt").exists()


def test_a_worktree_setup_failure_is_a_typed_refusal_not_a_crash(world, monkeypatch):
    """Core 26704e1 (#396): a non-busy setup failure reaches the plane as the
    `worktree_missing` refusal it counts, never as the worker's bare crash."""
    from autop_runner.executor import gitops

    def fail(*a, **k):
        raise RuntimeError("worktree for feat/issue-7 missing at /w: fatal: bad ref")

    monkeypatch.setattr(gitops, "prepare_worktree", fail)
    r = world.run("pr")
    assert r.report["action"] == "fail"
    outcome = r.report["outcome"]
    assert outcome["setup"] == "worktree_missing"
    assert outcome["branch"] == "feat/issue-7"
    assert "run" not in outcome and "error" not in outcome
    assert "RuntimeError: worktree for feat/issue-7 missing" in outcome["note"]
    assert r.report["effect_free"] is True and r.report["retryable"] is False
    assert not (world.logs / "prompt.txt").exists()


def test_a_repo_this_runner_does_not_hold_is_handed_back(world):
    world.plane.add_job(
        kind="implement",
        repo={"id": 9, "full_name": "acme/other"},
        issue={"number": 1, "body": "x"},
        route=ROUTE,
    )
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=world.plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-other-000001")["job"]
    config = RunnerConfig.from_dict({"schema_version": 1, "name": "mini", "repos": {}})
    Worker(
        client,
        {},
        executors={
            "implement": make_implement_executor(
                config, RuntimeSettings(state_dir=world.tmp / "s")
            )
        },
    ).execute(job)
    report = world.plane.terminal[job["attempt_id"]]
    assert report["action"] == "abandon" and report["effect_free"] is True


def test_a_refused_credential_stops_the_job_before_the_worktree_and_agent(world):
    """Core 0471f06 (#432) / f597b8d (#469): the read-only preflight runs
    before any agent; a refused job credential ends the job uncharged and
    effect-free, naming the plane's reason (never a token)."""
    world.plane.refuse_tokens = "the project is paused; no publishing tokens"
    r = world.run("pr")
    assert r.report["action"] == "fail"
    assert r.report["effect_free"] is True and r.report["retryable"] is False
    outcome = r.report["outcome"]
    assert outcome["credential"]["state"] == "credential_invalid"
    assert "the project is paused" in outcome["credential"]["detail"]
    assert "run" not in outcome
    assert not (world.logs / "prompt.txt").exists()
    assert not (world.clone.parent / "app--feat-issue-7").exists()
    assert "ghs_" not in json.dumps(r.report)


def test_declared_inputs_reach_the_agent_without_control_access(world):
    from tests.test_spec_inputs import packet

    files = packet()
    result = world.run("pr", spec={"story": 4, "files": files}, min_protocol=12)
    assert result.report["action"] == "complete", result.report
    wt = world.clone.parent / "app--feat-issue-7"
    for path, text in files.items():
        assert (wt / ".autop/spec" / path).read_bytes() == text.encode()
    assert git(wt, "status", "--porcelain") == ""
    committed = git(wt, "ls-tree", "-r", "--name-only", "HEAD")
    assert ".autop" not in committed
    prompt = (world.logs / "prompt.txt").read_text()
    assert "Declared inputs and `inputs.json` are staged" in prompt
    assert "without fetching the control repository" in prompt
    assert all("control" not in " ".join(c["argv"]) for c in result.gh["calls"])


@pytest.mark.parametrize(
    "case", ["hash", "missing", "extra", "invalid-text", "symlink", "install-error"]
)
def test_invalid_declared_inputs_stop_before_the_agent(world, monkeypatch, case):
    from autop_runner.executor import gitops, spec_staging
    from tests.test_spec_inputs import packet

    files = packet()
    if case == "hash":
        files["inputs/tower.svg"] = "private wrong bytes"
    elif case == "missing":
        files.pop("inputs/tower.svg")
    elif case == "extra":
        files["../outside"] = "x"
    elif case == "invalid-text":
        files["inputs/tower.svg"] = "private\x00"
    elif case == "install-error":
        monkeypatch.setattr(
            spec_staging,
            "install",
            lambda *a: (_ for _ in ()).throw(OSError("private exception details")),
        )
    else:
        prepare = gitops.prepare_worktree

        def symlink(*a, **kw):
            wt = prepare(*a, **kw)
            outside = world.tmp / "outside"
            outside.mkdir()
            (outside / "sentinel").write_text("keep")
            (wt / ".autop").symlink_to(outside, target_is_directory=True)
            return wt

        monkeypatch.setattr(gitops, "prepare_worktree", symlink)
    result = world.run("pr", spec={"story": 4, "files": files}, min_protocol=12)
    assert result.report["action"] == "fail", result.report
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "spec_unresolvable" and "private" not in run["result"]
    assert not (world.logs / "prompt.txt").exists()
    assert not git(world.origin, "for-each-ref", "refs/heads/feat/issue-7")
    assert not any(c["argv"][:2] == ["pr", "create"] for c in result.gh["calls"])
    if case == "symlink":
        assert (world.tmp / "outside/sentinel").read_text() == "keep"
        assert list((world.tmp / "outside").iterdir()) == [
            world.tmp / "outside/sentinel"
        ]
