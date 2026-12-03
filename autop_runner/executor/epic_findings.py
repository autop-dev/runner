"""Validated defect reports produced by an ``epic_finalize`` agent.

The findings file is worktree-local runner scratch.  It uses ``ci_verdict``'s
descriptor-based file handling so a tracked path, symlink, FIFO, device, or
oversized file is never accepted or followed.  The plane validates the same
contract again before filing anything (control spec 060).
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from autop_runner.executor import ci_verdict
from autop_runner.redact import redact_text

FILE = ".autop/findings.json"
MAX_FINDINGS = 10
MAX_JSON_BYTES = 32 * 1024
LIMITS = {"title": 120, "problem": 2_000, "evidence": 2_000, "repairs": 200}
FIELDS = frozenset({"repo", "key", *LIMITS})
KEY_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_FIELDS_TEXT = ", ".join(sorted(FIELDS))


def fingerprint(epic_ref: str, repo: str, key: str) -> str:
    """Return the contract's stable 16-hex identity for one finding."""
    text = f"{epic_ref.strip().lower()}\n{repo.strip().lower()}\n{key.strip()}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _allowed_names(allowed: Iterable[str] | Mapping[str, str]) -> dict[str, str]:
    pairs = (
        allowed.items()
        if isinstance(allowed, Mapping)
        else ((name, name) for name in allowed)
    )
    return {
        str(name).strip().casefold(): str(canonical).strip()
        for name, canonical in pairs
        if str(name).strip() and str(canonical).strip()
    }


def _redact(value: str) -> str:
    return redact_text(value, max_len=max(len(value), 1))


def validate(
    doc: Any, allowed: Iterable[str] | Mapping[str, str], epic_ref: str
) -> list[dict[str, str]] | str:
    """Return validated findings, or the first V1-V11 reason text."""
    if not isinstance(doc, dict) or set(doc) != {"version", "findings"}:
        return "not a findings document"
    if type(doc["version"]) is not int or doc["version"] != 1:
        return "unsupported version"
    items = doc["findings"]
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= MAX_FINDINGS
        or not all(isinstance(item, dict) for item in items)
    ):
        return f"findings must be a list of 1 to {MAX_FINDINGS}"

    repos = _allowed_names(allowed)
    out: list[dict[str, str]] = []
    seen: dict[str, dict[str, str]] = {}
    for index, item in enumerate(items, 1):
        if set(item) != FIELDS:
            return f"finding {index} does not have exactly {_FIELDS_TEXT}"
        if not all(
            isinstance(item[field], str)
            and "\x00" not in item[field]
            and (field == "repairs" or bool(item[field].strip()))
            for field in FIELDS
        ):
            return f"finding {index} has an empty or non-text field"

        redacted = {field: _redact(item[field].strip()) for field in FIELDS}
        repo = repos.get(redacted["repo"].casefold())
        if repo is None:
            return f"finding {index} targets a repository outside the release set"
        key = redacted["key"]
        if len(key) > 64 or KEY_RE.fullmatch(key) is None:
            return f"finding {index} has an invalid key"

        clean = {
            "repo": repo,
            "key": key,
            **{field: redacted[field][:cap] for field, cap in LIMITS.items()},
        }
        finding_fp = fingerprint(epic_ref, repo, key)
        previous = seen.get(finding_fp)
        if previous is not None:
            if clean != previous:
                return f"finding {index} repeats a fingerprint with different content"
            continue
        seen[finding_fp] = clean
        out.append(clean | {"fingerprint": finding_fp})

    try:
        size = len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode())
    except UnicodeEncodeError:
        size = MAX_JSON_BYTES + 1
    if size > MAX_JSON_BYTES:
        return f"the findings exceed {MAX_JSON_BYTES} bytes"
    return out


def clear(wt: pathlib.Path) -> bool:
    """Remove a stale findings file without following worktree symlinks."""
    return ci_verdict.clear(wt, FILE)


def read(
    wt: pathlib.Path, allowed: Iterable[str] | Mapping[str, str], epic_ref: str
) -> tuple[list[dict[str, str]] | None, str]:
    """Read, remove, and validate the agent's bounded findings file."""
    try:
        ci_verdict.path(wt, FILE).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None, ""
    except OSError:
        pass
    if ci_verdict.tracked(wt, FILE):
        return None, "invalid: tracked by the repository"
    try:
        raw = ci_verdict._load(wt, FILE)
    except (OSError, UnicodeDecodeError):
        raw = None
    finally:
        removed = clear(wt)
    try:
        ci_verdict.path(wt, FILE).lstat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        raw = None
    else:
        raw = None
    if raw is None or not removed:
        return None, "invalid: not a JSON object"
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        doc = None
    findings = validate(doc, allowed, epic_ref)
    if isinstance(findings, str):
        return None, f"invalid: {findings}"
    return findings, ""


def instructions(repos: Iterable[str]) -> str:
    """The findings paragraph appended to both finalize prompt variants."""
    names = list(dict.fromkeys(str(repo) for repo in repos if str(repo)))
    allowed = ", ".join(f"`{repo}`" for repo in names) or "(none)"
    return (
        "Finalize never fixes a defect. Resolving the default-branch merge's "
        "conflicts is part of finalize; fixing a defect is not. If you "
        "reproduce a defect in the code, do not fix or commit that defect. Do "
        "not push the integration branch or open a PR. "
        f"Instead write `{FILE}` with exactly this JSON shape and stop: "
        '{"version": 1, "findings": [{"repo": "<owner/name>", "key": '
        '"<stable-lowercase-kebab-key>", "title": "<title>", "problem": '
        '"<what is wrong>", "evidence": "<how you reproduced it>", '
        '"repairs": "<related story or repair scope, or empty>"}]}. '
        f"A finding's `repo` must be one of: {allowed}. Record every reproduced "
        "defect before stopping. An environmental stop is not a finding: stop "
        "and explain it instead. The file is runner scratch; never commit it."
    )
