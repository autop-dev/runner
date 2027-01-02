"""Review and repair committed local work before creating any PR (control C12).

The existing reviewer adapters, complete-file chunker and implement route are
reused. Approval belongs to an exact clean HEAD; repair prose is never approval.
Findings stay in the local job log, not in PR bodies or GitHub comments.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import time

from autop_runner import gitenv
from autop_runner.executor import (
    ci_verdict,
    credential_check,
    gitops,
    implementation_hold,
    provider_auth,
    publication,
    publication_push,
    rubric,
)
from autop_runner.executor import (
    review_diff as rd,
)
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.pre_review import _pre_review_chunks
from autop_runner.executor.prompts import (
    CODING_CONTRACT,
    declared_gates_block,
    implement_contract,
    with_contract,
)
from autop_runner.executor.review import make_reviewer
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.worker import Outcome

PR_SUMMARY_MAX = 2048


class DescriptionTooLong(ValueError):
    """The human-readable part of a story PR description exceeds its ceiling."""


@dataclasses.dataclass(frozen=True)
class Approval:
    approved: bool = False
    head: str = ""
    reason: str = "pre-review did not approve"
    # spec 029: the reviewer's or repair's refused-login run, kept for the report.
    fault: RunOutcome | None = None


def gate(
    snapshot,
    review,
    repair,
    *,
    cancelled,
    max_repairs=2,
    max_invocations=8,
    input_max_chars=983_040,
) -> Approval:
    """Bound the whole review/repair sequence, and re-read after every repair."""
    calls = 0
    response = ""
    for round_ in range(max_repairs + 1):
        if cancelled():
            return Approval(reason="cancelled")
        try:
            head, context, files = snapshot()
        except DescriptionTooLong as exc:
            if round_ == max_repairs or calls >= max_invocations:
                return Approval(
                    reason="PR description over its ceiling after the repair budget"
                )
            result = repair(str(exc))
            calls += 1
            if cancelled():
                return Approval(reason="cancelled")
            if result.subtype == provider_auth.FAULT:
                return Approval(reason="pre-review repair login refused", fault=result)
            if not result.ok:
                return Approval(reason="pre-review repair did not complete its gates")
            response = rd.bounded_tail_diagnostic(result.result)
            continue
        if response:
            context = f"## Coder repair response (verify independently)\n{response}\n\n{context}"
        chunks, oversized, reason = _pre_review_chunks(
            {"files": files, "limits": {"max_invocations": 2 * max_invocations}},
            context,
            input_max_chars,
        )
        if oversized:
            return Approval(
                reason="pre-review input exceeds the complete-file runtime-safe limit"
            )
        if chunks is None:
            return Approval(reason=reason)
        if calls + len(chunks) > max_invocations:
            return Approval(reason="pre-review invocation budget exhausted")
        findings = []
        approved = True
        for chunk in chunks:
            if cancelled():
                return Approval(reason="cancelled")
            result = review(chunk.context, kind="pre_review")
            calls += 1
            if cancelled():
                return Approval(reason="cancelled")
            if result.subtype == provider_auth.FAULT:
                return Approval(reason="pre-review login refused", fault=result)
            if not result.ok or not rd.has_strict_first_line_verdict(result.result):
                return Approval(reason="pre-review failed or returned no valid verdict")
            verdict, body = rd.parse_verdict(result.result, strict=True)
            blockers = rubric.blocking_only(body)
            approved &= verdict == "APPROVE" and not blockers
            if blockers:
                findings.append(blockers)
            elif verdict != "APPROVE":
                return Approval(
                    reason="pre-review requested changes without actionable blockers"
                )
        if approved:
            return Approval(True, head, "approved")
        if round_ == max_repairs or calls >= max_invocations:
            return Approval(reason="pre-review blockers remain after the repair budget")
        result = repair("\n\n".join(findings))
        calls += 1
        if cancelled():
            return Approval(reason="cancelled")
        if result.subtype == provider_auth.FAULT:
            return Approval(reason="pre-review repair login refused", fault=result)
        if not result.ok:
            return Approval(reason="pre-review repair did not complete its gates")
        response = rd.bounded_tail_diagnostic(result.result)
    return Approval()


def _git(wt, env, *args):
    result = gitops.sh(["git", *args], cwd=str(wt), env=env)
    if result.returncode:
        raise ValueError("could not read the local review snapshot")
    return result.stdout


def clean_head(wt, env):
    if _git(wt, env, "status", "--porcelain"):
        raise ValueError("local changes must be committed before pre-review")
    head = gitops.head_sha(wt, env=env)
    if not publication.publication_sha(head):
        raise ValueError("local HEAD is unavailable")
    return head


def human_part(body: str) -> str:
    """Return the PR description bytes intended to be read before evidence."""
    return body.partition("<details")[0]


def pr_description(wt, issue, *, solo=False):
    path = pathlib.Path(wt) / ".autop" / "pr.md"
    if solo:
        raw = ci_verdict._load(wt, ".autop/pr.md")
    elif not path.is_symlink() and path.is_file() and path.stat().st_size <= 65_536:
        raw = path.read_text()
    else:
        raw = None
    if raw is None or (solo and "\x00" in raw):
        raise ValueError("the coder must prepare .autop/pr.md before pre-review")
    text = raw.strip()
    title, _, body = text.partition("\n")
    title = title.removeprefix("# ").strip()
    body = body.strip()
    summary = human_part(body)
    closes = f"Closes #{issue}"
    closes_issue = re.search(rf"\b{closes}(?!\w)", body) if solo else closes in summary
    if not title or not body or not closes_issue:
        raise ValueError(
            ".autop/pr.md needs a title, PR body and closing issue reference"
        )
    size = len(summary.encode())
    if not solo and size > PR_SUMMARY_MAX:
        raise DescriptionTooLong(
            "[BLOCKING] PR description: the part before the first <details> is "
            f"{size} bytes; the ceiling is {PR_SUMMARY_MAX}. Move the compliance "
            "table, self-review and gate output under one <details><summary>Autop "
            "evidence</summary> block and keep the summary short."
        )
    return title, body


def finish(
    outcome,
    *,
    session,
    settings,
    route,
    conventions,
    repo,
    repo_dir,
    issue,
    branch,
    wt,
    env,
    agent_env,
    packet,
    run_start_sha,
    owned,
    started,
    declared=None,
    gate_facts=None,
):
    """One lease owns implementation, local review, repairs and final publication."""
    sink = session.sink()
    cap = route.full.max_turns
    pr = None
    approved = None
    reviewed_description = None
    base = gitops.base_branch(repo_dir, packet.get("base"), env=env)
    gate_facts = gate_facts or {}
    deadline = started + (route.timeout_seconds or settings.job_timeout_seconds)

    def remaining():
        seconds = int(deadline - time.monotonic())
        if seconds <= 0:
            raise ValueError("implementation deadline exhausted before publication")
        return seconds

    def snapshot():
        nonlocal reviewed_description
        remaining()
        head = clean_head(wt, env)
        title, body = pr_description(wt, issue)
        merge_base = _git(wt, env, "merge-base", f"origin/{base}", head).strip()
        files = _git(wt, env, "diff", "--name-only", "-z", merge_base, head).split("\0")
        files = [f for f in files if f]
        if not files:
            raise ValueError("no implementation diff to review")
        diff = _git(wt, env, "diff", "--no-ext-diff", "--no-textconv", merge_base, head)
        spec = packet.get("spec") or {}
        anchor = "\n\n".join(
            f"### {name}\n{text}" for name, text in (spec.get("files") or {}).items()
        )
        if spec:
            anchor = (
                f"{spec.get('ref_line', '')}\nReview only assigned user story "
                f"{spec.get('story', '')}; other stories are context, not scope.\n"
                f"{spec.get('story_text', '')}\n\n{anchor}"
            )
        issue_body = (packet.get("issue") or {}).get("body") or ""
        context = (
            f"# {title}\n\n{body}\n\n## Issue #{issue}\n{issue_body}"
            f"\n\n## SPEC\n{anchor}\n=== DIFF ===\n{diff}"
        )
        if clean_head(wt, env) != head:
            raise ValueError("local HEAD changed while preparing pre-review")
        reviewed_description = (title, body)
        return head, context, files

    def review(context, **kwargs):
        sink.update(last_action="pre-reviewing local implementation")
        review_route = FlowRoute.from_wire(packet["pre_review"]["route"])
        timeout = remaining()
        if review_route.timeout_seconds:
            timeout = min(timeout, review_route.timeout_seconds)
        reviewer = make_reviewer(
            dataclasses.replace(review_route, timeout_seconds=timeout),
            settings,
            env=agent_env,
            sink=sink,
            evidence_key=session.job["job_id"],
            cancel=session.abort,
            append=packet["pre_review"].get("prompt_append") or "",
            capture_run_dump=True,
        )
        return reviewer(context, **kwargs)

    def repair(findings):
        sink.update(last_action="addressing local pre-review blockers")
        gate_instruction = (
            "and rerun affected tests. Follow the declared gates below."
            if declared is not None
            else "and rerun affected tests and all repository gates."
        )
        prompt = (
            f"Repair the BLOCKING findings below in the local implementation of issue #{issue} "
            f"in {repo} on `{branch}`. No PR exists yet. Read AGENTS.md and the staged "
            f"spec. Verify each finding, fix justified blockers, {gate_instruction} "
            "Commit the fixes and update .autop/pr.md in the contract's shape: human part "
            "at most 2,048 bytes, evidence under `<details>`. Keep reviewer findings and "
            "decline discussions out of the PR description; explain any disagreement "
            "in your final local response. The independent reviewer will examine the "
            "result again. Do not create a PR, comment on GitHub, or mark anything ready.\n\n"
            + findings
        )
        if declared is not None:
            prompt += "\n\n## Required gates\n" + declared_gates_block(declared, base)
        prompt = with_contract(
            prompt,
            packet.get("prompt_append") or "",
            implement_contract(conventions, defer_pr=True, declared=declared)
            + " "
            + CODING_CONTRACT,
            declared=declared,
        )
        return run_flow_agent(
            dataclasses.replace(route, timeout_seconds=remaining()),
            wt,
            prompt,
            settings=settings,
            env=agent_env,
            sink=sink,
            evidence_key=session.job["job_id"],
            cancel=session.abort,
            publish_guard=False,
            pre_pr_review_guard=False,
            capture_run_dump=True,
        )

    try:
        if outcome.ok:
            approved = gate(
                snapshot,
                review,
                repair,
                cancelled=session.abort.is_set,
                input_max_chars=settings.review_input_max_chars,
            )
            if not approved.approved:
                outcome = dataclasses.replace(
                    outcome,
                    ok=False,
                    subtype="pre_review_failed",
                    result=approved.reason,
                )
            if approved.fault is not None:
                # spec 029: a refused login stays a login fault (FR-012).
                outcome = dataclasses.replace(
                    outcome,
                    subtype=provider_auth.FAULT,
                    provider=approved.fault.provider,
                    terminal_reason=approved.fault.terminal_reason,
                )
        if outcome.ok:
            remaining()
            if session.abort.is_set():
                raise ValueError("cancelled before publication")
            if clean_head(wt, env) != approved.head:
                raise ValueError("local HEAD changed after pre-review approval")
            outcome = implementation_hold.guard(
                outcome, repo, issue, env, conventions.question_label
            )
        if outcome.ok:
            # A retry may approve a kept, unpublished commit without changing
            # it. Compare that commit to its reviewed base so the ordinary
            # push checkpoint does not mistake it for "nothing to publish".
            publication_start = run_start_sha
            if publication_start == approved.head:
                publication_start = _git(
                    wt, env, "merge-base", f"origin/{base}", approved.head
                ).strip()
            outcome = publication_push.checkpoint(
                outcome,
                repo,
                branch,
                wt,
                repo_dir,
                pre_run_sha=publication_start,
                env=env,
                cancelled=session.abort.is_set,
            )
            # Push proof alone must not let a moved local or remote head publish.
            if outcome.ok:
                proof = publication.verified_pushed_branch_sha(
                    repo, branch, wt, pre_run_sha=publication_start, env=env
                )
                outcome = publication.publication_verification_failure(outcome, proof)
                if outcome.ok and (
                    proof.expected_sha != approved.head
                    or proof.observed_sha != approved.head
                ):
                    raise ValueError(
                        "could not prove publication of the approved commit"
                    )
            if session.abort.is_set() or clean_head(wt, env) != approved.head:
                raise ValueError("cancelled or changed after pre-review approval")
            outcome = implementation_hold.guard(
                outcome, repo, issue, env, conventions.question_label
            )
        if outcome.ok:
            remaining()
            title, body = pr_description(wt, issue)
            if (title, body) != reviewed_description:
                raise ValueError("PR description changed after pre-review approval")
            created = publication.create_draft_pr(
                repo,
                issue,
                branch,
                env=env,
                base=base,
                label=conventions.label,
                title=title,
                body=body,
            )
            if not isinstance(created, int):
                raise ValueError("could not verify PR creation after pre-review")
            pr = created
            refs = publication.pr_refs(repo, pr, env=env)
            if (
                not refs
                or refs["sha"] != approved.head
                or refs["base"] != base
                or refs["head_repo"] != repo
                or refs["branch"] != branch
                or refs["state"] != "open"
            ):
                raise ValueError("PR does not match the approved implementation")
            outcome = dataclasses.replace(
                outcome, pr=str(pr), result=f"PR #{pr} opened after pre-review approval"
            )
    except (ValueError, OSError) as exc:
        outcome = dataclasses.replace(
            outcome,
            ok=False,
            subtype="pre_review_failed",
            result=publication.bounded_diagnostic(str(exc)),
        )
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — never recover a PR after a gate fault
        outcome = dataclasses.replace(
            outcome,
            ok=False,
            subtype="pre_review_failed",
            result=f"local pre-review or publication failed: {type(exc).__name__}",
        )
    if session.abort.is_set():
        outcome = dataclasses.replace(
            outcome,
            ok=False,
            subtype="cancelled",
            result="cancelled before publication",
        )
    head = gitops.head_sha(wt, env=env) if wt.is_dir() else ""
    # The worktree remains available for diagnosis/retry. Do not create timeout
    # drafts or invoke the old PR-recovery path: neither has an approved head.
    detail = {
        "run": outcome.to_wire(cap=cap),
        "pr": pr,
        "branch": branch,
        "head_sha": head,
        "worktree_path": str(wt)[:500],
        "branch_owner": "runner" if owned else "",
        "branch_head": head if owned else "",
        **credential_check.run_facts(outcome),
        **gate_facts,
    }
    if approved and approved.approved and outcome.ok:
        detail["pre_review"] = {"verdict": "APPROVE", "head_sha": approved.head}
    return Outcome("succeeded" if outcome.ok else "failed", detail)
