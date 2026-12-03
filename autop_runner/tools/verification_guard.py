"""Reject common test commands that hide progress from the shell watchdog or
detach from the job.

This is a Claude usability guard, not a shell sandbox: it recognizes ordinary
test invocations and asks the agent to use one direct capture command. Other
runtimes receive the same execution instructions and use the same wrapper.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shlex
import sys

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?")
_OPERATORS = frozenset(";&|<>()\n")
REASON = (
    "Test output must remain visible to the inactivity watchdog. After the "
    "implementation and self-review are ready, run one direct test command "
    "through autop-tool-output, without a pipeline, redirection, backgrounding "
    "or shell chain. For example: ATC_TEST_DATABASE_URL=... "
    "autop-tool-output .venv/bin/pytest -v. Use a progress-emitting reporter; "
    "the wrapper already retains the full log and bounds the displayed result."
)
BACKGROUND_REASON = (
    "Verification must run in the foreground so its completion and exit status "
    "stay attached to this job. Do not set the shell tool's run_in_background "
    "option for a test command; run it once through autop-tool-output in the "
    "foreground as one direct command, without a pipeline, redirection, `&` or "
    "shell chain, with the tool's supported bounded timeout if it may run long, "
    "and wait for the wrapper's result, which it prints when the command exits. "
    "Do not poll output files or search them for summary words instead."
)


def _invocation(words: list[str]) -> tuple[list[str], bool]:
    """Unwrap common launchers without interpreting shell expansions."""
    wrapped = False
    while words:
        name = pathlib.Path(words[0]).name
        if _ASSIGNMENT.match(words[0]) or name in {"env", "command", "exec"}:
            words = words[1:]
        elif name == "autop-tool-output":
            wrapped = True
            words = words[1:]
        elif name in {"uv", "poetry"} and words[1:2] == ["run"]:
            words = words[2:]
        else:
            break
    return words, wrapped


def is_test(words: list[str]) -> bool:
    if not words:
        return False
    name = pathlib.Path(words[0]).name
    if name in {"pytest", "py.test", "vitest", "jest", "mocha"}:
        return True
    if _PYTHON.fullmatch(name):
        return any(
            words[i : i + 2] in (["-m", "pytest"], ["-m", "unittest"])
            for i in range(1, len(words) - 1)
        )
    if name in {"npm", "pnpm", "yarn", "bun", "npx"}:
        return any(
            word in {"test", "t", "run-tests", "vitest", "jest", "playwright"}
            or word.startswith("test:")
            for word in words[1:]
        ) and not any(word in {"install", "add", "ci"} for word in words[1:])
    return (name == "playwright" and "test" in words[1:]) or (
        name in {"cargo", "go", "dotnet"} and words[1:2] == ["test"]
    )


def denial(command: str, *, depth: int = 0, background: bool = False) -> str | None:
    """Why a test invocation must not run as requested, or None.

    `background` is the shell tool's own `run_in_background` request: it
    detaches even a well-formed wrapped command from the job, so a recognized
    test is refused with it regardless of the command text.
    """
    if depth > 4:
        return None
    try:
        lexer = shlex.shlex(command.strip(), posix=True, punctuation_chars=";&|<>()\n")
        lexer.whitespace = " \t\r"
        # Shell words such as DATABASE_URL=postgresql://… contain colons and
        # @. shlex's default wordchars split them into fake commands, hiding
        # the test invocation after the assignment (the actual atc#21 input).
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    # Do not parse source/data in heredocs as executable shell commands.
    if "<<" in tokens or "<<-" in tokens:
        return None
    segments: list[list[str]] = [[]]
    compound = False
    for token in tokens:
        if token and set(token) <= _OPERATORS:
            compound = True
            segments.append([])
        else:
            segments[-1].append(token)
    for segment in segments:
        words, wrapped = _invocation(segment)
        if not words:
            continue
        if is_test(words) and background:
            return BACKGROUND_REASON
        if is_test(words) and (not wrapped or compound or depth):
            return REASON
        if pathlib.Path(words[0]).name in {"sh", "bash", "zsh"}:
            for index, word in enumerate(words[1:], 1):
                if word.startswith("-") and "c" in word and index + 1 < len(words):
                    nested = words[index + 1 :]
                    if nested[0] == "--":
                        nested = nested[1:]
                    if nested and denial(nested[0], depth=depth + 1):
                        return BACKGROUND_REASON if background else REASON
    return None


def launch_path(directory: pathlib.Path, tool_id: str) -> pathlib.Path:
    """Opaque, per-invocation admission evidence; never a command or credential."""
    return directory / (".launch-" + hashlib.sha256(tool_id.encode()).hexdigest())


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        tool_input = payload.get("tool_input", {})
        command = tool_input.get("command", "")
        # Only an explicit boolean true is a background request; any other
        # value keeps the existing command-text decision.
        background = tool_input.get("run_in_background") is True
        reason = (
            denial(command, background=background) if isinstance(command, str) else None
        )
        directory = os.environ.get("AUTOP_TOOL_OUTPUT_DIR")
        tool_id = payload.get("tool_use_id")
        if not reason and directory and isinstance(tool_id, str) and tool_id:
            try:
                launch_path(pathlib.Path(directory), tool_id).touch()
            except OSError:
                reason = "Cannot record shell execution for the inactivity watchdog."
    except (ValueError, AttributeError):
        reason = None
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
            if reason
            else {}
        )
    )


if __name__ == "__main__":
    main()
