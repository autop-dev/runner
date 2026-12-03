"""`project_audit`, runner side: the findings contract (control spec 035 US3).

The audit agent's final message is a findings document
(`contracts/findings.schema.json`). Nothing of it leaves the machine before
`validate` accepts it: every constraint of the schema is checked (the runner
has no schema library), the strings are redacted at the source, titles,
excerpts, recommendations, the summary and each path segment lose
credential-shaped and long opaque runs, the fingerprint
is recomputed, and at most 200 findings survive. `render_report` turns the
validated data into the deterministic Markdown report the plane commits
verbatim after its own redaction. Interpretations of the spec: DECISIONS.md
R019.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from autop_runner.redact import redact_text

CATEGORIES: tuple[str, ...] = (
    "secrets-and-credentials",
    "dependencies-and-supply-chain",
    "ci-cd-and-branch-protection",
    "authentication-and-sessions",
    "data-exposure-and-logging",
    "infrastructure-configuration",
)
SEVERITIES: tuple[str, ...] = ("S1", "S2", "S3", "S4")
CONFIDENCES: tuple[str, ...] = ("high", "medium", "low")
VERSION = 1
MAX_FINDINGS = 200
MAX_EXCERPT = 200
MAX_SUMMARY = 2_000
MAX_REPORT = 65_536
MAX_TITLE = 120
MAX_RECOMMENDATION = 1_000
MAX_PATH = 512
MAX_RULE = 64
MIN_TEXT = 8  # title and recommendation

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PATH = re.compile(r"(?!/)(?!.*(?:^|/)\.\.?(?:/|$))[^\x00]+", re.DOTALL)
RULE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){0,7}")
OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{20,}")
# A path keeps its separators: the opaque-run rule applies within a segment.
SEGMENT_OPAQUE = re.compile(r"[A-Za-z0-9_+=-]{20,}")
SURROGATE = re.compile("[\ud800-\udfff]")
MASK = "…"

DOCUMENT_KEYS = ("version", "summary", "findings")
REQUIRED = (
    "id",
    "repo",
    "path",
    "line",
    "category",
    "rule",
    "severity",
    "title",
    "evidence",
    "recommendation",
    "confidence",
)
FINDING_KEYS = frozenset(REQUIRED) | {"fingerprint"}
TEXT_KEYS = tuple(key for key in REQUIRED if key != "line")
KEY_NAME = re.compile(r"[a-z_]{1,32}")


def _scalar(text: str) -> str:
    # A JSON `\udXXX` escape can yield a lone surrogate, which UTF-8 cannot
    # encode: it becomes U+FFFD before anything is redacted or rendered.
    return SURROGATE.sub("\ufffd", text)


def mask(text: str, limit: int) -> str:
    masked = OPAQUE.sub(MASK, redact_text(_scalar(text)))
    return masked if len(masked) <= limit else masked[: limit - 1] + MASK


def _plain(path: str) -> str:
    return re.sub(r"/+", "/", path.replace("\\", "/")).rstrip("/")


def fingerprint(repo: str, category: str, rule: str, path: str) -> str:
    canonical = json.dumps(
        [repo.lower(), category.lower(), rule.lower(), _plain(path)],
        separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


def _keys(keys: set) -> str:
    # Name only key-shaped keys: an error never echoes model text.
    names = sorted(str(k) for k in keys if KEY_NAME.fullmatch(str(k)))
    return ", ".join(names[:5]) if len(names) == len(keys) else f"({len(keys)})"


def _named(raw: Any) -> str:
    ident = raw.get("id") if isinstance(raw, dict) else None
    if isinstance(ident, str) and ID.fullmatch(ident) and mask(ident, 32) == ident:
        return f" (id {ident})"
    return ""


def _finding(raw: Any, allowed: dict[str, str]) -> dict | str:
    """One normalised finding, or the violated constraint."""
    if not isinstance(raw, dict):
        return "is not an object"
    missing = [key for key in REQUIRED if key not in raw]
    if missing:
        return f"missing required key {missing[0]}"
    if unknown := set(raw) - FINDING_KEYS:
        return f"unknown keys {_keys(unknown)}"
    for key in TEXT_KEYS:
        if not isinstance(raw[key], str):
            return f"{key} must be a string"
    if not ID.fullmatch(raw["id"]) or redact_text(raw["id"]) != raw["id"]:
        return "id must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$"
    if not REPO.fullmatch(raw["repo"]) or raw["repo"].lower() not in allowed:
        return "repo is not a repository of the job packet"
    # Redaction reads the model's own separators (a collapsed `https://`
    # would hide URL userinfo); the fingerprint keeps the unredacted path.
    # Both are validated: redaction can remove an invalid character.
    plain = _plain(_scalar(raw["path"]))
    path = _plain(redact_text(_scalar(raw["path"])))
    if not all(1 <= len(p) <= MAX_PATH and PATH.fullmatch(p) for p in (plain, path)):
        return (
            "path must be repository-relative, at most 512 characters, with no "
            "leading slash, no . or .. segment and no NUL"
        )
    line = raw["line"]
    if line is not None and (type(line) is not int or line < 1):
        return "line must be a positive integer or null"
    category = raw["category"].lower()
    if category not in CATEGORIES:
        return f"category must be one of {', '.join(CATEGORIES)}"
    rule = raw["rule"]
    if len(rule) > MAX_RULE or not RULE.fullmatch(rule) or redact_text(rule) != rule:
        return "rule must be kebab-case, at most 8 segments and 64 characters"
    severity = raw["severity"].upper()
    if severity not in SEVERITIES:
        return f"severity must be one of {', '.join(SEVERITIES)}"
    title = redact_text(_scalar(raw["title"]))
    if not MIN_TEXT <= len(title) <= MAX_TITLE:
        return f"title must be {MIN_TEXT} to {MAX_TITLE} characters"
    if len(raw["recommendation"]) < MIN_TEXT:
        return f"recommendation must be at least {MIN_TEXT} characters"
    confidence = raw["confidence"].lower()
    if confidence not in CONFIDENCES:
        return f"confidence must be one of {', '.join(CONFIDENCES)}"
    repo = allowed[raw["repo"].lower()]
    return {
        "id": raw["id"],
        "repo": repo,
        # Masked after the bounds, which a shorter mark cannot break.
        "path": SEGMENT_OPAQUE.sub(MASK, path),
        "line": line,
        "category": category,
        "rule": rule,
        "severity": severity,
        # Checked before masking, like the recommendation's minimum.
        "title": OPAQUE.sub(MASK, title),
        "evidence": mask(raw["evidence"], MAX_EXCERPT),
        "recommendation": mask(raw["recommendation"], MAX_RECOMMENDATION),
        "confidence": confidence,
        # Over the path before redaction: two credential-named files stay
        # two findings.
        "fingerprint": fingerprint(repo, category, rule, plain),
    }


def validate(
    document: Any, allowed_repos: list[str] | set[str] | tuple[str, ...]
) -> tuple[list[dict], str, int] | str:
    """`(findings, summary, dropped)` for an accepted document, else the reason.

    `document` is the parsed JSON or its text. `dropped` counts the findings
    past the 200 cap.
    """
    if isinstance(document, str | bytes):
        try:
            document = json.loads(document)
        except (ValueError, RecursionError):
            return "document: not valid JSON"
    if not isinstance(document, dict):
        return "document: not a JSON object"
    for key in DOCUMENT_KEYS:
        if key not in document:
            return f"document: missing required key {key}"
    if unknown := set(document) - set(DOCUMENT_KEYS):
        return f"document: unknown keys {_keys(unknown)}"
    if type(document["version"]) is not int or document["version"] != VERSION:
        return f"document: version must be {VERSION}"
    summary = document["summary"]
    if not isinstance(summary, str) or len(summary) > MAX_SUMMARY:
        return f"document: summary must be a string of at most {MAX_SUMMARY} characters"
    if not isinstance(document["findings"], list):
        return "document: findings must be an array"
    allowed = {repo.lower(): repo for repo in allowed_repos}
    findings: list[dict] = []
    seen_ids: dict[str, int] = {}
    for index, raw in enumerate(document["findings"]):
        result = _finding(raw, allowed)
        if isinstance(result, str):
            return f"findings[{index}]{_named(raw)}: {result}"
        if result["id"] in seen_ids:
            first = seen_ids[result["id"]]
            return f"findings[{index}]: id duplicates findings[{first}]"
        seen_ids[result["id"]] = index
        findings.append(result)
    # A shared fingerprint keeps both findings: the report lists both and
    # the plane drops the second before filing (spec edge case, R019).
    findings.sort(key=lambda finding: SEVERITIES.index(finding["severity"]))
    kept = findings[:MAX_FINDINGS]
    summary = mask(summary, MAX_SUMMARY)
    return kept, summary, len(findings) - len(kept)


def counts(findings: list[dict]) -> dict[str, int]:
    tally = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        tally[finding["severity"]] += 1
    return tally


def _cell(text: str) -> str:
    # Backslashes first, so a model's `\|` cannot unescape the added one.
    flat = " ".join(text.split()).replace("\\", "\\\\")
    return flat.replace("|", "\\|")


def _code(text: str) -> str:
    # A fence longer than any backtick run keeps a path a code span; the
    # pad, which Markdown strips, keeps a path's own edge spaces.
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    edged = text[:1] == " " or text[-1:] == " "
    pad = " " if text.strip(" ") and ("`" in text or edged) else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _row(finding: dict) -> str:
    # The path keeps its spaces; only line breaks, which end a row, go.
    path = re.sub(r"[\r\n]", " ", finding["path"]).replace("|", "\\|")
    where = _code(path)
    if finding["line"] is not None:
        where += f":{finding['line']}"
    cells = (
        _cell(finding["severity"]),
        _cell(finding["repo"]),
        where,
        _cell(finding["title"]),
        _cell(finding["confidence"]),
        f"`{finding['fingerprint']}`",
    )
    return "| " + " | ".join(cells) + " |"


def render_report(
    project_name: str,
    date: str,
    findings: list[dict],
    summary: str,
    floor: str,
    dropped: int,
) -> str:
    """The Markdown report: byte-identical for identical input, ≤ 64 KiB."""
    tally = counts(findings)
    head = [
        f"# Project audit: {_cell(redact_text(project_name))[:200]} — {_cell(date)}",
        "",
        " · ".join(f"{level} {tally[level]}" for level in SEVERITIES)
        + f" · {len(findings)} findings · {dropped} dropped",
        "",
    ]
    rows: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    for finding in findings:
        rows[finding["category"]].append(_row(finding))
    summary_lines = ["## Summary", "", summary.strip() or "(no summary)", ""]
    floor_line = (
        f"Floor {_cell(floor)}: findings at {_cell(floor)} or above are filed as "
        "issues; the rest are listed in the summary issue.\n"
    )
    report = _report(head, rows, summary_lines, floor_line)
    if len(report.encode()) <= MAX_REPORT:
        return report
    # The cut keeps every category's table and the summary; rows are kept in
    # the findings' order (highest severity first) while they fit, and the
    # cut notice sits above the floor, which stays the closing line.
    notice = "_This report was cut at 64 KiB; the job outcome carries every finding._"
    tail = [*summary_lines, notice, ""]
    kept: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    budget = MAX_REPORT - len(_report(head, kept, tail, floor_line).encode())
    for finding in findings:
        row = _row(finding)
        size = len(row.encode()) + len("\n")
        if size > budget:
            break
        budget -= size
        kept[finding["category"]].append(row)
    return _report(head, kept, tail, floor_line)


def _report(
    head: list[str], rows: dict[str, list[str]], tail: list[str], floor_line: str
) -> str:
    tables: list[str] = []
    for category in CATEGORIES:
        # Every category gets its table, an empty one included (S3.5).
        tables += [
            f"## {category}",
            "",
            "| Severity | Repository | Path and line | Title | Confidence "
            "| Fingerprint |",
            "|---|---|---|---|---|---|",
            *rows[category],
            "",
        ]
    return "\n".join(head + tables + tail) + "\n" + floor_line
