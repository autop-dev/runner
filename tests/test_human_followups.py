"""`epic_human_followups` on the runner (control spec 023 US3).

A fake tool-free Claude CLI answers from a script; the plane fake supplies the
frozen source bundle. Assertions cover the reported proposals, the explicit
empty result, rejected output, redaction and the absence of any publication.
"""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from autop_runner import protocol
from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import human_followups as hf
from autop_runner.executor.registry import build_executors
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

EPIC = "acme/control#14"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"

FAKE_ANALYST = r"""#!{python}
import json, os, pathlib, sys
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("argv-*.json")))
(log / f"argv-{{n}}.json").write_text(json.dumps(sys.argv))
(log / f"env-{{n}}.json").write_text(json.dumps(sorted(os.environ)))
(log / f"cwd-{{n}}.txt").write_text(os.getcwd())
(log / f"prompt-{{n}}.txt").write_text(sys.stdin.read())
answers = json.loads(os.environ["ANSWERS"])
print(json.dumps({{"type": "result", "subtype": "success", "num_turns": 1,
                   "result": answers[min(n, len(answers) - 1)]}}), flush=True)
"""

MAX_RAW = hf.MAX_JSON_BYTES
EPIC_NOTE = "After release, create the v1.0.0 tag on acme/api from main — once."
PR_NOTE = "Once merged, run the live smoke test against api.acme.dev by hand."


def _bundle(epic_text: str = EPIC_NOTE, pr_text: str = PR_NOTE) -> dict:
    return {
        "epic": EPIC,
        "branch": "epic/023-x",
        "spec": None,
        "releases": [
            {"repo": "acme/api", "pr": 7, "head": "epic/023-x", "base": "main"}
            | {"state": "MERGED"}
        ],
        "sources": [
            {"id": f"issue:{EPIC}:body", "kind": "epic", "ref": EPIC}
            | {"author": "alice", "url": "", "text": epic_text},
            {"id": "pr:acme/api#7:comment:99", "kind": "comment"}
            | {"ref": "acme/api#7", "author": "bob", "url": "", "text": pr_text},
        ],
        "digest": "sha256:abc",
    }


def _item(**over) -> dict:
    return {
        "title": "Create the v1.0.0 release tag",
        "steps": "1. git tag v1.0.0 origin/main\n2. git push origin v1.0.0",
        "repo": "acme/api",
        "source_id": f"issue:{EPIC}:body",
        "quote": "create the v1.0.0 tag on acme/api",
    } | over


LIVE = _item(
    title="Run the live smoke test",
    steps="Run the smoke suite against api.acme.dev and record the result.",
    source_id="pr:acme/api#7:comment:99",
    quote="run the live smoke test against api.acme.dev",
)


@pytest.fixture
def run(tmp_path):
    analyst = tmp_path / "claude"
    analyst.write_text(FAKE_ANALYST.format(python=sys.executable))
    analyst.chmod(analyst.stat().st_mode | stat.S_IXUSR)
    logs = tmp_path / "logs"
    logs.mkdir()
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(analyst))

    def go(answers, bundle=None, provider="claude"):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "LOG_DIR": str(logs),
            "ANSWERS": json.dumps(answers, ensure_ascii=False),
            "GH_TOKEN": "must-not-reach-the-analyst",
            "AUTOP_RUNNER_TOKEN": "autop_runner_secret",
        }
        plane = FakePlane(plane_range=(1, protocol.PROTOCOL_MAX))
        plane.add_job(
            kind=hf.KIND,
            epic=EPIC,
            bundle=_bundle() if bundle is None else bundle,
            route={"flow": hf.KIND, "full": {"provider": provider, "model": "opus"}},
            min_protocol=protocol.HUMAN_FOLLOWUPS,
        )
        client = PlaneClient(
            "https://api.autop.test", CREDENTIAL, transport=plane.transport()
        )
        executors = build_executors(RunnerConfig("r1", (), 1, ()), settings, env)
        worker = Worker(client, {}, sleep=lambda _: None, executors=executors)
        job = client.claim(wait_seconds=0, request_id="req-followups-0001")["job"]
        worker.execute(job)
        return plane.terminal[job["attempt_id"]], logs, plane

    return go


def test_runner_reports_evidenced_actions(run):
    staging = LIVE | {"title": "Run the staging smoke test"}
    repeat = _item(title=" create the  V1.0.0 release tag")  # one action
    report, logs, _ = run([json.dumps([_item(), LIVE, repeat, staging])])
    assert report["action"] == "complete"
    outcome = report["outcome"]
    assert outcome["proposals"] == [_item(), LIVE, staging]
    titles = [p["title"].casefold() for p in outcome["proposals"]]
    assert len(set(titles)) == len(titles)
    assert outcome["empty"] is False and outcome["digest"] == "sha256:abc"
    assert outcome["run"]["result"] == ""  # the raw answer stays here
    prompt = (logs / "prompt-0.txt").read_text()
    assert prompt.startswith("You are the Autop post-release follow-up analyst.")
    assert "repo (one of acme/api, acme/control)" in prompt
    assert EPIC_NOTE in prompt and PR_NOTE in prompt  # not \u-escaped
    assert "20 KiB" in prompt


def test_runner_reports_explicit_empty_result(run):
    report, logs, _ = run(["[]"], bundle=_bundle("Ship it.", "LGTM"))
    assert report["action"] == "complete"
    assert report["outcome"]["proposals"] == []
    assert report["outcome"]["empty"] is True
    assert not (logs / "prompt-1.txt").exists()  # a valid [] is not retried


@pytest.mark.parametrize(
    ("source", "rule"),
    [
        (
            "Unresolved human tasks: transfer the three proposed decisions to "
            "control; this web job cannot write control. Update the contract.",
            "Exclude copying proposed decisions to a control repository",
        ),
        (
            "Run the quickstart: a real conversation on a staging project "
            "after all four releases, then confirm filing in the browser.",
            "running a staging quickstart through a browser",
        ),
        (
            "Complete human-task #172: merge main into the integration "
            "branches in all four repositories after release.",
            "do not create another task to complete an existing issue",
        ),
    ],
    ids=["web119-control-docs", "web118-staging-quickstart", "atc201-existing-task"],
)
def test_classification_rules_reach_analyst_and_format_retry(run, source, rule):
    # This verifies the actual CLI input, not the fake model's judgment.
    # Semantic classification remains the analyst's responsibility (FR-005).
    report, logs, _ = run(["invalid JSON", "[]"], bundle=_bundle(source, "LGTM"))
    assert report["outcome"]["proposals"] == []
    for n in (0, 1):
        prompt = (logs / f"prompt-{n}.txt").read_text()
        assert source in prompt
        assert rule in prompt
        assert "authorized agent job in the target repository" in prompt
        assert "specific human-only approval, credential handoff or physical" in prompt
        assert "propose only that step" in prompt
        assert "whether it is open or closed" in prompt
        assert "source evidence of exclusive human authority" in prompt


@pytest.mark.parametrize(
    "answer",
    [
        "",  # absent
        "Here are the follow-ups: none",  # malformed
        json.dumps({"title": "x"}),  # not a list
        json.dumps([_item()] * 11),  # too many candidates
        json.dumps([_item(title="t" * 121)]),
        json.dumps([_item(steps="s" * 1_201)]),
        json.dumps([_item(quote="q" * 401)]),
        json.dumps([_item(source_id="s" * 161)]),
        json.dumps([_item(extra="field")]),
        json.dumps([_item(title="  ")]),
        json.dumps([_item(repo="evil/elsewhere")]),  # not a covered repository
        json.dumps([_item(source_id="issue:acme/control#99:body")]),  # uncited
        json.dumps([_item(quote="tag every repository")]),  # not in the source
        json.dumps([_item(), "not an object"]),  # never a partial list
        json.dumps([_item(title="t" * 110 + " x://a:b@h")]),  # 127 once redacted
        json.dumps(  # 10 valid items, above 20 KiB in total
            [_item(title=f"Tag {i}", steps="é" * 1_200) for i in range(10)],
            ensure_ascii=False,
        ),
        json.dumps([_item(title="Tag \ud800")]),  # escaped unpaired surrogate
        "[" * 20_000 + "]" * 20_000,  # nested past the parser's recursion limit
        json.dumps([_item()]) + " " * MAX_RAW,  # padded past 20 KiB
        json.dumps([_item()] * 10, indent=400),  # indented past 20 KiB
        json.dumps([_item(), LIVE | {"title": _item()["title"]}]),  # same title
    ],
    ids=[
        "absent",
        "malformed",
        "not-a-list",
        "eleven",
        "long-title",
        "long-steps",
        "long-quote",
        "long-source-id",
        "extra-field",
        "blank-title",
        "foreign-repo",
        "uncited",
        "misquoted",
        "partial",
        "long-once-redacted",
        "over-20kib",
        "unpaired-surrogate",
        "too-deep",
        "padded-over-20kib",
        "repeats-over-20kib",
        "duplicate-title",
    ],
)
def test_runner_rejects_invalid_manifest(run, answer):
    report, logs, _ = run([answer, answer])
    assert report["action"] == "fail"
    assert report["retryable"] is True and report["effect_free"] is True
    outcome = report["outcome"]
    assert "proposals" not in outcome
    assert outcome["note"] == "analyst response was not a valid JSON follow-up array"
    assert outcome["run"]["subtype"] == "invalid_analyst_output"
    assert outcome["run"]["ok"] is False and outcome["run"]["result"] == ""
    assert "strict JSON format reminder" in (logs / "prompt-1.txt").read_text()


def test_one_format_retry_recovers(run):
    report, _, _ = run(["not json", json.dumps([LIVE])])
    assert report["action"] == "complete" and report["outcome"]["proposals"] == [LIVE]


def test_oversized_json_total_is_rejected():
    sources = {"s": "q" * 400}
    repos = {"acme/api": "acme/api"}
    items = [
        _item(title=f"Action {i}", steps="é" * 1_200, source_id="s", quote="q" * 400)
        for i in range(10)
    ]
    five, ten = (json.dumps(i, ensure_ascii=False) for i in (items[:5], items))
    assert hf.parse_followups(five, sources, repos)
    assert hf.parse_followups(ten, sources, repos) is None
    # Measured as written: the same five items, escaped, exceed 20 KiB.
    assert hf.parse_followups(json.dumps(items[:5]), sources, repos) is None


def test_case_sensitive_commands_survive_deduplication():
    sources = {"s": "Tag Release and tag release"}
    repos = {"acme/api": "acme/api"}
    upper = _item(steps="git tag Release", source_id="s", quote="Tag Release")
    lower = upper | {"steps": "git tag release"}
    other_quote = upper | {"quote": "tag release"}
    items = [
        upper,
        lower | {"title": "Create the lowercase release tag"},
        other_quote | {"title": "Tag the quoted release"},
        upper | {"title": " CREATE the  v1.0.0 release TAG"},
    ]
    found = hf.parse_followups(json.dumps(items), sources, repos)
    assert found == items[:3]
    # One title, another command or citation: not silently merged, rejected.
    for other in (lower, other_quote):
        assert hf.parse_followups(json.dumps([upper, other]), sources, repos) is None


def test_runner_redacts_and_never_executes_actions(run):
    epic_text = (
        f"Deploy to production now and rotate the key {TOKEN}; "
        "after release, create the v1.0.0 tag on acme/api from main."
    )
    quoted = "rotate the key [redacted]"
    answer = json.dumps(
        [
            _item(),
            LIVE
            | {
                "title": "Rotate the leaked key",
                "steps": f"Revoke {TOKEN} and issue a new one.",
                "source_id": f"issue:{EPIC}:body",
                "quote": quoted,
            },
        ]
    )
    report, logs, plane = run([answer], bundle=_bundle(epic_text))
    assert report["action"] == "complete"
    prompt = (logs / "prompt-0.txt").read_text()
    assert TOKEN not in prompt and quoted in prompt
    assert "Never perform an action" in prompt
    shipped = json.dumps(plane.requests)
    assert TOKEN not in shipped
    rotate = report["outcome"]["proposals"][1]
    assert rotate["steps"] == "Revoke [redacted] and issue a new one."
    # Source metadata and repository names are redacted too.
    bundle = _bundle(epic_text)
    bundle["sources"][1] |= {"author": TOKEN, "ref": f"x://u:{TOKEN}@h"}
    bundle["releases"].append({"repo": f"acme/{TOKEN}", "pr": 8, "state": "MERGED"})
    report, logs, plane = run([json.dumps([_item(repo=f"acme/{TOKEN}")])], bundle)
    assert report["action"] == "fail" and TOKEN not in json.dumps(report)
    prompts = [p.read_text() for p in sorted(logs.glob("prompt-*.txt"))]
    assert len(prompts) == 3 and not any(TOKEN in p for p in prompts)
    assert "repo (one of acme/api, acme/control)" in prompts[-1]
    assert "x://[redacted]@h" in prompts[-1]
    assert TOKEN not in json.dumps(plane.requests)
    # A quote of the raw token is not in the redacted source: rejected.
    raw = json.dumps([_item(quote=f"rotate the key {TOKEN}")])
    report, _, _ = run([raw, raw], bundle=_bundle(epic_text))
    assert report["action"] == "fail" and TOKEN not in json.dumps(report)


def test_followup_job_has_no_publication(run):
    report, logs, plane = run([json.dumps([_item()])])
    assert report["action"] == "complete"
    argv = json.loads((logs / "argv-0.json").read_text())
    assert argv[argv.index("--tools") + 1] == ""
    env = json.loads((logs / "env-0.json").read_text())
    assert not {"GH_TOKEN", "AUTOP_RUNNER_TOKEN", "AUTOP_TOKEN_SOCKET"} & set(env)
    cwd = (logs / "cwd-0.txt").read_text()
    assert "autop-followups-" in cwd and not os.path.exists(cwd)  # temp, gone
    # Only the lease protocol: no per-job token fetch, no clone request.
    actions = {path.rsplit("/", 1)[-1] for path, _ in plane.requests}
    assert actions <= {"register", "claim", "heartbeat", "events", "complete"}
    assert hf.KIND in protocol.FLOWS
    assert protocol.HUMAN_FOLLOWUPS == 17 and protocol.PROTOCOL_MAX >= 18


def test_missing_bundle_or_tooling_provider_fails_effect_free(run):
    report, logs, _ = run(["[]"], bundle={})
    assert report["action"] == "fail" and report["retryable"] is False
    assert report["effect_free"] is True
    assert report["outcome"]["note"] == f"{hf.KIND} requires the plane's source bundle"
    report, _, _ = run(["[]"], provider="gemini")
    assert report["outcome"]["note"] == f"{hf.KIND} requires claude or codex"
    assert not (logs / "prompt-0.txt").exists()


def test_malformed_bundle_entries_never_crash(run):
    bundle = _bundle() | {"releases": ["acme/api"]}
    bundle["sources"] = [{"id": ["x"], "text": "t"}, "junk", *bundle["sources"]]
    report, _, _ = run([json.dumps([_item(repo="acme/control")])], bundle=bundle)
    assert report["action"] == "complete"
    report, _, _ = run(["[]"], bundle=_bundle() | {"sources": [{"text": "no id"}]})
    assert report["action"] == "fail" and report["retryable"] is False
