"""Workspace, environment and hook preparation for `run_agent`.

Split out of `runtime.py` (behaviour-neutral, to stay under the ~800-line
guideline before the shell-phase watchdog lands). Ported from dispatcher.py
`publish_guard_settings` (9855), `_dependency_install_guard_env` (9037),
`_resolve_agent_bin` (9021), `_tool_output_env` / `_sync_tool_output_telemetry`
(1418), `ensure_trusted` / `prepare_runtime` (1535), `_dump_run` (11006); the
cancel watcher replaces the core's process registry (see `runtime.py`).
Hook/helper environment names are `AUTOP_*` (D19); semantics unchanged.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from contextlib import suppress

from autop_runner.credentials.broker import TokenBroker
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import EventSink
from autop_runner.isolation import SHARED, Isolation

log = logging.getLogger("autop.runner.agent")

PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLISH_GUARD = PACKAGE_ROOT / "hooks" / "publish_guard.sh"
PRE_PR_REVIEW_GUARD = PACKAGE_ROOT / "hooks" / "pre_pr_review_guard.sh"
TOOLS_DIR = PACKAGE_ROOT / "tools"
CLAUDE_JSON = pathlib.Path("~/.claude.json").expanduser()
PRE_PR_REVIEW_GUARD_ENV_KEYS = frozenset(
    {"AUTOP_PRE_PR_REVIEW_GUARD_SCOPE", "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR"}
)
TOOL_OUTPUT_INSTRUCTION = """For high-volume shell, diff, log, and JSON reads,
you MUST run `autop-tool-output <command...>` rather than the command directly.
It returns bounded head/error/tail context, saves the complete result in the job
evidence directory, and collapses an unchanged repeat to a reference. Use that
evidence path for more detail: the reference is an absolute path, so read it
directly and never search the filesystem for it. Small ordinary commands may run
directly.

Always use the wrapper for test suites and other long-running verification
commands, including pytest, npm test and pnpm test. For example:
`autop-tool-output .venv/bin/pytest -v`
Use a progress-emitting reporter: pytest -v, Playwright --reporter=line,
Vitest --reporter=verbose, or the repository's equivalent. For long individual
tests, emit meaningful progress from the test itself. Never add fake heartbeat
output to keep a stuck test alive.
Put environment assignments before the wrapper, e.g.
`CI=true autop-tool-output npm test`.
Run each verification command as a separate shell tool call; do not pipe it
through head/tail/grep or redirect its output, including inside a wrapped shell.
The wrapper already bounds output and preserves the command's exit status.
It also records real output progress for the runner's inactivity watchdog;
buffered pipelines hide that progress and can cause a false shell-phase stall.
A larger shell-tool timeout does not override the inactivity watchdog.
Run verification in the foreground of the shell tool call: never request
background execution for it (for example the Bash tool's `run_in_background`
option), never append `&`, and never detach it with nohup or a task tool. If a
command may run long, set the shell tool's own timeout within its supported
maximum instead of detaching it. Claude background tasks are disabled in this
run; its foreground shell timeout allows the runner's remaining job budget.
The wrapper emits its bounded result only when the command exits, so wait
for that tool result: the command's actual completion and exit status decide
whether verification passed. Never poll the wrapper's output or evidence files,
or loop searching output for words such as passed, failed or error, as a
substitute for that completion."""
_trust_lock = threading.Lock()
_SESSION_GATE = (
    "import os,sys;"
    "fd=int(sys.argv[1]);"
    "ready=os.read(fd,1);"
    "os.close(fd);"
    "os._exit(127) if ready!=b'1' else None;"
    "os.execvpe(sys.argv[2],sys.argv[2:],os.environ)"
)


# ── guard/hook wiring ────────────────────────────────────────────────────────


def pre_pr_review_guard_scope(repo: str, branch: str) -> str:
    return f"{repo}#{branch}"


def pre_pr_review_guard_env(
    settings: RuntimeSettings, repo: str, branch: str
) -> dict[str, str]:
    """Non-secret attempt state made available only to Claude implement runs."""
    return {
        "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": pre_pr_review_guard_scope(repo, branch),
        "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": str(settings.state_dir / "guards"),
    }


def clear_pre_pr_review_guard_budget(
    settings: RuntimeSettings, repo: str, branch: str
) -> None:
    """Best-effort reset when an implement attempt is restarted or published.

    A missing counter is the ordinary case; any other failure means the next
    session inherits a stale count, so it is logged, never silent.
    """
    scope_hex = pre_pr_review_guard_scope(repo, branch).encode().hex()
    counter = settings.state_dir / "guards" / f"autop-pre-pr-review-{scope_hex}"
    try:
        counter.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("pre-PR guard budget reset failed for %s#%s: %r", repo, branch, exc)


def publish_guard_settings(
    *,
    pre_pr_review: bool = False,
    publish: bool = True,
    verification: bool = False,
    review: bool = False,
) -> str:
    """Inline `--settings` JSON for publication and verification guards.

    The Stop hook refuses the stop while the worktree holds uncommitted or
    unpushed work; it self-limits and fails open (hooks/publish_guard.sh). The
    Review-before-PR is implement-only; observable verification is required in
    every tracked Claude run, including read-only reviews without a Stop hook.
    A read-only reviewer also gets `review_bash_guard` (R048): no machine-wide
    crawl and no GitHub read of another repository.
    """
    hooks: dict = (
        {"Stop": [{"hooks": [{"type": "command", "command": str(PUBLISH_GUARD)}]}]}
        if publish
        else {}
    )
    if pre_pr_review:
        hooks["PreToolUse"] = [
            {
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": str(PRE_PR_REVIEW_GUARD)}],
            }
        ]
    if verification:
        hooks.setdefault("PreToolUse", []).append(
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": shlex.join(
                            [sys.executable, str(TOOLS_DIR / "verification_guard.py")]
                        ),
                    }
                ],
            }
        )
    if review:
        hooks.setdefault("PreToolUse", []).append(
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": shlex.join(
                            [sys.executable, str(TOOLS_DIR / "review_bash_guard.py")]
                        ),
                    }
                ],
            }
        )
    return json.dumps({"hooks": hooks})


# ── workspace and environment preparation ────────────────────────────────────


def popen_registered_session(
    cmd: list[str],
    *,
    token_broker: TokenBroker | None,
    isolation: Isolation = SHARED,
    **kwargs: object,
) -> subprocess.Popen:
    """Start an agent only after its new session is admitted by its broker."""
    if token_broker is None:
        return subprocess.Popen(cmd, **kwargs)

    gate_reader, gate_writer = os.pipe()
    proc: subprocess.Popen | None = None
    registered = False
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-P",
                "-c",
                _SESSION_GATE,
                str(gate_reader),
                *cmd,
            ],
            pass_fds=(gate_reader,),
            **kwargs,
        )
        os.close(gate_reader)
        gate_reader = -1
        token_broker.register_session(proc.pid)
        registered = True
        os.write(gate_writer, b"1")
        return proc
    except Exception:
        if proc is not None:
            if registered:
                token_broker.forget_session(proc.pid)
            isolation.kill_process(proc)
        raise
    finally:
        if gate_reader >= 0:
            os.close(gate_reader)
        os.close(gate_writer)


def resolve_agent_bin(
    settings: RuntimeSettings, provider: str, env: dict
) -> str | None:
    """Resolve provider CLIs under a service manager as well as a shell."""
    override = settings.provider_bins.get(provider)
    if override:
        return override if os.access(override, os.X_OK) else None
    found = shutil.which(provider, path=env.get("PATH")) or shutil.which(provider)
    if found:
        return found
    defaults = {"codex": "~/.local/bin/codex", "kimi": "~/.kimi-code/bin/kimi"}
    fallback = os.path.expanduser(defaults.get(provider, ""))
    return fallback if fallback and os.access(fallback, os.X_OK) else None


def dependency_install_guard_env(
    settings: RuntimeSettings, env: dict, guard_dir: pathlib.Path
) -> dict:
    """Prepend wrappers for package-store-mutating commands (pnpm/npm/pip).

    The wrappers get absolute paths to the real executable and the lock, so an
    agent's shell cannot redirect a lock acquisition; non-install forms exec the
    real tool unchanged.
    """
    lock_path = settings.state_dir / "dependency-install.lock"
    wrapper = TOOLS_DIR / "dependency_guard.py"
    for name in ("pnpm", "npm", "pip", "pip3"):
        real = shutil.which(name, path=env.get("PATH")) or shutil.which(name)
        if real is None:
            continue
        path = guard_dir / name
        path.write_text(
            "#!/bin/sh\nexec "
            f"{shlex.quote(sys.executable)} {shlex.quote(str(wrapper))} "
            f"{shlex.quote(real)} {shlex.quote(str(lock_path))} "
            f'{settings.dependency_install_idle_timeout_seconds} "$@"\n'
        )
        path.chmod(0o750 if settings.isolation.separate else 0o700)
    return {**env, "PATH": str(guard_dir) + os.pathsep + env.get("PATH", "")}


def tool_output_env(
    settings: RuntimeSettings, env: dict, evidence_key: str | None
) -> tuple[dict, pathlib.Path | None]:
    """Expose the capture command only to tracked runs, never globally."""
    if not evidence_key:
        return env, None
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", evidence_key)[:64]
    directory = settings.runs_dir / "tool-output" / safe
    guard_log = directory / "guard-refusals.jsonl"
    bin_dir = directory / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if settings.isolation.separate:
        directory.chmod(0o2770)
        bin_dir.chmod(0o2750)
    if env.get("AUTOP_GUARD_LOG") != str(guard_log):
        with suppress(OSError):
            guard_log.unlink(missing_ok=True)
    wrapper = bin_dir / "autop-tool-output"
    wrapper.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
        f'{shlex.quote(str(TOOLS_DIR / "tool_output.py"))} "$@"\n'
    )
    wrapper.chmod(0o750 if settings.isolation.separate else 0o700)
    return {
        **env,
        "AUTOP_TOOL_OUTPUT_DIR": str(directory),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": str(settings.tool_output_max_bytes),
        "AUTOP_TOOL_OUTPUT_HEAD_BYTES": str(settings.tool_output_head_bytes),
        "AUTOP_GUARD_LOG": str(guard_log),
        "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
    }, directory


def sync_tool_output_telemetry(
    sink: EventSink | None, directory: pathlib.Path | None
) -> None:
    if sink is None or directory is None:
        return
    try:
        summary = json.loads((directory / "summary.json").read_text())
        sink.update(tool_output_bytes_saved=max(0, int(summary["bytes_saved"])))
    except (KeyError, ValueError, TypeError, OSError):
        return


def ensure_trusted(path: pathlib.Path) -> None:
    """Mark `path` a trusted Claude Code workspace so a headless run honours the
    repo's committed `.claude/settings.json` allowlist (otherwise the agent
    silently loses it and burns turns on permission denials). Idempotent."""
    key = str(path)
    with _trust_lock:
        try:
            data = json.loads(CLAUDE_JSON.read_text()) if CLAUDE_JSON.exists() else {}
        except (json.JSONDecodeError, OSError) as exc:
            log.warning(
                "ensure_trusted: could not read %s: %r; skipping", CLAUDE_JSON, exc
            )
            return
        entry = data.setdefault("projects", {}).setdefault(key, {})
        if entry.get("hasTrustDialogAccepted"):
            return
        entry["hasTrustDialogAccepted"] = True
        tmp = CLAUDE_JSON.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(CLAUDE_JSON)
        log.info("ensure_trusted: trusted %s", key)


def prepare_runtime(provider: str, path: pathlib.Path) -> None:
    """Runtime-specific workspace preparation immediately before spawn."""
    if provider != "claude":
        return
    ensure_trusted(path)
    dot_git = path / ".git"
    if not dot_git.is_file():
        return
    try:
        marker, separator, raw_git_dir = dot_git.read_text().strip().partition(":")
    except OSError:
        return
    if marker != "gitdir" or not separator or not raw_git_dir.strip():
        return
    git_dir = pathlib.Path(raw_git_dir.strip())
    if not git_dir.is_absolute():
        git_dir = (path / git_dir).resolve()
    # Standard worktree marker: <base>/.git/worktrees/<name>.
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        ensure_trusted(git_dir.parent.parent.parent)


def dump_run(
    settings: RuntimeSettings, cwd: pathlib.Path, p: subprocess.CompletedProcess
) -> pathlib.Path:
    """Persist a failed run's FULL stdout+stderr locally (it never leaves the
    machine; only its basename is reported)."""
    settings.runs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    path = settings.runs_dir / f"{pathlib.Path(cwd).name}-{ts}.log"
    path.write_text(
        f"# rc={p.returncode}\n\n=== STDOUT ===\n{p.stdout or ''}\n\n"
        f"=== STDERR ===\n{p.stderr or ''}\n"
    )
    return path


def watch_cancel(
    cancel: threading.Event | None,
    proc,
    done: threading.Event,
    cancelled: threading.Event,
    isolation: Isolation = SHARED,
) -> None:
    """Kill the child's process group when `cancel` is set before it exits."""
    if cancel is None:
        return

    def watch() -> None:
        while not done.is_set():
            if cancel.wait(0.2):
                cancelled.set()
                with suppress(ProcessLookupError, PermissionError):
                    isolation.signal_process_group(proc.pid, signal.SIGKILL)
                return

    threading.Thread(target=watch, daemon=True).start()
