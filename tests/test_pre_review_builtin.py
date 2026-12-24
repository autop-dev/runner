"""Claude built-in pre-review session path (control spec 101 US3)."""

from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from autop_runner.executor import pre_review as prv
from autop_runner.executor import pre_review_builtin as built
from autop_runner.executor import runtime
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import ListSink
from autop_runner.isolation import SHARED, Isolation
from tests.test_spec_inputs import packet as spec_packet

SHA = "a" * 40
ROUTE = {
    "flow": "pre_review",
    "full": {
        "provider": "claude",
        "model": "sonnet",
        "effort": "high",
        "max_turns": 12,
        "extra_args": ["--flag"],
    },
}
PACKET = {
    "pr": {
        "number": 13,
        "head_sha": SHA,
        "branch": "feat/issue-13",
        "base": "epic/101-pre-review-builtin",
    },
    "route": ROUTE,
    "files": ["app.py", "generated/api.py"],
    "anchors": [
        "=== SPEC ===\nFR-008 and acceptance scenario S2",
        "=== REVIEW SCOPE ===\nPrior: app.py:1 — old bug\nRange: base..head",
    ],
    "skip_files": ["generated/*"],
}
DRAFT_CONTEXT = """PR #13 in autop-dev/runner

Built-in pre-review summary

<!-- autop-compliance -->
| Requirement | Evidence | Status |
|---|---|---|
| US3-S2 | `test_turn2_resumes_session_with_spec_scope_and_rubric` | PASS |
<!-- /autop-compliance -->

=== DIFF ===
diff --git a/app.py b/app.py
"""

FAKE_CLAUDE = r"""#!{python}
import json, os, pathlib, sys
log = pathlib.Path(os.environ["FAKE_CLAUDE_LOG"])
calls = json.loads(log.read_text()) if log.exists() else []
prompt = sys.stdin.read()
calls.append({{"argv": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd()}})
log.write_text(json.dumps(calls))
responses = pathlib.Path(os.environ["FAKE_CLAUDE_RESPONSES"])
items = json.loads(responses.read_text())
answer = items.pop(0)
responses.write_text(json.dumps(items))
print(json.dumps({{"type": "system", "subtype": "init", "model": "sonnet",
                  "session_id": "session-13"}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "num_turns": 1,
                  "result": answer}}), flush=True)
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    script = tmp_path / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.json"
    responses = tmp_path / "responses.json"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "FAKE_CLAUDE_LOG": str(log),
        "FAKE_CLAUDE_RESPONSES": str(responses),
    }
    settings = RuntimeSettings(
        state_dir=tmp_path / "state",
        claude_bin=str(script),
        job_timeout_seconds=30,
    )
    monkeypatch.setattr(
        runtime.toolchain,
        "provision",
        lambda settings, cwd, env, sink=None: env,
    )

    def invoke(answers, *, packet=PACKET, append="project append", **settings_over):
        responses.write_text(json.dumps(answers))
        selected = settings
        if settings_over:
            selected = RuntimeSettings(
                state_dir=settings.state_dir,
                claude_bin=settings.claude_bin,
                job_timeout_seconds=settings.job_timeout_seconds,
                **settings_over,
            )
        result = built.run_builtin(
            FlowRoute.from_wire(ROUTE),
            selected,
            repo,
            packet,
            env=env,
            sink=None,
            evidence_key="job-13",
            cancel=threading.Event(),
            environment="read-only checkout environment paragraph",
            append=append,
            review_context=DRAFT_CONTEXT,
        )
        calls = json.loads(log.read_text())
        log.unlink()
        return result, calls

    return invoke


@pytest.fixture
def settle_pre_review(monkeypatch, tmp_path):
    monkeypatch.setattr(prv.rd, "pr_head_sha", lambda *args, **kwargs: SHA)
    monkeypatch.setattr(prv, "pre_review_fix", lambda *args: pytest.fail("repair ran"))
    repair = prv.RepairContext(
        repo="o/r",
        pr=13,
        branch="feat/issue-13",
        repo_dir=tmp_path,
        env={},
        settings=RuntimeSettings(state_dir=tmp_path / "state"),
        route=FlowRoute.from_wire(
            {
                "flow": "implement",
                "full": {"provider": "claude", "model": "opus"},
            }
        ),
        conventions=prv.Conventions(),
        coder_bot="autop-coder[bot]",
    )

    def settle(result, packet=PACKET):
        assert result.run is not None
        return prv.compute_pre_review(
            packet,
            "o/r",
            review=lambda *args, **kwargs: pytest.fail("custom reviewer ran"),
            repair=repair,
            env={},
            prepared_review=(result.run, result.truncated),
        )

    return settle


@pytest.fixture
def executor_harness(monkeypatch, tmp_path):
    custom_calls = []
    monkeypatch.setattr(prv, "clone_for", lambda *args: ("o/r", tmp_path, None))
    monkeypatch.setattr(
        prv.read_repos,
        "job_context",
        lambda *args, **kwargs: nullcontext(({}, [], None)),
    )
    monkeypatch.setattr(prv.credential_check, "preflight", lambda *args: None)
    monkeypatch.setattr(prv, "stage_review_spec", lambda *args: tmp_path / "spec")
    monkeypatch.setattr(prv.rd, "build_context", lambda *args, **kwargs: DRAFT_CONTEXT)
    monkeypatch.setattr(prv.rd, "pr_head_sha", lambda *args, **kwargs: SHA)
    monkeypatch.setattr(prv, "pre_review_fix", lambda *args: pytest.fail("repair ran"))
    monkeypatch.setattr(
        prv,
        "_provider_cli_version",
        lambda provider, *args: f"{provider} test",
    )

    @contextmanager
    def checkout(*args, **kwargs):
        yield SimpleNamespace(path=tmp_path, sha=SHA)

    monkeypatch.setattr(prv, "head_checkout", checkout)

    def make_custom(route, *args, **kwargs):
        def review(text, **review_kwargs):
            custom_calls.append(
                {
                    "provider": route.full.provider,
                    "route": route,
                    "text": text,
                    "kind": review_kwargs.get("kind"),
                }
            )
            return RunOutcome(True, "VERDICT: APPROVE")

        return review

    monkeypatch.setattr(prv, "make_reviewer", make_custom)

    def execute(route, *, spec=None, **settings_overrides):
        packet = {
            **PACKET,
            "route": route,
            "fix_route": {
                "flow": "implement",
                "full": {"provider": "claude", "model": "opus"},
            },
            "conventions": {},
            "bots": {},
            "spec": spec,
        }
        session = SimpleNamespace(
            job={"job_id": "job-13"},
            packet=packet,
            abort=threading.Event(),
            sink=ListSink,
        )
        settings = RuntimeSettings(
            state_dir=tmp_path / "state",
            job_timeout_seconds=30,
            **settings_overrides,
        )
        outcome = prv.make_pre_review_executor(SimpleNamespace(), settings)(session)
        return outcome, list(custom_calls)

    return execute


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("enabled", [True, False])
def test_executor_legacy_cheap_tier_uses_full_route(
    executor_harness, monkeypatch, provider, enabled
):
    invoked = []

    def builtin(route, *args, **kwargs):
        invoked.append(route.full)
        return built.BuiltinResult(findings="inspect app.py")

    monkeypatch.setattr(built, "run_builtin", builtin)
    monkeypatch.setattr(built, "run_codex_builtin", builtin)
    route = {
        **ROUTE,
        "full": {"provider": provider, "model": "full", "effort": "high"},
        "cheap": {"provider": "claude", "model": "cheap", "effort": "low"},
    }

    outcome, custom = executor_harness(route, pre_review_builtin=enabled)

    assert outcome.detail["pre_review"]["verdict"] == "APPROVE"
    assert [cfg.model for cfg in invoked] == (
        ["full"] if enabled and provider != "gemini" else []
    )
    assert custom and all(call["route"].cheap is None for call in custom)
    assert all(call["route"].full.model == "full" for call in custom)
    assert route["cheap"]["model"] == "cheap"  # packet is not mutated


@pytest.mark.parametrize("separate", [True, False])
def test_executor_spec_access_includes_root_and_nested_inputs(
    executor_harness, monkeypatch, separate
):
    from autop_runner.executor.review import stage_review_spec

    monkeypatch.setattr(prv, "stage_review_spec", stage_review_spec)
    boundary = (
        Isolation("separate", os.getuid() + 1, os.getgid()) if separate else SHARED
    )
    files = spec_packet({"inputs/nested/context.md": "full pinned input"})
    roots = []

    def builtin(route, *args, **kwargs):
        spec_dir = pathlib.Path(kwargs["env"][prv.review_bash_guard.SPEC_DIR_ENV])
        root = spec_dir.parent.parent
        roots.append(root)
        assert str(spec_dir) in kwargs["environment"]
        assert {p: (spec_dir / p).read_bytes().decode() for p in files} == files
        for path in [root, *root.rglob("*")]:
            info = path.stat()
            expected = (
                (0o750 if path.is_dir() else 0o640)
                if separate
                else (0o700 if path.is_dir() else 0o600)
            )
            assert stat.S_IMODE(info.st_mode) == expected, path
            assert info.st_uid == os.getuid()
            if separate:
                assert info.st_uid != boundary.agent_uid
                assert info.st_gid == boundary.gid
                # The separate UID uses group permissions: can read/traverse,
                # cannot modify files or create, rename or delete entries.
                assert (info.st_mode >> 3) & 0o7 == (0o5 if path.is_dir() else 0o4)
        return built.BuiltinResult(run=RunOutcome(True, "VERDICT: APPROVE"))

    monkeypatch.setattr(built, "run_builtin", builtin)
    outcome, _ = executor_harness(ROUTE, spec={"files": files}, isolation=boundary)

    assert outcome.detail["pre_review"]["verdict"] == "APPROVE"
    assert roots and all(not root.exists() for root in roots)


def test_turn1_argv_and_guards(fake_claude):
    result, calls = fake_claude(["important: inspect app.py", "VERDICT: APPROVE"])

    assert result.run is not None and result.run.ok
    first = calls[0]
    assert first["prompt"] == (
        "/code-review high --include-nits origin/epic/101-pre-review-builtin...HEAD"
    )
    assert first["argv"][first["argv"].index("--effort") + 1] == "high"
    assert first["argv"][first["argv"].index("--max-turns") + 1] == "40"
    append_at = first["argv"].index("--append-system-prompt")
    assert first["argv"][append_at + 1] == "read-only checkout environment paragraph"
    settings_json = first["argv"][first["argv"].index("--settings") + 1]
    assert "review_bash_guard.py" in settings_json
    argv = [arg for call in calls for arg in call["argv"]]
    assert all(
        arg != flag and not arg.startswith(f"{flag}=")
        for flag in ("--fix", "--comment")
        for arg in argv
    )
    flattened = " ".join(argv)
    assert "ultra" not in flattened


def test_turn2_resumes_session_with_spec_scope_and_rubric(
    fake_claude, settle_pre_review
):
    result, calls = fake_claude(
        [
            "important: inspect app.py",
            "VERDICT: REQUEST_CHANGES\n"
            "- [BLOCKING] generated/api.py:1 — generated bug\n"
            "- [NIT] app.py:1 — style",
        ]
    )

    assert result.run is not None
    assert "generated bug" not in result.run.result
    assert "app.py:1" in result.run.result
    block = settle_pre_review(result)
    assert block["result"] == "verdict"
    assert block["verdict"] == "APPROVE"
    assert block["blockers"] is False
    assert "coverage" not in block
    second = calls[1]
    assert second["argv"][second["argv"].index("--resume") + 1] == "session-13"
    for expected in (
        "=== SPEC ===",
        "=== REVIEW SCOPE ===",
        "Built-in pre-review summary",
        "| US3-S2 | `test_turn2_resumes_session_with_spec_scope_and_rubric` | PASS |",
        "compliance table",
        "acceptance scenario has a test",
        "review.skip_files",
        "project append",
        "BLOCKING =",
    ):
        assert expected in second["prompt"]
    assert "diff --git" not in second["prompt"]


@pytest.mark.parametrize("exhausted_turn", [1, 2])
def test_provider_exhaustion_does_not_launch_custom_review(
    monkeypatch, tmp_path, exhausted_turn
):
    exhausted = RunOutcome(
        False,
        "",
        subtype="error_during_execution",
        terminal_reason="rate limit exceeded",
        provider_retry_at=1_800_000_000,
    )
    outcomes = [exhausted]
    if exhausted_turn == 2:
        outcomes.insert(
            0,
            RunOutcome(True, "important: inspect app.py", session_id="session-13"),
        )
    calls = []

    def run_agent(*args, **kwargs):
        calls.append((args, kwargs))
        return outcomes.pop(0)

    monkeypatch.setattr(built, "run_agent", run_agent)
    result = built.run_builtin(
        FlowRoute.from_wire(ROUTE),
        RuntimeSettings(state_dir=tmp_path / "state"),
        tmp_path,
        PACKET,
        env={},
        sink=None,
        evidence_key="job-13",
        cancel=threading.Event(),
        environment="read-only checkout environment paragraph",
        append="project append",
        review_context=DRAFT_CONTEXT,
    )

    assert result.run is exhausted
    assert result.reason == ""
    assert len(calls) == exhausted_turn

    monkeypatch.setattr(prv.rd, "pr_head_sha", lambda *args, **kwargs: SHA)
    repair = prv.RepairContext(
        repo="o/r",
        pr=13,
        branch="feat/issue-13",
        repo_dir=tmp_path,
        env={},
        settings=RuntimeSettings(state_dir=tmp_path / "state"),
        route=FlowRoute.from_wire(
            {
                "flow": "implement",
                "full": {"provider": "claude", "model": "opus"},
            }
        ),
        conventions=prv.Conventions(),
        coder_bot="autop-coder[bot]",
    )
    block = prv.compute_pre_review(
        PACKET,
        "o/r",
        review=lambda *args, **kwargs: pytest.fail("custom reviewer ran"),
        repair=repair,
        env={},
        prepared_review=(result.run, result.truncated),
    )

    assert block["result"] == "fail_open"
    assert block["reviewer_healthy"] is False
    assert block["run"]["provider_retry_at"] == 1_800_000_000


def test_reformat_retry_resumes_session(fake_claude):
    result, calls = fake_claude(
        [
            "important: inspect app.py",
            "The implementation looks good.",
            "VERDICT: APPROVE",
        ]
    )

    assert result.run is not None and len(calls) == 3
    assert "Required reformat retry" in calls[2]["prompt"]
    for call in calls[1:]:
        assert call["argv"][call["argv"].index("--resume") + 1] == "session-13"


@pytest.mark.parametrize(
    "reply",
    [
        "The implementation looks good.",
        "The implementation needs changes.\n- [BLOCKING] app.py:1 — bug",
        "- [BLOCKING] generated/api.py:1 — excluded\nVERDICT: APPROVE",
    ],
)
def test_invalid_reformat_response_fails_open(fake_claude, settle_pre_review, reply):
    result, calls = fake_claude(["important: inspect app.py", reply, reply])

    assert len(calls) == 3
    assert "Required reformat retry" in calls[2]["prompt"]
    block = settle_pre_review(result)
    assert block["result"] == "fail_open"
    assert block["reason"] == "reviewer returned no verdict line"
    assert block["reviewer_healthy"] is True
    assert "verdict" not in block


def test_skip_files_preserves_remaining_blockers(fake_claude):
    result, _calls = fake_claude(
        [
            "important: inspect app.py",
            "VERDICT: REQUEST_CHANGES\n"
            "- [BLOCKING] generated/api.py:1 — generated bug\n"
            "- [BLOCKING] app.py:1 — remaining bug",
        ]
    )

    assert result.run is not None
    assert "generated bug" not in result.run.result
    assert "remaining bug" in result.run.result
    assert result.run.result.startswith("VERDICT: REQUEST_CHANGES\n")


def test_a_skipped_blocker_beside_a_fixed_report_approves():
    prior = frozenset({"app.py:1 — old bug"})
    kept = built._drop_skipped_findings(
        "VERDICT: REQUEST_CHANGES\n"
        "- [BLOCKING] generated/api.py:1 — generated bug\n"
        "- [BLOCKING] app.py:1 (old bug) — FIXED",
        ("generated/*",),
        prior,
    )
    assert kept.startswith("VERDICT: APPROVE\n") and "FIXED" in kept


def test_a_skipped_blocker_and_fixed_report_preserve_unparsed_severity_verdict(
    monkeypatch, tmp_path, settle_pre_review
):
    packet = {
        **PACKET,
        "anchors": [
            f"{built.rubric.PRE_REVIEW_SCOPE_HEAD}\n- [BLOCKING] x.py:3 — old bug"
        ],
    }
    unparsed = "1. [BLOCKING] y.py:9 — SQL injection"
    responses = iter(
        [
            RunOutcome(True, "important: inspect app.py", session_id="session-13"),
            RunOutcome(
                True,
                "VERDICT: REQUEST_CHANGES\n"
                "- [BLOCKING] generated/a.py:1 — generated bug\n"
                "- [BLOCKING] x.py:3 — FIXED\n" + unparsed,
            ),
        ]
    )
    monkeypatch.setattr(built, "run_agent", lambda *args, **kwargs: next(responses))
    result = built.run_builtin(
        FlowRoute.from_wire(ROUTE),
        RuntimeSettings(state_dir=tmp_path / "state"),
        tmp_path,
        packet,
        env={},
        sink=None,
        evidence_key="job-13",
        cancel=threading.Event(),
        environment="read-only checkout environment paragraph",
        append="",
        review_context=DRAFT_CONTEXT,
    )

    assert result.run is not None
    assert result.run.result.startswith("VERDICT: REQUEST_CHANGES\n")
    assert "generated bug" not in result.run.result
    assert unparsed in result.run.result
    block = settle_pre_review(result, packet)
    assert block["result"] == "verdict"
    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["blockers"] is False
    assert unparsed in block["body"]
    assert "- Resolved: [BLOCKING] x.py:3 — FIXED" in block["body"]


def test_a_skipped_blocker_does_not_hide_an_unsafe_fixed_report(
    fake_claude, settle_pre_review, monkeypatch
):
    packet = {
        **PACKET,
        "anchors": [
            f"{built.rubric.PRE_REVIEW_SCOPE_HEAD}\n- [BLOCKING] x.py:3 — old bug"
        ],
    }
    result, _calls = fake_claude(
        [
            "important: inspect app.py",
            "VERDICT: REQUEST_CHANGES\n"
            "- [BLOCKING] generated/a.py:1 — generated bug\n"
            "- [BLOCKING] x.py:3 — FIXED. But the query is still unsafe",
        ],
        packet=packet,
    )
    repaired = []
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda _ctx, blockers: (
            repaired.append(blockers)
            or prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)
        ),
    )
    block = settle_pre_review(result, packet)

    assert block["verdict"] == "REQUEST_CHANGES" and block["blockers"] is True
    assert repaired == ["- [BLOCKING] x.py:3 — FIXED. But the query is still unsafe"]


def test_scoped_round_reports_prior_findings(fake_claude):
    result, calls = fake_claude(
        [
            "important: old bug",
            "VERDICT: APPROVE\n- [SHOULD] app.py:1 — FIXED",
        ]
    )

    assert result.run is not None and "FIXED" in result.run.result
    prompt = calls[1]["prompt"]
    assert "Prior: app.py:1 — old bug" in prompt
    assert "FIXED, NOT FIXED, or DECLINE ACCEPTED" in prompt
    assert "new BLOCKING findings only for lines changed" in prompt


def test_checkout_failure_runs_custom(monkeypatch, tmp_path):
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    packet = {
        **PACKET,
        "fix_route": {
            "flow": "implement",
            "full": {"provider": "claude", "model": "opus"},
        },
        "conventions": {},
        "bots": {},
    }
    session = SimpleNamespace(
        job={"job_id": "job-13"},
        packet=packet,
        abort=threading.Event(),
        sink=ListSink,
    )
    monkeypatch.setattr(prv, "clone_for", lambda *args: ("o/r", tmp_path, None))
    monkeypatch.setattr(
        prv.read_repos,
        "job_context",
        lambda *args, **kwargs: nullcontext(({}, [], None)),
    )
    monkeypatch.setattr(prv.credential_check, "preflight", lambda *args: None)
    monkeypatch.setattr(prv, "stage_review_spec", lambda *args: None)

    @contextmanager
    def failed_checkout(*args, **kwargs):
        raise prv.CheckoutFailed("fetch", "missing head")
        yield

    monkeypatch.setattr(prv, "head_checkout", failed_checkout)

    def custom(*args, **kwargs):
        return RunOutcome(True, "VERDICT: APPROVE")

    monkeypatch.setattr(prv, "make_reviewer", lambda *args, **kwargs: custom)

    def compute(*args, **kwargs):
        assert kwargs["review"] is custom
        assert kwargs["prepared_review"] is None
        return {"result": "verdict", "verdict": "APPROVE"}

    monkeypatch.setattr(prv, "compute_pre_review", compute)
    monkeypatch.setattr(prv, "_provider_cli_version", lambda *args: "claude test")

    outcome = prv.make_pre_review_executor(SimpleNamespace(), settings)(session)

    engine = outcome.detail["pre_review"]["engine"]
    assert engine["path"] == "custom"
    assert engine["reason"] == "review checkout failed: fetch: missing head"


@pytest.mark.parametrize(
    "verdict",
    [
        "VERDICT: APPROVE",
        "VERDICT: REQUEST_CHANGES\n- [BLOCKING] generated/api.py:1 — generated bug",
    ],
)
def test_truncated_turn2_context_is_partial(
    fake_claude, monkeypatch, tmp_path, verdict
):
    packet = {**PACKET, "anchors": ["=== SPEC ===\n" + "x" * 20_000]}
    result, _calls = fake_claude(
        ["important: inspect app.py", verdict],
        packet=packet,
        review_input_safety_margin_chars=1_047_000,
    )
    assert result.run is not None and result.truncated
    monkeypatch.setattr(prv.rd, "pr_head_sha", lambda *args, **kwargs: SHA)
    repair = prv.RepairContext(
        repo="o/r",
        pr=13,
        branch="feat/issue-13",
        repo_dir=tmp_path,
        env={},
        settings=RuntimeSettings(state_dir=tmp_path / "state"),
        route=FlowRoute.from_wire(
            {
                "flow": "implement",
                "full": {"provider": "claude", "model": "opus"},
            }
        ),
        conventions=prv.Conventions(),
        coder_bot="autop-coder[bot]",
    )

    block = prv.compute_pre_review(
        packet,
        "o/r",
        review=lambda *args, **kwargs: pytest.fail("custom reviewer ran"),
        repair=repair,
        env={},
        prepared_review=(result.run, result.truncated),
    )

    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["blockers"] is False
    assert block["coverage"] == {
        "partial": True,
        "reason": "built-in verdict context truncated",
    }
    assert block["invocations"] == 1


def test_executor_preserves_truncated_session_coverage(executor_harness, monkeypatch):
    monkeypatch.setattr(
        built,
        "run_builtin",
        lambda *args, **kwargs: built.BuiltinResult(
            run=RunOutcome(True, "VERDICT: APPROVE"), truncated=True
        ),
    )
    monkeypatch.setattr(
        built,
        "run_codex_builtin",
        lambda *args, **kwargs: pytest.fail("Codex built-in ran"),
    )

    outcome, custom_calls = executor_harness(ROUTE)

    block = outcome.detail["pre_review"]
    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["coverage"] == {
        "partial": True,
        "reason": "built-in verdict context truncated",
    }
    assert block["invocations"] == 1
    assert block["engine"]["path"] == "session"
    assert custom_calls == []


def test_executor_codex_two_run_passes_findings_to_custom_review(
    executor_harness, monkeypatch
):
    monkeypatch.setattr(
        built,
        "run_codex_builtin",
        lambda *args, **kwargs: built.BuiltinResult(
            findings="important: inspect app.py"
        ),
    )

    outcome, custom_calls = executor_harness(
        {
            "flow": "pre_review",
            "full": {
                "provider": "codex",
                "model": "gpt-test",
                "effort": "medium",
            },
        }
    )

    engine = outcome.detail["pre_review"]["engine"]
    assert engine == {
        "path": "two_run",
        "effort": "medium",
        "native": "medium",
        "cli_version": "codex test",
        "reason": "",
    }
    assert len(custom_calls) == 1
    assert custom_calls[0]["provider"] == "codex"
    assert custom_calls[0]["kind"] == "pre_review"
    assert (
        "=== BUILT-IN REVIEW FINDINGS ===\nimportant: inspect app.py"
        in custom_calls[0]["text"]
    )


def test_executor_claude_resume_failure_uses_two_run(executor_harness, monkeypatch):
    outcomes = iter(
        (
            RunOutcome(True, "important: inspect app.py", session_id="session-13"),
            RunOutcome(
                False,
                "resume failed",
                subtype="error_during_execution",
                terminal_reason="resume failed",
            ),
        )
    )
    monkeypatch.setattr(built, "run_agent", lambda *args, **kwargs: next(outcomes))

    outcome, custom_calls = executor_harness(ROUTE)

    engine = outcome.detail["pre_review"]["engine"]
    assert engine["path"] == "two_run"
    assert engine["reason"].startswith("built-in verdict turn failed:")
    assert len(custom_calls) == 1
    assert "important: inspect app.py" in custom_calls[0]["text"]


def test_executor_builtin_timeout_uses_custom_with_reason(
    executor_harness, monkeypatch
):
    monkeypatch.setattr(
        built,
        "run_agent",
        lambda *args, **kwargs: RunOutcome(
            False,
            "built-in timed out",
            subtype="timeout",
            terminal_reason="built-in timed out",
        ),
    )

    outcome, custom_calls = executor_harness(
        {
            "flow": "pre_review",
            "full": {
                "provider": "codex",
                "model": "gpt-test",
                "effort": "high",
            },
        }
    )

    engine = outcome.detail["pre_review"]["engine"]
    assert engine["path"] == "custom"
    assert engine["reason"].startswith("built-in turn 1 failed:")
    assert len(custom_calls) == 1
    assert custom_calls[0]["provider"] == "codex"


@pytest.mark.parametrize("effort,native", [("medium", "medium"), ("max", "xhigh")])
def test_codex_two_run_argv_and_findings_anchor(
    tmp_path, monkeypatch, executor_harness, effort, native
):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    log = tmp_path / "codex.json"
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        + """
import argparse, json, os, pathlib, sys, tomllib

# Codex 0.174.0 review grammar: reject exec-only flags before emitting findings.
parser = argparse.ArgumentParser(allow_abbrev=False)
review = parser.add_subparsers(dest="command", required=True).add_parser(
    "review", allow_abbrev=False
)
review.add_argument("--base", required=True)
review.add_argument("-c", "--config", action="append", default=[])
args = parser.parse_args()
config = {}
for override in args.config:
    config.update(tomllib.loads(override))
assert config["sandbox_mode"] == "read-only"
assert config["approval_policy"] == "never"
assert config["allow_login_shell"] is False
assert config["features"]["shell_snapshot"] is False
pathlib.Path(os.environ["FAKE_CODEX_LOG"]).write_text(json.dumps({
    "argv": sys.argv[1:], "config": config, "cwd": os.getcwd()
}))
print("important: inspect app.py")
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_CODEX_LOG": str(log),
    }
    monkeypatch.setattr(
        runtime.toolchain, "provision", lambda settings, cwd, env, sink=None: env
    )
    route = FlowRoute.from_wire(
        {
            "flow": "pre_review",
            "full": {
                "provider": "codex",
                "model": "gpt-test",
                "effort": effort,
                "max_turns": 12,
                "extra_args": [
                    "-c",
                    'sandbox_mode="workspace-write"',
                    "-c",
                    'approval_policy="on-request"',
                    "-c",
                    "allow_login_shell=true",
                    "-c",
                    "features.shell_snapshot=true",
                ],
            },
        }
    )
    result = built.run_codex_builtin(
        route,
        RuntimeSettings(state_dir=tmp_path / "state", job_timeout_seconds=30),
        repo,
        PACKET,
        env=env,
        sink=None,
        evidence_key="job-14",
        cancel=threading.Event(),
    )

    assert result.reason == ""
    assert result.findings == "important: inspect app.py"
    call = json.loads(log.read_text())
    argv = call["argv"]
    assert argv[:3] == ["review", "--base", "origin/epic/101-pre-review-builtin"]
    assert call["cwd"] == str(repo)
    assert call["config"]["model"] == "gpt-test"
    assert call["config"]["model_reasoning_effort"] == native
    chunks, _oversized, why = prv._pre_review_chunks(
        PACKET,
        DRAFT_CONTEXT,
        10_000,
        builtin_findings=result.findings,
    )
    assert why == "" and chunks
    assert all(
        "=== BUILT-IN REVIEW FINDINGS ===\nimportant: inspect app.py" in chunk.context
        for chunk in chunks
    )

    # Keep the actual CLI boundary in the executor acceptance path too: an
    # argument rejection must not masquerade as a successful two-run review.
    monkeypatch.setattr(
        prv.read_repos,
        "job_context",
        lambda *args, **kwargs: nullcontext((env, [], None)),
    )
    outcome, custom_calls = executor_harness(
        {
            "flow": "pre_review",
            "full": {"provider": "codex", "model": "gpt-test", "effort": effort},
        }
    )
    engine = outcome.detail["pre_review"]["engine"]
    assert engine["path"] == "two_run"
    assert engine["reason"] == ("max clamped to xhigh" if effort == "max" else "")
    assert engine["effort"] == effort and engine["native"] == native
    assert len(custom_calls) == 1
    assert (
        "=== BUILT-IN REVIEW FINDINGS ===\nimportant: inspect app.py"
        in custom_calls[0]["text"]
    )


def test_claude_without_session_takes_two_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        built,
        "run_agent",
        lambda *args, **kwargs: RunOutcome(True, "important: inspect app.py"),
    )

    result = built.run_builtin(
        FlowRoute.from_wire(ROUTE),
        RuntimeSettings(state_dir=tmp_path / "state"),
        tmp_path,
        PACKET,
        env={},
        sink=None,
        evidence_key="job-14",
        cancel=threading.Event(),
        environment="read-only checkout",
        append="",
        review_context=DRAFT_CONTEXT,
    )

    assert result.run is None
    assert result.findings == "important: inspect app.py"
    assert result.reason == "built-in turn 1 returned no session"


def test_run1_failure_runs_custom(monkeypatch, tmp_path):
    monkeypatch.setattr(
        built,
        "run_agent",
        lambda *args, **kwargs: RunOutcome(
            False, "provider failed", subtype="error_during_execution"
        ),
    )
    route = FlowRoute.from_wire(
        {"flow": "pre_review", "full": {"provider": "codex", "effort": "high"}}
    )

    result = built.run_codex_builtin(
        route,
        RuntimeSettings(state_dir=tmp_path / "state"),
        tmp_path,
        PACKET,
        env={},
        sink=None,
        evidence_key="job-14",
        cancel=threading.Event(),
    )

    assert result.run is None and result.findings == ""
    assert result.reason.startswith("built-in turn 1 failed:")


@pytest.mark.parametrize(
    ("primary", "fallback", "expected_path", "expected_reason", "custom_provider"),
    [
        ("codex", "claude", "session", "", None),
        ("claude", "codex", "two_run", "", "codex"),
        (
            "claude",
            "gemini",
            "custom",
            "built-in review unsupported by gemini",
            "gemini",
        ),
    ],
)
@pytest.mark.parametrize("legacy_cheap", [False, True])
def test_executor_exhaustion_rechooses_engine_for_fallback_runtime(
    executor_harness,
    monkeypatch,
    primary,
    fallback,
    expected_path,
    expected_reason,
    custom_provider,
    legacy_cheap,
):
    invoked = []

    def result_for(provider, route):
        invoked.append((provider, route.full.model))
        if route.full.model == "primary":
            return built.BuiltinResult(
                run=RunOutcome(
                    False,
                    "",
                    subtype="error_during_execution",
                    terminal_reason="rate limit exceeded",
                )
            )
        if provider == "claude":
            return built.BuiltinResult(run=RunOutcome(True, "VERDICT: APPROVE"))
        return built.BuiltinResult(findings="important: inspect app.py")

    monkeypatch.setattr(
        built,
        "run_builtin",
        lambda route, *args, **kwargs: result_for("claude", route),
    )
    monkeypatch.setattr(
        built,
        "run_codex_builtin",
        lambda route, *args, **kwargs: result_for("codex", route),
    )
    route = {
        "flow": "pre_review",
        "full": {
            "provider": primary,
            "model": "primary",
            "effort": "high",
        },
        "fallbacks": [
            {
                "provider": fallback,
                "model": "fallback",
                "effort": "high",
            }
        ],
    }

    if legacy_cheap:
        route["cheap"] = {"provider": primary, "model": "cheap", "effort": "low"}

    outcome, custom_calls = executor_harness(route)

    expected_invoked = [(primary, "primary")]
    if fallback != "gemini":
        expected_invoked.append((fallback, "fallback"))
    assert invoked == expected_invoked
    engine = outcome.detail["pre_review"]["engine"]
    assert engine["path"] == expected_path
    assert engine["effort"] == "high"
    assert engine["native"] == ("ignored" if fallback == "gemini" else "high")
    assert engine["cli_version"] == f"{fallback} test"
    assert engine["reason"] == expected_reason
    assert [call["provider"] for call in custom_calls] == (
        [] if custom_provider is None else [custom_provider]
    )


def test_findings_truncated_to_input_limit():
    packet = {**PACKET, "files": ["app.py"], "skip_files": []}
    context = (
        "PR summary\n\n=== DIFF ===\n"
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    chunks, _oversized, why = prv._pre_review_chunks(
        packet, context, 500, builtin_findings="finding " * 500
    )

    assert why == "" and chunks
    assert all(prv.rcov.input_units(chunk.context) <= 500 for chunk in chunks)
    assert all("BUILT-IN REVIEW FINDINGS" in chunk.context for chunk in chunks)
    assert all(
        "findings truncated to fit the input limit" in chunk.context for chunk in chunks
    )
