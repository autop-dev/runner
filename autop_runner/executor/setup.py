"""Credential-free ``setup_turn`` execution (spec 044 US4).

The boundary is the absence of credentials, not a sandbox: the analyst's
environment scrub (`retro.analyst_env`) removes every runner, GitHub, token
socket and `GIT_CONFIG_*` variable, no `TokenBroker` runs, and the agent and
the proposed commands work in throwaway worktrees that are removed on every
exit. The provider CLI keeps its own login (D34); nothing else is granted or
denied (control spec 044 research §4, decision of 2026-10-20).
"""

from __future__ import annotations

import pathlib
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import for_env
from autop_runner.executor import (
    authoring,
    flowkit,
    gitops,
    retro,
    setup_prompt,
    setup_turn,
)
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import AgentConfig, reclassified
from autop_runner.executor.runtime import resume_session_args, run_agent
from autop_runner.executor.runtime_prep import popen_registered_session
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.isolation import SHARED, Isolation
from autop_runner.worker import LeaseSession, Outcome

NOT_PREPARED = "control repository not prepared on this runner"
STRING_CAP = 65_536
ITEM_CAP = setup_turn.MAX_TOTAL_BYTES
COMMAND_TIMEOUT_SECONDS = 300.0
VERIFY_BUDGET_SECONDS = 900.0


def make_setup_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    def execute(session: LeaseSession) -> Outcome:
        job, packet = session.job, session.packet
        control, control_dir, refused = flowkit.clone_for(config, session)
        if refused is not None:
            if refused.state == "failed":
                return refused
            reason = {"reason": NOT_PREPARED, "note": NOT_PREPARED}
            return Outcome("abandoned", reason, effect_free=True)
        control_name = _repo_name(packet.get("control")) or control
        repos = [
            item
            for item in _repositories(packet)
            if item[0].lower() != control_name.lower()
        ]
        repo_names = {name for name, _default in repos}
        sid = str(packet.get("session_id") or "")
        if not authoring.SESSION_ID.fullmatch(sid):
            return Outcome(
                "failed",
                {"note": "setup packet names no valid session"},
                effect_free=True,
            )
        branch = f"setup/{sid}"
        env = retro.analyst_env(base_env)
        # The agent reads the control repository from its prepared clone; its
        # proposed commands, like every repository's, run in a throwaway tree.
        clones = {control_name: str(control_dir)} if control_name else {}
        worktrees: dict[str, pathlib.Path] = {}
        prepared: list[tuple[pathlib.Path, pathlib.Path]] = []
        held = ExitStack()
        sink = session.sink()

        try:
            try:
                control_value = packet.get("control")
                control_default = (
                    str(control_value.get("default_branch") or "")
                    if isinstance(control_value, Mapping)
                    else ""
                )
                if control_name and _has_origin_base(control_dir, control_default, env):
                    _prepare_setup_worktree(
                        control_name,
                        control_dir,
                        control_default,
                        branch,
                        env,
                        prepared,
                        held,
                        worktrees,
                    )
                for name, default in repos if gitenv.RUNNER_PROFILE != "solo" else ():
                    repo_dir = config.clone_of(name)
                    if (
                        repo_dir is None
                        or not (repo_dir / ".git").exists()
                        or not _has_origin_base(repo_dir, default, env)
                    ):
                        continue
                    wt = _prepare_setup_worktree(
                        name,
                        repo_dir,
                        default,
                        branch,
                        env,
                        prepared,
                        held,
                        worktrees,
                    )
                    clones[name] = str(wt)
            except gitops.WorktreeBusyError:
                raise
            except gitenv.UnsafeRepositoryConfig:
                raise
            except Exception as exc:  # noqa: BLE001 - bounded typed failure
                note = f"setup worktree setup failed: {type(exc).__name__}"
                return Outcome("failed", {"note": note}, retryable=True)

            cfg = AgentConfig.from_wire((packet.get("route") or {}).get("full") or {})
            prompt = setup_prompt.render(packet, clones=clones)
            facts = packet.get("facts")
            if not isinstance(facts, Mapping):
                facts = {}

            with tempfile.TemporaryDirectory(prefix="autop-setup-") as scratch:

                def run(text: str, resume: str = "") -> RunOutcome:
                    extra = list(cfg.extra_args)
                    if cfg.provider == "claude" and resume:
                        extra = resume_session_args(extra, resume)
                    return reclassified(
                        run_agent(
                            pathlib.Path(scratch),
                            text,
                            settings=settings,
                            max_turns=cfg.max_turns,
                            model=cfg.model,
                            provider=cfg.provider,
                            backend=cfg.backend,
                            thinking_tokens=cfg.thinking_tokens,
                            effort=cfg.effort,
                            extra_args=extra,
                            env=env,
                            sink=sink,
                            evidence_key=job["job_id"],
                            cancel=session.abort,
                            publish_guard=False,
                            pre_pr_review_guard=False,
                            inject_runner_env=False,
                        ),
                        cfg.provider,
                    )

                def resumed(text: str, resume: str, fresh: str) -> RunOutcome:
                    outcome = run(text, resume)
                    if authoring.resume_refused(outcome) and not session.abort.is_set():
                        sink.activity("provider session refused; retrying without it")
                        outcome = run(fresh)
                    return outcome

                claude = cfg.provider == "claude"
                known = str(packet.get("provider_session") or "") if claude else ""
                known = known if authoring.SESSION_ID.fullmatch(known) else ""
                outcome = resumed(prompt, known, prompt) if known else run(prompt)
                result, error = None, None
                if outcome.ok:
                    result, error = _parse(
                        outcome, repo_names, control_name, facts, session
                    )
                if error and not session.abort.is_set():
                    fix = setup_prompt.correction(error)
                    full = prompt + "\n\n" + fix
                    if claude and outcome.session_id:
                        outcome = resumed(fix, outcome.session_id, full)
                    else:
                        outcome = run(full)
                    result, error = (
                        _parse(outcome, repo_names, control_name, facts, session)
                        if outcome.ok
                        else (None, None)
                    )
                if result is not None and result.get("kind") == "plan":
                    _verify(
                        result, worktrees, env, session.abort, sink, settings.isolation
                    )
            cap = cfg.max_turns
            if flowkit.cancelled(outcome, session):
                return Outcome(
                    "failed",
                    {"run": authoring.bounded_run(outcome, cap), "note": "cancelled"},
                )
            if result is not None:
                if claude and authoring.SESSION_ID.fullmatch(outcome.session_id or ""):
                    result["provider_session"] = outcome.session_id
                else:
                    result.pop("provider_session", None)
                if setup_turn.result_too_large(result):
                    result, error = None, "total_too_large"
            if result is not None:
                return Outcome(
                    "succeeded",
                    {"run": authoring.bounded_run(outcome, cap), "turn": result},
                    string_cap=STRING_CAP,
                    item_cap=ITEM_CAP,
                )
            note = error or f"agent run failed ({outcome.subtype or 'unknown'})"
            return Outcome(
                "failed",
                {"run": authoring.bounded_run(outcome, cap), "note": note},
                retryable=True,
            )
        finally:
            held.close()
            for repo_dir, wt in reversed(prepared):
                gitops.remove_worktree(repo_dir, wt, branch, env)

    return flowkit.busy_is_abandon(execute)


def _prepare_setup_worktree(
    name: str,
    repo_dir: pathlib.Path,
    default: str,
    branch: str,
    env: dict[str, str],
    prepared: list[tuple[pathlib.Path, pathlib.Path]],
    held: ExitStack,
    worktrees: dict[str, pathlib.Path],
) -> pathlib.Path:
    """One throwaway tree from the clone's local `origin/<default>`; a failed
    `worktree add` (a hook, a full disk) leaves neither tree nor branch."""
    candidate = gitops.worktree_path(repo_dir, branch)
    try:
        wt = gitops.prepare_worktree(
            repo_dir,
            branch,
            create=True,
            base=default,
            env=env,
            fetch=False,
        )
    except gitops.WorktreeBusyError:
        raise
    except Exception:
        gitops.remove_worktree(repo_dir, candidate, branch, env)
        raise
    prepared.append((repo_dir, wt))
    held.enter_context(gitops.busy(wt))
    worktrees[name.lower()] = wt
    return wt


def _repo_name(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("full_name") or value.get("repo") or value.get("name")
    return str(value or "")


def _repositories(packet: Mapping[str, Any]) -> list[tuple[str, str]]:
    values = packet.get("repos") or packet.get("repositories") or ()
    repos = []
    for value in values:
        if not isinstance(value, Mapping):
            continue
        name = _repo_name(value)
        default = str(value.get("default_branch") or "")
        if name:
            repos.append((name, default))
    return repos


def _has_origin_base(repo_dir: pathlib.Path, default: str, env: dict[str, str]) -> bool:
    if not default:
        return False
    return (
        gitops.sh(
            [
                "git",
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/remotes/origin/{default}^{{commit}}",
            ],
            cwd=str(repo_dir),
            env=env,
        ).returncode
        == 0
    )


def _parse(
    outcome: RunOutcome,
    repos: set[str],
    control: str,
    facts: Mapping[str, Any],
    session: LeaseSession,
) -> tuple[dict | None, str | None]:
    result, error, warnings = setup_turn.parse(
        outcome.result_text, repos=repos, control=control, facts=facts
    )
    if warnings:
        session.sink().update(setup_dropped_keys=warnings)
    return result, error


def _verify(
    plan: dict[str, Any],
    worktrees: Mapping[str, pathlib.Path],
    env: dict[str, str],
    abort,
    sink=None,
    isolation: Isolation = SHARED,
) -> None:
    """Attach receiver-measured command statuses; command output stays local."""
    started = time.monotonic()
    for write in plan.get("writes") or ():
        commands = write.get("commands") if isinstance(write, dict) else None
        if not commands:
            continue
        repo = str(write.get("repo") or "")
        wt = worktrees.get(repo.lower())
        verification = []
        write["verification"] = verification
        for command in commands:
            item = _verify_one(command, wt, env, abort, started, isolation)
            verification.append(item)
            if sink is not None:
                sink.update(setup_verification={"repo": repo, **item})
            if abort.is_set():
                return


def _verify_one(
    command: Mapping[str, Any],
    wt: pathlib.Path | None,
    env: dict[str, str],
    abort,
    budget_started: float,
    isolation: Isolation = SHARED,
) -> dict[str, Any]:
    name, text = str(command.get("name") or ""), str(command.get("command") or "")
    item: dict[str, Any] = {
        "name": name,
        "command": text,
        "exit_status": None,
        "seconds": 0.0,
        "note": "",
    }
    if wt is None:
        item["note"] = "not_prepared"
        return item
    budget_deadline = budget_started + VERIFY_BUDGET_SECONDS
    remaining = budget_deadline - time.monotonic()
    if remaining <= 0:
        item["note"] = "budget"
        return item
    if abort.is_set():
        item["note"] = "cancelled"
        return item
    command_started = time.monotonic()
    command_deadline = command_started + COMMAND_TIMEOUT_SECONDS
    deadline = min(command_deadline, budget_deadline)
    # `Popen`, not `subprocess.run` (R027): the PID is what lets a timeout, the
    # budget or a cancel end the whole process group (FR-025).
    token_broker = for_env(env)
    try:
        # These are agent-authored shell commands, including arbitrary Git.
        # Run them as the agent, with the same broker admission as its CLI.
        proc = popen_registered_session(
            ["bash", "-lc", text],
            token_broker=token_broker,
            isolation=isolation,
            cwd=wt,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **isolation.child_kwargs(),
        )
    except OSError:
        return item
    try:
        while True:
            if abort.is_set():
                item["note"] = "cancelled"
                break
            wait = min(0.1, max(0.0, deadline - time.monotonic()))
            if wait <= 0:
                item["note"] = (
                    "budget" if budget_deadline < command_deadline else "timeout"
                )
                break
            try:
                item["exit_status"] = proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        # A shell may exit while background jobs remain in its session; the
        # verification owns that whole process group, finished or not.
        try:
            _kill_group(proc, isolation)
        finally:
            if token_broker is not None:
                token_broker.forget_session(proc.pid)
    item["seconds"] = round(max(0.0, time.monotonic() - command_started), 3)
    return item


def _kill_group(proc: subprocess.Popen, isolation: Isolation = SHARED) -> None:
    try:
        isolation.signal_process_group(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            isolation.kill_process(proc)
            proc.wait()
