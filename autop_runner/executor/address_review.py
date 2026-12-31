"""`address_review`, runner side: revise an open PR for reviewer feedback.

Ported from dispatcher.py @48839d0 `address_review` (11635) from the review
worktree onward, with the terminal-message half of
`_with_review_failure_diagnostics` (10894) and `_review_failure_identity`
(10932), brought to the core's 829afa7 end state:

* Typed worktree preflight with one repair + retry: 0272b4b (#397), e36f1fc
  (#402). Completion-miss evidence (`_with_review_completion_presence`,
  `_ensure_completion_missing_dump`): f429aeb (#412), whose widening to
  "turns <= 2 OR unknown event" was narrowed back by 2e83b2d / a7d0b2e.
* Start failures (`_is_unknown_one_turn_stream`, `_is_agent_start_failed`,
  `_agent_start_failed_outcome`): ae8fb3d (#431) / 2e83b2d (#438) renamed the
  @48839d0 `agent_fast_exit`; a7d0b2e (#470) also checks at the completion
  point (a clean unknown stream whose effect is missing), adds
  `first_stream_event` and fails closed when the evidence lookup failed. One
  fresh session, no attempt consumed — the refund is the plane's.
* Coder mentions in a review body or an inline diff comment (f10f526 #415):
  the task names that surface and its anchor (`review_task`, which holds the
  task text); the Focus section of the plane-built context carries the hunk.
* Completion effects (2b3bc73 #508) and the one resumed Claude turn naming a
  known missing effect, else a plane-posted marker reply and `needs-human`
  with the feedback unconsumed (66ffb7a #501): `review_completion`.

Split (D37). The plane decided before dispatch: the feedback reservation and
consumed-review check, `bot_round_needs_no_run` (no BLOCKING finding, or the
plane's own policy hold), the retry gate and attempt caps, which feedback is
forwarded (a bot round's BLOCKING lines unless the format drifted), the
handled-trigger suppression of a redelivered comment, and — for a coder
mention — the mention context. It does afterwards, from this outcome (phase
4): reactions, statuses on the exact SHAs reported here, consuming the
review, recording a verified no-change reply id, retry-progress records,
refunds, escalations and every comment (D31).

The runner owns everything that needs the clone: the review worktree (reset
to the fetched branch, freshened against the PR's real base), the head check
that stops a stale worker, the agent run with its one fresh session on a
verified start failure, the one resumed turn, publication proof,
incomplete-review preservation, the worktree teardown, and the completion
check.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import Any

from autop_runner.config import RunnerConfig
from autop_runner.executor import (
    credential_check,
    gatedecl,
    gitops,
    provider_auth,
    publication,
    publication_push,
    read_repos,
    spec_inputs,
)
from autop_runner.executor import review_completion as rc
from autop_runner.executor import review_preflight as rp
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.flowkit import (
    busy_is_abandon,
    clone_for,
    conflict_note,
    spec_refusal,
    stage_packet_spec,
)
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import (
    Conventions,
    declared_gates_block,
    read_repos_section,
    task_packet,
    with_contract,
)
from autop_runner.executor.review_diff import pr_head_sha
from autop_runner.executor.review_task import build_task, solo_conversation
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.runtime_prep import dump_run
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import LeaseSession, Outcome

log = logging.getLogger("autop.runner.address_review")


START_FAILURE_RETRIES = 1  # the core's `_ADDRESS_REVIEW_START_FAILURE_RETRIES`


def is_unknown_one_turn_stream(outcome: RunOutcome) -> bool:
    """A clean child with no usable stream identity after zero or one turn
    and nothing published (a7d0b2e `_is_unknown_one_turn_stream`)."""
    return (
        outcome.returncode == 0
        and not outcome.pushed
        and not outcome.pushed_sha
        and type(outcome.turns) is int
        and 0 <= outcome.turns <= 1
        and isinstance(outcome.last_event_type, str)
        and outcome.last_event_type in {"", "unknown"}
    )


def is_agent_start_failed(outcome: RunOutcome) -> bool:
    """Whether one session failed before doing usable work. A clean exit
    alone is insufficient: a published head or another failure type could
    make a retry in the same job duplicate work. Only an unknown stream after
    zero or one turn qualifies (a7d0b2e); named-event and multi-turn
    completion misses may have done review work, so they stay on the ordinary
    charged retry path."""
    return (
        not outcome.ok
        and outcome.subtype == "completion_missing"
        and is_unknown_one_turn_stream(outcome)
    )


def _start_failure_component(value, fallback: str, limit: int) -> str:
    text = " ".join(str(value or fallback).split())
    return re.sub(r"[^A-Za-z0-9_./:@+\-]", "_", text)[:limit] or fallback


def start_failure_diagnostics(
    outcome: RunOutcome, route: FlowRoute, feedback: str, wt, attempts: list
) -> str:
    """Bounded, content-free context for the hand-off (a7d0b2e adds the first
    stream event's label; the runtime already redacted it)."""
    last = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
    cfg = route.full
    body_bytes = min(len(feedback.encode("utf-8", errors="replace")), 999_999_999)
    first = _start_failure_component(outcome.first_event_type, "unknown", 80)
    return (
        f"runtime={_start_failure_component(last.get('runtime') or cfg.provider, 'unknown', 32)}; "
        f"model={_start_failure_component(last.get('model') or cfg.model, 'default', 48)}; "
        f"profile={_start_failure_component(last.get('profile') or cfg.profile, 'default', 48)}; "
        f"first_stream_event={first}; "
        f"review_body_bytes={body_bytes}; "
        f"worktree={_start_failure_component(wt, 'unknown', 160)}"
    )[:400]


def agent_start_failed_outcome(
    outcome: RunOutcome, route: FlowRoute, feedback: str, wt, attempts: list
) -> RunOutcome:
    """The second verified start failure, as a terminal outcome."""
    detail = start_failure_diagnostics(outcome, route, feedback, wt, attempts)
    return dataclasses.replace(
        outcome,
        result=f"agent_start_failed: {detail}",
        subtype="agent_start_failed",
        completion_detail=detail,
    )


def failure_identity(outcome: RunOutcome) -> str:
    """The stable retry identity for an address-review failure (the plane's
    no-progress gate compares these)."""
    if outcome.subtype == "unpublished_work":
        expected = publication.publication_sha(outcome.publication_expected_sha)
        if not expected:
            return "unpublished_work_unknown_commit"
        return f"unpublished_work:{outcome.publication_branch}:{expected}"
    if (
        outcome.subtype == "completion_missing"
        and outcome.returncode == 0
        and type(outcome.turns) is int
        and 0 <= outcome.turns <= 1
    ):
        return "completion_missing_immediate_clean_exit"
    return outcome.subtype or "agent_failure"


def with_completion_presence(
    outcome: RunOutcome,
    wt,
    repo_dir: pathlib.Path,
    branch: str,
    *,
    env: dict | None = None,
) -> RunOutcome:
    """Attach read-only checkout/ref presence to a real completion miss
    (f429aeb `_with_review_completion_presence`): `show-ref` exit 1 proves an
    absent local branch; any other failure stays None ("unknown")."""
    try:
        worktree_exists = pathlib.Path(wt).exists()
    except (TypeError, OSError):
        worktree_exists = False
    branch_exists = None
    if repo_dir.exists() and isinstance(branch, str) and branch:
        try:
            ref = gitops.sh(
                ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                cwd=str(repo_dir),
                env=env,
            )
        except OSError as exc:
            log.warning("address_review: branch presence probe failed: %r", exc)
        else:
            if ref.returncode in (0, 1):
                branch_exists = ref.returncode == 0
            else:
                log.warning(
                    "address_review: branch presence probe failed: "
                    "git show-ref exited %s",
                    ref.returncode,
                )
    return dataclasses.replace(
        outcome,
        review_worktree_exists=worktree_exists,
        review_branch_exists=branch_exists,
    )


def ensure_completion_missing_dump(
    outcome: RunOutcome, cwd, settings: RuntimeSettings
) -> RunOutcome:
    """Give a semantic completion miss the local run-log pointer a
    runtime-originated one already has (f429aeb). The runtime reported
    success, so no failed-run log exists; only the bounded tails are left,
    and the log says so by its argv. The log stays on this machine; only its
    basename is reported."""
    if outcome.subtype != "completion_missing" or outcome.dump:
        return outcome
    try:
        path = dump_run(
            settings,
            pathlib.Path(cwd),
            subprocess.CompletedProcess(
                args=("review-completion-verification",),
                returncode=outcome.returncode,
                stdout=outcome.stdout_tail or outcome.result,
                stderr=outcome.stderr_tail,
            ),
        )
    except OSError as exc:
        # Evidence must never turn a classified miss into an escaped crash.
        log.warning("address_review: completion-missing log write failed: %r", exc)
        return outcome
    return dataclasses.replace(outcome, dump=path.name)


def make_address_review_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    @busy_is_abandon
    def execute(session: LeaseSession) -> Outcome:
        repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        packet = session.packet
        branch = str(packet["branch"])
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
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            return _run(session, settings, repo, repo_dir, genv, reads)

    return execute


def _run(session, settings, repo, repo_dir, genv, read_checkouts) -> Outcome:
    packet = session.packet
    pr, branch = int(packet["pr"]), str(packet["branch"])
    feedback = str(packet.get("feedback") or "")
    route = FlowRoute.from_wire(packet["route"])
    cap = route.full.max_turns
    c = Conventions.from_wire(packet.get("conventions"))
    coder_bot = str((packet.get("bots") or {}).get("coder") or rw.CODER_BOT)
    key = session.job["job_id"]
    sink = session.sink()
    # 0272b4b / e36f1fc: a missing or unreadable checkout gets one locked
    # `git worktree repair` and one more resolve/reset before it can fail.
    wt, failure = rp.prepare_with_recovery(repo_dir, branch, key, env=genv)
    if failure is None:
        wt = rw.freshen_for_job(wt, repo_dir, repo=repo, pr=pr, env=genv)
    # `freshen_for_job` captured the checked-out PR revision before it could add
    # a local base merge. If another actor pushed meanwhile, this stale worker
    # must neither post pending nor authorize the unrelated newer commit.
    sha = pr_head_sha(repo, pr, env=genv)
    source_sha = getattr(wt, "source_sha", "") if failure is None else ""
    if failure is None and source_sha and sha != source_sha:
        return Outcome(
            "failed",
            {"note": "PR head changed before revision startup", "sha": sha},
            retryable=True,
            effect_free=True,
        )
    sink.update(
        sha=sha,
        last_action=(
            f"mention by @{packet.get('mention_author')}"
            if packet.get("source") == "mention"
            else "addressing review"
        ),
    )
    if failure is not None:
        return _preflight_failure(failure, cap, sha)
    try:
        spec_note = stage_packet_spec(wt, packet)
    except (spec_inputs.SpecInputError, OSError) as exc:
        return spec_refusal(exc, cap=cap, sha=sha)
    base = getattr(wt, "base", "") or rw.pr_base(repo, pr, env=genv)
    declared, gate_facts = gatedecl.load(repo_dir, base) if base else (None, {})
    solo = settings.profile == "solo"
    task = build_task(packet, repo, c, solo=solo)
    state = packet.get("state") or ""
    trigger = packet.get("trigger_comment_id")
    # Spec 301: a formal review body binds its no-change reply to the review.
    review_id = packet.get("review_id")
    contract = rc.completion_contract(
        branch, trigger, c, review_id=review_id, solo=solo
    )
    prompt = with_contract(
        task_packet(
            sink,
            flow="address_review",
            goal=task,
            trigger_evidence=feedback,
            refs=(f"PR #{pr}", branch),
            gates=(
                declared_gates_block(declared, base)
                if declared is not None
                else "Run applicable repository gates before pushing."
            ),
            exceptions=(f"review state: {state}" if state else "") or "none",
            completion=(
                f"Push a verified change to `{branch}`, or write the strict marked "
                f"NO_CHANGE declaration to `{rc.REPLY_FILE}`."
                if solo
                else f"Push a verified change to `{branch}`, or post the strict marked "
                "NO_CHANGE declaration with its reason."
            ),
            fallback=f"{task}\n\nReviewer feedback:\n{feedback}",
        ),
        packet.get("prompt_append") or "",
        declared=declared,
    )
    prompt += read_repos_section(read_checkouts)
    if packet.get("source") == "mention" and packet.get("mention_context"):
        prompt += "\n\n" + str(packet["mention_context"])
    if solo:
        prompt += solo_conversation(repo, pr, genv)
    prompt += spec_note + conflict_note(wt, repo_dir, branch, genv)
    # Exit zero is only a runtime fact: snapshot every coder reply (and, when
    # readable, every inline one) before the run so an old — or old and
    # edited — reply cannot count as this round's completion.
    completion_before = rw.coder_reply_snapshot(repo, pr, env=genv, coder_bot=coder_bot)
    thread_before = rc.thread_reply_snapshot(repo, pr, env=genv, coder_bot=coder_bot)
    run_start_sha = getattr(wt, "freshened_sha", "") or sha
    agent_terminal_message = ""
    attempts: list = []
    captured: dict[str, str] = {}
    effects: list[rc.CompletionEffect] = []
    completion_error: str | None = ""
    observed = False
    start_failure_retries = 0
    continuation_attempted = continuation_pending = continuation_failed = False
    instruction = ""

    class _Sink:
        """Pass-through that remembers the provider attempts and the session
        the runtime reported (the core read both back from its job record:
        the start-failure diagnostics and the resumable route)."""

        def update(self, **fields: Any) -> None:
            if isinstance(fields.get("provider_attempts"), list):
                attempts[:] = fields["provider_attempts"]
            for name in ("session_id", "final_provider", "final_backend"):
                if isinstance(fields.get(name), str) and (
                    fields[name] or name == "final_backend"
                ):
                    captured[name] = fields[name]
            sink.update(**fields)

        def activity(self, line: str) -> None:
            sink.activity(line)

    def check() -> str | None:
        if completion_before is None:
            return rc.COULD_NOT_QUERY
        return rc.completion_error(
            repo,
            pr,
            gitops.head_sha(wt, env=genv),
            completion_before,
            env=genv,
            agent_baseline=getattr(wt, "freshened_sha", ""),
            forwarded_feedback=feedback,
            trigger_comment_id=trigger,
            review_id=review_id,
            thread_before=thread_before,
            effects=effects,
            coder_bot=coder_bot,
            conventions=c,
        )

    def missing(outcome: RunOutcome, error: str) -> RunOutcome:
        # Keep the runtime evidence (exit, turns, events, a real push) intact.
        return with_completion_presence(
            dataclasses.replace(
                outcome,
                ok=False,
                result=f"completion not observed: {error}",
                subtype="completion_missing",
                completion_detail=(
                    "review completion effects missing: "
                    + " ".join(str(error).split())[:240]
                ),
            ),
            wt,
            repo_dir,
            branch,
            env=genv,
        )

    def observed_success(outcome: RunOutcome) -> RunOutcome:
        return dataclasses.replace(
            outcome,
            ok=True,
            result="review completion observed",
            subtype="success",
            completion_detail="",
        )

    # Always rebound by the first run: a continuation only follows a run.
    outcome = RunOutcome(False, "address_review did not start")
    with gitops.busy(wt):
        while True:
            reply_ready = solo and rc.clear_solo_reply(wt)
            if continuation_pending:
                continuation_pending = False
                resumed = rc.resume_continuation(
                    rc.continuation_config(route, attempts, captured),
                    captured.get("session_id"),
                    wt,
                    rc.continuation_prompt(instruction, contract),
                    repo=repo,
                    pr=pr,
                    branch=branch,
                    settings=settings,
                    env=genv,
                    sink=_Sink(),
                    evidence_key=key,
                    cancel=session.abort,
                )
                if resumed is None:
                    # 66ffb7a: a fresh child is never a continuation. The
                    # terminal hand-off explains the unresolved feedback.
                    outcome = dataclasses.replace(
                        outcome,
                        ok=False,
                        result=(
                            "completion continuation unavailable: selected "
                            "runtime cannot resume"
                        ),
                        subtype="completion_missing",
                        completion_detail=(
                            "review completion continuation unavailable: "
                            "selected runtime cannot resume"
                        ),
                    )
                    continuation_failed = True
                    break
                outcome = resumed
            else:
                outcome = run_flow_agent(
                    route,
                    wt,
                    prompt,
                    settings=settings,
                    env=genv,
                    sink=_Sink(),
                    evidence_key=key,
                    cancel=session.abort,
                    pushed_sha_resolver=lambda: rw.verified_pushed_pr_sha(
                        repo, pr, wt, env=genv
                    ),
                    publication_verifier=lambda: publication.verified_pushed_branch_sha(
                        repo, branch, wt, pre_run_sha=run_start_sha, env=genv
                    ),
                )
            agent_terminal_message = outcome.result
            # The runner pushes a changed repair itself and proves it
            # (b4c1b5d); never for a cancelled run or an aborted job. A
            # reported push that left the head unchanged is proven too, so a
            # refused credential there is `credential_invalid` (ae8fb3d), not
            # a misleading completion miss.
            outcome = publication_push.checkpoint(
                outcome,
                repo,
                branch,
                wt,
                repo_dir,
                pre_run_sha=run_start_sha,
                env=genv,
                pr=pr,
                cancelled=session.abort.is_set,
            )
            if outcome.subtype in credential_check.CREDENTIAL_SUBTYPES:
                # 0471f06 / fb0ed26: the proof could not authenticate. Keep the
                # review replayable and its local work in place; a
                # preservation push would present the same credential.
                break
            outcome = rw.incomplete_review_outcome(
                outcome, wt, repo_dir, env=genv, branch=branch
            )
            # Autop: nothing is pushed for an aborted job, preservation
            # included (the core keys this on the `cancelled` subtype only).
            if not session.abort.is_set():
                outcome = rw.preserve_incomplete_review_work(
                    outcome, repo, pr, branch, wt, repo_dir, env=genv
                )
            if outcome.subtype == "cancelled" or session.abort.is_set():
                break
            if (
                reply_ready
                and (
                    outcome.ok
                    or outcome.exhausted
                    or outcome.subtype == "completion_missing"
                )
                and completion_before is not None
                and completion_before[0] == sha
                and run_start_sha
                and gitops.head_sha(wt, env=genv) == run_start_sha
            ):
                rc.post_solo_reply(
                    wt,
                    repo,
                    pr,
                    genv,
                    sha,
                    rc.no_change_opening(c, trigger, review_id),
                    cancelled=session.abort.is_set,
                )
            if (
                not continuation_attempted
                and outcome.ok
                and outcome.returncode == 0
                and not is_unknown_one_turn_stream(outcome)
                and completion_before is not None
            ):
                # 66ffb7a: a clean result with a known missing effect keeps
                # the claim and the busy worktree while Claude gets exactly
                # one same-session turn to finish it.
                head = gitops.head_sha(wt, env=genv)
                completion_error = check()
                observed = True
                instruction = (
                    rc.continuation_instruction(
                        completion_error,
                        unchanged_head=head == completion_before[0],
                        solo=solo,
                    )
                    if completion_error
                    else ""
                )
                if instruction:
                    continuation_attempted = continuation_pending = True
                    observed = False
                    sink.update(
                        last_action=(
                            "review completion missing — one-turn same-session "
                            "continuation"
                        )
                    )
                    continue
            semantic_start_failure = False
            evidence_available = False
            if (
                outcome.ok
                and is_unknown_one_turn_stream(outcome)
                and completion_before is not None
            ):
                # a7d0b2e: an endpoint-compatible runtime can report a clean
                # answer while its stream is unrecognised. Only the GitHub
                # effect check tells that launch/parse fault from a genuine
                # reply-only completion.
                completion_error = check()
                if completion_error:
                    evidence_available = completion_error != rc.COULD_NOT_QUERY
                    semantic_start_failure = True
                    outcome = missing(outcome, completion_error)
            if (
                not semantic_start_failure
                and not outcome.ok
                and outcome.subtype == "completion_missing"
            ):
                # A provider can omit its terminal result after the agent has
                # already landed its effect: observe it before calling the
                # empty stream a start failure and running a duplicate round.
                completion_error = check()
                if completion_error is None:
                    outcome = observed_success(outcome)
                else:
                    # a7d0b2e: an unreadable effect cannot prove a launch
                    # fault, so it never earns the refunded fresh session.
                    evidence_available = completion_error != rc.COULD_NOT_QUERY
                    outcome = with_completion_presence(
                        outcome, wt, repo_dir, branch, env=genv
                    )
            if continuation_attempted and not outcome.ok:
                # The resumed turn is the whole bounded recovery; it can land
                # its one effect and still report exhaustion. Re-check before
                # handing off; never fall into the fresh-session retry.
                completion_error = check()
                observed = True
                if completion_error is None:
                    outcome = observed_success(outcome)
                elif outcome.subtype == provider_auth.FAULT:
                    # spec 029 FR-011: a refused login is not a failed
                    # continuation; the feedback waits for a working login.
                    break
                else:
                    continuation_failed = True
                    break
            if not (is_agent_start_failed(outcome) and evidence_available):
                break
            if start_failure_retries >= START_FAILURE_RETRIES:
                outcome = agent_start_failed_outcome(
                    outcome, route, feedback, wt, attempts
                )
                break
            start_failure_retries += 1
            # One new child process in the same lease: a session-start fault is
            # independent of reviewability and must not burn a review attempt
            # (the plane refunds the charge when the second one fails too).
            sink.update(last_action="agent_start_failed — starting one fresh session")
            log.info(
                "%s: agent_start_failed (%s) — retrying once with a fresh session",
                key,
                start_failure_diagnostics(outcome, route, feedback, wt, attempts),
            )
        # Never turn a failed preservation into silent data loss: keep the local
        # evidence for the human when an incomplete round could not be pushed
        # (to the PR, or to its R029 `attempt-preserve/` ref).
        if (
            outcome.subtype != "incomplete_review"
            or outcome.pushed
            or outcome.preserved_ref
        ) and outcome.subtype not in credential_check.CREDENTIAL_SUBTYPES:
            teardown = rw.reset_review_worktree(wt, repo_dir, branch, key, env=genv)
            if teardown is not None:
                log.warning(
                    "%s: review worktree teardown failed — %s",
                    key,
                    rp.failure_detail(teardown),
                )
    if outcome.subtype == "cancelled" or session.abort.is_set():
        return _report(outcome, cap, sha=sha, cancelled=True, **gate_facts)
    completion: dict[str, str] = {}
    if outcome.ok:
        # Feedback is consumed only after GitHub shows one verified effect.
        if not observed:
            completion_error = check()
        if completion_error is None:
            effect = effects[-1] if effects else None
            if effect is not None:
                # The plane records a reply id against the trigger comment so
                # a redelivery cannot buy another round (ae8fb3d / 2b3bc73).
                completion = {"effect": effect.kind, "reply_id": effect.reply_id}
        else:
            outcome = missing(outcome, str(completion_error))
            if continuation_attempted:
                continuation_failed = True
    if not outcome.ok and outcome.subtype == "completion_missing":
        # f429aeb: a real miss (runtime- or effect-detected) records where the
        # checkout and local branch stand, and a local run log to read.
        outcome = with_completion_presence(outcome, wt, repo_dir, branch, env=genv)
        outcome = ensure_completion_missing_dump(outcome, wt, settings)
    if not outcome.ok:
        outcome = dataclasses.replace(
            outcome,
            agent_terminal_message=" ".join(str(agent_terminal_message).split())[
                :1_000
            ],
        )
    start_failed = outcome.subtype == "agent_start_failed"
    handoff = continuation_failed and not outcome.ok
    return _report(
        outcome,
        cap,
        sha=sha,
        pushed=outcome.pushed,
        pushed_sha=outcome.pushed_sha,
        consumed=outcome.ok,
        start_failure_retries=start_failure_retries,
        failure_identity="" if outcome.ok else failure_identity(outcome),
        needs_human=start_failed or handoff,
        escalation=_escalation(
            outcome, cap, start_failed=start_failed, handoff=handoff
        ),
        # 66ffb7a: the plane posts the one marker reply (D31); the feedback
        # stays unconsumed.
        **({"completion_handoff": True} if handoff else {}),
        **({"completion": completion} if completion else {}),
        **gate_facts,
        **credential_check.run_facts(outcome),
        failure_kind=(
            None
            if outcome.ok
            else "max turns"
            if outcome.exhausted
            else "timeout"
            if outcome.subtype == "timeout"
            else "agent error"
        ),
    )


def _escalation(
    outcome: RunOutcome, cap: int, *, start_failed: bool, handoff: bool
) -> dict[str, str] | None:
    if start_failed:
        return {
            "policy_id": "review-response-agent-start-failed",
            "reason": "Autop started two sessions that exited before meaningful "
            "review work. No review attempt was consumed. Last failure: "
            + outcome.headline(cap),
        }
    if handoff:
        return {
            "policy_id": "review-response-completion-continuation-failed",
            "reason": "Autop could not observe the required revision or marked "
            "no-change reply after one bounded same-session continuation.",
        }
    return None


_PREFLIGHT_RESULTS = {
    rp.WORKTREE_DIRTY: "address_review refused: verified dirty review worktree",
    rp.FOREIGN: "address_review deferred: review worktree belongs to another branch",
    rp.WORKTREE_MISSING: "address_review deferred: review worktree is missing",
    rp.WORKTREE_PROBE_FAILED: "address_review deferred: review worktree probe failed",
    rp.BASE_CHECKOUT: "address_review refused: the PR head is the base clone's branch",
}
_PREFLIGHT_DETAILS = {
    rp.WORKTREE_DIRTY: "worktree_dirty: review worktree dirty before run: ",
    rp.FOREIGN: "review worktree belongs to another branch before run: ",
    rp.WORKTREE_MISSING: "worktree_missing: review worktree missing before run: ",
    rp.WORKTREE_PROBE_FAILED: (
        "worktree_probe_failed: review worktree probe failed before run: "
    ),
    rp.BASE_CHECKOUT: "base_checkout: review worktree unavailable before run: ",
}
# The wire subtype per kind. `base_checkout` travels as `worktree_probe_failed`,
# a subtype the plane already replays as a charged attempt and whose headline
# carries the detail, so the wire vocabulary (and protocol range) is unchanged.
_PREFLIGHT_SUBTYPES = {
    rp.FOREIGN: "review_worktree_foreign",
    rp.BASE_CHECKOUT: rp.WORKTREE_PROBE_FAILED,
}


def _preflight_failure(failure: rp.PreflightFailure, cap: int, sha: str) -> Outcome:
    """The core's typed preflight refusal (e36f1fc). Only verified porcelain
    residue hands the PR to a human; a missing, unreadable or foreign checkout
    is a charged failed attempt the plane replays (no retry-progress record,
    no failure notice), bounded by the round cap."""
    kind = (
        failure.kind if failure.kind in _PREFLIGHT_RESULTS else rp.WORKTREE_PROBE_FAILED
    )
    outcome = RunOutcome(
        False,
        _PREFLIGHT_RESULTS[kind],
        subtype=_PREFLIGHT_SUBTYPES.get(kind, kind),
        completion_detail=_PREFLIGHT_DETAILS[kind] + failure.detail,
    )
    if kind != rp.WORKTREE_DIRTY:
        return _report(outcome, cap, sha=sha)
    return _report(
        outcome,
        cap,
        sha=sha,
        needs_human=True,
        escalation={
            "policy_id": "review-response-dirty-worktree",
            "reason": "Autop refused to reuse verified review worktree residue. "
            + outcome.headline(cap),
        },
    )


def _report(outcome: RunOutcome, cap: int, **facts: Any) -> Outcome:
    detail = {
        "run": outcome.to_wire(cap=cap),
        "status": {
            "context": "address_review",
            "state": "success" if outcome.ok else "failure",
            "description": "addressed"
            if outcome.ok
            else ((outcome.result or "")[:120] or "no change"),
        },
        "reaction": "hooray" if outcome.ok else "confused",
        **facts,
    }
    return Outcome("succeeded" if outcome.ok else "failed", detail)
