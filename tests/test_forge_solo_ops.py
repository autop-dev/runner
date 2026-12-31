"""Solo forge dispatch and the runner-only plane channel."""

import inspect
import json
import os
import subprocess
from unittest.mock import Mock

import httpx
import pytest

from autop_runner import gitenv
from autop_runner.client import PlaneClient
from autop_runner.credentials import broker as brokers
from autop_runner.executor.remote_proof import observe_api_branch
from autop_runner.executor.review_completion import thread_reply_snapshot
from autop_runner.forge import calls, solo

JOB = {"job_id": "job-8", "attempt_id": "attempt-2", "epoch": 2}
HEAD = "ab" * 20
BASE = "12" * 20


@pytest.fixture
def solo_profile(monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")


@pytest.fixture
def forge_git_dir(tmp_path):
    git_dir = tmp_path / "forge.git"
    git_dir.mkdir()
    (git_dir / "objects").mkdir()
    (git_dir / "refs").mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return git_dir.resolve()


def test_every_call_is_local_or_named_unavailable():
    public = {
        name: function
        for name, function in inspect.getmembers(calls, inspect.isfunction)
        if not name.startswith("_")
    }
    assert set(public) == solo.OPS.keys() | solo.UNAVAILABLE
    assert not (solo.OPS.keys() & solo.UNAVAILABLE)
    assert [name for name, fn in public.items() if not hasattr(fn, "__wrapped__")] == []


def test_cloud_argv_is_unchanged(monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "cloud")
    env = {"AUTOP_PROFILE": "solo", "AUTOP_FORGE_GIT_DIR": "/irrelevant"}

    def sh(argv, *, env):
        return subprocess.CompletedProcess(argv, 0, HEAD, "")

    assert calls.branch_ref("o/r", "feat%2Fissue-42", env, sh).args == [
        "gh",
        "api",
        "repos/o/r/git/ref/heads/feat%2Fissue-42",
        "--method",
        "GET",
        "--jq",
        ".object.sha",
    ]


def test_compare_diff_and_branch_ref_from_the_git_dir(
    solo_profile, monkeypatch, forge_git_dir
):
    git_dir = str(forge_git_dir)
    env = {"AUTOP_FORGE_GIT_DIR": git_dir, "GIT_DIR": "/wrong-repo"}
    diff = "diff --git a/story.txt b/story.txt\n-old\n+new\n"
    seen = []

    def run(argv, *, env, **kwargs):
        seen.append(argv)
        assert env["GIT_ALLOW_PROTOCOL"] == "file"
        assert env["GIT_NO_LAZY_FETCH"] == "1"
        assert env["GIT_DIR"] == env["GIT_COMMON_DIR"] == git_dir
        stdout = (
            diff
            if argv[5] == "diff"
            else f"refs/heads/feat/issue-42%done commit {HEAD}\n"
        )
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert calls.compare_diff("local/r", BASE, HEAD, env).stdout == diff
    branch = observe_api_branch("local/r", "feat/issue-42%done", env)
    assert (branch.state, branch.sha) == ("present", HEAD)
    prefix = ["git", "--bare", "--no-replace-objects", "--git-dir", git_dir]
    assert seen == [
        [
            *prefix,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--end-of-options",
            f"{BASE}...{HEAD}",
            "--",
        ],
        [
            *prefix,
            "for-each-ref",
            "--count=1",
            "--format=%(refname) %(objecttype) %(objectname)",
            "--",
            "refs/heads/feat/issue-42%done",
        ],
    ]


@pytest.mark.parametrize(
    "returncode, stdout, stderr",
    [
        (0, "", ""),
        (0, f"refs/heads/missing/child commit {HEAD}\n", ""),
        (128, "", "not a git repository"),
    ],
)
def test_missing_branch_reads_as_404(
    solo_profile, monkeypatch, forge_git_dir, returncode, stdout, stderr
):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, returncode, stdout, stderr
        ),
    )
    env = {"AUTOP_FORGE_GIT_DIR": str(forge_git_dir)}
    answer = calls.branch_ref("local/r", "missing", env)
    assert answer.returncode != 0
    assert answer.stdout == ""
    assert ("HTTP 404" in answer.stderr) == (returncode == 0)


def test_forge_refuses_unsafe_repository_config(
    solo_profile, monkeypatch, forge_git_dir
):
    config = forge_git_dir / "config"
    config.write_text("[include]\n\tpath = /arbitrary\n")

    def run(argv, **kwargs):
        assert argv == [
            "git",
            "config",
            "--file",
            str(config),
            "--no-includes",
            "--null",
            "--list",
        ]
        return subprocess.CompletedProcess(argv, 0, b"include.path\n/arbitrary\0", b"")

    monkeypatch.setattr(subprocess, "run", run)
    env = {"AUTOP_FORGE_GIT_DIR": str(forge_git_dir)}
    answer = calls.compare_diff("local/r", BASE, HEAD, env)
    assert answer.returncode != 0
    assert answer.stderr == "unsafe repository configuration: include.path"


def no_process(*args, **kwargs):
    pytest.fail("this Solo call must not start a process")


def test_review_comments_are_an_empty_page_set(solo_profile, monkeypatch):
    monkeypatch.setattr(subprocess, "run", no_process)
    assert json.loads(calls.pr_review_comments("local/r", 42).stdout) == [[]]
    assert thread_reply_snapshot("local/r", 42, env={}) == {}


@pytest.mark.parametrize("name", sorted(solo.UNAVAILABLE))
def test_unavailable_call_fails_and_starts_no_process(solo_profile, monkeypatch, name):
    monkeypatch.setattr(subprocess, "run", no_process)
    function = getattr(calls, name)
    required = [
        None
        for param in inspect.signature(function).parameters.values()
        if param.default is inspect.Parameter.empty
    ]
    answer = function(*required, sh=no_process)
    assert (answer.args, answer.returncode, answer.stdout, answer.stderr) == (
        [name],
        1,
        "",
        f"{name} is not available in Solo",
    )


@pytest.mark.parametrize("same_session", [False, True])
def test_broker_refuses_forge_to_an_agent_tree(solo_profile, monkeypatch, same_session):
    agent_pid, agent_root = os.getpid() + 1, os.getpid() + 2
    runner_session = os.getsid(0)
    monkeypatch.setattr(brokers, "peer_pid", lambda conn: agent_pid)
    monkeypatch.setattr(
        os, "getsid", lambda pid: runner_session if same_session else pid
    )
    monkeypatch.setattr(
        brokers,
        "registered_ancestor",
        lambda pid, roots: (
            agent_root if pid == agent_pid and agent_root in roots else None
        ),
    )
    client = Mock(spec=PlaneClient)
    with brokers.TokenBroker(client, JOB) as broker:
        broker.register_session(agent_root)
        path = str(broker.socket_path)
        assert brokers.request_push_refs(path) == ("", "", "", False)
        assert brokers.request_forge(path, "issue", {"number": 42}) == {
            "error": "HTTP 403: forge request refused"
        }
    client.forge.assert_not_called()


@pytest.mark.parametrize(
    "status, expected",
    [(200, None), (404, "404"), (500, "503"), (None, "503")],
)
def test_plane_404_and_outage_are_distinguishable(solo_profile, status, expected):
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        assert request.method == "POST"
        assert request.url.path == "/api/runner/v1/jobs/job-8/forge"
        assert request.headers["Authorization"] == "Bearer runner"
        if status is None:
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(status, json={"result": {"number": 42}})

    client = PlaneClient(
        "https://api.autop.test", "runner", transport=httpx.MockTransport(handle)
    )
    try:
        with brokers.TokenBroker(client, JOB) as broker:
            env = {"AUTOP_TOKEN_SOCKET": str(broker.socket_path)}
            answer = solo.plane(env, "issue", number=42)
    finally:
        client.close()
    assert seen == [
        {"attempt_id": "attempt-2", "epoch": 2, "op": "issue", "args": {"number": 42}}
    ]
    if expected is None:
        assert answer.returncode == 0
        assert json.loads(answer.stdout) == {"number": 42}
    else:
        assert answer.returncode != 0
        assert f"HTTP {expected}" in answer.stderr
