"""Blast-radius instructions and record handling for final feature reviews."""

import re
from collections.abc import Iterable

RECORD_PREFIX = "BLAST-RADIUS:"
NOT_RECORDED = "BLAST-RADIUS: not recorded by the reviewer"
INSTRUCTIONS = (
    "After the spec check, do a blast-radius pass that ignores the spec. "
    "For every table, column, function, remote call or message field whose "
    "meaning this diff changes, search your checkout and any read-only "
    "repositories listed below for every other writer, reader and caller, "
    "including code the diff does not touch, and state for each whether "
    "it still behaves correctly. Then answer for the change shipped exactly "
    "as specified: who is locked out, who gains access or a different "
    "role, and what happens to data that already exists. A lockout, an "
    "access or privilege change, data loss or broken existing data is "
    "BLOCKING even when the pinned spec mandates the behaviour: end that "
    "finding with `(spec: defect)` instead of another citation. Conformance "
    "to the spec is never a defence, and a re-review that reports such a "
    "finding NOT FIXED keeps the `(spec: defect)` citation; report "
    "DECLINE ACCEPTED for it only when the coder's status cites a "
    "person's decision on the PR. Every item "
    "under the PR body's Notes, and every follow-up, kept or declined "
    "finding in its self-review, is the coder's claim, not accepted risk: "
    "judge each one, and report a real hazard listed there as a finding of "
    "the severity it deserves. After the findings, record the pass on "
    "lines that start with `BLAST-RADIUS:` and are not list items: one per "
    "changed surface, naming the other uses you checked and stating for "
    "each whether it still behaves correctly, and one "
    "`BLAST-RADIUS: not read — <what>` line for each consumer you could "
    "not read (another repository, no checkout, the turn limit). Without a "
    "checkout, limit the pass to the supplied diff and say so in such a "
    "line."
)
SCOPED = (
    "In a scoped re-review the blast-radius pass applies to what the reviewed "
    "range changes: a finding that a changed line causes in unchanged code is "
    "in bounds, located at the changed line."
)

_FENCE_RE = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<tail>.*)$")


def _unfenced_lines(body: str):
    fence: tuple[str, int] | None = None
    for line in (body or "").splitlines():
        match = _FENCE_RE.match(line)
        if match:
            marker = match.group("fence")
            closing = fence is not None and (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not match.group("tail").strip()
            )
            fence = None if closing else fence or (marker[0], len(marker))
            continue
        if fence is None:
            yield line


def record_lines(body: str) -> list[str]:
    """Return unfenced blast-radius record lines from a review body."""
    return [line for line in _unfenced_lines(body) if line.startswith(RECORD_PREFIX)]


def with_record(body: str, extra: Iterable[str] = ()) -> str:
    """Preserve a review body while ensuring it has a blast-radius record."""
    records = record_lines(body)
    additions = []
    for line in extra:
        if line.startswith(RECORD_PREFIX) and line not in records + additions:
            additions.append(line)
    if not records and not additions:
        additions.append(NOT_RECORDED)
    if not additions:
        return body
    joined = "\n".join(additions)
    return f"{body}{'\n\n' if body else ''}{joined}"
