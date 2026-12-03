"""PreToolUse guard for read-only reviewer runs: no machine-wide searches and
no GitHub reads outside the reviewed or packet-declared repositories (R048).

shop-web#344 (2026-11-22): a PR reviewer looked for the pinned spec with
`gh api repos/<control repo>/contents/specs?ref=…` (the job token cannot read
the control repo) and then `find ~ -maxdepth 6 -type d -name '2050-*'
2>/dev/null | head` on a direct-host Mac. The crawl printed nothing for five
minutes, the shell-phase watchdog killed the reviewer, and the plane posted a
FAILURE status that read like a code verdict — twice. The spec was already in
the prompt and, from protocol 32, staged beside the checkout.

Refused, with a reason that names where the spec is:

* a filesystem crawl (`find`, `du`, `tree`, `fd`, `ls -R`, `grep -r`, `rg`)
  whose path is the filesystem root, the home directory or one of its
  ancestors (`/`, `~`, `$HOME`, `/Users`, `/home`); and any `locate` or
  `mdfind`, which search the whole disk's index;
* a `gh` call that names a repository other than this review's or one of its
  packet-declared read repositories
  (`gh api repos/<owner>/<repo>/…`, `--repo`/`-R`, `gh repo <verb> <repo>`)
  when the runner exported the review's repository.

This is a usability guard, not a sandbox (as `verification_guard`): it fails
open on anything it cannot parse, and the reviewer's per-command shell
timeout still bounds whatever it lets through.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import sys

from autop_runner.credentials.git_helper import normalize_gh_repo

REPO_ENV = "AUTOP_REVIEW_REPO"
READ_REPOS_ENV = "AUTOP_CREDENTIAL_READ_REPOS"
SPEC_DIR_ENV = "AUTOP_REVIEW_SPEC_DIR"

_OPERATORS = frozenset(";&|<>()\n")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_CRAWLERS = frozenset({"find", "gfind", "du", "tree", "fd", "fdfind", "rg"})
_INDEX_SEARCH = frozenset({"locate", "mlocate", "plocate", "mdfind"})
_GREP = frozenset({"grep", "egrep", "fgrep", "ggrep"})
_REPO_PATH = re.compile(r"^/?repos/([^/?#\s]+)/([^/?#\s]+)")
_REPO_VERBS = frozenset({"view", "clone"})


def _home() -> str:
    return os.path.normpath(os.environ.get("HOME") or os.path.expanduser("~"))


def is_broad(path: str) -> bool:
    """Whether a path argument is `/`, the home directory or an ancestor."""
    if not path or path.startswith("-"):
        return False
    home = _home()
    for prefix in ("${HOME}", "$HOME", "~"):
        if path == prefix or path.startswith(prefix + "/"):
            path = home + path[len(prefix) :]
            break
    else:
        if path.startswith("~"):  # `~user`: another account's home
            return True
    if not path.startswith("/"):
        return False
    path = os.path.normpath(path)
    return path == "/" or path == home or home.startswith(path.rstrip("/") + "/")


def _paths(name: str, args: list[str]) -> list[str]:
    """The path operands of one crawler invocation."""
    if name in {"find", "gfind"}:
        paths = []
        for arg in args:
            if arg in {"-H", "-L", "-P"} or arg.startswith("-O"):
                continue
            if arg.startswith("-") or arg in {"(", "!", ")"}:
                break
            paths.append(arg)
        return paths
    return [arg for arg in args if not arg.startswith("-")]


def _recursive(name: str, args: list[str]) -> bool:
    if name in _GREP:
        return any(
            arg in {"--recursive", "--dereference-recursive"}
            or (
                arg.startswith("-")
                and not arg.startswith("--")
                and set("rR") & set(arg)
            )
            for arg in args
        )
    if name == "ls":
        return any(
            arg == "--recursive"
            or (arg.startswith("-") and not arg.startswith("--") and "R" in arg)
            for arg in args
        )
    return name in _CRAWLERS


def _other_repo(words: list[str], repo: str) -> str:
    """The undeclared `owner/name` one `gh` invocation reads, or ""."""
    if not repo:
        return ""
    allowed = {
        name.strip().casefold()
        for name in (repo, *os.environ.get(READ_REPOS_ENV, "").split(","))
        if name.strip()
    }
    named: list[str] = []
    for index, word in enumerate(words):
        if word in {"--repo", "-R"} and index + 1 < len(words):
            named.append(words[index + 1])
        elif word.startswith("--repo="):
            named.append(word.split("=", 1)[1])
        elif word.startswith("-R") and len(word) > 2:
            named.append(word[2:])
    if words[1:2] == ["api"]:
        for word in words[2:]:
            match = _REPO_PATH.match(word)
            if match:
                named.append(f"{match.group(1)}/{match.group(2)}")
    if words[1:2] == ["repo"] and words[2:3] and words[2] in _REPO_VERBS:
        named.extend(w for w in words[3:4] if not w.startswith("-"))
    for name in named:
        normalized = normalize_gh_repo(name)
        if "/" in name and normalized.casefold() not in allowed:
            return name
    return ""


def _words(segment: list[str]) -> list[str]:
    while segment and (
        _ASSIGNMENT.match(segment[0])
        or pathlib.Path(segment[0]).name
        in {
            "env",
            "command",
            "exec",
            "time",
            "nice",
            "timeout",
            "gtimeout",
            "autop-tool-output",
        }
    ):
        head = pathlib.Path(segment[0]).name
        segment = segment[1:]
        if head in {"timeout", "gtimeout"}:
            # `timeout [-s SIG] [-k D] DURATION cmd …`
            while segment and segment[0].startswith("-"):
                segment = segment[2:] if segment[0] in {"-s", "-k"} else segment[1:]
            segment = segment[1:]
    return segment


def _reason(text: str) -> str:
    spec = os.environ.get(SPEC_DIR_ENV, "")
    where = (
        f"The pinned spec is staged read-only at `{spec}` and its excerpt is "
        "in the SPEC section of your prompt."
        if spec
        else "The pinned spec's excerpt is in the SPEC section of your prompt."
    )
    return (
        f"{text} {where} Review from your working directory, the prompt and "
        "those files; report anything you cannot verify as a finding."
    )


def denial(command: str, *, depth: int = 0) -> str | None:
    """Why this reviewer shell command is refused, or None."""
    if depth > 4:
        return None
    try:
        lexer = shlex.shlex(command.strip(), posix=True, punctuation_chars=";&|<>()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    if "<<" in tokens or "<<-" in tokens:
        return None
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token and set(token) <= _OPERATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    repo = os.environ.get(REPO_ENV, "").strip()
    for segment in segments:
        words = _words(segment)
        if not words:
            continue
        name = pathlib.Path(words[0]).name
        if name in _INDEX_SEARCH:
            return _reason(
                "A review never searches the machine's file index: it is "
                "unbounded and the spec is not stored there."
            )
        if _recursive(name, words[1:]) and any(
            is_broad(p) for p in _paths(name, words[1:])
        ):
            return _reason(
                "A review never searches the whole filesystem or the home "
                "directory: such a crawl can run for minutes without output and "
                "is stopped as a stalled shell phase."
            )
        if name == "gh":
            other = _other_repo(words, repo)
            if other:
                return _reason(
                    f"This review's GitHub token cannot read undeclared "
                    f"repository {other}; it may read {repo} and the "
                    "packet-declared read repositories."
                )
        if name in {"sh", "bash", "zsh", "dash"}:
            for index, word in enumerate(words[1:], 1):
                if word.startswith("-") and "c" in word and index + 1 < len(words):
                    nested = words[index + 1 :]
                    if nested[0] == "--":
                        nested = nested[1:]
                    reason = nested and denial(nested[0], depth=depth + 1)
                    if reason:
                        return reason
    return None


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        command = payload.get("tool_input", {}).get("command", "")
        reason = denial(command) if isinstance(command, str) else None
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
