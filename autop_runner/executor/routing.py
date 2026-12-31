"""Flow routing: cheap-first tiers, provider fallbacks, exhaustion handling.

Ported from dispatcher.py `run_flow_agent` (10623), `provider_exhaustion_reason`
(10528), `_preflight_escalation_reason` (10615) and their pattern tables, plus
config.py `allowed_tools` / `disallowed_tools` (2402) / `implement_provider_error`
(1601) and the `AgentConfig` shape (1790).

Split (D33): the *plane* resolves the project's routing — the full config, the
optional cheap tier, the fallback chain, and which provider circuits are open —
and ships it in the job packet as a `FlowRoute`. The runner executes that route
with the core's exact tiering/fallback rules. It never writes circuit state:
an exhausted provider is reported through the sink (`provider_exhausted`) and
the plane opens the circuit. Per-flow tool policy (allowed/disallowed tools,
guards) is guard semantics and stays in runner code, not in the packet.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import threading
from collections.abc import Callable, Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.executor import provider_auth
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.runtime import PUBLISHING_FLOWS, run_agent
from autop_runner.executor.settings import (
    SOLO_GH_DENIAL,
    RuntimeSettings,
    solo_allowed_tools,
)
from autop_runner.executor.telemetry import EventSink, valid_provider_retry_at
from autop_runner.executor.transport import implement_test_gate_timeout_seconds

IMPLEMENT_PROVIDERS = frozenset({"claude", "codex"})

# Tool allowlist for unattended runs: specific subcommands only (the core's
# config.ALLOWED_TOOLS default).
ALLOWED_TOOLS = (
    "Read,Edit,Write,"
    "Bash(git add:*),Bash(git commit:*),Bash(git push:*),Bash(git checkout:*),"
    "Bash(git switch:*),Bash(git status:*),Bash(git diff:*),Bash(git fetch:*),"
    "Bash(git restore:*),Bash(git log:*),Bash(git worktree:*),"
    "Bash(gh pr create:*),Bash(gh pr view:*),Bash(gh pr checks:*),Bash(gh pr edit:*),"
    "Bash(gh pr comment:*),"
    "Bash(gh issue view:*),Bash(gh issue comment:*),Bash(gh issue edit:*),"
    "Bash(gh run view:*),Bash(gh project:*),"
    "Bash(npm:*),Bash(npx:*),Bash(pytest:*),Bash(ruff:*),Bash(python:*),Bash(docker:*)"
)


def allowed_tools(flow: str | None = None) -> str:
    """Implement is narrower: the plane owns card transitions after it publishes."""
    if gitenv.RUNNER_PROFILE == "solo":
        return solo_allowed_tools(ALLOWED_TOOLS)
    if flow != "implement":
        return ALLOWED_TOOLS
    return ",".join(t for t in ALLOWED_TOOLS.split(",") if t != "Bash(gh project:*)")


def disallowed_tools(settings: RuntimeSettings, flow: str | None = None) -> str:
    """`--allowedTools` is not a sandbox under skipped permissions, so implement
    also denies Projects commands explicitly."""
    if gitenv.RUNNER_PROFILE == "solo":
        return f"{settings.disallowed_tools},{SOLO_GH_DENIAL}"
    if flow != "implement":
        return settings.disallowed_tools
    return f"{settings.disallowed_tools},Bash(gh project:*)"


@dataclasses.dataclass(frozen=True)
class AgentConfig:
    """One resolved route (the core's `config.AgentConfig` namedtuple)."""

    provider: str
    model: str | None = None
    thinking_tokens: int = 0
    effort: str | None = None
    max_turns: int = 50
    extra_args: tuple[str, ...] = ()
    profile: str = ""
    backend: str = ""

    @classmethod
    def from_wire(cls, data: Mapping[str, Any]) -> AgentConfig:
        return cls(
            provider=str(data.get("provider") or "claude").lower(),
            model=data.get("model") or None,
            thinking_tokens=int(data.get("thinking_tokens") or 0),
            effort=data.get("effort") or None,
            max_turns=int(data.get("max_turns") or 50),
            extra_args=tuple(str(a) for a in data.get("extra_args") or ()),
            profile=str(data.get("profile") or ""),
            backend=str(data.get("backend") or ""),
        )


def route_identity(runtime, backend="") -> str:
    runtime = str(runtime or "").strip().lower()
    backend = str(backend or "").strip().lower()
    return f"{runtime}:{backend}" if backend else runtime


def implement_provider_error(cfg: AgentConfig) -> str | None:
    """Why one resolved route may not run implement (None = allowed)."""
    if cfg.backend:
        return f"backend {cfg.backend!r} is not supported by the runner"
    if cfg.provider in IMPLEMENT_PROVIDERS:
        return None
    return f"{cfg.provider} carries no pre-PR self-review contract"


@dataclasses.dataclass(frozen=True)
class FlowRoute:
    """The plane-resolved routing for one job (packet field `route`)."""

    flow: str
    full: AgentConfig
    cheap: AgentConfig | None = None
    fallbacks: tuple[AgentConfig, ...] = ()
    open_circuits: frozenset[str] = frozenset()
    runner_runtimes: frozenset[str] = frozenset()
    timeout_seconds: int | None = None

    @classmethod
    def from_wire(cls, data: Mapping[str, Any]) -> FlowRoute:
        return cls(
            flow=str(data["flow"]),
            full=AgentConfig.from_wire(data["full"]),
            cheap=AgentConfig.from_wire(data["cheap"]) if data.get("cheap") else None,
            fallbacks=tuple(
                AgentConfig.from_wire(f) for f in data.get("fallbacks") or ()
            ),
            open_circuits=frozenset(str(r) for r in data.get("open_circuits") or ()),
            runner_runtimes=frozenset(
                str(r) for r in data.get("runner_runtimes") or ()
            ),
            timeout_seconds=(
                int(data["timeout_seconds"]) if data.get("timeout_seconds") else None
            ),
        )


_ESCALATION_SIGNALS = (
    (
        "security_risk",
        re.compile(
            r"\b(security|credential|secret|auth(?:entication|orization)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "migration_risk",
        re.compile(r"\b(migration|schema change|data backfill)\b", re.IGNORECASE),
    ),
    (
        "concurrency_risk",
        re.compile(
            r"\b(concurren(?:cy|t)|thread|lock|race condition|deadlock)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cross_subsystem_scope",
        re.compile(
            r"\b(cross[- ](?:repo|system)|multiple subsystems?)\b", re.IGNORECASE
        ),
    ),
)
_UNCERTAINTY_SIGNAL = re.compile(
    r"\b(uncertain|unsure|not sure|ambiguous)\b", re.IGNORECASE
)
# Runtime-owned evidence only (subtype, terminal reason, errors, stderr tail) —
# never the agent's prose, which a prompt injection could steer.
_PROVIDER_EXHAUSTION_PATTERNS = (
    (
        "rate_limit",
        re.compile(
            r"\b(?:rate[ -]?limit|too many requests|http.?429)\b", re.IGNORECASE
        ),
    ),
    (
        "usage_cap",
        re.compile(
            r"\b(?:usage[ -]?(?:cap|limit)|subscription.*(?:limit|cap))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "quota",
        re.compile(
            r"\b(?:quota(?:\s+exceeded)?|insufficient[_ -]?quota)\b", re.IGNORECASE
        ),
    ),
    (
        "credit",
        re.compile(
            r"\b(?:credit(?:s)?\s+(?:exhausted|depleted)|billing hard limit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "capacity",
        re.compile(
            r"\b(?:overloaded|capacity(?:\s+exhausted)?|temporarily unavailable)\b",
            re.IGNORECASE,
        ),
    ),
)
_NOT_PROVIDER_EXHAUSTION = re.compile(
    r"\b(?:invalid|expired|unauthori[sz]ed|forbidden|permission|credential|api key|"
    r"max.?turns|context|timeout|malformed)\b",
    re.IGNORECASE,
)
PROVIDER_REFUSAL = "provider_refusal"
PROVIDER_REFUSAL_REASON = "provider refused the request as a content-safety risk"
_CODEX_CONTENT_SAFETY_REFUSAL = re.compile(
    r"\bcontent was flagged for possible cybersecurity risk\b", re.IGNORECASE
)
_FALLBACK_NOTE = (
    "\n\nA prior provider was exhausted before completion. "
    "Continue in this same worktree. Before editing or publishing, "
    "inspect existing commits, uncommitted changes, remote branch, "
    "and PR state; preserve already completed work and do not create "
    "a duplicate commit, push, comment, or PR."
)
_REFUSAL_FALLBACK_NOTE = (
    "\n\nA prior provider refused the request as a content-safety risk. "
    "Continue in this same worktree. Before editing or publishing, "
    "inspect existing commits, uncommitted changes, remote branch, "
    "and PR state; preserve already completed work and do not create "
    "a duplicate commit, push, comment, or PR."
)


def provider_exhaustion_reason(outcome: RunOutcome) -> str:
    """Normalise trusted provider-unavailability evidence, else ``""``."""
    if outcome.ok or outcome.subtype in {"error_max_turns", "timeout", "spawn_failed"}:
        return ""
    evidence = "\n".join(
        str(value)
        for value in (
            outcome.subtype,
            outcome.terminal_reason,
            *outcome.errors,
            outcome.stderr_tail,
        )
        if value
    )[-6000:]
    if _NOT_PROVIDER_EXHAUSTION.search(evidence):
        return ""
    # Populated only by the runtime-event parser: explicit rate-limit evidence
    # even when the terminal event collapses it into a generic API error.
    if valid_provider_retry_at(outcome.provider_retry_at) is not None:
        return "rate_limit"
    for reason, pattern in _PROVIDER_EXHAUSTION_PATTERNS:
        if pattern.search(evidence):
            return reason
    return ""


def reclassify_provider_refusal(outcome: RunOutcome, provider: str) -> RunOutcome:
    """Reduce a stable provider refusal event to fixed, report-safe evidence.

    Only parsed runtime error events are trusted. The agent result, stdout and
    stderr are deliberately not classifiers: any of them can contain prompt or
    repository text. The complete process stream remains in the local dump.
    """
    if outcome.ok or provider != "codex":
        return outcome
    if (
        outcome.last_event_type != "turn.failed"
        or not _CODEX_CONTENT_SAFETY_REFUSAL.search(str(outcome.terminal_reason or ""))
    ):
        return outcome
    return dataclasses.replace(
        outcome,
        result=PROVIDER_REFUSAL_REASON,
        subtype=PROVIDER_REFUSAL,
        terminal_reason=PROVIDER_REFUSAL_REASON,
        errors=(),
        stderr_tail="",
        completion_detail="",
        agent_terminal_message="",
        provider=provider,
    )


def reclassified(outcome: RunOutcome, provider: str) -> RunOutcome:
    """`provider_auth.reclassify` for a run made outside `run_flow_agent`
    (spec 029 FR-011): content refusal is reduced first, while the exhaustion
    detector still wins over login-fault classification."""
    outcome = reclassify_provider_refusal(outcome, provider)
    if outcome.subtype == PROVIDER_REFUSAL:
        return outcome
    return provider_auth.reclassify(
        outcome, provider, provider_exhaustion_reason(outcome)
    )


def preflight_escalation_reason(prompt: str) -> str:
    for reason, pattern in _ESCALATION_SIGNALS:
        if pattern.search(prompt):
            return reason
    return ""


def run_flow_agent(
    route: FlowRoute,
    cwd: pathlib.Path,
    prompt: str,
    *,
    settings: RuntimeSettings,
    env: dict | None = None,
    sink: EventSink | None = None,
    evidence_key: str | None = None,
    cancel: threading.Event | None = None,
    run_one: Callable[[AgentConfig], RunOutcome] | None = None,
    **kwargs: Any,
) -> RunOutcome:
    """Run one flow with its bounded cheap-first policy (core semantics).

    The full config is always the second (or only) tier; a cheap tier runs at
    most once. Publishing flows get the Stop-hook guard; implement also gets
    the pre-PR review guard, Projects blocking, its own wall clock and a
    pytest-gate budget.
    """
    flow = route.flow
    kwargs.setdefault("publish_guard", flow in PUBLISHING_FLOWS)
    kwargs.setdefault("pre_pr_review_guard", flow == "implement")
    kwargs.setdefault("block_project", flow == "implement")
    if flow == "implement":
        timeout_seconds = route.timeout_seconds or settings.job_timeout_seconds
        kwargs.setdefault("timeout_seconds", timeout_seconds)
        kwargs.setdefault(
            "test_gate_timeout_seconds",
            implement_test_gate_timeout_seconds(timeout_seconds),
        )
        kwargs.setdefault("allowed_tools", allowed_tools(flow))
        kwargs.setdefault("disallowed_tools", disallowed_tools(settings, flow))
    attempts: list[dict[str, Any]] = []
    exhausted: list[dict[str, Any]] = []

    def record(attempt: dict[str, Any], **fields: Any) -> None:
        attempts.append(attempt)
        del attempts[:-20]
        if sink is not None:
            sink.update(provider_attempts=list(attempts), **fields)

    def invoke(
        cfg: AgentConfig,
        tier: str,
        reason: str = "",
        attempt_reason: str = "",
        attempt_prompt: str | None = None,
    ) -> RunOutcome:
        # Cheap and fallback tiers resolve their own configs: re-check that the
        # runtime carries the pre-PR self-review contract.
        purpose_error = implement_provider_error(cfg) if flow == "implement" else None
        if purpose_error:
            return RunOutcome(
                False,
                f"invalid implement route: {purpose_error}",
                subtype="spawn_failed",
            )
        attempt = {
            "profile": cfg.profile,
            "runtime": cfg.provider,
            "model": cfg.model or "",
            "tier": tier,
        }
        if cfg.backend:
            attempt["backend"] = cfg.backend
        if attempt_reason:
            attempt["reason"] = attempt_reason
        record(
            attempt,
            model=cfg.model or "",
            model_tier=tier,
            escalation_reason=reason,
            final_provider=cfg.provider,
            final_backend=cfg.backend,
            last_action=f"{flow} via {tier}" + (f" ({reason})" if reason else ""),
        )
        if run_one is not None:
            return run_one(cfg)
        return run_agent(
            cwd,
            attempt_prompt or prompt,
            settings=settings,
            max_turns=cfg.max_turns,
            model=cfg.model,
            provider=cfg.provider,
            backend=cfg.backend,
            thinking_tokens=cfg.thinking_tokens,
            effort=cfg.effort,
            extra_args=list(cfg.extra_args),
            env=env,
            sink=sink,
            evidence_key=evidence_key,
            cancel=cancel,
            flow=flow,
            **kwargs,
        )

    exhausted_routes: set[str] = set()
    unavailable_routes: set[str] = set()

    def as_outcome(value: Any) -> RunOutcome:
        # The core accepted plain (ok, result) tuples here; keep that contract.
        return value if isinstance(value, RunOutcome) else RunOutcome(*value)

    def run_chain(primary: AgentConfig, tier: str, reason: str = "") -> RunOutcome:
        """The tier and its fallbacks once. Publication evidence makes a
        continuation ambiguous, so mutating flows fail closed instead of
        risking a duplicate commit, push, comment, or PR."""
        configs = [primary, *route.fallbacks]
        circuits_enabled = bool(route.fallbacks)
        tried: set[str] = set()
        fallback_reason = ""
        active_prompt = prompt
        last: RunOutcome | None = None
        for index, cfg in enumerate(configs):
            identity = route_identity(cfg.provider, cfg.backend)
            if identity in tried:
                continue
            tried.add(identity)
            if identity in exhausted_routes:
                continue
            if identity in unavailable_routes:
                continue
            # Control spec 065 stamps the claiming runner's offered runtimes;
            # skipping here avoids spawning a CLI whose login did not qualify it.
            if route.runner_runtimes and cfg.provider not in route.runner_runtimes:
                skipped = {
                    "profile": cfg.profile,
                    "runtime": cfg.provider,
                    "model": cfg.model or "",
                    "tier": tier,
                    "reason": "runtime_unavailable",
                    **({"backend": cfg.backend} if cfg.backend else {}),
                }
                record(skipped)
                unavailable_routes.add(identity)
                continue
            if circuits_enabled and identity in route.open_circuits:
                skipped = {
                    "profile": cfg.profile,
                    "runtime": cfg.provider,
                    "model": cfg.model or "",
                    "tier": tier,
                    "reason": "cooldown_open",
                }
                if cfg.backend:
                    skipped["backend"] = cfg.backend
                record(skipped)
                continue
            outcome = as_outcome(
                invoke(cfg, tier, reason, fallback_reason, active_prompt)
            )
            if outcome.ok:
                return outcome
            outcome = reclassify_provider_refusal(outcome, cfg.provider)
            refused = outcome.subtype == PROVIDER_REFUSAL
            # A stable content-safety refusal is not a capacity signal even if
            # the same event happens to carry a generic retry timestamp.
            exhausted_reason = "" if refused else provider_exhaustion_reason(outcome)
            # spec 029: a refused login is this runner's fault, not the
            # provider's — no circuit report, no fallback.
            outcome = provider_auth.reclassify(outcome, cfg.provider, exhausted_reason)
            last = outcome
            if outcome.subtype == provider_auth.FAULT or (
                not exhausted_reason and not refused
            ):
                return outcome
            if exhausted_reason:
                exhausted_routes.add(identity)
                fallback_reason = exhausted_reason
            else:
                fallback_reason = PROVIDER_REFUSAL
            if attempts:
                attempts[-1]["reason"] = fallback_reason
            if exhausted_reason:
                # The plane opens the circuit (it owns that state, D33).
                exhausted.append(
                    {
                        "route": identity,
                        "reason": exhausted_reason,
                        "provider_retry_at": outcome.provider_retry_at,
                        "circuits_enabled": circuits_enabled,
                    }
                )
                if sink is not None:
                    sink.update(
                        provider_attempts=list(attempts),
                        provider_exhausted=list(exhausted),
                    )
            elif sink is not None:
                sink.update(provider_attempts=list(attempts))
            if flow in PUBLISHING_FLOWS and (outcome.pushed or outcome.pr):
                return outcome
            if index < len(configs) - 1:
                active_prompt = prompt + (
                    _FALLBACK_NOTE if exhausted_reason else _REFUSAL_FALLBACK_NOTE
                )
        if last is None and unavailable_routes.intersection(tried):
            providers = ", ".join(cfg.provider for cfg in configs)
            result = f"no configured route runs on this runner: {providers}"
            return RunOutcome(False, result, "spawn_failed")
        return last or RunOutcome(False, "all configured providers are cooling down")

    if route.cheap is None:
        return run_chain(route.full, "standard")
    reason = preflight_escalation_reason(prompt)
    if reason:
        return run_chain(route.full, "escalated", reason)
    outcome = as_outcome(run_chain(route.cheap, "cheap"))
    if outcome.ok:
        return outcome
    if outcome.subtype in {"timeout", "gate_timeout", "phase_stall"}:
        # The killed run's preservation hand-off comes first; another provider
        # would spend a full budget before the work could be saved (a stalled
        # shell phase too, core a7a5bd3).
        return outcome
    if outcome.subtype == provider_auth.FAULT:
        return outcome  # spec 029: the full tier is no fallback for a login
    if outcome.subtype == PROVIDER_REFUSAL:
        return outcome
    full_identity = route_identity(route.full.provider, route.full.backend)
    if full_identity in exhausted_routes or full_identity in unavailable_routes:
        return outcome
    exhausted_reason = provider_exhaustion_reason(outcome)
    if exhausted_reason:
        return run_chain(route.full, "escalated", exhausted_reason)
    reason = (
        "explicit_uncertainty"
        if _UNCERTAINTY_SIGNAL.search(outcome.result or "")
        else "failed_verification"
    )
    return run_chain(route.full, "escalated", reason)
