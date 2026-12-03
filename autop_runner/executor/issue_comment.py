"""`address_issue_comment`, runner side: answer or triage a stakeholder comment.

Ported from dispatcher.py @48839d0 `address_issue_comment` (12562). Split
(D37): the plane owns the claim, the attempt cap and the needs-human
escalation, and ships the comment text. Reply/record only: the agent answers,
adopts valid design feedback into the issue body, or rebuts with evidence; it
never implements. The core ran it in the project's workspace root (no
worktree — no product code is edited). The runner's equivalent is a
disposable detached worktree of the issue repository at its default branch:
the agent reads the repository's own instructions and `specs/` there, and the
customer's main checkout is never used as an agent's working directory.
"""

from __future__ import annotations

from collections.abc import Mapping

from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import credential_check, gitops, spec_inputs
from autop_runner.executor.flowkit import (
    cancelled,
    clone_for,
    report_run,
    spec_refusal,
    stage_packet_spec,
)
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import LeaseSession, Outcome


def build_prompt(repo: str, issue: int, feedback: str, marker: str, append: str) -> str:
    return (
        f"A stakeholder commented on issue #{issue} in {repo}. Their comment:\n\n"
        f'"""\n{feedback}\n"""\n\n'
        f"Read the issue body and the FULL comment thread "
        f"(`gh issue view {issue} --repo {repo} --comments`), this workspace's "
        "agent instructions (AGENTS.md, or CLAUDE.md during migration), "
        f"and any `specs/{issue}-*/` record for this issue. Judge the comment on its "
        f"merits — do NOT blindly agree:\n"
        f"- A question → answer it from the issue, specs, and code.\n"
        f"- Valid design feedback → adopt it: update the issue body/acceptance criteria "
        f"if affected (`gh issue edit {issue} --repo {repo}`), update the `specs/` record "
        f"per the workspace agent instructions' rules (commit there only if those instructions "
        f"pre-approve it), and note implications on affected sub-issues/PRs.\n"
        f"- A wrong premise → reply explaining why, with evidence.\n\n"
        f"ALWAYS reply on the issue thread (`gh issue comment {issue} --repo {repo}`) and "
        f"START that comment body with the exact marker `{marker}` on its "
        f"own first line so Autop doesn't react to its own reply."
        + (f"\n\n{append}\n\n" if append else " ")
        + "Do NOT merge anything, do NOT touch main or protected branches, and do NOT start "
        "implementation work — reply/record only. Implementation follows from the issue "
        "body: when you changed it and the issue has an open pull request, Autop queues "
        "that pull request's update after this run; otherwise the next implement run "
        "reads the new body. Describe only that in your reply; never promise other "
        "follow-up work."
    )


def _scratch_checkout(repo_dir, job_id: str, env: dict):
    """A detached, disposable worktree at the fetched default branch."""
    base = gitops.base_branch(repo_dir, env=env)
    wt = repo_dir.parent / f"{repo_dir.name}--issue-comment-{job_id[:8]}"
    with gitops.repo_lock(repo_dir):
        gitops.sh(["git", "fetch", "origin", base], cwd=str(repo_dir), env=env)
        added = gitops.sh(
            ["git", "worktree", "add", "--detach", str(wt), f"origin/{base}"],
            cwd=str(repo_dir),
            env=env,
        )
    return wt if added.returncode == 0 and wt.is_dir() else None


def _drop_checkout(repo_dir, wt, env: dict) -> None:
    with gitops.repo_lock(repo_dir):
        gitops.sh(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=str(repo_dir),
            env=env,
        )


def make_address_issue_comment_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        packet = session.packet
        issue = int(packet["issue"])
        route = FlowRoute.from_wire(packet["route"])
        marker = Conventions.from_wire(packet.get("conventions")).marker
        sink = session.sink()
        with TokenBroker(session.client, session.job, on_stale=session.lose) as broker:
            genv = job_env(broker, base_env)
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            wt = _scratch_checkout(repo_dir, session.job["job_id"], genv)
            if wt is None:
                return Outcome(
                    "abandoned",
                    {"reason": f"could not check out {repo}'s default branch"},
                    effect_free=True,
                )
            try:
                try:
                    spec_note = stage_packet_spec(wt, packet)
                except (spec_inputs.SpecInputError, OSError) as exc:
                    return spec_refusal(exc, cap=route.full.max_turns)
                sink.update(last_action="answering issue comment")
                outcome = run_flow_agent(
                    route,
                    wt,
                    build_prompt(
                        repo,
                        issue,
                        str(packet.get("feedback") or ""),
                        marker,
                        packet.get("prompt_append") or "",
                    )
                    + spec_note,
                    settings=settings,
                    env=genv,
                    sink=sink,
                    evidence_key=session.job["job_id"],
                    cancel=session.abort,
                )
            finally:
                _drop_checkout(repo_dir, wt, genv)
        if cancelled(outcome, session):
            return report_run(outcome, cap=route.full.max_turns, cancelled=True)
        return report_run(outcome, cap=route.full.max_turns)

    return execute
