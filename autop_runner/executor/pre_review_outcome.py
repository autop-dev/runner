"""Pre-review repair outcomes: the classifiers and the terminal contract.

Split out of `pre_review` (≤ ~800 lines) — ported from dispatcher.py @48839d0
`PreReviewFixOutcome`, `_pre_review_fix_public_diagnostic`,
`_pre_review_fix_failure_reason`, `_coerce_pre_review_fix_outcome`,
`_pre_review_declined_all`, `_pre_review_has_partial_decline`,
`_pre_review_continuation_reason` and `_pre_review_fix_outcome_contract`,
plus core 23baf41's `_pre_review_fix_retryable` and
`_ensure_pre_review_fix_dump` (the retry part of #423),
at their core ed6add5 (#403) end state: the strict `DECLINE:` / `reason:`
block is the primary no-change proof, the all-DECLINED table is still read
while old-prompt repairs drain, and the final run's turn count is kept.
`pre_review` re-exports every name, so callers are unchanged.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import re
import subprocess

from autop_runner.executor import rubric
from autop_runner.executor.outcome import RunOutcome, timeout_phase
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.publication import PUSH_REJECTED, bounded_diagnostic
from autop_runner.executor.review_completion import REPLY_FILE
from autop_runner.executor.runtime_prep import dump_run
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.redact import redact_text

log = logging.getLogger("autop.pre_review")


@dataclasses.dataclass(frozen=True)
class PreReviewFixOutcome:
    """A repair outcome whose reason remains useful after the 120-char job note."""

    ok: bool
    reason: str = ""
    # ``True`` means no commit was needed because the coder's newly posted,
    # trusted decline declaration (or legacy table) covered every blocker.
    declined: bool = False
    # The normalised, redacted tail of the final agent result.  It is durable
    # incident evidence only — never copied to a PR comment or retry prompt.
    terminal_message: str = ""
    # Receiver-owned facts safe to include in a PR comment or commit status.
    # The detailed ``reason`` may contain normalised agent/runtime evidence.
    public_diagnostic: str = ""
    # The verified PR head a successful repair pushed (plane revalidation).
    pushed_sha: str = ""
    run: RunOutcome | None = None
    # ed6add5: the final repair run's turn count, beside the terminal tail, so
    # an operator can tell a silent first turn from a spent budget.
    turns: int = 0
    # 23baf41 (#423): a clean runtime exit the runner then classified as
    # incomplete gets the remaining ordinary pre-review attempt on this head
    # instead of a terminal "Pre-review failed" publish (`fix_retryable`).
    retryable: bool = False


def fix_public_diagnostic(outcome) -> str:
    """Return only receiver-owned repair facts for public GitHub surfaces."""
    if not isinstance(outcome, RunOutcome):
        outcome = RunOutcome(*outcome)
    subtype = outcome.subtype
    if not isinstance(subtype, str) or not re.fullmatch(
        r"[A-Za-z0-9_.:-]{1,80}", subtype
    ):
        subtype = "unknown"
    facts = [f"subtype={subtype}"]
    if isinstance(outcome.returncode, int) and not isinstance(outcome.returncode, bool):
        facts.append(f"rc={outcome.returncode}")
    if gate := timeout_phase(outcome.last_gate):
        facts.append(f"gate={gate}")
    if outcome.subtype in {"gate_timeout", "phase_stall"}:
        facts.append("diagnostic=" + bounded_diagnostic(outcome.headline(), 500))
    return "; ".join(facts)


def fix_failure_reason(outcome, *, before_sha: str = "", after_sha: str = "") -> str:
    """Classify one pre-review repair result into an actionable short reason."""
    if not isinstance(outcome, RunOutcome):
        outcome = RunOutcome(*outcome)
    # Claude reports ``error_max_turns`` after a tool turn, even if that turn
    # verified a pushed repair. The verified PR head is the terminal proof.
    if outcome.exhausted and outcome.pushed and outcome.pushed_sha:
        return ""
    if outcome.ok:
        if before_sha and after_sha and before_sha == after_sha:
            return "no code diff was produced by the fix run"
        if not outcome.pushed:
            return "no code diff was pushed by the fix run"
        if not outcome.pushed_sha:
            return "push was reported but the remote PR head could not be verified"
        return ""
    evidence = "\n".join(
        str(value)
        for value in (
            outcome.result,
            outcome.completion_detail,
            *outcome.errors,
            outcome.stderr_tail,
        )
        if value
    )
    rejected = PUSH_REJECTED.search(evidence)
    if rejected:
        return "push rejected: " + bounded_diagnostic(evidence)
    if outcome.subtype == "timeout":
        return bounded_diagnostic(outcome.headline())
    if outcome.subtype in {"gate_timeout", "phase_stall"}:
        return bounded_diagnostic(outcome.headline(), 500)
    gate = f" while running {outcome.last_gate}" if outcome.last_gate else ""
    if outcome.returncode not in (None, 0):
        detail = bounded_diagnostic(evidence)
        return f"nonzero exit (rc={outcome.returncode}){gate}" + (
            f": {detail}" if detail else ""
        )
    detail = bounded_diagnostic(evidence)
    if outcome.subtype:
        return f"fix run reported {outcome.subtype}{gate}" + (
            f": {detail}" if detail else ""
        )
    return f"fix run failed{gate}" + (
        f": {detail}" if detail else " without a diagnostic"
    )


def fix_retryable(outcome: RunOutcome) -> bool:
    """`_pre_review_fix_retryable` (core 23baf41, #423): whether the per-head
    retry may repair this narrow miss. A nominally clean process can still
    fail the terminal contract when it ends before any repair proof; a
    nonzero exit is a concrete gate/runtime failure and stays terminal."""
    return (
        outcome.subtype == "incomplete_review"
        and type(outcome.returncode) is int
        and outcome.returncode == 0
    )


def ensure_fix_dump(outcome: RunOutcome, cwd, settings: RuntimeSettings) -> RunOutcome:
    """`_ensure_pre_review_fix_dump` (23baf41): a repair miss classified after
    a clean runtime result has no failed-run log; give it a compact local
    postmortem from the bounded tails, redacted, so the incident stays
    diagnosable. The log never leaves this machine; only its name is
    reported. A healthy repair gets none."""
    if outcome.ok or outcome.dump:
        return outcome
    try:
        path = dump_run(
            settings,
            pathlib.Path(cwd),
            subprocess.CompletedProcess(
                args=("pre-review-fix-verification",),
                returncode=outcome.returncode,
                stdout=redact_text(str(outcome.stdout_tail or outcome.result or "")),
                stderr=redact_text(str(outcome.stderr_tail or "")),
            ),
        )
    except OSError as exc:
        # Evidence must never turn a classified miss into an escaped crash.
        log.warning("pre-review fix: postmortem log write failed: %r", exc)
        return outcome
    return dataclasses.replace(outcome, dump=path.name)


def coerce_fix_outcome(value) -> PreReviewFixOutcome:
    """Keep narrow bool test doubles compatible while production stays detailed."""
    if isinstance(value, PreReviewFixOutcome):
        return value
    if isinstance(value, bool):
        return PreReviewFixOutcome(value)
    reason = fix_failure_reason(value)
    return PreReviewFixOutcome(
        not reason,
        reason,
        public_diagnostic=fix_public_diagnostic(value),
    )


def declined_all(
    before: tuple[str, dict[str, str]] | None,
    after: tuple[str, dict[str, str]] | None,
    blockers: str,
) -> bool:
    """Accept only a new trusted pre-review no-change terminal declaration.

    Core ed6add5 (#403): the strict `DECLINE:` / `reason:` block is the
    primary proof — a valid declaration no longer depends on punctuation in a
    per-finding cell. The snapshot already proves each body is a new
    marker-carrying coder comment. The all-DECLINED table stays readable so a
    repair started under the old prompt can still finish; free prose never
    counts."""
    if before is None or after is None or after[0] != before[0]:
        return False
    findings = rubric.finding_texts(blockers)
    if not findings and blockers.strip():
        findings = [blockers.strip()]
    for comment_id, body in after[1].items():
        if comment_id in before[1]:
            continue
        if rubric.pre_review_decline_reason(body) is not None:
            return True
        if rubric.completion_declines_all(body, findings):
            return True
    return False


def has_partial_decline(
    before: tuple[str, dict[str, str]] | None,
    after: tuple[str, dict[str, str]] | None,
    blockers: str,
) -> bool:
    """Whether this repair posted a new, incomplete no-change table.

    A table that claims a FIXED finding without a verified push needs human
    review, not an additional coding turn.  This narrow predicate therefore
    admits only no-fix tables which still fail the all-declined proof.  The
    caller has already required the same PR head, so an unrelated/newer reply
    cannot buy the bounded continuation.
    """
    if before is None or after is None or after[0] != before[0]:
        return False
    findings = rubric.finding_texts(blockers)
    if not findings and blockers.strip():
        findings = [blockers.strip()]
    return any(
        rubric.completion_claims_fix(body) is False
        and not rubric.completion_declines_all(body, findings)
        for comment_id, body in after[1].items()
        if comment_id not in before[1]
    )


def continuation_reason(
    outcome: RunOutcome,
    before: tuple[str, dict[str, str]] | None,
    after: tuple[str, dict[str, str]] | None,
    blockers: str,
) -> str:
    """Name the only two repair outcomes eligible for one final turn."""
    if (
        outcome.subtype == "incomplete_review"
        and outcome.completion_detail == "agent ended while promising future work"
    ):
        return "the prior result promised future work"
    if outcome.ok and has_partial_decline(before, after, blockers):
        return "the prior result posted a partial decline rationale"
    return ""


def fix_outcome_contract(
    c: Conventions, pr: int, repo: str, branch: str, *, solo: bool = False
) -> str:
    """The terminal contract for a repair agent prompt (core ed6add5 wording,
    D35 markers): a pushed repair or the fixed `DECLINE:` / `reason:` block."""
    destination = (
        f"in `{REPLY_FILE}` for the runner to post" if solo else "in one PR comment"
    )
    delivery = (
        f"Leave `{REPLY_FILE}` uncommitted."
        if solo
        else f"Post that declaration with `gh pr comment {pr} --repo {repo}`."
    )
    subject = "reply file" if solo else "comment"
    return (
        "Required terminal outcome — do not end this run until exactly one is true:\n"
        f"1. Fix every forwarded BLOCKING finding, commit it, and push to `{branch}`; or\n"
        "2. Make no code change only when you can decline EVERY forwarded BLOCKING "
        f"finding with one shared, one-line spec rationale {destination}.\n\n"
        f"The no-change {subject}'s first line must be exactly `{c.marker}`, "
        f"its second line exactly `{c.review_complete}`, and it must use this "
        "exact declaration shape:\n"
        f"{c.marker}\n{c.review_complete}\n"
        "DECLINE:\n"
        "reason: Spec FR-001 permits the current behaviour.\n\n"
        f"{delivery} An old table, an "
        "empty or malformed declaration, or a promise to continue later is not a "
        "terminal outcome."
    )


def _turns(outcome: RunOutcome) -> int:
    turns = outcome.turns
    return turns if type(turns) is int and 0 <= turns <= 999_999 else 0
