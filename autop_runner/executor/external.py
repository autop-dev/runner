"""Non-Claude runtimes: Codex and Gemini CLIs, headless, with PATH guards.

Ported from dispatcher.py `_run_external_agent` (9476), `_guard_script` (9067)
and `_external_event` (9247), plus the shell-phase and pytest-gate watchdog
wiring of core a7a5bd3/8197c16 and b998e0b. Same argv, same guard wrappers,
same stream normalisation and outcome rules. Adaptations, as in `runtime.py`: an
`EventSink` instead of `jobs.*`, a cancel `Event` instead of the process
registry, `RuntimeSettings`, `AUTOP_*` names, and guard messages prefixed
`autop:` (D19).

Kimi is refused (D34): the core's Kimi path reads `MOONSHOT_API_KEY` and writes
it into a private Kimi home, which is copying a provider credential — the
runner never does that. Codex and Gemini read their own login/environment,
which the child inherits untouched.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from autop_runner import gitenv
from autop_runner.credentials import gh_refuse
from autop_runner.credentials.broker import for_env
from autop_runner.executor import runtime_prep
from autop_runner.executor.outcome import (
    RunOutcome,
    gate_from_command,
    with_autop_blockers,
)
from autop_runner.executor.phase_watchdog import ShellPhaseWatchdog
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import (
    EventSink,
    runtime_provider_retry_at,
    stream_event_type,
)
from autop_runner.executor.transport import (
    PYTEST_PROGRESS_ENV,
    PYTEST_PROGRESS_FILE,
    PromptTransport,
    PytestGateWatchdog,
    feed_stdin,
    is_stdin_invocation_fault,
    last_runtime_state,
    prompt_transport,
    pytest_progress,
    stdin_invocation_fault_outcome,
)

log = logging.getLogger("autop.runner.agent")
SUPPORTED = ("codex", "gemini")


def guard_script(
    real: str,
    provider: str,
    *,
    scratch: str = "",
    block_project: bool = False,
    guard_log: str = "",
    solo_gh_read: bool = False,
) -> str:
    """PATH guard for the same restricted git/gh operations Claude disallows.

    Foreign CLIs lack Claude's `--disallowedTools`, so their unattended sessions
    get command wrappers as the equivalent best-effort guardrail.
    """
    if provider == "gh" and gitenv.RUNNER_PROFILE == "solo":
        if solo_gh_read:
            return f'#!/bin/sh\nexec {shlex.quote(real)} "$@"\n'
        return gh_refuse.SCRIPT
    target = shlex.quote(real)
    logger = shlex.quote(sys.executable)
    fixed_log = shlex.quote(guard_log)
    refuse = f"""refuse() {{
  AUTOP_GUARD_LOG={fixed_log} {logger} -P -m autop_runner.credentials.refusal_log \
    "codex-{provider}" "$1" "$2" >/dev/null 2>&1 || :
  printf '%s\\n' "$2" >&2
  exit 126
}}
"""
    if provider == "git":
        scope = (
            "push_is_inside_scratch() {\n"
            f"  {shlex.quote(sys.executable)} -P -m "
            "autop_runner.executor.push_scope "
            f'{shlex.quote(scratch)} {target} "$@"\n'
            "}\n"
            if scratch
            else "push_is_inside_scratch() { return 1; }\n"
        )
        checks = rf"""
{scope}
if [ "$1" = "push" ]; then
  for arg in "$@"; do
    case "$arg" in
      --force|-f|--force-with-lease*)
        if ! push_is_inside_scratch "$@"; then
          refuse "git push --force" "autop: force-push denied"
        fi
        ;;
    esac
  done
  case " $* " in
    *" origin main "*|*" origin main:"*)
      if ! push_is_inside_scratch "$@"; then
        refuse "git push main" "autop: push to main denied"
      fi
      ;;
  esac
fi
"""
    else:
        project_guard = (
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            "    -*) continue ;;\n"
            "    project)\n"
            '      refuse "gh project" "autop: gh project denied for this flow"\n'
            "      ;;\n"
            "    *) break ;;\n"
            "  esac\n"
            "done\n"
            if block_project
            else ""
        )
        checks = r"""
case " $* " in
  *" pr merge "*|*" secret "*|*" auth "*|*" api graphql "*)
    refuse "gh restricted" "autop: restricted gh operation denied"
    ;;
esac
if [ "$1" = "api" ]; then
  previous=""
  for arg in "$@"; do
    case "$arg" in
      -XPOST|-Xpost|-XPATCH|-Xpatch|-XPUT|-Xput|-XDELETE|-Xdelete)
        refuse "gh api mutation" "autop: mutating gh api denied"
        ;;
      --method=POST|--method=post|--method=PATCH|--method=patch)
        refuse "gh api mutation" "autop: mutating gh api denied"
        ;;
      --method=PUT|--method=put|--method=DELETE|--method=delete)
        refuse "gh api mutation" "autop: mutating gh api denied"
        ;;
      POST|post|PATCH|patch|PUT|put|DELETE|delete)
        if [ "$previous" = "-X" ] || [ "$previous" = "--method" ]; then
          refuse "gh api mutation" "autop: mutating gh api denied"
        fi
        ;;
    esac
    previous="$arg"
  done
fi
"""
        checks = project_guard + checks
    return f'#!/bin/sh\n{refuse}{checks}exec {target} "$@"\n'


def external_event(
    provider: str,
    evt: dict,
    state: dict,
    sink: EventSink | None,
    gate_watchdog: PytestGateWatchdog | None = None,
    phase_watchdog: ShellPhaseWatchdog | None = None,
) -> None:
    """Project Codex/Gemini JSONL into a common final-result/telemetry state.

    Codex `command_execution` items feed the shell-phase watchdog (core
    a7a5bd3/8197c16): started opens a phase, an update or completion with
    output re-arms only that command, completion ends it."""
    provider_retry_at = runtime_provider_retry_at(evt)
    if provider_retry_at is not None:
        state["provider_retry_at"] = provider_retry_at
    if provider == "codex":
        etype = evt.get("type")
        if etype == "thread.started":
            state["session_id"] = str(evt.get("thread_id") or "")
        item = evt.get("item") if isinstance(evt.get("item"), dict) else {}
        if phase_watchdog is not None and etype in ("item.started", "item.completed"):
            # R030: the agent acting at all — a new command, a finished one, a
            # message — is runtime activity; a command's own updates are not.
            phase_watchdog.runtime_activity()
        if etype == "item.completed" and item.get("type") == "agent_message":
            text = str(item.get("text") or "").strip()
            if text:
                state["result"] = text
                if sink is not None:
                    sink.activity("\N{SPEECH BALLOON} " + " ".join(text.split())[:160])
        elif (
            etype in ("item.started", "item.updated", "item.completed")
            and item.get("type") == "command_execution"
        ):
            command = item.get("command") or ""
            if isinstance(command, list):
                command = " ".join(map(str, command))
            gate = gate_from_command(command)
            if gate:
                state["last_gate"] = gate
            if phase_watchdog is not None:
                if etype == "item.started":
                    phase_watchdog.start(item.get("id"), command)
                else:
                    output = item.get("aggregated_output") or item.get("output")
                    if isinstance(output, str):
                        phase_watchdog.output(item.get("id"), output)
                    if etype == "item.completed":
                        phase_watchdog.finish((item.get("id"),))
            if gate_watchdog is not None and gate == "pytest":
                if etype == "item.started":
                    gate_watchdog.start(item.get("id"))
                elif etype == "item.completed":
                    gate_watchdog.finish((item.get("id"),))
            if command and sink is not None:
                sink.activity(f"Bash {str(command)[:155]}")
        elif etype == "turn.completed":
            state["turns"] += 1
            state["usage"] = evt.get("usage") or {}
        elif etype in ("turn.failed", "error"):
            state["errors"].append(str(evt.get("error") or evt.get("message") or evt))
            if etype == "turn.failed":
                terminal_error = evt.get("error")
                if isinstance(terminal_error, dict):
                    terminal_error = terminal_error.get("message")
                state["terminal_reason"] = str(
                    terminal_error or evt.get("message") or ""
                )
    elif provider == "gemini":
        if evt.get("type") == "message" and evt.get("role") == "assistant":
            content = evt.get("content")
            if isinstance(content, str) and content:
                state["result"] += content
        elif evt.get("type") == "result":
            stats = evt.get("stats") or {}
            state["usage"] = {
                "input_tokens": stats.get("input_tokens", 0) or 0,
                "output_tokens": stats.get("output_tokens", 0) or 0,
                "cached_input_tokens": stats.get("cached", 0) or 0,
            }
            state["duration_ms"] = stats.get("duration_ms", 0) or 0
            models = stats.get("models") or {}
            if isinstance(models, dict) and models:
                state["model"] = next(iter(models))
            state["turns"] = max(state["turns"], 1 if state["result"] else 0)


def _telemetry_row(state: dict) -> dict:
    usage = state["usage"]
    return {
        "model": state["model"],
        "session_id": state["session_id"],
        "num_turns": state["turns"],
        "input_tokens": usage.get("input_tokens", 0) or 0,
        "output_tokens": usage.get("output_tokens", 0) or 0,
        "cache_read_tokens": usage.get("cached_input_tokens", 0) or 0,
        "duration_ms": state["duration_ms"],
    }


def run_external_agent(
    provider: str,
    cwd: pathlib.Path,
    prompt: str,
    *,
    settings: RuntimeSettings,
    max_turns: int,
    model: str | None,
    effort: str | None,
    extra_args: list[str],
    env: dict,
    sink: EventSink | None,
    cancel: threading.Event | None = None,
    timeout_seconds: int | None = None,
    test_gate_timeout_seconds: int | None = None,
    review_only: bool = False,
    block_project: bool = False,
    capture_run_dump: bool = False,
    inject_runner_env: bool = True,
    scratch: str = "",
    codex_review_base: str = "",
) -> RunOutcome:
    """Run a non-Claude CLI headlessly with JSONL telemetry and safety guards.

    The caller may suppress runner-owned environment additions for the
    credential-free setup turn; other flows retain them by default.
    """
    if provider not in SUPPORTED:
        return RunOutcome(
            False, f"{provider} is not supported by the runner", subtype="spawn_failed"
        )
    timeout_seconds = timeout_seconds or settings.job_timeout_seconds
    binary = runtime_prep.resolve_agent_bin(settings, provider, env)
    if not binary:
        return RunOutcome(False, f"{provider} binary not found", subtype="spawn_failed")

    refusal_dir = (
        pathlib.Path(env["AUTOP_GUARD_LOG"]).parent
        if env.get("AUTOP_GUARD_LOG")
        else None
    )

    def complete(outcome: RunOutcome) -> RunOutcome:
        return with_autop_blockers(outcome, refusal_dir)

    with tempfile.TemporaryDirectory(prefix=f"autop-{provider}-") as temp:
        temp_path = pathlib.Path(temp)
        if settings.isolation.separate:
            temp_path.chmod(0o2770)
        if not scratch:
            scratch_path = temp_path / "tmp"
            scratch_mode = 0o2770 if settings.isolation.separate else 0o700
            scratch_path.mkdir(mode=scratch_mode)
            scratch_path.chmod(scratch_mode)
            scratch = os.path.realpath(scratch_path)
        pytest_progress_path = temp_path / PYTEST_PROGRESS_FILE
        guard_dir = temp_path / "bin"
        guard_dir.mkdir(mode=0o2750 if settings.isolation.separate else 0o700)
        broker = for_env(env) if gitenv.RUNNER_PROFILE == "solo" else None
        solo_gh_read = bool(broker and broker.solo_gh_repo)
        for guarded in ("git", "gh"):
            if guarded == "gh" and solo_gh_read:
                real = str(broker.dir / "bin" / "gh")
            else:
                real = shutil.which(guarded, path=env.get("PATH")) or shutil.which(
                    guarded
                )
            if real:
                path = guard_dir / guarded
                path.write_text(
                    guard_script(
                        real,
                        guarded,
                        scratch=scratch,
                        block_project=block_project,
                        guard_log=env.get("AUTOP_GUARD_LOG", ""),
                        solo_gh_read=solo_gh_read,
                    )
                )
                path.chmod(0o750 if settings.isolation.separate else 0o700)
        run_env = {
            **env,
            "PATH": str(guard_dir) + os.pathsep + env.get("PATH", ""),
            "TMPDIR": scratch,
            "TMP": scratch,
            "TEMP": scratch,
        }
        run_env = runtime_prep.dependency_install_guard_env(
            settings, run_env, guard_dir
        )

        if provider == "codex" and codex_review_base:
            native_effort = "xhigh" if effort == "max" else effort
            # `review` does not accept exec's sandbox/model/config-isolation
            # or output flags. Use its supported TOML overrides instead.
            cmd = [
                binary,
                "review",
                "--base",
                codex_review_base,
            ]
            if model:
                cmd += ["-c", f"model={json.dumps(model)}"]
            if native_effort:
                cmd += ["-c", f'model_reasoning_effort="{native_effort}"']
            cmd += extra_args
            # Apply isolation after route overrides: review must never gain
            # write access or request approval to escape its sandbox.
            cmd += [
                "-c",
                'sandbox_mode="read-only"',
                "-c",
                'approval_policy="never"',
                "-c",
                "allow_login_shell=false",
                "-c",
                "features.shell_snapshot=false",
            ]
        elif provider == "codex":
            cmd = [
                binary,
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--json",
                "--color",
                "never",
            ]
            if review_only:
                cmd += ["--sandbox", "read-only"]
            else:
                cmd += [
                    "--dangerously-bypass-approvals-and-sandbox",
                    "--dangerously-bypass-hook-trust",
                ]
            if model:
                cmd += ["--model", model]
            if effort:
                native_effort = "xhigh" if effort == "max" else effort
                cmd += ["-c", f'model_reasoning_effort="{native_effort}"']
            cmd += extra_args
            # Login profiles replace PATH in the container, hiding both the
            # per-job credential/command guards and autop-tool-output. A shell
            # snapshot can likewise restore profile state over the job env.
            # Apply these after route arguments, including for read-only runs.
            cmd += [
                "-c",
                "allow_login_shell=false",
                "-c",
                "features.shell_snapshot=false",
            ]
        else:  # gemini
            cmd = [binary]

        try:
            transport = (
                PromptTransport([], None)
                if codex_review_base
                else prompt_transport(
                    provider, prompt, temp_path, mode=settings.prompt_transport
                )
            )
        except (OSError, ValueError) as exc:
            log.error("%s prompt transport failed: %r", provider, exc)
            return complete(
                RunOutcome(
                    False, f"prompt transport failed: {exc!r}", subtype="spawn_failed"
                )
            )

        if provider == "codex" and not codex_review_base:
            cmd += transport.argv_tail
        elif provider == "gemini":
            cmd += [*transport.argv_tail, "--output-format", "stream-json"]
            if review_only:
                cmd += ["--approval-mode", "plan"]
            if model:
                cmd += ["--model", model]
            cmd += extra_args

        if sink is not None:
            sink.update(model=model or "")
        if settings.prompt_transport == "argv":
            log.info("%s run: using legacy argv prompt transport", provider)
        log.info(
            "%s run in %s (model=%s effort=%s max_turns=%s)",
            provider,
            cwd,
            model,
            effort or "-",
            max_turns,
        )
        started_at = time.monotonic()
        if inject_runner_env:
            run_env = {
                **run_env,
                "AUTOP_RUN_DEADLINE": str(int(time.time()) + timeout_seconds),
                PYTEST_PROGRESS_ENV: str(pytest_progress_path),
            }
        token_broker = for_env(run_env)
        try:
            proc = runtime_prep.popen_registered_session(
                cmd,
                token_broker=token_broker,
                isolation=settings.isolation,
                cwd=str(cwd),
                env=run_env,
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
            log.error("%s spawn failed: %r", provider, exc)
            return complete(
                RunOutcome(False, f"spawn failed: {exc!r}", subtype="spawn_failed")
            )
        done = threading.Event()
        cancelled = threading.Event()
        runtime_prep.watch_cancel(cancel, proc, done, cancelled, settings.isolation)
        feeder = (
            feed_stdin(proc, transport.stdin_payload)
            if transport.stdin_payload is not None
            else None
        )
        phase_watchdog = ShellPhaseWatchdog(
            proc,
            idle_timeout_seconds=settings.phase_stall_timeout_seconds,
            read_pytest_progress=lambda: pytest_progress(pytest_progress_path),
            progress_directory=(
                pathlib.Path(env["AUTOP_TOOL_OUTPUT_DIR"])
                if env.get("AUTOP_TOOL_OUTPUT_DIR")
                else None
            ),
            # Codex emits command output only with item.completed: stop the
            # command's descendants first so that event can still arrive.
            await_command_completion=provider == "codex",
            concurrent_commands=provider == "codex",
            isolation=settings.isolation,
        )
        stderr_chunks: list[str] = []
        stderr_thread = threading.Thread(
            target=lambda: stderr_chunks.append(proc.stderr.read()), daemon=True
        )
        stderr_thread.start()
        timed_out = threading.Event()
        timeout_at: list[float] = []

        def kill_for_timeout() -> None:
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
        lines: list[str] = []
        state: dict = {
            "result": "",
            "turns": 0,
            "usage": {},
            "errors": [],
            "session_id": "",
            "model": model,
            "duration_ms": 0,
            "provider_retry_at": None,
            "last_gate": "",
            "terminal_reason": "",
        }
        # a7d0b2e (#470): the first and last lines' bounded shapes, for a start
        # failure. Spec 073: without the last one every Codex/Gemini session
        # read as an unknown stream, so a session that worked and stopped on
        # purpose (one Codex turn) was reported as `agent_start_failed`.
        first_event_type = ""
        last_event_type = ""
        last_row: dict | None = None
        try:
            for line in proc.stdout:
                lines.append(line)
                if codex_review_base:
                    continue
                try:
                    evt = json.loads(line)
                except ValueError:
                    first_event_type = first_event_type or "malformed"
                    continue
                last_event_type = stream_event_type(evt)
                first_event_type = first_event_type or last_event_type
                if isinstance(evt, dict):
                    if sink is not None and last_row is None:
                        last_row = _telemetry_row(state)
                    external_event(
                        provider, evt, state, sink, gate_watchdog, phase_watchdog
                    )
                    if sink is not None:
                        row = _telemetry_row(state)
                        # Spec 064: each repeated row becomes a stored detail event;
                        # compare from the initial state and emit only real changes.
                        if row != last_row:
                            sink.update(**row)
                            last_row = row
            proc.wait()
            if codex_review_base:
                state["result"] = "".join(lines).strip()
        finally:
            if token_broker is not None:
                token_broker.forget_session(proc.pid)
            done.set()
            timer.cancel()
            if gate_watchdog is not None:
                gate_watchdog.cancel()
            phase_watchdog.cancel()
        stderr_thread.join(timeout=5)
        if feeder is not None:
            feeder.join(timeout=5)
            if feeder.error is not None:
                log.warning("%s run: stdin feed failed: %r", provider, feeder.error)
        stderr = stderr_chunks[0] if stderr_chunks else ""
        stdout = "".join(lines)

        def dump() -> str:
            return runtime_prep.dump_run(
                settings,
                cwd,
                subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr),
            ).name

        if cancelled.is_set():
            return complete(
                RunOutcome(
                    False,
                    "cancelled by operator",
                    subtype="cancelled",
                    turns=state["turns"],
                    returncode=proc.returncode,
                    stderr_tail=stderr[-2000:],
                )
            )
        if gate_watchdog is not None and gate_watchdog.timed_out.is_set():
            gate_at = gate_watchdog.timeout_at or time.monotonic()
            return complete(
                RunOutcome(
                    False,
                    "pytest gate timeout",
                    subtype="gate_timeout",
                    turns=state["turns"],
                    returncode=proc.returncode,
                    stderr_tail=stderr[-2000:],
                    # b998e0b: kept in the local run log only (to_wire drops it).
                    stdout_tail=stdout[-2000:],
                    dump=dump(),
                    timeout_seconds=timeout_seconds,
                    last_state=last_runtime_state(lines),
                    last_gate="pytest",
                    provider_retry_at=state["provider_retry_at"],
                    elapsed_seconds=max(0, round(gate_at - started_at)),
                    gate_elapsed_seconds=gate_watchdog.gate_elapsed_seconds,
                    pytest_test=(
                        gate_watchdog.pytest_test or phase_watchdog.pytest_test
                    ),
                    phase_stall_seconds=phase_watchdog.stall_seconds,
                    phase_stall_command=phase_watchdog.stalled_command,
                    phase_stall_output=phase_watchdog.stalled_output,
                )
            )
        if phase_watchdog.timed_out.is_set():
            log.warning("%s shell phase stalled", provider)
            return complete(
                RunOutcome(
                    False,
                    "shell phase stalled",
                    subtype="phase_stall",
                    turns=state["turns"],
                    returncode=proc.returncode,
                    stderr_tail=stderr[-2000:],
                    stdout_tail=stdout[-2000:],
                    dump=dump(),
                    last_state=last_runtime_state(lines),
                    last_gate=state["last_gate"],
                    provider_retry_at=state["provider_retry_at"],
                    elapsed_seconds=max(
                        0,
                        round(
                            (phase_watchdog.timeout_at or time.monotonic()) - started_at
                        ),
                    ),
                    phase_stall_seconds=phase_watchdog.stall_seconds,
                    phase_stall_command=phase_watchdog.stalled_command,
                    phase_stall_output=phase_watchdog.stalled_output,
                    pytest_test=phase_watchdog.pytest_test,
                )
            )
        if timed_out.is_set():
            return complete(
                RunOutcome(
                    False,
                    "timeout",
                    subtype="timeout",
                    turns=state["turns"],
                    returncode=proc.returncode,
                    stderr_tail=stderr[-2000:],
                    dump=dump(),
                    timeout_seconds=timeout_seconds,
                    last_state=last_runtime_state(lines),
                    last_gate=state["last_gate"],
                    provider_retry_at=state["provider_retry_at"],
                    elapsed_seconds=max(
                        0,
                        round(
                            (timeout_at[0] if timeout_at else time.monotonic())
                            - started_at
                        ),
                    ),
                )
            )
        if is_stdin_invocation_fault(proc.returncode, stdout, stderr):
            name = dump()
            log.warning(
                "%s stdin invocation fault rc=%s → %s", provider, proc.returncode, name
            )
            return complete(
                stdin_invocation_fault_outcome(
                    returncode=proc.returncode,
                    stderr=stderr,
                    dump=name,
                    started_at=started_at,
                    turns=state["turns"],
                    errors=tuple(state["errors"]),
                    last_gate=state["last_gate"],
                    last_state=last_runtime_state(lines),
                    provider_retry_at=state["provider_retry_at"],
                )
            )
        ok = proc.returncode == 0 and bool(state["result"])
        dump_name = ""
        if not ok or capture_run_dump:
            # 23baf41: kept on success too when the caller classifies later.
            dump_name = dump()
        if not ok:
            log.warning("%s failed rc=%s → %s", provider, proc.returncode, dump_name)
        return complete(
            RunOutcome(
                ok,
                state["result"] or stdout[-2000:],
                subtype="success" if ok else "error_during_execution",
                turns=state["turns"],
                returncode=proc.returncode,
                terminal_reason=state["terminal_reason"],
                errors=tuple(state["errors"]),
                stdout_tail=stdout[-2000:],
                stderr_tail=stderr[-2000:],
                last_gate=state["last_gate"],
                first_event_type=first_event_type,
                last_event_type=last_event_type,
                dump=dump_name,
                provider_retry_at=state["provider_retry_at"],
                # 3ad2da6: the startup classifier needs the elapsed time here too.
                elapsed_seconds=max(0, int(time.monotonic() - started_at)),
            )
        )
