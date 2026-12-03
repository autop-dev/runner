"""Parse and validate a setup write plan without performing I/O (spec 044 US3)."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import Any

from autop_runner.executor.authoring_turn import split
from autop_runner.redact import redact_text

CLAUDE_IMPORT = "@AGENTS.md\n"
ALLOWED_PATHS = {
    "product": frozenset(("AGENTS.md", "CLAUDE.md")),
    "control": frozenset(
        (
            "AGENTS.md",
            "CLAUDE.md",
            "specs/README.md",
            "profile/README.md",
            ".specify/memory/constitution.md",
        )
    ),
}
MAX_TOTAL_BYTES = 512 * 1024
MAX_FILE_BYTES = 64 * 1024
MAX_REPLY_BYTES = 64 * 1024
MAX_PR_BODY_BYTES = 16 * 1024
MAX_PR_TITLE_CHARS = 120
MAX_FILES_PER_REPO = 6
MAX_COMMANDS = 8
MAX_COMMAND_CHARS = 200
MAX_CHOICES = 6
MAX_CHOICE_CHARS = 120
MAX_SESSION_CHARS = 256
MAX_TEXT_CHARS = 1024 * 1024
MAX_WARNINGS = 50
MAX_WARNING_CHARS = 100

_TOP = {
    "ask": ("kind", "reply", "choices", "provider_session"),
    "plan": ("kind", "reply", "choices", "provider_session", "writes"),
}
_COMMON = ("index", "kind", "repo")
_WRITE = {
    "labels": _COMMON,
    "file": (*_COMMON, "path", "content", "replaces", "commands", "pr"),
    "control_bootstrap": (*_COMMON, "files", "pr"),
    "repo": _COMMON,
}


class _Invalid(Exception):
    pass


def parse(
    text: str, *, repos: set[str], control: str, facts: Mapping[str, Any]
) -> tuple[dict | None, str | None, list[str]]:
    """Return ``(result, error, unknown-key warnings)`` for one agent turn."""
    warnings: list[str] = []
    try:
        result = _parse(text, repos, control, facts, warnings)
    except (_Invalid, UnicodeEncodeError) as exc:
        error = str(exc) if isinstance(exc, _Invalid) else "invalid_json"
        result, failure = None, error
    else:
        failure = None
    shown = [
        redact_text(w, max_len=sys.maxsize)[:MAX_WARNING_CHARS]
        for w in warnings[:MAX_WARNINGS]
    ]
    if len(warnings) > MAX_WARNINGS:
        shown.append(f"dropped {len(warnings) - MAX_WARNINGS} more unknown keys")
    return result, failure, shown


def _parse(
    text: str,
    repos: set[str],
    control: str,
    facts: Mapping[str, Any],
    warnings: list[str],
) -> dict:
    if len(text) > MAX_TEXT_CHARS:
        raise _Invalid("total_too_large")
    prose, block = split(text, include_after=False)
    if block is None:
        raise _Invalid("no_terminal_block")
    if len(block.encode()) > MAX_TOTAL_BYTES:
        raise _Invalid("total_too_large")
    try:
        raw = json.loads(block)
    except (ValueError, RecursionError):
        raise _Invalid("invalid_json") from None
    if not isinstance(raw, dict):
        raise _Invalid("not_an_object")
    if any(redact_text(value, max_len=sys.maxsize) != value for value in _strings(raw)):
        raise _Invalid("redaction_would_alter")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _TOP:
        raise _Invalid("unknown_kind")
    raw = _known(raw, _TOP[kind], "", warnings)
    reply = prose or raw.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        raise _Invalid("reply_empty")
    if len(reply.encode()) > MAX_REPLY_BYTES:
        raise _Invalid("reply_too_large")
    result: dict[str, Any] = {"kind": kind, "reply": reply.strip()}
    _conversation_fields(raw, result)
    if kind == "plan":
        result["writes"] = _writes(raw.get("writes"), repos, control, facts, warnings)
    if result_too_large(result, reserve_verification=True):
        raise _Invalid("total_too_large")
    strings = list(_strings(result))
    if any(redact_text(value, max_len=sys.maxsize) != value for value in strings):
        raise _Invalid("redaction_would_alter")
    if any("\x00" in value for value in strings):
        raise _Invalid("invalid_json")
    return result


def result_too_large(result: Mapping[str, Any], *, reserve_verification=False) -> bool:
    room = dict(result)
    overhead = 0
    if reserve_verification:
        room["provider_session"] = "x" * MAX_SESSION_CHARS
        if result.get("kind") == "plan":
            room["writes"] = []
            for write in result["writes"]:
                projected = dict(write)
                commands = write.get("commands")
                if commands:
                    # Verification repeats both strings. Reserve another 128
                    # bytes per record for exit_status, seconds and note,
                    # including JSON keys, punctuation and numeric formatting.
                    projected["verification"] = commands
                    overhead += 128 * len(commands)
                room["writes"].append(projected)
    return (
        len(json.dumps(room, ensure_ascii=False).encode()) + overhead > MAX_TOTAL_BYTES
    )


def _conversation_fields(raw: dict, result: dict) -> None:
    choices = raw.get("choices")
    if choices is not None:
        if not isinstance(choices, list) or not all(
            isinstance(choice, str)
            and choice.strip()
            and len(choice) <= MAX_CHOICE_CHARS
            for choice in choices
        ):
            raise _Invalid("choices_invalid")
        if len(choices) > MAX_CHOICES:
            raise _Invalid("choices_too_many")
        result["choices"] = choices
    session = raw.get("provider_session")
    if session is not None:
        if not isinstance(session, str) or not 0 < len(session) <= MAX_SESSION_CHARS:
            raise _Invalid("provider_session_invalid")
        result["provider_session"] = session


def _writes(
    value: Any,
    repos: set[str],
    control: str,
    facts: Mapping[str, Any],
    warnings: list[str],
) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise _Invalid("writes_empty")
    allowed = {name.lower(): name for name in (*repos, control) if name}
    writes: list[dict] = []
    for index, raw in enumerate(value):
        prefix = f"writes[{index}]"
        if not isinstance(raw, dict):
            raise _Invalid(f"{prefix}: not_an_object")
        kind = raw.get("kind")
        if not isinstance(kind, str) or kind not in _WRITE:
            raise _Invalid(f"{prefix}: kind")
        raw = _known(raw, _WRITE[kind], f"{prefix}.", warnings)
        if not _is_int(raw.get("index")) or raw["index"] != index:
            raise _Invalid(f"{prefix}: index")
        repo = raw.get("repo")
        if not isinstance(repo, str) or repo.lower() not in allowed:
            raise _Invalid(f"{prefix}: repo_outside_project")
        common = {"index": index, "kind": kind, "repo": allowed[repo.lower()]}
        if kind == "file":
            common.update(_file(raw, common["repo"], control, facts, warnings, prefix))
        elif kind == "control_bootstrap":
            common.update(
                _bootstrap(raw, common["repo"], control, facts, warnings, prefix)
            )
        writes.append(common)
    _structure(writes, control)
    return writes


def _file(
    raw: dict,
    repo: str,
    control: str,
    facts: Mapping[str, Any],
    warnings: list[str],
    prefix: str,
) -> dict:
    path, content, replaces = raw.get("path"), raw.get("content"), raw.get("replaces")
    paths = ALLOWED_PATHS["control" if repo.lower() == control.lower() else "product"]
    if not isinstance(path, str) or path not in paths:
        raise _Invalid(f"{prefix}: path_not_allowed")
    if not isinstance(content, str):
        raise _Invalid(f"{prefix}: content")
    if len(content.encode()) > MAX_FILE_BYTES:
        raise _Invalid(f"{prefix}: file_too_large")
    if path == "CLAUDE.md" and content != CLAUDE_IMPORT:
        raise _Invalid(f"{prefix}: claude_import")
    present = _present(facts, repo, path, control)
    if present is None or not isinstance(replaces, bool) or replaces != present:
        raise _Invalid(f"{prefix}: replaces_mismatch")
    item = {"path": path, "content": content, "replaces": replaces}
    commands = raw.get("commands")
    product_agents = repo.lower() != control.lower() and path == "AGENTS.md"
    if product_agents and (not isinstance(commands, list) or not commands):
        raise _Invalid(f"{prefix}: commands_missing")
    if commands is not None:
        if not isinstance(commands, list):
            raise _Invalid(f"{prefix}: commands_invalid")
        if len(commands) > MAX_COMMANDS:
            raise _Invalid(f"{prefix}: commands_too_many")
        item["commands"] = [
            _command(command, warnings, f"{prefix}.commands[{i}]")
            for i, command in enumerate(commands)
        ]
    if raw.get("pr") is not None:
        item["pr"] = _pr(raw["pr"], warnings, f"{prefix}.pr")
    return item


def _command(value: Any, warnings: list[str], prefix: str) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(f"{prefix}: command_invalid")
    value = _known(value, ("name", "command"), f"{prefix}.", warnings)
    name, command = value.get("name"), value.get("command")
    if not isinstance(name, str) or not name.strip():
        raise _Invalid(f"{prefix}: command_invalid")
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > MAX_COMMAND_CHARS
        or "\n" in command
        or "\r" in command
    ):
        raise _Invalid(f"{prefix}: command_invalid")
    return {"name": name, "command": command}


def _bootstrap(
    raw: dict,
    repo: str,
    control: str,
    facts: Mapping[str, Any],
    warnings: list[str],
    prefix: str,
) -> dict:
    if repo.lower() != control.lower():
        raise _Invalid(f"{prefix}: bootstrap_repo")
    if (
        _present(facts, control, ".specify/scripts/bash/create-new-feature.sh", control)
        is not False
    ):
        raise _Invalid(f"{prefix}: bootstrap_not_needed")
    files = raw.get("files")
    required = {"AGENTS.md", ".specify/memory/constitution.md"}
    if not isinstance(files, dict) or set(files) != required:
        raise _Invalid(f"{prefix}: bootstrap_files")
    files = _known(files, tuple(required), f"{prefix}.files.", warnings)
    if any(
        not isinstance(content, str) or "{{" in content for content in files.values()
    ):
        raise _Invalid(f"{prefix}: bootstrap_files")
    if any(len(content.encode()) > MAX_FILE_BYTES for content in files.values()):
        raise _Invalid(f"{prefix}: file_too_large")
    if raw.get("pr") is None:
        raise _Invalid(f"{prefix}: pr_missing")
    return {"files": files, "pr": _pr(raw["pr"], warnings, f"{prefix}.pr")}


def _pr(value: Any, warnings: list[str], prefix: str) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(f"{prefix}: pr_invalid")
    value = _known(value, ("title", "body"), f"{prefix}.", warnings)
    title, body = value.get("title"), value.get("body")
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > MAX_PR_TITLE_CHARS
        or "\n" in title
        or "\r" in title
    ):
        raise _Invalid(f"{prefix}: pr_title")
    if not isinstance(body, str) or len(body.encode()) > MAX_PR_BODY_BYTES:
        raise _Invalid(f"{prefix}: pr_body_too_large")
    return {"title": title, "body": body}


def _structure(writes: list[dict], control: str) -> None:
    bootstraps = [write for write in writes if write["kind"] == "control_bootstrap"]
    if len(bootstraps) > 1:
        raise _Invalid("bootstrap_duplicate")
    if bootstraps and bootstraps[0]["repo"].lower() != control.lower():
        raise _Invalid("bootstrap_repo")
    repos = {write["repo"] for write in writes}
    for repo in repos:
        selected = [write for write in writes if write["repo"] == repo]
        if sum(write["kind"] == "labels" for write in selected) > 1:
            raise _Invalid("labels_duplicate")
        files = [write for write in selected if write["kind"] == "file"]
        if len(files) > MAX_FILES_PER_REPO:
            raise _Invalid("files_too_many")
        prs = [write for write in selected if "pr" in write]
        if (
            files or any(w["kind"] == "control_bootstrap" for w in selected)
        ) and not prs:
            raise _Invalid("pr_missing")
        if len(prs) > 1:
            raise _Invalid("pr_duplicate")
        writable = [w for w in selected if w["kind"] not in {"labels", "repo"}]
        if prs and writable and prs[0] is not writable[0]:
            raise _Invalid("pr_not_first")


def _present(
    facts: Mapping[str, Any], repo: str, path: str, control: str
) -> bool | None:
    target: Any = None
    if repo.lower() == control.lower():
        target = facts.get("control_repo") or facts.get("control")
    else:
        candidates = facts.get("repositories") or facts.get("repos") or ()
        if isinstance(candidates, Mapping):
            candidates = [
                {"name": name, **value}
                if isinstance(value, Mapping)
                else {"name": name}
                for name, value in candidates.items()
            ]
        for candidate in candidates:
            if isinstance(candidate, Mapping):
                name = (
                    candidate.get("full_name")
                    or candidate.get("repo")
                    or candidate.get("name")
                )
                if isinstance(name, str) and name.lower() == repo.lower():
                    target = candidate
                    break
    if not isinstance(target, Mapping):
        return None
    files = target.get("files", target)
    if isinstance(files, Mapping):
        if files.get("error") or path not in files:
            return None
        value = files[path]
        if isinstance(value, Mapping):
            if value.get("error"):
                return None
            if "present" in value:
                value = value["present"]
            elif "exists" in value:
                value = value["exists"]
            else:
                return None
        return value if isinstance(value, bool) else None
    if isinstance(files, list):
        return path in files
    return None


def _known(value: dict, keys: tuple[str, ...], where: str, warnings: list[str]) -> dict:
    for key in value:
        if key not in keys:
            warnings.append(f"dropped unknown key {where}{key}")
    return {key: item for key, item in value.items() if key in keys}


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
