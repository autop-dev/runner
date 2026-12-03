"""Reviewer runtime faults: input limits, turn-cap output, startup faults.

Ported from dispatcher.py/reviewers.py/config.py @829afa7:

* core 99ef7f8 (#382) — `config.runtime_input_limit_chars` (a runtime's
  *declared* hard input ceiling; in the core only Kimi's 1,048,576
  characters), `reviewers._largest_diff_paths` / `_input_limit_error` (refuse
  an over-limit prompt before spawning, naming the total and the largest diff
  paths), and `_exhausted_partial_output` (a turn-capped reviewer's output,
  redacted and bounded to 12,000 bytes). The plane attaches it to the PR as
  explicit non-verdict evidence (`atc.flows.review_partial`); here it is only
  produced.
* core 3ad2da6 (#510) — `_is_review_runtime_startup_failure` and
  `_retry_review_runtime_startup`: an `error_during_execution` with zero
  turns, nothing published and under ten seconds is a runtime startup fault,
  retried once in the same job after a short backoff. The per-(project,
  runtime) health aggregate, its one incident and the recovery requeue are the
  plane's (`atc.flows.review_runtime`): they need state across runners.

Autop never runs Kimi (D34: the runner refuses its credential handling), so
the input-limit table is dormant today; it is ported so a runtime that
declares a ceiling is checked the moment it becomes runnable (D-P4-2).
"""

from __future__ import annotations

import dataclasses
import math
import re
import time
from collections.abc import Callable
from typing import Any

from autop_runner.executor import rubric
from autop_runner.executor.diagnostics import redact_diagnostic
from autop_runner.executor.outcome import RESULT_WITHHELD, RunOutcome
from autop_runner.executor.review_diff import review_path_display

# ── declared runtime input ceilings (99ef7f8) ────────────────────────────────

# config.PROVIDERS[...]["max_input_chars"]. A missing limit is deliberately not
# guessed from another CLI's context window: a false limit would reject valid
# review work. Kimi Code rejects a larger prompt before beginning a turn.
RUNTIME_INPUT_LIMITS: dict[str, int] = {"kimi": 1_048_576}
INPUT_LIMIT_PATH_DISPLAY_MAX_CHARS = 160


def runtime_input_limit_chars(runtime: Any) -> int:
    """A declared hard input ceiling, or zero when it is unknown."""
    limit = RUNTIME_INPUT_LIMITS.get(str(runtime or "").strip().lower())
    return limit if type(limit) is int and limit > 0 else 0


def largest_diff_paths(context: str, *, count: int = 3) -> tuple[tuple[str, int], ...]:
    """Display-safe largest patches of one review context (`_largest_diff_paths`).

    The last diff marker is receiver-authored, so a PR body cannot make an
    earlier fake marker drive this diagnostic. Display only: coverage still
    uses the plane's changed-file manifest. The path is rendered like every
    other displayed path (JSON, no marker/tag/mention, P4 part 1): this text
    can reach a pre-review comment the plane posts."""
    _prefix, marker, diff = (context or "").rpartition("\n=== DIFF ===\n")
    if not marker:
        return ()
    starts = list(re.finditer(r"(?m)^diff --git (?P<header>[^\n]*)$", diff))
    patches: list[tuple[str, int]] = []
    for index, match in enumerate(starts):
        header = match.group("header")
        if ' "b/' in header and header.endswith('"'):
            path = header.rsplit(' "b/', 1)[1][:-1]
        elif " b/" in header:
            path = header.rsplit(" b/", 1)[1]
        else:
            continue
        end = starts[index + 1].start() if index + 1 < len(starts) else len(diff)
        display = review_path_display(path)
        if len(display) > INPUT_LIMIT_PATH_DISPLAY_MAX_CHARS:
            display = display[: INPUT_LIMIT_PATH_DISPLAY_MAX_CHARS - 1] + "…"
        patches.append((display, len(diff[match.start() : end])))
    return tuple(sorted(patches, key=lambda item: (-item[1], item[0]))[:count])


def input_limit_error(provider: str, prompt: str, context: str) -> str:
    """Explain a known runtime input rejection before the child is spawned."""
    limit = runtime_input_limit_chars(provider)
    total = len(prompt)
    if not limit or total <= limit:
        return ""
    largest = largest_diff_paths(context)
    paths = (
        ", ".join(f"{path} ({size} chars)" for path, size in largest)
        if largest
        else "no diff paths could be identified"
    )
    return (
        f"review input {total} characters exceeds {provider} runtime input limit "
        f"{limit}; largest diff paths: {paths}. Reduce the review context or have "
        "an operator configure explicit review.skip_files exclusions; no exclusions "
        "were changed."
    )


def input_limit_outcome(provider: str, prompt: str, context: str) -> RunOutcome | None:
    """The typed `input_limit` refusal, or None when the prompt fits."""
    error = input_limit_error(provider, prompt, context)
    if not error:
        return None
    return RunOutcome(False, error, subtype="input_limit", terminal_reason=error)


# ── turn-cap partial output (99ef7f8) ────────────────────────────────────────

PARTIAL_REVIEW_OUTPUT_MAX_BYTES = 12_000
# The report crosses two redaction passes that cut any string at 8,192
# characters (`autop_runner.redact`, `atc.redact`); the bounded output travels
# as a list of shorter segments the plane joins, re-clips and re-redacts.
PARTIAL_SEGMENT_CHARS = 4_000
# Redaction runs on the head of the raw output only (a bound on regex work);
# at least the 12,000-byte budget always survives it.
_PARTIAL_REDACT_MAX_CHARS = 4 * PARTIAL_REVIEW_OUTPUT_MAX_BYTES


def exhausted_partial_output(outcome: Any) -> str:
    """Bounded output only from a typed turn-cap outcome.

    The complete raw stream stays in this machine's run log. This copy goes to
    the job record and a PR attachment, so it is redacted first and clipped to
    a GitHub-safe size. A generic failure's result is never review output: it
    could be a runtime diagnostic or a prompt echo."""
    if not (isinstance(outcome, RunOutcome) and outcome.exhausted):
        return ""
    raw = str(outcome.result or "")[:_PARTIAL_REDACT_MAX_CHARS]
    output = redact_diagnostic(raw, max_len=_PARTIAL_REDACT_MAX_CHARS).strip()
    return rubric.clip(output, PARTIAL_REVIEW_OUTPUT_MAX_BYTES) if output else ""


def partial_output_segments(output: str) -> list[str]:
    """The wire form of `exhausted_partial_output` (see PARTIAL_SEGMENT_CHARS)."""
    return [
        output[i : i + PARTIAL_SEGMENT_CHARS]
        for i in range(0, len(output), PARTIAL_SEGMENT_CHARS)
    ]


def reported_run(outcome: RunOutcome, *, cap: int) -> dict[str, Any]:
    """A failed reviewer run as reported to the plane. 3ad2da6: the result of
    an execution error can be an echoed prompt or transcript, so it is not
    sent; the headline carries the runtime-owned excerpt instead (and a
    login fault's redacted line, spec 029)."""
    if outcome.subtype in RESULT_WITHHELD:
        outcome = dataclasses.replace(outcome, result="")
    return outcome.to_wire(cap=cap)


# ── startup faults (3ad2da6) ─────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class StartupRetry:
    """The narrow startup-fault policy (config.REVIEW_RUNTIME_STARTUP_*)."""

    max_seconds: int = 10
    backoff_seconds: int = 3
    sleep: Callable[[float], None] = time.sleep

    def backoff(self) -> int:
        value = self.backoff_seconds
        if type(value) is not int:
            return 3
        return min(max(value, 0), 60)


DEFAULT_STARTUP = StartupRetry()


def is_startup_failure(outcome: Any, max_seconds: int = 10) -> bool:
    """Whether a review child failed before it could begin meaningful work.

    Only an unpublished `error_during_execution` with zero turns and a
    receiver-measured duration under the limit: a slow, multi-turn,
    published or otherwise-typed failure is a real review failure."""
    if not isinstance(outcome, RunOutcome) or outcome.ok:
        return False
    try:
        elapsed = float(outcome.elapsed_seconds)
    except (TypeError, ValueError):
        return False
    if type(max_seconds) is not int or max_seconds <= 0:
        max_seconds = 10
    return (
        outcome.subtype == "error_during_execution"
        and type(outcome.turns) is int
        and outcome.turns == 0
        and math.isfinite(elapsed)
        and 0 <= elapsed < max_seconds
        and not outcome.pushed
        and not outcome.pushed_sha
        and not outcome.pr
    )


def retry_startup(
    outcome: RunOutcome,
    call: Callable[[], Any],
    *,
    retry_used: bool,
    description: str,
    policy: StartupRetry = DEFAULT_STARTUP,
    log_line: Callable[[str], None] = lambda _line: None,
) -> tuple[RunOutcome, bool]:
    """Spend the one startup retry at whichever call first qualifies
    (`_retry_review_runtime_startup`): (outcome, retry_used)."""
    if retry_used or not is_startup_failure(outcome, policy.max_seconds):
        return outcome, retry_used
    backoff = policy.backoff()
    log_line(f"{description} runtime startup failure — retrying once after {backoff}s")
    policy.sleep(backoff)
    value = call()
    return (value if isinstance(value, RunOutcome) else RunOutcome(*value)), True
