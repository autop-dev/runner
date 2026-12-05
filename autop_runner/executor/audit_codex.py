"""The Codex side of `project_audit` (control spec 035 US4, DECISIONS.md R020).

Codex has no tool allowlist or hook, and its read-only sandbox reads the
whole machine. So the audit runs Codex as retro's app-server analyst
(`retro_codex`: no shell, no environment, no MCP, approvals refused) with
four dynamic tools the runner executes itself: `read_file`, `grep`, `glob`
and `git`. Every call passes the same guard as Claude's PreToolUse hook
(`tools/audit_bash_guard.denial`) first, so Codex reads only the scratch
directory and runs only the hardened read-only git commands. The strict
format retry is a second turn of the same thread.
"""

from __future__ import annotations

import os
import pathlib
import shlex
import subprocess
from collections.abc import Callable, Mapping

from autop_runner import gitenv
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prepare import READ_TIMEOUT
from autop_runner.executor.retro_codex import run_codex_analyst
from autop_runner.executor.routing import AgentConfig
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.tools import audit_bash_guard

OUTPUT_LIMIT = 100_000
READ_LIMIT = 4_000_000
GLOB_LIMIT = 1_000


def _function(name: str, description: str, properties: dict, required: list[str]):
    return {
        "type": "function",
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


_TEXT = {"type": "string"}
TOOLS = (
    _function(
        "read_file",
        "Read a text file inside the working directory: numbered lines from "
        "`offset` (1-based, default 1), at most `limit` lines (default 2000).",
        {
            "path": _TEXT,
            "offset": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1},
        },
        ["path"],
    ),
    _function(
        "grep",
        "Search the files under `path` (default `.`) for an extended regular "
        "expression; `include` keeps file names matching a glob. Answers "
        "path:line:text.",
        {"pattern": _TEXT, "path": _TEXT, "include": _TEXT},
        ["pattern"],
    ),
    _function(
        "glob",
        "List the paths under `path` (default `.`) matching a glob pattern; "
        "`**` matches any number of directories.",
        {"pattern": _TEXT, "path": _TEXT},
        ["pattern"],
    ),
    _function(
        "git",
        "Run one read-only git command, exactly one of "
        "`git -C <checkout> -c core.fsmonitor=false -c log.showSignature=false "
        "-c format.pretty=medium -c log.diffMerges=separate log|show "
        "--no-textconv …` or "
        "`git -C <checkout> -c core.fsmonitor=false ls-files …`.",
        {"command": _TEXT},
        ["command"],
    ),
)


def _bounded(text: str) -> str:
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + "\n… truncated"


class AuditTools:
    """The dynamic tools' executor: guard first, then a read confined to
    `scratch`. `run` is injectable for tests."""

    def __init__(
        self,
        scratch: pathlib.Path,
        env: Mapping[str, str],
        activity: Callable[[str], None],
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.root = os.path.realpath(scratch)
        self.env, self.activity, self.run = dict(env), activity, run

    def __call__(self, tool: object, arguments: object) -> tuple[bool, str]:
        args = arguments if isinstance(arguments, dict) else {}
        handlers = {
            "read_file": ("Read", self._read),
            "grep": ("Grep", self._grep),
            "glob": ("Glob", self._glob),
            "git": ("Bash", self._git),
        }
        if tool not in handlers:
            return False, "unknown tool"
        guarded, handler = handlers[tool]
        guard_input = (
            {"command": args.get("command")}
            if guarded == "Bash"
            else {
                "file_path": args.get("path"),
                "pattern": args.get("pattern"),
                "path": args.get("path"),
            }
        )
        label = args.get("command") if guarded == "Bash" else args.get("path")
        self.activity(f"{guarded} {str(label or args.get('pattern') or '')[:155]}")
        reason = audit_bash_guard.denial(guarded, guard_input, self.root)
        if reason:
            return False, reason
        try:
            return handler(args)
        except subprocess.TimeoutExpired:
            return False, f"{tool} timed out"
        except (OSError, ValueError, TypeError, NotImplementedError) as exc:
            return False, f"{tool} failed: {type(exc).__name__}"

    def _path(self, value: object) -> str:
        # Resolved exactly as the guard resolved it.
        path = os.path.expanduser(str(value or "."))
        return os.path.realpath(os.path.join(self.root, path))

    def _read(self, args: dict) -> tuple[bool, str]:
        offset, limit = args.get("offset") or 1, args.get("limit") or 2000
        if not isinstance(offset, int) or not isinstance(limit, int):
            return False, "offset and limit are integers"
        with open(self._path(args["path"]), "rb") as handle:
            data = handle.read(READ_LIMIT)
        if b"\x00" in data[:8192]:
            return False, "binary file"
        lines = data.decode("utf-8", "replace").splitlines()
        start = max(offset, 1) - 1
        shown = lines[start : start + max(limit, 1)]
        return True, _bounded(
            "\n".join(f"{n:6}\t{line}" for n, line in enumerate(shown, start + 1))
        )

    def _execute(self, argv: list[str], answers=(0,)) -> tuple[bool, str]:
        env = self.env
        if argv[:1] == ["git"]:
            # The guard admits at most one leading -C. Inspect its resolved
            # checkout, not the audit scratch that is the subprocess cwd.
            target = argv[2] if argv[1:2] == ["-C"] else "."
            env = gitenv.runner_repository_env(
                pathlib.Path(self._path(target)), self.env
            )
        done = self.run(
            argv,
            cwd=self.root,
            env=env,
            timeout=READ_TIMEOUT,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        text = (done.stdout or "") + (done.stderr or "")
        return done.returncode in answers, _bounded(text)

    def _grep(self, args: dict) -> tuple[bool, str]:
        pattern, include = args.get("pattern"), args.get("include")
        if not isinstance(pattern, str) or not pattern:
            return False, "pattern is a non-empty string"
        argv = ["grep", "-rnIE", "-e", pattern]
        if isinstance(include, str) and include:
            argv.append(f"--include={include}")
        # grep answers 1 for no match: an answer, not a failure.
        ok, text = self._execute([*argv, "--", self._path(args.get("path"))], (0, 1))
        return ok, text.replace(self.root + os.sep, "")

    def _glob(self, args: dict) -> tuple[bool, str]:
        base = pathlib.Path(self._path(args.get("path")))
        found = []
        for match in base.glob(str(args["pattern"])):
            if audit_bash_guard.inside(str(match), self.root):
                found.append(os.path.relpath(match, self.root))
                if len(found) >= GLOB_LIMIT:
                    break
        return True, "\n".join(sorted(found))

    def _git(self, args: dict) -> tuple[bool, str]:
        return self._execute(shlex.split(args["command"]))


def run_codex_audit(
    scratch: pathlib.Path,
    prompt: str,
    *,
    settings: RuntimeSettings,
    cfg: AgentConfig,
    env: dict[str, str],
    sink,
    cancel,
    follow_up: Callable[[str], str | None],
) -> RunOutcome:
    return run_codex_analyst(
        scratch,
        prompt,
        settings=settings,
        cfg=cfg,
        env=env,
        sink=sink,
        cancel=cancel,
        tools=TOOLS,
        call_tool=AuditTools(scratch, env, sink.activity),
        follow_up=follow_up,
    )
