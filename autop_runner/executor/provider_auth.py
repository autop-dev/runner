"""A provider login, judged from what its CLI answered (spec 029).

`autop agent status` and the worker's login probe ask each provider the same
tiny question; the answer is reduced here to a state and at most one redacted
line. Only the exit code, stdout and stderr are read — never a credential, an
env file or a provider's home.

* `ok` — exit 0 and no Claude error result;
* `failed` — a Claude error result other than structured exhaustion (C64), a
  login-shaped line, a missing binary or no answer within the timeout: the
  runtime cannot serve;
* `inconclusive` — any other non-zero exit (a network error, a provider 5xx, a
  rate limit): says nothing about the login.

A job run whose runtime-owned evidence is a login refusal is reclassified
`provider_auth_fault` (`reclassify`); the worker re-probes that runtime before
it claims again (`fault_runtime`).
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Mapping
from typing import Any

from autop_runner.executor.outcome import RunOutcome
from autop_runner.redact import redact_text

# What a refused login looks like across the three CLIs.
AUTH_PATTERNS = (
    re.compile(
        r"\b401\b|unauthori[sz]ed|missing bearer or basic authentication"
        r"|API Error: 400 status code \(no body\)|not logged in|invalid api key"
        r"|authentication_error|token has expired|login required",
        re.IGNORECASE,
    ),
)
# Anything shaped like a credential is cut from a reported line, in case a
# CLI ever echoes what it was given.
SECRETISH = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|AIza[0-9A-Za-z_\-]{6,})")
LINE_MAX = 300
TIMEOUT_SECONDS = 180
FAULT = "provider_auth_fault"
# Endings that name their own cause; a login line in their evidence is noise
# (FR-011 names exactly these four).
NEVER_RECLASSIFIED = frozenset(
    {"error_max_turns", "timeout", "spawn_failed", "cancelled"}
)


def claude_error_result(stdout: str) -> str | None:
    """The `result` of an `is_error` JSON result line — Claude Code's own
    words for a refused call (`API Error: 400 status code (no body)`)."""
    for line in reversed(stdout.splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            if data.get("is_error"):
                return str(data.get("result") or data.get("subtype") or "error")
            return None
    return None


def _claude_exhausted(stdout: str) -> bool:
    """Only runtime-owned quota fields exempt an error from login failure.

    C64 narrows spec 029's catch-all: a 429 / usage-limit result says nothing
    about login validity. Never infer this from assistant or result prose.
    """
    from autop_runner.executor.telemetry import runtime_provider_retry_at

    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            if not event.get("is_error"):
                return False
            return (
                event.get("api_error_status") == 429
                or event.get("api_error") in ("usage_limit_reached", "rate_limit")
                or runtime_provider_retry_at(event) is not None
            )
    return False


def auth_shaped(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in AUTH_PATTERNS)


def redacted_line(text: str) -> str:
    """One line of `text`: the first login-shaped one, else the first
    non-empty one; credential-shaped strings cut (the runner's own redaction,
    then `SECRETISH`), at most 300 characters."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    line = next(
        (line for line in lines if auth_shaped(line)), lines[0] if lines else ""
    )
    return SECRETISH.sub("[redacted]", redact_text(line))[:LINE_MAX]


def classify_probe(
    provider: str,
    returncode: int,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool = False,
    missing_binary: bool = False,
) -> tuple[str, str]:
    """`(state, line)` for one probe answer; the line is empty for `ok`."""
    if timed_out:
        return "failed", f"no answer within {TIMEOUT_SECONDS}s"
    if missing_binary:
        return "failed", "binary not found"
    stdout, stderr = stdout or "", stderr or ""
    error = claude_error_result(stdout) if provider == "claude" else None
    if returncode == 0 and error is None:
        return "ok", ""
    if error is not None:
        if _claude_exhausted(stdout):
            return "inconclusive", "provider usage limit reached; login unverified"
        return "failed", redacted_line(error) or "error"
    for text in (stderr, stdout):
        if auth_shaped(text):
            return "failed", redacted_line(text)
    line = redacted_line(stderr) or redacted_line(stdout) or f"exit {returncode}"
    return "inconclusive", line


def reclassify(
    outcome: RunOutcome, provider: str, exhaustion_reason: str
) -> RunOutcome:
    """A failed run whose runtime-owned evidence (terminal reason, error
    events, stderr, Claude's own `is_error` result event — never the agent's
    `result`) is a login refusal becomes a `provider_auth_fault` carrying the
    runtime and one redacted line. An exhaustion match wins: a rate limit is
    the provider's, not the login's."""
    if outcome.ok or outcome.subtype in NEVER_RECLASSIFIED or exhaustion_reason:
        return outcome
    # The sources whole, not the bounded display excerpt: a refusal after
    # long earlier diagnostics must still be found, and kept in the line.
    sources = [outcome.terminal_reason, *(outcome.errors or ()), outcome.stderr_tail]
    if provider == "claude":
        # The whole parsed event: the stdout tail may have cut its start.
        sources.append(
            outcome.claude_error_result
            or claude_error_result(outcome.stdout_tail or "")
            or ""
        )
    line = next(filter(None, (_login_line(str(text or "")) for text in sources)), "")
    if not line:
        return outcome
    return dataclasses.replace(
        outcome, subtype=FAULT, provider=provider, terminal_reason=line
    )


def _login_line(text: str) -> str:
    """The first login-shaped line of `text`, redacted, then bounded to
    `LINE_MAX` around the refusal so the bound never cuts it; `""` if
    none (or the only match was inside a credential)."""
    for raw in text.splitlines():
        if not auth_shaped(raw):
            continue
        line = SECRETISH.sub("[redacted]", redact_text(raw.strip(), max_len=len(raw)))
        match = next(filter(None, (p.search(line) for p in AUTH_PATTERNS)), None)
        if match is None:
            continue
        start = 0 if match.end() <= LINE_MAX else match.start()
        return line[start : start + LINE_MAX]
    return ""


def fault_runtime(detail: Mapping[str, Any]) -> str:
    """The runtime of a `provider_auth_fault` reported at `detail.run`,
    `detail.pre_review.run` or the repair's `detail.pre_review.fix.run`, else
    `""`."""
    pre_review = detail.get("pre_review")
    pre_review = pre_review if isinstance(pre_review, Mapping) else {}
    fix = pre_review.get("fix")
    for run in (
        detail.get("run"),
        pre_review.get("run"),
        fix.get("run") if isinstance(fix, Mapping) else None,
    ):
        if isinstance(run, Mapping) and run.get("subtype") == FAULT:
            return str(run.get("provider") or "")
    return ""
