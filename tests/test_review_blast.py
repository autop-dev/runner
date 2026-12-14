"""Final feature-review blast-radius prompt and record regressions."""

from autop_runner.executor import pre_review_builtin
from autop_runner.executor import review as rv
from autop_runner.executor import review_blast as rb
from autop_runner.executor import rubric as rr


def test_feature_instructions_require_blast_radius_pass():
    prompt = rv.review_instructions()
    assert "do a blast-radius pass that ignores the spec" in prompt
    assert "every table, column, function, remote call or message field" in prompt
    assert "every other writer, reader and caller" in prompt
    assert "including code the diff does not touch" in prompt
    assert "state for each whether it still behaves correctly" in prompt


def test_feature_instructions_ask_lockout_access_existing_data():
    prompt = rv.review_instructions()
    assert "who is locked out" in prompt
    assert "who gains access or a different role" in prompt
    assert "what happens to data that already exists" in prompt


def test_feature_instructions_grade_spec_defect_blocking():
    prompt = rv.review_instructions()
    assert "BLOCKING even when the pinned spec mandates the behaviour" in prompt
    assert "end that finding with `(spec: defect)`" in prompt
    assert "Conformance to the spec is never a defence" in prompt
    assert "finding NOT FIXED keeps the `(spec: defect)` citation" in prompt
    assert (
        "DECLINE ACCEPTED for it only when the coder's status cites a person's "
        "decision on the PR" in prompt
    )


def test_feature_instructions_treat_notes_as_claims():
    prompt = rv.review_instructions()
    assert "Every item under the PR body's Notes" in prompt
    assert "every follow-up, kept or declined finding in its self-review" in prompt
    assert "is the coder's claim, not accepted risk" in prompt
    assert (
        "a real hazard listed there as a finding of the severity it deserves" in prompt
    )


def test_feature_instructions_require_blast_radius_record():
    prompt = rv.review_instructions()
    assert "lines that start with `BLAST-RADIUS:` and are not list items" in prompt
    assert (
        "one per changed surface, naming the other uses you checked and stating "
        "for each whether it still behaves correctly" in prompt
    )
    assert "`BLAST-RADIUS: not read — <what>` line for each consumer" in prompt


def test_scoped_rereview_keeps_range_and_adds_blast_scope():
    prompt = rv.review_instructions()
    assert (
        "new BLOCKING findings only for lines changed in the reviewed range" in prompt
    )
    assert "unchanged code is out of bounds" in prompt
    assert rb.SCOPED in prompt


def test_instructions_limit_pass_without_checkout():
    assert (
        "Without a checkout, limit the pass to the supplied diff and say so in "
        "such a line." in rv.review_instructions()
    )


def test_pre_review_and_promotion_instructions_unchanged():
    base_pre_review = (
        "You are the coder's second pair of eyes, a DIFFERENT model reviewing local "
        "implementation work before its PR is published. Review the diff below against the SPEC "
        "section: does it satisfy exactly the pinned user story, its functional "
        "requirements and success criteria, and the project constitution? Check that "
        "every acceptance scenario has a test, that the coder's compliance table is "
        "true, and look for correctness and security bugs. "
        "When a REVIEW SCOPE section names prior findings, this is a scoped re-review: "
        "report each prior BLOCKING finding as FIXED, NOT FIXED, or DECLINE ACCEPTED, "
        "and raise new BLOCKING findings only for lines changed in the range it names "
        "— unchanged code is out of bounds. "
        "Your BLOCKING findings will "
        "be addressed in bounded repair runs, then the resulting diff reviewed again. "
        "Only approve when no BLOCKING finding remains. This is a read-only review of the "
        "supplied context. Do not run formatters, linters, tests, or repository commands."
        "\n\n" + rr.RUBRIC
    )
    base_promotion = (
        "You are the independent reviewer gating a RELEASE: this promotion PR "
        "merges the dev branch into the production branch. The changes were "
        "already code-reviewed entering dev — do NOT re-do line-by-line code "
        "review. Review DEPLOYABILITY of the aggregate diff: are migrations "
        "present, ordered, and reversible; are config/infra/CI changes called "
        "out and safe to roll out; do contract changes ship together with their "
        "consumers; is anything needed around the deploy (ops steps, secrets, "
        "backfills) — say so explicitly. Changes to migrations, CI workflows, or "
        "environment files ARE expected here and MAY be approved. Your FIRST "
        "line must be exactly `VERDICT: APPROVE` or `VERDICT: REQUEST_CHANGES` — "
        "nothing else on that line. APPROVE only when the release is safe to "
        "ship. After a REQUEST_CHANGES verdict line, list concise, actionable "
        "findings grouped by file/topic. Do not restate the diff."
    )
    assert base_pre_review == rv.PRE_REVIEW_INSTRUCTIONS
    assert base_promotion == rv.RELEASE_REVIEW_INSTRUCTIONS
    builtin, _ = pre_review_builtin.builtin_verdict_prompt({}, "", 8, 100_000, "")
    assert rb.RECORD_PREFIX not in builtin


def test_with_record_appends_not_recorded_line():
    assert rb.with_record("finding") == f"finding\n\n{rb.NOT_RECORDED}"


def test_with_record_leaves_existing_record_unchanged():
    body = "finding\n\nBLAST-RADIUS: auth callers checked"
    assert rb.with_record(body) == body
    assert rb.record_lines("```\nBLAST-RADIUS: example\n```\n" + body) == [
        "BLAST-RADIUS: auth callers checked"
    ]
