"""Solo record reads through the runner's existing forge callers."""

import json
import os
import subprocess
from functools import partial

import pytest

from autop_runner import gitenv
from autop_runner.credentials import broker
from autop_runner.executor import (
    implement_publish,
    implement_recovery,
    implementation_hold,
    publication,
    remote_proof,
    review_diff,
    review_worktree,
)
from autop_runner.forge import calls

REPO = "local/product"
BASE = "epic/story"
BRANCH = "feat/issue-43%2Fwork"
ISSUE, CLOSED_PR, PR = 43, 44, 45
MARKER = "<!-- autop:done -->"
TASK = {
    "title": "Read local records",
    "body": "Read runner data from the plane.",
    "state": "closed",
    "labels": [{"name": "autop"}, {"name": "feature"}],
}


def _comment(number, body, author):
    return {
        "id": number,
        "body": body,
        "user": {"login": author},
        "created_at": "2026-01-01T00:00:00Z",
    }


@pytest.fixture
def solo(monkeypatch, tmp_path):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    work, bare = tmp_path / "work", tmp_path / "product.git"
    work.mkdir()
    env = {"PATH": os.defpath}

    def git(*args, path=work):
        return subprocess.run(
            ["git", "-C", str(path), *args],
            env=gitenv.runner_git_env(env),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-b", BASE)
    git("config", "user.name", "Local Coder")
    git("config", "user.email", "coder@example.test")
    git("commit", "--allow-empty", "-m", "Base")
    git("switch", "-c", BRANCH)
    file = work / "story.txt"
    file.write_text("initial update\n")
    git("add", "story.txt")
    git("commit", "-m", "Implement the story")
    stored = git("rev-parse", "HEAD")
    git("clone", "--bare", str(work), str(bare))

    def push():
        file.write_text("pushed update\n")
        git("commit", "-am", "Update the story")
        git("push", str(bare), f"HEAD:refs/heads/{BRANCH}")
        return git("rev-parse", "HEAD")

    pull = {
        "number": PR,
        "title": "Change title",
        "body": "Full description",
        "state": "open",
        "draft": True,
        "head": {"ref": BRANCH, "sha": stored, "repo": {"full_name": REPO}},
        "base": {"ref": BASE},
    }
    pr_comments = [
        _comment(41, "Coder reply", "coder"),
        _comment(42, "Other", "reviewer"),
    ]
    issue_comments = [_comment(43, MARKER + "\nDone.", "coder")]
    task = TASK.copy()

    def request(path, op, args):
        assert path == "/fake/forge.sock"
        if op == "pulls_by_head":
            assert set(args) == {"branch", "state"} and args["state"] in {"open", "all"}
            if args["branch"] != BRANCH:
                return {"result": []}
            records = [pull]
            if args["state"] == "all":
                records.insert(0, dict(pull, number=CLOSED_PR, state="closed"))
            return {"result": records}
        assert set(args) == {"number"}
        records = {
            ("pull", PR): pull,
            ("issue", ISSUE): task,
            ("issue_comments", PR): pr_comments,
            ("issue_comments", ISSUE): issue_comments,
        }
        return {"result": records[op, args["number"]]}

    monkeypatch.setattr(broker, "request_forge", request)
    env.update(
        AUTOP_FORGE_GIT_DIR=str(bare.resolve()),
        AUTOP_JOB_REPO=REPO,
        AUTOP_TOKEN_SOCKET="/fake/forge.sock",
    )
    return env, stored, push, partial(git, path=bare), task


def test_head_is_live_right_after_a_push(solo):
    env, stored, push, bare_git, _ = solo
    live = push()
    assert live != stored
    assert review_diff.pr_head_sha(REPO, PR, env=env) == live
    assert remote_proof.resolve_pr_head(REPO, PR, env=env).sha == live
    assert publication.pr_refs(REPO, PR, env=env) == {
        "branch": BRANCH,
        "base": BASE,
        "head_repo": REPO,
        "sha": live,
        "draft": True,
        "state": "open",
    }
    bare_git("update-ref", "-d", f"refs/heads/{BRANCH}")
    bare_git("update-ref", f"refs/tags/{BRANCH}", live)
    assert review_diff.pr_head_sha(REPO, PR, env=env) == stored
    assert (
        review_diff.pr_head_sha(REPO, PR, env={**env, "AUTOP_FORGE_GIT_DIR": ""}) == ""
    )


def test_context_builds_from_title_body_and_diff(solo):
    env, _, push, _, _ = solo
    push()
    context = review_diff.build_context(REPO, PR, env=env)
    assert context.startswith(
        f"Change request #{PR} in {REPO}\n\nChange title\n\nFull description"
    )
    assert "\n=== DIFF ===\ndiff --git a/story.txt b/story.txt\n" in context
    assert context.endswith("\n+pushed update\n")


def test_base_and_reply_snapshot_parse(solo):
    env, _, push, _, _ = solo
    live = push()
    assert review_worktree.pr_base(REPO, PR, env=env) == BASE
    assert review_worktree.coder_reply_snapshot(
        REPO, PR, env=env, coder_bot="coder"
    ) == (live, {"41": "Coder reply"})


def test_issue_reads_parse_and_hold_check_is_clear(solo):
    env, _, _, _, task = solo
    assert publication.standard_pr_title(REPO, ISSUE, env=env) == TASK["title"]
    assert implement_publish.issue_labels(REPO, ISSUE, env) == {"autop", "feature"}
    assert implement_publish.issue_closed_with_marker(REPO, ISSUE, MARKER, env)
    assert implementation_hold.check(REPO, ISSUE, env) == ""
    assert (
        implementation_hold.check("local/other", ISSUE, env)
        == implementation_hold.UNKNOWN
    )
    assert json.loads(calls.issue_comments(REPO, ISSUE, env=env).stdout) == [
        [_comment(43, MARKER + "\nDone.", "coder")]
    ]
    path = f"repos/{REPO}/issues/{ISSUE}/dependencies/blocked_by"
    assert json.loads(calls.api_get(path, env=env).stdout) == []
    assert json.loads(calls.api_get(path, paginate=True, env=env).stdout) == [[]]
    assert (
        "not available in Solo" in calls.api_get(f"repos/{REPO}/pulls", env=env).stderr
    )
    task["labels"] = [{"name": "needs-human"}]
    assert (
        implementation_hold.check(REPO, ISSUE, env)
        == f"needs-human hold on issue #{ISSUE}"
    )


def test_branch_lookups_match_the_records(solo):
    env, stored, push, _, _ = solo
    live = push()
    assert publication.pr_for_branch(REPO, BRANCH, env=env) == PR
    assert implement_recovery.branch_pr_heads(REPO, BRANCH, "open", env) == {live}
    assert implement_recovery.branch_pr_heads(REPO, BRANCH, "closed", env) == {stored}
    assert implement_recovery.branch_pr_heads(REPO, BRANCH, "all", env) == {
        live,
        stored,
    }
    assert publication.pr_for_branch(REPO, "other", env=env) is None
    assert implement_recovery.branch_pr_heads(REPO, "other", "open", env) == set()


def test_404_is_terminal_and_outage_transient(solo, monkeypatch):
    env, _, _, _, _ = solo
    requests = []

    def request(path, op, args):
        requests.append((op, args))
        if args["number"] == PR:
            return {"error": "HTTP 404: forge record not found"}
        raise OSError("plane is unreachable")

    monkeypatch.setattr(broker, "request_forge", request)
    missing = remote_proof.resolve_pr_head(REPO, PR, env=env)
    assert (missing.state, missing.sha) == ("terminal", "")
    assert requests == [("pull", {"number": PR})]
    outage = remote_proof.resolve_pr_head(REPO, PR + 1, env=env)
    assert (outage.state, outage.sha) == ("transient", "")
    assert "HTTP 503" in outage.reason
    assert requests[1:] == [("pull", {"number": PR + 1})] * remote_proof.LOOKUP_ATTEMPTS
