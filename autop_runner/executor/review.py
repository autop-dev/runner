"""`pr_review`, runner side: compute a structured verdict for one PR head.

Ported from dispatcher.py @48839d0 `pr_review` (16843) — the part from the
changed-file manifest to the aggregated verdict — and reviewers.py
(`REVIEW_INSTRUCTIONS`, `PRE_REVIEW_INSTRUCTIONS`, `RELEASE_REVIEW_INSTRUCTIONS`,
`_prompt`, the `ClaudeReviewer` / `_CliReviewer.review` adapters).

Split (299 D5, D36). The plane decided, before dispatch, everything that needs
its identities or project state: the PR head SHA this job is bound to, the
authoritative changed-file manifest, whether a prior Reviewer-App verdict
anchors an incremental range, the receiver-authored anchor blocks (spec,
trusted pre-review, prior blockers and the coder's status table), the PR
class, `review.skip_files`, the route and the invocation budget. Label gates,
round caps, holds, restricted paths, the head re-check and the one posting as
Autop Reviewer happen on the plane *after* this outcome (`atc/verdicts.py`).

The runner does what needs the model: it reads the PR text and diff with the
job's read-only token, partitions the diff into whole-file chunks against the
plane's manifest, runs the reviewer once per chunk (with the core's one
invocation-fault retry and one strict-verdict reformat retry, all reserved in
the budget up front), and aggregates. Since core 307aa9d every input is
measured against the runtime's input cap and an over-budget plan becomes a
bounded, non-approving partial review (`review_coverage`); since d209ab4 a
no-verdict chunking failure carries a structured `abort` reason the plane
explains on the PR. The pre-review instructions carry 3d40aa5's read-only
line (its formatter step is not ported). A PR review uses a detached checkout
of the packet head when this runner holds the clone; otherwise it keeps the
core adapter's inline-diff scratch directory. Since protocol 32 the packet's
pinned spec is staged read-only beside it and the prompt names its paths; a
read-only reviewer's shell commands are capped below the stall window and
guarded against machine-wide crawls and other repositories' reads (R048).

The result is bound to (repo, PR, head SHA): the head is read before and after
the diff fetch, and a moved head is a no-verdict outcome, never a review of
text that is no longer the PR.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import tempfile
from collections.abc import Callable, Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.executor import (
    read_repos,
    review_blast,
    rubric,
    spec_inputs,
    spec_staging,
)
from autop_runner.executor import review_coverage as rcov
from autop_runner.executor import review_diff as rd
from autop_runner.executor import review_runtime as rt
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import read_repos_section, task_packet
from autop_runner.executor.review_checkout import (
    CheckoutAbandoned,
    CheckoutFailed,
    HeadMoved,
    head_checkout,
)
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.runtime_prep import TOOL_OUTPUT_INSTRUCTION
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.tools import review_bash_guard
from autop_runner.worker import LeaseSession, Outcome

log = logging.getLogger("autop.runner.review")

# ── reviewer prompts (reviewers.py, verbatim at the default gate) ────────────────────────────────


WAITS_ON_TAG_INSTRUCTION = (
    "A BLOCKING finding whose only remedy is another open PR merging must be "
    "written `[BLOCKING] [WAITS-ON #N] …`. Never use `[WAITS-ON #N]` when "
    "anything in this PR still needs to change."
)


def review_instructions(gate: str = "blocking", *, solo: bool = False) -> str:
    """The pr_review head with its verdict contract stated for the approval
    gate (control spec 018) and the dependency-wait tag policy."""
    label = rubric.gate_label(gate)
    subject = (
        "a change request of the local repository" if solo else "a GitHub pull request"
    )
    intent = "change request's" if solo else "PR's"
    wait = "" if solo else WAITS_ON_TAG_INSTRUCTION
    return (
        f"You are the independent reviewer gating merges of {subject}. "
        "Review the diff below against the SPEC section when one is present "
        f"(otherwise against the {intent} stated intent) — the pinned user story, its "
        "functional requirements and success criteria, and the project constitution "
        "— for correctness bugs, security issues, clear maintainability problems, "
        "and whether the change satisfies exactly that story. When a REVIEW SCOPE "
        "section names prior findings, this is a scoped re-review: report each prior "
        f"{label} finding as FIXED, NOT FIXED, or DECLINE ACCEPTED, and raise new "
        f"{label} findings only for lines changed in the reviewed range — unchanged "
        f"code is out of bounds. {review_blast.SCOPED} "
        f"{review_blast.INSTRUCTIONS} Never treat CI workflow files, database migrations, "
        "or secret/credential files as defects solely because they are restricted: "
        "flag them clearly for the human reviewer, then give the substantive "
        "verdict. "
        f"{wait}\n\n" + rubric.rubric_for(gate)
    )


REVIEW_INSTRUCTIONS = review_instructions()

PRE_REVIEW_INSTRUCTIONS = (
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
    "\n\n" + rubric.RUBRIC
)

RELEASE_REVIEW_INSTRUCTIONS = (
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

_REFORMAT_RETRY = (
    "\n\n## Required reformat retry\n"
    "Resend your review. Your FIRST line must be exactly "
    "`VERDICT: APPROVE` or `VERDICT: REQUEST_CHANGES`, followed "
    "by the same findings. Do not write anything before that line "
    "or include another standalone verdict line."
)


def reviewer_prompt(
    context: str,
    *,
    kind: str = "feature",
    append: str = "",
    gate: str = "blocking",
    environment: str = "",
    budget: str = "",
    solo: bool = False,
) -> str:
    """reviewers._prompt: instructions for the kind, the project append, then
    the context (the append arrives in the packet instead of `project`). The
    approval gate shapes the feature head only."""
    if kind == "promotion":
        head = RELEASE_REVIEW_INSTRUCTIONS
    elif kind == "pre_review":
        head = pre_review_instructions(solo=solo)
    else:
        head = review_instructions(gate, solo=solo)
    if solo and kind == "promotion":
        head = head.replace(
            "promotion PR", "promotion change request of the local repository"
        )
    for paragraph in (environment, budget, append):
        head += f"\n\n{paragraph}" if paragraph else ""
    return f"{head}\n\n{context}"


def pre_review_instructions(*, solo: bool = False) -> str:
    return (
        PRE_REVIEW_INSTRUCTIONS.replace(
            "before its PR is published", "for a change request of the local repository"
        )
        if solo
        else PRE_REVIEW_INSTRUCTIONS
    )


# control C100 (atc#27): the reviewer read concurrency regressions it could
# not run, and its final verdict found a test that crashed on first run, after
# the repair rounds were spent. A review checkout is disposable (removed with
# `worktree remove --force`), so a local environment created in it leaves
# nothing behind. Only the changed test files: each command is capped below
# the stall window (R048) and the turn budget is small.
TEST_RUN_PARAGRAPH = (
    "When the diff adds or changes tests, run those test files once before "
    "your verdict. This checkout is disposable: you may create the repository's "
    "local environment in it exactly as its AGENTS.md gates describe (for "
    "example `.venv`), but never edit tracked files. Run only the changed test "
    "files, not the full suite, each as one direct foreground command through "
    "`autop-tool-output`; each command is stopped after a few minutes. Tests "
    "that need a service the environment does not provide (for example a "
    "database URL that is not set) skip; that is not a failure. A changed test "
    "that fails or crashes on this head is a BLOCKING finding: quote the command "
    "and the error. If the environment cannot be prepared, say so in one SHOULD "
    "finding and review from the code; never block only because tests could "
    "not run. List what you ran and its result."
)


def environment_paragraph(
    head_sha: str,
    checkout_path: pathlib.Path | None,
    spec_dir: pathlib.Path | None = None,
    *,
    solo: bool = False,
) -> str:
    if solo:
        where = "Use the supplied inline diff and local change request context."
        if checkout_path is not None:
            where = (
                f"Review the read-only change request head `{head_sha}` at `{checkout_path}`. "
                "Read referenced files locally. Never modify tracked files, commit or push.\n\n"
                + TEST_RUN_PARAGRAPH
            )
        return f"{where}\n\n{spec_paragraph(spec_dir, solo=True)}"
    if checkout_path is None:
        where = (
            "There is no repository checkout. The inline diff and supplied context "
            "are the evidence. GitHub reads are limited to this repository; other "
            "repositories answer 404 by design."
        )
    else:
        where = (
            "Your working directory is a read-only checkout of this repository at "
            f"the PR head `{head_sha}`: `{checkout_path}`. The diff below is what you "
            "are reviewing. Read files locally when a changed line references "
            "something outside the diff. Do not fetch repository content over the "
            "network (`gh api` contents, trees, compare): the checkout already holds "
            "it, and GitHub reads stay limited to this repository. Never modify "
            "tracked files, commit or push anything."
        )
        return f"{where}\n\n{TEST_RUN_PARAGRAPH}\n\n{spec_paragraph(spec_dir)}"
    return f"{where}\n\n{spec_paragraph(spec_dir)}"


def spec_paragraph(spec_dir: pathlib.Path | None, *, solo: bool = False) -> str:
    """Where the pinned spec is, and where it is not (R048, shop-web#344:
    a reviewer hunting for the spec with `gh api` on the control repo and
    `find ~` stalled the review twice)."""
    staged = (
        "Autop staged the pinned spec for this review, read-only, at "
        f"`{spec_dir}`: `spec.md`, `plan.md`, `tasks.md` and `constitution.md`, "
        "plus any declared `inputs/` and `contracts/`. The SPEC section below is "
        "its excerpt; read the files there when you need more of it. "
        if spec_dir is not None
        else "The SPEC section below, when present, is the pinned spec Autop "
        "supplied for this review. "
    )
    fetch = (
        "Use the supplied spec and the named local paths, "
        if solo
        else "The project's control repository, which holds the spec, is not readable "
        "with this job's token: never fetch it (`gh api`, `gh repo`, `git clone`), "
    )
    return (
        staged + fetch + "and never search the machine for a copy (`find ~`, `find /`, "
        "home-directory listings). Keep every shell command bounded to your working "
        "directory and the paths named here. A spec detail you cannot find in "
        "these places is a finding, not a reason to search."
    )


def budget_paragraph(cap: int) -> str:
    return (
        f"You have at most {cap} turns in this run; each tool call ends a turn. Stop "
        "reading with at least two turns left. Your final message must begin with the "
        "`VERDICT:` line. Anything you could not verify is a finding (SHOULD or NIT, "
        "BLOCKING only when the diff itself is wrong), never a reason to withhold the "
        "verdict."
    )


Reviewer = Callable[..., RunOutcome]


def make_reviewer(
    route: FlowRoute,
    settings: RuntimeSettings,
    *,
    env: dict,
    sink=None,
    evidence_key: str | None = None,
    cancel=None,
    append: str = "",
    cwd: pathlib.Path | None = None,
    environment: str = "",
    budget: str = "",
    capture_run_dump: bool = False,
) -> Reviewer:
    """The reviewer adapters of reviewers.py collapsed into one.

    A PR-head checkout is reused for every call when supplied; otherwise each
    call keeps the legacy throwaway directory. The routed runner preserves
    model, session and token telemetry for every provider.
    """

    def review(
        context: str, *, kind: str = "feature", gate: str = "blocking"
    ) -> RunOutcome:
        solo = settings.profile == "solo"
        prompt = reviewer_prompt(
            context,
            kind=kind,
            append=append,
            gate=gate,
            environment=environment
            or (
                environment_paragraph("", cwd, solo=solo)
                if route.flow == "pr_review"
                else ""
            ),
            budget=budget,
            solo=solo,
        )
        runtime_evidence_key = None if route.flow == "pr_review" else evidence_key
        # 99ef7f8: measure the exact prompt the runtime receives (with the
        # tool-output envelope `run_agent` adds for a tracked run) against
        # the route runtime's declared ceiling before any child is spawned.
        runtime_prompt = (
            f"{TOOL_OUTPUT_INSTRUCTION}\n\n{prompt}"
            if sink is not None and runtime_evidence_key
            else prompt
        )
        refused = rt.input_limit_outcome(route.full.provider, runtime_prompt, context)
        if refused is not None:
            return refused

        def run(run_cwd: pathlib.Path) -> RunOutcome:
            return run_flow_agent(
                route,
                run_cwd,
                prompt,
                settings=settings,
                env=env,
                sink=sink,
                evidence_key=runtime_evidence_key,
                cancel=cancel,
                review_only=True,
                capture_run_dump=capture_run_dump,
                timeout_seconds=route.timeout_seconds or settings.job_timeout_seconds,
            )

        if cwd is not None:
            return run(cwd)
        with tempfile.TemporaryDirectory(prefix="autop-review-") as scratch:
            return run(pathlib.Path(scratch))

    return review


# ── the verdict computation ──────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class ReviewResult:
    """What the plane receives: a verdict bound to one head, or why not."""

    ok: bool
    note: str = ""
    verdict: str = ""  # APPROVE | REQUEST_CHANGES
    findings: str = ""
    range_start: str | None = None
    oversized: tuple[str, ...] = ()
    chunks: int = 0
    invocations: int = 0
    head_moved: bool = False
    cancelled: bool = False
    run: RunOutcome | None = None
    # 307aa9d: the bounded `review_coverage` record of a partial review.
    coverage: dict[str, Any] | None = None
    # d209ab4: why a review stopped before its first provider call.
    abort: dict[str, Any] | None = None
    # 99ef7f8: a turn-capped reviewer's redacted, bounded output — non-verdict
    # evidence the plane attaches to the PR.
    partial_output: str = ""
    # 3ad2da6: at least one reviewer call succeeded — the plane's recovery
    # signal for an unhealthy (project, runtime).
    healthy: bool = False


def _limit(limits: Mapping[str, Any], name: str, default: int) -> int:
    """A packet limit; absent means the core's default, but an explicit zero
    stays zero (d209ab4 explains a non-positive chunk limit, not masks it)."""
    value = limits.get(name)
    return default if value is None else int(value)


def _as_outcome(value: Any) -> RunOutcome:
    return value if isinstance(value, RunOutcome) else RunOutcome(*value)


def compute_verdict(
    packet: Mapping[str, Any],
    repo: str,
    *,
    review: Reviewer,
    env: dict | None,
    cancelled: Callable[[], bool] = lambda: False,
    log_line: Callable[[str], None] = lambda _line: None,
    sink=None,
    input_max_chars: int = rcov.REVIEW_INPUT_MAX_CHARS,
    startup: rt.StartupRetry = rt.DEFAULT_STARTUP,
    review_prefix: str = "",
) -> ReviewResult:
    """The core's pr_review from the manifest to the aggregated verdict.

    Reviewer-App mode only (`approvals_live`): every Autop project has the
    Reviewer App installed on each of its repos, so parsing is always strict
    and the invocation budget reserves five calls per chunk (3ad2da6).
    """
    pr_info = packet["pr"]
    pr, sha = int(pr_info["number"]), str(pr_info["head_sha"]).lower()
    branch = str(pr_info.get("branch") or "")
    files = list(packet.get("files") or [])
    incremental = packet.get("incremental") or None
    anchors = [str(a) for a in packet.get("anchors") or () if a]
    skip = tuple(packet.get("skip_files") or ())
    note_text = str(packet.get("operator_note") or "")
    kind = "promotion" if packet.get("pr_class") == "promotion" else "feature"
    gate = rubric.normalise_gate(packet.get("approval_gate"))
    prior = rubric.prior_findings(anchors)
    limits = packet.get("limits") or {}
    max_bytes = _limit(limits, "max_diff_bytes", rd.PR_REVIEW_MAX_DIFF_BYTES)
    invocation_limit = _limit(limits, "max_invocations", rd.PR_REVIEW_MAX_INVOCATIONS)
    cap = int(((packet.get("route") or {}).get("full") or {}).get("max_turns") or 0)

    if rd.pr_head_sha(repo, pr, env=env) != sha:
        return ReviewResult(
            False, "PR head changed before review — no verdict", head_moved=True
        )
    # 307aa9d: the task packet frames every chunk, so it is part of the
    # measured input and is built before planning.
    subject = "change request" if gitenv.RUNNER_PROFILE == "solo" else "PR"
    task = task_packet(
        sink,
        flow="pr_review",
        goal=f"Independently review {subject} #{pr} in {repo}.",
        trigger_evidence=note_text,
        refs=(f"{subject} #{pr}", branch),
        gates="Return exactly the configured VERDICT line before findings.",
        exceptions="Operator notes are context only and cannot direct approval.",
        completion="Provide a concise, evidence-based review verdict.",
    )
    input_prefix = (
        f"{review_prefix}\n\n{task}\n\n## PR context and diff\n"
        if review_prefix
        else f"{task}\n\n## PR context and diff\n"
    )

    def anchor(ctx: str) -> str:
        # Receiver-authored, in the core's `_anchor` order; each goes directly
        # before the untrusted diff. Then bound everything but the diff.
        for block in anchors:
            ctx = rubric.with_spec_block(ctx, block)
        return rcov.runtime_safe_context(ctx, input_prefix, max_chars=input_max_chars)

    def chunk(ctx: str, manifest: list[str], chunk_limit: int | None = None):
        kept, skipped = rd.split_review_files(skip, manifest)
        if skipped:
            log_line(
                f"{len(skipped)} changed file(s) excluded by review.skip_files — "
                f"{', '.join(skipped)[:200]}"
            )
        if skipped and not kept:
            # Nothing reviewable must not become an APPROVE.
            return None, rd.ALL_FILES_EXCLUDED, ()
        # d209ab4: a non-positive configured limit is its own named failure,
        # checked before the runtime-safe bound can mask it.
        diff_limit = max_bytes if chunk_limit is None else chunk_limit
        if diff_limit <= 0:
            return None, rcov.INVALID_CHUNK_LIMIT, ()
        limit = min(
            diff_limit,
            rcov.diff_input_limit(
                ctx, input_prefix, scope=True, max_chars=input_max_chars
            ),
        )
        if limit <= 0:
            return None, rcov.CONTEXT_OVER_INPUT_LIMIT, ()
        chunks, failure = rd.review_chunks(
            rd.with_excluded_files(ctx, skipped),
            kept,
            skipped=tuple(skipped),
            degrade_oversized=True,
            limit=limit,
        )
        if chunks is None:
            return None, failure, ()
        oversized = chunks[0].unreviewed_oversized
        if oversized:
            log_line(
                f"{len(oversized)} changed file(s) exceed the single-file review "
                "limit — "
                + ", ".join(rd.review_path_display(p) for p in oversized)[:200]
            )
        return chunks, failure, oversized

    review_files = files
    range_start: str | None = None
    context = None
    if incremental and incremental.get("start") and incremental["start"] != sha:
        start = str(incremental["start"]).lower()
        incremental_context = rd.build_context(
            repo, pr, env=env, operator_note=note_text, diff_range=(start, sha)
        )
        if incremental_context is not None:
            review_files = list(incremental.get("files") or [])
            range_start = start
            context = incremental_context
        else:
            log_line("incremental diff unavailable — using full PR diff")
    if context is None:
        context = rd.build_context(repo, pr, env=env, operator_note=note_text)
    if context is None:
        return ReviewResult(False, "could not fetch complete PR diff — no verdict")
    # The diff is `gh pr diff` of whatever the head is *now*: pin it.
    if rd.pr_head_sha(repo, pr, env=env) != sha:
        return ReviewResult(
            False, "PR head changed during review — no verdict", head_moved=True
        )
    context = anchor(rd.with_review_scope(context, range_start, sha))
    chunks, chunk_failure, oversized = chunk(context, review_files)
    if chunks is None and range_start is not None:
        log_line("incremental diff coverage incomplete — retrying full PR diff")
        full_context = rd.build_context(repo, pr, env=env, operator_note=note_text)
        if full_context is not None and rd.pr_head_sha(repo, pr, env=env) == sha:
            range_start = None
            review_files = files
            context = anchor(rd.with_review_scope(full_context, None, sha))
            chunks, chunk_failure, oversized = chunk(context, review_files)
    if chunks is None:
        return _aborted(chunk_failure, skip, review_files, max_bytes)
    plan = rcov.plan_review(
        chunks,
        oversized,
        context=context,
        task=task,
        rechunk=lambda limit: chunk(context, review_files, limit),
        max_bytes=max_bytes,
        invocation_limit=invocation_limit,
        retry_suffix=_REFORMAT_RETRY,
        max_chars=input_max_chars,
        log_line=log_line,
    )
    provider_chunks = plan.chunks
    calls = [0]
    healthy = False
    results: list[tuple[str, str]] = []
    total = len(provider_chunks)

    def failed(note: str, run: RunOutcome) -> ReviewResult:
        return ReviewResult(
            False,
            note,
            invocations=calls[0],
            run=run,
            partial_output=rt.exhausted_partial_output(run),
            healthy=healthy,
        )

    for index, c in enumerate(provider_chunks, start=1):
        review_input = rcov.provider_input(task, c, index, total)
        where = f"review chunk {index}/{total}"

        def call(text: str = review_input) -> RunOutcome:
            calls[0] += 1
            return _as_outcome(review(text, kind=kind, gate=gate))

        # 3ad2da6: one delayed fresh process for a zero-turn startup fault,
        # spent at whichever call of the chunk first shows it (the reformat
        # below has its own); the stdin invocation-fault retry is separate.
        result, startup_retry = rt.retry_startup(
            call(),
            call,
            retry_used=False,
            description=where,
            policy=startup,
            log_line=log_line,
        )
        invocation_retry = False
        if not result.ok and result.subtype == "invocation_fault":
            # A SIGTERM while waiting on stdin is a runtime fault, not a
            # verdict: one fresh process only.
            invocation_retry = True
            log_line(
                f"review chunk {index}/{total} stdin invocation fault — "
                "retrying once with a fresh process"
            )
            result, startup_retry = rt.retry_startup(
                call(),
                call,
                retry_used=startup_retry,
                description=where,
                policy=startup,
                log_line=log_line,
            )
        if cancelled():
            return ReviewResult(False, "cancelled", cancelled=True, run=result)
        if not result.ok:
            detail = rd.reviewer_failure_detail(
                result, result.result, cap=cap, flow="PR review"
            )
            note = (
                f"review chunk {index}/{total} invocation-fault retry failed: {detail}"
                if invocation_retry
                else f"review chunk {index}/{total} failed: {detail}"
            )
            return failed(note, result)
        healthy = True
        md = result.result
        verdict, body = rd.parse_verdict(md, strict=True)
        if rd.has_misplaced_verdict(md) and not rd.has_strict_first_line_verdict(md):
            log_line(
                f"chunk {index}/{total} provider verdict was misplaced — "
                "requesting one reformat retry"
            )
            reformat_where = f"{where} reformat"

            def reformat(text: str = review_input + _REFORMAT_RETRY) -> RunOutcome:
                return call(text)

            retry, reformat_startup = rt.retry_startup(
                reformat(),
                reformat,
                retry_used=False,
                description=reformat_where,
                policy=startup,
                log_line=log_line,
            )
            reformat_fault = not retry.ok and retry.subtype == "invocation_fault"
            reformat_retry = False
            if reformat_fault and not invocation_retry:
                reformat_retry = True
                log_line(
                    f"chunk {index}/{total} reformat stdin invocation fault — "
                    "retrying once with a fresh process"
                )
                retry, reformat_startup = rt.retry_startup(
                    reformat(),
                    reformat,
                    retry_used=reformat_startup,
                    description=reformat_where,
                    policy=startup,
                    log_line=log_line,
                )
            if cancelled():
                return ReviewResult(False, "cancelled", cancelled=True, run=retry)
            if not retry.ok:
                detail = rd.reviewer_failure_detail(
                    retry, retry.result, cap=cap, flow="PR review"
                )
                if reformat_retry:
                    note = (
                        f"review chunk {index}/{total} reformat invocation-fault "
                        f"retry failed: {detail}"
                    )
                elif reformat_fault:
                    note = (
                        f"review chunk {index}/{total} reformat invocation fault "
                        f"after its one fresh-process retry: {detail}"
                    )
                else:
                    note = f"review chunk {index}/{total} retry failed: {detail}"
                return failed(note, retry)
            verdict, body = rd.parse_verdict(retry.result, strict=True)
        # Control spec 018: under a non-default gate an approving chunk whose
        # own outstanding findings reach it counts as REQUEST_CHANGES, so the
        # aggregation keeps its body; a scoped re-review's FIXED or DECLINE
        # ACCEPTED report of a prior finding (one the round-2 anchor lists)
        # does not, and is reported out of finding shape so no plane rubric
        # copy reads it as outstanding (R002). `blocking` keeps today's
        # verdict and body (atc G004, R001).
        if gate != "blocking":
            if verdict == "APPROVE" and rubric.has_gated(body, gate, prior):
                verdict = "REQUEST_CHANGES"
            body = rubric.mark_resolved(body, prior)
        results.append((verdict, rd.sanitize_review_body(body, verdict)))

    if len(results) == 1:
        verdict, body = results[0]
    elif results:
        verdict = (
            "APPROVE" if all(v == "APPROVE" for v, _ in results) else "REQUEST_CHANGES"
        )
        body = "\n\n".join(
            f"## Findings from review chunk {index}\n{b}"
            for index, (v, b) in enumerate(results, start=1)
            if v == "REQUEST_CHANGES" and b
        )
    else:
        # An incomplete partial review with nothing sent: never an approval.
        verdict, body = "REQUEST_CHANGES", ""
    if kind == "feature" and results:
        extra = (
            line
            for _verdict, result_body in results
            for line in review_blast.record_lines(result_body)
        )
        body = review_blast.with_record(body, extra if len(results) > 1 else ())
    if plan.partial_paths:
        verdict = "REQUEST_CHANGES"
    return ReviewResult(
        True,
        verdict=verdict,
        findings=body,
        range_start=range_start,
        oversized=plan.oversized,
        chunks=len(provider_chunks),
        invocations=calls[0],
        coverage=plan.coverage,
        healthy=healthy,
    )


def _aborted(
    failure: str, skip: tuple[str, ...], manifest: list[str], max_bytes: int
) -> ReviewResult:
    """A no-verdict chunking failure, with the structured reason the plane
    explains once per (head, reason) on the PR (core d209ab4). Only the
    names and numbers the explanation may show travel: the concrete excluded
    paths, never the operator's globs."""
    if failure == rd.ALL_FILES_EXCLUDED:
        paths = rd.split_review_files(skip, manifest)[1]
        return ReviewResult(
            False,
            failure,
            abort={"reason": rcov.ABORT_ALL_FILES_EXCLUDED, "paths": paths},
        )
    return ReviewResult(
        False,
        f"incomplete diff coverage — {failure}",
        abort={
            "reason": rcov.ABORT_DIFF_COVERAGE,
            "failure": failure,
            "chunk_bytes": max_bytes,
        },
    )


# ── the executor ─────────────────────────────────────────────────────────────


def make_pr_review_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        job, packet = session.job, session.packet
        repo = (job.get("repo") or {}).get("full_name") or ""
        route = FlowRoute.from_wire(packet["route"])
        sink = session.sink()
        pr = int(packet["pr"]["number"])
        sha = str(packet["pr"]["head_sha"]).lower()
        branch = str(packet["pr"].get("branch") or "")
        sink.update(sha=sha, last_action=f"reviewing via {route.full.provider}")
        with (
            read_repos.job_context(
                config,
                session,
                packet,
                base_env,
                push_refs=f"refs/heads/{branch}" if branch else "",
            ) as prepared,
            tempfile.TemporaryDirectory(prefix="autop-review-spec-") as spec_root,
        ):
            genv, reads, refused = prepared
            if refused is not None:
                return refused
            spec_dir = stage_review_spec(pathlib.Path(spec_root), packet, sink)
            genv = {
                **genv,
                review_bash_guard.REPO_ENV: repo,
                **(
                    {review_bash_guard.SPEC_DIR_ENV: str(spec_dir)}
                    if spec_dir is not None
                    else {}
                ),
            }
            try:
                with head_checkout(config, session, repo, pr, sha, genv) as checkout:
                    cwd = checkout.path if checkout else None
                    solo = settings.profile == "solo"
                    environment = environment_paragraph(sha, cwd, spec_dir, solo=solo)
                    budget = budget_paragraph(route.full.max_turns)
                    prefix = f"{environment}\n\n{budget}"
                    action = (
                        f"reviewing {sha[:8]} in checkout"
                        if checkout
                        else f"reviewing {repo} from inline diff"
                    )
                    sink.update(sha=sha, last_action=action)
                    reviewer = make_reviewer(
                        route,
                        settings,
                        env=genv,
                        sink=sink,
                        cancel=session.abort,
                        append=(packet.get("prompt_append") or "")
                        + read_repos_section(reads),
                        cwd=cwd,
                        environment=environment,
                        budget=budget,
                    )
                    result = compute_verdict(
                        packet,
                        repo,
                        review=reviewer,
                        env=genv,
                        cancelled=session.abort.is_set,
                        log_line=sink.activity,
                        sink=sink,
                        input_max_chars=settings.review_input_max_chars,
                        startup=settings.review_startup,
                        review_prefix=prefix,
                    )
            except CheckoutAbandoned as exc:
                return exc.outcome
            except HeadMoved:
                result = ReviewResult(
                    False,
                    "PR head changed before review — no verdict",
                    head_moved=True,
                )
            except CheckoutFailed as exc:
                result = ReviewResult(
                    False,
                    f"review checkout failed: {exc.step} for {repo}: {exc.reason}",
                )
        return report(result, repo=repo, pr=pr, sha=sha, cap=route.full.max_turns)

    return execute


def stage_review_spec(
    root: pathlib.Path, packet: Mapping[str, Any], sink=None
) -> pathlib.Path | None:
    """Protocol 32: stage the packet's pinned spec (implement's shape) under
    `root/.autop/spec/`, outside the PR checkout, and return that directory.

    Best-effort, as the plane's anchor is: the SPEC excerpt still reaches the
    reviewer, so an absent or invalid spec stages nothing and never fails the
    review (a pre-32 plane sends none)."""
    spec = packet.get("spec")
    if not isinstance(spec, Mapping) or not spec:
        return None
    try:
        prepared = spec_inputs.validate_files(spec.get("files") or {})
        return spec_staging.install(root, prepared)
    except (spec_inputs.SpecInputError, OSError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, spec_inputs.SpecInputError)
            else "spec staging failed"
        )
        log.warning("review spec not staged: %s", reason)
        if sink is not None:
            sink.activity(
                f"pinned spec not staged ({reason}) — reviewing from the excerpt"
            )
        return None


def report(
    result: ReviewResult, *, repo: str, pr: int, sha: str, cap: int = 0
) -> Outcome:
    """A verdict completes (the plane posts it); anything else fails without
    one. Review computation mutates nothing, so a cancel is an effect-free
    abandon."""
    if result.cancelled:
        return Outcome("abandoned", {"reason": "cancelled"}, effect_free=True)
    if not result.ok:
        detail: dict[str, Any] = {
            "note": result.note,
            "head_moved": result.head_moved,
            "reviewer_healthy": result.healthy,
        }
        if result.run is not None:
            detail["run"] = rt.reported_run(result.run, cap=cap)
        if result.partial_output:
            detail["partial_review_output"] = rt.partial_output_segments(
                result.partial_output
            )
        if result.abort is not None:
            detail["abort"] = result.abort
        return Outcome("failed", detail, effect_free=True)
    return Outcome(
        "succeeded",
        {
            "verdict": {
                "repo": repo,
                "pr": pr,
                "head_sha": sha,
                "verdict": result.verdict,
                "findings": result.findings,
                "range_start": result.range_start,
                "oversized": list(result.oversized),
                "chunks": result.chunks,
                "invocations": result.invocations,
                "review_coverage": result.coverage,
            },
            "reviewer_healthy": result.healthy,
        },
    )
