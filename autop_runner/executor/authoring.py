"""`authoring_turn`: one turn of the console's issue-authoring chat (spec 042 US6).

New in the runner (no core counterpart); built on `implement.py`'s
broker/worktree pattern and `retro.py`'s one correction turn:

* The turn runs in a worktree of the control repository's prepared clone on
  `authoring/<session id>`, cut from the default branch's fetched tip on the
  first turn and reused on the next (S6.1). The other prepared clones are only
  named in the prompt, read-only; nothing else is fetched.
* The `gh` shim runs in `AUTOP_GH_MODE=authoring`, which the broker's token
  answer repeats so unsetting the variable does not reopen filing, and the
  `git` shim with `AUTOP_PUSH_REFS` set to the authoring branch, which the
  broker holds too, with the control repository as the only destination, so
  no environment can skip or widen it; the plane stays
  the only filer (S6.2). No publish or pre-review guard: nothing is published here.
* Claude resumes the session the packet names (an optimisation: the
  transcript in the prompt is the truth); a refused resume is retried once
  without it. Codex always runs ephemeral on the transcript (S6.3).
* The full final text is parsed with `authoring_turn.parse`, with one
  correction turn on failure; the outcome is exactly the validated result
  plus the bounded run facts, never a transcript or worktree content (S6.4).
* A cancel ends the agent's process group (`run_agent`'s cancel watcher) and
  keeps the worktree for the next turn (S6.5).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import authoring_prompt, authoring_turn, flowkit, gitops
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import AgentConfig, reclassified
from autop_runner.executor.runtime import resume_session_args, run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import LeaseSession, Outcome

NOT_PREPARED = "control repository not prepared on this runner"
# An issue body may be 60 KiB (contracts/turn-result.md); the default 8 KiB
# outcome redaction bound would cut it (spec 042 S6.4).
STRING_CAP = 65_536
# A validated turn is at most MAX_TOTAL_BYTES of JSON, so no list in it is
# longer; the default 200-item bound would cut a long `blocked_by` (S6.4).
ITEM_CAP = authoring_turn.MAX_TOTAL_BYTES
_BRANCH = re.compile(r"authoring/[A-Za-z0-9](?:[A-Za-z0-9_-]|\.(?!\.)){0,127}")
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NOT_REFUSAL = {
    "cancelled",
    "timeout",
    "gate_timeout",
    "phase_stall",
    "provider_auth_fault",
}
_RESUME_REFUSED = re.compile(
    r"no conversation found|session[^\n]{0,80}not found|invalid session",
    re.IGNORECASE,
)


def resume_refused(outcome: RunOutcome) -> bool:
    """The CLI refused `--resume`: it ended before any turn, and it says so
    on stderr or in its errors, or it gave no terminal result and no session
    (never a timeout, stall or cancel)."""
    if outcome.ok or outcome.turns or outcome.subtype in _NOT_REFUSAL:
        return False
    said = " ".join([outcome.stderr_tail, *map(str, outcome.errors)])
    return bool(_RESUME_REFUSED.search(said)) or (
        outcome.subtype == "completion_missing" and not outcome.session_id
    )


def _names(packet: Mapping[str, Any]) -> tuple[str, str, set[str]]:
    """The control repository, its default branch and the project's
    repositories, read as `authoring_prompt` reads them."""
    control, default, _ = authoring_prompt.repo_of(packet.get("control"))
    repos = {
        authoring_prompt.repo_of(r)[0] for r in packet.get("repositories") or ()
    } - {""}
    return control, default, repos


def make_authoring_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        job, packet = session.job, session.packet
        repo, repo_dir, refused = flowkit.clone_for(config, session)
        if refused is not None:
            if refused.state == "failed":
                return refused
            reason = {"reason": NOT_PREPARED, "note": NOT_PREPARED}
            return Outcome("abandoned", reason, effect_free=True)
        control, default, repos = _names(packet)
        sid = str(packet.get("session_id") or "")
        branch = str(packet.get("authoring_branch") or f"authoring/{sid}")
        if (
            not _BRANCH.fullmatch(branch)
            or branch.endswith((".", ".lock"))
            or (sid and branch != f"authoring/{sid}")
        ):
            note = "authoring packet names no valid authoring branch"
            return Outcome("failed", {"note": note}, effect_free=True)
        cfg = AgentConfig.from_wire((packet.get("route") or {}).get("full") or {})
        clones = {
            name: str(path)
            for name in repos
            if gitenv.RUNNER_PROFILE != "solo"
            and name.lower() != control.lower()
            and (path := config.clone_of(name)) is not None
        }
        sink = session.sink()
        with TokenBroker(
            session.client,
            job,
            on_stale=session.lose,
            gh_mode="authoring",
            push_refs=f"refs/heads/{branch}",
            push_repo=repo,
            push_scratch=True,
        ) as broker:
            genv = job_env(broker, base_env)
            aenv = {
                **genv,
                "AUTOP_GH_MODE": "authoring",
                "AUTOP_PUSH_REFS": f"refs/heads/{branch}",
                "TMPDIR": broker.scratch,
                "TMP": broker.scratch,
                "TEMP": broker.scratch,
            }
            try:
                wt = gitops.prepare_worktree(
                    repo_dir, branch, create=True, base=default or None, env=genv
                )
            except gitops.WorktreeBusyError:
                raise  # another turn of this session holds it: nothing ran
            except gitenv.UnsafeRepositoryConfig:
                raise
            except Exception as exc:  # noqa: BLE001 — typed refusal, not a crash
                note = f"authoring worktree setup failed: {type(exc).__name__}"
                return Outcome("failed", {"note": note}, retryable=True)
            # A listed control repository is this worktree, never a 2nd clone.
            clones |= {n: str(wt) for n in repos if n.lower() == control.lower()}
            prompt = authoring_prompt.render(packet, worktree=str(wt), clones=clones)

            def run(text: str, resume: str = "") -> RunOutcome:
                extra = list(cfg.extra_args)
                if resume:
                    extra = resume_session_args(extra, resume)
                # A refused login is a provider_auth_fault (spec 029 FR-011).
                return reclassified(_run_agent(text, extra), cfg.provider)

            def _run_agent(text: str, extra: list[str]) -> RunOutcome:
                return run_agent(
                    wt,
                    text,
                    settings=settings,
                    max_turns=cfg.max_turns,
                    model=cfg.model,
                    provider=cfg.provider,
                    backend=cfg.backend,
                    thinking_tokens=cfg.thinking_tokens,
                    effort=cfg.effort,
                    extra_args=extra,
                    env=aenv,
                    sink=sink,
                    evidence_key=job["job_id"],
                    cancel=session.abort,
                    scratch=broker.scratch,
                )

            def resumed(text: str, resume: str, fresh: str) -> RunOutcome:
                """`text` in session `resume`; once `fresh` without it when
                the CLI refuses the session."""
                outcome = run(text, resume)
                if resume_refused(outcome) and not session.abort.is_set():
                    sink.activity("provider session refused; retrying without it")
                    outcome = run(fresh)
                return outcome

            claude = cfg.provider == "claude"
            known = str(packet.get("provider_session") or "") if claude else ""
            known = known if SESSION_ID.fullmatch(known) else ""
            with gitops.busy(wt):
                outcome = resumed(prompt, known, prompt) if known else run(prompt)
                result, error = None, None
                if outcome.ok:
                    result, error = _parse(outcome, packet, control, repos, session)
                if error and not session.abort.is_set():
                    fix = authoring_prompt.correction(error)
                    full = prompt + "\n\n" + fix
                    if claude and outcome.session_id:
                        outcome = resumed(fix, outcome.session_id, full)
                    else:
                        outcome = run(full)
                    result, error = (
                        _parse(outcome, packet, control, repos, session)
                        if outcome.ok
                        else (None, None)
                    )
        cap = cfg.max_turns
        if flowkit.cancelled(outcome, session):
            # The worktree stays for the next turn; the plane settles a failed
            # report on a cancel-requested job as cancelled.
            return Outcome(
                "failed", {"run": bounded_run(outcome, cap), "note": "cancelled"}
            )
        if result is not None:
            if claude and SESSION_ID.fullmatch(outcome.session_id or ""):
                result["provider_session"] = outcome.session_id
            else:  # only the CLI's own report, as a plain id, names a session
                result.pop("provider_session", None)
            return Outcome(
                "succeeded",
                {"run": bounded_run(outcome, cap), "turn": result},
                string_cap=STRING_CAP,
                item_cap=ITEM_CAP,
            )
        # A rule name or the run's subtype: never its prose (S6.4).
        note = error or f"agent run failed ({outcome.subtype or 'unknown'})"
        return Outcome(
            "failed",
            {"run": bounded_run(outcome, cap), "note": note},
            retryable=True,
        )

    return flowkit.busy_is_abandon(execute)


def bounded_run(outcome: RunOutcome, cap: int) -> dict[str, Any]:
    """The bounded run facts without agent or tool text: the reply travels
    once, in the turn, and a failed turn's prose, stream tail, stderr, CLI
    errors or stalled-command output (which can quote worktree files or the
    transcript) stays on this machine (S6.4)."""
    return _scrubbed(outcome).to_wire(cap=cap)


def _scrubbed(outcome: RunOutcome) -> RunOutcome:
    return dataclasses.replace(
        outcome,
        result="",
        stderr_tail="",
        errors=(),
        phase_stall_command="",
        phase_stall_output="",
    )


def _parse(
    outcome: RunOutcome,
    packet: Mapping[str, Any],
    control: str,
    repos: set[str],
    session: LeaseSession,
) -> tuple[dict | None, str | None]:
    result, error, warnings = authoring_turn.parse(
        outcome.result_text,
        repos=repos,
        control=control,
        extra=(session.client.token,),
        org=str(packet.get("org") or ""),
    )
    if warnings:
        session.sink().update(authoring_dropped_keys=warnings)
    return result, error
