"""Spec 029 US2: a probe answer is a login state and at most one redacted line;
US3: a job run refused its login is a `provider_auth_fault`."""

from __future__ import annotations

import dataclasses
import json

import pytest

from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.provider_auth import (
    LINE_MAX,
    auth_shaped,
    classify_probe,
    fault_runtime,
    reclassify,
    redacted_line,
)
from autop_runner.executor.routing import provider_exhaustion_reason
from autop_runner.executor.runtime import run_agent
from autop_runner.setup import agentauth

pytestmark = pytest.mark.usefixtures("synthetic_checkout")


CLAUDE_400 = json.dumps(
    {
        "type": "result",
        "is_error": True,
        "result": "API Error: 400 status code (no body)",
    }
)


@pytest.mark.parametrize(
    ("provider", "code", "stdout", "stderr", "state"),
    [
        ("codex", 1, "", "error: 401 Unauthorized", "failed"),
        ("codex", 1, "", "Missing bearer or basic authentication in header", "failed"),
        ("claude", 1, CLAUDE_400, "", "failed"),
        ("claude", 1, "", "Not logged in · Please run /login", "failed"),
        ("gemini", 1, "", "Error: Invalid API key provided", "failed"),
        ("claude", 1, "", "authentication_error: token has expired", "failed"),
        ("codex", 1, "", "429 Too Many Requests: rate limit", "inconclusive"),
        ("codex", 1, "", "stream error: 503 Service Unavailable", "inconclusive"),
        ("claude", 1, "", "API Error: 529 overloaded", "inconclusive"),
        ("codex", 1, "", "error sending request: connection refused", "inconclusive"),
        ("gemini", 2, "", "", "inconclusive"),
        ("claude", 0, '{"type": "result", "result": "ok"}', "", "ok"),
        ("codex", 0, "ok", "", "ok"),
    ],
)
def test_classify_probe_table(provider, code, stdout, stderr, state):
    got, line = classify_probe(provider, code, stdout, stderr)
    assert got == state
    assert (line == "") == (state == "ok")


def test_a_claude_error_result_fails_even_with_exit_zero():
    assert classify_probe("claude", 0, CLAUDE_400, "") == (
        "failed",
        "API Error: 400 status code (no body)",
    )


@pytest.mark.parametrize(
    "evidence",
    [
        {"api_error_status": 429},
        {"api_error": "usage_limit_reached"},
        {"api_error": "rate_limit"},
        {"provider_retry_at": 1792162800},
    ],
)
@pytest.mark.parametrize("returncode", [0, 1])
def test_claude_structured_quota_is_not_a_login_failure(evidence, returncode):
    event = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "terminal_reason": "api_error",
            "result": "You've hit your weekly limit",
            **evidence,
        }
    )
    assert classify_probe("claude", returncode, event, "") == (
        "inconclusive",
        "provider usage limit reached; login unverified",
    )


@pytest.mark.parametrize("evidence", [{}, {"api_error": {}}, {"api_error_status": 401}])
def test_probe_never_treats_quota_prose_as_structured_exhaustion(evidence):
    event = json.dumps(
        {"type": "result", "is_error": True, "result": "quota exceeded", **evidence}
    )
    assert classify_probe("claude", 1, event, "")[0] == "failed"


def test_a_timeout_and_a_missing_binary_are_failed():
    assert classify_probe("codex", 0, "", "", timed_out=True) == (
        "failed",
        f"no answer within {agentauth.CHECK_TIMEOUT}s",
    )
    assert classify_probe("codex", 0, "", "", missing_binary=True) == (
        "failed",
        "binary not found",
    )


def test_an_inconclusive_answer_without_output_names_the_exit():
    assert classify_probe("gemini", 7, "", "") == ("inconclusive", "exit 7")


def test_redacted_line_prefers_the_login_line_and_is_bounded():
    text = "\n  \nstarting up\nERROR 401 Unauthorized for sk-abcdefghijkl\nbye"
    assert redacted_line(text) == "ERROR 401 Unauthorized for [redacted]"
    assert redacted_line("\n\n first \nsecond") == "first"
    assert redacted_line("") == ""
    long = "not logged in " + "x" * 1000
    assert len(redacted_line(long)) == LINE_MAX == 300


def test_auth_shaped_is_case_insensitive_and_word_bounded():
    assert auth_shaped("UNAUTHORISED") and auth_shaped("Login Required")
    assert not auth_shaped("request 4011 failed")


def test_redacted_line_applies_the_runners_own_redaction():
    jwt = "eyJ" + "a" * 20 + "." + "b" * 20 + "." + "c" * 20
    line = redacted_line(f"401 Unauthorized: bearer {jwt} ghp_{'x' * 36}")
    assert jwt not in line and "ghp_" not in line
    assert line.startswith("401 Unauthorized: bearer [redacted]")


# ── reclassification of a job run (US3) ──────────────────────────────────────


TOKEN = "sk-ant-oat01-" + "s" * 40


def _failed(**evidence) -> RunOutcome:
    return RunOutcome(False, "", **{"subtype": "error_during_execution", **evidence})


def _classified(outcome: RunOutcome, provider: str = "codex") -> RunOutcome:
    return reclassify(outcome, provider, provider_exhaustion_reason(outcome))


@pytest.mark.parametrize(
    ("evidence", "line"),
    [
        ({"errors": ("unexpected status 401: Unauthorized",)}, "401: Unauthorized"),
        (
            {"stderr_tail": "warn: retry\nMissing bearer or basic authentication"},
            "Missing bearer or basic authentication",
        ),
        (
            {"terminal_reason": "API Error: 400 status code (no body)"},
            "API Error: 400 status code (no body)",
        ),
        ({"stderr_tail": "Error: not logged in"}, "not logged in"),
        ({"errors": ("invalid API key",), "subtype": ""}, "invalid API key"),
    ],
)
def test_a_login_refusal_is_a_provider_auth_fault(evidence, line):
    outcome = _classified(_failed(**evidence))
    assert outcome.subtype == "provider_auth_fault"
    assert outcome.provider == "codex"
    assert line in outcome.terminal_reason
    assert "\n" not in outcome.terminal_reason
    assert len(outcome.terminal_reason) <= LINE_MAX


def test_the_fault_line_is_redacted():
    outcome = _classified(_failed(errors=(f"401 Unauthorized for {TOKEN}",)))
    assert outcome.subtype == "provider_auth_fault"
    assert TOKEN not in outcome.terminal_reason


@pytest.mark.parametrize(
    ("evidence", "line"),
    [
        # A refusal before more than three later stderr lines.
        (
            {"stderr_tail": "Error: not logged in\n" + "noise line\n" * 6},
            "Error: not logged in",
        ),
        # Lengthy earlier diagnostics fill the composite display excerpt.
        (
            {
                "terminal_reason": "r" * 200,
                "errors": ("e" * 200, "f" * 200),
                "stderr_tail": "Missing bearer or basic authentication",
            },
            "Missing bearer or basic authentication",
        ),
        # The refusal sits past LINE_MAX on its own long line.
        ({"errors": ("y" * 600 + " 401 Unauthorized",)}, "401 Unauthorized"),
        (
            {"errors": ("e" * 400, "z" * 500 + f" invalid API key {TOKEN}")},
            "invalid API key [redacted]",
        ),
    ],
)
def test_long_mixed_evidence_keeps_the_refusal_in_its_line(evidence, line):
    outcome = _classified(_failed(**evidence))
    assert outcome.subtype == "provider_auth_fault"
    assert line in outcome.terminal_reason
    assert TOKEN not in outcome.terminal_reason
    assert "\n" not in outcome.terminal_reason
    assert len(outcome.terminal_reason) <= LINE_MAX


@pytest.mark.parametrize(
    "outcome",
    [
        _failed(errors=("429 Too Many Requests",)),
        _failed(errors=("insufficient_quota: quota exceeded",)),
        _failed(errors=("502 Bad Gateway",)),
        _failed(stderr_tail="503 Service Unavailable"),
        RunOutcome(False, "", subtype="error_max_turns", errors=("401",)),
        RunOutcome(False, "", subtype="timeout", stderr_tail="not logged in"),
        RunOutcome(False, "", subtype="cancelled", terminal_reason="401"),
        RunOutcome(False, "", subtype="spawn_failed", stderr_tail="401"),
        RunOutcome(True, "done", errors=("401 Unauthorized",)),
    ],
)
def test_other_endings_keep_their_subtype(outcome):
    assert _classified(outcome) is outcome


@pytest.mark.parametrize(
    "subtype", ["phase_stall", "gate_timeout", "input_limit", "invocation_fault"]
)
def test_only_fr011s_four_endings_are_exempt(subtype):
    # FR-011 exempts error_max_turns, timeout, spawn_failed and cancelled only.
    outcome = _classified(RunOutcome(False, "", subtype=subtype, terminal_reason="401"))
    assert outcome.subtype == "provider_auth_fault"


def test_an_exhaustion_match_wins_over_a_login_line():
    outcome = _failed(errors=("401 Unauthorized",))
    assert reclassify(outcome, "claude", "rate_limit") is outcome


def test_agent_prose_alone_never_triggers():
    outcome = RunOutcome(
        False,
        "I got a 401 Unauthorized; you are not logged in (invalid API key).",
        subtype="error_during_execution",
    )
    assert _classified(outcome) is outcome


def test_fault_runtime_reads_both_report_locations():
    fault = {"subtype": "provider_auth_fault", "provider": "claude"}
    assert fault_runtime({"run": fault}) == "claude"
    assert fault_runtime({"pre_review": {"run": fault}}) == "claude"
    # The pre-review repair carries its run at `pre_review.fix.run`.
    assert fault_runtime({"pre_review": {"fix": {"run": fault}}}) == "claude"
    assert fault_runtime({"run": {"subtype": "timeout", "provider": "claude"}}) == ""
    assert fault_runtime({"pre_review": {"result": "fail_open"}}) == ""
    assert fault_runtime({"error": "RuntimeError"}) == ""


def test_the_fault_headline_names_the_runtime():
    outcome = RunOutcome(
        False, "", subtype="provider_auth_fault", provider="gemini", terminal_reason="x"
    )
    assert outcome.headline() == "Provider login refused (gemini): x"
    assert outcome.to_wire()["provider"] == "gemini"
    unnamed = RunOutcome(False, "", subtype="provider_auth_fault", terminal_reason="x")
    assert unnamed.headline() == "Provider login refused (runtime): x"


def test_claudes_own_error_result_event_is_login_evidence():
    # Claude Code reports a refused login as an `is_error` terminal result
    # (the probe's `claude_error_result`); that event is the CLI's, not prose.
    outcome = RunOutcome(False, "API Error: 400 status code (no body)", "success")
    outcome = dataclasses.replace(outcome, stdout_tail=CLAUDE_400 + "\n")
    classified = _classified(outcome, "claude")
    assert classified.subtype == "provider_auth_fault"
    assert classified.terminal_reason == "API Error: 400 status code (no body)"
    # The same words as plain stdout prose, or under another runtime, are not.
    prose = dataclasses.replace(outcome, stdout_tail="Error: not logged in")
    assert _classified(prose, "claude") is prose
    assert _classified(outcome, "codex") is outcome


def test_a_long_claude_error_result_keeps_its_login_evidence(
    claude_popen, settings, tmp_path
):
    # The refusal opens a result event far longer than the 2000-character
    # stdout tail; the parsed event, not the tail, is the evidence (FR-011).
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "Invalid API key · Please run /login\n" + "x" * 5000,
    }
    claude_popen(stdout=json.dumps(event) + "\n", returncode=1)
    outcome = run_agent(
        tmp_path,
        "x",
        settings=settings,
        max_turns=10,
        model="opus",
        env={"PATH": "/usr/bin"},
    )
    assert "Invalid API key" not in outcome.stdout_tail
    assert "claude_error_result" not in outcome.to_wire()  # stays local
    classified = _classified(outcome, "claude")
    assert classified.subtype == "provider_auth_fault"
    assert classified.provider == "claude"
    assert classified.terminal_reason == "Invalid API key · Please run /login"
