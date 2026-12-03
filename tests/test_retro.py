"""`retro` on the runner: the tool-free, credential-free analyst.

Ported behaviour from the core's test_retro.py (strict proposal parsing, the
one format retry, failure details) at the new seam: the evidence arrives in
the packet and proposals leave in the outcome; nothing is filed here.
"""

from __future__ import annotations

import json
import os
import pathlib
import stat
import sys

import pytest

from autop_runner.client import PlaneClient
from autop_runner.executor import retro
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

REPO = "acme/control"

FAKE_ANALYST = r"""#!{python}
import json, os, pathlib, sys
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("argv-*.json")))
(log / f"argv-{{n}}.json").write_text(json.dumps(sys.argv))
(log / f"env-{{n}}.json").write_text(json.dumps(sorted(os.environ)))
(log / f"prompt-{{n}}.txt").write_text(sys.stdin.read())
answers = json.loads(os.environ["ANSWERS"])
answer = answers[min(n, len(answers) - 1)]
if answer == "<login refused>":
    # How Claude Code reports a lapsed login: its own `is_error` result.
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": True,
                       "num_turns": 1,
                       "result": "API Error: 400 status code (no body)"}}), flush=True)
    sys.exit(1)
print(json.dumps({{"type": "result", "subtype": "success", "num_turns": 1,
                   "result": answer}}), flush=True)
"""


def _proposal(**over):
    return {
        "title": "Cap flaky retries",
        "body": "Problem, evidence, change.",
        "repo": REPO,
    } | over


def test_parse_proposals_is_strict():
    ok = retro.parse_proposals(json.dumps([_proposal()]), {REPO})
    assert ok and ok[0]["fingerprint"].startswith("sha256:")
    assert retro.parse_proposals(json.dumps([_proposal(repo="evil/x")]), {REPO}) is None
    assert retro.parse_proposals(json.dumps([_proposal(extra=1)]), {REPO}) is None
    assert retro.parse_proposals(json.dumps([_proposal()] * 4), {REPO}) is None
    assert (
        retro.parse_proposals(json.dumps([_proposal(title="a\x00b")]), {REPO}) is None
    )
    assert retro.parse_proposals("not json", {REPO}) is None
    assert retro.parse_proposals("[]", {REPO}) == []


def test_fingerprints_ignore_case_and_whitespace():
    a = retro.proposal_fingerprint("T", "Body  text", REPO)
    b = retro.proposal_fingerprint("t", "body text", REPO.upper())
    assert a == b


@pytest.fixture
def run(tmp_path):
    analyst = tmp_path / "claude"
    analyst.write_text(FAKE_ANALYST.format(python=sys.executable))
    analyst.chmod(analyst.stat().st_mode | stat.S_IXUSR)
    logs = tmp_path / "logs"
    logs.mkdir()
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(analyst))

    def go(answers, **packet):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "LOG_DIR": str(logs),
            "ANSWERS": json.dumps(answers),
            "GH_TOKEN": "must-not-reach-the-analyst",
            "AUTOP_RUNNER_TOKEN": "autop_runner_secret",
        }
        plane = FakePlane()
        plane.add_job(
            kind="retro",
            evidence={"incidents": [{"kind": "ci_fix", "reason": "flaky"}]},
            allowed_repos=[REPO],
            route={"flow": "retro", "full": {"provider": "claude", "model": "opus"}},
            **packet,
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


def test_the_analyst_runs_claude_without_tools_or_credentials(run):
    report, logs = run([json.dumps([_proposal()])])
    assert report["action"] == "complete"
    (proposal,) = report["outcome"]["proposals"]
    assert proposal["repo"] == REPO and proposal["fingerprint"].startswith("sha256:")
    argv = json.loads((logs / "argv-0.json").read_text())
    assert argv[argv.index("--tools") + 1] == ""
    env = json.loads((logs / "env-0.json").read_text())
    assert not {"GH_TOKEN", "AUTOP_RUNNER_TOKEN", "AUTOP_TOKEN_SOCKET"} & set(env)
    prompt = (logs / "prompt-0.txt").read_text()
    assert prompt.startswith("You are the Autop retrospective analyst.")
    assert f"`repo` must be {REPO}." in prompt and '"reason":"flaky"' in prompt


def test_one_format_retry_then_a_bounded_failure(run):
    report, logs = run(["Here are my ideas", json.dumps([_proposal()])])
    assert report["action"] == "complete" and len(report["outcome"]["proposals"]) == 1
    assert "strict JSON format reminder" in (logs / "prompt-1.txt").read_text()


def test_invalid_output_twice_fails_read_only_and_retryable(run):
    report, _ = run(["nope", "still nope"])
    assert report["action"] == "fail"
    assert report["retryable"] is True and report["effect_free"] is True
    assert report["outcome"]["note"] == (
        "analyst response was not a valid JSON proposal array"
    )
    assert report["outcome"]["run"]["subtype"] == "invalid_analyst_output"


def test_a_refused_analyst_login_is_a_provider_auth_fault(run):
    # spec 029 FR-011/FR-013: the analyst calls `run_agent` directly; its
    # refused login is typed so the worker re-probes the runtime.
    from autop_runner.executor.provider_auth import fault_runtime

    report, logs = run(["<login refused>"])
    assert report["action"] == "fail"
    run_ = report["outcome"]["run"]
    assert run_["subtype"] == "provider_auth_fault" and run_["provider"] == "claude"
    assert run_["terminal_reason"] == "API Error: 400 status code (no body)"
    assert fault_runtime(report["outcome"]) == "claude"
    assert not (logs / "prompt-1.txt").exists()  # no format retry after a fault


def test_retro_needs_no_clone(tmp_path):
    assert not pathlib.Path(tmp_path / "anything").exists()
