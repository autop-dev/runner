"""PreToolUse guard for the read-only `project_audit` run (control spec 035
US4, DECISIONS.md R020).

`--allowedTools` does not restrict a run under skipped permissions, so the
audit's tool policy is enforced here. Bash runs one plain
`git [-C <dir>] -c core.fsmonitor=false -c log.showSignature=false
-c format.pretty=medium -c log.diffMerges=separate log|show --no-textconv …`
or `git [-C <dir>] -c core.fsmonitor=false ls-files …` command: no shell
operator, expansion or glob, no option that writes a file or runs an external
diff, textconv, fsmonitor, alternate-refs or merge program, nor any
abbreviation of one (Git's option parser takes an unambiguous prefix such as
`--out=` or `--textcon`; Git runs configured textconv filters for `log -p`
and `show` by default, and the fsmonitor hook whenever it reads the index:
`ls-files`, `--indexed-objects` or a `:<path>` revision; `--alternate-refs`
runs `core.alternateRefsCommand`; `--remerge-diff`, a `--diff-merges` choice
or a `log.diffMerges=remerge` default re-merges, running configured merge
drivers;
`--submodule=diff` enters retained child checkouts whose external diff and
textconv programs are not protected by the parent's flags;
`ls-files --recurse-submodules` enters uninspected child repositories, where
expanding a sparse index can fetch missing objects using child configuration;
`ls-files --modified` (`-m`, alone or bundled) compares worktree content with
the index, running a configured clean filter for a stat-dirty or racily
clean entry),
no signature verification (`--show-signature`, a `log.showSignature` default
or a `%G` placeholder, inline, in a `pretty.<name>` alias or in a
`format.pretty` default, runs the GPG program), and
one `-C` only (Git resolves successive `-C` arguments cumulatively). Read,
Grep, Glob and `git -C` stay inside the scratch directory the agent runs in
(symlinks resolved). Anything else, an unreadable payload included, is denied (fail
closed): a prompt injected through repository text must not write to the
shared clone, its hooks or config, read the machine's credentials, or send a
file off the machine.
"""

from __future__ import annotations

import json
import os
import shlex
import sys

_OPERATORS = frozenset(";&|<>()`$\n\\{}*?[]")
_REFUSED = (
    "output",
    "ext-diff",
    "textconv",
    "show-signature",
    "remerge-diff",
    "diff-merges",
    "indexed-objects",
    "alternate-refs",
    "submodule",
)
# `ls-files` options that run clean filters or enter uninspected children.
_LS_FILES_REFUSED = ("modified", "recurse-submodules")
_LS_FILES_SHORT_REFUSED = frozenset("m")
# Named formats Git defines itself; any other name is a `pretty.<name>` alias.
_FORMATS = frozenset(
    {"oneline", "short", "medium", "full", "fuller", "reference", "email", "raw"}
).union({"mboxrd"})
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
    "once at most), without a pipeline, redirection, substitution, glob, "
    "--output, --ext-diff, --textconv, --show-signature, --remerge-diff or "
    "--diff-merges, --indexed-objects, --alternate-refs or --submodule, nor "
    "ls-files --recurse-submodules, --modified or -m "
    "(nor an abbreviation or bundle of one), "
    "a %G placeholder or a named format alias, and "
    "every tool stays inside your "
    "working directory. Use Read, Grep and Glob for files."
)


def inside(path: object, cwd: str) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    root = os.path.realpath(cwd)
    real = os.path.realpath(os.path.join(root, os.path.expanduser(path)))
    return real == root or real.startswith(root + os.sep)


def _abbreviates(arg: str, options: tuple[str, ...]) -> bool:
    """A long option that is, extends or abbreviates one of `options`."""
    if not arg.startswith("--"):
        return False
    name = arg[2:].partition("=")[0]
    return bool(name) and any(
        option.startswith(name) or name.startswith(option) for option in options
    )


def _ls_files_refused(arg: str) -> bool:
    """An `ls-files` option that compares worktree content or recurses,
    including abbreviations and `-m` alone or in a short-option bundle."""
    if arg.startswith("--"):
        return _abbreviates(arg, _LS_FILES_REFUSED)
    return arg.startswith("-") and bool(_LS_FILES_SHORT_REFUSED & set(arg[1:]))


def _refused(arg: str) -> bool:
    """A long option that is, extends or abbreviates a refused option, or a
    format that verifies a signature (`%G…`) or names a configured alias."""
    if "%G" in arg:
        return True
    if not arg.startswith("--"):
        return False
    name, _, value = arg[2:].partition("=")
    named = value and "%" not in value and not value.startswith(("format:", "tformat:"))
    if name in ("pretty", "format") and named and value not in _FORMATS:
        return True
    return _abbreviates(arg, _REFUSED)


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
        if any(_ls_files_refused(arg) for arg in args):
            return REASON
    elif rest[:pinned] == LOG_DEFAULTS and rest[pinned : pinned + 2] in (
        ["log", "--no-textconv"],
        ["show", "--no-textconv"],
    ):
        args = rest[pinned + 2 :]
    else:
        return REASON
    if any(_refused(arg) for arg in args):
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
