"""The D33-deferred implement pieces (D39), end to end over real git.

* session resume after a turn cap, and after a clean exit that left local
  unpublished work (budget from the plane);
* wall-clock timeout publication (push existing commits, one draft, the
  hand-off text for the plane) and pytest-gate recovery (WIP draft);
* inherited branches: an open PR short-circuits, foreign residue refuses, a
  runner-owned orphan continues, an empty branch resets, and a stale attempt is
  preserved but its remote branch is never deleted.

Faked: the agent CLI (a scripted `stream-json` speaker), `gh` (a recorder
driven by a small JSON state file), and the plane.
"""

from __future__ import annotations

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
from autop_runner.executor import implement_recovery as recovery
from autop_runner.executor import implement_reuse as reuse
from autop_runner.executor import publication
from autop_runner.executor.implement import make_implement_executor
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

BRANCH = "feat/issue-7"

FAKE_AGENT = r"""#!{python}
import json, os, pathlib, subprocess, sys, time
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("prompt-*.txt")))
(log / f"prompt-{{n}}.txt").write_text(prompt)
(log / f"argv-{{n}}.json").write_text(json.dumps(sys.argv))
steps = os.environ["STEPS"].split(",")
step = steps[min(n, len(steps) - 1)]
def emit(evt): print(json.dumps(evt), flush=True)
def git(*a): subprocess.run(["git", *a], check=True, capture_output=True)
emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "sess-1"}})
if step in ("dirty_cap", "dirty_ok"):
    pathlib.Path("half.py").write_text("half\n")
if step in ("commit_sleep", "publish", "commit"):
    pathlib.Path(f"work{{n}}.py").write_text("done\n")
    git("add", "-A"); git("commit", "-qm", "feat: work")
if step == "commit_sleep":
    time.sleep(30)
if step == "publish":
    git("push", "-q", "-u", "origin", "HEAD:refs/heads/feat/issue-7")
    emit({{"type": "system", "subtype": "vcs_state_changed", "kind": "push"}})
    out = subprocess.run(["gh", "pr", "create", "--draft", "--label", "autop",
                          "--title", "t", "--body", "Closes #7"],
                         capture_output=True, text=True, check=True).stdout
    emit({{"type": "system", "subtype": "code_change_published",
           "identifier": out.rsplit("/", 1)[-1].strip()}})
emit({{"type": "assistant", "message": {{"id": f"m{{n}}", "usage": {{"input_tokens": 1}},
       "content": [{{"type": "text", "text": "working"}}]}}}})
if step == "dirty_cap":
    emit({{"type": "result", "subtype": "error_max_turns", "is_error": True,
           "result": "", "num_turns": 40}})
    sys.exit(1)
emit({{"type": "result", "subtype": "success", "result": "done", "num_turns": 2}})
"""

FAKE_GH = r"""#!{python}
import json, os, pathlib, sys
state_file = pathlib.Path(os.environ["GH_STATE"])
state = json.loads(state_file.read_text())
args = sys.argv[1:]
state.setdefault("calls", []).append(args)
out = ""
if args[:2] == ["pr", "create"]:
    number = 40 + len(state.get("created", []))
    head = args[args.index("--head") + 1] if "--head" in args else "{branch}"
    state.setdefault("created", []).append({{"head": head, "argv": args}})
    state.setdefault("open", {{}})[head] = number
    out = f"https://github.com/acme/app/pull/{{number}}\n"
elif args[:1] == ["api"] and args[1].endswith("/pulls"):
    head = [a for a in args if a.startswith("head=")][0].split(":", 1)[1]
    out = str(state.get("open", {{}}).get(head, "")) + "\n"
elif args[:1] == ["api"] and "/pulls/" in args[1]:
    out = json.dumps({{"head": {{"ref": "{branch}", "sha": "",
                                "repo": {{"full_name": "acme/app"}}}},
                      "base": {{"ref": "main"}}, "draft": True, "state": "open"}})
elif args[:2] == ["pr", "list"]:
    which = args[args.index("--state") + 1]
    out = "\n".join(state.get(which + "_heads", [])) + "\n"
elif args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1]
    if "isDraft" in fields:
        out = json.dumps({{"headRefName": "{branch}", "headRefOid": "",
                           "baseRefName": "main", "isDraft": True, "state": "OPEN",
                           "headRepository": {{"nameWithOwner": "acme/app"}}}})
elif args[:2] == ["issue", "view"]:
    out = "Add the widget\n" if "title" in args else ""
elif args[:1] == ["api"] and "/comments" in args[1]:
    out = "[[]]"
elif args[:1] == ["api"] and "/dependencies/blocked_by" in args[1]:
    out = "[[]]"
elif args[:1] == ["api"]:
    out = json.dumps({{"state": "open", "labels": state.get("labels", [])}})
state_file.write_text(json.dumps(state))
sys.stdout.write(out)
""".replace("{branch}", BRANCH)


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def script(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


IDENT = ["-c", "user.email=t@t", "-c", "user.name=t"]


@pytest.fixture
def world(tmp_path, monkeypatch, fixture_file_transport):
    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    monkeypatch.setattr(publication, "PR_LOOKUP_RETRY_SECONDS", 0.0)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("app\n")
    git(seed, *IDENT, "add", "-A")
    git(seed, *IDENT, "commit", "-qm", "base")
    git(seed, "push", "-q", "origin", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = ws / "app"
    git(ws, "clone", "-q", str(origin), str(clone))
    git(clone, "remote", "set-head", "origin", "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script(bin_dir / "gh", FAKE_GH)
    agent = script(tmp_path / "claude", FAKE_AGENT)
    logs = tmp_path / "logs"
    logs.mkdir()
    gh_state = tmp_path / "gh.json"
    gh_state.write_text("{}")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(gh_state),
        "LOG_DIR": str(logs),
        "GIT_AUTHOR_NAME": "agent",
        "GIT_AUTHOR_EMAIL": "a@a",
        "GIT_COMMITTER_NAME": "agent",
        "GIT_COMMITTER_EMAIL": "a@a",
    }
    config = RunnerConfig.from_dict(
        {
            "schema_version": 1,
            "name": "mini",
            "repos": {"acme/app": {"workspace": str(clone)}},
            "runtimes": ["claude"],
        }
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(agent))
    plane = FakePlane()
    runs = iter(range(1000))

    def gh(**state):
        gh_state.write_text(json.dumps(state))

    def run(steps: str, **packet):
        env["STEPS"] = steps
        route = packet.pop(
            "route",
            {
                "flow": "implement",
                "full": {"provider": "claude", "model": "opus", "max_turns": 40},
            },
        )
        plane.add_job(
            kind="implement",
            repo={"id": 1, "full_name": "acme/app"},
            issue={"number": 7, "body": "Do it"},
            route=route,
            **packet,
        )
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        worker = Worker(
            client,
            {},
            sleep=lambda _: None,
            executors={
                "implement": make_implement_executor(config, settings, base_env=env)
            },
        )
        job = client.claim(wait_seconds=0, request_id=f"req-{next(runs):08d}")["job"]
        worker.execute(job)
        report = plane.terminal[job["attempt_id"]]
        prompts = sorted(logs.glob("prompt-*.txt"))
        return SimpleNamespace(
            report=report,
            outcome=report.get("outcome") or {},
            events=plane.events.get(job["attempt_id"], []),
            prompts=[p.read_text() for p in prompts],
            argv=[
                json.loads((logs / f"argv-{i}.json").read_text())
                for i in range(len(prompts))
            ],
            gh=json.loads(gh_state.read_text()),
        )

    return SimpleNamespace(
        run=run, gh=gh, origin=origin, seed=seed, clone=clone, logs=logs, tmp=tmp_path
    )


def _remote_branch(world, *, ahead: bool = True) -> str:
    git(world.seed, "checkout", "-qb", BRANCH)
    if ahead:
        (world.seed / "theirs.py").write_text("theirs\n")
        git(world.seed, *IDENT, "add", "-A")
        git(world.seed, *IDENT, "commit", "-qm", "feat: someone's work")
    git(world.seed, "push", "-q", "origin", BRANCH)
    return git(world.seed, "rev-parse", "HEAD")


# ── session resume ───────────────────────────────────────────────────────────


def test_a_turn_cap_resumes_the_same_session_to_publish(world):
    r = world.run("dirty_cap,publish")
    assert r.report["action"] == "complete", r.outcome
    assert r.outcome["pr"] == 40 and r.outcome["resume_attempts_used"] == 1
    argv = r.argv[1]
    assert argv[argv.index("--resume") + 1] == "sess-1"
    assert argv[argv.index("--max-turns") + 1] == "120"
    assert "ended without publishing" in r.prompts[1]
    assert "`gh pr create --draft --label autop --base main`" in r.prompts[1]
    assert r.outcome["branch_owner"] == "runner" and r.outcome["branch_head"]


def test_no_resume_when_the_plane_says_the_budget_is_spent(world):
    r = world.run("dirty_cap,publish", resume={"attempts_left": 0})
    assert r.report["action"] == "fail"
    assert len(r.prompts) == 1 and r.outcome["resume_attempts_used"] == 0
    assert r.outcome["run"]["subtype"] == "error_max_turns"


def test_a_clean_exit_with_local_work_and_no_pr_resumes_once(world):
    r = world.run("dirty_ok,publish")
    assert r.report["action"] == "complete", r.outcome
    assert r.outcome["pr"] == 40 and len(r.prompts) == 2


def test_a_resumed_session_that_only_commits_is_pushed_by_the_runner(world):
    """Core b4c1b5d (#421) in `_resume_implement_session`: the resumed work is
    pushed by the runner (with upstream), then the draft is recovered."""
    r = world.run("dirty_cap,commit")
    assert r.report["action"] == "complete", r.outcome
    assert r.outcome["pr"] == 40 and r.outcome["resume_attempts_used"] == 1
    assert git(world.origin, "rev-parse", BRANCH) == r.outcome["head_sha"]
    assert r.gh["created"][0]["head"] == BRANCH


# ── timeouts ─────────────────────────────────────────────────────────────────


def test_a_wall_clock_timeout_publishes_existing_commits_as_one_draft(world):
    r = world.run(
        "commit_sleep",
        timeout_attempt=2,
        route={
            "flow": "implement",
            # Leave enough setup time for the fake agent's Git commit when the
            # complete suite saturates the machine with xdist workers.
            "timeout_seconds": 10,
            "full": {"provider": "claude", "model": "opus", "max_turns": 40},
        },
    )
    assert r.report["action"] == "fail"
    assert r.outcome["run"]["subtype"] == "timeout"
    assert r.outcome["pr"] == 40
    created = r.gh["created"][0]["argv"]
    assert created[created.index("--title") + 1] == "Add the widget"
    assert "<!-- autop:timeout-wip -->" in created[created.index("--body") + 1]
    # The plane posts the timeout hand-off comment; the runner adds none.
    assert not any(c[:2] == ["pr", "comment"] for c in r.gh["calls"])
    publication_report = r.outcome["timeout_publication"]
    assert publication_report["state"] == "published"
    assert publication_report["comment"].startswith(
        "<!-- autop -->\n<!-- autop:timeout-publication attempt=2 -->"
    )
    assert (
        publication_report["escalation"]["policy_id"] == "implement-timeout-published"
    )
    # Existing commits reached origin; nothing was manufactured.
    log = git(world.origin, "log", "--format=%s", BRANCH)
    assert log.splitlines()[0] == "feat: work"
    assert "preserve" not in log


def test_pytest_gate_recovery_preserves_and_opens_an_unready_draft(world, tmp_path):
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    (wt / "wip.py").write_text("wip\n")
    # This direct recovery call has no broker/job environment. Ambient identity
    # variables are scrubbed, so give the disposable repo its own identity.
    git(wt, "config", "user.name", "r")
    git(wt, "config", "user.email", "r@r")
    world.gh()
    env = {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "GH_STATE": str(tmp_path / "gh.json"),
        "HOME": str(tmp_path),
    }
    outcome, pr, saved = recovery.recover_pytest_gate_timeout(
        "acme/app",
        7,
        BRANCH,
        wt,
        world.clone,
        RunOutcome(False, "pytest gate timeout", subtype="gate_timeout"),
        env=env,
        label="autop",
    )
    assert saved == BRANCH and pr == 40
    assert "opened unready WIP draft PR #40" in outcome.result
    state = json.loads((tmp_path / "gh.json").read_text())
    created = state["created"][0]["argv"]
    assert created[created.index("--title") + 1] == "Add the widget"
    assert "<!-- autop:pytest-timeout-wip -->" in created[created.index("--body") + 1]
    note = next(c for c in state["calls"] if c[:2] == ["pr", "comment"])
    assert "not ready for review" in note[note.index("--body") + 1]
    assert git(world.origin, "log", "-1", "--format=%s", BRANCH).startswith(
        "chore(wip): preserve unpublished work for #7"
    )
    assert git(world.origin, "log", "-1", "--format=%an <%ae>|%cn <%ce>", BRANCH) == (
        "r <r@r>|r <r@r>"
    )


def test_pytest_gate_recovery_never_pushes_to_a_ready_pr(world, monkeypatch, tmp_path):
    monkeypatch.setattr(
        recovery,
        "reusable_draft_for_branch",
        lambda *a, **k: (None, "existing PR #3 is ready for review", "refused"),
    )
    outcome, pr, saved = recovery.recover_pytest_gate_timeout(
        "acme/app",
        7,
        BRANCH,
        tmp_path,
        world.clone,
        RunOutcome(False, "x", subtype="gate_timeout"),
        env={},
    )
    assert pr is None and saved is None
    assert "did not push unverified work because existing PR #3" in outcome.result


# ── inherited branches ───────────────────────────────────────────────────────


def test_an_open_pr_already_covering_the_branch_ends_the_job(world):
    _remote_branch(world)
    world.gh(open={BRANCH: 55})
    r = world.run("publish")
    assert r.report["action"] == "complete"
    assert r.outcome["pr"] == 55 and r.prompts == []


def test_inherited_pr_hold_reports_the_hold_without_an_agent_crash(world):
    _remote_branch(world)
    world.gh(open={BRANCH: 55}, labels=[{"name": "needs-human"}])
    r = world.run("publish")
    assert r.report["action"] == "fail"
    assert r.outcome["run"]["subtype"] == "implementation_blocked"
    assert r.outcome["run"]["headline"] == "needs-human hold on issue #7"
    assert r.outcome["pr"] == 55 and r.prompts == []


def test_foreign_residue_on_the_branch_is_never_adopted(world):
    _remote_branch(world)
    r = world.run("publish")
    assert r.report["action"] == "fail" and r.report["effect_free"] is True
    assert r.outcome["orphan"] == "foreign" and r.outcome["needs_human"] is True
    assert r.prompts == []


def test_a_runner_owned_orphan_continues_with_the_note(world):
    head = _remote_branch(world)
    r = world.run("publish", owned_branch_heads=[head])
    assert r.report["action"] == "complete", r.outcome
    assert "Continue receiver-owned orphan work on `feat/issue-7`" in r.prompts[0]
    assert r.outcome["branch_owner"] == "runner"


def test_an_empty_branch_is_reset_and_owned(world):
    _remote_branch(world, ahead=False)
    r = world.run("publish")
    assert r.report["action"] == "complete", r.outcome
    assert r.outcome["branch_owner"] == "runner"
    assert "orphan" not in r.prompts[0]


def test_closed_pr_residue_is_a_hand_off_not_a_fresh_run(world):
    head = _remote_branch(world)
    world.gh(closed_heads=[head])
    r = world.run("publish", owned_branch_heads=[head])
    assert r.report["action"] == "fail" and r.report["effect_free"] is True
    assert r.outcome["orphan"] == "closed_pr" and r.prompts == []


@pytest.mark.parametrize("owned", [False, True])
def test_a_kept_checkout_ahead_of_origin_is_a_hand_off_not_a_retry(world, owned):
    """C24: a cancelled run left an unpushed commit on top of the pushed
    branch. That split is a fact, not a failed query: reported `unknown` and
    retryable, a fresh job repeated it every sweep."""
    head = _remote_branch(world)
    git(world.clone, "fetch", "-q", "origin")
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "worktree", "add", "-q", "-b", BRANCH, str(wt), f"origin/{BRANCH}")
    (wt / "late.py").write_text("late\n")
    git(wt, *IDENT, "add", "-A")
    git(wt, *IDENT, "commit", "-qm", "wip: never pushed")
    local = git(wt, "rev-parse", "HEAD")
    r = world.run("publish", owned_branch_heads=[head] if owned else [])
    assert r.report["action"] == "fail" and r.report["effect_free"] is True
    assert r.outcome["orphan"] == "diverged" and r.outcome["needs_human"] is True
    assert r.prompts == []
    # Neither side was touched.
    assert git(wt, "rev-parse", "HEAD") == local
    assert git(world.origin, "rev-parse", BRANCH) == head


def _local_leftover(world, *, commit: bool = False) -> pathlib.Path:
    """An interrupted attempt's worktree: never pushed, so `owned_branch_heads`
    is empty and nothing proves whose it is (the Mac slept mid-run, D105)."""
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    (wt / "half.py").write_text("half\n")
    (wt / "README.md").write_text("app, edited\n")
    if commit:
        git(wt, *IDENT, "add", "-A")
        git(wt, *IDENT, "commit", "-qm", "wip: interrupted")
    return wt


def _stalled(world) -> list[pathlib.Path]:
    return sorted(world.clone.parent.glob("app--feat-issue-7--stalled-*"))


@pytest.mark.parametrize("commit", [False, True])
def test_local_only_leftover_is_set_aside_and_a_fresh_run_starts(world, commit):
    wt = _local_leftover(world, commit=commit)
    r = world.run("publish")
    assert r.report["action"] == "complete", r.outcome
    assert r.outcome["branch_owner"] == "runner"
    assert "orphan" not in r.prompts[0]
    # Nothing was deleted: the leftover moved, edits and all, off the branch.
    (aside,) = _stalled(world)
    assert (aside / "half.py").read_text() == "half\n"
    assert (aside / "README.md").read_text() == "app, edited\n"
    assert git(aside, "branch", "--show-current").startswith("stalled/feat-issue-7-")
    # The agent ran in a fresh tree cut from the base, under the usual name.
    assert wt.exists() and not (wt / "half.py").exists()
    assert git(wt, "branch", "--show-current") == BRANCH
    published = git(world.origin, "ls-tree", "-r", "--name-only", BRANCH).splitlines()
    assert "half.py" not in published and "work0.py" in published
    logged = [e for e in r.events if "set aside" in json.dumps(e)]
    assert logged and aside.name in json.dumps(logged)


@pytest.mark.parametrize("remote", [None, "a" * 40])
def test_a_leftover_is_never_set_aside_unless_origin_proves_the_branch_absent(
    world, monkeypatch, remote
):
    """Unknown (None) or present on GitHub: a fresh push could collide with
    work the runner cannot see, so the residue stays put for a human."""
    wt = _local_leftover(world)
    monkeypatch.setattr(reuse.gitops, "origin_branch_sha", lambda *a, **k: remote)
    env = {"PATH": os.environ["PATH"], "HOME": str(world.tmp)}
    assert reuse.set_aside_residue(world.clone, BRANCH, wt, env=env) is None
    assert _stalled(world) == [] and (wt / "half.py").exists()
    assert git(wt, "branch", "--show-current") == BRANCH


def test_a_busy_leftover_is_not_set_aside(world):
    wt = _local_leftover(world)
    env = {"PATH": os.environ["PATH"], "HOME": str(world.tmp)}
    with reuse.gitops.busy(wt):
        assert reuse.set_aside_residue(world.clone, BRANCH, wt, env=env) is None
    assert _stalled(world) == [] and (wt / "half.py").exists()


def test_a_stale_attempt_is_preserved_but_its_remote_branch_is_not_deleted(world):
    head = _remote_branch(world)
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "fetch", "-q", "origin", BRANCH)
    git(world.clone, "worktree", "add", "-q", str(wt), BRANCH)
    decline = reuse.ReuseDecline()
    replaced = reuse.recreate_stale_worktree(
        world.clone,
        "acme/app",
        BRANCH,
        wt,
        expected_remote_sha=head,
        env={"PATH": os.environ["PATH"], "HOME": str(world.tmp)},
        decline=decline,
    )
    assert replaced is None
    assert "deleting the remote branch feat/issue-7 needs a human" in decline.reason
    refs = git(world.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert BRANCH in refs.splitlines()
    preserved = f"attempt-preserve/feat-issue-7-{head[:12]}"
    assert preserved in refs.splitlines()
    assert git(world.origin, "rev-parse", preserved) == head
    assert wt.exists()  # nothing local was destroyed either


def test_a_stale_attempt_whose_remote_is_gone_is_recreated_locally(world):
    wt = world.clone.parent / "app--feat-issue-7"
    git(world.clone, "worktree", "add", "-q", "-b", BRANCH, str(wt), "origin/main")
    (wt / "old.py").write_text("old\n")
    git(wt, *IDENT, "add", "-A")
    git(wt, *IDENT, "commit", "-qm", "old attempt")
    old = git(wt, "rev-parse", "HEAD")
    replaced = reuse.recreate_stale_worktree(
        world.clone,
        "acme/app",
        BRANCH,
        wt,
        expected_remote_sha="",
        env={"PATH": os.environ["PATH"], "HOME": str(world.tmp)},
    )
    assert replaced is not None and replaced.exists()
    assert git(replaced, "rev-parse", "HEAD") == git(world.origin, "rev-parse", "main")
    assert (
        git(world.origin, "rev-parse", f"attempt-preserve/feat-issue-7-{old[:12]}")
        == old
    )


def test_a_resume_ended_by_a_refused_credential_is_not_charged(monkeypatch, tmp_path):
    """Core 0471f06 `_resume_implement_session`: the resume existed only to
    publish; a refused credential after it refunds the recovery allowance."""
    from autop_runner.executor import publication_push
    from autop_runner.executor.routing import AgentConfig

    monkeypatch.setattr(recovery.implementation_hold, "check", lambda *a, **k: "")
    monkeypatch.setattr(recovery.rw, "has_unpublished_work", lambda *a, **k: True)
    monkeypatch.setattr(recovery.gitops, "head_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(recovery.gitops, "worktree_base", lambda *a, **k: "main")
    monkeypatch.setattr(recovery, "run_agent", lambda *a, **k: RunOutcome(True, "ok"))
    refused = RunOutcome(False, "refused", subtype="credential_invalid")
    monkeypatch.setattr(publication_push, "checkpoint", lambda *a, **k: refused)
    budget = recovery.ResumeBudget(attempts_left=2)
    outcome = recovery.resume_implement_session(
        "acme/app",
        7,
        "feat/issue-7",
        tmp_path,
        tmp_path,
        cfg=AgentConfig(provider="claude", model="opus"),
        session_id="s-1",
        budget=budget,
        label="autop",
        settings=RuntimeSettings(state_dir=tmp_path),
        env={},
    )
    assert outcome.subtype == "credential_invalid"
    assert budget.used == 0


def test_a_hold_created_by_the_resumed_agent_stops_publication(world, monkeypatch):
    real = recovery.run_agent

    def resume_then_block(*args, **kwargs):
        outcome = real(*args, **kwargs)
        world.gh(labels=[{"name": "needs-human"}])
        return outcome

    monkeypatch.setattr(recovery, "run_agent", resume_then_block)
    r = world.run("dirty_cap,commit")
    assert r.report["action"] == "fail"
    assert r.outcome["run"]["subtype"] == "implementation_blocked"
    assert len(r.prompts) == 2
    assert not r.gh.get("created")
    assert r.outcome["preserved_branch"] == BRANCH


def test_a_resume_refused_for_want_of_a_login_is_a_provider_auth_fault(
    monkeypatch, tmp_path
):
    # Spec 029 FR-011: the resume calls `run_agent` directly, outside
    # `run_flow_agent`, and still reports a refused login as one.
    from autop_runner.executor import publication_push
    from autop_runner.executor.routing import AgentConfig

    monkeypatch.setattr(recovery.implementation_hold, "check", lambda *a, **k: "")
    monkeypatch.setattr(recovery.rw, "has_unpublished_work", lambda *a, **k: True)
    monkeypatch.setattr(recovery.gitops, "head_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(recovery.gitops, "worktree_base", lambda *a, **k: "main")
    refused = RunOutcome(
        False,
        "",
        subtype="error_during_execution",
        terminal_reason="API Error: 400 status code (no body)",
    )
    monkeypatch.setattr(recovery, "run_agent", lambda *a, **k: refused)
    monkeypatch.setattr(
        publication_push, "checkpoint", lambda outcome, *a, **k: outcome
    )
    outcome = recovery.resume_implement_session(
        "acme/app",
        7,
        "feat/issue-7",
        tmp_path,
        tmp_path,
        cfg=AgentConfig(provider="claude", model="opus"),
        session_id="s-1",
        budget=recovery.ResumeBudget(attempts_left=2),
        label="autop",
        settings=RuntimeSettings(state_dir=tmp_path),
        env={},
    )
    assert outcome.subtype == "provider_auth_fault" and outcome.provider == "claude"
    assert "API Error: 400 status code (no body)" in outcome.terminal_reason
