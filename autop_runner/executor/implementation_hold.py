"""Live machine-readable holds, checked before implement publication/recovery.

WIP on a remote branch proves preservation, not completion. Never infer a
handoff from agent prose: require issue labels or structured dependencies.
Unreadable state also withholds publication; the job token stays repo-scoped.
A blocker in a sibling repository is outside that token and is left to the
plane's organisation-scoped re-check (C24).
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess

from autop_runner.executor.outcome import RunOutcome
from autop_runner.forge import calls as forge
from autop_runner.forge.host import CREDENTIAL_HOST

UNKNOWN = "could not verify implementation holds"
READY_LABEL = "release-ready"
_LINE = re.compile(r"^\s*blocked[- ]by:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


def _ready(row) -> bool | None:
    labels = row.get("labels")
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str)
        for label in labels
    ):
        return None
    return any(label["name"] == READY_LABEL for label in labels)


def reason(read, repo: str, issue: int, question_label="blocked-on-question") -> str:
    """`read(path, pages=False)` returns parsed JSON or None on a failed read.

    Keep this policy aligned with atc.flows.implementation_hold: labels,
    native dependencies and the board's existing Blocked-by body syntax.
    """
    found = read(f"repos/{repo}/issues/{issue}")
    if not isinstance(found, dict) or found.get("state") not in {"open", "closed"}:
        return UNKNOWN
    labels = found.get("labels") or []
    if not isinstance(labels, list) or any(
        not isinstance(lb, dict) or not isinstance(lb.get("name"), str) for lb in labels
    ):
        return UNKNOWN
    names = {lb.get("name") for lb in labels}
    for label in (question_label, "needs-human", "human-task"):
        if label in names:
            return f"{label} hold on issue #{issue}"
    pages = read(f"repos/{repo}/issues/{issue}/dependencies/blocked_by", pages=True)
    if not isinstance(pages, list) or len(pages) > 10:
        return UNKNOWN
    native = set()
    for page in pages:
        if not isinstance(page, list):
            return UNKNOWN
        for row in page:
            if not isinstance(row, dict) or row.get("state") not in {"open", "closed"}:
                return UNKNOWN
            if row["state"] == "open":
                ready = _ready(row)
                if ready is None:
                    return UNKNOWN
                if ready:
                    continue
                return "open native implementation dependency"
            # The native endpoint already supplies live state for private
            # cross-repo blockers. Do not re-read the same issue with a token
            # deliberately restricted to the worked repository.
            identity = re.fullmatch(
                rf"https://api\.{re.escape(CREDENTIAL_HOST)}/repos/"
                r"([\w.-]+/[\w.-]+)/issues/([1-9]\d*)",
                str(row.get("url") or ""),
            )
            if (
                identity
                and identity[1].split("/")[0].lower() == repo.split("/")[0].lower()
            ):
                native.add((identity[1].lower(), int(identity[2])))
    refs = {
        (owner_repo or repo, int(number))
        for line in _LINE.findall(str(found.get("body") or ""))
        for owner_repo, number in _REF.findall(line)
    }
    if len(refs) > 100:
        return UNKNOWN
    for owner_repo, number in sorted(refs):
        if owner_repo.split("/")[0].lower() != repo.split("/")[0].lower():
            return UNKNOWN
        if (owner_repo.lower(), number) in native:
            continue
        dependency = read(f"repos/{owner_repo}/issues/{number}")
        if not isinstance(dependency, dict) or dependency.get("state") not in {
            "open",
            "closed",
        }:
            if owner_repo.lower() != repo.lower():
                # C24: the job token reads only the worked repository, and
                # GitHub omits other repositories' rows from the native
                # endpoint too, so a sibling repo's blocker is never readable
                # here. Failing closed made every pick end blocked while the
                # sweep (org-wide view) unblocked it again: a 5-minute loop.
                # The plane re-reads it live with organisation scope at
                # terminal (`verify_report`) and at each promotion boundary.
                continue
            return UNKNOWN
        if dependency["state"] == "open":
            ready = _ready(dependency)
            if ready is None:
                return UNKNOWN
            if ready:
                continue
            return f"open implementation dependency {owner_repo}#{number}"
    return ""


def check(repo: str, issue: int, env, question_label="blocked-on-question") -> str:
    def read(path, pages=False):
        try:
            result = forge.api_get(path, paginate=pages, env=env)
            return json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    return reason(read, repo, issue, question_label)


def guard(
    outcome: RunOutcome,
    repo: str,
    issue: int,
    env,
    question_label="blocked-on-question",
) -> RunOutcome:
    if outcome.subtype in {
        "cancelled",
        "credential_invalid",
        "publication_check_auth_failed",
    }:
        return outcome
    held = check(repo, issue, env, question_label)
    if not held:
        return outcome
    return dataclasses.replace(
        outcome, ok=False, subtype="implementation_blocked", result=held
    )
