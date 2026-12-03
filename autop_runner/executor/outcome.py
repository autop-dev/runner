"""Typed results of an agent run (ported verbatim in meaning from the core).

Source: dispatcher.py `RunOutcome` (8462), `PublicationVerification` (3505),
`_GATE_COMMANDS` / `_gate_from_command` (8402), `_timeout_elapsed_seconds` /
`_timeout_phase` (7476). The only additions are `to_wire()` — the outcome is
now sent to the plane instead of passed to the core's `jobs.finish` — and the
default wall clock, which the core read from `config.JOB_TIMEOUT_SECONDS`.

Publication evidence follows the core's 5e418e2 (#417: an unavailable remote
read is `publication_check_failed`, never `unpublished_work`) and b4c1b5d
(#421: the runner's own push attempts and their bounded stderr).

Review-worktree preflight codes follow 0272b4b (#397) / e36f1fc (#402); the
completion-miss evidence (`stdout_tail`, presence probes) follows f429aeb
(#412). Autop keeps `stdout_tail` on this machine: it is a slice of the agent's
stream (transcript), so `to_wire` drops it and only the local run log carries
it (runner AGENTS.md: raw transcripts never leave the machine).

Watchdog evidence: `pytest_test` (b998e0b, #422) and the `phase_stall`
subtype with its redacted command and last output lines (a7a5bd3 #502,
8197c16 #517). Unlike `stdout_tail`, these cross the protocol: they are the
stalled command's own output, redacted and bounded again in `to_wire` (the
core's `_failure_record` boundary), and the operator needs them to triage.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import pathlib
import re
from typing import Any

from autop_runner.executor.diagnostics import (
    bounded_diagnostic,
    bounded_dirty_detail,
    bounded_tail_diagnostic,
)
from autop_runner.protocol import AUTOP_BLOCKERS, PROTOCOL_MAX
from autop_runner.redact import redact_text

DEFAULT_TIMEOUT_SECONDS = 60 * 60
DEFAULT_PHASE_STALL_TIMEOUT_SECONDS = 300
PYTEST_PROGRESS_MAX_CHARS = 500
PHASE_STALL_OUTPUT_LINES = 20
PHASE_STALL_COMMAND_MAX_CHARS = 500
PHASE_STALL_OUTPUT_LINE_MAX_CHARS = 240
AUTOP_BLOCKER_LIMIT = 10
AUTOP_GUARDS = frozenset({"codex-git", "codex-gh", "credential-git", "credential-gh"})
_ZWSP = "\u200b"
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
# Typed review-worktree preflight subtypes (e36f1fc); the plane retries the
# first two and hands off only the proven-dirty one.
REVIEW_WORKTREE_CODES = frozenset(
    {"worktree_missing", "worktree_probe_failed", "worktree_dirty"}
)


@dataclasses.dataclass(frozen=True)
class PublicationVerification:
    """Receiver-owned evidence for one branch publication checkpoint.

    A process saying that it ran ``git push`` is not publication evidence. The
    remote ref is authoritative, and it must match the worktree commit created
    after this run began. ``pr_state`` intentionally separates an absent PR
    from an unavailable lookup so an API outage never masquerades as a clean
    publication absence.
    """

    # published | unchanged | unpublished_work | publication_check_failed |
    # publication_check_auth_failed (fb0ed26) | credential_invalid (f597b8d)
    state: str
    branch: str
    pre_run_sha: str = ""
    expected_sha: str = ""
    observed_sha: str = ""
    remote_branch_state: str = "unknown"  # present | absent | query_failed | unknown
    remote_query_detail: str = ""
    pr: int | None = None
    pr_state: str = "unknown"  # present | absent | query_failed | terminal | unknown
    worktree: str = ""
    # The runner's own post-run push (b4c1b5d): how many it made, and their
    # redacted, bounded stderr — evidence for the hand-off, never a token.
    receiver_push_attempts: int = 0
    receiver_push_detail: str = ""

    @property
    def published(self) -> bool:
        return self.state == "published"

    @property
    def changed(self) -> bool:
        return self.expected_sha != self.pre_run_sha

    def reason(self) -> str:
        """Render bounded, receiver-derived failure evidence for operators."""
        expected = self.expected_sha or "unknown"
        observed = self.observed_sha or (
            "absent"
            if self.remote_branch_state == "absent"
            else "unavailable"
            if self.remote_branch_state == "query_failed"
            else "unknown"
        )
        before = self.pre_run_sha or "unknown"
        pr = f"#{self.pr}" if self.pr is not None else self.pr_state
        remote_detail = bounded_diagnostic(self.remote_query_detail)
        push_detail = bounded_diagnostic(self.receiver_push_detail)
        return (
            f"{self.state}: "
            f"branch={self.branch!r}; worktree={self.worktree!r}; "
            f"remote_branch={self.remote_branch_state}; expected_sha={expected}; "
            f"observed_remote_sha={observed}; pre_run_sha={before}; pr={pr}"
            + (f"; remote_query_detail={remote_detail}" if remote_detail else "")
            + (
                f"; receiver_push_attempts={self.receiver_push_attempts}"
                if self.receiver_push_attempts
                else ""
            )
            + (f"; receiver_push_stderr={push_detail}" if push_detail else "")
        )


_GATE_COMMANDS = (
    (re.compile(r"\bpytest\b", re.IGNORECASE), "pytest"),
    (re.compile(r"\bruff\s+format\b", re.IGNORECASE), "ruff format"),
    (re.compile(r"\bruff\s+check\b", re.IGNORECASE), "ruff check"),
    (re.compile(r"\bnpm\s+(?:run\s+)?(?:test|lint|build)\b", re.IGNORECASE), "npm"),
    (re.compile(r"\bpnpm\s+(?:run\s+)?(?:test|lint|build)\b", re.IGNORECASE), "pnpm"),
    (re.compile(r"\byarn\s+(?:test|lint|build)\b", re.IGNORECASE), "yarn"),
)
GATE_LABELS = frozenset(label for _pattern, label in _GATE_COMMANDS)


def gate_from_command(command) -> str:
    """Return a safe, fixed gate label from an agent shell command.

    The complete command can contain arbitrary paths, arguments, or accidental
    credentials, so it must not become terminal job evidence. A small fixed
    vocabulary is enough to tell an operator where a timed-out run was.
    """
    if not isinstance(command, str):
        return ""
    for pattern, label in _GATE_COMMANDS:
        if pattern.search(command):
            return label
    return ""


def timeout_elapsed_seconds(value, default: int = DEFAULT_TIMEOUT_SECONDS) -> int:
    """Receiver-measured timeout duration, or the configured deadline."""
    if type(value) is int and 0 < value <= 7 * 24 * 60 * 60:
        return value
    return default


def timeout_phase(value) -> str:
    """Only a fixed repository-gate phase label, never agent-controlled text."""
    if not isinstance(value, str):
        return ""
    return value if value in GATE_LABELS else ""


def stall_command(value) -> str:
    """A stalled command, redacted then bounded (core `_PHASE_STALL_*`)."""
    if not value or not isinstance(value, str):
        return ""
    return bounded_diagnostic(value, PHASE_STALL_COMMAND_MAX_CHARS)


def stall_output(value) -> str:
    """The last `PHASE_STALL_OUTPUT_LINES` non-empty lines, each redacted and
    bounded."""
    if not value or not isinstance(value, str):
        return ""
    lines = [
        bounded_diagnostic(line, PHASE_STALL_OUTPUT_LINE_MAX_CHARS)
        for line in value.splitlines()
    ]
    return "\n".join([line for line in lines if line][-PHASE_STALL_OUTPUT_LINES:])


def _inert(text: str) -> str:
    """Autop: the headline becomes a GitHub comment through the plane's
    hand-off, and command output is untrusted. Neutralise mentions, HTML
    comments (marker forgery) and backticks, as D80 does for partial reviews;
    the core pasted it verbatim."""
    return (
        text.replace("`", "'").replace("<!--", f"<!{_ZWSP}--").replace("@", f"@{_ZWSP}")
    )


def _bounded(value: Any, limit: int, fallback: str) -> str:
    return (
        " ".join(value.split())[:limit] if isinstance(value, str) else ""
    ) or fallback


# 3ad2da6: an execution error's `result` can be an echoed prompt or transcript;
# a reviewer report withholds it (a login fault is one too, spec 029).
RESULT_WITHHELD = frozenset({"error_during_execution", "provider_auth_fault"})


@dataclasses.dataclass(frozen=True)
class RunOutcome:
    """Result of a headless run. Iterates as exactly (ok, result), as in the core."""

    ok: bool
    result: str
    subtype: str = ""
    turns: int = 0
    pushed: bool = False
    pr: str = ""
    # Snapshot of the authoritative push target when the latest successful push
    # event arrived. A later local commit or remote push cannot move this value.
    pushed_sha: str = ""
    # Publication proof, populated only when a reported push or changed
    # worktree failed remote verification.
    publication_branch: str = ""
    publication_expected_sha: str = ""
    publication_observed_sha: str = ""
    publication_remote_branch_state: str = ""
    publication_pr_state: str = ""
    publication_verifier_attempted: bool = False
    # Failure evidence (non-ok paths).
    returncode: int | None = None
    terminal_reason: str = ""
    errors: tuple = ()
    permission_denials: int = 0
    stdout_tail: str = ""  # local only: written to a completion-miss run log
    # local only: Claude's own `is_error` result event, parsed before
    # `stdout_tail` truncates it (spec 029 FR-011: login evidence).
    claude_error_result: str = ""
    # R029: the `attempt-preserve/` ref an incomplete review round's work was
    # pushed to instead of the PR head. Local only, like the two above.
    preserved_ref: str = ""
    stderr_tail: str = ""
    # A fixed label (never an arbitrary command) naming the last observed gate.
    last_gate: str = ""
    dump: str = ""  # basename of the runs/*.log postmortem (stays on this machine)
    # a7d0b2e (#470): the first stream event's bounded label (`malformed`,
    # `untyped` or a protocol type), for an address-review start failure.
    first_event_type: str = ""
    last_event_type: str = ""
    completion_detail: str = ""
    agent_terminal_message: str = ""
    resolved_review_threads: tuple[str, ...] = ()
    unresolved_review_threads: tuple[str, ...] = ()
    # Read-only checkout/ref presence after a real address-review completion
    # miss (f429aeb). None keeps "not probed / probe failed" distinct from a
    # verified absent checkout or branch.
    review_worktree_exists: bool | None = None
    review_branch_exists: bool | None = None
    # Timeout-specific evidence.
    timeout_seconds: int = 0
    last_state: str = ""
    # Unix timestamp from a trusted runtime error event, never agent prose.
    provider_retry_at: float | None = None
    elapsed_seconds: int = 0
    gate_elapsed_seconds: int = 0
    # b998e0b (#422): the last started pytest node id at a gate-watchdog kill,
    # untrusted (the repository's hook wrote it), redacted and bounded.
    pytest_test: str = ""
    # a7a5bd3 (#502): a shell stall is an inactivity failure, not a wall-clock
    # timeout; command and output are redacted and bounded by the watchdog.
    phase_stall_seconds: int = 0
    phase_stall_command: str = ""
    phase_stall_output: str = ""
    # The Claude session id the stream reported (spec 042 S6.3): the plane
    # stores it so the next authoring turn can `--resume` it.
    session_id: str = ""
    # spec 029: the runtime whose login refused a `provider_auth_fault` run.
    provider: str = ""
    # Runner-owned evidence read after the agent exits. These fields cross the
    # wire only at protocol 34 and above.
    autop_blockers: tuple[dict[str, Any], ...] = ()
    autop_blockers_total: int = 0

    def __iter__(self):
        return iter((self.ok, self.result))

    @property
    def exhausted(self) -> bool:
        return self.subtype == "error_max_turns"

    @property
    def result_text(self) -> str:
        """The full final result, before `to_wire`'s 2,000-char tail cut: the
        authoring turn parses its terminal block from it (spec 042 S6.4)."""
        return self.result or ""

    def headline(self, cap: int = 0) -> str:
        """One plain-English sentence naming the cause."""
        if not self.ok and self.subtype in {"", "success", "error_during_execution"}:
            try:
                retry_at = float(self.provider_retry_at)
            except (TypeError, ValueError, OverflowError):
                retry_at = 0
            if (
                not isinstance(self.provider_retry_at, bool)
                and math.isfinite(retry_at)
                and retry_at > 0
            ):
                return "Provider rate limit reached; waiting for quota reset."
            if self.subtype == "success":
                return (
                    f"Agent failed (exit code {self.returncode}; "
                    "terminal subtype success)."
                )
        if self.subtype == "error_max_turns":
            return f"Hit the {cap}-turn cap after {self.turns} turns."
        if self.subtype == "timeout":
            if self.elapsed_seconds:
                headline = (
                    "Wall-clock timeout after "
                    f"{timeout_elapsed_seconds(self.elapsed_seconds)}s — the run was killed."
                )
            else:
                budget = self.timeout_seconds or DEFAULT_TIMEOUT_SECONDS
                headline = f"Wall-clock timeout after {budget}s — the run was killed."
                if self.last_state:
                    headline += f" Last state: {self.last_state}"
            phase = timeout_phase(self.last_gate)
            return headline + (f" Last observed phase: {phase}." if phase else "")
        if self.subtype == "gate_timeout":
            elapsed = self.gate_elapsed_seconds or self.elapsed_seconds
            budget = self.timeout_seconds or DEFAULT_TIMEOUT_SECONDS
            if type(elapsed) is not int or elapsed < 1:
                elapsed = budget
            test = bounded_diagnostic(self.pytest_test, PYTEST_PROGRESS_MAX_CHARS)
            subject = f" while running {_inert(test)}" if test else ""
            headline = (
                f"Pytest gate timeout{subject} after {elapsed}s — the run was stopped "
                f"before the {budget}s wall-clock deadline."
            )
            if self.phase_stall_seconds:
                headline += f" Progress log was silent for {self.phase_stall_seconds}s."
            output = stall_output(self.phase_stall_output)
            if output:
                headline += f" Last output:\n{_inert(output)}"
            return headline
        if self.subtype == "phase_stall":
            elapsed = self.phase_stall_seconds
            if type(elapsed) is not int or not 0 < elapsed <= 24 * 60 * 60:
                elapsed = DEFAULT_PHASE_STALL_TIMEOUT_SECONDS
            command = _inert(
                stall_command(self.phase_stall_command) or "unknown shell command"
            )
            headline = (
                f"Shell phase stalled after {elapsed}s without observable command "
                f"output — stopped `{command}`."
            )
            output = stall_output(self.phase_stall_output)
            test = bounded_diagnostic(self.pytest_test, PYTEST_PROGRESS_MAX_CHARS)
            if test:
                headline += f" Last started test: {_inert(test)}."
            if output:
                headline += f" Last output:\n{_inert(output)}"
            else:
                headline += " No command output was captured to identify the cause."
            return headline
        if self.subtype == "invocation_fault":
            elapsed = self.elapsed_seconds
            if type(elapsed) is not int or elapsed < 0:
                elapsed = 0
            return (
                "Headless invocation fault: stdin-read process received "
                f"SIGTERM (rc={self.returncode}) after {elapsed}s."
            )
        if self.subtype == "spawn_failed":
            return f"Agent failed to start: {self.result}"
        if self.subtype == "provider_auth_fault":
            return f"Provider login refused ({self.provider or 'runtime'}): {self.terminal_reason}"
        if self.subtype == "provider_refusal":
            return "Provider refused the request as a content-safety risk."
        if self.subtype == "error_during_execution":
            # 3ad2da6 (#510): the generic subtype hid the runtime's diagnosis.
            detail = runtime_error_excerpt(self)
            return (
                f"Runtime execution error: {detail}."
                if detail
                else "Runtime execution error without a terminal diagnostic."
            )
        if self.subtype == "completion_missing":
            returncode = "unknown" if self.returncode is None else self.returncode
            turns = (
                self.turns
                if type(self.turns) is int and 0 <= self.turns <= 999_999
                else "unknown"
            )
            event_type = (
                self.last_event_type
                if isinstance(self.last_event_type, str)
                and _LABEL.fullmatch(self.last_event_type)
                else "unknown"
            )
            detail = _bounded(self.completion_detail, 240, "no terminal result event")
            return (
                f"completion_missing: process exited rc={returncode}; turns={turns}; "
                f"last event={event_type}; {detail}."
            )
        if self.subtype == "agent_start_failed":
            # 2e83b2d (#438) renamed the @48839d0 `agent_fast_exit`.
            detail = _bounded(
                self.completion_detail, 400, "session exited before meaningful work"
            )
            return f"agent_start_failed: {detail}."
        if self.subtype == "incomplete_review":
            detail = _bounded(
                self.completion_detail,
                240,
                "review completion prerequisites were not met",
            )
            return f"incomplete_review: {detail}."
        if self.subtype in REVIEW_WORKTREE_CODES and (
            self.subtype != "worktree_missing" or self.completion_detail
        ):
            # e36f1fc. Autop: implement's own `worktree_missing` (no detail)
            # keeps its result headline instead of the review fallback text.
            dirty = self.subtype == "worktree_dirty"
            detail = (
                (
                    bounded_dirty_detail(self.completion_detail, 240)
                    if dirty
                    else bounded_diagnostic(self.completion_detail, 240)
                )
                if isinstance(self.completion_detail, str)
                else ""
            ) or (
                "review worktree has verified unpublished residue"
                if dirty
                else "review worktree preflight did not produce usable diagnostics"
            )
            return f"{self.subtype}: {detail}."
        if self.subtype in {
            "publication_failed",
            "publication_auth_failed",
            "publication_check_failed",
            "publication_check_auth_failed",
            "credential_invalid",
            "unpublished_work",
            "worktree_missing",
            "implementation_blocked",
            "analyst_isolation_failed",
        }:
            if self.agent_terminal_message and self.subtype in {
                "publication_check_failed",
                "publication_check_auth_failed",
                "credential_invalid",
                "unpublished_work",
            }:
                explanation = _inert(
                    bounded_tail_diagnostic(self.agent_terminal_message, 2_000)
                )
                return f"{self.result}\n\nAgent explanation: {explanation}"
            return self.result
        if not self.subtype:
            return (
                f"Agent exited rc={self.returncode} without a result event "
                "— it died mid-run."
            )
        return f"The agent reported {self.subtype}."

    def to_wire(self, *, cap: int = 0, protocol: int = PROTOCOL_MAX) -> dict[str, Any]:
        """The outcome as sent to the plane. Bounded, and without the agent's
        final prose beyond the result tail: the plane stores and serves it."""
        data = dataclasses.asdict(self)
        data.pop("stdout_tail")  # transcript slice: stays in the local run log
        data.pop("claude_error_result")  # read locally by `reclassify`
        data.pop("preserved_ref")  # read locally by the review teardown
        blockers = data.pop("autop_blockers")
        blockers_total = data.pop("autop_blockers_total")
        data["result"] = (self.result or "")[-2000:]
        data["errors"] = [str(e)[:500] for e in self.errors][:20]
        data["resolved_review_threads"] = list(self.resolved_review_threads)[:100]
        data["unresolved_review_threads"] = list(self.unresolved_review_threads)[:100]
        data["exhausted"] = self.exhausted
        data["pytest_test"] = bounded_diagnostic(
            self.pytest_test, PYTEST_PROGRESS_MAX_CHARS
        )
        data["phase_stall_seconds"] = (
            self.phase_stall_seconds
            if type(self.phase_stall_seconds) is int
            and 0 < self.phase_stall_seconds <= 24 * 60 * 60
            else 0
        )
        data["phase_stall_command"] = stall_command(self.phase_stall_command)
        data["phase_stall_output"] = stall_output(self.phase_stall_output)
        data["headline"] = self.headline(cap)
        if protocol >= AUTOP_BLOCKERS and blockers:
            data["autop_blockers"] = list(blockers[:AUTOP_BLOCKER_LIMIT])
            data["autop_blockers_total"] = blockers_total
        return data


def read_autop_blockers(
    path: pathlib.Path,
) -> tuple[tuple[dict[str, Any], ...], int]:
    """Read useful gate-scoped refusal lines; corrupt/unreadable input is inert."""
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    seen: set[bytes] = set()
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except (RecursionError, TypeError, ValueError):
                    continue
                if not isinstance(value, dict):
                    continue
                guard = value.get("guard")
                operation = value.get("operation")
                message = value.get("message")
                gate = value.get("gate")
                if (
                    not isinstance(guard, str)
                    or guard not in AUTOP_GUARDS
                    or not all(
                        isinstance(item, str) for item in (operation, message, gate)
                    )
                    or not all(item.strip() for item in (operation, message, gate))
                ):
                    continue
                operation = redact_text(operation, max_len=60)[:60]
                message = redact_text(message, max_len=300)[:300]
                gate = redact_text(gate, max_len=200)[:200]
                key = (guard, operation, message)
                fingerprint = hashlib.sha256("\0".join(key).encode()).digest()
                if key in grouped:
                    grouped[key]["count"] += 1
                elif fingerprint not in seen and len(grouped) < AUTOP_BLOCKER_LIMIT:
                    grouped[key] = {
                        "guard": guard,
                        "operation": operation,
                        "message": message,
                        "count": 1,
                        "gate": gate,
                    }
                seen.add(fingerprint)
    except (OSError, UnicodeError):
        return (), 0
    return tuple(grouped.values()), len(seen)


def with_autop_blockers(
    outcome: RunOutcome, directory: pathlib.Path | None
) -> RunOutcome:
    if directory is None:
        return outcome
    blockers, total = read_autop_blockers(directory / "guard-refusals.jsonl")
    return dataclasses.replace(
        outcome, autop_blockers=blockers, autop_blockers_total=total
    )


def runtime_error_excerpt(outcome: RunOutcome) -> str:
    """Bounded runtime-owned failure evidence, never agent output (core
    3ad2da6 `_runtime_error_excerpt`).

    `result` and stdout can hold a review body or a prompt echo; the terminal
    reason, the structured errors and stderr are the only surfaces an
    incident may copy. Each is redacted before it is bounded, and stderr
    keeps its last lines, where CLIs put the useful explanation."""
    details: list[str] = []
    terminal_reason = bounded_tail_diagnostic(outcome.terminal_reason, 100)
    if terminal_reason:
        details.append(f"terminal reason: {terminal_reason}")
    for error in tuple(outcome.errors or ())[-2:]:
        detail = bounded_tail_diagnostic(error, 120)
        if detail:
            details.append(f"runtime error: {detail}")
    stderr_tail = "\n".join(str(outcome.stderr_tail or "").splitlines()[-3:])
    stderr = bounded_tail_diagnostic(stderr_tail, 120)
    if stderr:
        details.append(f"stderr: {stderr}")
    return bounded_tail_diagnostic("; ".join(dict.fromkeys(details)), 320)
