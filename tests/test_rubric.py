"""Severity parsing is the loop's brake: only BLOCKING may trigger a fix run.

Ported verbatim from the core's tests/test_review_rubric.py (D35 renames only)."""

import pytest

from autop_runner.executor import rubric as rr

REVIEW = """VERDICT: REQUEST_CHANGES
Some preamble the model added.
- [BLOCKING] app.py:12 — handler returns 200 on failure (spec: FR-002)
- [SHOULD] app.py:40 — extract helper (spec: none)
- [nit] README.md:1 — typo (spec: none)
* [Blocking] tests/test_x.py:3 — scenario US1-scenario-2 has no test (spec: US1-scenario-2)
OUT-OF-SCOPE: US2 delete path untested — not this story.
- this line has no severity tag
"""


def test_parse_findings_reads_tags_case_insensitively_and_skips_untagged():
    found = rr.parse_findings(REVIEW)
    assert [f.severity for f in found] == ["BLOCKING", "SHOULD", "NIT", "BLOCKING"]
    assert found[0].text.startswith("app.py:12")


def test_spec_defect_citation_parses_as_finding():
    finding = (
        "- [BLOCKING] auth.py:12 — existing rows lose access — NOT FIXED (spec: defect)"
    )
    parsed = rr.parse_findings(finding)
    assert len(parsed) == 1 and parsed[0].severity == "BLOCKING"
    assert rr.has_gated(finding, "blocking")
    assert (
        rr.mark_resolved(
            finding,
            frozenset({"auth.py:12 — existing rows lose access (spec: defect)"}),
        )
        == finding
    )


def test_unparsed_severity_detects_a_malformed_blocker_beside_valid_findings():
    review = (
        "1. [BLOCKING] app.py:12 — numbered finding escaped the rubric parser\n"
        "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
    )
    assert rr.has_unparsed_severity(review)
    assert rr.finding_texts(review) == [
        "app.py:12 — numbered finding escaped the rubric parser",
        "app.py:40 — extract helper (spec: none)",
    ]
    assert not rr.has_unparsed_severity("- [SHOULD] app.py:40 — extract helper")
    assert not rr.has_unparsed_severity(
        "No [BLOCKING] findings remain.\n- [SHOULD] app.py:40 — extract helper"
    )
    fenced = (
        "~~~markdown\n1. [BLOCKING] example only\n~~~\n"
        "- [SHOULD] app.py:40 — extract helper"
    )
    assert not rr.has_unparsed_severity(fenced)
    assert rr.finding_texts(fenced) == ["app.py:40 — extract helper"]


def test_decorated_blocker_is_parsed_beside_a_valid_non_blocking_finding():
    review = (
        "- **[BLOCKING]** app.py:12 — decorated blocker (spec: none)\n"
        "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
    )

    assert [finding.severity for finding in rr.parse_findings(review)] == [
        "BLOCKING",
        "SHOULD",
    ]
    assert rr.has_blocking(review)
    assert not rr.has_unparsed_severity(review)
    assert rr.finding_texts(review) == [
        "app.py:12 — decorated blocker (spec: none)",
        "app.py:40 — extract helper (spec: none)",
    ]
    fenced = "~~~markdown\n- **[BLOCKING]** illustrative only\n~~~\n" + review
    assert [finding.severity for finding in rr.parse_findings(fenced)] == [
        "BLOCKING",
        "SHOULD",
    ]


def test_triple_emphasis_blocker_is_parsed_beside_a_valid_non_blocking_finding():
    """`***[BLOCKING]***` and `___[BLOCKING]___` are valid bold-italic tags. If
    either evaded both parsers, a review carrying one beside a parsed SHOULD
    would be consumed as non-blocking."""
    for decor in ("***", "___"):
        review = (
            f"- {decor}[BLOCKING]{decor} app.py:12 — decorated blocker (spec: none)\n"
            "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
        )
        assert [f.severity for f in rr.parse_findings(review)] == ["BLOCKING", "SHOULD"]
        assert rr.has_blocking(review)
        assert not rr.has_unparsed_severity(review)
        assert (
            rr.finding_texts(review)[0] == "app.py:12 — decorated blocker (spec: none)"
        )
    # Mismatched or over-long decoration is still not a finding, but is still a
    # severity line the fail-closed detector must report.
    odd = "- ***[BLOCKING]** app.py:1 — mismatched (spec: none)\n- [SHOULD] x (spec: none)\n"
    assert not rr.has_blocking(odd)
    assert rr.has_unparsed_severity(odd)


def test_blocking_only_returns_just_blocking_lines():
    out = rr.blocking_only(REVIEW)
    assert out.splitlines() == [
        "- [BLOCKING] app.py:12 — handler returns 200 on failure (spec: FR-002)",
        (
            "- [BLOCKING] tests/test_x.py:3 — scenario US1-scenario-2 has no test "
            "(spec: US1-scenario-2)"
        ),
    ]
    assert rr.has_blocking(REVIEW)
    assert rr.blocking_only("VERDICT: APPROVE\n- [NIT] x") == ""
    assert not rr.has_blocking("- [SHOULD] y")


def test_compliance_table_extracts_between_markers():
    body = (
        "Summary\n\n<!-- autop-compliance -->\n| ID | Evidence | Status |\n"
        "| FR-001 | tests/test_w.py::test_create | PASS |\n<!-- /autop-compliance -->\nmore"
    )
    table = rr.compliance_table(body)
    assert table.startswith("| ID | Evidence | Status |")
    assert "FR-001" in table and "more" not in table
    assert rr.compliance_table("no table") == ""


@pytest.mark.parametrize("verdict", ["APPROVE", "REQUEST_CHANGES", "SKIPPED"])
def test_pre_review_marker_round_trips(verdict):
    m = rr.pre_review_marker(verdict, "a" * 40)
    assert m == f"<!-- autop-pre-review verdict={verdict} commit={'a' * 40} -->"
    assert rr.parse_pre_review_marker(f"x\n{m}\ny") == (verdict, "a" * 40)
    assert rr.parse_pre_review_marker("nothing") is None


def test_pre_review_marker_rejects_unknown_verdicts():
    marker = rr.pre_review_marker("UNKNOWN", "a" * 40)
    assert rr.parse_pre_review_marker(marker) is None


def test_spec_block_sections_and_placement():
    block = rr.spec_block(
        ref_line="Spec: o/r@" + "b" * 40 + ":specs/001-x/spec.md#user-story-1",
        story="### User Story 1 - X (Priority: P1)\nGiven… When… Then…",
        requirements="- **FR-001**: must",
        constitution="# Constitution\n- No secrets in logs",
        compliance="| FR-001 | test | PASS |",
    )
    assert block.startswith("=== SPEC ===")
    for heading in (
        "--- Constitution ---",
        "--- User story under review ---",
        "--- Functional requirements & success criteria ---",
        "--- Coder's compliance table (a CLAIM to verify, not evidence) ---",
    ):
        assert heading in block
    ctx = "PR #1 in o/r\n\ntitle\n\n=== DIFF ===\n+x"
    merged = rr.with_spec_block(ctx, block)
    assert merged.index("=== SPEC ===") < merged.index("=== DIFF ===")
    assert merged.endswith("=== DIFF ===\n+x")
    assert rr.with_spec_block("no diff marker", block).endswith(block)


def test_legacy_acceptance_and_block():
    body = "## Problem\np\n\n## Acceptance criteria\n- [ ] a\n- [ ] b\n\n## Links\nl"
    acc = rr.legacy_acceptance(body)
    assert acc.splitlines() == ["- [ ] a", "- [ ] b"]
    block = rr.spec_block(
        ref_line="",
        story="",
        requirements="",
        constitution="",
        compliance="",
        legacy_acceptance=acc,
    )
    assert "--- Acceptance criteria (issue body; no pinned spec) ---" in block
    assert "--- User story under review ---" not in block


def test_rubric_text_names_the_contract():
    for needle in (
        "VERDICT: APPROVE",
        "VERDICT: REQUEST_CHANGES",
        "[BLOCKING|SHOULD|NIT]",
        "REQUEST_CHANGES if and only if",
        "OUT-OF-SCOPE:",
        "APPROVE when no BLOCKING finding remains",
    ):
        assert needle in rr.RUBRIC


def test_rubric_limits_own_test_robustness_for_every_gate():
    sentence = (
        "Robustness of the PR's own tests, checkers or scripts against hypothetical "
        "inputs that no spec scenario, FR or SC names is at most a SHOULD; a named "
        "scenario with no test stays BLOCKING."
    )
    for gate in rr.GATES:
        assert sentence in rr.rubric_for(gate)


def test_rubric_keeps_verdict_contract_and_untested_scenario_blocking():
    assert rr.RUBRIC.startswith(
        "Verdict contract: your FIRST line must be exactly `VERDICT: APPROVE` or "
        "`VERDICT: REQUEST_CHANGES` — nothing else on that line."
    )
    assert (
        "`- [BLOCKING|SHOULD|NIT] <file>:<line> — <finding> "
        "(spec: FR-002 | SC-001 | US2-scenario-3 | constitution:<principle> | none)`"
        in rr.RUBRIC
    )
    assert "a scenario with no test. Robustness" in rr.RUBRIC
    assert "a named scenario with no test stays BLOCKING." in rr.RUBRIC
    assert "only on a line starting `OUT-OF-SCOPE:` — never as a finding" in rr.RUBRIC


def test_rubric_never_blocks_on_human_only_visual_evidence():
    # The Apps cannot upload inline PR attachments (no public API), so a
    # BLOCKING finding for one deadlocks the repair loop; the job's local
    # captures are the visual proof (control C41, C80).
    for needle in (
        "captured and inspected locally",
        "inline PR image attachment",
        "only a human can supply",
        "is never BLOCKING",
    ):
        assert needle in rr.RUBRIC


def test_rubric_trusts_githubs_documented_response_types():
    # atc#92 spent six rounds as each review found a narrower type confusion
    # in GitHub responses (`int(True)`, a non-string `repository_url`); those
    # are at most SHOULD, real outages and bad bodies stay in scope (C54).
    for needle in (
        "GitHub's documented API response shapes are trusted",
        "wrong JSON type",
        "is at most a SHOULD, even where the spec requires failing closed",
        "outages, error statuses, non-JSON bodies and absent fields stay in scope",
    ):
        assert needle in rr.RUBRIC


# The default rubric after the approval gate, with main's C41/C80 visual-evidence
# sentence, C54 GitHub-shape sentence, and spec 089's own-test robustness sentence.
TODAY_RUBRIC = (
    "Verdict contract: your FIRST line must be exactly `VERDICT: APPROVE` or "
    "`VERDICT: REQUEST_CHANGES` — nothing else on that line. APPROVE when no "
    "BLOCKING finding remains; list SHOULD and NIT items for the human. Then one "
    "finding per line, exactly in this shape:\n"
    "`- [BLOCKING|SHOULD|NIT] <file>:<line> — <finding> (spec: FR-002 | SC-001 | "
    "US2-scenario-3 | constitution:<principle> | none)`\n"
    "BLOCKING = a spec scenario, FR or SC not satisfied; a constitution principle "
    "violated; a correctness, security or data-loss bug; a scenario with no test. "
    "Robustness of the PR's own tests, checkers or scripts against hypothetical "
    "inputs that no spec scenario, FR or SC names is at most a SHOULD; a named "
    "scenario with no test stays BLOCKING. "
    "SHOULD = a real improvement that is not required to merge. NIT = style. "
    "The verdict is REQUEST_CHANGES if and only if at least one finding is "
    "BLOCKING. Anything about another user story or a stated non-goal may appear "
    "only on a line starting `OUT-OF-SCOPE:` — never as a finding. Verify the "
    "coder's compliance table against the diff; it is a claim, not evidence. "
    "Visual or screenshot proof is satisfied by screenshots the job captured "
    "and inspected locally; a missing CI screenshot artifact or inline PR "
    "image attachment, or any evidence only a human can supply (such as a "
    "maintainer upload), is never BLOCKING — at most a SHOULD or NIT. "
    "GitHub's documented API response shapes are "
    "trusted: a finding that needs GitHub to return a field of the wrong JSON "
    "type (a boolean or fractional number, a non-string URL, an object where a "
    "list is documented) is at most a SHOULD, even where the spec requires "
    "failing closed on unreadable state; outages, error statuses, non-JSON "
    "bodies and absent fields stay in scope. Do not restate the diff."
)


def test_rubric_for_each_gate_names_the_contract():
    """Control spec 018: the two verdict sentences follow the gate; the
    default is today's rubric byte for byte."""
    assert rr.GATES == ("blocking", "should", "nit")
    assert rr.rubric_for("blocking") == rr.RUBRIC == TODAY_RUBRIC
    sentences = {
        "blocking": (
            "APPROVE when no BLOCKING finding remains; list SHOULD and NIT items for "
            "the human.",
            "at least one finding is BLOCKING.",
        ),
        "should": (
            "APPROVE when no BLOCKING or SHOULD finding remains; list NIT items for "
            "the human.",
            "at least one finding is BLOCKING or SHOULD.",
        ),
        "nit": (
            "APPROVE only when no finding remains.",
            "at least one finding is BLOCKING, SHOULD or NIT.",
        ),
    }
    for gate, (approve, verdict) in sentences.items():
        text = rr.rubric_for(gate)
        assert approve in text
        assert f"The verdict is REQUEST_CHANGES if and only if {verdict}" in text
        # Everything else is unchanged: only the two sentences differ.
        assert text.replace(approve, "").replace(verdict, "") == (
            TODAY_RUBRIC.replace(sentences["blocking"][0], "").replace(
                sentences["blocking"][1], ""
            )
        )
    for value in (None, "", "major", 13, "BLOCKING"):
        assert rr.normalise_gate(value) == "blocking"
    assert rr.normalise_gate(" Should ") == "should"
    assert rr.normalise_gate("NIT") == "nit"
    assert rr.rubric_for("major") == rr.RUBRIC


def test_gated_helpers_follow_each_gate():
    md = "- [SHOULD] a.py:1 — rename\n- [NIT] b.py:2 — spacing"
    assert rr.gated_severities("blocking") == {"BLOCKING"}
    assert rr.gated_severities("should") == {"BLOCKING", "SHOULD"}
    assert rr.gated_severities("nit") == {"BLOCKING", "SHOULD", "NIT"}
    assert not rr.has_gated(md, "blocking")
    assert rr.has_gated(md, "should") and rr.has_gated(md, "nit")
    assert not rr.has_gated("- [NIT] b.py:2 — spacing", "should")
    assert rr.has_gated("- [BLOCKING] a.py:1 — bug", "blocking")
    assert [rr.gate_label(g) for g in rr.GATES] == [
        "BLOCKING",
        "BLOCKING or SHOULD",
        "BLOCKING, SHOULD or NIT",
    ]


def test_resolved_status_reports_never_reach_a_gate():
    """R002: a scoped re-review's FIXED / DECLINE ACCEPTED report of a prior
    finding — opening the description or after a restatement of it — is not an
    outstanding finding; NOT FIXED, no status, or a status after other prose
    at that location still is."""
    resolved = [
        "a.py:1 — FIXED",
        "a.py:1 — rename the helper — FIXED",
        "a.py:1 — FIXED: renamed in the second commit",
        "a.py:1 — **DECLINE ACCEPTED** (spec: none)",
        "a.py:1 - FIXED",
        "a.py:1 \u2013 FIXED.",
        "a.py:1 — FIXED (`29f8861`): guard added",
        "a.py:1 — FIXED (spec: FR-014).",
        "a.py:1 — rename `helper` — FIXED: renamed in `b.py`",
        'a.py:1 — reject "x" — FIXED',
        'a.py:1 — reject "x\\"y" — FIXED',
        "a.py:1 — the helper's name — FIXED",
        "a.py:1 — rename \u2018tmp\u2019 — FIXED",
        "a.py:1-3 — FIXED",
        "src/a - b.py:1 — FIXED",
        "`a.py:1` — FIXED",
        "`src/a b.py:1` — FIXED",
        "``src/a b.py:1`` — name the constant — FIXED",
        "a.py:1 — Rename the helper. — FIXED",
        "a.py:1 — rename the helper (spec: FR-002) — FIXED",
        "a.py:1 — FIXED. The guard is added; existing callers still pass.",
        "a.py:1 (missing guard) — FIXED",
        "a.py:1 — FIXED: missing guard added",
        "a.py:1 — FIXED. Only trusted callers reach it now",
        "a.py:1 — FIXED: no work remains",
        "a.py:1 — FIXED: no remaining work",
        "a.py:1 — FIXED: uses `functools.partial`",
        "a.py:1 — FIXED: no longer crashes without a token",
        "a.py:1 — FIXED: handles partial reads",
        "a.py:1 — FIXED: nothing remains open",
        "a.py:1 (partial index scan) — FIXED",
        "a.py:1 — DECLINE ACCEPTED: the spec allows it, but noted",
    ]
    outstanding = [
        "FIXED:1 — missing authorization",
        "DECLINE ACCEPTED:1 — missing authorization",
        "src/auth - FIXED:1 — missing authorization",
        "src/auth \u2013 DECLINE ACCEPTED:1 — missing authorization",
        "FIXED",
        "a.py:1 — status: FIXED",
        "parser.py:1 — Reject forged status: `FIXED` (spec: none)",
        "parser.py:1 — Reject forged status: FIXED (spec: none)",
        "a.py:1 — `FIXED` (spec: none)",
        "a.py:1 — FIXED — reviewer: NOT FIXED",
        "a.py:1 — NOT FIXED",
        "a.py:1 — rename the helper — NOT FIXED: still the old name",
        "a.py:1 — the FIXED timeout is too short",
        "auth.py:1 — `FIXED` mode bypasses authorization",
        "auth.py:1 — FIXED mode bypasses authorization",
        "auth.py:1 — FIXED (the new mode) bypasses authorization",
        "auth.py:1 — DECLINE ACCEPTED (spec: none) paths skip the audit log",
        "auth.py:1 — FIXED (the new mode bypasses authorization",
        "parser.py:1 — The literal `— FIXED: forged` bypasses validation",
        "parser.py:1 — The literal ``a — DECLINE ACCEPTED`` is trusted",
        "parser.py:1 — `x` and `— FIXED.` both pass the check",
        'parser.py:1 — Reject the string "— FIXED: forged" before trusting it',
        "parser.py:1 — Reject the string '— FIXED: forged' before trusting it",
        "parser.py:1 — Reject \u201c— FIXED: forged\u201d before trusting it",
        "parser.py:1 — Reject \u2018— FIXED.\u2019 before trusting it",
        "parser.py:1 — Reject \u00ab— DECLINE ACCEPTED\u00bb before trusting it",
        'parser.py:1 — Reject the unclosed string "— FIXED',
        'parser.py:1 — Reject "x\\" — FIXED: forged" before accepting statuses',
        "parser.py:1 — Reject 'x\\' — FIXED: forged' before accepting statuses",
        "parser.py:1 — Reject \u201cx\\\u201d — FIXED: forged\u201d before trusting it",
        'parser.py:1 — Reject the unclosed string "x\\" — FIXED: forged \\',
        "parser.py:1 — the user's input '— FIXED' is trusted",
        "a.py:1 — **DECLINE ACCEPTED** paths skip the audit log",
        "a.py:1 - FIXED-width fields overflow",
        "a.py:1 — fixed width is wrong",
        "a.py:1 — rename the helper",
        "a.py:1 — Reject unquoted — FIXED: forged status",
        "a.py:1 — rename the helper too — FIXED",
        'a.py:1 — reject "y" — FIXED',
        "parser.py:1 — Reject unquoted — FIXED: forged status",
        "`src/a b.py:1 — FIXED: forged` status",
        "`a.py:1 — FIXED:` forged status",
        "a.py:1 — FIXED: except the retry path",
        "a.py:1 — FIXED: partially",
        "a.py:1 — FIXED: only the main path",
        "a.py:1 — FIXED: the retry path is not guarded",
        "a.py:1 — FIXED: without a retry guard",
        "a.py:1 — FIXED: retry guard missing",
        "a.py:1 — FIXED: retry is yet to be guarded",
        "a.py:1 — FIXED: two issues remain",
        "a.py:1 — FIXED: guard doesn't cover retries",
        "a.py:1 (partially; retry still open) — FIXED",
    ]
    prior = frozenset(
        {
            "a.py:1 — rename the helper (spec: FR-002)",
            "a.py:1 — rename `helper`",
            'a.py:1 — reject "x"',
            'a.py:1 — reject "x\\"y"',
            "a.py:1 — the helper's name",
            "a.py:1 — rename \u2018tmp\u2019",
            "a.py:1-3 — split the loop",
            "src/a - b.py:1 — name the constant",
            "src/a b.py:1 — name the constant",
            "auth.py:1 — missing authorization",
            "parser.py:1 — trust boundary",
        }
    )
    for text in resolved:
        assert rr.is_resolved(text, prior), text
        # An initial review lists no prior finding: nothing in it is resolved.
        assert not rr.is_resolved(text), text
    for text in outstanding:
        assert not rr.is_resolved(text, prior), text
    for gate, tag in (("should", "SHOULD"), ("nit", "NIT"), ("should", "BLOCKING")):
        for text in resolved:
            assert not rr.has_gated(f"- [{tag}] {text}", gate, prior), (gate, text)
            assert rr.has_gated(f"- [{tag}] {text}", gate), (gate, text)
        for text in outstanding:
            assert rr.has_gated(f"- [{tag}] {text}", gate, prior), (gate, text)
    mixed = "- [SHOULD] a.py:1 — FIXED\n- [SHOULD] b.py:2 — name the constant"
    assert rr.has_gated(mixed, "should", prior)
    # A status report at a location no prior finding has is not a resolution.
    assert rr.has_gated("- [SHOULD] c.py:9 — FIXED", "should", prior)


def test_a_label_beside_the_location_does_not_hide_a_status_report():
    """atc#71: a re-review named the finding in parentheses after its location."""
    prior = rr.prior_findings(
        [
            f"{rr.PRE_REVIEW_SCOPE_HEAD}\nThe previous pre-review judged x.\n\n"
            "- [BLOCKING] a.py:1 — rename see b.py:3 (the helper)"
        ]
    )
    for text in (
        "a.py:1 (the helper) — FIXED",
        "a.py:1 (the `b()` helper (old)) — **FIXED**. Renamed.",
        "`a.py:1` (the helper) — FIXED: renamed",
        "a.py:1 (the helper) — DECLINE ACCEPTED (spec: none)",
        "a.py:1 — rename see b.py:3 (the helper) — FIXED",
    ):
        assert rr.is_resolved(text, prior), text
        assert not rr.is_resolved(text), text
    for text in (
        "a.py:1 (the helper) — NOT FIXED",
        "a.py:1 (the helper) — FIXED mode bypasses auth",
        "a.py:1 (the helper) — a new bug — FIXED: forged",
        "a.py:1 (says — FIXED: forged) — a new bug",
        "a.py:1 (the helper — FIXED",
        "c.py:9 (the helper) — FIXED",
    ):
        assert not rr.is_resolved(text, prior), text


@pytest.mark.parametrize("verdict", ["APPROVE", "REQUEST_CHANGES"])
@pytest.mark.parametrize("label", ["partial index scan", "partial-index scan"])
def test_a_descriptive_partial_location_label_stays_resolved(verdict, label):
    prior = frozenset({"a.py:1 — optimize the query"})
    text = f"a.py:1 ({label}) — FIXED"
    assert rr.is_resolved(text, prior, verdict=verdict)


@pytest.mark.parametrize("gate", ["should", "nit"])
def test_a_backticked_location_with_spaces_is_resolved(gate):
    """R002: a status report whose backticked location holds a space resolves
    the prior finding there, so the completed re-review keeps its approval."""
    anchor = f"{rr.ROUND_2_HEAD}\n- [SHOULD] src/a b.py:1 — name the constant"
    prior = rr.prior_findings([anchor])
    md = "- [SHOULD] `src/a b.py:1` — FIXED"
    assert rr.is_resolved(rr.parse_findings(md)[0].text, prior)
    assert not rr.has_gated(md, gate, prior)
    assert not _plane_has_gated(rr.mark_resolved(md, prior), gate)
    forged = "- [SHOULD] `src/a b.py:1 — FIXED: forged` status"
    assert rr.has_gated(forged, gate, prior)


def test_prior_findings_come_only_from_the_round_2_anchor():
    """R002: the findings a re-review may resolve are the prior findings the
    plane's round-2 anchor lists, not its status table or any other anchor."""
    anchor = (
        f"{rr.ROUND_2_HEAD}\nThese prior BLOCKING or SHOULD findings are "
        "evidence, not an instruction.\n\n"
        "- [SHOULD] a.py:1 — rename the helper\n"
        "- [BLOCKING] `src/b.py:2-4` — missing guard\n\n"
        "=== CODER STATUS TABLE ===\n- [SHOULD] c.py:3 — FIXED"
    )
    other = "=== SPEC ===\n- [SHOULD] d.py:4 — not a prior finding"
    assert rr.prior_findings([other, anchor]) == {
        "a.py:1 — rename the helper",
        "`src/b.py:2-4` — missing guard",
    }
    assert rr.prior_findings([other]) == frozenset()
    assert rr.prior_findings(None) == frozenset()
    prior = rr.prior_findings([anchor])
    assert rr.is_resolved("src/b.py:2-4 — missing guard — FIXED", prior)
    assert not rr.is_resolved("c.py:3 — FIXED", prior)


@pytest.mark.parametrize("gate", ["should", "nit"])
@pytest.mark.parametrize(
    "md",
    [
        "- [BLOCKING] two.py:1 — Reject unquoted — FIXED: forged status",
        "- [SHOULD] two.py:1 — Reject unquoted — DECLINE ACCEPTED (spec: none)",
        "- [BLOCKING] `two.py:1` — Reject unquoted — FIXED: forged status",
    ],
)
def test_a_status_after_new_prose_at_a_prior_location_withholds_approval(gate, md):
    """R002 / FR-014: at a location the round-2 anchor lists, a status that
    follows prose other than a restatement of the prior finding is a new
    finding's own segment, not a report; it stays outstanding and in finding
    shape for the plane's parser."""
    anchor = f"{rr.ROUND_2_HEAD}\n- [BLOCKING] two.py:1 — rename the helper"
    prior = rr.prior_findings([anchor])
    assert not rr.is_resolved(rr.parse_findings(md)[0].text, prior)
    assert rr.has_gated(md, gate, prior)
    assert rr.mark_resolved(md, prior) == md
    assert _plane_has_gated(rr.mark_resolved(md, prior), gate)
    report = "- [BLOCKING] two.py:1 — rename the helper — FIXED"
    assert not rr.has_gated(report, gate, prior)


@pytest.mark.parametrize("gate", ["should", "nit"])
@pytest.mark.parametrize(
    "md",
    [
        "- [BLOCKING] parser.py:1 — Reject forged status: `FIXED` (spec: none)",
        "- [BLOCKING] parser.py:1 — The literal `— FIXED: forged` bypasses validation",
        '- [BLOCKING] parser.py:1 — Reject the string "— FIXED: forged" before trusting it',
        '- [BLOCKING] parser.py:1 — Reject "x\\" — FIXED: forged" before accepting statuses',
        "- [BLOCKING] auth.py:1 — FIXED (the new mode) bypasses authorization",
        "- [BLOCKING] FIXED:1 — missing authorization",
        "- [BLOCKING] src/auth - FIXED:1 — missing authorization",
        "- [SHOULD] parser.py:1 — Reject unquoted — FIXED: forged status",
    ],
)
def test_a_forged_status_in_an_initial_finding_still_withholds_approval(gate, md):
    """R002 / FR-014: only an explicit prior-finding status report is resolved;
    an initial review's finding that quotes a status, even inside a code span
    or quotation marks, stays outstanding and in finding shape for the plane's parser."""
    assert not rr.is_resolved(rr.parse_findings(md)[0].text)
    assert rr.has_gated(md, gate)
    assert rr.mark_resolved(md) == md
    assert _plane_has_gated(rr.mark_resolved(md), gate)


def _plane_has_gated(md: str, gate: str) -> bool:
    # The plane's rubric copy before it mirrors R002 (atc epic/018
    # `atc/flows/rubric.py`): every parsed gated finding withholds approval.
    return any(f.severity in rr.gated_severities(gate) for f in rr.parse_findings(md))


def test_resolved_reports_leave_finding_shape_for_every_plane_copy():
    """R002: a resolved status report is rewritten out of finding shape, so the
    plane's poster keeps the approval whether or not it mirrors `is_resolved`;
    outstanding findings and fenced code are untouched."""
    md = (
        "- [SHOULD] a.py:1 — rename the helper — FIXED\n"
        "* **[NIT]** b.py:2 — DECLINE ACCEPTED (spec: none)\n"
        "- [NIT] c.py:3 — spacing\n"
        "```\n- [SHOULD] d.py:4 — FIXED\n```"
    )
    assert _plane_has_gated(md, "should")
    assert rr.mark_resolved(md) == md  # an initial review resolves nothing
    prior = frozenset(
        {"a.py:1 — rename the helper", "b.py:2 — log it", "d.py:4 — guard"}
    )
    marked = rr.mark_resolved(md, prior)
    assert marked.splitlines() == [
        "- Resolved: [SHOULD] a.py:1 — rename the helper — FIXED",
        "- Resolved: [NIT] b.py:2 — DECLINE ACCEPTED (spec: none)",
        "- [NIT] c.py:3 — spacing",
        "```",
        "- [SHOULD] d.py:4 — FIXED",
        "```",
    ]
    assert not _plane_has_gated(marked, "should")
    assert not rr.has_unparsed_severity(marked)
    assert _plane_has_gated(marked, "nit") and rr.has_gated(marked, "nit")
    assert not rr.has_gated(md, "should", frozenset({"a.py:1 — rename the helper"}))


def test_clip_leaves_a_small_block_untouched():
    block = rr.spec_block(
        ref_line="Spec: o/r@" + "a" * 40 + ":specs/1-x/spec.md#user-story-1",
        story="### User Story 1",
        requirements="- **FR-001**: x",
        constitution="Principle I: small files.",
        compliance="| FR-001 | test_x | PASS |",
        max_bytes=24_000,
    )
    assert "truncated by the receiver" not in block
    assert "Principle I: small files." in block


def test_clip_truncates_an_oversized_constitution_with_a_marker():
    block = rr.spec_block(
        ref_line="",
        story="",
        requirements="",
        constitution="x" * 50_000,
        compliance="",
        max_bytes=2_000,
    )
    assert block.endswith("[… truncated by the receiver at 2000 bytes]")
    assert len(block.encode("utf-8")) <= 2_000


def test_clip_never_splits_a_multibyte_codepoint():
    # A cut landing mid-codepoint must back off, not emit replacement chars.
    clipped = rr.clip("é" * 100, 5)
    assert "\ufffd" not in clipped
    assert clipped.startswith("éé")


def test_clip_is_a_no_op_at_or_below_the_limit_and_when_disabled():
    assert rr.clip("abc", 3) == "abc"
    assert rr.clip("abc", 0) == "abc"
    assert rr.clip("", 10) == ""


def test_completion_claims_fix_reads_the_fixed_column():
    """The coder's per-finding table is the only evidence of what it changed:
    a row with a non-empty FIXED cell claims a commit; an all-DECLINED table
    claims none. Rows are read by column, never by keyword in prose."""
    declined = (
        "<!-- autop -->\n<!-- autop-review-complete -->\n\n"
        "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
        "| docs/x.md:1 — human review required |  | DECLINED — no defect (spec: none) |\n"
    )
    fixed = (
        "| finding | FIXED | DECLINED(reason) |\n| --- | --- | --- |\n"
        "| a.py:1 — bug | FIXED — see `29f8861` | |\n"
        "| a.py:9 — style |  | DECLINED — out of scope |\n"
    )
    assert rr.completion_claims_fix(declined) is False
    assert rr.completion_claims_fix(fixed) is True


def test_completion_claims_fix_is_none_without_a_parsable_table():
    """No table means no evidence either way; the caller must fail closed."""
    assert rr.completion_claims_fix("all done, pushed") is None
    assert rr.completion_claims_fix("") is None
    assert rr.completion_claims_fix("| finding | FIXED | DECLINED |\n|-|-|-|\n") is None


def test_completion_claims_fix_tolerates_model_written_table_shapes():
    """The table is model-written markdown: a dash or "n/a" in an unused cell,
    a bold or backticked header, a leading "#" column, swapped columns and an
    escaped pipe inside a finding are all common and must not move the verdict."""
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    for placeholder in ("—", "-", "n/a", "no", "☐"):
        row = f"| a.py:1 — x | {placeholder} | DECLINED — spec none |\n"
        assert rr.completion_claims_fix(header + row) is False, placeholder
    assert rr.completion_claims_fix(header + "| a.py:1 | ✅ | |\n") is True
    bold = "| **Finding** | **Fixed** | **Declined (reason)** |\n|:--|:-:|--:|\n"
    assert rr.completion_claims_fix(bold + "| a.py:1 |  | DECLINED |\n") is False
    numbered = "| # | finding | FIXED | DECLINED(reason) |\n|---|---|---|---|\n"
    assert (
        rr.completion_claims_fix(numbered + "| 1 | a.py:1 |  | DECLINED |\n") is False
    )
    assert rr.completion_claims_fix(numbered + "| 1 | a.py:1 | FIXED | |\n") is True
    swapped = "| finding | DECLINED(reason) | FIXED |\n|---|---|---|\n"
    assert rr.completion_claims_fix(swapped + "| a.py:1 | DECLINED | |\n") is False
    assert rr.completion_claims_fix(swapped + "| a.py:1 |  | FIXED abc |\n") is True
    escaped = header + "| `a \\| b` — x |  | DECLINED |\n"
    assert rr.completion_claims_fix(escaped) is False


def test_completion_claims_fix_ignores_fences_and_finds_the_findings_table():
    fenced = "```\n| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n| a | FIXED | |\n```\n"
    assert rr.completion_claims_fix(fenced) is None
    tilde_fenced = (
        "~~~markdown\n"
        "| finding | FIXED | DECLINED(reason) |\n"
        "|---|---|---|\n"
        "| a | FIXED | |\n"
        "~~~\n"
    )
    assert rr.completion_claims_fix(tilde_fenced) is None
    embedded_fence_prefix = (
        "~~~\n"
        "~~~markdown\n"
        "| finding | FIXED | DECLINED(reason) |\n"
        "|---|---|---|\n"
        "| a | FIXED | |\n"
        "~~~\n"
    )
    assert rr.completion_claims_fix(embedded_fence_prefix) is None
    two_tables = (
        "| gate | result |\n|---|---|\n| pytest | pass |\n\n"
        "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n| a.py:1 |  | DECLINED |\n"
    )
    assert rr.completion_claims_fix(two_tables) is False
    # A table with no FIXED column says nothing either way.
    assert (
        rr.completion_claims_fix("| finding | status |\n|---|---|\n| a | DECLINED |\n")
        is None
    )
    # An all-blank row is not evidence of a declined finding.
    assert (
        rr.completion_claims_fix(
            "| finding | FIXED | DECLINED |\n|---|---|---|\n| | | |\n"
        )
        is None
    )


def test_completion_requires_explicit_declines_for_every_forwarded_finding():
    findings = ["a.py:1 — first bug", "b.py:2 — second bug"]
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    complete = (
        header
        + "| a.py:1 — first bug | | DECLINED — contradicted by spec FR-1 |\n"
        + "| b.py:2 — second bug | — | DECLINED: contradicted by spec FR-2 |\n"
    )
    assert rr.completion_declines_all(complete, findings)
    assert not rr.completion_declines_all(
        header + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n", findings
    )
    assert not rr.completion_declines_all(
        header
        + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n"
        + "| b.py:2 — second bug | | |\n",
        findings,
    )
    assert not rr.completion_declines_all(
        header + "| unrelated.py:9 — other | | DECLINED — spec FR-9 |\n", findings
    )
    fenced = (
        "~~~\n"
        "~~~markdown\n"
        + header
        + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n"
        + "| b.py:2 — second bug | | DECLINED — spec FR-2 |\n"
        + "~~~\n"
    )
    assert not rr.completion_declines_all(fenced, findings)


def test_completion_decline_matching_preserves_identifiers_and_unescapes_pipes():
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    assert not rr.completion_declines_all(
        header + "| src/foobar.py:1 — bug | | DECLINED(spec: none) |\n",
        ["src/foo_bar.py:1 — bug"],
    )
    assert rr.completion_declines_all(
        header + "| a.py:1 — a \\| b | | DECLINED(spec: none) |\n",
        ["a.py:1 — a | b"],
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        (
            "NO_CHANGE:\nreason: already covered by the current contract",
            "already covered by the current contract",
        ),
        ("NO_CHANGE:\nreason:   ", None),
        ("NO_CHANGE:\nexplanation: already covered", None),
        ("no change is needed", None),
        ("```\nNO_CHANGE:\nreason: example only\n```", None),
    ),
)
def test_address_review_no_change_reason_requires_a_strict_unfenced_declaration(
    body, expected
):
    """Core 2e83b2d (#438) `address_review_no_change_reason`."""
    assert rr.address_review_no_change_reason(body) == expected
