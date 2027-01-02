"""`pre_review`, runner side: a second model reviews the coder's draft PR and
its BLOCKING findings get one bounded repair run.

Ported from dispatcher.py @48839d0 `pre_review` (14933) from the PR branch on,
`_pre_review_fix` (14744), `_pre_review_fix_continuation` (14666),
`_pre_review_fix_outcome_contract` (14647) and the repair classifiers
(`PreReviewFixOutcome`, `_pre_review_fix_public_diagnostic`,
`_pre_review_fix_failure_reason`, `_coerce_pre_review_fix_outcome`,
`_pre_review_declined_all`, `_pre_review_has_partial_decline`,
`_pre_review_continuation_reason`, 14490-14640).

Split (D36). Before dispatch the plane checked the hold labels, the attempt
cap, "already pre-reviewed this head", that the pre-review route is a second
model, and resolved the head SHA, branch and spec anchor. After this outcome
the plane marks the draft ready as Autop ATC only on approval of its current
head (C15), then moves the card and sets statuses. Findings stay in local run
evidence. Repairs require another independent review; failed reviews, failed
repairs and coder declines keep the draft unready under the bounded retry cap.
The legacy `fail_open` result name is retained on the wire but never opens the
readiness gate.

The runner reads the diff with the job token, runs the reviewer in a scratch
directory, and, for BLOCKING findings, runs the repair on the PR branch in a
review worktree through the implement route, pushing as Autop Coder. A repair
is accepted only on a verified push to the PR head or a new, trusted,
`DECLINE:` / `reason:` declaration from the coder (core ed6add5; the old
all-DECLINED table is still accepted while old-prompt repairs drain).

Core 307aa9d: the reviewer input is split at whole-file boundaries under the
runtime-safe cap and bounded by the invocation limit (`_pre_review_chunks`);
the plane sends the changed-file manifest and the limits in the packet.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.credentials.env import agent_env
from autop_runner.executor import (
    credential_check,
    gitops,
    pre_review_builtin,
    provider_auth,
    publication,
    publication_push,
    read_repos,
    rubric,
    runtime_prep,
    spec_inputs,
)
from autop_runner.executor import review_completion as rc
from autop_runner.executor import review_coverage as rcov
from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_preflight as rp
from autop_runner.executor import review_runtime as rt
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.flowkit import (
    clone_for,
    conflict_note,
    spec_refusal_reason,
    stage_packet_spec,
)
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.pre_review_outcome import (  # noqa: F401 — re-exported
    PreReviewFixOutcome,
    _turns,
    coerce_fix_outcome,
    continuation_reason,
    declined_all,
    ensure_fix_dump,
    fix_failure_reason,
    fix_outcome_contract,
    fix_public_diagnostic,
    fix_retryable,
    has_partial_decline,
)
from autop_runner.executor.prompts import (
    Conventions,
    read_repos_section,
    with_contract,
)
from autop_runner.executor.publication import bounded_diagnostic
from autop_runner.executor.review import (
    environment_paragraph,
    make_reviewer,
    stage_review_spec,
)
from autop_runner.executor.review_checkout import (
    CheckoutAbandoned,
    CheckoutFailed,
    HeadMoved,
    head_checkout,
)
from autop_runner.executor.review_task import solo_conversation
from autop_runner.executor.routing import (
    AgentConfig,
    FlowRoute,
    allowed_tools,
    disallowed_tools,
    implement_provider_error,
    reclassified,
    run_flow_agent,
)
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.transport import implement_test_gate_timeout_seconds
from autop_runner.tools import review_bash_guard
from autop_runner.worker import LeaseSession, Outcome

log = logging.getLogger("autop.runner.pre_review")


class _EngineSink:
    """Pass through telemetry while remembering the provider that actually ran."""

    def __init__(self, inner, captured: dict[str, str]):
        self.inner, self.captured = inner, captured

    def update(self, **fields: Any) -> None:
        if fields.get("final_provider"):
            self.captured["provider"] = str(fields["final_provider"])
        self.inner.update(**fields)

    def activity(self, line: str) -> None:
        self.inner.activity(line)


def _provider_cli_version(
    provider: str,
    settings: RuntimeSettings,
    env: Mapping[str, str],
    cwd: pathlib.Path,
) -> str:
    """The provider CLI's first version line, or empty best-effort evidence."""
    child_env = agent_env(env)
    binary = (
        settings.claude_bin
        if provider == "claude"
        else runtime_prep.resolve_agent_bin(settings, provider, child_env)
    )
    if not binary:
        return ""
    try:
        proc = subprocess.Popen(
            [binary, "--version"],
            env=child_env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **settings.isolation.child_kwargs(),
        )
        try:
            stdout, _ = proc.communicate(timeout=min(10, settings.job_timeout_seconds))
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                settings.isolation.kill_process(proc)
            proc.communicate()
            return ""
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode:
        return ""
    lines = stdout.splitlines()
    return lines[0].strip() if lines else ""


def _custom_engine_record(
    route: FlowRoute,
    settings: RuntimeSettings,
    *,
    provider: str | None = None,
    cli_version: str = "",
) -> dict[str, str]:
    provider = provider or route.full.provider
    effort = route.full.effort or ""
    native = (
        "ignored"
        if provider == "gemini"
        else "xhigh"
        if provider == "codex" and effort == "max"
        else effort
    )
    reason = ""
    if not settings.pre_review_builtin:
        reason = "disabled on runner"
    elif provider == "gemini" and effort:
        reason = "effort unsupported by provider"
    elif provider == "codex" and effort == "max":
        reason = "max clamped to xhigh"
    return {
        "path": "custom",
        "effort": effort,
        "native": native,
        "cli_version": cli_version,
        "reason": reason,
    }


# ── the repair run ───────────────────────────────────────────────────────────


@dataclasses.dataclass
class RepairContext:
    """Everything a PR-branch repair run needs (the core read these from
    `project`, `config` and the job key)."""

    repo: str
    pr: int
    branch: str
    repo_dir: pathlib.Path
    env: dict
    settings: RuntimeSettings
    route: FlowRoute  # the implement route: the complementary coding profile
    conventions: Conventions
    coder_bot: str
    append: str = ""
    sink: Any = None
    cancel: threading.Event | None = None
    job_key: str = ""
    # Protocol 13: the closing issue's pinned spec (implement's shape), staged
    # after the review reset, which cleans any leftover copy (atc#54, C39).
    spec: Mapping[str, Any] | None = None


def _implement_timeout(ctx: RepairContext) -> int:
    return ctx.route.timeout_seconds or ctx.settings.job_timeout_seconds


def fix_continuation(
    ctx: RepairContext, blockers: str, why: str, wt: pathlib.Path
) -> RunOutcome:
    """One final, one-turn repair continuation on the resolved route.

    Not a queue retry and deliberately no cheap/fallback routing: a second
    provider session would make the bounded continuation less predictable."""
    cfg: AgentConfig = ctx.route.full
    route_error = implement_provider_error(cfg)
    if route_error:
        return RunOutcome(
            False, f"invalid implement route: {route_error}", subtype="spawn_failed"
        )
    if cfg.provider != "claude":
        # External CLIs expose no equivalent to Claude's --max-turns: refuse
        # rather than silently widen the one-turn bound to the full timeout.
        return RunOutcome(
            False,
            f"{cfg.provider} cannot enforce a one-turn continuation",
            subtype="spawn_failed",
        )
    solo = ctx.settings.profile == "solo"
    decline = (
        f"or write the complete decline declaration to `{rc.REPLY_FILE}` now."
        if solo
        else "or post the complete decline declaration now."
    )
    prompt = with_contract(
        "Your pre-review repair did not reach a valid terminal outcome because "
        f"{why}. This is ONE final continuation turn: do not start unrelated work, "
        "promise future work, or leave a gate running. Finish and push the repair, "
        f"{decline}\n\n"
        + fix_outcome_contract(ctx.conventions, ctx.pr, ctx.repo, ctx.branch, solo=solo)
        + conflict_note(wt, ctx.repo_dir, ctx.branch, ctx.env)
        + f"\n\nBLOCKING findings:\n{blockers}"
        + (solo_conversation(ctx.repo, ctx.pr, ctx.env) if solo else ""),
        ctx.append,
    )

    timeout = _implement_timeout(ctx)
    start_sha = gitops.head_sha(wt, env=ctx.env)
    outcome = run_agent(
        wt,
        prompt,
        settings=ctx.settings,
        max_turns=1,
        model=cfg.model,
        provider=cfg.provider,
        backend=cfg.backend,
        thinking_tokens=cfg.thinking_tokens,
        effort=cfg.effort,
        extra_args=list(cfg.extra_args),
        env=ctx.env,
        sink=ctx.sink,
        evidence_key=ctx.job_key,
        cancel=ctx.cancel,
        publish_guard=True,
        pre_pr_review_guard=True,
        block_project=True,
        timeout_seconds=timeout,
        test_gate_timeout_seconds=implement_test_gate_timeout_seconds(timeout),
        allowed_tools=allowed_tools("implement"),
        disallowed_tools=disallowed_tools(ctx.settings, "implement"),
        pushed_sha_resolver=lambda: rw.verified_pushed_pr_sha(
            ctx.repo, ctx.pr, wt, env=ctx.env
        ),
        publication_verifier=lambda: publication.verified_pushed_branch_sha(
            ctx.repo, ctx.branch, wt, pre_run_sha=start_sha, env=ctx.env
        ),
        # 23baf41: a repair run always keeps its local run dump.
        capture_run_dump=True,
        flow="implement",
    )
    return reclassified(outcome, cfg.provider)  # spec 029: a refused login


def _cancelled(ctx: RepairContext) -> bool:
    return bool(ctx.cancel is not None and ctx.cancel.is_set())


def pre_review_fix(ctx: RepairContext, blockers: str) -> PreReviewFixOutcome:
    """One bounded pre-review repair through the implement route (the core's
    `_pre_review_fix`). The plane refused a pre-review route equal to the
    implement route, so the repair is always the complementary profile."""
    repo, pr, branch, env = ctx.repo, ctx.pr, ctx.branch, ctx.env
    if not ctx.repo_dir.exists():
        return PreReviewFixOutcome(False, "pre-review worktree unavailable")
    # 0272b4b: the typed preflight detail (missing / probe failed / dirty /
    # foreign) is the private reason; the public diagnostic stays generic. As
    # in the core, the repair gets no repair-and-retry: it fails this round.
    wt, resolve_failure = rw.review_worktree(ctx.repo_dir, branch, ctx.job_key, env=env)
    if resolve_failure is not None:
        return PreReviewFixOutcome(
            False,
            "review worktree preparation failed: " + rp.failure_detail(resolve_failure),
            public_diagnostic="review worktree preparation failed",
        )
    reset_failure = rw.reset_review_worktree(
        wt, ctx.repo_dir, branch, ctx.job_key, env=env
    )
    if reset_failure is not None:
        return PreReviewFixOutcome(
            False,
            "review worktree preparation failed: " + rp.failure_detail(reset_failure),
            public_diagnostic="review worktree preparation failed",
        )
    wt = rw.freshen_for_job(wt, ctx.repo_dir, repo=repo, pr=pr, env=env)
    try:
        spec_note = stage_packet_spec(wt, {"spec": ctx.spec})
    except (spec_inputs.SpecInputError, OSError) as exc:
        return PreReviewFixOutcome(
            False,
            spec_refusal_reason(exc),
            public_diagnostic="pinned spec staging failed",
        )
    before_sha = gitops.head_sha(wt, env=env)
    # A decline must be new to this repair round: read before spawning so an
    # older coder table cannot turn a no-progress process into success.
    completion_before = rw.review_completion_snapshot(
        repo, pr, env=env, coder_bot=ctx.coder_bot, conventions=ctx.conventions
    )
    solo = ctx.settings.profile == "solo"
    findings = f"\n\nBLOCKING findings:\n{blockers}"
    if solo:
        findings += solo_conversation(repo, pr, env)
    contract = fix_outcome_contract(ctx.conventions, pr, repo, branch, solo=solo)
    prompt = with_contract(
        f"A second-model pre-review of your DRAFT PR #{pr} (branch `{branch}`) in {repo} "
        "found the BLOCKING items below. Address EXACTLY these: fix each — with a test when "
        "it is an acceptance scenario — or decline it with a one-line reason citing the spec. "
        "No refactoring beyond them. Run every gate in the foreground, then push to "
        f"`{branch}`. Do not end this run while a gate is still running or promise to resume "
        "later.\n\n"
        + contract
        + spec_note
        + conflict_note(wt, ctx.repo_dir, branch, env)
        + findings,
        ctx.append,
    )

    def run_repair(repair_prompt: str) -> RunOutcome:
        return run_flow_agent(
            dataclasses.replace(ctx.route, flow="implement"),
            wt,
            repair_prompt,
            settings=ctx.settings,
            env=env,
            sink=ctx.sink,
            evidence_key=ctx.job_key,
            cancel=ctx.cancel,
            pushed_sha_resolver=lambda: rw.verified_pushed_pr_sha(
                repo, pr, wt, env=env
            ),
            publication_verifier=lambda: publication.verified_pushed_branch_sha(
                repo, branch, wt, pre_run_sha=before_sha, env=env
            ),
            # 23baf41 (#423): success is classified after the run, so
            # the full stream stays in the local run log either way.
            capture_run_dump=True,
        )

    def checked_outcome(value) -> RunOutcome:
        """Preserve the final agent message before completion checks rewrite it."""
        value = value if isinstance(value, RunOutcome) else RunOutcome(*value)
        value = dataclasses.replace(
            value, agent_terminal_message=rd.bounded_tail_diagnostic(value.result)
        )
        return ensure_fix_dump(
            rw.incomplete_review_outcome(
                value, wt, ctx.repo_dir, env=env, branch=branch
            ),
            wt,
            ctx.settings,
        )

    def observed_outcome(run) -> tuple[RunOutcome, str]:
        """Add remote push proof to one checked repair result."""
        reply_ready = solo and rc.clear_solo_reply(wt)
        value = run()
        value = value if isinstance(value, RunOutcome) else RunOutcome(*value)
        # The runner pushes a changed repair itself and proves it (b4c1b5d);
        # never for a cancelled run or an aborted job.
        value = publication_push.checkpoint(
            value,
            repo,
            branch,
            wt,
            ctx.repo_dir,
            pre_run_sha=before_sha,
            env=env,
            pr=pr,
            cancelled=lambda: _cancelled(ctx),
        )
        if value.subtype in credential_check.CREDENTIAL_SUBTYPES:
            # 0471f06: an auth fault on the runner's proof is not an
            # incomplete repair; completion checks must not rename it.
            return value, gitops.head_sha(wt, env=env)
        value = checked_outcome(value)
        observed_sha = gitops.head_sha(wt, env=env)
        if (
            reply_ready
            and (value.ok or value.exhausted)
            and completion_before is not None
            and completion_before[0] == (getattr(wt, "source_sha", "") or before_sha)
            and before_sha
            and observed_sha == before_sha
        ):
            rc.post_solo_reply(
                wt,
                repo,
                pr,
                env,
                completion_before[0],
                [ctx.conventions.marker, ctx.conventions.review_complete, "DECLINE:"],
                cancelled=lambda: _cancelled(ctx) or value.subtype == "cancelled",
            )
        # Non-Claude runtimes emit no vcs_state_changed event, and a runtime
        # can push then time out before reporting it: the remote PR ref is the
        # checkpoint either way.
        if not value.pushed_sha and observed_sha and observed_sha != before_sha:
            pushed_sha = rw.verified_pushed_pr_sha(repo, pr, wt, env=env)
            if pushed_sha:
                value = dataclasses.replace(value, pushed=True, pushed_sha=pushed_sha)
        return ensure_fix_dump(value, wt, ctx.settings), observed_sha

    completion_after = None
    try:
        with gitops.busy(wt):
            outcome, after_sha = observed_outcome(lambda: run_repair(prompt))
            if outcome.subtype in {"gate_timeout", "phase_stall"} and not _cancelled(
                ctx
            ):
                diagnostic = fix_public_diagnostic(outcome)
                if ctx.sink is not None:
                    ctx.sink.update(
                        last_action="retrying pre-review repair with gate diagnostic"
                    )
                retry_prompt = with_contract(
                    "The previous pre-review repair gate was stopped. Retry the same "
                    "BLOCKING findings using this receiver-owned diagnostic; start from "
                    "the named hung test and bounded output instead of blindly rerunning "
                    "the full suite.\n\n"
                    f"Previous gate diagnostic:\n{diagnostic}\n\n"
                    + contract
                    + spec_note
                    + conflict_note(wt, ctx.repo_dir, branch, env)
                    + findings,
                    ctx.append,
                )
                outcome, after_sha = observed_outcome(lambda: run_repair(retry_prompt))
            completion_after = (
                rw.review_completion_snapshot(
                    repo,
                    pr,
                    env=env,
                    coder_bot=ctx.coder_bot,
                    conventions=ctx.conventions,
                )
                if outcome.ok and after_sha == before_sha
                else None
            )
            why = continuation_reason(
                outcome, completion_before, completion_after, blockers
            )
            if (
                why
                and not _cancelled(ctx)
                and outcome.subtype not in credential_check.CREDENTIAL_SUBTYPES
            ):
                if ctx.sink is not None:
                    ctx.sink.update(
                        last_action="pre-review repair incomplete — one-turn continuation"
                    )
                outcome, after_sha = observed_outcome(
                    lambda: fix_continuation(ctx, blockers, why, wt)
                )
                # The continuation may have posted a new complete table: never
                # reuse the first round's partial snapshot as its proof.
                completion_after = None
    except gitops.WorktreeBusyError:
        raise
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — leave the draft retryable on runtime failure
        if _cancelled(ctx):
            return PreReviewFixOutcome(False, "cancelled by operator")
        log.warning("pre-review fix raised %s", type(exc).__name__)
        return PreReviewFixOutcome(False, f"fix run raised {type(exc).__name__}")
    if _cancelled(ctx):
        return PreReviewFixOutcome(False, "cancelled by operator")
    reason = fix_failure_reason(outcome, before_sha=before_sha, after_sha=after_sha)
    unchanged_head = bool(before_sha and after_sha and before_sha == after_sha)
    if (outcome.ok and reason.startswith("no code diff")) or (
        outcome.exhausted and reason and unchanged_head
    ):
        if completion_after is None:
            completion_after = rw.review_completion_snapshot(
                repo, pr, env=env, coder_bot=ctx.coder_bot, conventions=ctx.conventions
            )
        if declined_all(completion_before, completion_after, blockers):
            return PreReviewFixOutcome(
                True,
                "declined every blocker with a spec rationale",
                declined=True,
                terminal_message=outcome.agent_terminal_message,
                public_diagnostic=fix_public_diagnostic(outcome),
                pushed_sha="",
                turns=_turns(outcome),
            )
        if outcome.ok:
            reason = "no code diff or complete decline rationale from the fix run"
    fixed = not reason
    retryable = not fixed and fix_retryable(outcome)
    return PreReviewFixOutcome(
        fixed,
        reason,
        terminal_message=outcome.agent_terminal_message,
        public_diagnostic=fix_public_diagnostic(outcome),
        # A verified partial push of a retryable miss is reported too: the
        # plane makes it the head of this attempt sequence without a reset
        # (23baf41), so partial pushes cannot reopen the per-head allowance.
        pushed_sha=outcome.pushed_sha if fixed or retryable else "",
        run=outcome,
        turns=_turns(outcome),
        retryable=retryable,
    )


# ── the flow ─────────────────────────────────────────────────────────────────


def compute_pre_review(
    packet: Mapping[str, Any],
    repo: str,
    *,
    review,
    repair: RepairContext | None,
    env: dict | None,
    cancelled=lambda: False,
    input_max_chars: int = rcov.REVIEW_INPUT_MAX_CHARS,
    startup: rt.StartupRetry = rt.DEFAULT_STARTUP,
    log_line=lambda _line: None,
    prepared_review: tuple[RunOutcome, bool] | None = None,
    builtin_findings: str = "",
) -> dict[str, Any]:
    """The core's pre_review from the diff read to the publish decision; the
    returned dict is the plane's `pre_review` outcome block.

    `reviewer_healthy` (3ad2da6) says a reviewer call succeeded: the plane's
    recovery signal for an unhealthy (project, runtime). A failed reviewer
    call's run travels as `run` (without its result text) so the plane can
    recognise a startup fault, and a turn-capped one's bounded output as
    `partial_review_output` (99ef7f8)."""
    pr = int(packet["pr"]["number"])
    sha = str(packet["pr"]["head_sha"]).lower()
    route = packet.get("route") or {}
    full = route.get("full") or {}
    reviewer_name = f"{full.get('provider', 'claude')}/{full.get('model') or ''}"
    base = {"repo": repo, "pr": pr, "head_sha": sha, "reviewer": reviewer_name}

    healthy = False

    def fail_open(
        why: str,
        *,
        retryable_no_output: bool = False,
        run: RunOutcome | None = None,
        result: str = "fail_open",
    ) -> dict[str, Any]:
        out = {
            **base,
            "result": result,
            "reason": bounded_diagnostic(why, 500),
            "retryable_no_output": retryable_no_output,
            "reviewer_healthy": healthy,
        }
        if run is not None:
            out["run"] = rt.reported_run(run, cap=int(full.get("max_turns") or 0))
            partial = rt.exhausted_partial_output(run)
            if partial:
                out["partial_review_output"] = rt.partial_output_segments(partial)
        return out

    if not repair or not repair.branch:
        return fail_open("could not resolve PR branch")
    if rd.pr_head_sha(repo, pr, env=env) != sha:
        return fail_open("the PR head changed before the pre-review started")
    results: list[tuple[str, str]] = []
    truncated = False
    oversized: tuple[str, ...] = ()
    if prepared_review is not None:
        prepared, truncated = prepared_review
        if not prepared.ok:
            detail = rd.reviewer_failure_detail(
                prepared,
                prepared.result,
                cap=int(full.get("max_turns") or 0),
                flow="pre-review",
            )
            return fail_open(
                f"reviewer failed: {detail}",
                retryable_no_output=rd.reviewer_exhausted_without_output(
                    prepared, prepared.result
                ),
                run=prepared,
            )
        healthy = True
        if not rd.has_strict_first_line_verdict(prepared.result):
            return fail_open("reviewer returned no verdict line")
        results.append(rd.parse_verdict(prepared.result, strict=True))
    else:
        context = rd.build_context(repo, pr, env=env)
        if context is None:
            return fail_open("could not fetch PR diff")
        if rd.pr_head_sha(repo, pr, env=env) != sha:
            return fail_open("the PR head changed while the diff was read")
        for anchor in packet.get("anchors") or ():
            context = rubric.with_spec_block(context, str(anchor))
        chunks, oversized, why = (
            _pre_review_chunks(
                packet, context, input_max_chars, builtin_findings=builtin_findings
            )
            if builtin_findings
            else _pre_review_chunks(packet, context, input_max_chars)
        )
        if chunks is None:
            return fail_open(why)
    for index, chunk in enumerate(chunks if prepared_review is None else (), start=1):

        def call(text: str = chunk.context) -> RunOutcome:
            value = review(text, kind="pre_review")
            return value if isinstance(value, RunOutcome) else RunOutcome(*value)

        try:
            # 3ad2da6: one delayed fresh process per chunk for a zero-turn
            # runtime startup fault (the budget reserves two calls a chunk).
            result, _retried = rt.retry_startup(
                call(),
                call,
                retry_used=False,
                description=f"pre-review chunk {index}/{len(chunks)}",
                policy=startup,
                log_line=log_line,
            )
        except gitenv.UnsafeRepositoryConfig:
            raise
        except Exception as error:  # noqa: BLE001 — report failure, keep the draft
            if cancelled():
                return {**base, "result": "cancelled"}
            return fail_open(rd.reviewer_exception_reason(error))
        if cancelled():
            return {**base, "result": "cancelled"}
        md = result.result
        if result.subtype == provider_auth.FAULT:
            # spec 029: a refused reviewer login is no reviewer verdict, and
            # no earlier chunk's success makes the reviewer healthy (FR-012).
            healthy = False
            return fail_open(
                f"reviewer login refused ({result.provider}): {result.terminal_reason}",
                run=result,
                result=provider_auth.FAULT,
            )
        if not result.ok:
            detail = rd.reviewer_failure_detail(
                result, md, cap=int(full.get("max_turns") or 0), flow="pre-review"
            )
            return fail_open(
                f"reviewer failed: {detail}",
                retryable_no_output=rd.reviewer_exhausted_without_output(result, md),
                run=result,
            )
        healthy = True
        if not rd.has_strict_first_line_verdict(md):
            return fail_open("reviewer returned no verdict line")
        results.append(rd.parse_verdict(md, strict=True))
    # A re-review reports each prior finding in finding shape with its status.
    # Normalize each result before chunk verdicts are combined: one chunk's
    # resolved recap cannot cancel another chunk's REQUEST_CHANGES. Unparsed
    # severity lines likewise keep that result's reviewer verdict fail-closed.
    prior = rubric.prior_findings(packet.get("anchors"))
    normalized = []
    for result_verdict, result_body in results:
        had_blockers = bool(rubric.blocking_only(result_body))
        marked_body = rubric.mark_resolved(result_body, prior, verdict=result_verdict)
        if (
            had_blockers
            and not rubric.blocking_only(marked_body)
            and not rubric.has_unparsed_severity(result_body)
            and not truncated
        ):
            result_verdict = "APPROVE"
        normalized.append((result_verdict, marked_body))
    results = normalized
    if len(results) == 1:
        verdict, body = results[0]
    else:
        verdict = (
            "APPROVE" if all(v == "APPROVE" for v, _b in results) else "REQUEST_CHANGES"
        )
        body = "\n\n".join(
            f"## Findings from pre-review chunk {index}\n{chunk_body}"
            for index, (_v, chunk_body) in enumerate(results, start=1)
            if chunk_body
        )
    if truncated:
        verdict = "REQUEST_CHANGES"
    blockers = rubric.blocking_only(body)
    out: dict[str, Any] = {
        **base,
        "reviewer_healthy": True,
        "result": "verdict",
        "verdict": verdict,
        "body": body,
        "blockers": bool(blockers),
    }
    if prepared_review is not None:
        out["invocations"] = 1
    if truncated:
        out["coverage"] = {
            "partial": True,
            "reason": "built-in verdict context truncated",
        }
    if oversized:
        out["unreviewed_oversized"] = list(oversized)
    if not blockers:
        out["note"] = "no blockers"
        return out
    if repair.sink is not None:
        repair.sink.update(last_action="fixing pre-review blockers")
    fix = coerce_fix_outcome(pre_review_fix(repair, blockers))
    if cancelled():
        return {**base, "result": "cancelled"}
    fix_block = {
        "ok": fix.ok,
        "declined": fix.declined,
        "pushed_sha": fix.pushed_sha,
        "public_diagnostic": fix.public_diagnostic,
        "reason": bounded_diagnostic(fix.reason, 500),
        "terminal_message": rd.bounded_tail_diagnostic(fix.terminal_message),
        "turns": fix.turns,
    }
    if fix.run is not None and not fix.ok:
        fix_block["run"] = rt.reported_run(fix.run, cap=repair.route.full.max_turns)
    if fix.run is not None and fix.run.subtype == provider_auth.FAULT:
        # spec 029 FR-012: a refused repair login ends the report as a login
        # fault, unhealthy and without the reviewer's verdict.
        return {
            **base,
            "result": provider_auth.FAULT,
            "reason": bounded_diagnostic(
                f"pre-review repair login refused ({fix.run.provider}): "
                f"{fix.run.terminal_reason}",
                500,
            ),
            "retryable_no_output": False,
            "reviewer_healthy": False,
            "run": rt.reported_run(fix.run, cap=repair.route.full.max_turns),
            "fix": fix_block,
        }
    ended = {**base, "reviewer_healthy": True, "fix": fix_block}
    if fix.run is not None and fix.run.subtype == credential_check.CREDENTIAL_INVALID:
        # 0471f06 `pre_review`: keep the draft and its findings; the plane
        # posts nothing, refunds the per-head charge, and a later pre-review
        # runs again once the credential is repaired.
        return {**ended, "result": "credential_invalid"}
    if not fix.ok and fix.retryable:
        # 23baf41 (#423): the draft stays a draft with no marker; the plane
        # keeps the charge and the next sweep spends the remaining attempt.
        return {**ended, "result": "fix_retryable"}
    if not fix.ok:
        return {**ended, "result": "fix_failed"}
    out["fix"] = fix_block
    out["note"] = (
        "fix run declined blockers; rationale recorded"
        if fix.declined
        else "fix run completed"
    )
    return out


def _pre_review_chunks(
    packet: Mapping[str, Any],
    context: str,
    max_chars: int,
    *,
    builtin_findings: str = "",
) -> tuple[list[rd.ReviewChunk] | None, tuple[str, ...], str]:
    """Core 307aa9d: pre-review used to hand the whole assembled context to
    the runtime, so a large draft could hit the runtime's hard input cap
    before the reviewer returned anything. Partition only the diff, at the
    whole-file boundaries the final review trusts, and keep the rest bounded.
    Returns (chunks, oversized, "") or (None, oversized, why). Control C12
    closes the publication gate on any shortfall; C15 keeps this gate at draft
    readiness.
    """
    files = packet.get("files")
    if not isinstance(files, list):
        # The plane sends the manifest it read; None is its failed read.
        return None, (), "could not enumerate changed files for input preflight"
    manifest = [str(path) for path in files]
    kept, skipped = rd.split_review_files(
        tuple(packet.get("skip_files") or ()), manifest
    )
    if skipped and not kept:
        return None, (), rd.ALL_FILES_EXCLUDED
    limits = packet.get("limits") or {}
    max_bytes = limits.get("max_diff_bytes")
    max_bytes = rd.PR_REVIEW_MAX_DIFF_BYTES if max_bytes is None else int(max_bytes)
    calls = limits.get("max_invocations")
    calls = rd.PR_REVIEW_MAX_INVOCATIONS if calls is None else int(calls)
    context = rd.with_excluded_files(context, skipped)
    findings_header = "\n\n=== BUILT-IN REVIEW FINDINGS ===\n"
    findings_note = "\n\n[Built-in review findings truncated to fit the input limit.]"
    reserved = findings_header + findings_note if builtin_findings else ""
    context = rcov.runtime_safe_context(
        context, input_prefix=reserved, max_chars=max_chars
    )
    limit = min(
        max_bytes,
        rcov.diff_input_limit(context, reserved, scope=False, max_chars=max_chars),
    )
    if "\ndiff --git " not in context:
        # A synthetic context has no file boundary to split: one call after
        # the same cap check (the core kept this for its test seams).
        chunks, failure = [rd.ReviewChunk(context, "", ())], ""
    else:
        chunks, failure = rd.review_chunks(
            context,
            kept,
            skipped=tuple(skipped),
            degrade_oversized=True,
            limit=limit,
        )
    if chunks is None:
        return None, (), f"could not preflight review input: {failure}"
    oversized = chunks[0].unreviewed_oversized
    if oversized:
        chunks = [chunk for chunk in chunks if chunk.paths]
        if not chunks:
            paths = ", ".join(rd.review_path_display(path) for path in oversized)
            reason = (
                f"no reviewable file: {len(oversized)} file(s) exceed the "
                f"complete-file review limit — {paths}"
            )
            return None, oversized, bounded_diagnostic(reason, 500)
        chunks = [
            dataclasses.replace(
                chunk,
                context=rd.with_unreviewed_oversized_files(
                    chunk.context, oversized, stage="pre_review"
                ),
            )
            for chunk in chunks
        ]
    if builtin_findings:
        with_findings = []
        for chunk in chunks:
            available = max(
                0,
                max_chars
                - rcov.input_units(chunk.context)
                - rcov.input_units(findings_header),
            )
            clipped = rcov.clip_input_units(builtin_findings, available)
            if clipped != builtin_findings:
                clipped = (
                    rcov.clip_input_units(
                        builtin_findings,
                        max(0, available - rcov.input_units(findings_note)),
                    )
                    + findings_note
                )
            with_findings.append(
                dataclasses.replace(
                    chunk, context=chunk.context + findings_header + clipped
                )
            )
        chunks = with_findings
    if any(rcov.input_units(c.context) > max_chars for c in chunks):
        return None, oversized, "pre-review input exceeds the runtime-safe limit"
    # Two calls per chunk (the call and its one runtime-startup retry, core
    # 3ad2da6), under the same worker-monopolisation ceiling as the final
    # review: refuse over-budget input instead of unbounded paid calls.
    required = len(chunks) * 2
    if required > calls:
        reason = (
            f"pre-review requires {required} provider invocations but the "
            f"configured limit is {calls}"
        )
        return None, oversized, reason
    return chunks, oversized, ""


def make_pre_review_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        solo = settings.profile == "solo"
        job, packet = session.job, session.packet
        # Runner-first rollout still receives pre-37 packets with a cheap tier.
        # Pre-review uses the full tier and its fallbacks (spec 101 FR-005).
        route = dataclasses.replace(FlowRoute.from_wire(packet["route"]), cheap=None)

        def without_review(outcome: Outcome) -> Outcome:
            # Refused jobs carry the configured engine without starting a CLI.
            return dataclasses.replace(
                outcome,
                detail={
                    **outcome.detail,
                    "pre_review": {"engine": _custom_engine_record(route, settings)},
                },
            )

        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return without_review(refused)
        sink = session.sink()
        engine_run = {"provider": route.full.provider}
        reviewer_sink = _EngineSink(sink, engine_run)
        pr = int(packet["pr"]["number"])
        branch = str(packet["pr"].get("branch") or "")
        sink.update(sha=str(packet["pr"]["head_sha"]), last_action="pre-reviewing")
        with read_repos.job_context(
            config,
            session,
            packet,
            base_env,
            push_refs=f"refs/heads/{branch}" if branch else "",
        ) as prepared:
            genv, reads, refused = prepared
            if refused is not None:
                return without_review(refused)
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return without_review(blocked)
            reviewer = make_reviewer(
                route,
                settings,
                env=genv,
                sink=reviewer_sink,
                evidence_key=job["job_id"],
                cancel=session.abort,
                append=(packet.get("prompt_append") or "") + read_repos_section(reads),
            )
            repair = RepairContext(
                repo=repo,
                pr=pr,
                branch=branch,
                repo_dir=repo_dir,
                env=genv,
                settings=settings,
                route=FlowRoute.from_wire(packet["fix_route"]),
                conventions=Conventions.from_wire(packet.get("conventions")),
                coder_bot=str((packet.get("bots") or {}).get("coder") or rw.CODER_BOT),
                append=(packet.get("fix_prompt_append") or "")
                + read_repos_section(reads),
                sink=sink,
                cancel=session.abort,
                job_key=job["job_id"],
                spec=packet.get("spec")
                if isinstance(packet.get("spec"), Mapping)
                else None,
            )
            try:
                prepared_review = None
                builtin_findings = ""
                engine_reason = None
                engine_path = "custom"
                engine_route = route
                if settings.pre_review_builtin:
                    with tempfile.TemporaryDirectory(
                        prefix="autop-pre-review-spec-"
                    ) as spec_root:
                        spec_dir = stage_review_spec(
                            pathlib.Path(spec_root), packet, sink
                        )
                        if spec_dir is not None:
                            pre_review_builtin.share_spec(
                                pathlib.Path(spec_root), settings
                            )
                        review_env = {
                            **genv,
                            review_bash_guard.REPO_ENV: repo,
                            **(
                                {review_bash_guard.SPEC_DIR_ENV: str(spec_dir)}
                                if spec_dir is not None
                                else {}
                            ),
                        }
                        try:
                            with head_checkout(
                                config,
                                session,
                                repo,
                                pr,
                                str(packet["pr"]["head_sha"]).lower(),
                                review_env,
                                str(packet["pr"].get("base") or ""),
                            ) as checkout:
                                if checkout is None:
                                    engine_reason = "no local clone for built-in review"
                                else:
                                    review_context = rd.build_context(
                                        repo, pr, env=genv
                                    )
                                    if review_context is None:
                                        engine_reason = (
                                            "could not fetch PR context for built-in "
                                            "review"
                                        )
                                    else:
                                        selected: dict[str, Any] = {}

                                        def run_one(cfg: AgentConfig) -> RunOutcome:
                                            selected["cfg"] = cfg
                                            tier_route = dataclasses.replace(
                                                route,
                                                full=cfg,
                                                cheap=None,
                                                fallbacks=(),
                                            )
                                            if cfg.provider == "claude":
                                                selected["path"] = "session"
                                                result = pre_review_builtin.run_builtin(
                                                    tier_route,
                                                    settings,
                                                    checkout.path,
                                                    packet,
                                                    env=review_env,
                                                    sink=reviewer_sink,
                                                    evidence_key=job["job_id"],
                                                    cancel=session.abort,
                                                    environment=environment_paragraph(
                                                        checkout.sha,
                                                        checkout.path,
                                                        spec_dir,
                                                        solo=solo,
                                                    ),
                                                    append=(
                                                        packet.get("prompt_append")
                                                        or ""
                                                    )
                                                    + read_repos_section(reads),
                                                    review_context=review_context,
                                                )
                                            elif cfg.provider == "codex":
                                                selected["path"] = "two_run"
                                                result = pre_review_builtin.run_codex_builtin(
                                                    tier_route,
                                                    settings,
                                                    checkout.path,
                                                    packet,
                                                    env=review_env,
                                                    sink=reviewer_sink,
                                                    evidence_key=job["job_id"],
                                                    cancel=session.abort,
                                                )
                                            else:
                                                selected.update(
                                                    path="custom",
                                                    reason=(
                                                        "built-in review unsupported by "
                                                        f"{cfg.provider}"
                                                    ),
                                                )
                                                return RunOutcome(True, "")
                                            selected["truncated"] = result.truncated
                                            if result.run is not None:
                                                return result.run
                                            if result.findings:
                                                selected.update(
                                                    path="two_run",
                                                    findings=result.findings,
                                                    reason=result.reason,
                                                )
                                            else:
                                                selected.update(
                                                    path="custom", reason=result.reason
                                                )
                                            return RunOutcome(True, result.findings)

                                        selected_run = run_flow_agent(
                                            route,
                                            checkout.path,
                                            "",
                                            settings=settings,
                                            env=review_env,
                                            sink=reviewer_sink,
                                            evidence_key=job["job_id"],
                                            cancel=session.abort,
                                            run_one=run_one,
                                        )
                                        selected_cfg = selected.get("cfg")
                                        if isinstance(selected_cfg, AgentConfig):
                                            chain = (route.full, *route.fallbacks)
                                            remaining = chain[
                                                chain.index(selected_cfg) + 1 :
                                            ]
                                            engine_route = dataclasses.replace(
                                                route,
                                                full=selected_cfg,
                                                cheap=None,
                                                fallbacks=remaining,
                                            )
                                        engine_path = str(
                                            selected.get("path") or "custom"
                                        )
                                        engine_reason = (
                                            str(selected.get("reason") or "") or None
                                        )
                                        if (
                                            not selected_run.ok
                                            or engine_path == "session"
                                        ):
                                            prepared_review = (
                                                selected_run,
                                                bool(selected.get("truncated")),
                                            )
                                        elif engine_path == "two_run":
                                            builtin_findings = str(
                                                selected.get("findings") or ""
                                            )
                        except CheckoutAbandoned as exc:
                            return without_review(exc.outcome)
                        except HeadMoved:
                            engine_reason = "PR head moved during built-in checkout"
                        except CheckoutFailed as exc:
                            engine_reason = (
                                f"review checkout failed: {exc.step}: {exc.reason}"
                            )
                if engine_route is not route:
                    reviewer = make_reviewer(
                        engine_route,
                        settings,
                        env=genv,
                        sink=reviewer_sink,
                        evidence_key=job["job_id"],
                        cancel=session.abort,
                        append=(packet.get("prompt_append") or "")
                        + read_repos_section(reads),
                    )
                block = compute_pre_review(
                    packet,
                    repo,
                    review=reviewer,
                    repair=repair,
                    env=genv,
                    cancelled=session.abort.is_set,
                    input_max_chars=settings.review_input_max_chars,
                    startup=settings.review_startup,
                    log_line=sink.activity,
                    prepared_review=prepared_review,
                    builtin_findings=builtin_findings,
                )
                engine = _custom_engine_record(
                    engine_route,
                    settings,
                    provider=engine_run["provider"],
                    cli_version=_provider_cli_version(
                        engine_run["provider"], settings, genv, repo_dir
                    ),
                )
                if engine_reason is not None:
                    engine["reason"] = bounded_diagnostic(engine_reason, 500)
                engine["path"] = engine_path
                block["engine"] = engine
            except gitops.WorktreeBusyError as exc:
                # Local contention: hand the job back rather than publish a
                # draft without its promised pre-review (the core re-queued).
                return without_review(
                    Outcome("abandoned", {"reason": str(exc)}, effect_free=True)
                )
        if block["result"] == "cancelled":
            return Outcome("failed", {"pre_review": block, "note": "cancelled"})
        if block["result"] == credential_check.CREDENTIAL_INVALID:
            reason = str((block.get("fix") or {}).get("reason") or "")
            return Outcome(
                "failed",
                {
                    "pre_review": block,
                    "note": f"{credential_check.CREDENTIAL_INVALID}: {reason}"[:300],
                    **credential_check.facts(
                        credential_check.CREDENTIAL_INVALID, reason
                    ),
                },
            )
        state = "succeeded" if block["result"] == "verdict" else "failed"
        return Outcome(state, {"pre_review": block})

    return execute
