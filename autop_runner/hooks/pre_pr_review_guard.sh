#!/bin/sh
# PreToolUse guard: require fresh, machine-observable self-review before a PR.
#
# Claude 2.1.224 blocks PreToolUse with hookSpecificOutput.permissionDecision
# `deny` (not Stop's top-level `decision: block` shape). This script fails OPEN
# on every uncertainty: avoiding a trapped headless run outweighs a reject when
# a CLI transcript shape changes.
set -u

MAX_BLOCKS="${AUTOP_PRE_PR_REVIEW_GUARD_MAX_BLOCKS:-3}"
allow() { printf '{}\n'; exit 0; }

command -v python3 >/dev/null 2>&1 || allow

# Python owns JSON parsing so agent-provided transcript paths and command text
# never reach shell evaluation. It returns only a fixed verdict and hexadecimal
# scope/session ID. Malformed/unreadable data is deliberately an allow decision.
verdict=$(python3 -c '
import json
import os
import re
import shlex
import sys
import time
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

# A hook must never retain an unbounded agent payload or transcript history.
# Crossing any ceiling is an uncertainty and therefore follows the documented
# fail-open policy. Environment overrides exist for operators and focused tests.
MAX_PAYLOAD_BYTES = int(os.environ.get(
    "AUTOP_PRE_PR_REVIEW_GUARD_MAX_PAYLOAD_BYTES", 1024 * 1024
))
MAX_TRANSCRIPT_BYTES = int(os.environ.get(
    "AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_BYTES", 32 * 1024 * 1024
))
MAX_TRANSCRIPT_EVENTS = int(os.environ.get(
    "AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_EVENTS", 100_000
))
MAX_TRANSCRIPT_FILES = int(os.environ.get(
    "AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_FILES", 256
))
if min(
    MAX_PAYLOAD_BYTES,
    MAX_TRANSCRIPT_BYTES,
    MAX_TRANSCRIPT_EVENTS,
    MAX_TRANSCRIPT_FILES,
) < 1:
    raise ValueError("guard resource limits must be positive")

HEAD_CHANGING_SUBCOMMANDS = {
    "am", "checkout", "cherry-pick", "commit", "merge", "pull", "rebase",
    "reset", "revert", "switch",
}
GIT_OPTIONS_WITH_VALUES = {
    "-c", "-C", "--config-env", "--git-dir", "--work-tree", "--namespace",
}
GIT_FLAG_OPTIONS = {
    "--bare", "--no-pager", "--paginate", "--no-replace-objects",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs", "--no-optional-locks", "--no-lazy-fetch",
}
CONTROL_OPERATORS = set(";&|()\n")
REDIRECTION_CHARACTERS = set("<>&|")
SHELL_COMMAND_PREFIXES = {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
SUBSTITUTION_MARKER = "__AUTOP_COMMAND_SUBSTITUTION_{}__"
SUBSTITUTION_PATTERN = re.compile(r"__AUTOP_COMMAND_SUBSTITUTION_(\d+)__")
SINGLE_QUOTE = chr(39)

def executable_name(word):
    return word.rsplit("/", 1)[-1]

def heredoc_specs(line):
    """Return heredoc delimiters declared by one shell command line."""
    specs = []
    index = 0
    quote = None
    while index < len(line):
        character = line[index]
        if character == "\\" and quote != SINGLE_QUOTE:
            index += 2
            continue
        if character == SINGLE_QUOTE and quote != "\"":
            quote = None if quote == SINGLE_QUOTE else SINGLE_QUOTE
            index += 1
            continue
        if character == "\"" and quote != SINGLE_QUOTE:
            quote = None if quote == "\"" else "\""
            index += 1
            continue
        if quote is not None:
            index += 1
            continue
        if character == "#" and (
            index == 0 or line[index - 1].isspace() or line[index - 1] in ";&|()"
        ):
            break
        if not line.startswith("<<", index) or line.startswith("<<<", index):
            index += 1
            continue
        cursor = index + 2
        strip_tabs = cursor < len(line) and line[cursor] == "-"
        if strip_tabs:
            cursor += 1
        while cursor < len(line) and line[cursor] in " \t":
            cursor += 1
        delimiter = []
        delimiter_quote = None
        quoted = False
        while cursor < len(line):
            character = line[cursor]
            if delimiter_quote is None and (character.isspace() or character in ";&|<>"):
                break
            if character == "\\" and delimiter_quote != SINGLE_QUOTE:
                quoted = True
                cursor += 1
                if cursor < len(line):
                    delimiter.append(line[cursor])
                    cursor += 1
                continue
            if character == SINGLE_QUOTE and delimiter_quote != "\"":
                quoted = True
                delimiter_quote = None if delimiter_quote == SINGLE_QUOTE else SINGLE_QUOTE
            elif character == "\"" and delimiter_quote != SINGLE_QUOTE:
                quoted = True
                delimiter_quote = None if delimiter_quote == "\"" else "\""
            else:
                delimiter.append(character)
            cursor += 1
        if delimiter:
            specs.append(
                {
                    "delimiter": "".join(delimiter),
                    "strip_tabs": strip_tabs,
                    "quoted": quoted,
                    "body": [],
                }
            )
        index = max(cursor, index + 2)
    return specs

def strip_heredoc_bodies(command):
    """Mask heredoc data while retaining active expansions for inspection."""
    output = []
    pending = []
    expansion_sources = []
    for line in command.splitlines(keepends=True):
        if pending:
            spec = pending[0]
            content = line.rstrip("\r\n")
            comparable = content.lstrip("\t") if spec["strip_tabs"] else content
            if comparable == spec["delimiter"]:
                if not spec["quoted"]:
                    expansion_sources.append("".join(spec["body"]))
                pending.pop(0)
            else:
                spec["body"].append(line)
            output.append("\n" if line.endswith(("\n", "\r")) else "")
            continue
        output.append(line)
        pending.extend(heredoc_specs(line))
    for spec in pending:
        if not spec["quoted"]:
            expansion_sources.append("".join(spec["body"]))
    return "".join(output), expansion_sources

def command_substitutions(command):
    """Replace active command and process substitutions and return their bodies."""
    substitutions = []
    output = []
    index = 0
    quote = None
    comment = False
    while index < len(command):
        character = command[index]
        if comment:
            output.append(character)
            index += 1
            if character == "\n":
                comment = False
            continue
        if character == "\\" and quote != SINGLE_QUOTE:
            output.append(command[index:index + 2])
            index += 2
            continue
        if character == SINGLE_QUOTE and quote != "\"":
            quote = None if quote == SINGLE_QUOTE else SINGLE_QUOTE
            output.append(character)
            index += 1
            continue
        if character == "\"" and quote != SINGLE_QUOTE:
            quote = None if quote == "\"" else "\""
            output.append(character)
            index += 1
            continue
        if quote != SINGLE_QUOTE and character == "#" and (
            index == 0 or command[index - 1].isspace() or command[index - 1] in ";&|()"
        ):
            comment = True
            output.append(character)
            index += 1
            continue
        command_substitution = quote != SINGLE_QUOTE and command.startswith("$(", index)
        process_substitution = (
            quote is None
            and character in "<>"
            and index + 1 < len(command)
            and command[index + 1] == "("
        )
        if command_substitution or process_substitution:
            body_start = index + 2
            cursor = body_start
            depth = 1
            nested_quote = None
            while cursor < len(command):
                nested_character = command[cursor]
                if nested_character == "\\" and nested_quote != SINGLE_QUOTE:
                    cursor += 2
                    continue
                if nested_character == SINGLE_QUOTE and nested_quote != "\"":
                    nested_quote = None if nested_quote == SINGLE_QUOTE else SINGLE_QUOTE
                elif nested_character == "\"" and nested_quote != SINGLE_QUOTE:
                    nested_quote = None if nested_quote == "\"" else "\""
                elif nested_quote is None and nested_character == "(":
                    depth += 1
                elif nested_quote is None and nested_character == ")":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            if depth != 0:
                output.append(command[index:])
                break
            marker = SUBSTITUTION_MARKER.format(len(substitutions))
            substitutions.append(command[body_start:cursor])
            output.append(marker)
            index = cursor + 1
            continue
        if quote != SINGLE_QUOTE and character == "`":
            cursor = index + 1
            while cursor < len(command):
                if command[cursor] == "\\":
                    cursor += 2
                    continue
                if command[cursor] == "`":
                    break
                cursor += 1
            if cursor == len(command):
                output.append(command[index:])
                break
            marker = SUBSTITUTION_MARKER.format(len(substitutions))
            substitutions.append(command[index + 1:cursor])
            output.append(marker)
            index = cursor + 1
            continue
        output.append(character)
        index += 1
    return "".join(output), substitutions

def simple_commands(command, substitutions):
    """Yield shell-tokenized simple commands without evaluating the input."""
    command = command.replace(chr(92) + chr(10), "")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    current = []
    current_substitutions = []
    skip_redirection_target = False
    for word in lexer:
        current_substitutions.extend(
            substitutions[int(match.group(1))]
            for match in SUBSTITUTION_PATTERN.finditer(word)
            if int(match.group(1)) < len(substitutions)
        )
        if word and set(word) <= CONTROL_OPERATORS:
            if current or current_substitutions:
                yield current, current_substitutions
                current = []
                current_substitutions = []
            skip_redirection_target = False
        elif (
            word
            and set(word) <= REDIRECTION_CHARACTERS
            and any(character in word for character in "<>")
        ):
            # shlex separates a leading descriptor from its redirection
            # operator (``2>/dev/null`` becomes ``2``, ``>``, target). It is
            # syntax, not the executable at the front of the simple command.
            if current and current[-1].isdigit():
                current.pop()
            skip_redirection_target = True
        elif skip_redirection_target:
            skip_redirection_target = False
        else:
            current.append(word)
    if current or current_substitutions:
        yield current, current_substitutions

def strip_command_prefix(words):
    index = 0
    while index < len(words):
        word = words[index]
        name, separator, _ = word.partition("=")
        if word in SHELL_COMMAND_PREFIXES:
            index += 1
        elif separator and name.replace("_", "a").isalnum() and not name[0].isdigit():
            index += 1
        else:
            break
    return words[index:]

def env_command(words):
    """Return the command executed by the common env wrapper forms."""
    index = 1
    split_count = 0
    while index < len(words):
        word = words[index]
        name, separator, _ = word.partition("=")
        if word == "--":
            index += 1
            break
        if word in {"-S", "--split-string"}:
            if index + 1 >= len(words):
                return []
            split_value = words[index + 1]
            remainder = words[index + 2 :]
        elif word.startswith("--split-string="):
            split_value = word.partition("=")[2]
            remainder = words[index + 1 :]
        else:
            split_value = None
        if split_value is not None:
            try:
                split_words = shlex.split(split_value)
            except ValueError:
                return []
            # env inserts the split arguments back into its operand stream, so
            # options and assignments produced by -S must be parsed again.
            words = [words[0], *split_words, *remainder]
            index = 1
            split_count += 1
            if split_count > 8:
                return []
            continue
        if word in {"-u", "--unset", "-C", "--chdir"}:
            index += 2
        elif word in {"-i", "--ignore-environment"}:
            index += 1
        elif word.startswith(("--unset=", "--chdir=")):
            index += 1
        elif separator and name.replace("_", "a").isalnum() and not name[0].isdigit():
            index += 1
        else:
            break
    return words[index:]

def command_builtin_command(words):
    """Return the command executed by `command`, excluding lookup-only forms."""
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            index += 1
            break
        if word in {"-v", "-V"}:
            return []
        if word == "-p":
            index += 1
            continue
        break
    return words[index:]

def exec_command(words):
    """Return the command executed by the shell `exec` builtin."""
    index = 1
    while index < len(words):
        option = words[index]
        if option == "--":
            index += 1
            break
        if option == "-a":
            index += 2
        elif option.startswith("-") and not option.startswith("--") and set(option[1:]) <= {"c", "l"}:
            index += 1
        else:
            break
    return words[index:]

def time_command(words):
    """Return the command executed by shell and standalone `time` wrappers."""
    index = 1
    while index < len(words):
        option = words[index]
        if option == "--":
            index += 1
            break
        if option in {"-f", "--format", "-o", "--output"}:
            index += 2
        elif option.startswith(("--format=", "--output=")):
            index += 1
        elif option.startswith("-"):
            index += 1
        else:
            break
    return words[index:]

def shell_command(words):
    """Return the command string passed through a real shell `-c` option."""
    for index, option in enumerate(words[1:], 1):
        if option == "--":
            break
        if (
            option.startswith("-")
            and not option.startswith("--")
            and "c" in option[1:]
            and index + 1 < len(words)
        ):
            command_index = index + 1
            if words[command_index] == "--":
                command_index += 1
            if command_index < len(words):
                return words[command_index]
    return None

def git_changes_head(words):
    if not words or executable_name(words[0]) != "git":
        return False
    index = 1
    while index < len(words):
        option = words[index]
        if option in GIT_OPTIONS_WITH_VALUES:
            index += 2
        elif option.startswith(("-c", "-C")) and len(option) > 2:
            index += 1
        elif any(option.startswith(name + "=") for name in GIT_OPTIONS_WITH_VALUES if name.startswith("--")):
            index += 1
        elif option == "--exec-path" or option.startswith("--exec-path=") or option in GIT_FLAG_OPTIONS:
            index += 1
        else:
            break
    return index < len(words) and words[index] in HEAD_CHANGING_SUBCOMMANDS

def gh_creates_pr(words):
    if not words or executable_name(words[0]) != "gh":
        return False

    def skip_repo_options(index):
        """Skip the inherited repository selector at this command level."""
        while index < len(words):
            option = words[index]
            if option in {"-R", "--repo"}:
                index += 2
            elif (option.startswith("-R") and len(option) > 2) or option.startswith("--repo="):
                index += 1
            else:
                break
        return index

    index = skip_repo_options(1)
    if index >= len(words) or words[index] != "pr":
        return False
    index = skip_repo_options(index + 1)
    return index < len(words) and words[index] in {"create", "new"}

def command_events(command):
    """Return relevant operations in shell execution order."""
    events = []
    command, heredoc_expansion_sources = strip_heredoc_bodies(command)
    for source in heredoc_expansion_sources:
        _, substitutions = command_substitutions(source)
        for nested_command in substitutions:
            events.extend(command_events(nested_command))
    command, substitutions = command_substitutions(command)
    for raw_words, nested_commands in simple_commands(command, substitutions):
        for nested_command in nested_commands:
            events.extend(command_events(nested_command))
        words = strip_command_prefix(raw_words)
        if not words:
            continue
        executable = executable_name(words[0])
        if executable in {"sh", "bash", "dash", "zsh"}:
            wrapped = shell_command(words)
            if wrapped is not None:
                events.extend(command_events(wrapped))
        elif executable == "env":
            wrapped = env_command(words)
            events.extend(command_events(" ".join(shlex.quote(word) for word in wrapped)))
        elif executable == "command":
            wrapped = command_builtin_command(words)
            events.extend(command_events(" ".join(shlex.quote(word) for word in wrapped)))
        elif executable == "exec":
            wrapped = exec_command(words)
            events.extend(command_events(" ".join(shlex.quote(word) for word in wrapped)))
        elif executable == "time":
            wrapped = time_command(words)
            events.extend(command_events(" ".join(shlex.quote(word) for word in wrapped)))
        elif gh_creates_pr(words):
            events.append("pr_create")
        elif git_changes_head(words):
            events.append("head_change")
    return events

def message_blocks(event):
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return
    content = message.get("content") or []
    if not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict):
            yield block

def tool_uses(event):
    for block in message_blocks(event):
        if block.get("type") == "tool_use":
            yield block

def tool_results(event):
    for block in message_blocks(event):
        if block.get("type") == "tool_result":
            yield block

def completed_tool_results(event):
    result = event.get("tool_use_result") or event.get("toolUseResult") or {}
    if isinstance(result, dict) and result.get("status") == "completed":
        yield from tool_results(event)

def string_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from string_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from string_values(child)

def event_time(event):
    value = event.get("timestamp")
    if not isinstance(value, str):
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()

try:
    payload_bytes = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload exceeds resource limit")
    payload = json.loads(payload_bytes)
    if not isinstance(payload, dict):
        raise ValueError("payload is not an object")
    command = ((payload.get("tool_input") or {}).get("command") or payload.get("command") or "")
    events = command_events(command) if isinstance(command, str) else []
    if "pr_create" not in events:
        print("allow")
        raise SystemExit
    try:
        deadline = int(os.environ.get("AUTOP_RUN_DEADLINE", ""))
        reserve = int(
            os.environ.get(
                "AUTOP_PRE_PR_REVIEW_GUARD_RESERVE_SECONDS", "600"
            )
        )
    except (TypeError, ValueError):
        # A malformed receiver deadline must preserve the normal guard rather
        # than create a surprising publication escape hatch.
        pass
    else:
        # This release is intentionally ahead of transcript/counter handling:
        # a cooperative agent near its wall clock gets one chance to publish,
        # and the escape must not consume a denial-budget slot.
        #
        # It must be a *live* final reserve. An expired or stale deadline also
        # satisfies "remaining < reserve" — with a negative remaining interval —
        # so testing only the upper bound would disable the mandatory review
        # indefinitely for any run that inherits a past deadline.
        remaining_seconds = deadline - time.time()
        if 0 < remaining_seconds < reserve:
            print("allow")
            raise SystemExit
    if "head_change" in events:
        # Earlier transcript evidence cannot review a HEAD that this same
        # shell invocation will advance or rewrite around a PR attempt.
        session = payload.get("session_id")
        if not isinstance(session, str) or not session:
            session = "nosession"
        scope = os.environ.get("AUTOP_PRE_PR_REVIEW_GUARD_SCOPE", "")
        if scope:
            print("deny:" + scope.encode().hex() + ":scoped")
        else:
            print("deny:" + session.encode().hex() + ":session")
        raise SystemExit
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        raise ValueError("missing transcript")
    transcript_path = Path(transcript)
    # Claude stores isolated subagent transcripts next to <session>.jsonl at
    # <session>/subagents/agent-*.jsonl. /code-review writes ReportFindings
    # there, not in the parent transcript that supplies this hook payload.
    transcript_paths = [transcript_path]
    subagent_dir = transcript_path.with_suffix("") / "subagents"
    if subagent_dir.is_dir():
        subagent_limit = MAX_TRANSCRIPT_FILES - 1
        subagent_paths = list(
            islice(subagent_dir.glob("agent-*.jsonl"), subagent_limit + 1)
        )
        if len(subagent_paths) > subagent_limit:
            raise ValueError("transcript file count exceeds resource limit")
        transcript_paths.extend(sorted(subagent_paths))

    transcript_events = []
    transcript_bytes = 0
    transcript_event_count = 0
    for path in transcript_paths:
        events_for_path = []
        with path.open("rb") as source:
            while True:
                remaining = MAX_TRANSCRIPT_BYTES - transcript_bytes
                line = source.readline(remaining + 1)
                if not line:
                    break
                transcript_bytes += len(line)
                if transcript_bytes > MAX_TRANSCRIPT_BYTES:
                    raise ValueError("transcript bytes exceed resource limit")
                if line.strip():
                    transcript_event_count += 1
                    if transcript_event_count > MAX_TRANSCRIPT_EVENTS:
                        raise ValueError("transcript events exceed resource limit")
                    events_for_path.append(json.loads(line))
        transcript_events.append(events_for_path)

    # A completed Agent result names the isolated transcript it launched. Bind
    # that transcript to the launch timestamp so ReportFindings completion time
    # cannot make a review of an older HEAD appear fresh.
    review_tool_starts = {}
    review_agent_starts = {}
    for event in transcript_events[0]:
        timestamp = event_time(event)
        for tool in tool_uses(event):
            tool_input = tool.get("input") or {}
            if (
                tool.get("name") == "Agent"
                and isinstance(tool_input, dict)
                and tool_input.get("subagent_type") == "code-reviewer"
                and isinstance(tool.get("id"), str)
                and timestamp is not None
            ):
                review_tool_starts[tool["id"]] = timestamp
        for result in completed_tool_results(event):
            start = review_tool_starts.get(result.get("tool_use_id"))
            if start is None:
                continue
            runtime_result = event.get("tool_use_result") or event.get("toolUseResult") or {}
            values = [result.get("content")]
            if isinstance(runtime_result, dict):
                values.append(runtime_result.get("agentId") or runtime_result.get("agent_id"))
            for text in string_values(values):
                match = re.search(r"\bagentId:\s*([A-Za-z0-9_-]+)", text)
                if match:
                    review_agent_starts[match.group(1)] = start
                elif re.fullmatch(r"[A-Za-z0-9_-]+", text):
                    review_agent_starts[text] = start

    # A mutating Bash command can begin before a review and finish its commit
    # while that review is running. Bind the tool use to its result so freshness
    # follows command completion, not merely the timestamp when Bash started.
    # Older/incomplete transcripts without a comparable result retain the
    # invocation timestamp as a conservative compatibility fallback.
    head_tool_starts = {}
    head_change_times = []
    for events_for_path in transcript_events:
        for event in events_for_path:
            timestamp = event_time(event)
            for tool in tool_uses(event):
                tool_input = tool.get("input") or {}
                tool_command = tool_input.get("command") if isinstance(tool_input, dict) else ""
                if (
                    tool.get("name") == "Bash"
                    and isinstance(tool_command, str)
                    and "head_change" in command_events(tool_command)
                ):
                    tool_id = tool.get("id")
                    if isinstance(tool_id, str) and timestamp is not None:
                        head_tool_starts[tool_id] = timestamp
                    elif timestamp is not None:
                        head_change_times.append(timestamp)
            for result in tool_results(event):
                tool_id = result.get("tool_use_id")
                start = head_tool_starts.pop(tool_id, None)
                if start is not None:
                    head_change_times.append(timestamp if timestamp is not None else start)
    head_change_times.extend(head_tool_starts.values())

    fresh = False
    saw_head_change = False
    saw_review = False
    latest_head_change = None
    latest_review_start = None
    for path_index, (path, events_for_path) in enumerate(zip(transcript_paths, transcript_events)):
        completed_results = {
            result.get("tool_use_id")
            for event in events_for_path
            for result in completed_tool_results(event)
            if isinstance(result.get("tool_use_id"), str)
        }
        for event in events_for_path:
            for tool in tool_uses(event):
                name = tool.get("name")
                tool_input = tool.get("input") or {}
                tool_command = tool_input.get("command") if isinstance(tool_input, dict) else ""
                if name == "Bash" and isinstance(tool_command, str) and "head_change" in command_events(tool_command):
                    saw_head_change = True
                    if path_index == 0:
                        fresh = False
                elif (
                    name == "ReportFindings"
                    and isinstance(tool_input, dict)
                    and tool_input.get("level") == "high"
                    and tool.get("id") in completed_results
                ):
                    timestamp = event_time(event)
                    review_start = timestamp
                    if path_index > 0:
                        agent_id = path.stem.removeprefix("agent-")
                        review_start = review_agent_starts.get(agent_id)
                        if review_start is None:
                            continue
                    saw_review = True
                    if review_start is not None:
                        latest_review_start = max(latest_review_start or review_start, review_start)
                    if path_index == 0:
                        fresh = True

    if head_change_times:
        latest_head_change = max(head_change_times)

    # Comparable timestamps supersede per-file record order. A completed
    # subagent review is fresh only when its launch followed the latest HEAD
    # change. Untimestamped parent JSONL events retain record order as the
    # compatibility fallback for older transcript shapes.
    if latest_review_start is not None and latest_head_change is not None:
        fresh = latest_review_start > latest_head_change
    elif saw_review and not saw_head_change:
        fresh = True
    if not fresh:
        session = payload.get("session_id")
        if not isinstance(session, str) or not session:
            session = "nosession"
        scope = os.environ.get("AUTOP_PRE_PR_REVIEW_GUARD_SCOPE", "")
        if scope:
            print("deny:" + scope.encode().hex() + ":scoped")
        else:
            print("deny:" + session.encode().hex() + ":session")
    else:
        print("allow")
except Exception:
    print("allow")
') || allow

case "$verdict" in
    deny:*:scoped)
        scope_hex=${verdict#deny:}
        scope_hex=${scope_hex%:scoped}
        state_dir=${AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR:-}
        [ -n "$state_dir" ] || allow
        mkdir -p "$state_dir" 2>/dev/null || allow
        counter="${state_dir}/autop-pre-pr-review-${scope_hex}"
        counter_scope=scoped
        ;;
    deny:*:session)
        session_hex=${verdict#deny:}
        session_hex=${session_hex%:session}
        [ -n "$session_hex" ] || session_hex=nosession
        counter="${TMPDIR:-/tmp}/autop-pre-pr-review-${session_hex}"
        counter_scope=session
        ;;
    *) allow ;;
esac

# Bound this independently of Stop. Both guards therefore allow after finite
# retries and cannot deadlock between "publish" and "review" requirements.
#
# The scoped counter is genuinely shared state: every session of one attempt
# increments the same file. Python owns the read-increment-write so it happens
# once, under an exclusive flock on the counter itself, and writes in place
# instead of truncating first. Two sessions denying at once therefore cannot
# lose an increment or read the file mid-write as empty and restart the budget
# — either would let an attempt exceed MAX_BLOCKS. Any failure still allows.
#
# Empty and corrupt are deliberately NOT the same state. Empty is ordinary — a
# just-created or just-cleared counter — and counts as zero. Content that is not
# a plain number is persisted-state uncertainty: we cannot know how many denials
# this attempt already spent, and resetting it to 1 would hand the attempt a
# whole fresh budget and let its total denials exceed MAX_BLOCKS. So it allows,
# per this script's fail-open rule, and leaves the file untouched rather than
# restarting the count; the attempt's next reset point (a new or recreated
# worktree, or a recorded PR) unlinks it.
count=$(AUTOP_GUARD_COUNTER="$counter" python3 -c '
import fcntl
import os
import sys

fd = os.open(os.environ["AUTOP_GUARD_COUNTER"], os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    previous = os.read(fd, 64).decode("ascii", "replace").strip()
    if previous and not previous.isdigit():
        sys.stderr.write("autop pre-PR guard: unreadable counter; allowing\n")
        raise SystemExit(1)
    count = str(int(previous or 0) + 1)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, count.encode())
    os.ftruncate(fd, len(count))
    print(count)
finally:
    os.close(fd)  # releases the lock
') || allow
case "$count" in '' | *[!0-9]*) allow ;; esac
[ "$count" -le "$MAX_BLOCKS" ] 2>/dev/null || allow

if [ "$counter_scope" = scoped ]; then
    reason="PR CREATION BLOCKED — run the built-in /code-review high skill now.

This implement run has no completed high review that started after its latest Git HEAD change.
This is denial ${count} of ${MAX_BLOCKS} for this implement attempt. Review the current diff,
address justified findings, re-run affected gates, commit any fixes, and invoke gh pr create again.
The guard allows PR creation after ${MAX_BLOCKS} denials; this budget persists across runs of this attempt."
else
    reason="PR CREATION BLOCKED — run the built-in /code-review high skill now.

This implement run has no completed high review that started after its latest Git HEAD change.
Review the current diff, address justified findings, re-run affected gates, commit any
fixes, and invoke gh pr create again. This guard fails open after ${MAX_BLOCKS} denials."
fi

REASON="$reason" python3 -c '
import json, os
print(json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": os.environ["REASON"],
}}))
'
