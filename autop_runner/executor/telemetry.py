"""Stream-json projection: what the run is doing, and what it actually landed.

Ported from dispatcher.py `_describe_tool` (8380), `_describe_message` (8429),
`_usage_totals` (8444), `_valid_provider_retry_at` / `_runtime_provider_retry_at`
(8690), `_subagent_reported_findings` / `_track_review_subagent` /
`_track_direct_report_findings` (8743), `_track_event` (8904; its shell-phase
feed from core a7a5bd3/8197c16) and
`_stream_event_type` (9002).

The one structural change: the core wrote live job metadata with
`jobs.update(job_key, …)` / `jobs.add_activity(job_key, …)`. Here those calls go
to an `EventSink`, which the worker turns into protocol events (sequenced,
redacted, flushed each heartbeat). `sink is None` plays the role of the core's
`job_key is None` (untracked runs).
"""

from __future__ import annotations

import json
import math
import pathlib
import re
from typing import Any, Protocol

from autop_runner.executor.diagnostics import redact_diagnostic
from autop_runner.executor.outcome import gate_from_command

CLAUDE_PROJECTS = pathlib.Path("~/.claude/projects").expanduser()
SUBAGENT_TRANSCRIPT_MAX_BYTES = 32 * 1024 * 1024
SUBAGENT_TRANSCRIPT_MAX_EVENTS = 100_000
SUBAGENT_TRANSCRIPT_MAX_FILES = 256
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


class EventSink(Protocol):
    """Where live run telemetry goes (the core's `jobs.update`/`add_activity`)."""

    def update(self, **fields: Any) -> None: ...

    def activity(self, line: str) -> None: ...


class ListSink:
    """In-memory sink for tests and untracked callers that still want a record."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.lines: list[str] = []

    def update(self, **fields: Any) -> None:
        self.updates.append(fields)

    def activity(self, line: str) -> None:
        self.lines.append(line)

    def merged(self) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for fields in self.updates:
            merged.update(fields)
        return merged


def describe_tool(name: str, inp: dict) -> str:
    """One human-readable line for a tool_use block (activity feed)."""
    if name == "Bash":
        return f"$ {inp.get('description') or (inp.get('command') or '').strip()}"
    if name in ("Edit", "Write", "Read", "NotebookEdit"):
        return f"{name} {inp.get('file_path') or inp.get('notebook_path', '')}"
    if name in ("Grep", "Glob"):
        return f"{name} {inp.get('pattern', '')}"
    if name in ("Task", "Agent"):
        return f"{name}: {inp.get('description', '')}"
    if name == "TodoWrite":
        todos = inp.get("todos") or []
        doing = next(
            (t.get("content", "") for t in todos if t.get("status") == "in_progress"),
            "",
        )
        return f"plan: {doing}" if doing else "plan updated"
    if name in ("WebFetch", "WebSearch"):
        return f"{name} {inp.get('url') or inp.get('query', '')}"
    return f"{name} {json.dumps(inp, ensure_ascii=False)}"


def describe_message(msg: dict) -> list[str]:
    """Activity lines for one assistant message: tool calls and said text."""
    out = []
    for block in msg.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            out.append(
                describe_tool(block.get("name", "?"), block.get("input") or {})[:160]
            )
        elif block.get("type") == "text" and (block.get("text") or "").strip():
            out.append("\N{SPEECH BALLOON} " + " ".join(block["text"].split())[:160])
    return out


def usage_totals(usage_by_id: dict) -> dict:
    """Sum per-API-call usage (keyed by message id: never double-counted)."""
    tot = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }
    for u in usage_by_id.values():
        tot["input_tokens"] += u.get("input_tokens", 0) or 0
        tot["output_tokens"] += u.get("output_tokens", 0) or 0
        tot["cache_read_tokens"] += u.get("cache_read_input_tokens", 0) or 0
        tot["cache_creation_tokens"] += u.get("cache_creation_input_tokens", 0) or 0
    return tot


def valid_provider_retry_at(value) -> float | None:
    """A usable Unix timestamp, rejecting malformed runtime metadata."""
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp > 0 else None


def runtime_provider_retry_at(evt: dict) -> float | None:
    """Read reset metadata only from runtime-owned exhaustion structures."""
    event_type = evt.get("type")
    if event_type not in {"error", "turn.failed", "rate_limit_event", "result"}:
        return None
    parent_status = str(evt.get("status") or "").strip().lower()
    result_subtype = str(evt.get("subtype") or "").strip().lower()
    failed_result = event_type == "result" and (
        evt.get("is_error") is True
        or result_subtype.startswith(("error", "fail"))
        or bool(evt.get("terminal_reason"))
    )
    containers = [evt]
    for key in ("rate_limit_info", "error"):
        value = evt.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        # A reset reported while the request was allowed is quota telemetry,
        # not evidence that this failure was exhaustion.
        status = str(container.get("status") or "").strip().lower()
        if not status:
            status = parent_status
        if not status and (event_type in {"error", "turn.failed"} or failed_result):
            status = "rejected"
        if status not in {"rejected", "exhausted"}:
            continue
        for key in (
            "provider_retry_at",
            "retry_at",
            "reset_at",
            "resets_at",
            "resetsAt",
        ):
            timestamp = valid_provider_retry_at(container.get(key))
            if timestamp is not None:
                return timestamp
    return None


def subagent_reported_findings(
    session_id: str, agent_id: str, projects: pathlib.Path | None = None
) -> bool:
    """Validate a completed review Agent against its isolated transcript.

    IDs are restricted before becoming glob/path components because both
    values originate in runtime output.
    """
    if not _SAFE_ID.fullmatch(session_id) or not _SAFE_ID.fullmatch(agent_id):
        return False
    projects = projects or CLAUDE_PROJECTS
    pattern = f"*/{session_id}/subagents/agent-{agent_id}.jsonl"
    transcript_bytes = 0
    transcript_events = 0
    transcript_files = 0
    for transcript in projects.glob(pattern):
        transcript_files += 1
        if transcript_files > SUBAGENT_TRANSCRIPT_MAX_FILES:
            return False
        try:
            high_level_tools: set[str] = set()
            with transcript.open("rb") as source:
                while True:
                    remaining = SUBAGENT_TRANSCRIPT_MAX_BYTES - transcript_bytes
                    line = source.readline(remaining + 1)
                    if not line:
                        break
                    transcript_bytes += len(line)
                    if transcript_bytes > SUBAGENT_TRANSCRIPT_MAX_BYTES:
                        return False
                    if not line.strip():
                        continue
                    transcript_events += 1
                    if transcript_events > SUBAGENT_TRANSCRIPT_MAX_EVENTS:
                        return False
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                    message = event.get("message") or {}
                    if not isinstance(message, dict):
                        continue
                    content = message.get("content") or []
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        tool_input = block.get("input") or {}
                        if (
                            block.get("type") == "tool_use"
                            and block.get("name") == "ReportFindings"
                            and isinstance(block.get("id"), str)
                            and isinstance(tool_input, dict)
                            and tool_input.get("level") == "high"
                        ):
                            high_level_tools.add(block["id"])
                    result = (
                        event.get("tool_use_result") or event.get("toolUseResult") or {}
                    )
                    if (
                        not isinstance(result, dict)
                        or result.get("status") != "completed"
                    ):
                        continue
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_result"
                            and block.get("tool_use_id") in high_level_tools
                        ):
                            return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def track_review_subagent(evt: dict, landed: dict) -> bool:
    """Track real parent Agent/result linkage and validate subagent evidence."""
    session_id = evt.get("session_id")
    if isinstance(session_id, str) and session_id:
        landed["_session_id"] = session_id
    message = evt.get("message") or {}
    content = (message.get("content") or []) if isinstance(message, dict) else []
    if not isinstance(content, list):
        content = []
    if evt.get("type") == "assistant":
        review_tools = landed.setdefault("_review_agent_tools", set())
        for block in content:
            if not isinstance(block, dict):
                continue
            tool_input = block.get("input") or {}
            if (
                block.get("type") == "tool_use"
                and block.get("name") == "Agent"
                and isinstance(tool_input, dict)
                and tool_input.get("subagent_type") == "code-reviewer"
                and isinstance(block.get("id"), str)
            ):
                review_tools.add(block["id"])
    elif evt.get("type") == "user":
        review_tools = landed.get("_review_agent_tools", set())
        result = evt.get("tool_use_result") or evt.get("toolUseResult") or {}
        if not isinstance(result, dict) or result.get("status") != "completed":
            return False
        agent_id = result.get("agentId") or result.get("agent_id")
        if not isinstance(agent_id, str):
            return False
        linked = any(
            isinstance(block, dict)
            and block.get("type") == "tool_result"
            and block.get("tool_use_id") in review_tools
            for block in content
        )
        if linked:
            session_id = landed.get("_session_id")
            return isinstance(session_id, str) and subagent_reported_findings(
                session_id, agent_id
            )
    return False


def track_direct_report_findings(evt: dict, landed: dict) -> bool:
    """Require a successful high-level tool result before recording review."""
    message = evt.get("message") or {}
    content = (message.get("content") or []) if isinstance(message, dict) else []
    if not isinstance(content, list):
        return False
    if evt.get("type") == "assistant":
        pending = landed.setdefault("_report_findings_tools", set())
        for block in content:
            if not isinstance(block, dict):
                continue
            tool_input = block.get("input") or {}
            if (
                block.get("type") == "tool_use"
                and block.get("name") == "ReportFindings"
                and isinstance(block.get("id"), str)
                and isinstance(tool_input, dict)
                and tool_input.get("level") == "high"
            ):
                pending.add(block["id"])
        return False
    if evt.get("type") != "user":
        return False
    pending = landed.get("_report_findings_tools", set())
    matched = {
        block.get("tool_use_id")
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and block.get("tool_use_id") in pending
    }
    pending.difference_update(matched)
    result = evt.get("tool_use_result") or evt.get("toolUseResult") or {}
    return (
        bool(matched)
        and isinstance(result, dict)
        and result.get("status") == "completed"
    )


def review_stream_text(evt: dict) -> tuple[str, ...]:
    """Emitted native-review text, never treated as a verdict (core 99ef7f8
    `_review_stream_text`)."""
    if evt.get("type") != "assistant":
        return ()
    message = evt.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else []
    if not isinstance(content, list):
        return ()
    return tuple(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"].strip()
    )


def _tool_result_texts(output) -> tuple[str, ...]:
    """The text fragments of one Claude `tool_result` content value."""
    if isinstance(output, str):
        return (output,)
    if not isinstance(output, list):
        return ()
    return tuple(
        item if isinstance(item, str) else item["text"]
        for item in output
        if isinstance(item, str)
        or (isinstance(item, dict) and isinstance(item.get("text"), str))
    )


def track_event(
    evt: dict,
    sink: EventSink | None,
    usage_by_id: dict,
    final: dict,
    landed: dict,
    gate_watchdog=None,
    phase_watchdog=None,
) -> None:
    """Project one stream-json event onto the sink (live meta), and record what
    the run actually landed so an exhausted run reports real progress.

    Shell-phase watchdog feed (core a7a5bd3/8197c16): a Bash `tool_use` starts
    a phase, only that tool's `tool_result` text counts as its output, and a
    `tool_progress` frame merely samples the wrapper's progress marker."""
    etype = evt.get("type")
    session_id = evt.get("session_id")
    if isinstance(session_id, str) and session_id:
        # A push event carries the same session identity as init; retain it so
        # the correction path never depends on init surviving a partial stream.
        landed["session_id"] = session_id
    provider_retry_at = runtime_provider_retry_at(evt)
    if provider_retry_at is not None:
        landed["provider_retry_at"] = provider_retry_at
    if etype == "result":
        final.clear()
        final.update(evt)
    if etype == "system" and evt.get("subtype") == "vcs_state_changed":
        if evt.get("kind") == "push":
            landed["pushed"] = True
    elif etype == "system" and evt.get("subtype") == "code_change_published":
        landed["pr"] = str(evt.get("identifier") or "")
    # Observed-turn accounting runs even for untracked runs.
    if etype == "assistant":
        msg = evt.get("message") or {}
        usage = msg.get("usage") or {}
        if usage:
            usage_by_id[msg.get("id") or f"n{len(usage_by_id)}"] = usage
        for block in msg.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("name") != "Bash":
                continue
            tool_input = block.get("input") or {}
            if not isinstance(tool_input, dict):
                continue
            gate = gate_from_command(tool_input.get("command"))
            if gate:
                landed["last_gate"] = gate
            # The gate watchdog owns the absolute deadline; the phase watchdog
            # independently stops a wrapped gate whose progress goes silent.
            if phase_watchdog is not None:
                phase_watchdog.start(block.get("id"), tool_input.get("command"))
            if gate_watchdog is not None and gate == "pytest":
                gate_watchdog.start(block.get("id"))
    elif etype == "user" and (gate_watchdog is not None or phase_watchdog is not None):
        msg = evt.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else []
        if not isinstance(content, list):
            content = []
        results = [
            block
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        tool_ids = [block.get("tool_use_id") for block in results]
        if gate_watchdog is not None:
            gate_watchdog.finish(tool_ids)
        if phase_watchdog is not None:
            for block in results:
                for text in _tool_result_texts(block.get("content")):
                    phase_watchdog.output(block.get("tool_use_id"), text)
            phase_watchdog.finish(tool_ids)
    elif etype == "tool_progress" and phase_watchdog is not None:
        # Claude reports only identity and elapsed time here, never Bash
        # stdout: an elapsed heartbeat alone must not extend a silent command.
        phase_watchdog.refresh_captured_output(
            evt.get("tool_use_id"),
            parent_tool_id=(
                evt.get("parent_tool_use_id") if evt.get("heartbeat") is True else None
            ),
        )
    if sink is None:
        return
    if track_review_subagent(evt, landed) or track_direct_report_findings(evt, landed):
        sink.update(review_ran=True)
    if etype == "system" and evt.get("subtype") == "init":
        sink.update(model=evt.get("model", ""), session_id=evt.get("session_id", ""))
    elif etype == "assistant":
        msg = evt.get("message") or {}
        fields = {"num_turns": len(usage_by_id), **usage_totals(usage_by_id)}
        if isinstance(msg.get("usage"), dict):
            fields["usage_reported"] = True
        sink.update(**fields)
        for line in describe_message(msg):
            sink.activity(line)
    elif etype == "result":
        usage = evt.get("usage") or {}
        fields = {
            "num_turns": evt.get("num_turns", 0) or len(usage_by_id),
            "duration_ms": evt.get("duration_ms", 0) or 0,
            "cost_usd": evt.get("total_cost_usd", 0.0) or 0.0,
            "input_tokens": usage.get("input_tokens", 0) or 0,
            "output_tokens": usage.get("output_tokens", 0) or 0,
            "cache_read_tokens": usage.get("cache_read_input_tokens", 0) or 0,
            "cache_creation_tokens": usage.get("cache_creation_input_tokens", 0) or 0,
        }
        if isinstance(evt.get("usage"), dict):
            fields["usage_reported"] = True
        sink.update(**fields)


def stream_event_type(evt) -> str:
    """A bounded, comment-safe label for one stream-json event.

    Runtime output is untrusted and the label can reach a PR hand-off reason.
    Redact before validating (core a7d0b2e, #470): a token-shaped value that
    also matches the protocol alphabet must not become the label."""
    if not isinstance(evt, dict):
        return "malformed"
    event_type = evt.get("type")
    if not isinstance(event_type, str):
        return "untyped"
    event_type = event_type.strip()
    if redact_diagnostic(event_type) != event_type:
        return "untyped"
    if not _LABEL.fullmatch(event_type):
        return "untyped"
    return event_type
