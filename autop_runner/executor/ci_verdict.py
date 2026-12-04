"""The `ci_fix` agent's non-code verdict (control spec 020, contracts/protocol.md).

The agent classifies a red head before touching code; for an infrastructure or
billing failure it changes nothing and writes `.autop/ci_verdict.json`. The
runner clears that file before the agent starts and reads, validates, redacts,
bounds and removes it after the run. The plane validates it again
(`atc.flows.ci_rerun.validate`), so the vocabulary and limits must match.

A verdict the repository itself tracks (a PR branch or a merged base carrying
the path) is never the agent's: it is neither removed nor accepted. Evidence is
the agent's own one-line summary (FR-021): a multi-line value, the shape of a
pasted log excerpt, is refused rather than forwarded.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import pathlib
import stat
import subprocess

from autop_runner import gitenv
from autop_runner.redact import redact_text

FILE = ".autop/ci_verdict.json"
CAUSES: dict[str, tuple[str, ...]] = {
    "infrastructure": (
        "github_outage",
        "runner_unavailable",
        "network",
        "external_service",
    ),
    "billing": ("spending_limit", "payment_failed"),
}
EVIDENCE_LIMIT = 600
CHECKS_LIMIT = 20
CHECK_NAME_LIMIT = 120
# Far above any valid verdict; a larger file is never read.
MAX_BYTES = 65_536


def path(wt: pathlib.Path, name: str = FILE) -> pathlib.Path:
    return pathlib.Path(wt) / name


def tracked(wt: pathlib.Path, name: str = FILE) -> bool:
    """Whether the repository tracks the verdict path; unknown counts as
    tracked (fail closed). A directory that is no checkout tracks nothing."""
    if not (pathlib.Path(wt) / ".git").exists():
        return False
    try:
        gitenv.refuse_unsafe_local_config(pathlib.Path(wt))
        p = subprocess.run(
            ["git", "ls-files", "--cached", "--", name],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=30,
            env=gitenv.runner_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return p.returncode != 0 or bool(p.stdout.strip())


def _scratch(wt: pathlib.Path, name: str = FILE) -> int:
    """A descriptor on the worktree's own scratch directory, opened relative to
    the worktree without following a symlink: whatever later replaces the path
    is never acted on."""
    wt_fd = os.open(wt, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        return os.open(
            pathlib.PurePosixPath(name).parent.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_DIRECTORY,
            dir_fd=wt_fd,
        )
    finally:
        os.close(wt_fd)


def clear(wt: pathlib.Path, name: str = FILE) -> bool:
    """Remove a verdict a reused worktree kept from an earlier run. True only
    when no file the next read could accept is left (FR-002): the caller must
    not ask for a verdict otherwise, or a stale one would classify the run."""
    is_tracked = tracked(wt) if name == FILE else tracked(wt, name)
    if is_tracked:  # the repository's file: never removed, never accepted
        return True
    basename = pathlib.PurePosixPath(name).name
    try:
        dir_fd = _scratch(wt, name)
    except FileNotFoundError:
        return True
    except OSError as e:  # a symlinked or non-directory scratch is never read
        return e.errno in (errno.ELOOP, errno.ENOTDIR)
    try:
        with contextlib.suppress(OSError):
            os.unlink(basename, dir_fd=dir_fd)
        try:  # a directory there is never a verdict; a stuck file may be
            info = os.stat(basename, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return not stat.S_ISREG(info.st_mode)
    finally:
        os.close(dir_fd)


def _load(wt: pathlib.Path, name: str = FILE) -> str | None:
    """The verdict's text, or None for anything but a bounded regular file.

    Read through descriptors so nothing swapped in after a check is followed,
    blocked on or buffered unbounded: the scratch directory and the file are
    opened relative to their verified parent without following a symlink, the
    file without waiting on a FIFO, validated with `fstat` on the descriptor it
    is read from, and never more than MAX_BYTES is accepted however it grows."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    dir_fd = _scratch(wt, name)
    try:
        fd = os.open(pathlib.PurePosixPath(name).name, flags, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return None
        data = b""
        while len(data) <= MAX_BYTES:
            chunk = os.read(fd, MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    return None if len(data) > MAX_BYTES else data.decode("utf-8")


def read(wt: pathlib.Path) -> tuple[dict | None, str]:
    """(verdict, "") for a valid file, (None, "invalid: <reason>") for one
    that is not, (None, "") when the agent wrote none. Always removes it."""
    try:
        path(wt).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None, ""
    except OSError:
        pass
    if tracked(wt):  # the repository's file, not the agent's verdict
        return None, "invalid: tracked by the repository"
    try:  # only a bounded regular file: never a symlink, FIFO or device
        raw = _load(wt)
    except (OSError, UnicodeDecodeError):
        raw = None
    finally:
        clear(wt)
    try:
        value = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        return None, "invalid: not a JSON object"
    cause, category = value.get("cause"), value.get("category")
    evidence, checks = value.get("evidence"), value.get("checks")
    if not isinstance(cause, str) or cause not in CAUSES:
        return None, "invalid: unknown cause"
    if category not in CAUSES[cause]:
        return None, "invalid: category does not match cause"
    if not isinstance(evidence, str):
        return None, "invalid: evidence is not text"
    if "\n" in evidence or "\r" in evidence:
        return None, "invalid: evidence is not a one-line summary"
    checks = [] if checks is None else checks
    if not isinstance(checks, list):
        return None, "invalid: checks is not a list"
    return (
        {
            "cause": cause,
            "category": category,
            "evidence": redact_text(evidence)[:EVIDENCE_LIMIT],
            "checks": [  # as the plane does: a name that is not text is dropped
                redact_text(c)[:CHECK_NAME_LIMIT]
                for c in checks[:CHECKS_LIMIT]
                if isinstance(c, str)
            ],
        },
        "",
    )


def instructions() -> str:
    """The classification paragraph of contracts/protocol.md §Agent contract,
    with evidence asked for as the agent's own summary, never log lines
    (FR-021)."""
    return (
        "Classify first. From the failing checks and logs decide whether the "
        "failure is caused by this PR's code, by infrastructure, or by billing. "
        "Infrastructure categories: `github_outage` (a GitHub Actions or API "
        "incident, 5xx answers from GitHub; check https://www.githubstatus.com/ "
        "and its history for an overlapping incident — an unavailable status "
        "page is unknown, not proof), `runner_unavailable` (the job never "
        "acquired a runner, or lost communication with the server), `network` "
        "(connection, DNS, download or registry timeouts and resets inside a "
        "job), `external_service` (a third-party service the pipeline uses "
        "answered an outage). Billing categories: `spending_limit`, "
        "`payment_failed` (GitHub says the job was not started because of the "
        "spending limit or a failed payment). A code failure: fix it as "
        "described below. Any other verdict: do NOT change, commit or push "
        f"anything; write `{FILE}` as "
        '`{"cause": "infrastructure" | "billing", "category": "<one of the '
        'six>", "evidence": "<one line of at most 600 characters: your own '
        'summary of the cause, and the incident for an outage>", "checks": '
        '["<failing check names>"]}` and stop. The evidence is your summary in '
        "your own words: never paste log lines, command output or secrets into "
        "it. Never work around a billing problem. When in "
        "doubt, it is a code failure. The file is runner scratch: never commit "
        "it."
    )
