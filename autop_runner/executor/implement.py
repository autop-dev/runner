"""The `implement` flow, runner side.

Ported from dispatcher.py `implement` (13329) — the main path from worktree
creation to the terminal outcome — with `_stage_spec_for_implement` (13291),
and the preservation half of `_finish_implement_run` (6478); the success
path's PR resolution is `implement_publish`.

Split (D33). The plane did, before dispatch: dedup and target lock, card to In
Progress, routing resolution, timeout-cap checks, issue body and pinned spec
files (read with its ATC token; the spec repo is validated as the project's
control repo). It does, after this outcome: label/ready/pre-review, obligatory
reviewers, commit status, card moves, escalations, attempt/timeout counters,
terminal job state. The runner does everything that needs the clone.

The pieces D33 deferred are ported in `implement_reuse` (inherited and
orphan branches, stale attempts) and `implement_recovery` (session resume
after a turn cap or a PR-less clean exit, wall-clock timeout publication,
pytest-gate timeout recovery) — D39.

After the agent exits, the runner pushes a changed HEAD itself and proves it
(`publication_push`, core b4c1b5d #421), then — only for a proven-absent
branch — recovers the push and draft PR (5e418e2 #417); never for a
cancelled run or a lost lease.

Before any of that, the read-only credential preflight (`credential_check`,
core 0471f06 #432 / f597b8d #469) ends the job with no agent when the
broker's credential is refused. A `credential_invalid` or
`publication_check_auth_failed` ending keeps the worktree and pushes nothing
more: another push would present the same credential.

Protocol 4 (core 5885ecf, D78): a packet with `recover = {sha, branch}`
never starts an agent. After the preflight and the branch-ownership proof
(`_inherited_branch`: only a runner-owned `resumable` branch, or one an
open PR already covers, qualifies), `implement_credential_recovery`
republishes exactly the kept commit or refuses.

Legacy protocol 9 (control C12): a packet's `pre_review` field runs on local work
inside this lease, before any PR exists. `implement_pre_review` owns review,
bounded repairs, re-review and publication of the exact approved head. Legacy
publication and recovery paths below apply only without that local gate.
Protocol 10 (C15) omits that field: the coder self-reviews, opens a draft, and
ATC schedules the separate pre-review/repair lease before ready promotion.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import time
from collections.abc import Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.executor import (
    credential_check,
    gatedecl,
    gitops,
    implement_credential_recovery,
    implement_publish,
    implementation_hold,
    publication,
    publication_push,
    read_repos,
    runtime_prep,
    spec_inputs,
    spec_staging,
)
from autop_runner.executor import implement_recovery as recovery
from autop_runner.executor import implement_reuse as reuse
from autop_runner.executor.flowkit import clone_for
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import (
    CODING_CONTRACT,
    MAX_EVIDENCE_BYTES,
    SPEC_DIR,
    Conventions,
    build_task_packet,
    declared_gates_block,
    implement_contract,
    packet_estimates,
    read_repos_section,
    solo_implement_evidence,
    with_contract,
)
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.forge import calls as forge
from autop_runner.worker import LeaseSession, Outcome

log = logging.getLogger("autop.runner.implement")

# Failure subtypes whose surviving work is pushed to the branch before the job
# ends (the core's `_finish_implement_run` preservation set). Deliberately not
# `publication_check_failed` (5e418e2): the remote could not be read, so the
# core retains the worktree and attempts no recovery push; the plane still
# hands it off.
PRESERVE_SUBTYPES = frozenset(
    {
        "publication_failed",
        "publication_auth_failed",
        "unpublished_work",
        "worktree_missing",
        "timeout",
        "gate_timeout",
        # a7a5bd3 (#502): a killed shell phase keeps its work like a timeout.
        "phase_stall",
        "implementation_blocked",
    }
)
_EXCLUDE_LINE = ".autop/"


def _has_preservable_work(
    wt: pathlib.Path, run_start_sha: str, env: dict | None = None
) -> bool:
    """Fail safe unless the checkout proves it has no work from this run."""
    before = publication.publication_sha(run_start_sha)
    current = publication.publication_sha(gitops.head_sha(wt, env=env))
    return not (
        before and current and current == before and gitops.wt_clean(str(wt), env=env)
    )


# ── spec staging ─────────────────────────────────────────────────────────────


def _git_info_dir(wt: pathlib.Path) -> pathlib.Path:
    """`info/exclude` is a *common* path: for a linked worktree it lives in the
    main repo's gitdir (via `commondir`), not the per-worktree gitdir."""
    dot_git = wt / ".git"
    if dot_git.is_file():
        text = dot_git.read_text().strip()
        if text.startswith("gitdir:"):
            gitdir = pathlib.Path(text.split(":", 1)[1].strip())
            commondir = gitdir / "commondir"
            if commondir.is_file():
                return (gitdir / commondir.read_text().strip()).resolve() / "info"
            return gitdir / "info"
    return dot_git / "info"


def write_worktree_spec(wt: pathlib.Path, files: Mapping[str, str]) -> pathlib.Path:
    """Stage the pinned files for the agent and keep them out of the diff."""
    prepared = spec_inputs.validate_files(files)
    exclude_scratch(wt)
    return spec_staging.install(pathlib.Path(wt), prepared)


def exclude_scratch(wt: pathlib.Path) -> None:
    """Keep runner scratch (`.autop/`) out of `git status` and `git add -A`,
    so neither the Stop guard nor a commit ever sees it."""
    info = _git_info_dir(pathlib.Path(wt))
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    existing = exclude.read_text() if exclude.exists() else ""
    if _EXCLUDE_LINE not in existing.splitlines():
        with exclude.open("a") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(_EXCLUDE_LINE + "\n")


def stage_spec(wt: pathlib.Path, spec: Mapping[str, Any] | None) -> str:
    """The agent-facing spec note (the plane already resolved the pin)."""
    if not spec:
        return ""
    files = spec.get("files", {})
    write_worktree_spec(wt, files)
    story = int(spec.get("story") or 0)
    tasks = "\n".join(
        line
        for line in (files.get("tasks.md") or "").splitlines()
        if f"[US{story}]" in line
    )
    story_text = spec.get("story_text") or ""
    inputs_note = (
        f"Declared inputs and `inputs.json` are staged under `{SPEC_DIR}`; "
        "use those files without fetching the control repository. "
        if spec_inputs.MANIFEST in files
        else ""
    )
    return (
        f"\n\nThis issue implements user story {story} of `{spec.get('ref_line', '')}`. "
        f"The pinned files are staged under `{SPEC_DIR}` (excluded from git). "
        f"{inputs_note}"
        f"Your tasks are the ones tagged `[US{story}]`:\n"
        f"{tasks or '(none tagged — read tasks.md)'}"
        f"\n\nThe story under implementation:\n"
        f"{story_text or '(story heading not found — read spec.md)'}"
    )


# ── the executor ─────────────────────────────────────────────────────────────


def _report(outcome: RunOutcome, *, cap: int, **facts: Any) -> Outcome:
    """Map a RunOutcome onto the protocol's terminal report.

    Success (and the two healthy non-PR endings) complete; everything else
    fails, non-retryable — the plane owns retry policy for implement, which is
    mutating work (D28). `outcome` carries the core's full evidence."""
    detail = {"run": outcome.to_wire(cap=cap), **facts}
    if outcome.ok or outcome.subtype in {"completed_no_pr", "paused-on-question"}:
        return Outcome("succeeded", detail)
    return Outcome("failed", detail)


def make_implement_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        packet = session.packet
        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        issue = int((packet.get("issue") or {}).get("number") or 0)
        # Integration packets need an epic base; protocol 31 direct packets
        # instead require its absence so they start from the default branch.
        if packet.get("epic") and not (
            packet.get("base") is None
            if packet.get("epic_direct") is True
            else isinstance(packet.get("base"), str)
            and packet["base"].startswith("epic/")
            and len(packet["base"]) > len("epic/")
        ):
            return _report(
                RunOutcome(
                    False,
                    "epic integration base is missing or invalid",
                    subtype="spec_unresolvable",
                ),
                cap=0,
            )
        # An exact-SHA recovery republishes a commit; it never reads the
        # issue or the spec, so neither can refuse it (D78).
        recover = implement_credential_recovery.requested(packet)
        if recover is not None and packet.get("pre_review"):
            return _report(
                RunOutcome(
                    False,
                    "Exact-SHA recovery cannot create a PR without local pre-review; "
                    "retry implementation after resolving the credential incident.",
                    subtype="pre_review_failed",
                ),
                cap=0,
            )
        if not issue or (
            recover is None and (packet.get("issue") or {}).get("body") is None
        ):
            # The core fails closed when the issue body is unreadable: a pinned
            # spec must never be silently read as absent.
            return _report(
                RunOutcome(False, "issue body unreadable", subtype="spec_unresolvable"),
                cap=0,
            )
        if recover is None and packet.get("spec_error"):
            return _report(
                RunOutcome(
                    False,
                    f"spec ref unresolvable: {packet['spec_error']}",
                    subtype="spec_unresolvable",
                ),
                cap=0,
            )
        route = FlowRoute.from_wire(packet["route"])
        conventions = Conventions.from_wire(packet.get("conventions"))
        branch = packet.get("branch") or f"feat/issue-{issue}"
        with read_repos.job_context(
            config,
            session,
            packet,
            base_env,
            push_refs=f"refs/heads/{branch}",
        ) as prepared:
            genv, reads, refused = prepared
            if refused is not None:
                return refused
            # Before the worktree: a refused credential must not count as a
            # worktree setup failure, nor start an agent (0471f06, f597b8d).
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            invalid = implement_credential_recovery.invalid(recover, branch)
            if invalid is not None:
                return invalid
            if recover is not None and not _kept_checkout(repo_dir, branch, genv):
                # Before `prepare_worktree`, which would cut a fresh branch:
                # a recovery never creates the checkout it is meant to find.
                return implement_credential_recovery.refused(
                    branch, "no kept checkout of the branch on this runner"
                )
            try:
                wt = gitops.prepare_worktree(
                    repo_dir, branch, create=True, base=packet.get("base"), env=genv
                )
            except gitops.WorktreeBusyError as exc:
                return Outcome("abandoned", {"reason": str(exc)}, effect_free=True)
            except gitenv.UnsafeRepositoryConfig:
                raise
            except Exception as exc:  # noqa: BLE001 — typed refusal, not a crash
                return _worktree_setup_failed(repo_dir, branch, exc)
            try:
                gate = _inherited_branch(
                    repo, repo_dir, branch, wt, packet, genv, recover=recover
                )
            except gitops.WorktreeBusyError as exc:
                return Outcome("abandoned", {"reason": str(exc)}, effect_free=True)
            if isinstance(gate, Outcome):
                if gate.detail.get("run", {}).get("ok"):
                    held = implementation_hold.check(
                        repo, issue, genv, conventions.question_label
                    )
                    if held:
                        gate.detail["run"].update(
                            ok=False,
                            subtype="implementation_blocked",
                            result=held,
                            headline=held,
                        )
                        return Outcome("failed", gate.detail)
                return gate
            wt, continuation, owned = gate
            if wt.set_aside:
                session.sink().activity(
                    f"set aside leftover worktree {wt.set_aside}; "
                    f"starting {branch} fresh"
                )
            with gitops.busy(wt):
                if recover is not None:
                    return implement_credential_recovery.run(
                        session,
                        recover=recover,
                        repo=repo,
                        repo_dir=repo_dir,
                        issue=issue,
                        branch=branch,
                        wt=wt,
                        env=genv,
                        base=gitops.base_branch(repo_dir, packet.get("base"), env=genv),
                        label=conventions.label,
                    )
                return _run(
                    session,
                    settings,
                    route,
                    conventions,
                    repo,
                    repo_dir,
                    issue,
                    branch,
                    wt,
                    genv,
                    packet,
                    reads,
                    continuation=continuation,
                    owned=owned,
                )

    return execute


def _kept_checkout(repo_dir: pathlib.Path, branch: str, genv: dict) -> bool:
    """Whether a linked worktree of `branch` is still on disk."""
    existing = gitops.checkout_of(repo_dir, branch, env=genv)
    return existing is not None and existing != repo_dir and existing.is_dir()


def _worktree_setup_failed(
    repo_dir: pathlib.Path, branch: str, error: Exception
) -> Outcome:
    """The runner half of the core's `_finish_implement_worktree_setup_failure`
    (26704e1, #396). `prepare_worktree` is the only safe recreation path; when
    git still cannot hand a tree back, report the typed `worktree_missing`
    refusal the plane counts toward its recovery cap. Escaping instead would
    reach the plane as the worker's bare crash, and each sweep would start
    over. Nothing ran and nothing reached GitHub: effect-free, and not
    retryable here, because retry policy for implement is the plane's (D28)."""
    path = gitops.worktree_path(repo_dir, branch)
    detail = publication.bounded_diagnostic(f"{type(error).__name__}: {error}")
    log.warning("implement worktree setup failed for %s: %s", branch, detail)
    return Outcome(
        "failed",
        {
            "note": f"worktree for {branch} unavailable at {path}: {detail}",
            "setup": "worktree_missing",
            "branch": branch,
        },
        effect_free=True,
    )


def _fresh_beside_leftover(repo_dir, branch, wt, packet, genv):
    """Set a local-only leftover aside and cut the branch again from its base.
    None when the leftover must stay where it is (`set_aside_residue` says
    when); an Outcome when the fresh tree could not be made — the leftover is
    already safe under its `--stalled-` name, so the next attempt simply cuts
    the branch."""
    aside = reuse.set_aside_residue(repo_dir, branch, wt, env=genv)
    if aside is None:
        return None
    try:
        fresh = gitops.prepare_worktree(
            repo_dir, branch, create=True, base=packet.get("base"), env=genv
        )
    except gitops.WorktreeBusyError:
        raise
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — typed refusal, not a crash
        return _worktree_setup_failed(repo_dir, branch, exc)
    fresh.set_aside = aside.name
    return fresh


def _inherited_branch(repo, repo_dir, branch, wt, packet, genv, *, recover=None):
    """The core's group-F gate before any agent starts (D39): classify an
    inherited or pre-existing branch, reset a proven-empty one, continue a
    runner-owned orphan, set a leftover origin has never seen aside and start
    fresh (D105), and refuse everything else with a typed outcome.
    Returns (worktree, prompt continuation, runner-owned) or an Outcome.

    With `recover` (protocol 4) the core's exact-SHA branch runs only inside
    its `resumable` case: a runner-owned head, no closed PR, no other holder.
    An open PR keeps its ordinary no-agent ending and a busy worktree its
    effect-free abandon; every other class — an unreadable state included,
    and a checkout that is not inherited at all, so has no ownership proof —
    is refused before anything local changes (no empty-branch reset, no
    reuse preparation)."""
    owned = not wt.reused and wt.remote_branch_absence_proven
    continuation = ""
    inherited = (
        wt.reused or wt.remote_branch_preexisted or not wt.remote_branch_absence_proven
    )
    if recover is not None and not (inherited and (wt / ".git").exists()):
        return implement_credential_recovery.refused(
            branch, "the kept checkout carries no ownership proof"
        )
    if inherited and (wt / ".git").exists():
        recovery = reuse.classify_orphan_branch(
            repo_dir, repo, branch, wt, packet.get("owned_branch_heads") or (), env=genv
        )
        if recover is not None and recovery.kind not in {
            "resumable",
            "open_pr",
            "busy",
        }:
            return implement_credential_recovery.refused(
                branch, f"the kept branch is {recovery.kind.replace('_', ' ')}"
            )
        if recovery.kind == "empty":
            if reuse.reset_empty_branch(repo_dir, branch, wt, env=genv):
                wt.reused, owned = False, True
            else:
                recovery = reuse.ImplementBranchRecovery("unknown")
        if recovery.kind == "resumable" and recover is not None:
            wt.reused = False
            return wt, "", True
        if recovery.kind == "resumable":
            # No closed PR, no other holder, and a head this runner created:
            # keep every committed or local edit for this new run.
            continuation = reuse.orphan_continuation_note(branch)
            wt.reused, owned = False, True
        elif recovery.kind == "open_pr":
            return _report(
                RunOutcome(True, f"existing PR #{recovery.pr} already covers {branch}"),
                cap=0,
                pr=recovery.pr,
                branch=branch,
            )
        elif recovery.kind == "diverged":
            # The kept checkout and origin disagree (an interrupted run's
            # unpushed commit, a force-push): neither side may overwrite the
            # other without a human, and no retry changes it.
            return Outcome(
                "failed",
                {
                    "note": f"local {branch} diverges from origin; "
                    "a human must reconcile the kept checkout",
                    "orphan": "diverged",
                    "needs_human": True,
                    "branch": branch,
                },
                effect_free=True,
            )
        elif recovery.kind in {"closed_pr", "foreign"}:
            # A leftover origin has never seen is moved aside, untouched, and
            # the run starts from a fresh tree (D105). A closed PR, or a
            # branch that exists on origin, stays a human's call.
            fresh = (
                _fresh_beside_leftover(repo_dir, branch, wt, packet, genv)
                if recovery.kind == "foreign"
                else None
            )
            if isinstance(fresh, Outcome):
                return fresh
            if fresh is None:
                # The plane files the project-level human task (phase 4).
                return Outcome(
                    "failed",
                    {
                        "note": f"{branch} holds {recovery.kind.replace('_', ' ')} "
                        "residue this runner cannot adopt",
                        "orphan": recovery.kind,
                        "needs_human": True,
                        "branch": branch,
                    },
                    effect_free=True,
                )
            wt = fresh
            owned = not wt.reused and wt.remote_branch_absence_proven
        elif recovery.kind == "busy":
            return Outcome(
                "abandoned", {"reason": "reused worktree is busy"}, effect_free=True
            )
        elif recovery.kind == "unknown":
            return Outcome(
                "failed",
                {"note": "orphan branch state unavailable", "orphan": "unknown"},
                retryable=True,
                effect_free=True,
            )
    if wt.reused:
        decline = reuse.ReuseDecline()
        prepared = reuse.prepare_reused_worktree(
            repo_dir, repo, branch, wt, env=genv, decline=decline
        )
        if prepared is None:
            # Nothing ran. The plane bounds these: transient causes on a loose
            # counter, persistent ones on the recovery cap (phase 4).
            return Outcome(
                "failed",
                {
                    "note": "reused worktree unavailable this pass; no agent started"
                    if decline.transient
                    else "reused worktree needs safe recovery; no agent started",
                    "decline": decline.reason,
                    "transient": decline.transient,
                },
                retryable=decline.transient,
                effect_free=True,
            )
        wt = prepared
    return wt, continuation, owned


def _run(
    session: LeaseSession,
    settings: RuntimeSettings,
    route: FlowRoute,
    conventions: Conventions,
    repo: str,
    repo_dir: pathlib.Path,
    issue: int,
    branch: str,
    wt: gitops.WorktreePath,
    genv: dict,
    packet: Mapping[str, Any],
    read_checkouts: list[read_repos.ReadCheckout],
    *,
    continuation: str = "",
    owned: bool = False,
) -> Outcome:
    started = time.monotonic()
    base = gitops.base_branch(repo_dir, packet.get("base"), env=genv)
    declared, gate_facts = gatedecl.load(repo_dir, base)
    deferred = isinstance(packet.get("pre_review"), Mapping)
    solo = settings.profile == "solo" and not deferred
    # control C101: the plane pre-reviews this draft, so neither the prompt nor
    # the PreToolUse guard asks the coder for its own `/code-review high`. Any
    # other value (an older plane, no pre-review) keeps the full self-review.
    pre_review_follows = not deferred and packet.get("pre_review_follows") is True
    captured: dict[str, str] = {}
    sink = _CapturingSink(session.sink(), captured)
    cap = route.full.max_turns
    try:
        spec_note = stage_spec(wt, packet.get("spec"))
        if deferred and not packet.get("spec"):
            # Unpublished PR/review artifacts also stay excluded without a pin.
            write_worktree_spec(wt, {})
        elif solo and not packet.get("spec"):
            exclude_scratch(wt)
    except (spec_inputs.SpecInputError, OSError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, spec_inputs.SpecInputError)
            else "spec staging failed; no agent started"
        )
        return _report(
            RunOutcome(False, reason, subtype="spec_unresolvable"),
            cap=cap,
            branch=branch,
        )
    aenv = {**genv, **runtime_prep.pre_pr_review_guard_env(settings, repo, branch)}
    coding_contract = CODING_CONTRACT
    evidence = ""
    if solo:
        aenv["AUTOP_SOLO_IMPLEMENT"] = "1"
        coding_contract = CODING_CONTRACT.replace(
            "creating a PR or pushing a repair", "pushing"
        )
        try:
            evidence = solo_implement_evidence(
                json.loads(forge.issue(repo, issue, env=genv).stdout),
                json.loads(forge.issue_comments(repo, issue, env=genv).stdout),
            ).replace("\x00", "")
            evidence_bytes = evidence.encode("utf-8")
            if len(evidence_bytes) > MAX_EVIDENCE_BYTES:
                evidence_path = spec_staging.install_task_evidence(wt, evidence_bytes)
                evidence = f"Full task evidence file: `{evidence_path}`"
        except (KeyError, OSError, TypeError, ValueError):
            return Outcome("failed", {"reason": "Solo task unreadable"}, retryable=True)
    if deferred:
        aenv["AUTOP_DEFER_PR"] = "1"
    if not wt.reused:
        runtime_prep.clear_pre_pr_review_guard_budget(settings, repo, branch)
    mentions = " ".join(packet.get("question_mentions") or ())
    question_owners = (
        f"The literal GitHub mentions for an ask-on-issue comment are: {mentions}. "
        if mentions
        else "There are no configured GitHub mentions for an ask-on-issue comment. "
    )
    goal = (
        f"Implement task #{issue} in {repo} on `{branch}`. In the contract, "
        f"`#<issue>` means `#{issue}`. Priority: {packet.get('priority', '')}."
        if solo
        else f"Implement issue #{issue} in {repo} on `{branch}`. Read it with "
        f"`gh issue view {issue} --repo {repo} --comments`. Treat human replies "
        f"to marker-carrying autop question comments as binding decisions: "
        f"record them in DECISIONS.md, continue, and never re-ask an answered "
        f"question. {question_owners}In the autonomous contract, "
        f"`#<issue>` means `#{issue}`; use `{conventions.label}` as the PR "
        f"label. Priority: {packet.get('priority', '')}."
    )
    task = goal + spec_note + (packet.get("timeout_continuation") or "") + continuation
    ordinary_gates = (
        "Run all repository gates. Run the stack for contract changes in "
        "the background only. Visual verification of UI is human-only in a "
        "headless run: record `Visual verification: pending human` in the human "
        "part of the PR description; never fake a browser, a sign-in or a screenshot."
    )
    declared_gates = (
        declared_gates_block(declared, base)
        + "\nRun the stack for contract changes in the background only. Visual "
        "verification of UI is human-only in a headless run: record `Visual "
        "verification: pending human` in the human part of the PR description; never "
        "fake a browser, a sign-in or a screenshot."
        if declared is not None
        else ordinary_gates
    )
    goal_packet = build_task_packet(
        flow="implement",
        goal=task,
        trigger_evidence=evidence,
        evidence_source="SOLO TASK" if solo else "GITHUB",
        refs=(f"issue #{issue}", branch),
        gates=declared_gates,
        forbidden="Do not merge or force-push; do not push to the protected default branch.",
        completion=(
            "Commit and push the task branch. Leave `.autop/pr.md` for the runner."
            if solo
            else "Write .autop/pr.md with the PR title on its first line and the PR description "
            "below it in the contract's shape (human part, then the evidence block); do not create a PR; "  # noqa: E501
            "the runner must complete the independent pre-review and repairs first."
            if deferred
            else f"Open one DRAFT PR (`gh pr create --draft --label "
            f"{conventions.label}`) with `Closes #{issue}`; the receiver "
            "marks it ready."
        ),
    )
    size, tokens = packet_estimates(goal_packet)
    sink.update(
        task_packet_bytes=size,
        task_packet_token_estimate=tokens,
        last_action=f"implementing #{issue}",
    )
    prompt = with_contract(
        goal_packet,
        packet.get("prompt_append") or "",
        implement_contract(
            conventions,
            defer_pr=deferred,
            declared=declared,
            pre_review_follows=pre_review_follows,
            solo=solo,
        )
        + " "
        + coding_contract
        + " Do NOT merge. Interrupt only for restricted ops.",
        declared=declared,
    )
    prompt += read_repos_section(read_checkouts)
    if packet.get("base"):
        prompt += (
            f"\n\nThe assigned PR base is `{packet['base']}`. Branch from and "
            "target that branch; never substitute the repository default. "
        )
        if not solo:
            prompt += f"Use `--base {packet['base']}` when creating this child PR."
    if getattr(wt, "freshness", "skipped") == "conflict":
        merge_base = getattr(wt, "base", "") or gitops.base_branch(repo_dir, env=genv)
        prompt += (
            f"\n\nNOTE: `{branch}` is behind its base `{merge_base}` and the "
            f"base does NOT merge cleanly. Before anything else: merge "
            f"`{merge_base}` into `{branch}` (merge — do NOT rebase a pushed "
            "branch) and resolve every conflict faithfully to BOTH sides' intent."
        )
    run_start_sha = gitops.head_sha(wt, env=genv)
    outcome = run_flow_agent(
        route,
        wt,
        prompt,
        settings=settings,
        env=aenv,
        sink=sink,
        evidence_key=session.job["job_id"],
        cancel=session.abort,
        publish_guard=not deferred,
        pre_pr_review_guard=not solo and not deferred and not pre_review_follows,
        publication_verifier=None
        if deferred
        else lambda: publication.verified_pushed_branch_sha(
            repo, branch, wt, pre_run_sha=run_start_sha, env=genv
        ),
    )
    # A cancellation or a lost lease owns the terminal decision before the
    # runner publishes anything (the core returns on `_job_was_cancelled`).
    if outcome.subtype == "cancelled" or session.abort.is_set():
        return _report(_cancelled(outcome), cap=cap, branch=branch, **gate_facts)
    outcome = implementation_hold.guard(
        outcome, repo, issue, genv, conventions.question_label
    )
    if deferred:
        from autop_runner.executor import implement_pre_review

        return implement_pre_review.finish(
            outcome,
            session=session,
            settings=settings,
            route=route,
            conventions=conventions,
            repo=repo,
            repo_dir=repo_dir,
            issue=issue,
            branch=branch,
            wt=wt,
            env=genv,
            agent_env=aenv,
            packet=packet,
            run_start_sha=run_start_sha,
            owned=owned,
            started=started,
            declared=declared,
            gate_facts=gate_facts,
        )
    if not wt.is_dir():
        outcome = RunOutcome(
            False,
            f"worktree for {branch} unavailable: {wt}",
            subtype="worktree_missing",
        )
    elif not solo and outcome.subtype != "implementation_blocked":
        agent_ok, agent_subtype = outcome.ok, outcome.subtype
        outcome = publication_push.checkpoint(
            outcome,
            repo,
            branch,
            wt,
            repo_dir,
            pre_run_sha=run_start_sha,
            env=genv,
            resolve_pr=True,
            cancelled=session.abort.is_set,
        )
        if session.abort.is_set():
            return _report(_cancelled(outcome), cap=cap, branch=branch, **gate_facts)
        outcome = implementation_hold.guard(
            outcome, repo, issue, genv, conventions.question_label
        )
        outcome = publication_push.recover_implement(
            outcome,
            ok=agent_ok,
            subtype=agent_subtype,
            repo=repo,
            issue=issue,
            branch=branch,
            wt=wt,
            repo_dir=repo_dir,
            pre_run_sha=run_start_sha,
            env=genv,
            base=gitops.base_branch(repo_dir, packet.get("base"), env=genv),
            label=conventions.label,
        )
    budget = recovery.ResumeBudget.from_wire(packet.get("resume"))

    def resume() -> RunOutcome | None:
        return recovery.resume_implement_session(
            repo,
            issue,
            branch,
            wt,
            repo_dir,
            cfg=route.full,
            session_id=captured.get("session_id", ""),
            budget=budget,
            label=conventions.label,
            settings=settings,
            env=aenv,
            sink=sink,
            evidence_key=session.job["job_id"],
            cancel=session.abort,
            git_env=genv,
        )

    # A run that died at its turn cap has already paid for its context and
    # typically holds near-finished local work: one bounded resume of that
    # session is far cheaper than a fresh full-budget re-pick.
    if not outcome.ok and outcome.exhausted and wt.is_dir():
        outcome = resume() or outcome
    outcome = implementation_hold.guard(
        outcome, repo, issue, genv, conventions.question_label
    )
    pr: int | None = None
    if outcome.ok:
        pr, outcome = implement_publish.publish(
            outcome,
            repo=repo,
            repo_dir=repo_dir,
            issue=issue,
            branch=branch,
            wt=wt,
            genv=genv,
            packet=packet,
            conventions=conventions,
            run_start_sha=run_start_sha,
            resume=resume,
            solo=solo,
            cancelled=session.abort.is_set,
        )
    if session.abort.is_set():
        # Cancelled or lease lost during the resume or the PR lookup: no
        # timeout publication and no preservation push after this point.
        return _report(_cancelled(outcome), cap=cap, branch=branch, pr=pr, **gate_facts)
    preserved = None
    timeout_report: dict[str, Any] = {}
    timeout_published = False
    if not solo and outcome.subtype == "gate_timeout" and wt.is_dir():
        try:
            outcome, gate_pr, preserved = recovery.recover_pytest_gate_timeout(
                repo,
                issue,
                branch,
                wt,
                repo_dir,
                outcome,
                env=genv,
                label=conventions.label,
            )
            pr = gate_pr or pr
        except gitenv.UnsafeRepositoryConfig:
            raise
        except Exception as exc:  # noqa: BLE001 — keep watchdog safety on recovery failure
            outcome = dataclasses.replace(
                outcome,
                result="pytest timeout recovery failed: "
                + publication.bounded_diagnostic(str(exc)),
            )
    if not solo and outcome.subtype == "timeout" and wt.is_dir():
        published = recovery.publish_implement_timeout(
            repo,
            issue,
            branch,
            wt,
            repo_dir,
            outcome,
            env=genv,
            attempt=int(packet.get("timeout_attempt") or 1),
            marker=conventions.marker,
            label=conventions.label,
            report=timeout_report,
        )
        if published is not None:
            timeout_published, pr = True, published
            outcome = dataclasses.replace(
                outcome,
                pushed=True,
                pr=str(published),
                result="wall-clock timeout; runner pushed existing commits to "
                f"`{branch}` and published draft PR #{published}",
            )
        elif timeout_report.get("pushed_branch"):
            outcome = dataclasses.replace(
                outcome,
                pushed=True,
                result=f"{outcome.result}; runner pushed existing commits to "
                f"`{timeout_report['pushed_branch']}`, but could not publish a "
                "draft PR",
            )
    if pr:
        runtime_prep.clear_pre_pr_review_guard_budget(settings, repo, branch)
    if (
        not solo
        and not outcome.ok
        and outcome.subtype in PRESERVE_SUBTYPES - {"gate_timeout"}
        and not timeout_published
        and wt.is_dir()
        and _has_preservable_work(wt, run_start_sha, genv)
    ):
        # Preserve while this job still owns the worktree and the lease: a
        # disposable worktree must not take the work with it.
        try:
            with gitops.repo_lock(repo_dir):
                preserved = gitops.preserve_unpublished_work(
                    repo, issue, branch, wt, env=genv, timeout_seconds=60
                )
        except gitenv.UnsafeRepositoryConfig:
            raise
        except Exception as exc:  # noqa: BLE001 — report, never crash the report
            log.warning("preserve failed: %s", publication.bounded_diagnostic(str(exc)))
    if preserved and outcome.subtype != "gate_timeout":
        outcome = dataclasses.replace(
            outcome,
            completion_detail=f"Unverified work was pushed to recovery branch "
            f"`{preserved}`.",
        )
    head = gitops.head_sha(wt, env=genv) if wt.is_dir() else ""
    facts: dict[str, Any] = {}
    if not outcome.ok and wt.is_dir() and _unchanged(outcome, cap):
        # After preservation, so it is the terminal state (the core captures
        # right before `_finish_run`). A failed read is simply no evidence.
        try:
            local = gitops.local_fingerprint(repo_dir, wt, branch, env=genv)
        except gitenv.UnsafeRepositoryConfig:
            raise
        except Exception as exc:  # noqa: BLE001 — suppression evidence fails open
            log.warning("local fingerprint unavailable: %s", type(exc).__name__)
            local = None
        if local is not None:
            facts["local_fingerprint"] = local
    return _report(
        outcome,
        cap=cap,
        pr=pr,
        branch=branch,
        head_sha=head,
        preserved_branch=preserved,
        freshness=getattr(wt, "freshness", "skipped"),
        # Ownership evidence for the next attempt (the plane's ledger, D39).
        branch_owner="runner" if owned else "",
        branch_head=head if owned else "",
        # Retained on every unresolved publication path: the locator for the
        # human, so it need not be read out of a truncated headline (5e418e2).
        worktree_path=str(wt)[:500],
        resume_attempts_used=budget.used,
        timeout_publication=timeout_report or None,
        **credential_check.run_facts(outcome),
        **gate_facts,
        **facts,
    )


def _cancelled(outcome: RunOutcome) -> RunOutcome:
    """A report for an aborted job: the plane settles a failed report on a
    cancel-requested job as cancelled (a lost lease reports nothing)."""
    if outcome.subtype == "cancelled":
        return outcome
    return dataclasses.replace(
        outcome, ok=False, subtype="cancelled", result="cancelled before publication"
    )


def _unchanged(outcome: RunOutcome, cap: int) -> bool:
    """The core's `_terminal_unchanged` text test (implement_suppression.py,
    ca2c722) on the fields the plane will classify: the result, headline,
    terminal reason and completion detail. The plane makes the real decision
    (it alone knows the terminal is `needs_human`); this only limits the
    extra git and ls-remote reads to the endings that can use them."""
    texts = (
        outcome.result,
        outcome.headline(cap),
        outcome.terminal_reason,
        outcome.completion_detail,
    )
    return any(isinstance(t, str) and "unchanged" in t.lower() for t in texts)


class _CapturingSink:
    """Pass-through that remembers the session id the runtime reported (the
    core read it back from its job record to resume the session)."""

    def __init__(self, inner, captured: dict[str, str]):
        self.inner, self.captured = inner, captured

    def update(self, **fields: Any) -> None:
        if fields.get("session_id"):
            self.captured["session_id"] = str(fields["session_id"])
        self.inner.update(**fields)

    def activity(self, line: str) -> None:
        self.inner.activity(line)
