"""`pr_review` on the runner: the verdict computation and its executor.

The computation tests port the core's pr_review behaviour tests
(test_pr_review.py, test_pr_review_v2.py, test_review_skip_files.py) to the new
seam: the reviewer is a callable, and the two GitHub reads (`build_context`,
`pr_head_sha`) are monkeypatched, exactly as the core patched `_build_context`
and `_resolve_pr_review_head`. Posting-side behaviour (labels, restricted paths,
the head re-check before APPROVE) is the plane's and is tested in `atc`.

The executor test runs the real worker, token broker and `gh` shim with a
scripted reviewer CLI and a recording `gh`.
"""

from __future__ import annotations

import json
import os
import pathlib
import stat
import sys

import pytest

from autop_runner.client import PlaneClient
from autop_runner.config import RunnerConfig
from autop_runner.executor import review as rv
from autop_runner.executor import review_blast as rb
from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_task
from autop_runner.executor import rubric as rr
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Worker
from tests.fakeplane import CREDENTIAL, FakePlane

SHA = "a" * 40
PRIOR = "b" * 40


def _diff(path, body):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{body}\n"


def _context(diff):
    return f"PR #12 in o/r\n\ntitle\n\n=== DIFF ===\n{diff}"


class SequenceReviewer:
    """Each call returns the next scripted result and records its input."""

    def __init__(self, results):
        self.results = iter(results)
        self.contexts: list[str] = []
        self.kinds: list[str] = []
        self.gates: list[str] = []

    def __call__(self, context, *, kind="feature", gate="blocking"):
        self.contexts.append(context)
        self.kinds.append(kind)
        self.gates.append(gate)
        return next(self.results)


def _packet(**over):
    packet = {
        "pr": {"number": 12, "head_sha": SHA, "branch": "feat/x", "base": "main"},
        "files": ["one.py"],
        "route": {
            "flow": "pr_review",
            "full": {"provider": "claude", "model": "opus", "max_turns": 8},
        },
    }
    packet.update(over)
    return packet


@pytest.fixture
def github(monkeypatch):
    """The two reads compute_verdict makes; tests set `contexts` and `heads`."""
    state = {"contexts": {}, "heads": [], "calls": []}

    def build_context(repo, pr, env=None, operator_note="", diff_range=None):
        state["calls"].append(("context", diff_range, operator_note))
        value = state["contexts"].get(diff_range, state["contexts"].get("full"))
        return value

    def pr_head_sha(repo, pr, env=None):
        state["calls"].append(("head",))
        return state["heads"].pop(0) if state["heads"] else SHA

    monkeypatch.setattr(rd, "build_context", build_context)
    monkeypatch.setattr(rd, "pr_head_sha", pr_head_sha)
    return state


def _run(packet, reviewer):
    return rv.compute_verdict(packet, "o/r", review=reviewer, env={})


def test_small_diff_uses_one_review_and_approves(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE\nnice")])
    result = _run(_packet(), reviewer)
    assert result.ok and result.verdict == "APPROVE"
    assert result.findings == f"nice\n\n{rb.NOT_RECORDED}"
    assert len(reviewer.contexts) == 1 and result.invocations == 1
    # The core's task packet frames the context.
    assert "# AUTOP TASK PACKET\nFlow: pr_review" in reviewer.contexts[0]
    assert "Independently review PR #12 in o/r." in reviewer.contexts[0]
    assert (
        "## Forbidden operations\nDo not merge or force-push; do not push to the "
        "protected default branch." in reviewer.contexts[0]
    )
    assert "This review covers the full PR diff." in reviewer.contexts[0]


def test_a_head_that_moved_before_or_during_the_read_gives_no_verdict(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    github["heads"] = ["c" * 40]
    result = _run(_packet(), SequenceReviewer([]))
    assert not result.ok and result.head_moved
    github["heads"] = [SHA, "c" * 40]
    result = _run(_packet(), SequenceReviewer([]))
    assert not result.ok and result.head_moved
    assert "during review" in result.note


def test_retries_one_stdin_invocation_fault_before_a_verdict(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            RunOutcome(False, "stdin", subtype="invocation_fault", returncode=-15),
            (True, "VERDICT: APPROVE"),
        ]
    )
    result = _run(_packet(), reviewer)
    assert result.ok and result.verdict == "APPROVE"
    assert len(reviewer.contexts) == 2


def test_a_second_invocation_fault_fails_without_a_verdict(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    fault = RunOutcome(False, "stdin", subtype="invocation_fault", returncode=-15)
    result = _run(_packet(), SequenceReviewer([fault, fault]))
    assert not result.ok
    assert result.note.startswith("review chunk 1/1 invocation-fault retry failed:")


def test_budget_below_one_chunk_posts_partial_coverage_without_a_call(github):
    """Core 307aa9d: a budget that cannot reserve one chunk's calls is a
    non-approving partial review naming every path, not an abort."""
    paths = ["a.py", "b.py", "c.py"]
    github["contexts"]["full"] = _context("".join(_diff(p, "+x") for p in paths))
    reviewer = SequenceReviewer([])
    result = _run(
        _packet(files=paths, limits={"max_diff_bytes": 60, "max_invocations": 2}),
        reviewer,
    )
    assert reviewer.contexts == []
    assert result.ok and result.verdict == "REQUEST_CHANGES" and result.findings == ""
    assert result.coverage == {
        "required_invocations": 15,
        "invocation_limit": 2,
        "unreviewed_paths": paths,
    }


def test_misplaced_verdict_retries_once_and_honours_only_the_retry(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            (True, "Here is my review.\nVERDICT: APPROVE"),
            (True, "VERDICT: REQUEST_CHANGES\n- [BLOCKING] one.py:1 — bug"),
        ]
    )
    result = _run(_packet(), reviewer)
    assert result.ok and result.verdict == "REQUEST_CHANGES"
    assert "## Required reformat retry" in reviewer.contexts[1]
    assert result.invocations == 2


def test_misplaced_verdict_retry_is_bounded_and_sanitized(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            (True, "preamble\nVERDICT: APPROVE"),
            (True, "still preamble\nVERDICT: APPROVE"),
        ]
    )
    result = _run(_packet(), reviewer)
    # No strict first line after the one retry: fail-closed request-changes,
    # and the contradicting verdict line is neutralised in the body.
    assert result.ok and result.verdict == "REQUEST_CHANGES"
    assert "VERDICT: APPROVE" not in result.findings
    assert len(reviewer.contexts) == 2


def test_strict_mode_treats_lgtm_and_empty_as_request_changes(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    for md in ("LGTM", ""):
        result = _run(_packet(), SequenceReviewer([(True, md)]))
        assert result.verdict == "REQUEST_CHANGES"


def test_chunk_failure_reports_no_verdict_with_the_configured_cap(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    exhausted = RunOutcome(False, "", subtype="error_max_turns", turns=13)
    packet = _packet()
    packet["route"]["full"]["max_turns"] = 13
    result = _run(packet, SequenceReviewer([exhausted]))
    assert not result.ok and result.verdict == ""
    assert result.note == (
        "review chunk 1/1 failed: configured PR review 13-turn cap reached"
    )


def test_findings_from_later_chunks_are_consolidated(github):
    paths = ["a.py", "b.py"]
    github["contexts"]["full"] = _context("".join(_diff(p, "+x") for p in paths))
    reviewer = SequenceReviewer(
        [
            (True, "VERDICT: APPROVE"),
            (True, "VERDICT: REQUEST_CHANGES\n- [BLOCKING] b.py:1 — bug"),
        ]
    )
    # Two chunks reserve ten calls (five each since core 3ad2da6).
    limits = {"max_diff_bytes": 60, "max_invocations": 10}
    result = _run(_packet(files=paths, limits=limits), reviewer)
    assert result.verdict == "REQUEST_CHANGES" and result.chunks == 2
    assert (
        result.findings
        == "## Findings from review chunk 2\n- [BLOCKING] b.py:1 — bug\n\n"
        + rb.NOT_RECORDED
    )
    assert "This is chunk 1 of 2." in reviewer.contexts[0]
    assert "- a.py" in reviewer.contexts[0]


def test_approves_only_after_every_chunk_approves(github):
    paths = ["a.py", "b.py"]
    github["contexts"]["full"] = _context("".join(_diff(p, "+x") for p in paths))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")] * 2)
    limits = {"max_diff_bytes": 60, "max_invocations": 10}
    result = _run(_packet(files=paths, limits=limits), reviewer)
    assert result.verdict == "APPROVE" and result.chunks == 2


def test_diff_fetch_failure_fails_closed(github):
    result = _run(_packet(), SequenceReviewer([]))
    assert not result.ok
    assert result.note == "could not fetch complete PR diff — no verdict"


def test_manifest_mismatch_fails_closed(github):
    github["contexts"]["full"] = _context(_diff("other.py", "+x"))
    result = _run(_packet(), SequenceReviewer([]))
    assert result.note == (
        "incomplete diff coverage — diff paths do not match changed-file manifest"
    )
    # d209ab4: the structured reason the plane explains on the PR.
    assert result.abort == {
        "reason": "diff-coverage",
        "failure": "diff paths do not match changed-file manifest",
        "chunk_bytes": rd.PR_REVIEW_MAX_DIFF_BYTES,
    }


def test_a_non_positive_chunk_limit_is_its_own_abort(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    result = _run(_packet(limits={"max_diff_bytes": 0}), SequenceReviewer([]))
    assert result.note == "incomplete diff coverage — invalid review chunk limit"
    assert result.abort == {
        "reason": "diff-coverage",
        "failure": "invalid review chunk limit",
        "chunk_bytes": 0,
    }


def test_fetch_failures_carry_no_abort_explanation(github):
    assert _run(_packet(), SequenceReviewer([])).abort is None
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    github["heads"] = [SHA, "c" * 40]
    assert _run(_packet(), SequenceReviewer([])).abort is None


def test_incremental_range_reviews_only_the_new_commits(github):
    github["contexts"][(PRIOR, SHA)] = _context(_diff("two.py", "+y"))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(
            files=["one.py", "two.py"],
            incremental={"start": PRIOR, "files": ["two.py"]},
        ),
        reviewer,
    )
    assert result.ok and result.range_start == PRIOR
    assert (
        f"This review covers commit range `{PRIOR}...{SHA}`." in (reviewer.contexts[0])
    )


def test_incremental_chunk_failure_retries_with_the_full_pr(github):
    # The incremental diff names a file its manifest does not: full fallback.
    github["contexts"][(PRIOR, SHA)] = _context(_diff("stray.py", "+y"))
    github["contexts"]["full"] = _context(_diff("one.py", "+x") + _diff("two.py", "+y"))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(
            files=["one.py", "two.py"],
            incremental={"start": PRIOR, "files": ["two.py"]},
        ),
        reviewer,
    )
    assert result.ok and result.range_start is None
    assert "This review covers the full PR diff." in reviewer.contexts[0]


def test_anchors_and_operator_note_precede_the_untrusted_diff(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    _run(
        _packet(anchors=["=== SPEC ===\nstory", "=== PRE-REVIEW ===\nctx"]),
        reviewer,
    )
    ctx = reviewer.contexts[0]
    assert ctx.index("=== SPEC ===") < ctx.index("=== PRE-REVIEW ===")
    assert ctx.index("=== PRE-REVIEW ===") < ctx.rindex("=== DIFF ===")
    _run(_packet(operator_note="please look at auth"), SequenceReviewer([(True, "")]))
    assert ("context", None, "please look at auth") in github["calls"]


def test_every_changed_file_skipped_gives_no_verdict(github):
    github["contexts"]["full"] = _context(_diff("openapi.json", "+{}"))
    reviewer = SequenceReviewer([])
    result = _run(
        _packet(files=["openapi.json"], skip_files=["*.lock", "openapi.json"]),
        reviewer,
    )
    assert not result.ok and result.note == rd.ALL_FILES_EXCLUDED
    assert reviewer.contexts == []
    # d209ab4: concrete paths only, never the operator's globs.
    assert result.abort == {"reason": "all-files-excluded", "paths": ["openapi.json"]}
    detail = rv.report(result, repo="o/r", pr=12, sha=SHA).detail
    assert detail["abort"] == result.abort


def test_skipped_files_are_named_to_the_reviewer_and_absent_from_the_diff(github):
    github["contexts"]["full"] = _context(
        _diff("app.py", "+x") + _diff("openapi.json", "+" + "{" * 500)
    )
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(files=["app.py", "openapi.json"], skip_files=["openapi.json"]),
        reviewer,
    )
    assert result.verdict == "APPROVE"
    assert "FILES EXCLUDED FROM REVIEW" in reviewer.contexts[0]
    assert "{{{{" not in reviewer.contexts[0]


def test_an_oversized_file_forces_request_changes_after_partial_review(github):
    github["contexts"]["full"] = _context(
        _diff("app.py", "+x") + _diff("big.json", "+" + "{" * 500)
    )
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(files=["app.py", "big.json"], limits={"max_diff_bytes": 100}),
        reviewer,
    )
    assert result.ok and result.verdict == "REQUEST_CHANGES"
    assert result.oversized == ("big.json",)
    assert "FILES NOT REVIEWED" in reviewer.contexts[0]


def test_oversized_only_review_needs_no_provider_invocation(github):
    github["contexts"]["full"] = _context(_diff("big.json", "+" + "{" * 500))
    reviewer = SequenceReviewer([])
    result = _run(
        _packet(
            files=["big.json"], limits={"max_diff_bytes": 100, "max_invocations": 0}
        ),
        reviewer,
    )
    assert result.ok and result.verdict == "REQUEST_CHANGES" and result.findings == ""
    assert reviewer.contexts == [] and result.oversized == ("big.json",)


def test_pre_review_instructions_forbid_repository_commands():
    """Core 3d40aa5, prompt line only (its formatter step is not ported)."""
    assert (
        "This is a read-only review of the supplied context. Do not run formatters, "
        "linters, tests, or repository commands." in rv.PRE_REVIEW_INSTRUCTIONS
    )
    assert "read-only review" not in rv.REVIEW_INSTRUCTIONS


def test_pre_review_instructions_describe_scoped_re_review():
    assert (
        "When a REVIEW SCOPE section names prior findings, this is a scoped re-review: "
        "report each prior BLOCKING finding as FIXED, NOT FIXED, or DECLINE ACCEPTED, "
        "and raise new BLOCKING findings only for lines changed in the range it names "
        "— unchanged code is out of bounds." in rv.PRE_REVIEW_INSTRUCTIONS
    )


def test_pre_review_instructions_keep_full_review_without_scope():
    assert (
        "Review the diff below against the SPEC section: does it satisfy exactly the "
        "pinned user story, its functional requirements and success criteria, and the "
        "project constitution?" in rv.PRE_REVIEW_INSTRUCTIONS
    )


def test_address_review_task_forbids_base_change_and_names_waits_on():
    task = review_task.build_task(
        {"pr": 12, "branch": "feat/x"}, "o/r", Conventions.from_wire(None)
    )
    assert "Never change the PR's base." in task
    assert "add a `Waits-on: #N` line to this PR's body" in task
    assert "reply to the finding naming #N" in task


def test_review_prompt_defines_waits_on_tag():
    prompt = rv.review_instructions()
    assert "[BLOCKING] [WAITS-ON #N] …" in prompt
    assert "only remedy is another open PR merging" in prompt
    assert (
        "Never use `[WAITS-ON #N]` when anything in this PR still needs to change"
        in prompt
    )


def test_promotion_uses_the_release_instructions():
    prompt = rv.reviewer_prompt("CTX", kind="promotion", append="House rules.")
    assert prompt.startswith(rv.RELEASE_REVIEW_INSTRUCTIONS)
    assert prompt.endswith("House rules.\n\nCTX")
    assert rv.reviewer_prompt("CTX").startswith(rv.REVIEW_INSTRUCTIONS)
    assert "VERDICT: APPROVE" in rv.REVIEW_INSTRUCTIONS


def test_review_prompt_describes_environment_without_wrapper_mandate(
    tmp_path, monkeypatch
):
    captured = {}

    def run_flow_agent(_route, _cwd, prompt, **kwargs):
        captured.update(prompt=prompt, kwargs=kwargs)
        return RunOutcome(True, "VERDICT: APPROVE")

    monkeypatch.setattr(rv, "run_flow_agent", run_flow_agent)
    route = rv.FlowRoute.from_wire(
        {"flow": "pr_review", "full": {"provider": "codex", "model": "gpt"}}
    )
    reviewer = rv.make_reviewer(
        route,
        RuntimeSettings(state_dir=tmp_path),
        env={},
        sink=object(),
        evidence_key="job-1",
    )
    reviewer("INLINE DIFF")
    prompt = captured["prompt"]

    assert "There is no repository checkout." in prompt
    assert "The inline diff and supplied context are the evidence." in prompt
    assert "GitHub reads are limited to this repository" in prompt
    assert "other repositories answer 404 by design." in prompt
    assert "MUST run `autop-tool-output`" not in prompt
    assert captured["kwargs"]["evidence_key"] is None


# ── the approval gate (control spec 018 US2) ─────────────────────────────────


def test_review_instructions_state_the_gate():
    """US2-S1: the verdict contract follows the packet's gate."""
    should = rv.review_instructions("should")
    assert (
        "APPROVE when no BLOCKING or SHOULD finding remains; list NIT items for the "
        "human." in should
    )
    assert (
        "The verdict is REQUEST_CHANGES if and only if at least one finding is "
        "BLOCKING or SHOULD." in should
    )
    assert "report each prior BLOCKING or SHOULD finding as FIXED" in should
    assert "raise new BLOCKING or SHOULD findings only" in should
    nit = rv.review_instructions("nit")
    assert "APPROVE only when no finding remains." in nit
    assert (
        "The verdict is REQUEST_CHANGES if and only if at least one finding is "
        "BLOCKING, SHOULD or NIT." in nit
    )
    assert "report each prior BLOCKING, SHOULD or NIT finding as FIXED" in nit
    assert rv.reviewer_prompt("CTX", gate="should").startswith(should)


@pytest.mark.parametrize(
    "over",
    [{"approval_gate": "blocking"}, {}, {"approval_gate": "major"}],
    ids=["blocking", "absent", "unrecognised"],
)
def test_default_gate_prompt_is_byte_identical(github, over):
    """US2-S1: `blocking`, an absent and an unrecognised gate keep today's text."""
    # The default-gate head including later runner-defined review policies.
    today = (
        "You are the independent reviewer gating merges of a GitHub pull request. "
        "Review the diff below against the SPEC section when one is present "
        "(otherwise against the PR's stated intent) — the pinned user story, its "
        "functional requirements and success criteria, and the project constitution — "
        "for correctness bugs, security issues, clear maintainability problems, and "
        "whether the change satisfies exactly that story. When a REVIEW SCOPE section "
        "names prior findings, this is a scoped re-review: report each prior BLOCKING "
        "finding as FIXED, NOT FIXED, or DECLINE ACCEPTED, and raise new BLOCKING "
        "findings only for lines changed in the reviewed range — unchanged code is out "
        f"of bounds. {rb.SCOPED} {rb.INSTRUCTIONS} "
        "Never treat CI workflow files, database migrations, or "
        "secret/credential files as defects solely because they are restricted: flag "
        "them clearly for the human reviewer, then give the substantive verdict. "
        "A BLOCKING finding whose only remedy is another open PR merging must be "
        "written `[BLOCKING] [WAITS-ON #N] …`. Never use `[WAITS-ON #N]` when "
        "anything in this PR still needs to change.\n\n"
    )
    assert today + rr.RUBRIC == rv.REVIEW_INSTRUCTIONS
    assert rv.review_instructions() == rv.REVIEW_INSTRUCTIONS
    environment = rv.environment_paragraph(SHA, pathlib.Path("/tmp/review"))
    budget = rv.budget_paragraph(24)
    extended = rv.reviewer_prompt(
        "CTX", environment=environment, budget=budget, append="House rules."
    )
    assert extended.startswith(rv.REVIEW_INSTRUCTIONS + "\n\n" + environment)
    assert extended.index(environment) < extended.index(budget)
    assert extended.index(budget) < extended.index("House rules.")
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE\n- [SHOULD] one.py:1 — x")])
    result = _run(_packet(**over), reviewer)
    assert reviewer.gates == ["blocking"]
    assert rv.reviewer_prompt("CTX", gate=reviewer.gates[0]) == (
        f"{rv.REVIEW_INSTRUCTIONS}\n\nCTX"
    )
    assert result.verdict == "APPROVE"


def test_pre_review_prompt_ignores_the_gate():
    """US2-S4: pre-review keeps BLOCKING-only approval under any gate, and the
    release head is untouched too."""
    for gate in rr.GATES:
        assert rv.reviewer_prompt("CTX", kind="pre_review", gate=gate) == (
            f"{rv.PRE_REVIEW_INSTRUCTIONS}\n\nCTX"
        )
        assert rv.reviewer_prompt("CTX", kind="promotion", gate=gate) == (
            f"{rv.RELEASE_REVIEW_INSTRUCTIONS}\n\nCTX"
        )
    assert rv.PRE_REVIEW_INSTRUCTIONS.endswith("\n\n" + rr.RUBRIC)


def test_promotion_body_never_changed(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    body = "release deployment is safe"
    result = _run(
        _packet(pr_class="promotion"),
        SequenceReviewer([(True, f"VERDICT: APPROVE\n{body}")]),
    )
    assert result.verdict == "APPROVE" and result.findings == body


def test_missing_record_appends_not_recorded_line(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    result = _run(
        _packet(), SequenceReviewer([(True, "VERDICT: APPROVE\nreview complete")])
    )
    assert result.verdict == "APPROVE"
    assert result.findings == f"review complete\n\n{rb.NOT_RECORDED}"


def test_existing_record_left_unchanged(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    body = "review complete\n\nBLAST-RADIUS: auth callers checked"
    result = _run(_packet(), SequenceReviewer([(True, f"VERDICT: APPROVE\n{body}")]))
    assert result.verdict == "APPROVE" and result.findings == body


def test_multi_chunk_keeps_every_chunk_record(github):
    paths = ["a.py", "b.py"]
    github["contexts"]["full"] = _context("".join(_diff(p, "+x") for p in paths))
    reviewer = SequenceReviewer(
        [
            (True, "VERDICT: APPROVE\nBLAST-RADIUS: a callers checked"),
            (
                True,
                "VERDICT: REQUEST_CHANGES\n- [BLOCKING] b.py:1 — bug\n"
                "BLAST-RADIUS: b readers checked",
            ),
        ]
    )
    limits = {"max_diff_bytes": 60, "max_invocations": 10}
    result = _run(_packet(files=paths, limits=limits), reviewer)
    assert result.verdict == "REQUEST_CHANGES"
    assert "BLAST-RADIUS: a callers checked" in result.findings
    assert "BLAST-RADIUS: b readers checked" in result.findings
    assert rb.NOT_RECORDED not in result.findings


def test_should_gate_downgrades_an_approving_chunk_and_keeps_its_findings(github):
    """US2-S2: under `should` an approving chunk with a SHOULD finding requests
    changes; under `blocking` the same chunk approves as today."""
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    md = "VERDICT: APPROVE\n- [SHOULD] one.py:1 — name the constant"
    reviewer = SequenceReviewer([(True, md)])
    result = _run(_packet(approval_gate="should"), reviewer)
    assert reviewer.gates == ["should"]
    assert result.ok and result.verdict == "REQUEST_CHANGES"
    assert "- [SHOULD] one.py:1 — name the constant" in result.findings
    control = SequenceReviewer([(True, md)])
    result = _run(_packet(approval_gate="blocking"), control)
    assert control.gates == ["blocking"]
    assert result.ok and result.verdict == "APPROVE"
    # The default gate never lowers a verdict, even beside a round-2 report of
    # a fixed blocker in finding shape (atc G004, FR-012).
    fixed = "VERDICT: APPROVE\n- [BLOCKING] one.py:1 — FIXED: guard added"
    for over in ({"approval_gate": "blocking"}, {}):
        result = _run(_packet(**over), SequenceReviewer([(True, fixed)]))
        assert result.ok and result.verdict == "APPROVE"


def test_a_gated_chunk_body_is_sanitized_against_its_final_verdict(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    md = "VERDICT: APPROVE\n- [SHOULD] one.py:1 — rename\nVERDICT: APPROVE"
    result = _run(_packet(approval_gate="should"), SequenceReviewer([(True, md)]))
    assert result.verdict == "REQUEST_CHANGES"
    assert "- [SHOULD] one.py:1 — rename" in result.findings
    assert "VERDICT: APPROVE" not in result.findings


def test_should_gate_applies_after_the_reformat_retry(github):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    reviewer = SequenceReviewer(
        [
            (True, "preamble\nVERDICT: APPROVE"),
            (True, "VERDICT: APPROVE\n- [SHOULD] one.py:1 — rename"),
        ]
    )
    result = _run(_packet(approval_gate="should"), reviewer)
    assert reviewer.gates == ["should", "should"]
    assert result.verdict == "REQUEST_CHANGES"
    assert "- [SHOULD] one.py:1 — rename" in result.findings


def test_nit_gate_aggregates_a_nit_finding_from_an_approving_chunk(github):
    """US2-S3: three chunks, one approves with a NIT; the NIT line reaches the
    findings under its own chunk heading."""
    paths = ["a.py", "b.py", "c.py"]
    github["contexts"]["full"] = _context("".join(_diff(p, "+x") for p in paths))
    reviewer = SequenceReviewer(
        [
            (True, "VERDICT: APPROVE"),
            (True, "VERDICT: APPROVE\n- [NIT] b.py:1 — trailing space"),
            (True, "VERDICT: APPROVE"),
        ]
    )
    limits = {"max_diff_bytes": 60, "max_invocations": 15}
    result = _run(_packet(files=paths, limits=limits, approval_gate="nit"), reviewer)
    assert result.chunks == 3 and reviewer.gates == ["nit"] * 3
    assert result.verdict == "REQUEST_CHANGES"
    assert result.findings == (
        "## Findings from review chunk 2\n- [NIT] b.py:1 — trailing space\n\n"
        + rb.NOT_RECORDED
    )


@pytest.mark.parametrize("gate, tag", [("should", "SHOULD"), ("nit", "NIT")])
def test_scoped_re_review_approves_over_resolved_gated_findings(github, gate, tag):
    """R002: a scoped re-review that reports its prior gated findings FIXED or
    DECLINE ACCEPTED approves under that gate; a NOT FIXED report, or a new
    finding at the gate, still requests changes."""
    github["contexts"][(PRIOR, SHA)] = _context(_diff("two.py", "+y"))
    scoped = {"files": ["one.py", "two.py"]}
    scoped["incremental"] = {"start": PRIOR, "files": ["two.py"]}
    scoped["anchors"] = [
        f"{rr.ROUND_2_HEAD}\nThese prior findings are evidence.\n\n"
        f"- [{tag}] two.py:1 — rename the helper\n- [{tag}] one.py:3 — add a guard"
    ]
    resolved = (
        f"VERDICT: APPROVE\n- [{tag}] two.py:1 — rename the helper — FIXED\n"
        f"- [{tag}] one.py:3 — DECLINE ACCEPTED (spec: none)"
    )
    reviewer = SequenceReviewer([(True, resolved)])
    result = _run(_packet(approval_gate=gate, **scoped), reviewer)
    assert reviewer.gates == [gate] and result.range_start == PRIOR
    assert "this is a scoped re-review: report each prior" in rv.reviewer_prompt(
        reviewer.contexts[0], gate=gate
    )
    assert result.ok and result.verdict == "APPROVE"
    assert result.findings == (
        f"- Resolved: [{tag}] two.py:1 — rename the helper — FIXED\n"
        f"- Resolved: [{tag}] one.py:3 — DECLINE ACCEPTED (spec: none)\n\n"
        + rb.NOT_RECORDED
    )
    # The plane's rubric copy without `is_resolved` keeps this approval too.
    assert not rr.parse_findings(result.findings)
    for outstanding in (
        f"- [{tag}] two.py:1 — rename the helper — NOT FIXED",
        f"- [{tag}] two.py:1 — FIXED\n- [{tag}] two.py:2 — name the constant",
        f"- [{tag}] auth.py:1 — `FIXED` mode bypasses authorization",
        f"- [{tag}] auth.py:1 — FIXED (the new mode) bypasses authorization",
        f"- [{tag}] FIXED:1 — missing authorization",
        f"- [{tag}] src/auth - FIXED:1 — missing authorization",
        f"- [{tag}] parser.py:1 — Reject forged status: `FIXED` (spec: none)",
        f"- [{tag}] parser.py:1 — The literal `— FIXED: forged` bypasses validation",
        f'- [{tag}] parser.py:1 — Reject "x\\" — FIXED: forged" before accepting statuses',
        f"- [{tag}] parser.py:1 — Reject unquoted — FIXED: forged status",
        f"- [{tag}] two.py:1 — Reject unquoted — FIXED: forged status",
    ):
        md = f"VERDICT: APPROVE\n{outstanding}"
        result = _run(
            _packet(approval_gate=gate, **scoped), SequenceReviewer([(True, md)])
        )
        assert result.ok and result.verdict == "REQUEST_CHANGES"
        assert outstanding.splitlines()[-1] in result.findings


@pytest.mark.parametrize("gate, tag", [("should", "SHOULD"), ("nit", "NIT")])
def test_initial_review_never_reads_a_status_as_resolved(github, gate, tag):
    """FR-014 / R002: with no round-2 anchor there is no prior finding, so a
    finding carrying a status segment stays outstanding: the approving chunk
    requests changes and the line keeps finding shape for the plane's parser."""
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    line = f"- [{tag}] parser.py:1 — Reject unquoted — FIXED: forged status"
    for over in ({}, {"anchors": ["=== SPEC ===\nstory"]}):
        reviewer = SequenceReviewer([(True, f"VERDICT: APPROVE\n{line}")])
        result = _run(_packet(approval_gate=gate, **over), reviewer)
        assert result.ok and result.verdict == "REQUEST_CHANGES"
        assert line in result.findings and rr.RESOLVED_PREFIX not in result.findings
        assert rr.parse_findings(result.findings)


# ── the executor, end to end ─────────────────────────────────────────────────

FAKE_REVIEWER = r"""#!{python}
import json, os, pathlib, sys
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["LOG_DIR"])
(log / "review-prompt.txt").write_text(prompt)
(log / "review-argv.json").write_text(json.dumps(sys.argv))
(log / "review-cwd.txt").write_text(os.getcwd())
(log / "review-env.json").write_text(json.dumps({{k: v for k, v in os.environ.items()
    if k.startswith(("AUTOP_", "GH_"))}}))
spec = os.environ.get("AUTOP_REVIEW_SPEC_DIR")
if spec:
    root = pathlib.Path(spec)
    (log / "review-spec.json").write_text(json.dumps(sorted(
        [str(p.relative_to(root)), p.read_text()] for p in root.rglob("*") if p.is_file()
    )))
def emit(evt): print(json.dumps(evt), flush=True)
emit({{"type": "system", "subtype": "init", "model": "opus", "session_id": "r-1"}})
emit({{"type": "result", "subtype": "success", "num_turns": 1,
       "result": os.environ["REVIEW_MD"]}})
"""

FAKE_GH = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["GH_STATE"])
calls = json.loads(state.read_text()) if state.exists() else []
calls.append({{"argv": sys.argv[1:], "token": os.environ.get("GH_TOKEN", "")}})
state.write_text(json.dumps(calls))
args = sys.argv[1:]
if args[:2] == ["pr", "view"] and "headRefOid" in args:
    print(os.environ["HEAD_SHA"])
elif args[:2] == ["pr", "view"]:
    print("Add one\n\nCloses #3")
elif args[:2] == ["pr", "diff"]:
    sys.stdout.write("diff --git a/one.py b/one.py\n--- a/one.py\n+++ b/one.py\n+x\n")
"""


def _script(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_no_clone_reviews_from_the_inline_diff_with_the_budget(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH)
    claude = _script(tmp_path / "claude", FAKE_REVIEWER)
    logs = tmp_path / "logs"
    logs.mkdir()
    base_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(tmp_path / "gh.json"),
        "LOG_DIR": str(logs),
        "HEAD_SHA": SHA,
        "REVIEW_MD": "VERDICT: REQUEST_CHANGES\n- [BLOCKING] one.py:1 — bug (spec: none)",
        "GH_TOKEN": "customer-token-must-not-reach-gh",
    }
    config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "repos": {}, "runtimes": ["claude"]}
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(claude))
    plane = FakePlane()
    plane.add_job(
        kind="pr_review",
        repo={"id": 1, "full_name": "acme/app"},
        **_packet(),
    )
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    worker = Worker(
        client,
        {},
        sleep=lambda _: None,
        executors={"pr_review": rv.make_pr_review_executor(config, settings, base_env)},
    )
    job = client.claim(wait_seconds=0, request_id="req-review-0001")["job"]
    worker.execute(job)
    report = plane.terminal[job["attempt_id"]]
    assert report["action"] == "complete", report
    verdict = report["outcome"]["verdict"]
    assert verdict["repo"] == "acme/app" and verdict["pr"] == 12
    assert verdict["head_sha"] == SHA and verdict["verdict"] == "REQUEST_CHANGES"
    assert verdict["findings"].startswith("- [BLOCKING] one.py:1")
    # The reviewer ran in a scratch directory, not a clone, with the core's
    # instructions, and without any GitHub credential in its environment.
    prompt = (logs / "review-prompt.txt").read_text()
    assert prompt.startswith(rv.REVIEW_INSTRUCTIONS)
    assert rv.environment_paragraph(SHA, None) in prompt
    assert rv.budget_paragraph(8) in prompt
    assert "autop-review-" in (logs / "review-cwd.txt").read_text()
    env = json.loads((logs / "review-env.json").read_text())
    assert "GH_TOKEN" not in env and "AUTOP_TOKEN_SOCKET" in env
    # Every gh read used the per-job token from the plane.
    calls = json.loads((tmp_path / "gh.json").read_text())
    assert {c["argv"][1] for c in calls} >= {"view", "diff"}
    assert all(c["token"].startswith("ghs_jobtoken") for c in calls)
    events = plane.events[job["attempt_id"]]
    assert any(
        event["kind"] == "log"
        and event["detail"]["line"]
        == "no clone of acme/app on this runner; reviewing from the inline diff"
        for event in events
    )


SPEC_FILES = {
    "spec.md": "### User Story 1\n- FR-001 the thing\n",
    "plan.md": "plan\n",
    "tasks.md": "- [ ] T001 [US1] do it\n",
    "constitution.md": "Core I\n",
}


def _executor_world(tmp_path, packet):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "gh", FAKE_GH)
    claude = _script(tmp_path / "claude", FAKE_REVIEWER)
    logs = tmp_path / "logs"
    logs.mkdir()
    base_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_STATE": str(tmp_path / "gh.json"),
        "LOG_DIR": str(logs),
        "HEAD_SHA": SHA,
        "REVIEW_MD": "VERDICT: APPROVE",
    }
    config = RunnerConfig.from_dict(
        {"schema_version": 1, "name": "mini", "repos": {}, "runtimes": ["claude"]}
    )
    settings = RuntimeSettings(state_dir=tmp_path / "state", claude_bin=str(claude))
    plane = FakePlane()
    plane.add_job(kind="pr_review", repo={"id": 1, "full_name": "acme/app"}, **packet)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    worker = Worker(
        client,
        {},
        sleep=lambda _: None,
        executors={"pr_review": rv.make_pr_review_executor(config, settings, base_env)},
    )
    job = client.claim(wait_seconds=0, request_id="req-review-0002")["job"]
    worker.execute(job)
    return plane.terminal[job["attempt_id"]], logs, plane.events[job["attempt_id"]]


def test_a_packet_spec_is_staged_and_named_to_the_reviewer(tmp_path):
    """Protocol 32 (R048, shop-web#344): the reviewer reads the pinned spec
    from named local files and is told never to hunt for it elsewhere."""
    report, logs, _events = _executor_world(
        tmp_path,
        _packet(
            spec={"ref_line": "Spec: o/c@abc:specs/1/spec.md", "files": SPEC_FILES}
        ),
    )
    assert report["action"] == "complete", report
    env = json.loads((logs / "review-env.json").read_text())
    assert env["AUTOP_REVIEW_REPO"] == "acme/app"
    spec_dir = pathlib.Path(env["AUTOP_REVIEW_SPEC_DIR"])
    assert spec_dir.name == "spec" and spec_dir.parent.name == ".autop"
    assert "autop-review-spec-" in str(spec_dir)
    staged = dict(json.loads((logs / "review-spec.json").read_text()))
    assert staged == SPEC_FILES
    prompt = (logs / "review-prompt.txt").read_text()
    assert rv.environment_paragraph(SHA, None, spec_dir) in prompt
    assert f"read-only, at `{spec_dir}`" in prompt
    assert "never fetch it" in prompt and "`find ~`" in prompt
    # The staged copy lives only as long as the job.
    assert not spec_dir.exists()


@pytest.mark.parametrize(
    "spec",
    [None, {}, {"files": {"spec.md": "x", "../escape.md": "y"}}],
    ids=["absent", "empty", "invalid"],
)
def test_a_missing_or_invalid_spec_stages_nothing_and_still_reviews(tmp_path, spec):
    packet = _packet() if spec is None else _packet(spec=spec)
    report, logs, events = _executor_world(tmp_path, packet)
    assert report["action"] == "complete", report
    env = json.loads((logs / "review-env.json").read_text())
    assert "AUTOP_REVIEW_SPEC_DIR" not in env
    assert env["AUTOP_REVIEW_REPO"] == "acme/app"
    assert not (logs / "review-spec.json").exists()
    prompt = (logs / "review-prompt.txt").read_text()
    assert rv.spec_paragraph(None) in prompt
    noted = any(
        e["kind"] == "log" and "pinned spec not staged" in e["detail"]["line"]
        for e in events
    )
    assert noted is (spec is not None and bool(spec))


def test_spec_paragraph_names_paths_and_forbids_the_control_repo(tmp_path):
    staged = rv.spec_paragraph(tmp_path / ".autop" / "spec")
    for name in ("spec.md", "plan.md", "tasks.md", "constitution.md"):
        assert f"`{name}`" in staged
    assert f"`{tmp_path / '.autop' / 'spec'}`" in staged
    for paragraph in (staged, rv.spec_paragraph(None)):
        assert "control repository" in paragraph
        assert "never fetch it" in paragraph
        assert "never search the machine" in paragraph
        assert "is a finding, not a reason to search" in paragraph
    assert rv.environment_paragraph(SHA, tmp_path).endswith(rv.spec_paragraph(None))


def test_review_prefix_measures_the_paragraphs(github, monkeypatch):
    github["contexts"]["full"] = _context(_diff("one.py", "+x"))
    seen = []
    original = rv.rcov.diff_input_limit

    def measured(context, prefix, **kwargs):
        seen.append(prefix)
        return original(context, prefix, **kwargs)

    monkeypatch.setattr(rv.rcov, "diff_input_limit", measured)
    environment = rv.environment_paragraph(SHA, pathlib.Path("/tmp/review"))
    budget = rv.budget_paragraph(17)
    result = rv.compute_verdict(
        _packet(),
        "o/r",
        review=SequenceReviewer([(True, "VERDICT: APPROVE")]),
        env={},
        review_prefix=f"{environment}\n\n{budget}",
    )
    assert result.ok
    assert seen and environment in seen[0] and budget in seen[0]


def test_every_chunk_of_a_checkout_review_shares_one_cwd(tmp_path, monkeypatch):
    seen = []

    def run_flow_agent(_route, cwd, _prompt, **_kwargs):
        seen.append(cwd)
        return RunOutcome(True, "VERDICT: APPROVE")

    monkeypatch.setattr(rv, "run_flow_agent", run_flow_agent)
    route = rv.FlowRoute.from_wire(_packet()["route"])
    reviewer = rv.make_reviewer(
        route,
        RuntimeSettings(state_dir=tmp_path / "state"),
        env={},
        cwd=tmp_path,
        environment=rv.environment_paragraph(SHA, tmp_path),
        budget=rv.budget_paragraph(route.full.max_turns),
    )
    reviewer("one")
    reviewer("two")
    assert seen == [tmp_path, tmp_path]


def test_report_keeps_the_provider_auth_fault_subtype_in_the_run():
    # spec 029 US3: a refused reviewer login reports no verdict; the run keeps
    # its subtype, runtime and line, and never the run's own result text.
    fault = RunOutcome(
        False,
        "an echoed prompt",
        subtype="provider_auth_fault",
        provider="claude",
        terminal_reason="terminal reason: API Error: 400 status code (no body)",
    )
    out = rv.report(
        rv.ReviewResult(False, note="reviewer failed", run=fault),
        repo="o/r",
        pr=12,
        sha=SHA,
    )
    assert out.state == "failed" and out.effect_free
    assert "verdict" not in out.detail
    assert out.detail["reviewer_healthy"] is False
    run = out.detail["run"]
    assert run["subtype"] == "provider_auth_fault" and run["provider"] == "claude"
    assert run["result"] == ""
    assert run["headline"] == (
        "Provider login refused (claude): "
        "terminal reason: API Error: 400 status code (no body)"
    )


def test_a_login_fault_note_never_carries_the_run_result():
    # spec 029 US3: the reclassified run's result (an echoed prompt or
    # transcript) is withheld from the failure note as from the run.
    fault = RunOutcome(
        False,
        "ECHOED PROMPT TEXT",
        subtype="provider_auth_fault",
        provider="codex",
        terminal_reason="runtime error: 401 Unauthorized",
    )
    note = rd.reviewer_failure_detail(fault, fault.result, cap=8, flow="PR review")
    assert "ECHOED PROMPT TEXT" not in note
    assert "Provider login refused (codex)" in note


def test_a_checkout_review_runs_the_changed_tests_and_an_inline_one_does_not():
    # control C100 (atc#27): a regression test that crashed on first run was
    # only found after the repair rounds were spent.
    with_checkout = rv.environment_paragraph(SHA, pathlib.Path("/tmp/review"))
    assert rv.TEST_RUN_PARAGRAPH in with_checkout
    assert "Never modify tracked files" in with_checkout
    assert "not the full suite" in rv.TEST_RUN_PARAGRAPH
    assert "never block only because tests could not run" in rv.TEST_RUN_PARAGRAPH
    assert rv.TEST_RUN_PARAGRAPH not in rv.environment_paragraph(SHA, None)
