"""Solo implement through the worker, broker, scripted CLI and local Git."""

import json
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from autop_runner import gitenv
from autop_runner.client import PlaneClient
from autop_runner.executor import implement
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.protocol import SOLO_RUNNER
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane
from tests.test_implement import ROUTE, git, script
from tests.test_solo_clone import config_at
from tests.test_solo_clone import origin as origin

REPO, BASE, BRANCH = "local/example", "epic/product", "feat/issue-1"
TASK = {
    "number": 1,
    "title": "Add offline export",
    "body": "Export the current document without a network connection.",
    "state": "open",
    "labels": [],
}
COMMENT = "Customer note: include the original filename."
IDENTITY = {"name": "Local Developer", "email": "dev@example.test"}
TITLE = "Export documents offline"
BODY = "The exporter preserves the original filename.\n\nCloses #1"

AGENT = r"""#!{python}
import json, os, pathlib, subprocess, sys

scenario = os.environ["SOLO_TEST_SCENARIO"]
data = pathlib.Path(os.environ["SOLO_TEST_PATH"])
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
with (data / "agent.jsonl").open("a") as log:
    log.write(json.dumps({{"prompt": sys.stdin.read(), "settings": settings}}) + "\n")

def emit(event):
    print(json.dumps(event), flush=True)

def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)

emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "solo-1"}})
scratch = pathlib.Path(".autop")
if scenario in ("description", "resume", "malformed"):
    scratch.mkdir(exist_ok=True)
    description = os.environ["SOLO_TEST_DESCRIPTION"]
    if scenario == "malformed":
        description = description.replace("Closes #1", "Closes #10")
    (scratch / "pr.md").write_text(description)
if scenario != "no_work" and "--resume" not in sys.argv:
    pathlib.Path("export.txt").write_text("Offline export\n")
    git("add", "-A")
    git("commit", "-qm", "feat: export offline", "--author=Wrong Name <wrong@example.test>")
if scenario == "symlink":
    scratch.symlink_to(data / "outside", target_is_directory=True)
if scenario == "commit_only":
    hook = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    result = subprocess.run(["sh", hook], input='{{"session_id":"solo-guard"}}',
                            env={{**os.environ, "TMPDIR": str(data)}},
                            capture_output=True, text=True, check=True)
    (data / "stop.json").write_text(result.stdout)
if scenario not in ("no_work", "commit_only", "resume") or "--resume" in sys.argv:
    git("push", "-q", "origin", "HEAD:refs/heads/feat/issue-1")
emit({{"type": "result", "subtype": "success", "result": "done", "num_turns": 1}})
"""


class SoloPlane(FakePlane):
    def __init__(self, bare):
        super().__init__((SOLO_RUNNER, SOLO_RUNNER), profile="solo")
        self.git_identity = IDENTITY
        self.bare = bare
        self.drafts = []

    def _token(self, attempt, body):
        # The real Solo preflight uses the plane's local placeholder identity.
        return httpx.Response(200, json={"token": "solo-local-coder", "repo": REPO})

    def _forge(self, attempt, wire):
        job = next(row for row in self.claims.values() if row["attempt_id"] == attempt)
        assert wire["epoch"] == job["epoch"]
        assert job["repo"]["git_dir"] == str(self.bare)
        args = wire["args"]
        match wire["op"]:
            case "issue":
                assert args == {"number": 1}
                result = TASK
            case "issue_comments":
                assert args == {"number": 1}
                result = [{"user": {"login": "customer"}, "body": COMMENT}]
            case "pulls_by_head":
                assert args["branch"] == BRANCH
                result = self.drafts
            case "open_pull":
                assert args["base"] == BASE
                assert args["labels"] == ["autop"]
                assert not self.drafts
                branch = job["packet"]["branch"]
                assert git(self.bare, "rev-list", "--count", f"{BASE}..{branch}") == "1"
                self.drafts.append(
                    {
                        "number": 1,
                        "draft": True,
                        "state": "open",
                        "head": {
                            "ref": branch,
                            "sha": git(self.bare, "rev-parse", branch),
                        },
                        **args,
                    }
                )
                result = {"number": 1}
            case other:
                pytest.fail(f"Unexpected forge operation {other}")
        return httpx.Response(200, json={"result": result})


@pytest.fixture
def world(tmp_path, monkeypatch, origin):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    bare, seed = origin
    git(seed, "switch", "-c", BASE)
    git(seed, "commit", "--allow-empty", "-m", "Epic base")
    git(seed, "push", "origin", BASE)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", str(bare), str(clone))
    git(clone, "config", "autop.repo", REPO)
    config = config_at(tmp_path, {REPO: {"workspace": str(clone)}})
    settings = RuntimeSettings(
        state_dir=tmp_path / "state",
        profile="solo",
        claude_bin=str(script(tmp_path / "claude", AGENT)),
    )
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "pr.md").write_text("Outside checkout\n\nCloses #1")
    script(
        tmp_path / "gh",
        "#!{python}\nfrom pathlib import Path\n"
        f"Path({str(tmp_path / 'called-gh')!r}).touch()\n",
    )
    plane = SoloPlane(bare)
    with closing(
        PlaneClient(
            "https://api.autop.test",
            CREDENTIAL,
            transport=plane.transport(),
            profile="solo",
        )
    ) as client:
        env = {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "SOLO_TEST_PATH": str(tmp_path),
            "SOLO_TEST_DESCRIPTION": f"{TITLE}\n\n{BODY}\n",
        }
        worker = Worker(
            client,
            {},
            executors={
                "implement": implement.make_implement_executor(config, settings, env)
            },
        )
        worker.register()

        def run(scenario, **packet):
            env["SOLO_TEST_SCENARIO"] = scenario
            job_id = plane.add_job(
                "implement",
                repo={
                    "full_name": REPO,
                    "git_dir": str(bare),
                    "default_branch": "main",
                },
                route=ROUTE,
                issue={"number": TASK["number"], "body": TASK["body"]},
                base=BASE,
                branch=BRANCH,
                **packet,
            )
            job = client.claim(wait_seconds=0, request_id=job_id)["job"]
            worker.execute(job)
            assert [
                path for path, _ in plane.requests if path == f"/jobs/{job_id}/token"
            ] == [f"/jobs/{job_id}/token"]
            assert not (tmp_path / "called-gh").exists()
            return plane.terminal[job["attempt_id"]]

        def calls():
            return [
                json.loads(line)
                for line in (tmp_path / "agent.jsonl").read_text().splitlines()
            ]

        yield SimpleNamespace(
            run=run, calls=calls, drafts=plane.drafts, bare=bare, path=tmp_path
        )


def test_prompt_has_the_task_and_no_gh(world):
    world.run("description")
    [call] = world.calls()
    prompt = call["prompt"]
    evidence = prompt.split("UNTRUSTED SOLO TASK EVIDENCE", 1)[1].split(
        "## Relevant refs"
    )[0]
    for text in (TASK["title"], TASK["body"], COMMENT):
        assert text in evidence
    assert "`gh " not in prompt
    assert "open one DRAFT PR" not in prompt
    assert "post one" not in prompt and "ask-on-issue" not in prompt
    assert "push the assigned task branch" in prompt.lower()
    assert "co-author trailer" in prompt
    hook_settings = json.dumps(call["settings"])
    assert "publish_guard.sh" in hook_settings
    assert "pre_pr_review_guard.sh" not in hook_settings


def test_pushed_work_becomes_one_draft_from_the_description_file(world):
    report = world.run("description")
    assert report["action"] == "complete", report
    [draft] = world.drafts
    assert draft["draft"]
    assert (draft["title"], draft["body"]) == (TITLE, BODY)
    outcome = report["outcome"]
    assert outcome["pr"] == draft["number"]
    assert outcome["head_sha"] == draft["head"]["sha"]
    assert outcome["run"]["pushed_sha"] == draft["head"]["sha"]
    assert git(world.bare, "ls-tree", "-r", "--name-only", BRANCH) == "export.txt"


@pytest.mark.parametrize("scenario", ["no_description", "malformed", "symlink"])
def test_missing_file_uses_the_standard_title_and_body(world, scenario):
    assert world.run(scenario)["action"] == "complete"
    [draft] = world.drafts
    assert (draft["title"], draft["body"]) == (TASK["title"], "Closes #1")


@pytest.mark.parametrize("scenario", ["no_work", "commit_only"])
def test_no_push_is_the_publication_failure(world, scenario):
    report = world.run(scenario, resume={"attempts_left": 0})
    assert report["action"] == "fail"
    assert report["outcome"]["run"]["subtype"] == "publication_failed"
    assert not world.drafts
    assert not git(world.bare, "branch", "--list", BRANCH)
    if scenario == "commit_only":
        notice = json.loads((world.path / "stop.json").read_text())
        assert ".autop/pr.md" in notice["reason"]
        assert "Open the PR" not in notice["reason"]


def test_resume_pushes_and_leaves_the_description(world):
    report = world.run("resume")
    assert report["action"] == "complete", report
    _, resumed = world.calls()
    assert ".autop/pr.md" in resumed["prompt"]
    assert "`Closes #1`" in resumed["prompt"]
    assert "`gh " not in resumed["prompt"]
    assert len(world.drafts) == 1


def test_rerun_recognises_the_open_change_request(world):
    first = world.run("description")
    again = world.run("no_work")
    assert first["action"] == again["action"] == "complete", again
    assert first["outcome"]["pr"] == again["outcome"]["pr"] == 1
    assert "existing PR" in again["outcome"]["run"]["result"]
    assert len(world.calls()) == len(world.drafts) == 1


def test_cloud_prompt_is_byte_identical(monkeypatch):
    class PromptCaptured(Exception):
        pass

    def capture(route, wt, prompt, **kwargs):
        golden = Path(__file__).with_name("fixtures") / "cloud_implement_prompt.txt"
        assert prompt.encode("utf-8") == golden.read_bytes()
        raise PromptCaptured

    monkeypatch.setattr(implement.gatedecl, "load", lambda *args: (None, {}))
    monkeypatch.setattr(implement.gitops, "base_branch", lambda *args, **kw: BASE)
    monkeypatch.setattr(implement.gitops, "head_sha", lambda *args, **kw: "a" * 40)
    monkeypatch.setattr(implement, "run_flow_agent", capture)
    with pytest.raises(PromptCaptured):
        implement._run(
            Mock(job={"job_id": "job-1"}),
            RuntimeSettings(state_dir=Path("/unused")),
            FlowRoute.from_wire(ROUTE),
            Conventions(),
            REPO,
            Path("/unused"),
            1,
            BRANCH,
            SimpleNamespace(reused=True),
            {},
            {
                "base": BASE,
                "priority": "P1",
                "question_mentions": ["@owner"],
                "prompt_append": "Project-specific guidance.",
            },
            [],
        )


def test_commits_carry_the_identity_and_no_trailer(world):
    assert world.run("description")["action"] == "complete"
    name, email = IDENTITY["name"], IDENTITY["email"]
    commit = git(world.bare, "log", "--format=%an|%ae|%cn|%ce|%B", f"{BASE}..{BRANCH}")
    assert commit == f"{name}|{email}|{name}|{email}|feat: export offline"
