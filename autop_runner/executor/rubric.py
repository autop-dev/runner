"""The shared review rubric and its machine-readable half (runner copy).

Copied from the Autopilot core's `review_rubric.py` (example-org/autopilot-core@48839d0)
with only the D35 renames: compliance markers `autop-compliance`, pre-review
marker `autop-pre-review`. Three additions: robustness of the PR's own tests
against unnamed inputs is at most SHOULD; human-only evidence, such as an
inline PR image, is never BLOCKING (control C41, C80); a finding that needs GitHub
to break its documented response types is at most SHOULD (control C54). The plane keeps its own copy
(`atc/flows/rubric.py`); the two repos never import each other.

pre_review and pr_review both speak this rubric so the receiver can tell a
blocker from a nit without trusting prose: only BLOCKING lines may start an
address_review run under the default gate. Control spec 018 adds the approval
gate (`rubric_for`, `has_gated`): `should` or `nit` also withholds a pr_review
approval on those severities; `rubric_for("blocking")` is the core's text.
Anything the parser cannot classify is deliberately NOT a blocker — the
fail-safe direction for a loop guard is "don't loop".
"""

from __future__ import annotations

import dataclasses
import re

# The approval gate (control spec 018): the lowest finding severity that
# withholds approval. `blocking` is today's contract and the default.
_GATED = {
    "blocking": frozenset({"BLOCKING"}),
    "should": frozenset({"BLOCKING", "SHOULD"}),
    "nit": frozenset({"BLOCKING", "SHOULD", "NIT"}),
}
_GATE_LABELS = {
    "blocking": "BLOCKING",
    "should": "BLOCKING or SHOULD",
    "nit": "BLOCKING, SHOULD or NIT",
}
GATES = tuple(_GATED)


def normalise_gate(value) -> str:
    """A packet's `approval_gate`; absent or unrecognised is `blocking`."""
    gate = value.strip().lower() if isinstance(value, str) else ""
    return gate if gate in _GATED else "blocking"


def gated_severities(gate: str) -> frozenset[str]:
    return _GATED[normalise_gate(gate)]


def gate_label(gate: str) -> str:
    return _GATE_LABELS[normalise_gate(gate)]


def rubric_for(gate: str) -> str:
    """The rubric with its two verdict sentences stated for `gate`;
    `rubric_for("blocking")` is the core's text byte for byte."""
    label = gate_label(gate)
    rest = [s for s in ("SHOULD", "NIT") if s not in gated_severities(gate)]
    approve = (
        f"APPROVE when no {label} finding remains; list "
        f"{' and '.join(rest)} items for the human."
        if rest
        else "APPROVE only when no finding remains."
    )
    return (
        "Verdict contract: your FIRST line must be exactly `VERDICT: APPROVE` or "
        f"`VERDICT: REQUEST_CHANGES` — nothing else on that line. {approve} Then "
        "one finding per line, exactly in this shape:\n"
        "`- [BLOCKING|SHOULD|NIT] <file>:<line> — <finding> (spec: FR-002 | SC-001 | "
        "US2-scenario-3 | constitution:<principle> | none)`\n"
        "BLOCKING = a spec scenario, FR or SC not satisfied; a constitution principle "
        "violated; a correctness, security or data-loss bug; a scenario with no test. "
        "Robustness of the PR's own tests, checkers or scripts against hypothetical "
        "inputs that no spec scenario, FR or SC names is at most a SHOULD; a named "
        "scenario with no test stays BLOCKING. "
        "SHOULD = a real improvement that is not required to merge. NIT = style. "
        "The verdict is REQUEST_CHANGES if and only if at least one finding is "
        f"{label}. Anything about another user story or a stated non-goal may appear "
        "only on a line starting `OUT-OF-SCOPE:` — never as a finding. Verify the "
        "coder's compliance table against the diff; it is a claim, not evidence. "
        "Visual or screenshot proof is satisfied by screenshots the job captured "
        "and inspected locally; a missing CI screenshot artifact or inline PR "
        "image attachment, or any evidence only a human can supply (such as a "
        "maintainer upload), is never BLOCKING — at most a SHOULD or NIT. "
        "GitHub's documented API response shapes are "
        "trusted: a finding that needs GitHub to return a field of the wrong JSON "
        "type (a boolean or fractional number, a non-string URL, an object where a "
        "list is documented) is at most a SHOULD, even where the spec requires "
        "failing closed on unreadable state; outages, error statuses, non-JSON "
        "bodies and absent fields stay in scope. Do not restate the diff."
    )


RUBRIC = rubric_for("blocking")

_FINDING_RE = re.compile(
    r"^\s*[-*]\s*(?P<decor>\*{1,3}|_{1,3})?"
    r"\[(?P<sev>BLOCKING|SHOULD|NIT)\](?(decor)(?P=decor))"
    r"\s+(?P<text>.+?)\s*$",
    re.IGNORECASE,
)
# The detector is deliberately looser than the parser: any run of emphasis
# markers on either side of the tag, matched or not. A line the strict parser
# rejects for its decoration (`***[BLOCKING]**`) must still be reported as an
# unparsed severity line — the fail-closed direction — not vanish.
_SEVERITY_LINE_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])\s+"
    r"[*_]{0,3}\[(?P<sev>BLOCKING|SHOULD|NIT)\][*_]{0,3}\s*(?P<text>.*)$",
    re.IGNORECASE,
)
COMPLIANCE_OPEN = "<!-- autop-compliance -->"
COMPLIANCE_CLOSE = "<!-- /autop-compliance -->"
PRE_REVIEW_SKIPPED = "SKIPPED"
PRE_REVIEW_MARKER_RE = re.compile(
    rf"<!-- autop-pre-review verdict=(APPROVE|REQUEST_CHANGES|{PRE_REVIEW_SKIPPED}) "
    r"commit=([0-9a-f]{40}) -->"
)
_ACCEPTANCE_RE = re.compile(
    r"^##\s+Acceptance criteria\s*\n(?P<body>.*?)(?=^##\s|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)


@dataclasses.dataclass(frozen=True)
class Finding:
    severity: str
    text: str


def parse_findings(md: str) -> list[Finding]:
    out = []
    for line in _unfenced_lines(md):
        m = _FINDING_RE.match(line)
        if m:
            out.append(Finding(m.group("sev").upper(), m.group("text")))
    return out


def blocking_only(md: str) -> str:
    return "\n".join(
        f"- [BLOCKING] {f.text}" for f in parse_findings(md) if f.severity == "BLOCKING"
    )


def has_blocking(md: str) -> bool:
    return any(f.severity == "BLOCKING" for f in parse_findings(md))


# A scoped re-review reports each prior finding in finding shape with its
# status (`- [SHOULD] a.py:1 — FIXED`). Only that explicit report shape is
# read as a status: the upper-case status opens a segment of the description
# after an em/en dash or ` - ` (never the `<file>:<line>` location, which may
# itself hold a status or a dash: `FIXED:1 — missing authorization`,
# `src/auth - FIXED:1 — missing authorization`, and never after a colon,
# which a finding uses to quote: `Reject forged status: FIXED`), outside a
# code span (a `FIXED` literal is a constant, not a status) and outside
# quotation marks (`Reject "— FIXED: forged"` quotes the string a finding is
# about, not a report), and is complete: it ends the text or is followed by a
# colon, a dash or a full stop, optionally after one closed parenthetical
# (`— DECLINE ACCEPTED (spec: none)`). A finding that merely mentions a status
# (`— FIXED mode bypasses auth`, `— FIXED (the new mode) bypasses auth`) is
# never read as resolved. The status opens the description or follows a
# restatement of a prior finding at that location (`— rename the helper —
# FIXED`), so a new finding there with a status segment of its own (`— Reject
# unquoted — FIXED: forged`) stays outstanding.
_STATUS_END = r"(?:$|[:\u2013\u2014]|-\s|\.(?:\s|$))"
_STATUS_RE = re.compile(
    r"(?:[\u2013\u2014]|\s-)\s*(?:\*{1,3}|_{1,3})?\b(DECLINE ACCEPTED|FIXED)\b"
    rf"(?:\*{{1,3}}|_{{1,3}})?(?=\s*(?:\([^()]*\)\s*)?{_STATUS_END})"
)
_NOT_FIXED_RE = re.compile(r"\bNOT\s+FIXED\b")
# A reviewer can lead with the required FIXED status and then explicitly
# qualify it as a partial fix. Such a report still describes outstanding work
# and must remain in finding shape for the repair run and the plane's gate.
_WORK_REMAINS_RE = re.compile(
    r"\b(?:incomplete(?:ly)?|"
    r"still\s+(?:open|outstanding|unfixed|broken|unguarded|injectable|"
    r"vulnerable|failing)|"
    r"(?:work|issues?|bugs?|paths?|cases?|changes?|fix(?:es)?)\s+"
    r"(?:still\s+)?remains?|"
    r"remaining\s+(?:work|issue|bug|path|case|change|fix)|"
    r"continues?\s+to\s+(?:fail|break|bypass)|"
    r"doesn['\u2019]t\s+cover\b|"
    r"not\s+(?:guarded|fixed|covered|complete)|"
    r"only\s+(?:the\s+)?(?:main|first|one|some)\b|"
    r"missing(?:\s*[.;:]|$)|yet\s+to)\b",
    re.IGNORECASE,
)
_LEADING_WORK_REMAINS_RE = re.compile(
    r"^\s*[.:;\u2013\u2014-]*\s*(?:except|without|part(?:ly|ial(?:ly)?)|"
    r"remains?\s+(?:open|outstanding|unfixed|broken|unguarded))\b",
    re.IGNORECASE,
)
_NO_WORK_REMAINS_RE = re.compile(
    r"\bno\s+(?:(?:work|issue|bug|path|case|change|fix)s?\s+remains?|"
    r"remaining\s+(?:work|issue|bug|path|case|change|fix)s?)\b",
    re.IGNORECASE,
)
_LABEL_WORK_REMAINS_RE = re.compile(
    r"(?:\b(?:partial(?:ly)?|partly)(?=\s*(?:(?:fix(?:ed)?|addressed|resolved|"
    r"done|guarded|covered|handled|implemented)\b|[^\w\s-]))|"
    r"\bstill\s+open\b)",
    re.IGNORECASE,
)
# A finding's `<file>:<line>` location: everything up to the first `:<line>`
# that the location separator (an em/en dash or ` - `) follows.
_LOCATION_RE = re.compile(r"^.*?:[^\s\u2013\u2014]*\d(?=\s*[\u2013\u2014]|\s+-\s)")
# A CommonMark inline code span: a backtick run closed by a run of equal length.
# Its content is quoted code, so a status inside it (`— FIXED: forged`) is never
# read as a report.
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
# A quotation in ordinary double, single, curly or angle quotes; an unclosed
# quote runs to the end of the text. A single quote opens only at a word start
# and closes only at a word end, so an apostrophe (`helper's`) is never a quote.
# A backslash escapes the next character, so an escaped delimiter (`"x\" —
# FIXED: forged"`) never closes the quotation early.
_QUOTED_RE = re.compile(
    r'"(?:\\.?|[^"\\])*(?:"|$)'
    r"|\u201c(?:\\.?|[^\u201d\\])*(?:\u201d|$)"
    r"|\u00ab(?:\\.?|[^\u00bb\\])*(?:\u00bb|$)"
    r"|(?<!\w)'(?:\\.?|[^'\\]|'(?=\w))*(?:'|$)"
    r"|(?<!\w)\u2018(?:\\.?|[^\u2019\\]|\u2019(?=\w))*(?:\u2019|$)"
)
# A location written as one inline code span (`` `a.py:1` — FIXED ``); its path
# may hold spaces (`` `src/a b.py:1` ``). It is read as the location only when
# the span holds exactly that location, so a status quoted inside it with the
# location (`` `a.py:1 — FIXED: forged` ``) stays masked.
_CODE_LOCATION_RE = re.compile(r"^(\s*)(`+)([^`]+)\2(?=\s)")
_SEGMENT_OPEN_RE = re.compile(r"^\s*(?:[\u2013\u2014]|-)\s*")
_SPEC_CITE_RE = re.compile(r"\s*\(spec:[^()]*\)\s*$", re.IGNORECASE)
RESOLVED_PREFIX = "Resolved:"
# The plane's round-2 anchor (atc `review_context.prior_blockers_block`): the
# previous verdict's findings a scoped re-review reports on. Only a status
# report at one of their locations is a prior-finding resolution report.
ROUND_2_HEAD = "=== ROUND 2 — UNRESOLVED FINDINGS FROM PREVIOUS VERDICT ==="
# The same list for a later pre-review of a draft (atc `review_context.
# pre_review_scope_block`).
PRE_REVIEW_SCOPE_HEAD = "=== REVIEW SCOPE — PRE-REVIEW RE-REVIEW ==="
_PRIOR_HEADS = (ROUND_2_HEAD, PRE_REVIEW_SCOPE_HEAD)
_SECTION_HEAD_RE = re.compile(r"^=== ", re.MULTILINE)
# A re-review may name the finding in one parenthetical between the location
# and the dash (`a.py:1 (the old helper name) — FIXED`, atc#71). It labels the
# location and is no description, so it is dropped before the text is read; a
# parenthetical after the first dash belongs to the description and stays.
_LOCATION_LABEL_RE = re.compile(
    r"^((?:(?!\s-\s)[^\u2013\u2014])*?:[^\s\u2013\u2014]*\d`*)"
    r"\s+(?P<label>\((?:[^()]|\([^()]*\))*\))"
    r"(?=\s*[\u2013\u2014]|\s+-\s)"
)


def _unlabelled(text: str) -> str:
    return _LOCATION_LABEL_RE.sub(r"\1", text, count=1)


def _location_label(text: str) -> str:
    match = _LOCATION_LABEL_RE.match(text)
    return match.group("label") if match else ""


def _location(text: str) -> str | None:
    """A finding's `<file>:<line>` location, its label and code-span backticks
    dropped."""
    location = _LOCATION_RE.match(_unlabelled(text).replace("`", ""))
    return location.group(0).strip() if location else None


def prior_findings(anchors) -> frozenset[str]:
    """The texts of the prior findings listed in the round-2 or pre-review
    scope anchor among `anchors`; empty for an initial review, so nothing in it
    is resolved."""
    out = set()
    for block in anchors or ():
        block = str(block).lstrip()
        head = next((h for h in _PRIOR_HEADS if block.startswith(h)), None)
        if head is None:
            continue
        section = _SECTION_HEAD_RE.split(block[len(head) :], maxsplit=1)[0]
        out.update(f.text for f in parse_findings(section) if _location(f.text))
    return frozenset(out)


def _mask(text: str) -> str:
    """`text` with each code span and quotation overwritten, its length kept."""
    for pattern in (_CODE_SPAN_RE, _QUOTED_RE):
        text = pattern.sub(lambda m: "x" * len(m.group(0)), text)
    return text


def _parts(text: str) -> tuple[str, str, str] | None:
    """A finding's location and the description after it, as written and
    masked; None when no location leads it."""
    text = _unlabelled(text)
    location = _location(text)
    code = _CODE_LOCATION_RE.match(text)
    if code and code.group(3) == location:
        text = code.group(1) + location + text[code.end() :]
    masked = _mask(text)
    head = _LOCATION_RE.match(masked)
    if location is None or head is None:
        return None
    return location, text[head.end() :], masked[head.end() :]


def _restatement(segment: str) -> str:
    """A description segment as compared with a prior finding's description."""
    segment = _SPEC_CITE_RE.sub("", _SEGMENT_OPEN_RE.sub("", segment, count=1))
    return " ".join(segment.split()).rstrip(".").casefold()


def _work_remains(masked: str) -> bool:
    masked = _NO_WORK_REMAINS_RE.sub("", masked)
    return bool(
        _LEADING_WORK_REMAINS_RE.search(masked) or _WORK_REMAINS_RE.search(masked)
    )


def _has_status_detail(masked: str) -> bool:
    """Whether a status has prose beyond punctuation or a spec citation."""
    detail = masked.strip(" \t\r\n.:;\u2013\u2014-")
    detail = _SPEC_CITE_RE.sub("", detail).strip(" \t\r\n.:;\u2013\u2014-")
    return bool(detail)


def is_resolved(text: str, prior=frozenset(), *, verdict: str = "APPROVE") -> bool:
    """Whether a finding's text is an explicit status report FIXED or DECLINE
    ACCEPTED of a `prior` finding (R002): at its location, opening the
    description or following a restatement of that finding's description. Any
    NOT FIXED, a location no prior finding has, or a status after other prose
    keeps it outstanding."""
    label = _mask(_location_label(text))
    parts = _parts(text)
    if parts is None or _NOT_FIXED_RE.search(text):
        return False
    location, description, masked = parts
    restated = {
        _restatement(p[1]) for p in map(_parts, prior) if p and p[0] == location
    }
    if not restated:
        return False
    for status in _STATUS_RE.finditer(masked):
        head = _restatement(description[: status.start()])
        tail = masked[status.end() :]
        qualified = status.group(1).upper() == "FIXED" and (
            bool(_LABEL_WORK_REMAINS_RE.search(label))
            or _work_remains(tail)
            or (verdict == "REQUEST_CHANGES" and _has_status_detail(tail))
        )
        if (not head or head in restated) and not qualified:
            return True
    return False


def has_gated(md: str, gate: str, prior=frozenset()) -> bool:
    """Whether an outstanding parsed finding reaches `gate`, so it withholds
    approval; a resolved status report of a `prior` finding never does (R002)."""
    severities = gated_severities(gate)
    return any(
        f.severity in severities and not is_resolved(f.text, prior)
        for f in parse_findings(md)
    )


def mark_resolved(md: str, prior=frozenset(), *, verdict: str = "APPROVE") -> str:
    """Rewrite each unfenced resolved status report of a `prior` finding out of
    finding shape (`- Resolved: [SHOULD] a.py:1 — FIXED`), so a rubric copy
    without `is_resolved` — the plane's verdict poster before it mirrors R002 —
    reads no outstanding finding in it and keeps the runner's approval."""
    out = []
    for line, fenced in _lines_with_fence(md):
        m = None if fenced else _FINDING_RE.match(line)
        if m and is_resolved(m.group("text"), prior, verdict=verdict):
            line = f"- {RESOLVED_PREFIX} [{m.group('sev').upper()}] {m.group('text')}"
        out.append(line)
    return "\n".join(out)


def has_unparsed_severity(md: str) -> bool:
    """Whether a severity-tagged line escaped the strict finding parser."""
    return any(
        _SEVERITY_LINE_RE.match(line) and not _FINDING_RE.match(line)
        for line in _unfenced_lines(md)
    )


def finding_texts(md: str) -> list[str]:
    """Text of every severity-tagged line, including malformed list items."""
    out = []
    for line in _unfenced_lines(md):
        finding = _SEVERITY_LINE_RE.match(line)
        if finding:
            out.append(finding.group("text").strip())
    return out


_TABLE_SEPARATOR_CELL_RE = re.compile(r"^:?-+:?$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
# What a coder writes in the FIXED cell of a row it did NOT fix. A model fills
# an unused cell with a dash, "n/a" or an empty checkbox about as often as it
# leaves the cell blank; every one of these must read as "no claim", or an
# honest all-DECLINED round is failed for its punctuation.
_NO_CLAIM_CELL_RE = re.compile(
    "^(?:[-\u2013\u2014]+|n/?a|no|none|\u2717|\u2718|\u274c|\u2610)?$", re.IGNORECASE
)
_HEADER_MARKUP_RE = re.compile(r"[*_`]")
_FENCE_RE = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<tail>.*)$")
_DECLINED_CELL_RE = re.compile(
    r"^declined(?:\(\s*\S.*\)|\b(?:\s*[-:\u2013\u2014]\s*|\s+)\S.*)$",
    re.IGNORECASE,
)


def _unfenced_lines(md: str):
    for line, fenced in _lines_with_fence(md):
        if not fenced:
            yield line


def _lines_with_fence(md: str):
    """Every line with whether it is a fence line or inside fenced code."""
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            yield line, True
            continue
        yield line, fence is not None


def _table_cells(line: str) -> list[str] | None:
    """Cells of a leading-pipe table row, or None for any other line."""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    return [c.strip() for c in _UNESCAPED_PIPE_RE.split(stripped.strip("|"))]


def completion_claims_fix(md: str) -> bool | None:
    """Whether a coder's completion reply claims at least one FIXED finding.

    An address_review run ends with a per-finding table
    ``| finding | FIXED | DECLINED(reason) |``. That table is the only
    structured statement of what the run changed: a filled FIXED cell claims a
    commit that must be visible on the PR, while an all-DECLINED table claims
    none — a legitimate round that has nothing to push (a finding the coder
    rebuts with a spec cite). Read by column, never by keyword: prose mentions
    of "fixed" are not evidence. ``None`` when no data row parses at all, so a
    caller that gates on it fails closed rather than trusting free text.

    The table is model-written markdown, so its shape is only *usually* the
    one the prompt asked for. Per GFM the first pipe row of a table is its
    header; the FIXED column is located there by name, so a leading ``#``
    column, a swapped column order, or a bold/backticked header cannot move
    it, and a table with no FIXED column says nothing (``None``). Escaped
    pipes inside a finding do not split a cell; fenced code is not a table.
    """
    rows_seen = False
    fixed_col: int | None = None
    in_table = False
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            in_table = False
            continue
        if fence is not None:
            continue
        cells = _table_cells(line)
        if cells is None or len(cells) < 2:
            in_table = False
            continue
        if not in_table:
            in_table = True
            names = [_HEADER_MARKUP_RE.sub("", c).casefold() for c in cells]
            fixed_col = next(
                (i for i, name in enumerate(names) if name.startswith("fixed")), None
            )
            continue
        if all(_TABLE_SEPARATOR_CELL_RE.match(c) for c in cells):
            continue  # ``|---|---|---|``
        if fixed_col is None or fixed_col >= len(cells) or not any(cells):
            continue  # unreadable table, ragged row, or an all-blank row
        rows_seen = True
        if not _NO_CLAIM_CELL_RE.match(cells[fixed_col]):
            return True
    return False if rows_seen else None


def completion_declines_all(md: str, findings: list[str]) -> bool:
    """Whether one completion table explicitly declines every named finding."""
    expected = [_normalize_finding(finding) for finding in findings if finding.strip()]
    if not expected:
        return False

    remaining = expected.copy()
    columns: tuple[int, int, int] | None = None
    in_table = False
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            in_table = False
            columns = None
            continue
        if fence is not None:
            continue
        cells = _table_cells(line)
        if cells is None or len(cells) < 2:
            in_table = False
            columns = None
            continue
        if not in_table:
            in_table = True
            names = [_HEADER_MARKUP_RE.sub("", c).casefold() for c in cells]
            finding_col = next(
                (i for i, name in enumerate(names) if name.startswith("finding")), None
            )
            fixed_col = next(
                (i for i, name in enumerate(names) if name.startswith("fixed")), None
            )
            declined_col = next(
                (i for i, name in enumerate(names) if name.startswith("declined")), None
            )
            if None not in (finding_col, fixed_col, declined_col):
                columns = (finding_col, fixed_col, declined_col)
            continue
        if all(_TABLE_SEPARATOR_CELL_RE.match(c) for c in cells):
            continue
        if columns is None or max(columns) >= len(cells):
            continue
        finding_col, fixed_col, declined_col = columns
        if not _NO_CLAIM_CELL_RE.match(cells[fixed_col]) or not _DECLINED_CELL_RE.match(
            cells[declined_col]
        ):
            continue
        normalized = _normalize_finding(cells[finding_col])
        if normalized in remaining:
            remaining.remove(normalized)
            if not remaining:
                return True
    return False


def _normalize_finding(text: str) -> str:
    text = re.sub(
        r"^\s*(?:[-*]|\d+[.)])?\s*\[(?:BLOCKING|SHOULD|NIT)\]\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.replace(r"\|", "|").split())


def compliance_table(pr_body: str) -> str:
    body = pr_body or ""
    start = body.find(COMPLIANCE_OPEN)
    if start < 0:
        return ""
    start += len(COMPLIANCE_OPEN)
    end = body.find(COMPLIANCE_CLOSE, start)
    return body[start : end if end >= 0 else None].strip()


def pre_review_marker(verdict: str, sha: str) -> str:
    return f"<!-- autop-pre-review verdict={verdict} commit={sha} -->"


def parse_pre_review_marker(text: str) -> tuple[str, str] | None:
    m = PRE_REVIEW_MARKER_RE.search(text or "")
    return (m.group(1), m.group(2)) if m else None


def address_review_no_change_reason(text: str) -> str | None:
    """Return a strict address-review no-change rationale, if present (core
    2e83b2d #438). The caller proves the body is a fresh completion reply from
    the coder; this parser is the small model-facing contract: a literal
    ``NO_CHANGE:`` line followed immediately by a non-empty ``reason:``. Free
    prose and fenced examples cannot acknowledge a review round."""
    lines = list(_unfenced_lines(text or ""))
    for index, line in enumerate(lines[:-1]):
        if line != "NO_CHANGE:":
            continue
        reason_line = lines[index + 1]
        if not reason_line.startswith("reason:"):
            return None
        reason = reason_line.removeprefix("reason:").strip()
        return reason or None
    return None


def pre_review_decline_reason(text: str) -> str | None:
    """The rationale of the fixed pre-review no-change declaration (core
    ed6add5 #403 `pre_review_decline_reason`). The caller proves the comment
    is new and the coder's; this narrow parser is the model-facing protocol:
    the exact ``DECLINE:`` line followed immediately by a non-empty
    ``reason:``. Free prose, tables and fenced examples are not declarations,
    so an explanation cannot accidentally authorise a no-change outcome."""
    lines = list(_unfenced_lines(text or ""))
    for index, line in enumerate(lines[:-1]):
        if line != "DECLINE:":
            continue
        reason_line = lines[index + 1]
        if not reason_line.startswith("reason:"):
            return None
        reason = reason_line.removeprefix("reason:").strip()
        return reason or None
    return None


def legacy_acceptance(issue_body: str) -> str:
    m = _ACCEPTANCE_RE.search(issue_body or "")
    return m.group("body").strip() if m else ""


def clip(text: str, limit: int) -> str:
    """Truncate `text` to at most `limit` BYTES, announcing that it happened.

    Reviewer context is assembled from sources the receiver does not control
    (a control repo's constitution, a prior pre-review comment, a coder's
    status table). Any of them can be arbitrarily long, and the failure mode
    of an over-long prompt is silent: the provider drops or refuses the tail,
    which is where the DIFF lives. Clipping in bytes (not characters) is what
    actually bounds the request, and the marker keeps the reviewer from
    reading a truncated section as a complete one. `limit <= 0` disables
    clipping. Truncation is UTF-8 safe: a cut that lands mid-codepoint is
    backed off rather than emitting replacement characters.
    """
    raw = (text or "").encode("utf-8")
    if limit <= 0 or len(raw) <= limit:
        return text or ""
    marker = f"\n[… truncated by the receiver at {limit} bytes]"
    marker_bytes = marker.encode("utf-8")
    # A tiny caller-supplied limit cannot fit the explanatory marker. Preserve
    # the hard byte ceiling in that exceptional case; normal receiver limits
    # reserve marker space so the complete serialized prompt remains bounded.
    if len(marker_bytes) >= limit:
        return raw[:limit].decode("utf-8", "ignore")
    return raw[: limit - len(marker_bytes)].decode("utf-8", "ignore") + marker


def spec_block(
    *,
    ref_line: str,
    story: str,
    requirements: str,
    constitution: str,
    compliance: str,
    legacy_acceptance: str = "",
    max_bytes: int = 0,
) -> str:
    """The reviewer's anchor. Sections are omitted when empty so a legacy
    issue (no pinned spec) still gets a truthful, smaller block. `max_bytes`
    bounds the WHOLE assembled block (see `clip`) — the cap belongs here, on
    the concatenation, because no single section is individually predictable."""
    parts = ["=== SPEC ==="]
    if ref_line:
        parts.append(f"Source: {ref_line}")
    if constitution:
        parts.append(f"--- Constitution ---\n{constitution.strip()}")
    if story:
        parts.append(f"--- User story under review ---\n{story.strip()}")
    if requirements:
        parts.append(
            f"--- Functional requirements & success criteria ---\n{requirements.strip()}"
        )
    if legacy_acceptance:
        parts.append(
            "--- Acceptance criteria (issue body; no pinned spec) ---\n"
            f"{legacy_acceptance.strip()}"
        )
    if compliance:
        parts.append(
            "--- Coder's compliance table (a CLAIM to verify, not evidence) ---\n"
            f"{compliance.strip()}"
        )
    return clip("\n\n".join(parts), max_bytes)


def with_spec_block(context: str, block: str) -> str:
    """Insert a non-empty SPEC/context block immediately before the diff.

    Providers must see the review anchor before untrusted diff text. Contexts
    without the canonical diff delimiter remain supported for small test and
    fallback inputs, where appending is the only truthful placement.
    """
    if not block:
        return context
    prefix, marker, diff = context.rpartition("\n=== DIFF ===\n")
    return f"{prefix}\n\n{block}{marker}{diff}" if marker else f"{context}\n\n{block}"
