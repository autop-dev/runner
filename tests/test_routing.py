"""Cheap-first routing and provider fallback (core semantics, plane-resolved route).

Ported from example-org/autopilot-core@48839d0 tests/test_adaptive_routing.py (the
run_flow_agent cases). The core built routes from projects.json through
config.cheap_config/fallback_configs; here the plane resolves them, so each
test constructs the FlowRoute that project config resolves to. Circuit state
is the plane's: the runner reports `provider_exhausted` instead of writing a
circuit file, and receives open circuits in the route.
"""

from __future__ import annotations

from autop_runner.executor import routing
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import (
    AgentConfig,
    FlowRoute,
    reclassified,
    run_flow_agent,
)
from autop_runner.executor.telemetry import ListSink

OPUS = AgentConfig(provider="claude", model="opus")
HAIKU = AgentConfig(provider="claude", model="haiku")
BACKUP = AgentConfig(provider="codex", model="gpt-5.6-sol", profile="backup")
GEMINI = AgentConfig(provider="gemini", model="g-2")


def _run(
    monkeypatch, settings, tmp_path, route, prompt="small fix", fake=None, sink=None
):
    seen = []

    def default(*args, **kwargs):
        seen.append(kwargs)
        return RunOutcome(True, "done")

    def recorder(*args, **kwargs):
        seen.append(kwargs)
        return fake(*args, **kwargs)

    monkeypatch.setattr(routing, "run_agent", recorder if fake else default)
    outcome = run_flow_agent(route, tmp_path, prompt, settings=settings, sink=sink)
    return outcome, seen


def test_failure_escalates_once_and_records_reason(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    calls = []

    def fake(*args, **kwargs):
        calls.append(kwargs["model"])
        return (len(calls) == 2, "verification failed")

    sink = ListSink()
    outcome, _ = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)
    assert outcome.ok  # always a RunOutcome here (the core passed tuples through)
    assert calls == ["haiku", "opus"]
    last = [u for u in sink.updates if "model_tier" in u][-1]
    assert last["model_tier"] == "escalated"
    assert last["escalation_reason"] == "failed_verification"


def test_pytest_gate_timeout_does_not_spend_an_adaptive_retry(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False, "pytest gate timeout", subtype="gate_timeout"
        ),
    )
    assert outcome.subtype == "gate_timeout"
    assert [call["model"] for call in seen] == ["haiku"]


def test_phase_stall_does_not_spend_an_adaptive_retry(monkeypatch, settings, tmp_path):
    """Core a7a5bd3 (#502): a killed shell needs preservation, not another
    provider run."""
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False, "shell phase stalled", subtype="phase_stall"
        ),
    )
    assert outcome.subtype == "phase_stall"
    assert [call["model"] for call in seen] == ["haiku"]


def test_risky_scope_skips_cheap_attempt(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    _, seen = _run(
        monkeypatch, settings, tmp_path, route, prompt="add a database migration"
    )
    assert [c["model"] for c in seen] == ["opus"]


def test_concurrency_words_skip_cheap_attempt(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    for word in ("concurrency", "concurrent"):
        _, seen = _run(
            monkeypatch, settings, tmp_path, route, prompt=f"fix {word} risk"
        )
        assert [c["model"] for c in seen] == ["opus"]


def test_implement_allows_codex_fallback(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, fallbacks=(BACKUP,))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False, "", subtype="error_during_execution", errors=("rate limit exceeded",)
        ),
    )
    assert not outcome.ok
    assert [c["provider"] for c in seen] == ["claude", "codex"]


def test_trusted_retry_timestamp_reports_exhaustion_and_uses_fallback(
    monkeypatch, settings, tmp_path
):
    reset_at = 1_700_000_900
    route = FlowRoute("ci_fix", full=OPUS, fallbacks=(BACKUP,))

    def fake(*args, **kwargs):
        if kwargs["provider"] == "claude":
            return RunOutcome(
                False,
                "The weekly limit was reached.",
                subtype="success",
                terminal_reason="api_error",
                provider_retry_at=reset_at,
            )
        return RunOutcome(True, "done")

    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)
    assert outcome.ok
    assert [c["provider"] for c in seen] == ["claude", "codex"]
    merged = sink.merged()
    assert merged["final_provider"] == "codex"
    assert merged["provider_attempts"] == [
        {
            "profile": "",
            "runtime": "claude",
            "model": "opus",
            "tier": "standard",
            "reason": "rate_limit",
        },
        {
            "profile": "backup",
            "runtime": "codex",
            "model": "gpt-5.6-sol",
            "tier": "standard",
            "reason": "rate_limit",
        },
    ]
    # The plane opens the circuit from this report (D33).
    assert merged["provider_exhausted"] == [
        {
            "route": "claude",
            "reason": "rate_limit",
            "provider_retry_at": reset_at,
            "circuits_enabled": True,
        }
    ]


def test_codex_content_safety_refusal_uses_fallback_once(
    monkeypatch, settings, tmp_path
):
    codex = AgentConfig(provider="codex", model="gpt-6.2-sol")
    route = FlowRoute("ci_fix", full=codex, fallbacks=(OPUS,))
    prompts = []

    def fake(*args, **kwargs):
        prompts.append(args[1])
        if kwargs["provider"] == "codex":
            return RunOutcome(
                False,
                "raw stream tail",
                subtype="error_during_execution",
                errors=(
                    "This content was flagged for possible cybersecurity risk. "
                    "Please revise the request.",
                ),
                terminal_reason=(
                    "This content was flagged for possible cybersecurity risk. "
                    "Please revise the request."
                ),
                last_event_type="turn.failed",
                stderr_tail="untrusted diagnostic",
                provider_retry_at=1_700_000_900,
            )
        return RunOutcome(True, "fallback completed")

    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)

    assert outcome.ok and outcome.result == "fallback completed"
    assert [call["provider"] for call in seen] == ["codex", "claude"]
    assert prompts[0] == "small fix"
    assert prompts[1].startswith("small fix\n\nA prior provider refused the request")
    assert sink.merged()["provider_attempts"] == [
        {
            "profile": "",
            "runtime": "codex",
            "model": "gpt-6.2-sol",
            "tier": "standard",
            "reason": "provider_refusal",
        },
        {
            "profile": "",
            "runtime": "claude",
            "model": "opus",
            "tier": "standard",
            "reason": "provider_refusal",
        },
    ]
    assert "provider_exhausted" not in sink.merged()


def test_codex_content_safety_refusal_without_fallback_is_safe_and_specific(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("ci_fix", full=AgentConfig(provider="codex", model="gpt-6.2-sol"))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "possibly echoed prompt",
            subtype="error_during_execution",
            errors=("This content was flagged for possible cybersecurity risk.",),
            terminal_reason=(
                "This content was flagged for possible cybersecurity risk."
            ),
            last_event_type="turn.failed",
            stderr_tail="possibly sensitive stderr",
        ),
    )

    assert [call["provider"] for call in seen] == ["codex"]
    assert outcome.subtype == "provider_refusal" and outcome.provider == "codex"
    assert outcome.result == "provider refused the request as a content-safety risk"
    assert outcome.terminal_reason == outcome.result
    assert outcome.errors == () and outcome.stderr_tail == ""
    assert (
        outcome.headline() == "Provider refused the request as a content-safety risk."
    )


def test_direct_codex_turn_reclassifies_content_safety_refusal_without_retry():
    outcome = reclassified(
        RunOutcome(
            False,
            "failed",
            subtype="error_during_execution",
            errors=("This content was flagged for possible cybersecurity risk.",),
            terminal_reason=(
                "This content was flagged for possible cybersecurity risk."
            ),
            last_event_type="turn.failed",
        ),
        "codex",
    )

    assert outcome.subtype == "provider_refusal"
    assert (
        outcome.headline() == "Provider refused the request as a content-safety risk."
    )


def test_other_codex_turn_failure_does_not_trigger_fallback(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=AgentConfig(provider="codex", model="gpt-6.2-sol"),
        fallbacks=(OPUS,),
    )
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "failed",
            subtype="error_during_execution",
            errors=("The request failed because the network disconnected.",),
        ),
    )

    assert outcome.subtype == "error_during_execution"
    assert [call["provider"] for call in seen] == ["codex"]


def test_earlier_codex_content_safety_error_does_not_override_terminal_failure(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=AgentConfig(provider="codex", model="gpt-6.2-sol"),
        fallbacks=(OPUS,),
    )
    errors = (
        "This content was flagged for possible cybersecurity risk.",
        "The request failed because the network disconnected.",
    )
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "failed",
            subtype="error_during_execution",
            errors=errors,
            terminal_reason="The request failed because the network disconnected.",
            last_event_type="turn.failed",
        ),
    )

    assert outcome.subtype == "error_during_execution"
    assert outcome.errors == errors
    assert [call["provider"] for call in seen] == ["codex"]


def test_cheap_content_safety_refusal_without_fallback_does_not_run_full(
    monkeypatch, settings, tmp_path
):
    codex = AgentConfig(provider="codex", model="cheap")
    route = FlowRoute("ci_fix", full=OPUS, cheap=codex)
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "failed",
            subtype="error_during_execution",
            errors=("This content was flagged for possible cybersecurity risk.",),
            terminal_reason=(
                "This content was flagged for possible cybersecurity risk."
            ),
            last_event_type="turn.failed",
        ),
    )

    assert outcome.subtype == "provider_refusal"
    assert [call["provider"] for call in seen] == ["codex"]


def test_published_content_safety_refusal_fails_closed_before_fallback(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=BACKUP, fallbacks=(OPUS,))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "failed",
            subtype="error_during_execution",
            errors=("This content was flagged for possible cybersecurity risk.",),
            terminal_reason=(
                "This content was flagged for possible cybersecurity risk."
            ),
            last_event_type="turn.failed",
            pushed=True,
        ),
    )

    assert outcome.subtype == "provider_refusal" and outcome.pushed
    assert [call["provider"] for call in seen] == ["codex"]


def test_open_circuit_skips_its_route(monkeypatch, settings, tmp_path):
    route = FlowRoute(
        "ci_fix", full=OPUS, fallbacks=(BACKUP,), open_circuits=frozenset({"claude"})
    )
    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, sink=sink)
    assert outcome.ok
    assert [c["provider"] for c in seen] == ["codex"]
    assert sink.merged()["provider_attempts"][0]["reason"] == "cooldown_open"


def test_runner_runtimes_skips_a_route_this_runner_lacks(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        fallbacks=(BACKUP,),
        runner_runtimes=frozenset({"codex"}),
    )
    prompts = []

    def fake(*args, **kwargs):
        prompts.append(args[1])
        return RunOutcome(True, "done")

    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)

    assert outcome.ok
    assert [call["provider"] for call in seen] == ["codex"]
    assert prompts == ["small fix"]
    merged = sink.merged()
    assert merged["provider_attempts"][0] == {
        "profile": "",
        "runtime": "claude",
        "model": "opus",
        "tier": "standard",
        "reason": "runtime_unavailable",
    }
    assert "provider_exhausted" not in merged


def test_runner_runtimes_skips_every_unoffered_entry_in_order(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        fallbacks=(GEMINI, BACKUP),
        runner_runtimes=frozenset({"codex"}),
    )
    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, sink=sink)

    assert outcome.ok
    assert [call["provider"] for call in seen] == ["codex"]
    assert [attempt["runtime"] for attempt in sink.merged()["provider_attempts"]] == [
        "claude",
        "gemini",
        "codex",
    ]
    assert [
        attempt.get("reason") for attempt in sink.merged()["provider_attempts"][:2]
    ] == ["runtime_unavailable", "runtime_unavailable"]


def test_empty_runner_runtimes_preserves_the_all_circuits_outcome(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        fallbacks=(BACKUP,),
        open_circuits=frozenset({"claude", "codex"}),
    )
    outcome, seen = _run(monkeypatch, settings, tmp_path, route)

    assert outcome.result == "all configured providers are cooling down"
    assert seen == []


def test_agent_result_prose_alone_never_reports_exhaustion(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=OPUS, fallbacks=(BACKUP,))
    sink = ListSink()
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(False, "rate limit exceeded"),
        sink=sink,
    )
    assert not outcome.ok
    assert [c["provider"] for c in seen] == ["claude"]
    assert "provider_exhausted" not in sink.merged()


def test_invalid_credentials_do_not_trigger_fallback(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, fallbacks=(BACKUP,))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False, "", errors=("invalid API key",), provider_retry_at=1_700_000_900
        ),
    )
    assert not outcome.ok
    assert [c["provider"] for c in seen] == ["claude"]


def test_published_mutating_attempt_fails_closed_before_fallback(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=OPUS, fallbacks=(BACKUP,))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "",
            errors=("rate limit",),
            pushed=True,
            provider_retry_at=1_700_000_900,
        ),
    )
    assert not outcome.ok
    assert [c["provider"] for c in seen] == ["claude"]


def test_unconfigured_flow_ignores_circuits(monkeypatch, settings, tmp_path):
    """Without fallbacks there is nothing to route around: an open circuit is
    not consulted (the core's circuits_enabled rule)."""
    route = FlowRoute("implement", full=OPUS, open_circuits=frozenset({"claude"}))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(False, "", errors=("rate limit exceeded",)),
    )
    assert not outcome.ok and len(seen) == 1


def test_implement_runs_codex_cheap_tier_then_escalates_to_claude_full(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "implement", full=OPUS, cheap=AgentConfig(provider="codex", model="cheap")
    )

    def fake(*args, **kwargs):
        if kwargs["provider"] == "codex":
            return RunOutcome(False, "", errors=("quota exceeded",))
        return RunOutcome(True, "done")

    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake)
    assert outcome.ok
    assert [c["provider"] for c in seen] == ["codex", "claude"]


def test_exhausted_cheap_provider_is_not_retried_as_full(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=OPUS, cheap=HAIKU)
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(False, "", errors=("quota exceeded",)),
    )
    assert not outcome.ok
    assert [c["provider"] for c in seen] == ["claude"]


def test_cheap_tier_escalates_to_an_offered_full_and_skips_an_unoffered_fallback(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        cheap=HAIKU,
        fallbacks=(BACKUP,),
        runner_runtimes=frozenset({"claude"}),
    )

    def fake(*args, **kwargs):
        if kwargs["model"] == "haiku":
            return RunOutcome(False, "verification failed")
        return RunOutcome(False, "", errors=("quota exceeded",))

    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)

    assert not outcome.ok
    assert [call["model"] for call in seen] == ["haiku", "opus"]
    assert sink.merged()["provider_attempts"][-1]["reason"] == "runtime_unavailable"


def test_unavailable_full_is_not_retried_after_the_cheap_chain(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        cheap=HAIKU,
        fallbacks=(BACKUP,),
        runner_runtimes=frozenset({"codex"}),
    )
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *args, **kwargs: RunOutcome(False, "ordinary failure"),
    )

    assert not outcome.ok and outcome.result == "ordinary failure"
    assert [call["provider"] for call in seen] == ["codex"]


def test_unavailable_runtime_precedes_its_open_circuit(monkeypatch, settings, tmp_path):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        cheap=HAIKU,
        fallbacks=(BACKUP,),
        open_circuits=frozenset({"claude"}),
        runner_runtimes=frozenset({"codex"}),
    )
    sink = ListSink()
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *args, **kwargs: RunOutcome(False, "ordinary failure"),
        sink=sink,
    )

    assert not outcome.ok and outcome.result == "ordinary failure"
    assert [call["provider"] for call in seen] == ["codex"]
    reasons = [attempt.get("reason") for attempt in sink.merged()["provider_attempts"]]
    assert reasons == ["runtime_unavailable", None]


def test_all_routes_unavailable_names_the_providers(monkeypatch, settings, tmp_path):
    route = FlowRoute(
        "ci_fix",
        full=OPUS,
        fallbacks=(BACKUP,),
        runner_runtimes=frozenset({"gemini"}),
    )
    outcome, seen = _run(monkeypatch, settings, tmp_path, route)

    assert outcome == RunOutcome(
        False,
        "no configured route runs on this runner: claude, codex",
        subtype="spawn_failed",
    )
    assert seen == []


def test_implement_rejects_a_runtime_without_the_review_contract(
    monkeypatch, settings, tmp_path
):
    route = FlowRoute("implement", full=AgentConfig(provider="gemini", model="g"))
    outcome, seen = _run(monkeypatch, settings, tmp_path, route)
    assert outcome.subtype == "spawn_failed" and "self-review" in outcome.result
    assert seen == []


def test_implement_gets_its_guards_and_tool_policy(monkeypatch, settings, tmp_path):
    route = FlowRoute("implement", full=OPUS, timeout_seconds=4000)
    _, seen = _run(monkeypatch, settings, tmp_path, route)
    call = seen[0]
    assert (
        call["publish_guard"] and call["pre_pr_review_guard"] and call["block_project"]
    )
    assert call["timeout_seconds"] == 4000
    assert call["test_gate_timeout_seconds"] == 3000
    assert "Bash(gh project:*)" not in call["allowed_tools"]
    assert call["disallowed_tools"].endswith("Bash(gh project:*)")


def test_review_flow_gets_no_publishing_guards(monkeypatch, settings, tmp_path):
    _, seen = _run(monkeypatch, settings, tmp_path, FlowRoute("pr_review", full=OPUS))
    assert not seen[0]["publish_guard"] and not seen[0]["pre_pr_review_guard"]


def test_route_round_trips_from_the_packet():
    route = FlowRoute.from_wire(
        {
            "flow": "implement",
            "full": {"provider": "claude", "model": "opus", "max_turns": 140},
            "cheap": {"provider": "claude", "model": "haiku"},
            "fallbacks": [{"provider": "codex", "profile": "backup"}],
            "open_circuits": ["codex"],
            "runner_runtimes": ["claude", "codex"],
            "timeout_seconds": 5400,
        }
    )
    assert route.full.max_turns == 140 and route.cheap.model == "haiku"
    assert route.fallbacks[0].profile == "backup"
    assert route.open_circuits == frozenset({"codex"})
    assert route.runner_runtimes == frozenset({"claude", "codex"})
    assert (
        FlowRoute.from_wire(
            {"flow": "ci_fix", "full": {"provider": "claude"}}
        ).runner_runtimes
        == frozenset()
    )


def test_a_login_refusal_is_a_provider_auth_fault_not_an_exhaustion(
    monkeypatch, settings, tmp_path
):
    # spec 029 US3: a refused login is the runner's fault — no circuit report,
    # no fallback, no escalation from a cheap tier.
    route = FlowRoute("ci_fix", full=OPUS, cheap=HAIKU, fallbacks=(BACKUP,))
    sink = ListSink()
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False,
            "",
            subtype="error_during_execution",
            terminal_reason="API Error: 400 status code (no body)",
        ),
        sink=sink,
    )
    assert outcome.subtype == "provider_auth_fault"
    assert outcome.provider == "claude"
    assert "API Error: 400 status code (no body)" in outcome.terminal_reason
    assert [c["model"] for c in seen] == ["haiku"]
    assert "provider_exhausted" not in sink.merged()
    assert "reason" not in sink.merged()["provider_attempts"][0]


def test_a_rate_limit_naming_a_401_stays_an_exhaustion(monkeypatch, settings, tmp_path):
    route = FlowRoute("ci_fix", full=OPUS, fallbacks=(BACKUP,))

    def fake(*args, **kwargs):
        if kwargs["provider"] == "claude":
            return RunOutcome(
                False, "", errors=("429 Too Many Requests (after 401 retry)",)
            )
        return RunOutcome(True, "done")

    sink = ListSink()
    outcome, seen = _run(monkeypatch, settings, tmp_path, route, fake=fake, sink=sink)
    assert outcome.ok
    assert [c["provider"] for c in seen] == ["claude", "codex"]
    assert sink.merged()["provider_exhausted"][0]["reason"] == "rate_limit"


def test_a_claude_error_result_login_refusal_is_a_provider_auth_fault(
    monkeypatch, settings, tmp_path
):
    import json

    event = {"type": "result", "subtype": "success", "is_error": True}
    event["result"] = "Invalid API key · Please run /login"
    route = FlowRoute("ci_fix", full=OPUS, fallbacks=(BACKUP,))
    outcome, seen = _run(
        monkeypatch,
        settings,
        tmp_path,
        route,
        fake=lambda *a, **k: RunOutcome(
            False, event["result"], "success", stdout_tail=json.dumps(event)
        ),
    )
    assert outcome.subtype == "provider_auth_fault" and outcome.provider == "claude"
    assert outcome.terminal_reason == "Invalid API key · Please run /login"
    assert [c["provider"] for c in seen] == ["claude"]
