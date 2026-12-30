"""`pre_review` on the runner: second-model review plus one bounded repair.

Unit tests port the core's test_pre_review.py behaviour to the new seams (the
reviewer is a callable; the core's `_worktree`/`_head_sha`/`run_flow_agent`
patches become patches of the review-worktree helpers). The end-to-end test
runs the real worker, git worktrees on a local origin, the per-job token broker
and `gh` shim, with a scripted agent CLI that both reviews and repairs.
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import stat
import subprocess
import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.credentials.env import FORGE_GIT_DIR
from autop_runner.executor import gitops, publication, publication_push
from autop_runner.executor import pre_review as prv
from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.outcome import PublicationVerification, RunOutcome
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import ListSink
from autop_runner.isolation import Isolation
from autop_runner.worker import Outcome, Worker
from tests.conftest import git_metadata
from tests.fakeplane import CREDENTIAL, FakePlane

SHA = "a" * 40
BLOCKERS = "- [BLOCKING] a.py:1 — bug (spec: FR-001)"
C = Conventions()
IMPLEMENT = {"flow": "implement", "full": {"provider": "claude", "model": "opus"}}
PRE = {
    "flow": "pre_review",
    "full": {"provider": "codex", "model": "sol", "max_turns": 8},
}


def _decline(finding: str = "[BLOCKING] a.py:1 — bug (spec: FR-001)") -> str:
    return (
        f"{C.marker}\n{C.review_complete}\n"
        "| finding | FIXED | DECLINED(reason) |\n"
        "| --- | --- | --- |\n"
        f"| {finding} | | DECLINED(Spec FR-001 permits this.) |"
    )


def _ctx(tmp_path, **over) -> prv.RepairContext:
    values = {
        "repo": "o/r",
        "pr": 12,
        "branch": "feat/issue-7",
        "repo_dir": tmp_path,
        "env": {},
        "settings": RuntimeSettings(state_dir=tmp_path / "state"),
        "route": FlowRoute.from_wire(IMPLEMENT),
        "conventions": C,
        "coder_bot": "autop-coder[bot]",
    }
    values.update(over)
    return prv.RepairContext(**values)


# ── pure classifiers (ported verbatim) ───────────────────────────────────────


def test_fix_failure_reason_classifies_runtime_causes():
    timeout = prv.fix_failure_reason(
        RunOutcome(False, "timeout", subtype="timeout", last_gate="pytest")
    )
    assert "Wall-clock timeout" in timeout
    assert "Last observed phase: pytest" in timeout
    nonzero = prv.fix_failure_reason(
        RunOutcome(
            False,
            "",
            subtype="error_during_execution",
            returncode=7,
            last_gate="ruff check",
        )
    )
    assert "nonzero exit (rc=7)" in nonzero and "while running ruff check" in nonzero
    incomplete = prv.fix_failure_reason(
        RunOutcome(
            False,
            "address_review incomplete: unpublished work remains in the review worktree",
            subtype="incomplete_review",
            completion_detail=(
                "unpublished work remains in the review worktree: "
                "tracked modification: src/unsafe.py"
            ),
        )
    )
    assert "tracked modification: src/unsafe.py" in incomplete
    assert (
        prv.fix_failure_reason(RunOutcome(True, "done", subtype="success"))
        == "no code diff was pushed by the fix run"
    )
    rejected = prv.fix_failure_reason(
        RunOutcome(
            False,
            "",
            subtype="error_during_execution",
            returncode=1,
            stderr_tail="! [rejected] feat/x -> feat/x (non-fast-forward)",
        )
    )
    assert rejected.startswith("push rejected:")


def test_fix_public_diagnostic_excludes_agent_text():
    diagnostic = prv.fix_public_diagnostic(
        RunOutcome(
            False,
            "agent final text",
            subtype="error_during_execution",
            returncode=7,
            last_gate="pytest",
            errors=("agent error text",),
            stderr_tail="agent stderr text",
        )
    )
    assert diagnostic == "subtype=error_during_execution; rc=7; gate=pytest"


def test_gate_hang_failure_reason_carries_receiver_diagnostic():
    reason = prv.fix_failure_reason(
        RunOutcome(
            False,
            "pytest gate timeout",
            subtype="gate_timeout",
            returncode=-9,
            last_gate="pytest",
            gate_elapsed_seconds=2_700,
            pytest_test="tests/test_hang.py::test_stops",
            phase_stall_seconds=2_100,
            phase_stall_output="FAILED tests/test_first.py\nsecret=ghp_abcdefghijklmnopqrstuvwxyz",
        )
    )

    assert reason.startswith(
        "Pytest gate timeout while running tests/test_hang.py::test_stops"
    )
    assert "silent for 2100s" in reason
    assert "ghp_" not in reason
    public = prv.fix_public_diagnostic(
        RunOutcome(
            False,
            "pytest gate timeout",
            subtype="gate_timeout",
            returncode=-9,
            last_gate="pytest",
            pytest_test="tests/test_hang.py::test_stops",
        )
    )
    assert "diagnostic=Pytest gate timeout while running tests/test_hang.py" in public


@pytest.mark.parametrize("subtype", ["gate_timeout", "phase_stall"])
def test_gate_hang_diagnostic_is_delivered_to_the_retry_prompt(
    seams, tmp_path, subtype
):
    hung = RunOutcome(
        False,
        "gate stopped",
        subtype=subtype,
        returncode=-9,
        last_gate="pytest",
        pytest_test="tests/test_hang.py::test_stops",
        phase_stall_seconds=300,
        phase_stall_output="tests/test_hang.py::test_stops",
    )
    fixed_sha = "c" * 40
    seams["outcomes"] = [
        hung,
        RunOutcome(
            True,
            "fixed",
            subtype="success",
            pushed=True,
            pushed_sha=fixed_sha,
        ),
    ]
    seams["heads"] = [SHA, SHA, fixed_sha]
    seams["snapshots"] = [(SHA, {})]

    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    assert outcome.ok and outcome.pushed_sha == fixed_sha
    assert len(seams["runs"]) == 2
    retry_prompt = seams["runs"][1][0][2]
    assert "Previous gate diagnostic:" in retry_prompt
    assert "tests/test_hang.py::test_stops" in retry_prompt
    assert "Last output: tests/test_hang.py::test_stops" in retry_prompt
    assert BLOCKERS in retry_prompt


def test_outcome_contract_names_the_autop_markers():
    text = prv.fix_outcome_contract(C, 12, "o/r", "feat/x")
    assert f"first line must be exactly `{C.marker}`" in text
    assert f"second line exactly `{C.review_complete}`" in text
    assert "gh pr comment 12 --repo o/r" in text
    assert "autopilot" not in text


# ── the repair run (core seams) ──────────────────────────────────────────────


@pytest.fixture
def seams(monkeypatch, tmp_path):
    git_metadata(tmp_path / ".git")
    state = {"runs": [], "snapshots": [], "heads": [SHA, SHA]}
    wt = gitops.WorktreePath(tmp_path)
    monkeypatch.setattr(rw, "review_worktree", lambda *a, **k: (wt, None))
    monkeypatch.setattr(rw, "reset_review_worktree", lambda *a, **k: None)
    monkeypatch.setattr(rw, "freshen_for_job", lambda wt, *a, **k: wt)
    monkeypatch.setattr(rw, "incomplete_review_outcome", lambda o, *a, **k: o)
    monkeypatch.setattr(rw, "verified_pushed_pr_sha", lambda *a, **k: "")
    monkeypatch.setattr(
        gitops,
        "head_sha",
        lambda *a, **k: state["heads"].pop(0) if state["heads"] else SHA,
    )
    monkeypatch.setattr(
        rw,
        "review_completion_snapshot",
        lambda *a, **k: state["snapshots"].pop(0) if state["snapshots"] else None,
    )

    def run(*args, **kwargs):
        state["runs"].append((args, kwargs))
        return state["outcomes"].pop(0)

    monkeypatch.setattr(prv, "run_flow_agent", run)
    monkeypatch.setattr(prv, "run_agent", run)
    # These cases exercise result classification over a synthetic two-value
    # head fixture; the runner's own push (b4c1b5d) has its own cases below,
    # which record its calls here instead.
    state["publications"] = []
    monkeypatch.setattr(
        publication_push,
        "publish_changed_run",
        lambda *a, **k: state["publications"].append((a, k)) or state.get("proof"),
    )
    return state


def test_a_new_all_declined_coder_table_is_an_accepted_repair(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "declined", subtype="success")]
    seams["snapshots"] = [(SHA, {}), (SHA, {"new": _decline()})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok is True and outcome.declined is True


def test_a_decline_table_already_there_before_the_run_does_not_count(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "done", subtype="success")]
    seams["snapshots"] = [(SHA, {"old": _decline()}), (SHA, {"old": _decline()})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok is False
    assert (
        outcome.reason == "no code diff or complete decline rationale from the fix run"
    )


@pytest.mark.parametrize(
    ("run_outcome", "expected"),
    [
        (
            RunOutcome(False, "", subtype="error_max_turns"),
            "fix run reported error_max_turns",
        ),
        (
            RunOutcome(
                False,
                "",
                subtype="error_max_turns",
                pushed=True,
                errors=("git push rejected",),
            ),
            "push rejected:",
        ),
    ],
)
def test_an_exhausted_decline_requires_an_unchanged_head(
    seams, tmp_path, run_outcome, expected
):
    seams["outcomes"] = [run_outcome]
    seams["heads"] = [SHA, "b" * 40]
    seams["snapshots"] = [(SHA, {}), (SHA, {"new": _decline()})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok is False and outcome.declined is False
    assert outcome.reason.startswith(expected)


def test_a_partial_decline_gets_exactly_one_continuation_turn(seams, tmp_path):
    partial = (
        f"{C.marker}\n{C.review_complete}\n"
        "| finding | FIXED | DECLINED(reason) |\n| --- | --- | --- |\n"
        "| [BLOCKING] other.py:2 — not forwarded | | DECLINED(x) |"
    )
    seams["outcomes"] = [
        RunOutcome(True, "done", subtype="success"),
        RunOutcome(True, "declined", subtype="success"),
    ]
    seams["snapshots"] = [
        (SHA, {}),
        (SHA, {"p": partial}),
        (SHA, {"p": partial, "full": _decline()}),
    ]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok and outcome.declined
    assert len(seams["runs"]) == 2
    continuation = seams["runs"][1]
    assert continuation[1]["max_turns"] == 1
    assert "ONE final continuation turn" in continuation[0][1]


def test_the_continuation_prompt_carries_the_conflict_note(seams, tmp_path):
    wt = gitops.WorktreePath(tmp_path)
    wt.freshness, wt.base = "conflict", "epic/x"
    seams["outcomes"] = [RunOutcome(True, "fixed", subtype="success")]

    prv.fix_continuation(_ctx(tmp_path), BLOCKERS, "the repair was incomplete", wt)

    prompt = seams["runs"][0][0][1]
    assert "`feat/issue-7` is behind its base `epic/x`" in prompt
    assert "Before anything else: merge `epic/x` into `feat/issue-7`" in prompt
    assert BLOCKERS in prompt


def test_the_continuation_refuses_a_runtime_without_a_turn_limit(seams, tmp_path):
    route = FlowRoute.from_wire(
        {"flow": "implement", "full": {"provider": "codex", "model": "terra"}}
    )
    outcome = prv.fix_continuation(
        _ctx(tmp_path, route=route), BLOCKERS, "why", tmp_path
    )
    assert outcome.subtype == "spawn_failed"
    assert "cannot enforce a one-turn continuation" in outcome.result
    assert seams["runs"] == []


def test_a_continuation_refused_for_want_of_a_login_is_a_provider_auth_fault(
    seams, tmp_path
):
    # Spec 029 FR-011: the one-turn continuation calls `run_agent` directly.
    seams["outcomes"] = [
        RunOutcome(False, "", subtype="error_during_execution", stderr_tail="401")
    ]
    outcome = prv.fix_continuation(_ctx(tmp_path), BLOCKERS, "why", tmp_path)
    assert outcome.subtype == "provider_auth_fault" and outcome.provider == "claude"
    assert outcome.terminal_reason == "401"


def test_a_repair_login_fault_reaches_the_report_for_its_re_probe(
    reads, tmp_path, monkeypatch
):
    # Spec 029 FR-013: the repair's fault travels at `pre_review.fix.run`
    # (plan §US3.4), where the worker finds the runtime to probe again.
    from autop_runner.executor.provider_auth import fault_runtime

    # Constitution IV: the repair's result may echo its prompt or transcript.
    echoed = "ECHOED PROMPT: fix these blockers in /work/secret.py"
    fault = RunOutcome(
        False,
        echoed,
        subtype="provider_auth_fault",
        provider="claude",
        terminal_reason="stderr: 401 Unauthorized",
    )
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda ctx, blockers: prv.PreReviewFixOutcome(False, "refused", run=fault),
    )
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(True, "VERDICT: REQUEST_CHANGES\n" + BLOCKERS),
    )
    assert block["fix"]["run"]["subtype"] == "provider_auth_fault"
    assert fault_runtime({"pre_review": block}) == "claude"
    # FR-012: the outer report is the fault, unhealthy and verdict-free.
    assert block["result"] == "provider_auth_fault"
    assert block["reviewer_healthy"] is False
    assert "verdict" not in block and "body" not in block
    assert block["reason"] == (
        "pre-review repair login refused (claude): stderr: 401 Unauthorized"
    )
    assert block["run"]["subtype"] == "provider_auth_fault"
    assert block["run"]["provider"] == "claude" and block["run"]["result"] == ""
    assert block["fix"]["run"]["result"] == ""
    assert "ECHOED PROMPT" not in repr(block)


def test_a_verified_push_is_a_fixed_repair_with_its_pushed_head(seams, tmp_path):
    seams["outcomes"] = [
        RunOutcome(True, "fixed", subtype="success", pushed=True, pushed_sha="c" * 40)
    ]
    seams["heads"] = [SHA, "c" * 40]
    seams["snapshots"] = [(SHA, {})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok and not outcome.declined and outcome.pushed_sha == "c" * 40
    prompt = seams["runs"][0][0][2]
    assert "Address EXACTLY these" in prompt and BLOCKERS in prompt


def test_a_conflicting_base_is_named_in_the_repair_prompt(seams, tmp_path, monkeypatch):
    def conflict(wt, *args, **kwargs):
        wt.freshness, wt.base = "conflict", "epic/x"
        return wt

    monkeypatch.setattr(rw, "freshen_for_job", conflict)
    seams["outcomes"] = [RunOutcome(True, "fixed", subtype="success")]

    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    prompt = seams["runs"][0][0][2]
    assert "`feat/issue-7` is behind its base `epic/x`" in prompt
    assert "Before anything else: merge `epic/x` into `feat/issue-7`" in prompt
    assert BLOCKERS in prompt
    assert f"first line must be exactly `{C.marker}`" in prompt


@pytest.mark.parametrize("freshness", ["fresh", "merged", "skipped"])
def test_the_repair_prompt_is_unchanged_without_a_conflict(
    seams, tmp_path, monkeypatch, freshness
):
    seams["outcomes"] = [
        RunOutcome(True, "fixed", subtype="success"),
        RunOutcome(True, "fixed", subtype="success"),
    ]
    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    todays_prompt = seams["runs"][0][0][2]

    def freshen(wt, *args, **kwargs):
        wt.freshness = freshness
        return wt

    monkeypatch.setattr(rw, "freshen_for_job", freshen)
    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    assert seams["runs"][1][0][2] == todays_prompt


def test_the_conflict_note_names_the_recorded_base(seams, tmp_path, monkeypatch):
    def conflict(wt, *args, **kwargs):
        wt.freshness, wt.base = "conflict", "epic/x"
        return wt

    monkeypatch.setattr(rw, "freshen_for_job", conflict)
    monkeypatch.setattr(
        gitops,
        "base_branch",
        lambda *args, **kwargs: pytest.fail("recorded base must avoid default lookup"),
    )
    seams["outcomes"] = [RunOutcome(True, "fixed", subtype="success")]

    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    prompt = seams["runs"][0][0][2]
    assert "`epic/x`" in prompt
    assert "`main`" not in prompt


def test_a_pushed_repair_in_the_conflict_state_is_classified_as_today(
    seams, tmp_path, monkeypatch
):
    pushed_sha = "c" * 40
    seams["outcomes"] = [
        RunOutcome(
            True, "fixed", subtype="success", pushed=True, pushed_sha=pushed_sha
        ),
        RunOutcome(
            True, "fixed", subtype="success", pushed=True, pushed_sha=pushed_sha
        ),
    ]
    seams["heads"] = [SHA, pushed_sha, SHA, pushed_sha]
    today = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    def conflict(wt, *args, **kwargs):
        wt.freshness, wt.base = "conflict", "epic/x"
        return wt

    monkeypatch.setattr(rw, "freshen_for_job", conflict)
    conflicted = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)

    assert conflicted == today
    assert conflicted.ok and not conflicted.declined
    assert conflicted.pushed_sha == pushed_sha


def test_the_repair_uses_the_implement_route(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "x", subtype="success")]
    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    route = seams["runs"][0][0][0]
    assert route.flow == "implement" and route.full.provider == "claude"


SPEC = {"files": {"spec.md": "# Spec\nFR-001 pinned\n"}, "story": 1}


def test_the_repair_stages_the_packets_pinned_spec(seams, tmp_path):
    """Protocol 13 (atc#54, C39): the review reset cleans any leftover
    `.autop/spec/`, so the repair stages the packet's pin and says where."""
    seams["outcomes"] = [RunOutcome(True, "x", subtype="success")]
    prv.pre_review_fix(_ctx(tmp_path, spec=SPEC), BLOCKERS)
    staged = tmp_path / ".autop" / "spec" / "spec.md"
    assert staged.read_text() == "# Spec\nFR-001 pinned\n"
    prompt = seams["runs"][0][0][2]
    assert "staged under `.autop/spec/`" in prompt
    assert "never fetch the control repository" in prompt


def test_an_unpinned_repair_gets_no_spec_note(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "x", subtype="success")]
    prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert "staged under `.autop/spec/`" not in seams["runs"][0][0][2]
    assert not (tmp_path / ".autop" / "spec").exists()


def test_an_unstageable_spec_fails_the_repair_before_any_agent(seams, tmp_path):
    bad = {"files": {"spec.md": "x", "extra.md": "undeclared"}}
    outcome = prv.pre_review_fix(_ctx(tmp_path, spec=bad), BLOCKERS)
    assert outcome.ok is False and seams["runs"] == []
    assert outcome.reason == "spec files contain undeclared inputs"
    assert outcome.public_diagnostic == "pinned spec staging failed"


def test_a_missing_clone_fails_the_repair(tmp_path):
    outcome = prv.pre_review_fix(_ctx(tmp_path, repo_dir=tmp_path / "nope"), BLOCKERS)
    assert outcome == prv.PreReviewFixOutcome(False, "pre-review worktree unavailable")


def test_a_worktree_reset_failure_is_a_failed_repair(monkeypatch, tmp_path):
    monkeypatch.setattr(rw, "review_worktree", lambda *a, **k: (tmp_path, None))
    monkeypatch.setattr(rw, "reset_review_worktree", lambda *a, **k: "reset failed")
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert not outcome.ok
    assert outcome.public_diagnostic == "review worktree preparation failed"


def test_a_typed_preflight_failure_is_the_private_reason(monkeypatch, tmp_path):
    """Core 0272b4b: the repair names the typed detail, never the object."""
    from autop_runner.executor.review_preflight import PreflightFailure

    failure = PreflightFailure("worktree_dirty", "git status --porcelain: M a.py")
    monkeypatch.setattr(rw, "review_worktree", lambda *a, **k: (tmp_path, failure))
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert not outcome.ok
    assert outcome.reason == (
        "review worktree preparation failed: git status --porcelain: M a.py"
    )
    assert outcome.public_diagnostic == "review worktree preparation failed"


# ── the runner's own push of a repair (core b4c1b5d, #421) ─────────────────


def test_a_cancelled_repair_is_never_published_by_the_runner(seams, tmp_path):
    """Core test_pre_review_fix_cancelled_job_skips_receiver_publication."""
    cancel = threading.Event()
    cancel.set()
    seams["outcomes"] = [RunOutcome(False, "cancelled")]
    outcome = prv.pre_review_fix(_ctx(tmp_path, cancel=cancel), BLOCKERS)
    assert outcome.reason == "cancelled by operator"
    assert seams["publications"] == []


def test_the_runner_publishes_a_changed_repair_and_its_proof_wins(
    seams, monkeypatch, tmp_path
):
    """Core test_pre_review_fix_keeps_unpublished_proof_ahead_of_completion_checks:
    the runner pushes the repair from the pre-run head, and a proof that the
    work is still not on the remote outranks the agent's success."""
    monkeypatch.setattr(publication, "head_sha", lambda *a, **k: "b" * 40)
    seams["heads"] = [SHA, "b" * 40]
    seams["proof"] = PublicationVerification(
        "unpublished_work",
        "feat/issue-7",
        pre_run_sha=SHA,
        expected_sha="b" * 40,
        observed_sha=SHA,
        remote_branch_state="present",
        receiver_push_attempts=2,
        receiver_push_detail="attempt 2 rc=1: rejected",
    )
    seams["outcomes"] = [RunOutcome(True, "fixed", subtype="success")]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok is False
    assert "unpublished_work:" in outcome.reason
    assert "receiver_push_attempts=2" in outcome.reason
    ((args, kwargs),) = seams["publications"]
    assert args[:2] == ("o/r", "feat/issue-7")
    assert kwargs["pre_run_sha"] == SHA and kwargs["pr"] == 12


# ── the flow ─────────────────────────────────────────────────────────────────


@pytest.fixture
def reads(monkeypatch):
    state = {"context": "PR #12 in o/r\n\nt\n\n=== DIFF ===\n+x", "heads": []}
    monkeypatch.setattr(rd, "build_context", lambda *a, **k: state["context"])
    monkeypatch.setattr(
        rd,
        "pr_head_sha",
        lambda *a, **k: state["heads"].pop(0) if state["heads"] else SHA,
    )
    return state


def _flow(reads, tmp_path, review, **packet):
    base = {
        "pr": {"number": 12, "head_sha": SHA, "branch": "feat/issue-7"},
        "route": PRE,
        "anchors": ["=== SPEC ===\nthe story"],
        "files": ["x.py"],
    }
    base.update(packet)
    return prv.compute_pre_review(
        base, "o/r", review=review, repair=_ctx(tmp_path), env={}
    )


def test_switch_off_reports_disabled_on_runner(tmp_path):
    settings = RuntimeSettings.from_env(
        {
            "AUTOP_STATE": str(tmp_path / "state"),
            "AUTOP_PRE_REVIEW_BUILTIN": "0",
        }
    )

    record = prv._custom_engine_record(
        FlowRoute.from_wire(
            {
                "flow": "pre_review",
                "full": {"provider": "claude", "model": "m", "effort": "high"},
            }
        ),
        settings,
    )

    assert RuntimeSettings.from_env({}).pre_review_builtin is True
    assert settings.pre_review_builtin is False
    assert record["path"] == "custom"
    assert record["reason"] == "disabled on runner"


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("result", ["version", "nonzero", "timeout", "missing"])
def test_provider_version_uses_agent_account(monkeypatch, tmp_path, provider, result):
    boundary = Isolation("separate", agent_uid=1001, gid=20)
    executable = tmp_path / provider
    executable.touch()
    executable.chmod(0o755)
    binary = str(executable)
    settings = RuntimeSettings(
        state_dir=tmp_path / "state",
        claude_bin=binary,
        provider_bins={provider: binary},
        isolation=boundary,
        job_timeout_seconds=5,
    )
    env = {"PATH": "/bin", "HOME": "/agent"}
    waits, signals = [], []

    def communicate(timeout=None):
        waits.append(timeout)
        if result == "timeout" and timeout is not None:
            raise subprocess.TimeoutExpired([binary, "--version"], timeout)
        return " provider 1.0 \nextra line\n", ""

    proc = SimpleNamespace(
        pid=4242,
        returncode=1 if result == "nonzero" else 0,
        communicate=communicate,
    )

    def popen(argv, **kwargs):
        assert argv == [binary, "--version"]
        assert kwargs == {
            "env": env,
            "cwd": tmp_path,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "user": 1001,
            "group": 20,
            "extra_groups": [20, 0],
            "umask": 0o002,
        }
        if result == "missing":
            raise FileNotFoundError(binary)
        return proc

    def signal_process(self, pid, sig):
        assert self == boundary
        signals.append((pid, sig))

    monkeypatch.setattr(prv.subprocess, "Popen", popen)
    monkeypatch.setattr(Isolation, "signal_process", signal_process)

    version = prv._provider_cli_version(
        provider, settings, {**env, FORGE_GIT_DIR: "/plane.git"}, tmp_path
    )

    assert version == ("provider 1.0" if result == "version" else "")
    assert waits == (
        [] if result == "missing" else [5, None] if result == "timeout" else [5]
    )
    assert signals == ([(4242, signal.SIGKILL)] if result == "timeout" else [])


@pytest.mark.parametrize(
    ("provider", "native", "reason"),
    [
        ("claude", "max", ""),
        ("codex", "xhigh", "max clamped to xhigh"),
        ("gemini", "ignored", "effort unsupported by provider"),
    ],
)
@pytest.mark.parametrize(
    "stage", ["clone", "read_repo", "credential", "fenced", "busy"]
)
def test_pre_review_early_exit_has_engine_without_provider(
    monkeypatch, tmp_path, provider, native, reason, stage
):
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    packet = {
        "route": {
            "flow": "pre_review",
            "full": {"provider": provider, "model": "m", "effort": "max"},
        },
        "fix_route": IMPLEMENT,
        "pr": {"number": 12, "head_sha": SHA, "branch": "feat/issue-7"},
    }
    session = SimpleNamespace(
        job={"job_id": "pre-review"},
        packet=packet,
        abort=threading.Event(),
        sink=ListSink,
    )
    detail = {
        "clone": {"reason": "no clone"},
        "read_repo": {
            "note": "read repository unavailable",
            "setup": "read_repo_checkout",
        },
        "credential": {
            "note": "credential_invalid: refused",
            **prv.credential_check.facts("credential_invalid", "refused"),
        },
        "fenced": {"reason": "lease lost"},
        "busy": {"reason": "worktree busy"},
    }[stage]
    expected = Outcome(
        "failed" if stage in {"read_repo", "credential"} else "abandoned",
        detail,
        retryable=stage == "read_repo",
        effect_free=True,
    )
    monkeypatch.setattr(
        prv,
        "clone_for",
        lambda *a: ("o/r", tmp_path, expected if stage == "clone" else None),
    )
    monkeypatch.setattr(
        prv.read_repos,
        "job_context",
        lambda *a, **k: nullcontext(
            (None, [], expected) if stage == "read_repo" else ({}, [], None)
        ),
    )
    monkeypatch.setattr(
        prv.credential_check,
        "preflight_repo_credential",
        lambda *a: prv.credential_check.Preflight(
            "credential_invalid"
            if stage == "credential"
            else "fenced"
            if stage == "fenced"
            else "ok",
            "refused",
        ),
    )

    def unexpected(*a, **k):
        pytest.fail("refused pre-review must not invoke a provider")

    def busy(*a, **k):
        raise gitops.WorktreeBusyError("worktree busy")

    monkeypatch.setattr(prv, "_provider_cli_version", unexpected)
    monkeypatch.setattr(
        prv,
        "make_reviewer",
        (lambda *a, **k: unexpected) if stage == "busy" else unexpected,
    )
    monkeypatch.setattr(
        prv, "compute_pre_review", busy if stage == "busy" else unexpected
    )
    monkeypatch.setattr(prv, "head_checkout", lambda *a, **k: nullcontext(None))

    outcome = prv.make_pre_review_executor(None, settings)(session)

    assert outcome == Outcome(
        expected.state,
        {
            **detail,
            "pre_review": {
                "engine": {
                    "path": "custom",
                    "effort": "max",
                    "native": native,
                    "cli_version": "",
                    "reason": reason,
                }
            },
        },
        retryable=expected.retryable,
        effect_free=expected.effect_free,
    )


def _diff(path: str, body: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{body}\n"


def _context(diff: str) -> str:
    return f"PR #12 in o/r\n\ntitle\n\n=== DIFF ===\n{diff}"


def test_skip_files_are_excluded_before_pre_review(reads, tmp_path):
    generated = "gen/service.pb.go"
    reads["context"] = _context(
        _diff("app.py", "+small") + _diff(generated, "+" + "g" * 220_000)
    )
    seen = []

    block = _flow(
        reads,
        tmp_path,
        lambda context, kind: (
            seen.append(context) or RunOutcome(True, "VERDICT: APPROVE")
        ),
        files=["app.py", generated],
        skip_files=["**/*.pb.go"],
    )

    assert block["result"] == "verdict" and "unreviewed_oversized" not in block
    assert len(seen) == 1 and "FILES EXCLUDED FROM REVIEW" in seen[0]
    assert f"- {generated}" in seen[0]
    assert "g" * 1_000 not in seen[0]


def test_every_skipped_file_refuses_without_a_provider_call(reads, tmp_path):
    reads["context"] = _context(_diff("generated.json", "+{}"))

    block = _flow(
        reads,
        tmp_path,
        lambda context, kind: pytest.fail("reviewed an all-excluded diff"),
        files=["generated.json"],
        skip_files=["*.json"],
    )

    assert block["result"] == "fail_open" and block["reason"] == rd.ALL_FILES_EXCLUDED


def test_pre_review_reports_an_oversized_file_and_reviews_the_rest(reads, tmp_path):
    oversized = "gen/admin.pb.go"
    reads["context"] = _context(
        _diff("app.py", "+" + "a" * 110_000)
        + _diff("worker.py", "+" + "w" * 110_000)
        + _diff(oversized, "+" + "o" * 220_000)
    )
    seen = []

    block = _flow(
        reads,
        tmp_path,
        lambda context, kind: (
            seen.append(context) or RunOutcome(True, "VERDICT: APPROVE")
        ),
        files=["app.py", "worker.py", oversized],
    )

    assert block["result"] == "verdict" and block["verdict"] == "APPROVE"
    assert block["unreviewed_oversized"] == [oversized]
    assert len(seen) == 2
    assert all("FILES NOT PRE-REVIEWED" in context for context in seen)
    assert all(f'- "{oversized}"' in context for context in seen)
    assert all("Judge only the shown diff" in context for context in seen)
    assert all("o" * 1_000 not in context for context in seen)
    assert any("app.py" in context for context in seen)
    assert any("worker.py" in context for context in seen)


def test_only_oversized_files_refuse_without_a_provider_call(reads, tmp_path):
    oversized = "gen/admin.pb.go"
    reads["context"] = _context(_diff(oversized, "+" + "o" * 220_000))

    block = _flow(
        reads,
        tmp_path,
        lambda context, kind: pytest.fail("reviewed an oversized-only diff"),
        files=[oversized],
    )

    assert block["result"] == "fail_open"
    assert "no reviewable file" in block["reason"] and oversized in block["reason"]


def test_oversized_annotation_still_obeys_the_input_cap(monkeypatch):
    chunks = [
        rd.ReviewChunk(
            context="x" * 240,
            diff="",
            paths=("small.py",),
            unreviewed_oversized=("big.py",),
        )
    ]
    monkeypatch.setattr(rd, "review_chunks", lambda *a, **k: (chunks, ""))

    planned, oversized, reason = prv._pre_review_chunks(
        {"files": ["small.py", "big.py"]},
        "summary\n=== DIFF ===\ndiff --git a/small.py b/small.py\n+x",
        300,
    )

    assert planned is None and oversized == ("big.py",)
    assert reason == "pre-review input exceeds the runtime-safe limit"


def test_oversized_annotation_still_obeys_the_invocation_budget(monkeypatch):
    chunks = [
        rd.ReviewChunk("one", "", ("one.py",), ("big.py",)),
        rd.ReviewChunk("two", "", ("two.py",), ("big.py",)),
    ]
    monkeypatch.setattr(rd, "review_chunks", lambda *a, **k: (chunks, ""))

    planned, oversized, reason = prv._pre_review_chunks(
        {
            "files": ["one.py", "two.py", "big.py"],
            "limits": {"max_invocations": 2},
        },
        "summary\n=== DIFF ===\ndiff --git a/one.py b/one.py\n+x",
        5_000,
    )

    assert planned is None and oversized == ("big.py",)
    assert reason == (
        "pre-review requires 4 provider invocations but the configured limit is 2"
    )


def test_pre_review_without_skips_or_oversized_files_keeps_today_input_and_report(
    reads, tmp_path
):
    reads["context"] = _context(_diff("app.py", "+small"))
    seen = []

    block = _flow(
        reads,
        tmp_path,
        lambda context, kind: (
            seen.append(context) or RunOutcome(True, "VERDICT: APPROVE")
        ),
        files=["app.py"],
    )

    assert len(seen) == 1
    assert "FILES EXCLUDED" not in seen[0] and "FILES NOT PRE-REVIEWED" not in seen[0]
    assert block == {
        "repo": "o/r",
        "pr": 12,
        "head_sha": SHA,
        "reviewer": "codex/sol",
        "reviewer_healthy": True,
        "result": "verdict",
        "verdict": "APPROVE",
        "body": "",
        "blockers": False,
        "note": "no blockers",
    }


def test_an_approval_without_blockers_is_a_verdict(reads, tmp_path):
    seen = []

    def review(context, *, kind):
        seen.append((context, kind))
        return RunOutcome(True, "VERDICT: APPROVE\n- [NIT] x.py:1 — style")

    block = _flow(reads, tmp_path, review)
    assert block["result"] == "verdict" and block["verdict"] == "APPROVE"
    assert block["note"] == "no blockers" and block["reviewer"] == "codex/sol"
    context, kind = seen[0]
    assert kind == "pre_review"
    assert context.index("=== SPEC ===") < context.index("=== DIFF ===")


SCOPE = (
    f"{prv.rubric.PRE_REVIEW_SCOPE_HEAD}\n"
    "The previous pre-review judged aaa; this review judges bbb.\n\n"
    "- [BLOCKING] atc/flows/boardsnap.py:189 — The `RefStates` query is still "
    "built in a flow. (spec: FR-004)\n"
    "- [BLOCKING] x.py:3 — missing guard (spec: FR-005)"
)
# The recap that held atc#71 on an approved head.
FIXED_REPORT = (
    "- [BLOCKING] atc/flows/boardsnap.py:189 (the `RefStates` fragments were "
    "still built in a flow) — **FIXED**. `blocker_states(client, token, refs)` "
    "now checks each ref."
)


def test_a_fixed_report_of_a_prior_blocker_starts_no_repair(
    reads, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a: pytest.fail("nothing left to repair")
    )
    md = f"VERDICT: APPROVE\n- [NIT] x.py:1 — style\n\nPrior findings:\n{FIXED_REPORT}"
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(True, md),
        anchors=["=== SPEC ===\nthe story", SCOPE],
    )
    assert block["result"] == "verdict" and block["verdict"] == "APPROVE"
    assert block["blockers"] is False and block["note"] == "no blockers"
    # The plane reads the body with its own `blocking_only`.
    assert prv.rubric.blocking_only(block["body"]) == ""
    assert "- Resolved: [BLOCKING] atc/flows/boardsnap.py:189" in block["body"]


@pytest.mark.parametrize(
    "finding",
    [
        "- [BLOCKING] x.py:3 (missing guard) — FIXED: partially; still unguarded on retry",
        "- [BLOCKING] x.py:3 (missing guard) — FIXED. But the query is still injectable",
        "- [BLOCKING] x.py:3 — FIXED: except the retry path",
        "- [BLOCKING] x.py:3 — FIXED: the retry path is not guarded",
        "- [BLOCKING] x.py:3 (partially; retry still open) — FIXED",
    ],
)
def test_a_partly_fixed_prior_blocker_is_repaired(
    reads, tmp_path, monkeypatch, finding
):
    seen = []

    def fix(_ctx, blockers):
        seen.append(blockers)
        return prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)

    monkeypatch.setattr(prv, "pre_review_fix", fix)
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(True, f"VERDICT: APPROVE\n{finding}"),
        anchors=[SCOPE],
    )
    assert seen == [finding]
    assert block["blockers"] is True


@pytest.mark.parametrize("verdict", ["APPROVE", "REQUEST_CHANGES"])
@pytest.mark.parametrize(
    "label",
    [
        "(partially)",
        "(partial)",
        "(partly fixed)",
        "(retry still open)",
        "(partially addressed)",
        "(partially resolved)",
        "(partial fix)",
        "(partly done)",
        "(only partially guarded)",
    ],
)
def test_a_partial_location_label_keeps_a_prior_blocker_open(
    reads, tmp_path, monkeypatch, verdict, label
):
    seen = []
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda _ctx, blockers: (
            seen.append(blockers) or prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)
        ),
    )
    finding = f"- [BLOCKING] x.py:3 {label} — FIXED"
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(True, f"VERDICT: {verdict}\n{finding}"),
        anchors=[SCOPE],
    )
    assert seen == [finding]
    assert block["blockers"] is True


@pytest.mark.parametrize(
    "status",
    [
        "FIXED. But the query is still unsafe",
        "FIXED. However the retry path is unguarded",
        "FIXED: two issues remain",
        "FIXED: guard doesn't cover retries",
    ],
)
def test_request_changes_keeps_a_fixed_report_with_followup_text(
    reads, tmp_path, monkeypatch, status
):
    seen = []
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda _ctx, blockers: (
            seen.append(blockers) or prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)
        ),
    )
    finding = f"- [BLOCKING] x.py:3 — {status}"
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(
            True, f"VERDICT: REQUEST_CHANGES\n{finding}"
        ),
        anchors=[SCOPE],
    )
    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["blockers"] is True and seen == [finding]


@pytest.mark.parametrize(
    "finding",
    [
        "- [BLOCKING] x.py:3 (missing guard) — FIXED",
        "- [BLOCKING] x.py:3 — FIXED: missing guard added",
        "- [BLOCKING] x.py:3 — FIXED. Only trusted callers reach it now",
        "- [BLOCKING] x.py:3 — FIXED: no remaining work",
    ],
)
def test_approve_resolves_a_complete_fixed_report(
    reads, tmp_path, monkeypatch, finding
):
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a: pytest.fail("nothing left to repair")
    )
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(True, f"VERDICT: APPROVE\n{finding}"),
        anchors=[SCOPE],
    )
    assert block["verdict"] == "APPROVE"
    assert block["blockers"] is False and block["note"] == "no blockers"


def test_unparsed_problem_prevents_resolved_recap_override(
    reads, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a: pytest.fail("unparsed lines are not repaired")
    )
    unparsed = "1. [BLOCKING] y.py:9 — SQL injection"
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(
            True, f"VERDICT: REQUEST_CHANGES\n- [BLOCKING] x.py:3 — FIXED\n{unparsed}"
        ),
        anchors=[SCOPE],
    )
    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["blockers"] is False and block["note"] == "no blockers"
    assert prv.rubric.has_unparsed_severity(block["body"])


def test_resolved_chunk_does_not_cancel_another_chunks_request_changes(
    reads, tmp_path, monkeypatch
):
    chunks = [
        rd.ReviewChunk(context=f"chunk {n}", diff="", paths=(f"{n}.py",))
        for n in (1, 2)
    ]
    monkeypatch.setattr(prv, "_pre_review_chunks", lambda *a: (chunks, (), ""))
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a: pytest.fail("unparsed lines are not repaired")
    )
    answers = [
        RunOutcome(True, "VERDICT: REQUEST_CHANGES\n- [BLOCKING] x.py:3 — FIXED"),
        RunOutcome(
            True, "VERDICT: REQUEST_CHANGES\n1. [BLOCKING] y.py:9 — SQL injection"
        ),
    ]
    block = _flow(reads, tmp_path, lambda c, kind: answers.pop(0), anchors=[SCOPE])
    assert answers == []
    assert block["verdict"] == "REQUEST_CHANGES"
    assert block["blockers"] is False and block["note"] == "no blockers"
    assert prv.rubric.has_unparsed_severity(block["body"])


def test_request_changes_with_only_a_resolved_prior_blocker_approves(
    reads, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a: pytest.fail("nothing left to repair")
    )
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(
            True, "VERDICT: REQUEST_CHANGES\n- [BLOCKING] x.py:3 — FIXED"
        ),
        anchors=[SCOPE],
    )
    assert block["verdict"] == "APPROVE"
    assert block["blockers"] is False and block["note"] == "no blockers"


def test_only_the_outstanding_prior_blocker_is_repaired(reads, tmp_path, monkeypatch):
    seen = []

    def fix(_ctx, blockers):
        seen.append(blockers)
        return prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)

    monkeypatch.setattr(prv, "pre_review_fix", fix)
    open_ = "- [BLOCKING] x.py:3 (missing guard) — NOT FIXED: still unguarded"
    block = _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(
            True,
            "VERDICT: REQUEST_CHANGES\n"
            "- [BLOCKING] atc/flows/boardsnap.py:189 — FIXED\n"
            f"{open_}",
        ),
        anchors=[SCOPE],
    )
    assert seen == [open_]
    assert block["blockers"] is True


def test_a_fixed_report_without_a_prior_finding_stays_a_blocker(
    reads, tmp_path, monkeypatch
):
    seen = []

    def fix(_ctx, blockers):
        seen.append(blockers)
        return prv.PreReviewFixOutcome(True, "", pushed_sha=SHA)

    monkeypatch.setattr(prv, "pre_review_fix", fix)
    _flow(
        reads,
        tmp_path,
        lambda context, *, kind: RunOutcome(True, f"VERDICT: APPROVE\n{FIXED_REPORT}"),
    )
    assert seen == [FIXED_REPORT]


def test_no_verdict_line_fails_open(reads, tmp_path):
    block = _flow(reads, tmp_path, lambda c, kind: RunOutcome(True, "looks fine"))
    assert block == {
        "repo": "o/r",
        "pr": 12,
        "head_sha": SHA,
        "reviewer": "codex/sol",
        "result": "fail_open",
        "reason": "reviewer returned no verdict line",
        "retryable_no_output": False,
        "reviewer_healthy": True,
    }


def test_an_empty_exhausted_reviewer_fails_open_without_spending_the_attempt(
    reads, tmp_path
):
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(False, "", subtype="error_max_turns"),
    )
    assert block["result"] == "fail_open" and block["retryable_no_output"] is True
    assert (
        "configured pre-review 8-turn cap reached before a verdict" in block["reason"]
    )


def test_reviewer_exception_fails_open_with_its_type(reads, tmp_path):
    def boom(context, *, kind):
        raise subprocess.CalledProcessError(1, "x", stderr="bad thing")

    block = _flow(reads, tmp_path, boom)
    assert block["result"] == "fail_open"
    assert block["reason"].startswith("reviewer raised CalledProcessError")


@pytest.mark.parametrize("heads", [["b" * 40], [SHA, "b" * 40]])
def test_a_moved_head_fails_open(reads, tmp_path, heads):
    reads["heads"] = heads
    block = _flow(reads, tmp_path, lambda c, kind: pytest.fail("reviewed"))
    assert block["result"] == "fail_open" and "head changed" in block["reason"]


def test_an_unreadable_diff_fails_open(reads, tmp_path):
    reads["context"] = None
    block = _flow(reads, tmp_path, lambda c, kind: pytest.fail("reviewed"))
    assert block["reason"] == "could not fetch PR diff"


def test_blockers_run_one_repair_and_report_it(reads, tmp_path, monkeypatch):
    calls = []

    def fix(ctx, blockers):
        calls.append(blockers)
        return prv.PreReviewFixOutcome(True, pushed_sha="c" * 40)

    monkeypatch.setattr(prv, "pre_review_fix", fix)
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(True, f"VERDICT: REQUEST_CHANGES\n{BLOCKERS}"),
    )
    assert calls == [BLOCKERS]
    assert block["result"] == "verdict" and block["note"] == "fix run completed"
    assert block["fix"]["pushed_sha"] == "c" * 40


def test_a_failed_repair_reports_only_receiver_owned_facts(
    reads, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda ctx, b: prv.PreReviewFixOutcome(
            False,
            "nonzero exit",
            terminal_message="agent said ghs_" + "x" * 36,
            public_diagnostic="subtype=error_during_execution; rc=1",
        ),
    )
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(True, f"VERDICT: REQUEST_CHANGES\n{BLOCKERS}"),
    )
    assert block["result"] == "fix_failed"
    assert block["fix"]["public_diagnostic"] == "subtype=error_during_execution; rc=1"
    assert "ghs_" + "x" * 36 not in json.dumps(block)


def test_a_refused_credential_in_the_repair_posts_nothing(reads, tmp_path, monkeypatch):
    """Core 0471f06 `pre_review`: a post-run `credential_invalid` keeps the
    draft and its findings; the block is not a verdict to post, and the
    plane refunds the per-head charge."""
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda ctx, b: prv.PreReviewFixOutcome(
            False,
            "fix run reported credential_invalid",
            run=RunOutcome(False, "refused", subtype="credential_invalid"),
        ),
    )
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(True, f"VERDICT: REQUEST_CHANGES\n{BLOCKERS}"),
    )
    assert block["result"] == "credential_invalid"
    assert block["fix"]["run"]["subtype"] == "credential_invalid"


# ── a clean incomplete repair is retryable (core 23baf41, #423) ──────────────


def test_fix_retry_requires_a_real_zero_returncode():
    def clean(**over):
        return RunOutcome(False, "", **{"subtype": "incomplete_review", **over})

    assert prv.fix_retryable(clean(returncode=0))
    assert not prv.fix_retryable(clean(returncode=False))
    assert not prv.fix_retryable(clean(returncode=1))
    assert not prv.fix_retryable(clean(returncode=None))
    assert not prv.fix_retryable(clean(returncode=0, subtype="error_max_turns"))


def test_a_clean_incomplete_repair_is_retryable_with_its_run_evidence(seams, tmp_path):
    seams["outcomes"] = [
        RunOutcome(
            False,
            "repair did not complete",
            subtype="incomplete_review",
            returncode=0,
            last_gate="pytest",
            stdout_tail="pytest output tail",
            dump="pre-review-fix.log",
        )
    ]
    seams["snapshots"] = [(SHA, {})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert not outcome.ok and outcome.retryable
    assert outcome.run.dump == "pre-review-fix.log"
    # Repair runs always keep a local run dump, success or not.
    assert seams["runs"][0][1]["capture_run_dump"] is True


def test_a_nonzero_repair_exit_is_not_retryable(seams, tmp_path):
    seams["outcomes"] = [
        RunOutcome(False, "gate failed", subtype="incomplete_review", returncode=1)
    ]
    seams["snapshots"] = [(SHA, {})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert not outcome.ok and not outcome.retryable


def test_the_continuation_also_keeps_its_run_dump(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "declined", subtype="success")]
    prv.fix_continuation(_ctx(tmp_path), BLOCKERS, "why", tmp_path)
    assert seams["runs"][0][1]["capture_run_dump"] is True


def test_a_plane_classified_miss_gets_a_redacted_local_dump(tmp_path):
    """A clean runtime result has no failed-run log; the incomplete
    classification must still leave a postmortem pointer, redacted."""
    secret = "ghs_" + "s" * 36
    settings = RuntimeSettings(state_dir=tmp_path / "state")
    outcome = prv.ensure_fix_dump(
        RunOutcome(
            False,
            f"repair incomplete TOKEN={secret}",
            subtype="incomplete_review",
            returncode=0,
            stderr_tail=f"stderr {secret}",
        ),
        tmp_path,
        settings,
    )
    dump = settings.runs_dir / outcome.dump
    assert dump.exists() and secret not in dump.read_text()
    assert "pre-review-fix-verification" not in outcome.result
    kept = RunOutcome(False, "x", subtype="incomplete_review", dump="kept.log")
    assert prv.ensure_fix_dump(kept, tmp_path, settings) is kept
    ok = RunOutcome(True, "done")
    assert prv.ensure_fix_dump(ok, tmp_path, settings) is ok


def test_a_retryable_repair_reports_fix_retryable(reads, tmp_path, monkeypatch):
    run = RunOutcome(False, "incomplete", subtype="incomplete_review", returncode=0)
    monkeypatch.setattr(
        prv,
        "pre_review_fix",
        lambda ctx, b: prv.PreReviewFixOutcome(
            False,
            "fix run reported incomplete_review",
            public_diagnostic="subtype=incomplete_review; rc=0",
            run=run,
            retryable=True,
        ),
    )
    block = _flow(
        reads,
        tmp_path,
        lambda c, kind: RunOutcome(True, f"VERDICT: REQUEST_CHANGES\n{BLOCKERS}"),
    )
    assert block["result"] == "fix_retryable"
    assert block["fix"]["run"]["subtype"] == "incomplete_review"
    assert block["fix"]["public_diagnostic"] == "subtype=incomplete_review; rc=0"


# ── end to end: review + repair over real git ────────────────────────────────

FAKE_AGENT = r"""#!{python}
import json, os, pathlib, subprocess, sys
if sys.argv[1:] == ["--version"]:
    print("claude test 1.0")
    raise SystemExit(0)
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
n = len(list(log.glob("prompt-*.txt")))
(log / f"prompt-{{n}}.txt").write_text(prompt)
(log / f"cwd-{{n}}.txt").write_text(os.getcwd())
def emit(evt): print(json.dumps(evt), flush=True)
emit({{"type": "system", "subtype": "init", "model": "m", "session_id": f"s-{{n}}"}})
if "A second-model pre-review" in prompt:
    pathlib.Path("a.py").write_text("fixed = True\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", "fix: pre-review blocker"], check=True)
    subprocess.run(
        [
            "git",
            "push",
            "-q",
            "origin",
            "HEAD:refs/heads/feat/issue-7",
        ],
        check=True,
    )
    emit({{"type": "system", "subtype": "vcs_state_changed", "kind": "push"}})
    emit({{"type": "result", "subtype": "success", "result": "fixed", "num_turns": 2}})
else:
    emit({{"type": "result", "subtype": "success", "num_turns": 1,
           "result": "VERDICT: REQUEST_CHANGES\n- [BLOCKING] a.py:1 — bug (spec: FR-001)"}})
"""

FAKE_GH = r"""#!{python}
import json, os, pathlib, subprocess, sys
state = pathlib.Path(os.environ["GH_STATE"])
calls = json.loads(state.read_text()) if state.exists() else []
calls.append({{"argv": sys.argv[1:], "token": os.environ.get("GH_TOKEN", "")}})
state.write_text(json.dumps(calls))
args = sys.argv[1:]
def head():
    out = subprocess.run(["git", "ls-remote", os.environ["ORIGIN"], "refs/heads/feat/issue-7"],
                         capture_output=True, text=True).stdout.split()
    return out[0] if out else ""
if args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1]
    if fields == "headRefOid":
        print(head())
    elif fields == "baseRefName":
        print("main")
    elif fields == "headRefOid,comments":
        print(json.dumps({{"headRefOid": head(), "comments": []}}))
    else:
        print("Add a\n\nCloses #7")
elif args[:2] == ["pr", "diff"]:
    sys.stdout.write("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n+bug\n")
"""


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _script(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_pre_review_outcome_has_engine_record(
    tmp_path, monkeypatch, fixture_file_transport
):
    monkeypatch.setattr(publication, "PR_INDEXING_ATTEMPTS", 1)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    (seed / "README.md").write_text("app\n")
    _git(seed, *ident, "add", "-A")
    _git(seed, *ident, "commit", "-qm", "base")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "checkout", "-qb", "feat/issue-7")
    (seed / "a.py").write_text("bug = True\n")
    _git(seed, *ident, "add", "-A")
    _git(seed, *ident, "commit", "-qm", "feat: a")
    _git(seed, "push", "-q", "origin", "feat/issue-7")
    head = _git(seed, "rev-parse", "HEAD")
    _git(origin, "update-ref", "refs/pull/12/head", head)
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = ws / "app"
    _git(ws, "clone", "-q", str(origin), str(clone))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH)
    agent = _script(tmp_path / "agent", FAKE_AGENT)
    logs = tmp_path / "logs"
    logs.mkdir()
    base_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(tmp_path / "gh.json"),
        "LOG_DIR": str(logs),
        "ORIGIN": str(origin),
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
    plane.add_job(
        kind="pre_review",
        repo={"id": 1, "full_name": "acme/app"},
        pr={"number": 12, "head_sha": head, "branch": "feat/issue-7", "base": "main"},
        route={
            "flow": "pre_review",
            "full": {"provider": "claude", "model": "sonnet", "effort": "max"},
        },
        fix_route=IMPLEMENT,
        anchors=[],
        files=["a.py"],
        conventions={},
        bots={"coder": "autop-coder[bot]"},
    )
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    worker = Worker(
        client,
        {},
        sleep=lambda _: None,
        executors={
            "pre_review": prv.make_pre_review_executor(config, settings, base_env)
        },
    )
    job = client.claim(wait_seconds=0, request_id="req-pre-0001")["job"]
    worker.execute(job)
    report = plane.terminal[job["attempt_id"]]
    assert report["action"] == "complete", report
    block = report["outcome"]["pre_review"]
    assert block["result"] == "verdict" and block["verdict"] == "REQUEST_CHANGES"
    assert block["head_sha"] == head and block["note"] == "fix run completed"
    assert block["engine"] == {
        "path": "session",
        "effort": "max",
        "native": "max",
        "cli_version": "claude test 1.0",
        "reason": "",
    }
    pushed = _git(origin, "rev-parse", "feat/issue-7")
    assert pushed != head and block["fix"]["pushed_sha"] == pushed
    # Both built-in turns share the read-only head checkout; repair is separate.
    assert "app--review-" in (logs / "cwd-0.txt").read_text()
    assert (logs / "cwd-1.txt").read_text() == (logs / "cwd-0.txt").read_text()
    assert (logs / "cwd-2.txt").read_text().endswith("app--feat-issue-7")
    calls = json.loads((tmp_path / "gh.json").read_text())
    assert calls and all(c["token"].startswith("ghs_jobtoken") for c in calls)


def test_a_retryable_partial_push_reports_its_verified_head(seams, tmp_path):
    seams["outcomes"] = [
        RunOutcome(
            False,
            "incomplete",
            subtype="incomplete_review",
            returncode=0,
            pushed=True,
            pushed_sha="c" * 40,
        )
    ]
    seams["heads"] = [SHA, "c" * 40]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.retryable and outcome.pushed_sha == "c" * 40


def test_a_reviewer_login_refusal_fails_open_as_a_provider_auth_fault(
    reads, tmp_path, monkeypatch
):
    # spec 029 US3 (S3.4): no verdict, no repair, no comment; the one line rides
    # in `reason` and the run keeps its subtype and runtime.
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a, **k: pytest.fail("no repair after a fault")
    )
    fault = RunOutcome(
        False,
        "the echoed prompt",
        subtype="provider_auth_fault",
        provider="codex",
        terminal_reason="runtime error: 401 Unauthorized",
    )
    block = _flow(reads, tmp_path, lambda c, kind: fault)
    assert block["result"] == "provider_auth_fault"
    assert block["reviewer_healthy"] is False
    assert block["reason"] == (
        "reviewer login refused (codex): runtime error: 401 Unauthorized"
    )
    assert "verdict" not in block and "fix" not in block
    assert block["run"]["subtype"] == "provider_auth_fault"
    assert block["run"]["provider"] == "codex"
    assert block["run"]["result"] == ""


def test_a_login_refusal_after_a_clean_chunk_is_still_unhealthy(
    reads, tmp_path, monkeypatch
):
    # spec 029 FR-012: the first chunk's verdict must not lend the reviewer
    # health when the second chunk's login is refused.
    chunks = [
        rd.ReviewChunk(context=f"chunk {n}", diff="", paths=(f"{n}.py",))
        for n in (1, 2)
    ]
    monkeypatch.setattr(prv, "_pre_review_chunks", lambda *a: (chunks, (), ""))
    monkeypatch.setattr(
        prv, "pre_review_fix", lambda *a, **k: pytest.fail("no repair after a fault")
    )
    fault = RunOutcome(
        False,
        "",
        subtype="provider_auth_fault",
        provider="codex",
        terminal_reason="runtime error: 401 Unauthorized",
    )
    answers = [RunOutcome(True, "VERDICT: APPROVE\n- [NIT] 1.py:1 — style"), fault]
    block = _flow(reads, tmp_path, lambda c, kind: answers.pop(0))
    assert answers == []
    assert block["result"] == "provider_auth_fault"
    assert block["reviewer_healthy"] is False
    assert "verdict" not in block and "fix" not in block


def test_repair_repository_refusal_is_not_a_retryable_runtime_failure(
    seams, tmp_path, monkeypatch
):
    from autop_runner.gitenv import UnsafeRepositoryConfig

    def refuse(*args, **kwargs):
        raise UnsafeRepositoryConfig("remote.origin.uploadpack")

    monkeypatch.setattr(prv, "run_flow_agent", refuse)
    with pytest.raises(UnsafeRepositoryConfig, match=r"remote\.origin\.uploadpack"):
        prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert seams["publications"] == []


def test_reviewer_repository_refusal_does_not_fail_open(reads, tmp_path):
    from autop_runner.gitenv import UnsafeRepositoryConfig

    def refuse(*args, **kwargs):
        raise UnsafeRepositoryConfig("remote.origin.uploadpack")

    with pytest.raises(UnsafeRepositoryConfig, match=r"remote\.origin\.uploadpack"):
        _flow(reads, tmp_path, refuse)
