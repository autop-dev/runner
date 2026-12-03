"""Codex retrospective analyst without an execution environment (control C11).

Use the customer's unmodified CLI and its own login, over private stdio RPC.
No clone, token broker, shell, or filesystem environment is supplied. Inherited
MCP servers are disabled before creating the thread; the thread's actual MCP
inventory must acknowledge every server disabled before evidence reaches a turn.
Hooks, plugins, Apps, web, skills, memories, and delegation are disabled. Any
unexpected tool/request event aborts. This is separate from the coding runtime,
which intentionally grants execution and publication capabilities.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress

from autop_runner.executor.diagnostics import bounded_diagnostic
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import AgentConfig
from autop_runner.executor.runtime_prep import watch_cancel
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.executor.telemetry import EventSink

# 0.160.0 exposes and acknowledges empty thread/turn environment selections.
MIN_CODEX_VERSION = (0, 160, 0)
_DISABLED_FEATURES = (
    "apps",
    "plugins",
    "remote_plugin",
    "hooks",
    "shell_tool",
    "view_image",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "in_app_local_automation",
    "image_generation",
    "multi_agent",
    "multi_agent_v2",
    "agent_message_board",
    "memories",
    "goals",
    "code_mode",
    "code_mode_host",
    "skill_search",
    "skill_mcp_dependency_install",
    "workspace_dependencies",
    "tool_suggest",
    "request_permissions_tool",
    "deferred_executor",
    "token_budget",
    "sleep_tool",
    "current_time_reminder",
    "send_message_to_user_async",
    "step_model_switching",
    "reasoning_effort_override",
)


# Codex's own summary when bubblewrap cannot create user namespaces, which
# Docker's default seccomp profile denies. In the runner container that
# container is the boundary and the analyst has no tools, so this one warning,
# matched exactly, does not fail isolation there (operator choice, R035).
CONTAINER_SANDBOX_WARNING = (
    "Codex's Linux sandbox uses bubblewrap and needs access to create user namespaces."
)


def _tolerated_warnings() -> frozenset[str]:
    if os.environ.get("AUTOP_EXECUTION") == "container":
        return frozenset({CONTAINER_SANDBOX_WARNING})
    return frozenset()


class _Fault(Exception):
    def __init__(
        self, message: str, subtype: str = "analyst_isolation_failed", turns: int = 0
    ):
        super().__init__(message)
        self.subtype = subtype
        self.turns = turns


# A caller's dynamic tools: name and arguments in, (success, text) out.
ToolCall = Callable[[object, object], tuple[bool, str]]


def _command(
    binary: str, cwd: pathlib.Path, disabled: Sequence[str] = _DISABLED_FEATURES
) -> list[str]:
    overrides = [
        *(f"features.{name}=false" for name in disabled),
        "features.skip_host_skill_discovery=true",
        'web_search="disabled"',
        'model_provider="openai"',
        "tools.update_plan.enabled=false",
        "tools.experimental_request_user_input.enabled=false",
        "project_doc_max_bytes=0",
        "notify=[]",
        "analytics.enabled=false",
        'approval_policy="never"',
        'sandbox_mode="read-only"',
        f"sqlite_home={json.dumps(str(cwd / 'state'))}",
        f"log_dir={json.dumps(str(cwd / 'logs'))}",
    ]
    return [
        binary,
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        *(arg for value in overrides for arg in ("-c", value)),
    ]


class _Server:
    def __init__(
        self,
        proc,
        sink: EventSink,
        call_tool: ToolCall | None = None,
        max_turns: int = 0,
    ):
        self.proc = proc
        self.sink = sink
        self.call_tool = call_tool
        self.max_turns = max_turns
        self.steps = 0
        self.sequence = 0
        self.result = ""
        self.terminal: dict | None = None
        self.tolerated = _tolerated_warnings()

    def send(self, value: dict) -> None:
        self.proc.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def receive(self) -> dict:
        line = self.proc.stdout.readline(1_048_577)
        if not line:
            raise _Fault(
                "Codex app-server closed before completing analysis",
                "completion_missing",
            )
        if len(line) > 1_048_576:
            raise _Fault("Codex app-server RPC message exceeded the analyst limit")
        try:
            msg = json.loads(line)
        except ValueError as exc:
            raise _Fault("Codex app-server returned malformed RPC") from exc
        if not isinstance(msg, dict):
            raise _Fault("Codex app-server returned malformed RPC")
        # This client never grants approval; it runs only its own dynamic
        # tools, through the caller's guard.
        if "method" in msg and "id" in msg:
            params = msg.get("params")
            if (
                self.call_tool is None
                or msg["method"] != "item/tool/call"
                or not isinstance(params, dict)
            ):
                raise _Fault("Codex analyst requested a tool or additional permissions")
            # As Claude's `--max-turns`: each tool call is one turn of the
            # prompt's budget, and one turn must remain for the answer.
            self.steps += 1
            if self.max_turns and self.steps >= self.max_turns:
                raise _Fault(
                    f"Codex analyst hit the {self.max_turns}-turn cap",
                    "error_max_turns",
                    self.max_turns,
                )
            ok, text = (
                self.call_tool(params.get("tool"), params.get("arguments"))
                if params.get("namespace") is None
                else (False, "unknown tool")
            )
            self.send(
                {
                    "id": msg["id"],
                    "result": {
                        "contentItems": [{"type": "inputText", "text": text}],
                        "success": ok,
                    },
                }
            )
            return msg
        if "method" in msg:
            self.notification(msg)
        return msg

    def request(self, method: str, params: dict) -> dict:
        self.sequence += 1
        request_id = self.sequence
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            msg = self.receive()
            if msg.get("id") != request_id:
                continue
            if "error" in msg:
                detail = bounded_diagnostic(
                    str((msg.get("error") or {}).get("message") or "RPC rejected")
                )
                raise _Fault(f"Codex {method} failed: {detail}", "runtime_error")
            result = msg.get("result")
            if not isinstance(result, dict):
                raise _Fault("Codex app-server omitted the RPC result")
            return result

    def notification(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            raise _Fault("Codex app-server returned malformed notification parameters")
        if method in {"item/started", "item/completed"}:
            item = params.get("item") or {}
            kind = item.get("type")
            allowed = {"userMessage", "agentMessage", "reasoning"}
            if self.call_tool is not None:
                allowed.add("dynamicToolCall")
            if kind not in allowed:
                raise _Fault("Codex analyst reported unexpected tool activity")
            if (
                method == "item/completed"
                and kind == "agentMessage"
                and item.get("phase") in (None, "final_answer")
            ):
                self.result = str(item.get("text") or "")
        elif method == "thread/tokenUsage/updated":
            usage = (params.get("tokenUsage") or {}).get("total") or {}
            self.sink.update(
                input_tokens=usage.get("inputTokens", 0),
                output_tokens=usage.get("outputTokens", 0),
                cache_read_tokens=usage.get("cachedInputTokens", 0),
            )
        elif method == "turn/completed":
            self.terminal = params.get("turn") or {}
        elif method == "model/rerouted":
            raise _Fault("Codex analyst rerouted the configured model")
        elif method == "configWarning":
            summary = str(params.get("summary") or "")
            if summary in self.tolerated and not params.get("details"):
                self.sink.activity(f"accepted Codex warning: {summary}")
                return
            # The warning is Codex's own text, never the model's: name it, or
            # the failure cannot be told apart from a real isolation breach.
            said = bounded_diagnostic(summary, 240)
            raise _Fault(
                "Codex could not apply the analyst configuration without warnings"
                + (f": {said}" if said else "")
            )
        elif method == "error" and not params.get("willRetry"):
            error = params.get("error") or {}
            raise _Fault(
                bounded_diagnostic(
                    str(error.get("message") or "Codex analysis failed")
                ),
                "runtime_error",
            )

    def mcp_names(self, thread_id: str | None = None) -> list[str]:
        names: list[str] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(32):
            result = self.request(
                "mcpServerStatus/list",
                {
                    "threadId": thread_id,
                    "detail": "toolsAndAuthOnly",
                    "limit": 100,
                    "cursor": cursor,
                },
            )
            data = result.get("data")
            if not isinstance(data, list):
                raise _Fault("Codex omitted its MCP inventory")
            for entry in data:
                name = entry.get("name") if isinstance(entry, dict) else None
                if not isinstance(name, str) or not name or len(name) > 256:
                    raise _Fault("Codex returned malformed MCP inventory")
                if thread_id and (
                    entry.get("runtimeStatus") == "disabled"
                    and entry.get("tools") == {}
                    and entry.get("resources") == []
                    and entry.get("resourceTemplates") == []
                ):
                    continue
                names.append(name)
            cursor = result.get("nextCursor")
            if cursor is None:
                return names
            if not isinstance(cursor, str) or cursor in seen:
                break
            seen.add(cursor)
        raise _Fault("Codex MCP inventory exceeded the analyst limit")


def _kill(proc) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def run_codex_analyst(
    cwd: pathlib.Path,
    prompt: str,
    *,
    settings: RuntimeSettings,
    cfg: AgentConfig,
    env: dict[str, str],
    sink: EventSink,
    cancel: threading.Event,
    tools: Sequence[dict] = (),
    call_tool: ToolCall | None = None,
    follow_up: Callable[[str], str | None] | None = None,
) -> RunOutcome:
    """`tools` and `call_tool` give the analyst the caller's dynamic tools
    (Codex routes them through its code-mode host, so that host stays on);
    `follow_up` maps a turn's final message to the next prompt of the same
    thread, or None to finish."""
    if cfg.extra_args or cfg.backend:
        return RunOutcome(
            False,
            "Codex retro arguments/backends cannot override analyst isolation",
            subtype="analyst_isolation_failed",
        )
    if cancel.is_set():
        return RunOutcome(False, "analysis cancelled", subtype="cancelled")
    binary = settings.provider_bins.get("codex", "codex")
    started = time.monotonic()
    try:
        version = subprocess.run(
            [binary, "--version"],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=min(10, settings.job_timeout_seconds),
            check=False,
        )
        matched = re.fullmatch(
            r"codex(?:-cli)?\s+(\d+)\.(\d+)\.(\d+)\s*", version.stdout
        )
        if (
            version.returncode
            or not matched
            or tuple(map(int, matched.groups())) < MIN_CODEX_VERSION
        ):
            raise _Fault("Codex retro requires CLI 0.160.0 or newer")
        disabled = (
            tuple(f for f in _DISABLED_FEATURES if f != "code_mode_host")
            if tools
            else _DISABLED_FEATURES
        )
        proc = subprocess.Popen(
            _command(binary, cwd, disabled),
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except _Fault as exc:
        return RunOutcome(False, str(exc), subtype=exc.subtype)
    except subprocess.TimeoutExpired:
        return RunOutcome(
            False,
            "Codex analyst startup timed out",
            subtype="timeout",
            timeout_seconds=settings.job_timeout_seconds,
        )
    except OSError:
        return RunOutcome(
            False, "Codex analyst could not start", subtype="spawn_failed"
        )
    done, cancelled, timed_out = threading.Event(), threading.Event(), threading.Event()
    watch_cancel(cancel, proc, done, cancelled)

    def timeout() -> None:
        if done.is_set():
            return
        timed_out.set()
        _kill(proc)

    timer = threading.Timer(
        max(0.01, settings.job_timeout_seconds - (time.monotonic() - started)), timeout
    )
    timer.start()
    try:
        server = _Server(proc, sink, call_tool if tools else None, cfg.max_turns)
        server.request(
            "initialize",
            {
                "clientInfo": {"name": "autop_retro", "version": "0.0.1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        server.send({"method": "initialized", "params": {}})
        # Inventory contains server names/status, never provider credentials.
        # Override each inherited server: an empty table would merge, not erase.
        config = {
            "mcp_servers": {name: {"enabled": False} for name in server.mcp_names()}
        }
        response = server.request(
            "thread/start",
            {
                "model": cfg.model,
                "modelProvider": "openai",
                "cwd": str(cwd),
                "ephemeral": True,
                "environments": [],
                "runtimeWorkspaceRoots": [],
                "dynamicTools": list(tools),
                "selectedCapabilityRoots": [],
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "allowProviderModelFallback": False,
                "config": config,
            },
        )
        thread = response.get("thread") or {}
        if thread.get("environments") != [] or thread.get("ephemeral") is not True:
            raise _Fault(
                "Codex did not acknowledge an ephemeral analyst without environments"
            )
        if cfg.model and response.get("model") != cfg.model:
            raise _Fault("Codex did not select the configured analyst model")
        if response.get("modelProvider") != "openai":
            raise _Fault("Codex did not select its native OpenAI provider")
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise _Fault("Codex omitted its analyst thread ID")
        if server.mcp_names(thread_id):
            raise _Fault("Codex analyst still has inherited MCP servers")
        sink.update(model=response.get("model"), session_id=thread_id)
        turns = 0
        while prompt is not None:
            server.result, server.terminal, server.steps = "", None, 0
            server.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "environments": [],
                    "runtimeWorkspaceRoots": [],
                    "input": [{"type": "text", "text": prompt}],
                    "effort": cfg.effort,
                    "approvalPolicy": "never",
                },
            )
            while server.terminal is None:
                server.receive()
            if server.terminal.get("status") != "completed":
                detail = str(
                    (server.terminal.get("error") or {}).get("message")
                    or "Codex analysis did not complete"
                )
                raise _Fault(bounded_diagnostic(detail), "runtime_error")
            turns += 1
            prompt = follow_up(server.result) if follow_up else None
            if prompt is not None and cancel.is_set():
                raise _Fault("analysis cancelled", "cancelled")
        elapsed = time.monotonic() - started
        sink.update(num_turns=turns, duration_ms=int(elapsed * 1000))
        return RunOutcome(
            True,
            server.result,
            subtype="success",
            turns=turns,
            elapsed_seconds=int(elapsed),
        )
    except (_Fault, OSError, ValueError, TypeError, AttributeError) as exc:
        if cancelled.is_set() or cancel.is_set():
            return RunOutcome(False, "analysis cancelled", subtype="cancelled")
        if timed_out.is_set():
            return RunOutcome(
                False,
                "Codex analyst timed out",
                subtype="timeout",
                timeout_seconds=settings.job_timeout_seconds,
            )
        if isinstance(exc, _Fault):
            return RunOutcome(False, str(exc), subtype=exc.subtype, turns=exc.turns)
        return RunOutcome(False, "Codex analyst RPC failed", subtype="runtime_error")
    finally:
        done.set()
        timer.cancel()
        _kill(proc)
        proc.wait(timeout=5)
        proc.stdin.close()
        proc.stdout.close()
