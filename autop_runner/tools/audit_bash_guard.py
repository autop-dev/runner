"""PreToolUse guard for the read-only `project_audit` run (control spec 035
US4, DECISIONS.md R020).

`--allowedTools` does not restrict a run under skipped permissions, so the
audit's tool policy is enforced here. Bash runs one plain
`git [-C <dir>] -c core.fsmonitor=false -c log.showSignature=false
-c format.pretty=medium -c log.diffMerges=separate log|show --no-textconv …`
or `git [-C <dir>] -c core.fsmonitor=false ls-files …` command: no shell
operator, expansion or glob. Each subcommand has an explicit option grammar:
exact flags, exact value forms, and validated values only. Unknown options,
abbreviations and short-option bundles fail closed, including future Git
options. No admitted option enters submodules, selects another repository,
writes output to a file or enables a configured program. The pinned defaults
also prevent implicit fsmonitor, textconv, signature and remerge execution.
One leading `-C` is allowed (successive ones resolve cumulatively). Read,
Grep, Glob and `git -C` stay inside the scratch directory the agent runs in
(symlinks resolved). Anything else, an unreadable payload included, is denied (fail
closed): a prompt injected through repository text must not write to the
shared clone, its hooks or config, read the machine's credentials, or send a
file off the machine.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys

_OPERATORS = frozenset(";&|<>()`$\n\\{}*?[]")
# Exact, valueless spellings. Never derive permission from a prefix or let
# Git decide whether an unrecognised spelling is an abbreviation/bundle.
_HISTORY_FLAGS = frozenset(
    {
        "-p",
        "--patch",
        "-s",
        "--no-patch",
        "-u",
        "-m",
        "--raw",
        "--stat",
        "--numstat",
        "--shortstat",
        "--summary",
        "--name-only",
        "--name-status",
        "--oneline",
        "--no-ext-diff",
        "--no-textconv",
        "--no-show-signature",
        "--no-color",
        "--no-renames",
        "--full-index",
        "--abbrev-commit",
        "--no-abbrev-commit",
        "--relative",
        "-z",
    }
)
_FLAGS = {
    "ls-files": frozenset(
        {
            "-c",
            "--cached",
            "-s",
            "--stage",
            "-d",
            "--deleted",
            "-o",
            "--others",
            "-i",
            "--ignored",
            "-u",
            "--unmerged",
            "-k",
            "--killed",
            "-t",
            "-v",
            "-z",
            "--eol",
            "--full-name",
            "--error-unmatch",
            "--deduplicate",
            "--exclude-standard",
        }
    ),
    "log": _HISTORY_FLAGS
    | {
        "--all",
        "--first-parent",
        "--no-merges",
        "--merges",
        "--reverse",
        "--topo-order",
        "--date-order",
        "--author-date-order",
        "--follow",
        "--ancestry-path",
        "--boundary",
        "--left-right",
        "--cherry-pick",
        "--cherry-mark",
        "--regexp-ignore-case",
        "-i",
        "--fixed-strings",
        "--extended-regexp",
        "--all-match",
        "--invert-grep",
        "--pickaxe-all",
        "--pickaxe-regex",
    },
    "show": _HISTORY_FLAGS | {"--pickaxe-all", "--pickaxe-regex"},
}
# Values are explicit forms, not arbitrary argv fragments. Long options here
# require '='; short options require a separate value. Numeric shorthand is
# handled separately below. No optional value can swallow a pinned flag.
_HISTORY_VALUES = {
    "--max-count": "number",
    "--skip": "number",
    "--unified": "number",
    "--abbrev": "number",
    "--format": "format",
    "--pretty": "format",
    "--diff-filter": "diff-filter",
    "--date": "date",
}
_VALUES = {
    "ls-files": {"--abbrev": "number"},
    "log": {
        **_HISTORY_VALUES,
        "--author": "text",
        "--committer": "text",
        "--grep": "text",
        "--since": "text",
        "--until": "text",
        "--after": "text",
        "--before": "text",
    },
    "show": _HISTORY_VALUES,
}
_SHORT_VALUES = {
    "ls-files": {},
    "log": {"-n": "number", "-U": "number", "-S": "text", "-G": "text"},
    "show": {"-n": "number", "-U": "number", "-S": "text", "-G": "text"},
}
_FORMATS = frozenset(
    {
        "oneline",
        "short",
        "medium",
        "full",
        "fuller",
        "reference",
        "email",
        "raw",
        "mboxrd",
    }
)
# Explicit inert pretty placeholders; in particular none of the %G signature
# placeholders. Do not accept arbitrary pretty.<name> aliases.
_FORMAT_TOKEN = re.compile(r"%(?:%|x[0-9a-fA-F]{2}|[hHstTpPdDbBn]|[ac][nNeEdDrtiIs])")
NO_FSMONITOR = ["-c", "core.fsmonitor=false"]
# Configured defaults `log` and `show` would otherwise honour; a `:<path>`
# revision reads the index, which runs the fsmonitor hook.
LOG_DEFAULTS = [
    *NO_FSMONITOR,
    "-c",
    "log.showSignature=false",
    "-c",
    "format.pretty=medium",
    "-c",
    "log.diffMerges=separate",
]
REASON = (
    "This audit is read-only: Bash runs only one plain "
    "`git -C <checkout> -c core.fsmonitor=false -c log.showSignature=false "
    "-c format.pretty=medium -c log.diffMerges=separate log|show "
    "--no-textconv …` or "
    "`git -C <checkout> -c core.fsmonitor=false ls-files …` command (`-C` "
    "once at most), with explicitly allowed options and value forms only; "
    "unknown options, abbreviations and combined flags are refused. "
    "Use -n <count>, -S <text>, -G <pattern>, --format=<format>, "
    "--pretty=<format>, --stat, -p, or ls-files -s -z for normal reads. "
    "Every tool stays inside your working directory. Use Read, Grep and Glob "
    "for files."
)


def inside(path: object, cwd: str) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    root = os.path.realpath(cwd)
    real = os.path.realpath(os.path.join(root, os.path.expanduser(path)))
    return real == root or real.startswith(root + os.sep)


def _value_allowed(kind: str, value: str) -> bool:
    if not value or value.startswith("-") or "\x00" in value:
        return False
    if kind == "number":
        return re.fullmatch(r"[0-9]+", value) is not None
    if kind == "format":
        if value in _FORMATS:
            return True
        for prefix in ("format:", "tformat:"):
            if value.startswith(prefix):
                value = value[len(prefix) :]
                break
        # At least one placeholder is required for an unprefixed format;
        # otherwise Git may resolve it as a configured pretty alias.
        return "%" in value and "%" not in _FORMAT_TOKEN.sub("", value)
    if kind == "diff-filter":
        return re.fullmatch(r"[ACDMRTUXBacdmrtuxb]+", value) is not None
    if kind == "date":
        return value in {
            "default",
            "relative",
            "local",
            "iso",
            "iso-strict",
            "rfc",
            "short",
            "raw",
            "human",
            "unix",
        }
    return kind == "text"


def _options_allowed(subcommand: str, args: list[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if "\x00" in arg:
            return False
        if arg == "--":
            # Everything after Git's separator is a literal pathspec, never
            # an option, even a filename beginning with '-'.
            return all("\x00" not in path for path in args[index:])
        if not arg.startswith("-"):
            continue  # revision, rev:path, range or pathspec
        if arg in _FLAGS[subcommand]:
            continue
        kind = _SHORT_VALUES[subcommand].get(arg)
        if kind:
            if index == len(args) or not _value_allowed(kind, args[index]):
                return False
            index += 1
            continue
        name, equal, value = arg.partition("=")
        kind = _VALUES[subcommand].get(name)
        if equal and kind and _value_allowed(kind, value):
            continue
        # Historical Git count spelling (-1, -20) and -n<count> are single
        # numeric values, never bundles. Likewise -U<context>.
        if subcommand in {"log", "show"} and re.fullmatch(r"-(?:[nU])?[0-9]+", arg):
            continue
        return False
    return True


def _git_denial(command: object, cwd: str) -> str | None:
    if not isinstance(command, str) or _OPERATORS & set(command):
        return REASON
    try:
        argv = shlex.split(command)
    except ValueError:
        return REASON
    # A word-start tilde expands to a home directory; `HEAD~1` does not.
    if argv[:1] != ["git"] or any(arg.startswith("~") for arg in argv):
        return REASON
    rest = argv[1:]
    if rest[:1] == ["-C"]:
        if len(rest) < 2 or not inside(rest[1], cwd):
            return REASON
        rest = rest[2:]
    # The hardening sits where no option can consume it as its value.
    pinned = len(LOG_DEFAULTS)
    if rest[:3] == [*NO_FSMONITOR, "ls-files"]:
        args = rest[3:]
        subcommand = "ls-files"
    elif rest[:pinned] == LOG_DEFAULTS and rest[pinned : pinned + 2] in (
        ["log", "--no-textconv"],
        ["show", "--no-textconv"],
    ):
        subcommand = rest[pinned]
        args = rest[pinned + 2 :]
    else:
        return REASON
    if not _options_allowed(subcommand, args):
        return REASON
    return None


def denial(tool: object, tool_input: object, cwd: object) -> str | None:
    if not isinstance(tool_input, dict) or not isinstance(cwd, str) or not cwd:
        return REASON
    if tool == "Bash":
        return _git_denial(tool_input.get("command"), cwd)
    if tool == "Read":
        return None if inside(tool_input.get("file_path"), cwd) else REASON
    if tool in {"Grep", "Glob"}:
        pattern = tool_input.get("pattern")
        if tool == "Glob" and (
            not isinstance(pattern, str)
            or pattern.startswith(("/", "~"))
            or ".." in pattern.split("/")
        ):
            return REASON
        return None if inside(tool_input.get("path") or ".", cwd) else REASON
    return REASON


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        reason = denial(
            payload.get("tool_name"), payload.get("tool_input"), payload.get("cwd")
        )
    except Exception:  # noqa: BLE001 -- any fault denies; a crash fails open
        reason = REASON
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
