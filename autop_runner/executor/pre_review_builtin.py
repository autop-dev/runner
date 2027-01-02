"""Claude's built-in pre-review session path (control spec 101 US3)."""

from __future__ import annotations

import dataclasses
import os
import pathlib
import re
from collections.abc import Mapping
from typing import Any

from autop_runner.executor import review_coverage as rcov
from autop_runner.executor import review_diff as rd
from autop_runner.executor import rubric
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.review import (
    _REFORMAT_RETRY,
    budget_paragraph,
    pre_review_instructions,
)
from autop_runner.executor.routing import (
    FlowRoute,
    provider_exhaustion_reason,
    reclassified,
)
from autop_runner.executor.runtime import resume_session_args, run_agent
from autop_runner.executor.settings import RuntimeSettings

_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_READ_ONLY_SENTENCE = (
    "This is a read-only review of the supplied context. Do not run formatters, "
    "linters, tests, or repository commands."
)
_FINDING_PATH = re.compile(
    r"^\s*[-*]\s*(?:\*{1,3}|_{1,3})?"
    r"\[(?:BLOCKING|SHOULD|NIT)\](?:\*{1,3}|_{1,3})?\s+"
    r"(?P<path>.+?):[^\s\u2013\u2014]*\d(?=\s*[\u2013\u2014]|\s+-\s)",
    re.IGNORECASE,
)


@dataclasses.dataclass(frozen=True)
class BuiltinResult:
    run: RunOutcome | None = None
    reason: str = ""
    truncated: bool = False
    findings: str = ""


def share_spec(root: pathlib.Path, settings: RuntimeSettings) -> None:
    """Expose a freshly staged, runner-owned spec to the isolated agent group.

    Only use this on the private TemporaryDirectory, never a PR worktree.
    Open the root last so the complete tree is read-only to the agent before
    it becomes reachable. The runner retains ownership and cleanup access.
    """
    if not settings.isolation.separate:
        return
    assert settings.isolation.gid is not None
    for path in [*root.rglob("*"), root]:
        os.chown(path, -1, settings.isolation.gid)
        path.chmod(0o750 if path.is_dir() else 0o640)


def _prompt_parts(
    packet: Mapping[str, Any], append: str, cap: int, review_context: str, *, solo: bool
) -> tuple[str, str, str]:
    instructions = pre_review_instructions(solo=solo).removesuffix(
        "\n\n" + rubric.RUBRIC
    )
    instructions = instructions.replace(_READ_ONLY_SENTENCE, "").strip()
    anchors = "\n\n".join(str(value) for value in packet.get("anchors") or () if value)
    pr_context, marker, _diff = review_context.rpartition("\n=== DIFF ===\n")
    if not marker:
        pr_context = review_context
    heading = "CHANGE REQUEST" if solo else "DRAFT PR"
    context = "\n\n".join(
        value
        for value in (
            anchors,
            f"=== {heading} ===\n{pr_context}" if pr_context else "",
        )
        if value
    )
    skipped = tuple(str(value) for value in packet.get("skip_files") or () if value)
    skip_text = (
        "Drop every finding whose repository-relative path matches review.skip_files: "
        + ", ".join(f"`{value}`" for value in skipped)
        if skipped
        else "No review.skip_files exclusions apply."
    )
    prefix = (
        "Convert the built-in review above into Autop's pre-review verdict. Apply "
        "the pinned SPEC and REVIEW SCOPE below even when the built-in missed a "
        "requirement.\n\n"
        f"{instructions}\n\n"
    )
    suffix = (
        f"\n\n{skip_text}\n\n"
        "Severity mapping: built-in `important` is BLOCKING only for a correctness, "
        "security or data-loss bug, a spec failure, or an acceptance scenario with "
        "no test; otherwise it is SHOULD. Built-in `nit` is NIT. Put pre-existing "
        "findings on `OUT-OF-SCOPE:` lines. Add spec failures the built-in missed."
        + (f"\n\n{append}" if append else "")
        + f"\n\n{rubric.RUBRIC}\n\n{budget_paragraph(cap)}"
    )
    return prefix, context, suffix


def builtin_verdict_prompt(
    packet: Mapping[str, Any],
    append: str,
    cap: int,
    max_chars: int,
    review_context: str,
    *,
    solo: bool = False,
) -> tuple[str, bool]:
    """Build one bounded verdict turn while retaining its output contract."""
    prefix, context, suffix = _prompt_parts(
        packet, append, cap, review_context, solo=solo
    )
    fixed = rcov.input_units(prefix + suffix)
    clipped = rcov.clip_input_units(context, max(0, max_chars - fixed))
    prompt = prefix + clipped + suffix
    if rcov.input_units(prompt) > max_chars:
        return rcov.clip_input_units(prompt, max_chars), True
    return prompt, clipped != context


def _drop_skipped_findings(
    text: str, patterns: tuple[str, ...], prior: frozenset[str] = frozenset()
) -> str:
    if not patterns or not rd.has_strict_first_line_verdict(text):
        return text
    kept = []
    dropped = False
    for line in text.splitlines():
        match = _FINDING_PATH.match(line)
        if match and rd.review_skip_matches(match.group("path"), patterns):
            dropped = True
            continue
        kept.append(line)
    if dropped and not rubric.has_unparsed_severity("\n".join(kept)):
        # Excluded blockers cannot keep a fully covered review in draft.
        # Unparsed severity lines keep the reviewer's original verdict.
        # compute_pre_review still rejects truncated verdict context.
        original_verdict, _body = rd.parse_verdict(text, strict=True)
        outstanding = rubric.mark_resolved(
            "\n".join(kept), prior, verdict=original_verdict
        )
        verdict = "REQUEST_CHANGES" if rubric.has_blocking(outstanding) else "APPROVE"
        kept[0] = f"VERDICT: {verdict}"
    return "\n".join(kept)


def run_builtin(
    route: FlowRoute,
    settings: RuntimeSettings,
    checkout: pathlib.Path,
    packet: Mapping[str, Any],
    *,
    env: dict,
    sink,
    evidence_key: str,
    cancel,
    environment: str,
    append: str,
    review_context: str,
) -> BuiltinResult:
    """Run `/code-review`, then resume its session for Autop's verdict."""
    cfg, effort = route.full, route.full.effort or "high"
    base = str((packet.get("pr") or {}).get("base") or "")
    if not base:
        return BuiltinResult(reason="PR base missing for built-in review")
    if effort not in _EFFORTS:
        return BuiltinResult(reason=f"unsupported built-in effort: {effort}")
    if any(
        value == "ultra" or value.split("=", 1)[0] in {"--fix", "--comment"}
        for value in cfg.extra_args
    ):
        return BuiltinResult(reason="unsafe built-in review argument refused")
    common = {
        "settings": settings,
        "model": cfg.model,
        "backend": cfg.backend,
        "effort": effort,
        "env": env,
        "sink": sink,
        "evidence_key": evidence_key,
        "cancel": cancel,
        "review_only": True,
        "timeout_seconds": route.timeout_seconds or settings.job_timeout_seconds,
    }
    turn1 = reclassified(
        run_agent(
            checkout,
            f"/code-review {effort} --include-nits origin/{base}...HEAD",
            max_turns=max(cfg.max_turns, 40),
            extra_args=[
                *cfg.extra_args,
                "--append-system-prompt",
                environment,
            ],
            **common,
        ),
        "claude",
    )
    if not turn1.ok:
        if provider_exhaustion_reason(turn1):
            return BuiltinResult(run=turn1)
        return BuiltinResult(reason=f"built-in turn 1 failed: {turn1.headline()}")
    if not turn1.session_id:
        return BuiltinResult(
            reason="built-in turn 1 returned no session", findings=turn1.result
        )

    prompt, truncated = builtin_verdict_prompt(
        packet,
        append,
        cfg.max_turns,
        settings.review_input_max_chars,
        review_context,
        solo=settings.profile == "solo",
    )
    resume = resume_session_args(list(cfg.extra_args), turn1.session_id)

    def verdict(text: str) -> RunOutcome:
        return reclassified(
            run_agent(
                checkout,
                text,
                max_turns=cfg.max_turns,
                extra_args=resume,
                **common,
            ),
            "claude",
        )

    turn2 = verdict(prompt)
    if not turn2.ok:
        if provider_exhaustion_reason(turn2):
            return BuiltinResult(run=turn2, truncated=truncated)
        return BuiltinResult(
            reason=f"built-in verdict turn failed: {turn2.headline()}",
            findings=turn1.result,
        )
    if not rd.has_strict_first_line_verdict(turn2.result):
        turn2 = verdict(prompt + _REFORMAT_RETRY)
        if not turn2.ok:
            if provider_exhaustion_reason(turn2):
                return BuiltinResult(run=turn2, truncated=truncated)
            return BuiltinResult(
                reason=f"built-in verdict reformat failed: {turn2.headline()}",
                findings=turn1.result,
            )
    filtered = _drop_skipped_findings(
        turn2.result,
        tuple(str(value) for value in packet.get("skip_files") or ()),
        rubric.prior_findings(packet.get("anchors")),
    )
    return BuiltinResult(
        dataclasses.replace(turn2, result=filtered), truncated=truncated
    )


def run_codex_builtin(
    route: FlowRoute,
    settings: RuntimeSettings,
    checkout: pathlib.Path,
    packet: Mapping[str, Any],
    *,
    env: dict,
    sink,
    evidence_key: str,
    cancel,
) -> BuiltinResult:
    """Run Codex's native read-only review and return its findings for run 2."""
    cfg, effort = route.full, route.full.effort or "high"
    base = str((packet.get("pr") or {}).get("base") or "")
    if not base:
        return BuiltinResult(reason="PR base missing for built-in review")
    if effort not in _EFFORTS:
        return BuiltinResult(reason=f"unsupported built-in effort: {effort}")
    if any(
        value.split("=", 1)[0] in {"--fix", "--comment"} for value in cfg.extra_args
    ):
        return BuiltinResult(reason="unsafe built-in review argument refused")
    run = reclassified(
        run_agent(
            checkout,
            "",
            settings=settings,
            max_turns=cfg.max_turns,
            model=cfg.model,
            provider="codex",
            backend=cfg.backend,
            effort=effort,
            extra_args=list(cfg.extra_args),
            env=env,
            sink=sink,
            evidence_key=evidence_key,
            cancel=cancel,
            review_only=True,
            timeout_seconds=route.timeout_seconds or settings.job_timeout_seconds,
            codex_review_base=f"origin/{base}",
        ),
        "codex",
    )
    if run.ok:
        return BuiltinResult(findings=run.result)
    if provider_exhaustion_reason(run):
        return BuiltinResult(run=run)
    return BuiltinResult(reason=f"built-in turn 1 failed: {run.headline()}")
