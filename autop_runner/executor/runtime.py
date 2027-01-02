"""`run_agent`: one headless coding-agent run in a worktree.

Ported from dispatcher.py `run_agent` (9878) with `_publication_correction_prompt`
(9821) and `_resume_session_args` (9840). Workspace, environment and hook
preparation (`publish_guard_settings`, the dependency-install and tool-output
wrappers, trust, the run dump, the cancel watcher) live in `runtime_prep`.
Beside the wall clock run the pytest-gate watchdog (with core b998e0b's
progress snapshot) and the shell-phase stall watchdog (`phase_watchdog`, core
a7a5bd3/8197c16); every run's environment gets `CI=true` (a7a5bd3).

Adaptations (D33, D34), none of which change what the agent is asked or how
its stream is judged:

* `sink` replaces the core's `job_key`: telemetry goes to an `EventSink`, and
  a tracked run (sink present) gets the tool-output wrapper, as in the core.
* `cancel` replaces the core's process registry: when the event is set (the
  plane requested cancel, or the lease was lost) the child's process group is
  killed and the outcome is `cancelled`.
* Settings come from `RuntimeSettings` (`AUTOP_*`), not `config.*`.
* No provider credential is read or injected: the CLI keeps its own login.
  Non-native backends (the core's DeepSeek route) are refused (D34).
* Hook/helper environment names are `AUTOP_*` (D19); semantics unchanged.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable

from autop_runner import gitenv
from autop_runner.credentials.broker import for_env
from autop_runner.credentials.env import agent_env
from autop_runner.executor import rubric, toolchain
from autop_runner.executor.outcome import (
    PublicationVerification,
    RunOutcome,
    with_autop_blockers,
)
from autop_runner.executor.phase_watchdog import ShellPhaseWatchdog
from autop_runner.executor.runtime_prep import (
    PRE_PR_REVIEW_GUARD_ENV_KEYS,
    TOOL_OUTPUT_INSTRUCTION,
    dependency_install_guard_env,
    dump_run,
    popen_registered_session,
    prepare_runtime,
    publish_guard_settings,
    sync_tool_output_telemetry,
    tool_output_env,
    watch_cancel,
)
from autop_runner.executor.settings import (
    SOLO_GH_DENIAL,
    RuntimeSettings,
    solo_allowed_tools,
)
from autop_runner.executor.telemetry import (
    EventSink,
    review_stream_text,
    stream_event_type,
    track_event,
)
from autop_runner.executor.transport import (
    PYTEST_PROGRESS_ENV,
    PYTEST_PROGRESS_FILE,
    PytestGateWatchdog,
    feed_stdin,
    is_stdin_invocation_fault,
    last_runtime_state,
    prompt_transport,
    pytest_progress,
    stdin_invocation_fault_outcome,
)
from autop_runner.mobile import devices
from autop_runner.mobile import probe as mobile_probe

log = logging.getLogger("autop.runner.agent")
EXTERNAL_PROVIDERS = ("codex", "gemini", "kimi")


# Flows whose terminal postcondition is pushed work; only these get the
# Stop-hook guard (the core's PUBLISHING_FLOWS, unchanged).
PUBLISHING_FLOWS = frozenset(
    {
        "implement",
        "finalize",
        "epic_finalize",
        "ci_fix",
        "address_review",
        "conflict_fix",
    }
)


def publication_correction_prompt(verification: PublicationVerification) -> str:
    """The corrective continuation after an unproven push (only verified facts)."""
    return (
        "The receiver rejected your just-reported push because the authoritative "
        "remote branch does not prove this run's local commit. This is a "
        "correctable publication error; inspect the branch and remote, correct "
        "the publication problem, then re-run the required gates if the fix "
        "changes code and push again. Do not finish until the remote contains "
        "the intended commit. Receiver proof:\n\n"
        f"{verification.reason()}"
    )


def resume_session_args(extra_args: list[str], session_id: str) -> list[str]:
    """Replace an inherited Claude resume target with this interrupted session."""
    args: list[str] = []
    skip_next = False
    for arg in extra_args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--resume":
            skip_next = True
            continue
        args.append(arg)
    return [*args, "--resume", session_id]


def _checkpoint_fields(landed: dict) -> dict:
    checkpoint = landed.get("publication_checkpoint")
    return {
        "publication_branch": getattr(checkpoint, "branch", ""),
        "publication_expected_sha": getattr(checkpoint, "expected_sha", ""),
        "publication_observed_sha": getattr(checkpoint, "observed_sha", ""),
        # 5e418e2 (#417): keep "absent" apart from an unavailable read.
        "publication_remote_branch_state": getattr(
            checkpoint, "remote_branch_state", ""
        ),
        "publication_pr_state": getattr(checkpoint, "pr_state", ""),
        "publication_verifier_attempted": bool(
            landed.get("publication_verifier_attempted")
        ),
    }


# ── run_agent ────────────────────────────────────────────────────────────────


# R048 (shop-web#344): a reviewer's silent command (`find ~ …`) outlived the
# 300 s shell-phase window because Claude's own per-command limit was the whole
# job budget, so the watchdog killed the reviewer and failed the review. A
# review command is stopped by Claude itself one minute before that window:
# the reviewer gets a timed-out tool result and keeps reviewing.
REVIEW_COMMAND_STALL_MARGIN_SECONDS = 60


def review_command_timeout_seconds(settings: RuntimeSettings, budget: int) -> int:
    """The per-command shell limit of a read-only reviewer run."""
    stall = settings.phase_stall_timeout_seconds
    margin = REVIEW_COMMAND_STALL_MARGIN_SECONDS
    limit = stall - margin if stall > 2 * margin else max(1, stall // 2)
    return max(1, min(budget, limit))


def run_agent(
    cwd: pathlib.Path,
    prompt: str,
    *,
    settings: RuntimeSettings,
    max_turns: int,
    model: str | None,
    provider: str = "claude",
    backend: str = "",
    thinking_tokens: int = 0,
    effort: str | None = None,
    extra_args: list[str] | None = None,
    env: dict | None = None,
    sink: EventSink | None = None,
    evidence_key: str | None = None,
    cancel: threading.Event | None = None,
    review_only: bool = False,
    pushed_sha_resolver: Callable[[], str] | None = None,
    publication_verifier: Callable[[], PublicationVerification] | None = None,
    publish_guard: bool = False,
    pre_pr_review_guard: bool = False,
    allowed_tools: str | None = None,
    disallowed_tools: str | None = None,
    block_project: bool = False,
    timeout_seconds: int | None = None,
    test_gate_timeout_seconds: int | None = None,
    capture_run_dump: bool = False,
    inject_runner_env: bool = True,
    scratch: str = "",
    codex_review_base: str = "",
    flow: str = "",
    _publication_correction_attempted: bool = False,
    _mobile_lease_active: bool = False,
) -> RunOutcome:
    """Run the coding-agent runtime selected for a flow (see module docstring).

    ``inject_runner_env=False`` is the setup turn's literal FR-021 environment
    (spec 044, R027): keep process supervision and CLI preparation, but add no
    runner-owned ``AUTOP_*`` variable or the evidence hook that depends on them.
    """
    env = agent_env(os.environ if env is None else env)
    # Analyst/setup sessions can start in a non-repository scratch directory.
    # Remember an existing checkout so deleting its marker cannot disable the
    # post-agent check. Every runner Git operation still requires strict inspection.
    checkout_started = os.path.lexists(cwd / ".git")

    def unsafe_repository_key() -> str | None:
        if checkout_started or os.path.lexists(cwd / ".git"):
            return gitenv.unsafe_local_config(cwd)
        return None

    if (
        settings.mobile is not None
        and flow in PUBLISHING_FLOWS
        and not review_only
        and inject_runner_env
        and not _mobile_lease_active
        and bool(prompt and prompt.strip())
    ):
        with settings.mobile_probe_lock:
            if not settings.mobile_capabilities:
                settings.mobile_capabilities.append(
                    tuple(
                        mobile_probe.probe(
                            settings.mobile,
                            flutter_root=settings.state_dir / "toolchains",
                        ).capabilities()
                    )
                )
            capabilities = settings.mobile_capabilities[0]
        try:
            device_lease = devices.lease(
                settings.state_dir, settings.mobile_device_slots
            )
        except OSError as exc:
            log.error("mobile device slot lease failed: %r", exc)
            return RunOutcome(
                False, "mobile device slot lease failed", subtype="spawn_failed"
            )
        device_env = {"AUTOP_DEVICE_SLOT": str(device_lease.slot)}
        device_process_env = devices.tool_env(settings.mobile, env)
        try:
            device_env = devices.prepare(
                device_lease,
                capabilities,
                settings.mobile,
                env=device_process_env,
            )
            failed = [
                name
                for name, key in (
                    ("mobile-ios", "AUTOP_IOS_SIMULATOR_UDID"),
                    ("mobile-android", "AUTOP_ANDROID_AVD"),
                )
                if name in capabilities and key not in device_env
            ]
            if failed and sink is not None:
                sink.update(
                    last_action=(
                        "mobile device preparation failed: " + ", ".join(failed)
                    )
                )
            return run_agent(
                cwd,
                prompt + "\n\n" + devices.PROMPT,
                settings=settings,
                max_turns=max_turns,
                model=model,
                provider=provider,
                backend=backend,
                thinking_tokens=thinking_tokens,
                effort=effort,
                extra_args=extra_args,
                env={
                    **{
                        key: value
                        for key, value in device_process_env.items()
                        if key not in devices.ENV_KEYS
                    },
                    **device_env,
                },
                sink=sink,
                evidence_key=evidence_key,
                cancel=cancel,
                review_only=review_only,
                pushed_sha_resolver=pushed_sha_resolver,
                publication_verifier=publication_verifier,
                publish_guard=publish_guard,
                pre_pr_review_guard=pre_pr_review_guard,
                allowed_tools=allowed_tools,
                disallowed_tools=disallowed_tools,
                block_project=block_project,
                timeout_seconds=timeout_seconds,
                test_gate_timeout_seconds=test_gate_timeout_seconds,
                capture_run_dump=capture_run_dump,
                inject_runner_env=inject_runner_env,
                scratch=scratch,
                flow=flow,
                _publication_correction_attempted=_publication_correction_attempted,
                _mobile_lease_active=True,
            )
        finally:
            try:
                devices.release(
                    device_lease, device_env, process_env=device_process_env
                )
            except Exception as exc:  # noqa: BLE001 - cleanup cannot replace outcome
                log.warning("mobile device release failed: %r", exc)
    if not inject_runner_env:
        env = {
            key: value
            for key, value in env.items()
            if not key.startswith(("AUTOP_", "AUTOPILOT_"))
        }
    # Core a7a5bd3 (#502): a headless run has no human to answer an
    # interactive package-manager or test prompt. Set last, over any inherited
    # false/empty value, for every runtime.
    env = {**env, "CI": "true"}
    extra_args = list(extra_args or [])
    timeout_seconds = (
        timeout_seconds
        if isinstance(timeout_seconds, int)
        and not isinstance(timeout_seconds, bool)
        and timeout_seconds > 0
        else settings.job_timeout_seconds
    )
    disallowed_tools = disallowed_tools or settings.disallowed_tools
    if gitenv.RUNNER_PROFILE == "solo":
        if allowed_tools:
            allowed_tools = solo_allowed_tools(allowed_tools)
        broker = for_env(env)
        if not (
            broker and broker.solo_gh_repo
        ) and SOLO_GH_DENIAL not in disallowed_tools.split(","):
            disallowed_tools = ",".join(
                filter(None, (disallowed_tools, SOLO_GH_DENIAL))
            )
    provider = (provider or "claude").strip().lower()
    if (not prompt or not prompt.strip()) and not codex_review_base:
        return RunOutcome(False, "empty agent prompt", subtype="spawn_failed")
    if backend and str(backend).strip():
        # D34: a non-native backend would require the runner to read and
        # re-project a provider credential, which it never does.
        problem = (
            f"backend {str(backend).strip().lower()!r} is not supported by the runner"
        )
        log.warning("agent spawn refused: %s", problem)
        return RunOutcome(False, problem, subtype="spawn_failed")
    if pre_pr_review_guard and provider != "claude":
        # The PreToolUse guard is a Claude Code hook; other runtimes rely on the
        # prompt's review requirement alone rather than stranding the flow.
        log.info(
            "pre-PR self-review hook unavailable for %s; prompt-enforced only", provider
        )
        pre_pr_review_guard = False
    # The guard's per-attempt budget variables reach exactly the Claude run that
    # owns the hook: scrub unconditionally, re-inject only when guarded.
    guard_env = {k: env[k] for k in PRE_PR_REVIEW_GUARD_ENV_KEYS if k in env}
    env = {k: v for k, v in env.items() if k not in PRE_PR_REVIEW_GUARD_ENV_KEYS}
    if pre_pr_review_guard:
        env.update(guard_env)
    prepare_runtime(provider, cwd)
    if inject_runner_env:
        # R033: the repository's pinned Node/Python/Go ahead of the image's.
        env = toolchain.provision(settings, cwd, env, sink=sink)
    env, tool_output_dir = tool_output_env(
        settings,
        env,
        evidence_key if sink is not None and inject_runner_env else None,
    )

    def complete(outcome: RunOutcome) -> RunOutcome:
        sync_tool_output_telemetry(sink, tool_output_dir)
        key = unsafe_repository_key()
        if key is not None:
            return RunOutcome(
                False,
                gitenv.refusal(key),
                subtype="unsafe_repository_configuration",
            )
        return with_autop_blockers(outcome, tool_output_dir)

    if provider in EXTERNAL_PROVIDERS:
        from autop_runner.executor.external import run_external_agent

        outcome = run_external_agent(
            provider,
            cwd,
            TOOL_OUTPUT_INSTRUCTION + "\n\n" + prompt if tool_output_dir else prompt,
            settings=settings,
            max_turns=max_turns,
            model=model,
            effort=effort,
            extra_args=extra_args,
            env=env,
            sink=sink,
            cancel=cancel,
            timeout_seconds=timeout_seconds,
            test_gate_timeout_seconds=test_gate_timeout_seconds,
            review_only=review_only,
            block_project=block_project,
            capture_run_dump=capture_run_dump,
            inject_runner_env=inject_runner_env,
            scratch=scratch,
            codex_review_base=codex_review_base,
        )
        return complete(outcome)
    if provider != "claude":
        return RunOutcome(
            False, f"unsupported agent provider: {provider}", subtype="spawn_failed"
        )
    # Native effort and the legacy token budget are mutually exclusive. The
    # flow config is authoritative: inject only the selected mechanism and
    # scrub an inherited token budget otherwise.
    if effort:
        if "MAX_THINKING_TOKENS" in env:
            env = {k: v for k, v in env.items() if k != "MAX_THINKING_TOKENS"}
    elif thinking_tokens > 0:
        env = {**env, "MAX_THINKING_TOKENS": str(thinking_tokens)}
    elif "MAX_THINKING_TOKENS" in env:
        env = {k: v for k, v in env.items() if k != "MAX_THINKING_TOKENS"}
    dependency_guard_dir = pathlib.Path(tempfile.mkdtemp(prefix="autop-deps-"))
    if settings.isolation.separate:
        dependency_guard_dir.chmod(0o2770)
    pytest_progress_path = dependency_guard_dir / PYTEST_PROGRESS_FILE
    env = dependency_install_guard_env(settings, env, dependency_guard_dir)
    transport = prompt_transport("claude", prompt, mode=settings.prompt_transport)
    cmd = [
        settings.claude_bin,
        "-p",
        *transport.argv_tail,
        "--dangerously-skip-permissions",
        "--disallowedTools",
        disallowed_tools,
        *(["--allowedTools", allowed_tools] if allowed_tools else []),
        "--max-turns",
        str(max_turns),
        "--model",
        model,
        *(["--effort", effort] if effort else []),
        "--output-format",
        "stream-json",
        "--verbose",  # required by the CLI for stream-json with -p
        *(
            ["--append-system-prompt", TOOL_OUTPUT_INSTRUCTION]
            if tool_output_dir
            else []
        ),
        *(
            [
                "--settings",
                publish_guard_settings(
                    pre_pr_review=pre_pr_review_guard,
                    publish=publish_guard or pre_pr_review_guard,
                    verification=tool_output_dir is not None,
                    review=review_only,
                ),
            ]
            if publish_guard or pre_pr_review_guard or tool_output_dir or review_only
            else []
        ),
        *extra_args,
    ]
    if settings.prompt_transport == "argv":
        log.info("claude run: using legacy argv prompt transport")
    log.info(
        "claude run in %s (model=%s think=%s max_turns=%s)",
        cwd,
        model,
        thinking_tokens,
        max_turns,
    )
    started_at = time.monotonic()
    command_seconds = (
        review_command_timeout_seconds(settings, timeout_seconds)
        if review_only
        else timeout_seconds
    )
    runner_env = (
        {
            "AUTOP_RUN_DEADLINE": str(int(time.time()) + timeout_seconds),
            PYTEST_PROGRESS_ENV: str(pytest_progress_path),
        }
        if inject_runner_env
        else {}
    )
    env = {
        **env,
        # C20: Claude's background task-id result ends watchdog attribution.
        # Disable explicit and automatic detachment, including subagents.
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        # Foreground gates may outlast Claude's default two-minute tool limit.
        # The runner's existing wall and inactivity watchdogs still bound them.
        # A reviewer's command is capped below the stall window instead (R048).
        "BASH_DEFAULT_TIMEOUT_MS": str(command_seconds * 1000),
        "BASH_MAX_TIMEOUT_MS": str(command_seconds * 1000),
        **runner_env,
    }
    token_broker = for_env(env)
    try:
        proc = popen_registered_session(
            cmd,
            token_broker=token_broker,
            isolation=settings.isolation,
            cwd=str(cwd),
            env=env,
            # The runner owns this pipe: it feeds the prompt and closes it.
            stdin=(
                subprocess.PIPE
                if transport.stdin_payload is not None
                else subprocess.DEVNULL
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            **settings.isolation.child_kwargs(),
        )
    except OSError as exc:
        log.error("claude spawn failed: %r", exc)
        shutil.rmtree(dependency_guard_dir, ignore_errors=True)
        return complete(
            RunOutcome(False, f"spawn failed: {exc!r}", subtype="spawn_failed")
        )
    done = threading.Event()
    cancelled = threading.Event()
    watch_cancel(cancel, proc, done, cancelled, settings.isolation)
    feeder = (
        feed_stdin(proc, transport.stdin_payload)
        if transport.stdin_payload is not None
        else None
    )
    phase_watchdog = ShellPhaseWatchdog(
        proc,
        idle_timeout_seconds=settings.phase_stall_timeout_seconds,
        progress_directory=tool_output_dir,
        read_pytest_progress=lambda: pytest_progress(pytest_progress_path),
        launch_directory=tool_output_dir,
        isolation=settings.isolation,
    )
    # Drain stderr on a side thread so a chatty child cannot deadlock the pipe.
    stderr_chunks: list[str] = []
    t_err = threading.Thread(
        target=lambda: stderr_chunks.append(proc.stderr.read()), daemon=True
    )
    t_err.start()
    timed_out = threading.Event()
    timeout_at: list[float] = []

    def kill_for_timeout() -> None:
        # Measure at the kill, before slow stderr cleanup adds time.
        timeout_at.append(time.monotonic())
        timed_out.set()
        settings.isolation.kill_process(proc)

    timer = threading.Timer(timeout_seconds, kill_for_timeout)
    timer.start()
    gate_watchdog = (
        PytestGateWatchdog(
            proc,
            started_at=started_at,
            timeout_seconds=timeout_seconds,
            gate_timeout_seconds=test_gate_timeout_seconds,
            progress_path=pytest_progress_path,
            isolation=settings.isolation,
            on_timeout=phase_watchdog.snapshot,
        )
        if isinstance(test_gate_timeout_seconds, int)
        and not isinstance(test_gate_timeout_seconds, bool)
        and test_gate_timeout_seconds > 0
        else None
    )
    stdout_lines: list[str] = []
    # 99ef7f8 (#382): Claude's terminal `error_max_turns` event has an empty
    # result, so a review-only run keeps the text it streamed before the cap
    # (external runtimes already accumulate theirs). Coding flows never
    # promote partial prose into reviewer evidence.
    partial_output: list[str] = []
    final: dict = {}  # the terminal `result` event
    usage_by_id: dict = {}  # per-API-call usage, for live token totals
    landed: dict = {}  # what the run actually committed/pushed/opened
    # a7d0b2e (#470): the first line's shape tells a launch/stream-parse fault
    # from a session that started; an empty label renders as `unknown`.
    first_event_type = ""
    last_event_type = ""
    try:
        for line in proc.stdout:
            stdout_lines.append(line)
            try:
                evt = json.loads(line)
            except ValueError:
                first_event_type = first_event_type or "malformed"
                continue
            last_event_type = stream_event_type(evt)
            first_event_type = first_event_type or last_event_type
            if not isinstance(evt, dict):
                log.warning("run_agent: malformed stream-json event; skipping")
                continue
            if review_only:
                partial_output.extend(review_stream_text(evt))
            try:
                track_event(
                    evt,
                    sink,
                    usage_by_id,
                    final,
                    landed,
                    gate_watchdog,
                    phase_watchdog,
                )
                if (
                    evt.get("type") == "system"
                    and evt.get("subtype") == "vcs_state_changed"
                    and evt.get("kind") == "push"
                    and (
                        pushed_sha_resolver is not None
                        or publication_verifier is not None
                    )
                ):
                    # Resolve the authoritative ref *at* the push event: after the
                    # run, a concurrent push could inherit this run's verdict.
                    if publication_verifier is not None:
                        landed["publication_verifier_attempted"] = True
                    checkpoint = (
                        publication_verifier()
                        if publication_verifier is not None
                        else None
                    )
                    if isinstance(checkpoint, PublicationVerification):
                        landed["publication_checkpoint"] = checkpoint
                        if sink is not None:
                            action = (
                                "push verified on remote branch"
                                if checkpoint.published
                                else "push unverified — " + checkpoint.reason()
                            )
                            sink.update(last_action=action[:1_000])
                        session_id = str(landed.get("session_id") or "")
                        remaining_turns = max_turns - len(usage_by_id)
                        if (
                            checkpoint.state == "unpublished_work"
                            and not _publication_correction_attempted
                            and session_id
                            and remaining_turns > 0
                        ):
                            # Stop the child now and resume the same session with
                            # the proof and only its unused turns.
                            try:
                                settings.isolation.kill_process(proc)
                            except OSError as exc:
                                log.warning(
                                    "run_agent: could not stop unverified-push session "
                                    "for correction: %r",
                                    exc,
                                )
                            else:
                                landed["publication_correction"] = (
                                    checkpoint,
                                    session_id,
                                    remaining_turns,
                                )
                                if sink is not None:
                                    sink.update(
                                        last_action=(
                                            "push unverified — resuming session with "
                                            "receiver proof"
                                        )
                                    )
                                log.info(
                                    "run_agent: unverified push stopped for in-session "
                                    "correction with %s turns left",
                                    remaining_turns,
                                )
                                break
                    if pushed_sha_resolver is not None:
                        landed["pushed_sha"] = pushed_sha_resolver()
            except gitenv.UnsafeRepositoryConfig as exc:
                landed["unsafe_repository_key"] = exc.key
                settings.isolation.kill_process(proc)
                break
            except Exception as exc:  # noqa: BLE001 — meta must never kill the run
                log.warning("run_agent: event tracking error: %r", exc)
        proc.wait()
    finally:
        if token_broker is not None:
            token_broker.forget_session(proc.pid)
        done.set()
        timer.cancel()
        if gate_watchdog is not None:
            gate_watchdog.cancel()
        phase_watchdog.cancel()
        shutil.rmtree(dependency_guard_dir, ignore_errors=True)
    t_err.join(timeout=5)
    if feeder is not None:
        feeder.join(timeout=5)
        if feeder.error is not None:
            log.warning("claude run: stdin feed failed: %r", feeder.error)
    stderr = stderr_chunks[0] if stderr_chunks else ""
    unsafe_key = landed.get("unsafe_repository_key") or unsafe_repository_key()
    if unsafe_key is not None:
        return complete(
            RunOutcome(
                False,
                gitenv.refusal(unsafe_key),
                subtype="unsafe_repository_configuration",
            )
        )
    correction = landed.get("publication_correction")
    if correction is not None and not cancelled.is_set():
        verification, session_id, remaining_turns = correction
        sync_tool_output_telemetry(sink, tool_output_dir)
        return run_agent(
            cwd,
            publication_correction_prompt(verification),
            settings=settings,
            max_turns=remaining_turns,
            model=model,
            provider=provider,
            backend=backend,
            thinking_tokens=thinking_tokens,
            effort=effort,
            extra_args=resume_session_args(extra_args, session_id),
            env=env,
            sink=sink,
            evidence_key=evidence_key,
            cancel=cancel,
            review_only=review_only,
            pushed_sha_resolver=pushed_sha_resolver,
            publication_verifier=publication_verifier,
            publish_guard=publish_guard,
            pre_pr_review_guard=pre_pr_review_guard,
            allowed_tools=allowed_tools,
            disallowed_tools=disallowed_tools,
            block_project=block_project,
            timeout_seconds=timeout_seconds,
            test_gate_timeout_seconds=test_gate_timeout_seconds,
            capture_run_dump=capture_run_dump,
            inject_runner_env=inject_runner_env,
            flow=flow,
            _publication_correction_attempted=True,
            _mobile_lease_active=_mobile_lease_active,
        )
    if cancelled.is_set():
        return complete(
            RunOutcome(
                False,
                "cancelled by operator",
                subtype="cancelled",
                returncode=proc.returncode,
                stderr_tail=stderr[-2000:],
            )
        )
    stdout = "".join(stdout_lines)

    def dump() -> str:
        return dump_run(
            settings,
            cwd,
            subprocess.CompletedProcess(
                args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr
            ),
        ).name

    if gate_watchdog is not None and gate_watchdog.timed_out.is_set():
        log.warning("claude pytest gate timed out")
        gate_at = gate_watchdog.timeout_at or time.monotonic()
        outcome = RunOutcome(
            False,
            "pytest gate timeout",
            subtype="gate_timeout",
            turns=len(usage_by_id),
            pushed=bool(landed.get("pushed")),
            pushed_sha=landed.get("pushed_sha", ""),
            **_checkpoint_fields(landed),
            pr=landed.get("pr", ""),
            returncode=proc.returncode,
            # b998e0b: the stream tail stays in the local run log (to_wire
            # drops it; D79: agent transcript never reaches the plane).
            stdout_tail=stdout[-2000:],
            stderr_tail=stderr[-2000:],
            dump=dump(),
            timeout_seconds=timeout_seconds,
            last_state=last_runtime_state(stdout_lines),
            last_gate="pytest",
            first_event_type=first_event_type,
            last_event_type=last_event_type,
            provider_retry_at=landed.get("provider_retry_at"),
            elapsed_seconds=max(0, round(gate_at - started_at)),
            gate_elapsed_seconds=gate_watchdog.gate_elapsed_seconds,
            pytest_test=gate_watchdog.pytest_test or phase_watchdog.pytest_test,
            phase_stall_seconds=phase_watchdog.stall_seconds,
            phase_stall_command=phase_watchdog.stalled_command,
            phase_stall_output=phase_watchdog.stalled_output,
        )
        return complete(outcome)
    if phase_watchdog.timed_out.is_set():
        # a7a5bd3 (#502): its own subtype, so the wall-clock timeout cap and
        # artifact are not charged; implement preserves the work as for one.
        log.warning("claude shell phase stalled")
        outcome = RunOutcome(
            False,
            "shell phase stalled",
            subtype="phase_stall",
            turns=len(usage_by_id),
            pushed=bool(landed.get("pushed")),
            pushed_sha=landed.get("pushed_sha", ""),
            **_checkpoint_fields(landed),
            pr=landed.get("pr", ""),
            returncode=proc.returncode,
            stdout_tail=stdout[-2000:],
            stderr_tail=stderr[-2000:],
            dump=dump(),
            last_state=last_runtime_state(stdout_lines),
            last_gate=landed.get("last_gate", ""),
            first_event_type=first_event_type,
            last_event_type=last_event_type,
            provider_retry_at=landed.get("provider_retry_at"),
            elapsed_seconds=max(
                0, round((phase_watchdog.timeout_at or time.monotonic()) - started_at)
            ),
            phase_stall_seconds=phase_watchdog.stall_seconds,
            phase_stall_command=phase_watchdog.stalled_command,
            phase_stall_output=phase_watchdog.stalled_output,
            pytest_test=phase_watchdog.pytest_test,
        )
        return complete(outcome)
    if timed_out.is_set():
        log.warning("claude run timed out")
        # A run that pushed and then hit the wall clock still landed that work.
        outcome = RunOutcome(
            False,
            "timeout",
            subtype="timeout",
            turns=len(usage_by_id),
            pushed=bool(landed.get("pushed")),
            pushed_sha=landed.get("pushed_sha", ""),
            **_checkpoint_fields(landed),
            pr=landed.get("pr", ""),
            returncode=proc.returncode,
            stderr_tail=stderr[-2000:],
            dump=dump(),
            timeout_seconds=timeout_seconds,
            last_state=last_runtime_state(stdout_lines),
            last_gate=landed.get("last_gate", ""),
            first_event_type=first_event_type,
            last_event_type=last_event_type,
            provider_retry_at=landed.get("provider_retry_at"),
            elapsed_seconds=max(
                0,
                round((timeout_at[0] if timeout_at else time.monotonic()) - started_at),
            ),
        )
        return complete(outcome)
    # A zero exit only says the child stopped cleanly; the terminal `result`
    # event is the sole completion signal. A missing one is its own subtype.
    terminal_subtype = final.get("subtype") if final else None
    if isinstance(terminal_subtype, str) and re.fullmatch(
        r"[A-Za-z0-9_.:-]{1,80}", terminal_subtype
    ):
        subtype = terminal_subtype
        completion_detail = ""
    elif final:
        subtype = "completion_missing"
        completion_detail = (
            "malformed terminal result (missing subtype)"
            if terminal_subtype is None
            else "malformed terminal result (invalid subtype)"
        )
    else:
        subtype = "completion_missing"
        completion_detail = "no terminal result event"
    result = (final.get("result") or "") if final else stdout[-2000:]
    if review_only and subtype == "error_max_turns" and not str(result).strip():
        streamed_review = "\n\n".join(partial_output)
        # Assistant text often narrates tool work ("I'll inspect the diff")
        # before the cap: that is not review evidence and must keep the
        # no-output retry accounting (core #334). Keep only rubric-shaped
        # findings, malformed severity lines included.
        if rubric.finding_texts(streamed_review):
            result = streamed_review
    # The terminal verdict is authoritative: clean exit + `success` is success
    # even with empty result text.
    ok = (
        proc.returncode == 0
        and bool(final)
        and subtype == "success"
        and not final.get("is_error")
    )
    dump_name = ""
    if not ok or capture_run_dump:
        # 23baf41 (#423): a caller that classifies success later (the
        # pre-review repair) keeps the full stream locally, not only its tail.
        dump_name = dump()
    if not ok:
        log.warning(
            "claude failed rc=%s subtype=%s stdout=%sb stderr=%sb → %s",
            proc.returncode,
            subtype or "none",
            len(stdout),
            len(stderr),
            dump_name,
        )
    if is_stdin_invocation_fault(proc.returncode, stdout, stderr):
        outcome = stdin_invocation_fault_outcome(
            returncode=proc.returncode,
            stderr=stderr,
            dump=dump_name,
            started_at=started_at,
            turns=len(usage_by_id),
            errors=tuple(str(e) for e in (final.get("errors") or [])),
            last_gate=landed.get("last_gate", ""),
            last_state=last_runtime_state(stdout_lines),
            provider_retry_at=landed.get("provider_retry_at"),
        )
        return complete(outcome)
    reported_turns = final.get("num_turns")
    if (
        type(reported_turns) is not int
        or reported_turns < 0
        or reported_turns > 999_999
    ):
        reported_turns = len(usage_by_id)
    outcome = RunOutcome(
        ok=ok,
        result=result,
        subtype=subtype,
        turns=reported_turns,
        pushed=bool(landed.get("pushed")),
        pushed_sha=landed.get("pushed_sha", ""),
        **_checkpoint_fields(landed),
        pr=landed.get("pr", ""),
        returncode=proc.returncode,
        terminal_reason=final.get("terminal_reason", "") or "",
        errors=tuple(str(e) for e in (final.get("errors") or [])),
        permission_denials=len(final.get("permission_denials") or []),
        stdout_tail=stdout[-2000:],
        claude_error_result=(
            str(final.get("result") or subtype or "error")
            if final.get("is_error")
            else ""
        ),
        stderr_tail=stderr[-2000:],
        last_gate=landed.get("last_gate", ""),
        dump=dump_name,
        first_event_type=first_event_type,
        last_event_type=last_event_type,
        completion_detail=completion_detail,
        provider_retry_at=landed.get("provider_retry_at"),
        # 3ad2da6 (#510): receiver-measured, on every terminal outcome; the
        # review-runtime startup classifier reads it.
        elapsed_seconds=max(0, int(time.monotonic() - started_at)),
        # Captured by `track_event` from the stream (spec 042 S6.3).
        session_id=str(landed.get("session_id") or ""),
    )
    return complete(outcome)
