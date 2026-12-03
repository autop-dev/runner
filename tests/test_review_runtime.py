"""Reviewer runtime faults on the runner (P4 part 2).

Ports the runner-side cases of the core's tests for
* 99ef7f8 (#382): test_failure_detail.py (streamed partial output),
  test_reviewers.py (Kimi input-limit preflight), test_pr_review.py /
  test_pre_review.py (turn-cap partial output, bounded and redacted);
* ed6add5 (#403): test_review_rubric.py and test_pre_review.py (the
  `DECLINE:` / `reason:` protocol);
* 3ad2da6 (#510): test_pr_review.py / test_pre_review.py (startup-fault
  classifier and its one delayed retry, the runtime-only incident excerpt).

The plane halves (the PR attachment, trust-marker neutralisation, per-head
cap, runtime health) are tested in `atc`.
"""

from __future__ import annotations

import pytest

from autop_runner.executor import pre_review as prv
from autop_runner.executor import review as rv
from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_runtime as rt
from autop_runner.executor import rubric
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.settings import RuntimeSettings
from tests.test_pre_review import PRE, C, _ctx, _flow
from tests.test_pre_review import reads as reads  # the fixture
from tests.test_pre_review import seams as seams  # the fixture
from tests.test_review import SHA, SequenceReviewer, _context, _diff, _packet
from tests.test_review import github as github  # the fixture
from tests.test_run_agent import run as run_claude

MAX_TURNS = (
    '{"is_error":true,"num_turns":9,"subtype":"error_max_turns",'
    '"errors":["Reached maximum number of turns (8)"],"type":"result"}\n'
)


def _assistant(text: str) -> str:
    return (
        '{"type":"assistant","message":{"id":"m1","usage":{},'
        '"content":[{"type":"text","text":"' + text + '"}]}}\n'
    )


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds):
        self.calls.append(seconds)


def _policy(sleeps=None, **over):
    return rt.StartupRetry(sleep=sleeps or Sleeps(), **over)


def _startup_fault(**over):
    values = {
        "ok": False,
        "result": "untrusted agent result must not become an incident",
        "subtype": "error_during_execution",
        "returncode": 1,
        "turns": 0,
        "elapsed_seconds": 1,
        "errors": ("runtime final error",),
        "stderr_tail": "runtime stderr tail",
    }
    values.update(over)
    return RunOutcome(**values)


def _review(packet, reviewer, sleeps=None):
    return rv.compute_verdict(
        packet, "o/r", review=reviewer, env={}, startup=_policy(sleeps)
    )


# ── 99ef7f8: partial output of a turn-capped reviewer ────────────────────────


def test_exhausted_native_reviewer_keeps_streamed_partial_output(
    claude_popen, settings, tmp_path
):
    partial = "- [BLOCKING] src/limit.py:8 — preserve this finding"
    claude_popen(stdout=_assistant(partial) + MAX_TURNS, returncode=1)
    outcome = run_claude(settings, tmp_path, review_only=True)
    assert outcome.exhausted and outcome.result == partial
    assert rt.exhausted_partial_output(outcome) == partial


def test_exhausted_coding_run_does_not_promote_streamed_text(
    claude_popen, settings, tmp_path
):
    claude_popen(stdout=_assistant("unfinished implementation") + MAX_TURNS)
    outcome = run_claude(settings, tmp_path)
    assert outcome.exhausted and outcome.result == ""
    assert rt.exhausted_partial_output(outcome) == ""


def test_exhausted_review_chatter_is_not_partial_output(
    claude_popen, settings, tmp_path
):
    """Tool narration before the cap keeps the no-output retry accounting."""
    claude_popen(stdout=_assistant("I'll inspect the diff") + MAX_TURNS)
    outcome = run_claude(settings, tmp_path, review_only=True)
    assert outcome.result == ""
    assert rd.reviewer_exhausted_without_output(outcome, outcome.result)


def test_a_generic_failure_result_is_never_partial_review_output():
    assert rt.exhausted_partial_output(RunOutcome(False, "diag", subtype="x")) == ""


def test_pr_review_turn_cap_reports_partial_output_as_a_non_verdict(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    capped = RunOutcome(
        False,
        "- [BLOCKING] one.py:1 — partial finding",
        subtype="error_max_turns",
        turns=9,
        returncode=1,
    )
    result = _review(_packet(), SequenceReviewer([capped]))
    assert not result.ok and result.partial_output.endswith("partial finding")
    detail = rv.report(result, repo="o/r", pr=12, sha=SHA).detail
    assert "verdict" not in detail
    assert "".join(detail["partial_review_output"]).endswith("partial finding")
    assert detail["reviewer_healthy"] is False


def test_turn_cap_partial_output_is_redacted_before_it_is_bounded():
    token = "ghs_" + "e" * 36
    literal = "github_pat_" + "l" * 40
    filler = ("- [SHOULD] one.py:1 — finding ``` <!-- " + "x" * 80 + "\n") * 400
    raw = (
        f"Authorization: Bearer {token}\n"
        f"- [BLOCKING] one.py:1 — https://x:{token}@github.com/o/r\n"
        f"{filler}webhook_secret = {literal}\ntail {literal} end"
    )
    assert len(raw.encode()) > 3 * rt.PARTIAL_REVIEW_OUTPUT_MAX_BYTES
    capped = RunOutcome(False, raw, subtype="error_max_turns", turns=9)
    output = rt.exhausted_partial_output(capped)
    limit = rt.PARTIAL_REVIEW_OUTPUT_MAX_BYTES
    assert token not in output and literal not in output
    # Autop's second redaction layer masks the scheme too (`autop_runner.redact`).
    assert output.startswith("Authorization: [redacted]\n")
    assert "https://[REDACTED]@github.com" in output
    assert f"truncated by the receiver at {limit} bytes" in output
    assert len(output.encode()) <= limit
    # The wire form survives the two 8,192-character redaction passes whole.
    segments = rt.partial_output_segments(output)
    assert all(len(s) <= rt.PARTIAL_SEGMENT_CHARS for s in segments)
    assert "".join(segments) == output


def test_pre_review_turn_cap_output_travels_with_the_fail_open(reads, tmp_path):
    capped = RunOutcome(
        False, "- [BLOCKING] x.py:1 — partial", subtype="error_max_turns", turns=8
    )
    block = _flow(reads, tmp_path, lambda c, kind: capped)
    assert block["result"] == "fail_open"
    assert block["retryable_no_output"] is False
    assert "".join(block["partial_review_output"]).endswith("partial")
    assert block["run"]["subtype"] == "error_max_turns"


def test_pre_review_chatter_exhaustion_keeps_the_no_output_retry(reads, tmp_path):
    capped = RunOutcome(False, "", subtype="error_max_turns", turns=8)
    block = _flow(reads, tmp_path, lambda c, kind: capped)
    assert block["retryable_no_output"] is True
    assert "partial_review_output" not in block


def test_reviewer_failure_detail_keeps_the_terminal_error_word_boundary():
    outcome = RunOutcome(
        False,
        "",
        subtype="error",
        returncode=None,
        errors=("x" * 400 + " provider refused the request (context_length)",),
    )
    detail = rd.reviewer_failure_detail(outcome, "", cap=8, flow="PR review")
    assert detail.endswith("(context_length)")
    assert "…" in detail and len(detail) <= rd.REVIEW_FAILURE_DETAIL_MAX_CHARS


# ── 99ef7f8: the declared runtime input ceiling ──────────────────────────────


def _kimi_reviewer(monkeypatch, limit=100):
    monkeypatch.setitem(rt.RUNTIME_INPUT_LIMITS, "kimi", limit)
    monkeypatch.setattr(
        rv, "run_flow_agent", lambda *a, **k: pytest.fail("spawned over the limit")
    )
    route = FlowRoute.from_wire(
        {"flow": "pr_review", "full": {"provider": "kimi", "model": "kimi-k3"}}
    )
    return rv.make_reviewer(route, RuntimeSettings(state_dir=".autop"), env={})


def test_only_kimi_declares_an_input_ceiling():
    assert rt.runtime_input_limit_chars("kimi") == 1_048_576
    assert rt.runtime_input_limit_chars(" Kimi ") == 1_048_576
    assert rt.runtime_input_limit_chars("claude") == 0
    assert rt.runtime_input_limit_chars(None) == 0


def test_an_oversized_kimi_prompt_is_refused_before_spawning(monkeypatch):
    review = _kimi_reviewer(monkeypatch)
    context = (
        "PR context\n\n=== DIFF ===\n"
        "diff --git a/src/largest.py b/src/largest.py\n"
        "--- a/src/largest.py\n+++ b/src/largest.py\n+changed\n"
    )
    outcome = review(context)
    assert outcome.subtype == "input_limit"
    assert "characters" in outcome.result and "limit 100" in outcome.result
    assert '"src/largest.py"' in outcome.result
    assert "no exclusions were changed" in outcome.result
    detail = rd.reviewer_failure_detail(
        outcome, outcome.result, cap=8, flow="PR review"
    )
    assert detail.startswith("review input ")


def test_a_hostile_largest_path_cannot_forge_a_marker_or_mention(monkeypatch):
    review = _kimi_reviewer(monkeypatch)
    hostile = f"src/{C.review_complete}@team.py"
    context = (
        "PR context\n\n=== DIFF ===\n"
        f"diff --git a/{hostile} b/{hostile}\n--- a/{hostile}\n+++ b/{hostile}\n"
        "+" + "changed" * 30 + "\n"
    )
    outcome = review(context)
    assert outcome.subtype == "input_limit"
    assert C.review_complete not in outcome.result
    assert "<" not in outcome.result and "@team" not in outcome.result


def test_pre_review_input_limit_names_total_limit_and_largest_path(reads, tmp_path):
    refused = rt.input_limit_outcome(
        "kimi",
        "p" * 2_000_000,
        "x\n\n=== DIFF ===\ndiff --git a/big.py b/big.py\n+x\n",
    )
    block = _flow(reads, tmp_path, lambda c, kind: refused)
    assert block["result"] == "fail_open"
    assert block["reason"].startswith(
        "reviewer failed: review input 2000000 characters exceeds kimi runtime "
        'input limit 1048576; largest diff paths: "big.py"'
    )


# ── ed6add5: the strict decline protocol ─────────────────────────────────────

BLOCKERS = "- [BLOCKING] a.py:1 — bug (spec: FR-001)"


def test_pre_review_decline_requires_the_fixed_marker_and_reason_field():
    assert (
        rubric.pre_review_decline_reason(
            "DECLINE:\nreason: FR-001 permits the current behaviour."
        )
        == "FR-001 permits the current behaviour."
    )
    assert rubric.pre_review_decline_reason("DECLINE:\nreason:") is None
    assert rubric.pre_review_decline_reason("DECLINE: FR-001 permits it") is None
    assert rubric.pre_review_decline_reason("decline:\nreason: lowercase") is None
    assert (
        rubric.pre_review_decline_reason(
            "```\nDECLINE:\nreason: fenced text is not a terminal declaration\n```"
        )
        is None
    )


def test_the_fix_contract_names_the_parseable_decline_block():
    contract = prv.fix_outcome_contract(C, 12, "o/r", "feat/issue-7")
    assert "DECLINE:\nreason: Spec FR-001 permits the current behaviour." in contract
    assert "only when you can decline EVERY" in contract
    assert "| finding | FIXED |" not in contract


def test_declined_all_accepts_a_new_parseable_decline_block():
    reply = f"{C.marker}\n{C.review_complete}\nDECLINE:\nreason: FR-001 permits it."
    assert prv.declined_all((SHA, {}), (SHA, {"new": reply}), BLOCKERS)
    # ...but never one that was there before the run.
    assert not prv.declined_all((SHA, {"old": reply}), (SHA, {"old": reply}), BLOCKERS)


@pytest.mark.parametrize(
    "body",
    [
        "DECLINE:\nreason:",
        "DECLINE: FR-001 permits the current behaviour.",
        "No change is needed because FR-001 permits it.",
    ],
)
def test_declined_all_rejects_malformed_decline_blocks(body):
    reply = f"{C.marker}\n{C.review_complete}\n{body}"
    assert not prv.declined_all((SHA, {}), (SHA, {"new": reply}), BLOCKERS)


@pytest.mark.parametrize(
    "subtype",
    [
        "timeout",
        "error_during_execution",
        "unpublished_work",
        "publication_failed",
        "publication_auth_failed",
    ],
)
def test_a_decline_does_not_hide_an_unchanged_head_failure(seams, tmp_path, subtype):
    """A new decline comment cannot turn a failed repair into a clean one."""
    reply = f"{C.marker}\n{C.review_complete}\nDECLINE:\nreason: FR-001 permits it."
    seams["outcomes"] = [RunOutcome(False, "timed out", subtype=subtype)]
    seams["snapshots"] = [(SHA, {}), (SHA, {"new": reply})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok is False and outcome.declined is False


def test_an_accepted_decline_block_is_a_repair_and_keeps_the_turns(seams, tmp_path):
    reply = f"{C.marker}\n{C.review_complete}\nDECLINE:\nreason: FR-001 permits it."
    seams["outcomes"] = [RunOutcome(True, "declined", subtype="success", turns=3)]
    seams["snapshots"] = [(SHA, {}), (SHA, {"new": reply})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert outcome.ok and outcome.declined and outcome.turns == 3


def test_an_empty_repair_keeps_its_final_turn_count(seams, tmp_path):
    seams["outcomes"] = [RunOutcome(True, "", subtype="success", turns=3)]
    seams["snapshots"] = [(SHA, {}), (SHA, {})]
    outcome = prv.pre_review_fix(_ctx(tmp_path), BLOCKERS)
    assert not outcome.ok and outcome.turns == 3
    assert outcome.terminal_message == ""


# ── 3ad2da6: runtime startup faults ──────────────────────────────────────────


def test_the_startup_classifier_excludes_slow_multiturn_and_published_runs():
    base = {"ok": False, "result": "", "subtype": "error_during_execution"}
    base |= {"turns": 0, "elapsed_seconds": 1}
    assert rt.is_startup_failure(RunOutcome(**base))
    assert not rt.is_startup_failure(RunOutcome(**{**base, "turns": 1}))
    assert not rt.is_startup_failure(RunOutcome(**{**base, "elapsed_seconds": 10}))
    assert not rt.is_startup_failure(RunOutcome(**{**base, "pushed": True}))
    assert not rt.is_startup_failure(RunOutcome(**{**base, "pushed_sha": "a" * 40}))
    assert not rt.is_startup_failure(RunOutcome(**{**base, "pr": "12"}))
    assert not rt.is_startup_failure(
        RunOutcome(**{**base, "subtype": "invocation_fault"})
    )
    assert not rt.is_startup_failure(RunOutcome(**{**base, "ok": True}))


def test_the_runtimes_measure_every_terminal_outcome(claude_popen, settings, tmp_path):
    claude_popen(
        stdout='{"type":"result","subtype":"error_during_execution","is_error":true}\n',
        returncode=1,
    )
    outcome = run_claude(settings, tmp_path, review_only=True)
    assert outcome.subtype == "error_during_execution"
    assert outcome.turns == 0 and outcome.elapsed_seconds == 0
    assert rt.is_startup_failure(outcome)


def test_pr_review_retries_an_immediate_zero_turn_runtime_failure(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    sleeps = Sleeps()
    reviewer = SequenceReviewer([_startup_fault(), (True, "VERDICT: APPROVE")])
    result = _review(_packet(), reviewer, sleeps)
    assert result.ok and result.verdict == "APPROVE" and result.healthy
    assert len(reviewer.contexts) == 2 and result.invocations == 2
    assert sleeps.calls == [3]


def test_pr_review_retries_a_startup_failure_returned_by_the_stdin_retry(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            RunOutcome(False, "", subtype="invocation_fault"),
            _startup_fault(),
            (True, "VERDICT: APPROVE"),
        ]
    )
    result = _review(_packet(), reviewer)
    assert result.ok and len(reviewer.contexts) == 3


def test_a_second_startup_failure_reports_only_runtime_evidence(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    token = "ghs_" + "t" * 36
    fault = _startup_fault(
        result="agent result / prompt content",
        terminal_reason="endpoint unavailable",
        errors=(f"final runtime error token={token}",),
        stderr_tail=f"noise\nterminal stderr token={token}",
    )
    result = _review(_packet(), SequenceReviewer([fault, fault]))
    assert not result.ok and not result.healthy
    detail = rv.report(result, repo="o/r", pr=12, sha=SHA).detail
    headline = detail["run"]["headline"]
    assert headline.startswith("Runtime execution error: terminal reason:")
    assert "final runtime error" in headline and "terminal stderr" in headline
    assert token not in headline and "[REDACTED]" in headline
    assert "agent result / prompt content" not in headline
    assert detail["run"]["result"] == ""
    assert "agent result / prompt content" not in detail["note"]


def test_the_reformat_gets_its_own_startup_retry(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            _startup_fault(),
            (True, "preamble\nVERDICT: APPROVE"),
            _startup_fault(),
            (True, "VERDICT: APPROVE"),
        ]
    )
    result = _review(_packet(), reviewer)
    assert result.ok and result.verdict == "APPROVE"
    assert result.invocations == 4
    assert "## Required reformat retry" in reviewer.contexts[3]


def test_a_reformat_startup_retry_failure_is_reported_healthy(github):
    """A reviewer call succeeded before the reformat failed: the plane may
    recover the runtime, then count this fault anew (core ordering)."""
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [(True, "preamble\nVERDICT: APPROVE"), _startup_fault(), _startup_fault()]
    )
    result = _review(_packet(), reviewer)
    assert not result.ok and result.healthy
    assert result.note.startswith("review chunk 1/1 retry failed: ")
    assert rt.is_startup_failure(result.run)


def test_the_worst_case_chunk_path_spends_exactly_five_calls(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            RunOutcome(False, "", subtype="invocation_fault"),
            _startup_fault(),
            (True, "preamble\nVERDICT: APPROVE"),
            _startup_fault(),
            (True, "VERDICT: APPROVE"),
        ]
    )
    result = _review(_packet(), reviewer)
    assert result.ok and result.invocations == 5 == rv.rcov.INVOCATIONS_PER_CHUNK


def test_the_backoff_is_bounded():
    assert rt.StartupRetry(backoff_seconds=600).backoff() == 60
    assert rt.StartupRetry(backoff_seconds=-5).backoff() == 0


def test_pre_review_retries_an_immediate_zero_turn_runtime_failure(reads, tmp_path):
    sleeps = Sleeps()
    results = iter([_startup_fault(), RunOutcome(True, "VERDICT: APPROVE")])
    block = prv.compute_pre_review(
        {
            "pr": {"number": 12, "head_sha": SHA, "branch": "feat/issue-7"},
            "route": PRE,
            "files": ["x.py"],
        },
        "o/r",
        review=lambda c, kind: next(results),
        repair=_ctx(tmp_path),
        env={},
        startup=_policy(sleeps),
    )
    assert block["result"] == "verdict" and block["reviewer_healthy"] is True
    assert sleeps.calls == [3]


def test_pre_review_reports_a_repeated_startup_failure_for_the_plane(reads, tmp_path):
    block = _flow(reads, tmp_path, lambda c, kind: _startup_fault())
    assert block["result"] == "fail_open" and block["reviewer_healthy"] is False
    assert block["run"]["subtype"] == "error_during_execution"
    assert block["run"]["turns"] == 0 and block["run"]["result"] == ""
