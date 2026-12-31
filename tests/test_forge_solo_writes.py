"""Solo writes through the publication caller and the lease-bound wire route."""

import json
import subprocess

import httpx
import pytest

from autop_runner import gitenv
from autop_runner.client import PlaneClient
from autop_runner.credentials.broker import TokenBroker
from autop_runner.executor import publication
from autop_runner.forge import calls

REPO, BASE, BRANCH = "local/product", "release/base", "feat/issue-44"
PR, ISSUE = 52, 44
JOB = {
    "kind": "implement",
    "job_id": "job-10",
    "attempt_id": "attempt-3",
    "epoch": 3,
    "repo": {"full_name": REPO, "default_branch": BASE},
    "packet": {"branch": BRANCH},
}


@pytest.fixture
def plane(monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")

    def no_process(*args, **kwargs):
        pytest.fail("Solo writes must use the plane")

    monkeypatch.setattr(subprocess, "run", no_process)
    operations, pulls, comments = [], [], []

    def handle(request):
        assert request.method == "POST"
        assert request.url.path == "/api/runner/v1/jobs/job-10/forge"
        wire = json.loads(request.content)
        assert (wire["attempt_id"], wire["epoch"]) == ("attempt-3", 3)
        op, args = wire["op"], wire["args"]
        operations.append(op)
        if op == "open_pull":
            assert args == {
                "base": BASE,
                "title": "Local draft",
                "body": "Closes #44",
                "labels": ["autop", "feature"],
            }
            if pulls:
                return httpx.Response(409, json={"number": PR})
            pulls.append({"number": PR, "draft": True, "branch": BRANCH})
            return httpx.Response(200, json={"result": {"number": PR}})
        if op == "pulls_by_head":
            assert args == {"branch": BRANCH, "state": "open"}
            return httpx.Response(200, json={"result": pulls})
        assert op == "comment"
        assert args["number"] == PR
        comments.append(args["body"])
        return httpx.Response(200, json={"result": {"id": 83}})

    client = PlaneClient(
        "https://plane.test", "runner", transport=httpx.MockTransport(handle)
    )
    try:
        with TokenBroker(client, JOB) as broker:
            env = {
                "AUTOP_TOKEN_SOCKET": str(broker.socket_path),
                "AUTOP_JOB_REPO": REPO,
            }
            yield env, operations, pulls, comments
    finally:
        client.close()


def _open(env, base=BASE):
    return publication.create_draft_pr(
        REPO,
        ISSUE,
        BRANCH,
        env,
        base=base,
        title="Local draft",
        body="Closes #44",
        label="autop,feature",
    )


@pytest.mark.parametrize("base", [BASE, None])
def test_open_returns_a_number_the_caller_parses(plane, base):
    env, operations, pulls, _ = plane
    assert _open(env, base) == PR
    assert operations == ["open_pull"]
    assert pulls == [{"number": PR, "draft": True, "branch": BRANCH}]


def test_existing_change_request_takes_the_already_exists_path(plane):
    env, operations, pulls, _ = plane
    assert _open(env) == PR
    assert _open(env) == PR
    assert operations == ["open_pull", "open_pull", "pulls_by_head"]
    assert len(pulls) == 1


def test_comment_is_posted(plane):
    env, operations, _, comments = plane
    assert _open(env) == PR
    body = "First line\n\n<!-- autop:reply -->"
    posted = calls.comment_pr(REPO, PR, body, env=env)
    assert posted.returncode == 0
    assert json.loads(posted.stdout) == {"id": 83}
    assert operations == ["open_pull", "comment"]
    assert comments == [body]


def test_solo_writes_refuse_a_different_repository(plane):
    env, operations, _, _ = plane
    assert calls.comment_pr("other/product", PR, "comment", env=env).returncode
    assert calls.create_draft_pr(
        "other/product", BRANCH, BASE, "Local draft", "Closes #44", env=env
    ).returncode
    assert operations == []


def test_solo_draft_refuses_a_different_head(plane):
    env, operations, _, _ = plane
    assert calls.create_draft_pr(
        REPO, "other-branch", BASE, "Local draft", "Closes #44", env=env
    ).returncode
    assert operations == []


def test_stale_lease_does_not_take_the_already_exists_path(monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    operations, lost = [], []

    def handle(request):
        operations.append(json.loads(request.content)["op"])
        return httpx.Response(409, json={"detail": "stale_lease", "reason": "expired"})

    client = PlaneClient(
        "https://plane.test", "runner", transport=httpx.MockTransport(handle)
    )
    try:
        with TokenBroker(client, JOB, on_stale=lambda: lost.append(True)) as broker:
            env = {
                "AUTOP_TOKEN_SOCKET": str(broker.socket_path),
                "AUTOP_JOB_REPO": REPO,
            }
            result = _open(env)
    finally:
        client.close()
    assert isinstance(result, publication.PRLookupFailure)
    assert "stale lease" in result.error
    assert operations == ["open_pull"]
    assert lost == [True]
