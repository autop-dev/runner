"""Exercise the spawned Solo shim against a recording gh and a fake plane."""

import json
import os
import subprocess
import threading
from contextlib import closing
from unittest.mock import Mock

import pytest

from autop_runner import gitenv
from autop_runner.client import PlaneClient
from autop_runner.credentials.broker import TokenBroker, request_token
from autop_runner.credentials.env import job_env
from autop_runner.executor import routing
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.protocol import PROTOCOL_MIN, SOLO_GITHUB, SOLO_RUNNER
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane
from tests.test_implement import script

REPO = "Example/product"
TOKEN_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_PAT",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


@pytest.fixture
def job(monkeypatch):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    return {
        "kind": "implement",
        "repo": {"full_name": "local/product", "github_repo": REPO},
    }


@pytest.fixture
def recording_gh(tmp_path):
    called = tmp_path / "called-gh"
    gh = script(
        tmp_path / "gh",
        "#!{python}\nimport json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['RECORDER']).touch()\n"
        "print(json.dumps([sys.argv[1:], dict(os.environ)]))\n",
    )
    env = {
        "PATH": f"{gh.parent}{os.pathsep}{os.defpath}",
        "GH_HOST": "elsewhere.example",
        "GH_REPO": "elsewhere/other",
        "GH_CONFIG_DIR": str(tmp_path / "operator-login"),
        "RECORDER": str(called),
        **dict.fromkeys(TOKEN_VARS, "inherited-fixture-token"),
    }
    return env, called


def _gh(env, args):
    return subprocess.run(
        ["gh", *args], env=env, capture_output=True, text=True, check=False, timeout=10
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["pr", "checks"], ["pr", "checks"]),
        (["pr", "checks", "12"], ["pr", "checks", "12"]),
        (["run", "view", "--log-failed"], ["run", "view", "--log-failed"]),
        (["run", "view", "42", "--log-failed"], ["run", "view", "--log-failed", "42"]),
        (["run", "view", "-j42", "--log"], ["run", "view", "-j=42", "--log"]),
        (["pr", "view", "12", "--json", "title"], ["pr", "view", "--json=title", "12"]),
        (["pr", "view", f"https://github.com/{REPO}/pull/12"], ["pr", "view", "12"]),
        (["issue", "view", f"{REPO}#12"], ["issue", "view", "12"]),
        (["workflow", "view", "CI", "-y"], ["workflow", "view", "-y", "CI"]),
        (["release", "list"], ["release", "list"]),
        (["label", "list"], ["label", "list"]),
        (["repo", "view"], ["repo", "view", f"github.com/{REPO}"]),
        (
            ["repo", "view", f"github.com/{REPO}"],
            ["repo", "view", f"github.com/{REPO}"],
        ),
        (["pr", "list", f"-R{REPO}"], ["pr", "list"]),
        (["api", f"repos/{REPO}/pulls/12"], ["api", f"repos/{REPO}/pulls/12"]),
        (
            [
                "api",
                "-XGET",
                "--hostname=github.com",
                f"/repos/{REPO}/actions/runs?per_page=10",
            ],
            ["api", f"repos/{REPO}/actions/runs?per_page=10"],
        ),
    ],
)
def test_read_commands_run_the_real_gh_pinned_and_without_a_token(
    job, recording_gh, args, expected
):
    base, called = recording_gh
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job) as broker:
        env = job_env(broker, base)
        assert request_token(str(broker.socket_path)) == {
            "gh_mode": "solo-read",
            "repo": REPO,
        }
        result = _gh(env, args)
        assert result.returncode == 0, result.stderr

    argv, child_env = json.loads(result.stdout)
    assert called.exists() and argv == expected
    assert child_env["GH_REPO"] == REPO
    assert child_env["GH_HOST"] == "github.com"
    assert child_env["GH_PROMPT_DISABLED"] == "1"
    assert child_env["GH_CONFIG_DIR"] == base["GH_CONFIG_DIR"]
    assert child_env.keys().isdisjoint(TOKEN_VARS)
    client.publishing_token.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        ["pr", "merge", "12"],
        ["pr", "checkout", "12"],
        ["issue", "comment", "12", "--body", "hello"],
        ["run", "rerun", "42"],
        ["workflow", "run", "CI"],
        ["release", "delete", "v1"],
        ["label", "create", "new"],
        ["pr", "view", "12", "-R", "other/product"],
        ["pr", "view", "12", "--repo=other/product"],
        ["pr", "view", "12", "-Rother/product"],
        ["pr", "view", "12", "-R", f"elsewhere.example/{REPO}"],
        ["pr", "view", "12", "--hostname=elsewhere.example"],
        ["pr", "diff", "https://github.com/other/product/pull/12"],
        ["pr", "checks", f"https://elsewhere.example/{REPO}/pull/12"],
        ["issue", "view", "other/product#12"],
        ["repo", "view", "other/product"],
        ["run", "view", "--job", "../workflows"],
        ["issue", "list", "--search", "repo:other/product"],
        ["api", "user"],
        ["api", "graphql"],
        ["api", "repos/other/product/pulls"],
        ["api", f"repos/{REPO}/pulls", "--hostname", "elsewhere.example"],
        ["api", f"repos/{REPO}/pulls", "--method=POST"],
        ["api", f"repos/{REPO}/pulls", "-XPATCH"],
        ["api", f"repos/{REPO}/pulls", "-f", "title=mutation"],
        ["api", f"repos/{REPO}/pulls", "--input", "data.json"],
        ["api", f"repos/{REPO}/pulls", "-H", "Host: elsewhere.example"],
        ["api", f"repos/{REPO}/%2e%2e/other/pulls"],
        ["api", f"repos/{REPO}/%252e%252e/other/pulls"],
        ["api", f"repos/{REPO}/{{branch}}/pulls"],
        ["search", "repos", "product"],
        ["status"],
        ["issue", "status"],
        ["pr", "status"],
        ["auth", "token"],
        ["repo", "list"],
        ["project", "list"],
        ["alias", "list"],
        ["pr checks"],
        ["pr", "view", "12", "--web"],
    ],
)
def test_mutations_other_repositories_and_account_wide_reads_are_refused(
    job, recording_gh, args
):
    base, called = recording_gh
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job) as broker:
        result = _gh(job_env(broker, base), args)

    assert result.returncode == 2
    assert "only reads the recorded repository" in result.stderr
    assert not called.exists()
    client.publishing_token.assert_not_called()


def test_mode_holds_when_the_environment_is_changed(job, recording_gh):
    base, called = recording_gh
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job) as broker:
        env = {
            **job_env(broker, base),
            **dict.fromkeys(TOKEN_VARS, "agent-fixture-token"),
            "AUTOP_TOKEN_SOCKET": "/missing-broker",
            "AUTOP_REAL_GH": "/missing-gh",
            "AUTOP_PROFILE": "cloud",
            "AUTOP_GH_MODE": "",
            "AUTOP_JOB_REPO": "other/product",
            "AUTOP_CREDENTIAL_READ_REPOS": "other/product",
            "GH_REPO": "other/product",
            "GH_HOST": "elsewhere.example",
        }
        assert _gh(env, ["pr", "create"]).returncode == 2
        assert _gh(env, ["pr", "view", "12", "-Rother/product"]).returncode == 2
        assert not called.exists()
        result = _gh(env, ["pr", "view", "12"])
        assert result.returncode == 0, result.stderr

    _, child_env = json.loads(result.stdout)
    assert child_env["GH_REPO"] == REPO
    assert child_env["GH_HOST"] == "github.com"
    assert child_env.keys().isdisjoint(TOKEN_VARS)
    client.publishing_token.assert_not_called()


@pytest.mark.parametrize(
    "github_repo", [None, "", "host.example/owner/repo", "owner/.."]
)
def test_job_without_a_github_repository_refuses_gh(job, recording_gh, github_repo):
    base, called = recording_gh
    job["repo"]["github_repo"] = github_repo
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job) as broker:
        env = job_env(broker, base)
        assert "AUTOP_REAL_GH" not in env
        result = _gh(env, ["pr", "view", "12"])

    assert (result.returncode, result.stderr) == (1, "gh is not available in Solo\n")
    assert not called.exists()
    client.publishing_token.assert_not_called()


def test_cloud_shims_are_unchanged(monkeypatch, job, recording_gh):
    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "cloud")
    base, called = recording_gh
    client = Mock(spec=PlaneClient)
    client.publishing_token.return_value = {"token": "cloud-fixture-token"}
    with TokenBroker(client, job) as broker:
        env = job_env(broker, base)
        result = _gh(env, ["pr", "view", "12", "-Rother/product"])
        assert result.returncode == 0, result.stderr
    argv, child_env = json.loads(result.stdout)
    assert called.exists() and argv == ["pr", "view", "12", "-Rother/product"]
    assert child_env["GH_TOKEN"] == "cloud-fixture-token"
    assert child_env.keys().isdisjoint(set(TOKEN_VARS) - {"GH_TOKEN"})
    assert "GH_HOST" not in child_env
    assert "autop_runner.credentials.git_helper" in str(env)
    client.publishing_token.assert_called_once_with(job)


def test_solo_read_refuses_after_lease_loss(job, recording_gh):
    base, called = recording_gh
    client = Mock(spec=PlaneClient)
    lease_lost = threading.Event()
    with TokenBroker(client, job, lease_lost=lease_lost) as broker:
        env = job_env(broker, base)
        lease_lost.set()
        result = _gh(env, ["pr", "checks", "12"])
    assert result.returncode == 4
    assert "no current Solo gh allowance" in result.stderr
    assert not called.exists()
    client.publishing_token.assert_not_called()


@pytest.mark.parametrize(
    ("profile", "maximum"),
    [("solo", SOLO_RUNNER), (None, SOLO_RUNNER), ("cloud", SOLO_GITHUB)],
)
def test_runner_works_against_protocol_39_and_cloud(profile, maximum):
    plane = FakePlane(plane_range=(PROTOCOL_MIN, maximum), profile=profile)
    job_id = plane.add_job()
    with closing(
        PlaneClient(
            "http://localhost",
            CREDENTIAL,
            transport=plane.transport(),
            profile=profile or "cloud",
        )
    ) as client:
        assert Worker(client, {"name": "compatibility-test"}).run(max_jobs=1) == 0
    assert plane.requests[0][1]["protocol_max"] == SOLO_GITHUB
    assert plane.claim_protocols == [maximum]
    assert plane.terminal[f"att-{job_id}"]["action"] == "complete"


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("has_repository", [True, False])
def test_runtime_tool_rules_follow_the_broker(
    job, recording_gh, tmp_path, provider, has_repository
):
    base, called = recording_gh
    if not has_repository:
        del job["repo"]["github_repo"]
    agent = script(
        tmp_path / provider,
        """#!{python}
import json, subprocess, sys

result = subprocess.run(["gh", "run", "view", "42", "--log-failed"], capture_output=True)
rules = sys.argv[sys.argv.index("--disallowedTools") + 1] if "--disallowedTools" in sys.argv else ""
text = json.dumps([result.returncode, "Bash(gh:*)" in rules])
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
print(json.dumps({{"type": "message", "role": "assistant", "content": text}}))
print(json.dumps({{"type": "result", "subtype": "success", "status": "success", "result": text}}))
""",
    )
    settings = RuntimeSettings(
        state_dir=tmp_path / "state",
        claude_bin=str(agent),
        provider_bins={provider: str(agent)},
        job_timeout_seconds=15,
    )
    client = Mock(spec=PlaneClient)
    with TokenBroker(client, job) as broker:
        outcome = run_agent(
            tmp_path,
            "Read CI logs",
            settings=settings,
            max_turns=1,
            model="sonnet" if provider == "claude" else None,
            provider=provider,
            env=job_env(broker, base),
            disallowed_tools=routing.disallowed_tools(settings, "implement"),
        )

    assert outcome.ok, outcome
    assert json.loads(outcome.result) == [
        0 if has_repository else 1,
        provider == "claude" and not has_repository,
    ]
    assert called.exists() == has_repository
    client.publishing_token.assert_not_called()
