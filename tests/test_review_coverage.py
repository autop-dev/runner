"""Adaptive review coverage and runtime-safe inputs (core 307aa9d, #416).

Ports the core's test_pr_review.py / test_pre_review.py / test_pre_review_config
cases for #409 to the runner seam: the reviewer is a callable and the two
GitHub reads are monkeypatched (see test_review.py). Since core 3ad2da6 the
core reserves three calls per chunk in comment mode and five in Reviewer-App
mode; Autop is always Reviewer-App mode (five), so the budgets below are
scaled to keep each scenario's shape.
"""

from __future__ import annotations

import pytest

from autop_runner.executor import pre_review as prv
from autop_runner.executor import review as rv
from autop_runner.executor import review_coverage as rcov
from autop_runner.executor import review_diff as rd
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.settings import RuntimeSettings
from tests.test_review import (
    SHA,
    SequenceReviewer,
    _context,
    _diff,
    _packet,
)
from tests.test_review import github as github  # the fixture


def _run(packet, reviewer, **kw):
    return rv.compute_verdict(packet, "o/r", review=reviewer, env={}, **kw)


def test_utf16_units_count_a_surrogate_pair_twice():
    assert rcov.input_units("a😀") == 3
    clipped = rcov.clip_input_units("😀" * 1_000, 400)
    assert rcov.input_units(clipped) <= 400
    assert "truncated by the receiver" in clipped


def test_the_input_cap_keeps_a_positive_margin_below_the_runtime_limit():
    assert rcov.REVIEW_RUNTIME_INPUT_MAX_CHARS == 1_048_576
    assert rcov.REVIEW_INPUT_MAX_CHARS == 1_048_576 - 65_536
    assert rcov.input_max_chars(0) == 1_048_575
    settings = RuntimeSettings.from_env(
        {"AUTOP_REVIEW_INPUT_SAFETY_MARGIN_CHARS": "1000"}
    )
    assert settings.review_input_max_chars == 1_047_576
    default = RuntimeSettings.from_env({"AUTOP_REVIEW_INPUT_SAFETY_MARGIN_CHARS": "0"})
    assert default.review_input_max_chars == rcov.REVIEW_INPUT_MAX_CHARS


def test_runtime_safe_context_trims_only_what_precedes_the_diff():
    diff = "=== DIFF ===\n" + _diff("a.py", "+x")
    context = "PR #1\n\n" + "b" * 5_000 + "\n" + diff
    safe = rcov.runtime_safe_context(context, max_chars=500)
    assert safe.endswith(diff)
    assert rcov.input_units(safe.rpartition("\n=== DIFF ===\n")[0]) < 500


def test_coalesces_complete_files_before_spending_budget(github):
    """A small overrun is solved by larger safe chunks, not an empty verdict."""
    paths = ["first.py", "second.py", "third.py"]
    diffs = [
        _diff(p, "+" + letter * 80) for p, letter in zip(paths, "abc", strict=True)
    ]
    github["contexts"]["full"] = _context("".join(diffs))
    max_bytes = max(len(d.encode()) for d in diffs) + 1
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    # Five calls per chunk: 10 permits two chunks; the configured size gives three.
    result = _run(
        _packet(
            files=paths, limits={"max_diff_bytes": max_bytes, "max_invocations": 10}
        ),
        reviewer,
    )
    assert len(reviewer.contexts) == 1
    assert all(p in reviewer.contexts[0] for p in paths)
    assert result.ok and result.verdict == "APPROVE" and result.coverage is None


def test_preflights_the_utf16_runtime_input_cap(github, monkeypatch):
    """Non-BMP diff content is measured as runtime UTF-16 units before review."""
    monkeypatch.setattr(rv, "task_packet", lambda *a, **k: "")
    paths = ["first.py", "second.py", "third.py"]
    github["contexts"]["full"] = _context(
        "".join(_diff(p, "+" + "😀" * 20) for p in paths)
    )
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")] * 3)
    result = _run(
        _packet(files=paths, limits={"max_diff_bytes": 10_000, "max_invocations": 15}),
        reviewer,
        input_max_chars=900,
    )
    # Split below the cap (the whole diff would not fit one input) and still
    # complete: every path reviewed, no coverage shortfall.
    assert len(reviewer.contexts) > 1
    assert all(rcov.input_units(c) <= 900 for c in reviewer.contexts)
    assert all(p in "\n".join(reviewer.contexts) for p in paths)
    assert result.verdict == "APPROVE" and result.coverage is None


def test_keeps_safe_chunks_and_records_runtime_cap_omissions(github, monkeypatch):
    """Runtime-only shortfalls keep safe coverage and name the omitted paths."""
    cap = 10_000
    paths = ["preflight.py", "annotation.py", "safe.py"]
    github["contexts"]["full"] = _context(_diff("safe.py", "+SAFE_MARKER"))
    chunks = [
        rd.ReviewChunk(_context(_diff(p, f"+{marker}")), f"+{marker}", (p,))
        for p, marker in zip(
            paths, ("PREFLIGHT_MARKER", "ANNOTATION_MARKER", "SAFE_MARKER"), strict=True
        )
    ]
    monkeypatch.setattr(rd, "review_chunks", lambda *a, **k: (chunks, ""))
    measure = rcov.input_units

    def measured(text):
        annotated = "=== FILES NOT REVIEWED" in text
        if "PREFLIGHT_MARKER" in text and not annotated:
            return cap + 1
        if "ANNOTATION_MARKER" in text and annotated:
            return cap + 1
        return measure(text)

    monkeypatch.setattr(rcov, "input_units", measured)
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(files=paths, limits={"max_invocations": 15}),
        reviewer,
        input_max_chars=cap,
    )
    assert len(reviewer.contexts) == 1
    assert "SAFE_MARKER" in reviewer.contexts[0]
    assert "PREFLIGHT_MARKER" not in reviewer.contexts[0]
    assert "ANNOTATION_MARKER" not in reviewer.contexts[0]
    assert '"preflight.py"' in reviewer.contexts[0]
    assert '"annotation.py"' in reviewer.contexts[0]
    assert result.verdict == "REQUEST_CHANGES"
    assert result.coverage == {"unreviewed_paths": ["preflight.py", "annotation.py"]}


def test_partially_reviews_when_safe_coalescing_still_exceeds_budget(github):
    """The available calls give a visible non-approval and a durable shortfall."""
    paths = ["first.py", "second.py", "third.py"]
    diffs = [
        _diff(p, "+" + letter * 10_000) for p, letter in zip(paths, "abc", strict=True)
    ]
    github["contexts"]["full"] = _context("".join(diffs))
    max_bytes = max(len(d.encode()) for d in diffs) + 1
    reviewer = SequenceReviewer([(True, "VERDICT: APPROVE")])
    result = _run(
        _packet(
            files=paths, limits={"max_diff_bytes": max_bytes, "max_invocations": 5}
        ),
        reviewer,
        input_max_chars=50_000,
    )
    assert len(reviewer.contexts) == 1
    assert "partial coverage" in reviewer.contexts[0].lower()
    assert result.ok and result.verdict == "REQUEST_CHANGES"
    assert result.coverage == {
        "required_invocations": 15,
        "invocation_limit": 5,
        "unreviewed_paths": ["third.py"],
    }
    wire = rv.report(result, repo="o/r", pr=12, sha=SHA).detail["verdict"]
    assert wire["verdict"] == "REQUEST_CHANGES"
    assert wire["review_coverage"] == result.coverage


def test_partial_subset_prefers_restricted_then_source_paths():
    def chunk(path, size):
        return rd.ReviewChunk("", "+" + "x" * size, (path,))

    ranked = sorted(
        enumerate(
            [
                chunk("docs/a.md", 900),
                chunk("src/b.py", 10),
                chunk("migrations/1.sql", 5),
            ]
        ),
        key=lambda item: rcov.chunk_priority(item[1], item[0]),
    )
    assert [c.paths[0] for _i, c in ranked] == [
        "migrations/1.sql",
        "src/b.py",
        "docs/a.md",
    ]


def test_partial_review_job_coverage_bounds_untrusted_path_state():
    coverage = rcov.job_coverage(12, 8, ("generated/" + "x" * 20_000, "src/app.py"))
    assert coverage == {
        "required_invocations": 12,
        "invocation_limit": 8,
        "unreviewed_paths": ["src/app.py"],
        "unreviewed_paths_omitted": 1,
    }


# ── pre_review ───────────────────────────────────────────────────────────────


def _emoji_diff(path):
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        + "+😀" * 24
        + "\n"
    )


@pytest.fixture
def pre_reads(monkeypatch):
    paths = ["first.py", "second.py", "third.py"]
    context = "PR #1\n\n=== DIFF ===\n" + "".join(_emoji_diff(p) for p in paths)
    monkeypatch.setattr(rd, "build_context", lambda *a, **k: context)
    monkeypatch.setattr(rd, "pr_head_sha", lambda *a, **k: SHA)
    return paths


def _pre(tmp_path, review, **packet):
    from tests.test_pre_review import PRE, _ctx

    base = {"pr": {"number": 12, "head_sha": SHA, "branch": "feat/x"}, "route": PRE}
    base.update(packet)
    return prv.compute_pre_review(
        base, "o/r", review=review, repair=_ctx(tmp_path), env={}, input_max_chars=250
    )


def test_pre_review_splits_runtime_safe_complete_file_chunks(pre_reads, tmp_path):
    """A large draft is never handed to the runtime as one oversized input."""
    seen = []

    def review(context, *, kind):
        seen.append(context)
        return RunOutcome(True, "VERDICT: APPROVE\n- [NIT] first.py:1 — note")

    block = _pre(tmp_path, review, files=pre_reads, limits={"max_diff_bytes": 10_000})
    assert len(seen) == 3
    assert all(rcov.input_units(c) <= 250 for c in seen)
    assert block["result"] == "verdict" and block["verdict"] == "APPROVE"
    assert "[NIT] first.py:1 — note" in block["body"]


def test_pre_review_fails_open_before_an_over_budget_chunk_plan(pre_reads, tmp_path):
    """A hostile multi-chunk draft cannot monopolise a worker's provider calls."""
    block = _pre(
        tmp_path,
        lambda c, kind: pytest.fail("reviewed"),
        files=pre_reads,
        limits={"max_diff_bytes": 10_000, "max_invocations": 2},
    )
    assert block["result"] == "fail_open"
    assert block["reason"] == (
        "pre-review requires 6 provider invocations but the configured limit is 2"
    )


def test_pre_review_without_a_manifest_fails_open(pre_reads, tmp_path):
    block = _pre(tmp_path, lambda c, kind: pytest.fail("reviewed"), files=None)
    assert block["reason"] == "could not enumerate changed files for input preflight"


def test_pre_review_never_sends_a_partial_file(pre_reads, tmp_path):
    block = _pre(
        tmp_path,
        lambda c, kind: pytest.fail("reviewed"),
        files=pre_reads,
        limits={"max_diff_bytes": 50},
    )
    assert "no reviewable file" in block["reason"]
    assert all(path in block["reason"] for path in pre_reads)
