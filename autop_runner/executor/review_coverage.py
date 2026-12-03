"""Runtime-safe review input and adaptive coverage for oversized PRs.

Ported from dispatcher.py @829afa7, as introduced by core 307aa9d (#416,
issue #409): `_review_input_units` / `_review_input_prefix_end` /
`_review_input_suffix_start` / `_clip_review_input_units`,
`_runtime_safe_review_context`, `_review_diff_input_limit`,
`_review_chunk_scope` / `_review_provider_input`,
`_HIGH_SIGNAL_REVIEW_SUFFIXES` / `_review_chunk_priority`,
`_partial_review_job_coverage`, and the planning block of `pr_review` between
the chunker and the first provider call (here `plan_review`). The pr_review
abort reasons of core d209ab4 (#413) are named here too, because the runner
is what knows why a review stopped before its first call.

Why this exists: a fixed whole-file chunk size used to abort a large PR as
soon as its worst-case call count exceeded the invocation budget, and the
assembled prompt was never measured against the runtime's hard turn-input
cap. Now every provider input is measured in UTF-16 code units (what a
JavaScript-facing runtime counts) against a safety margin below that cap;
complete files are first coalesced into larger safe chunks; and when the
budget still cannot cover the manifest, a deterministic risk/source/size
ranking picks the chunks to spend it on. The omitted paths make the verdict a
non-approving partial review, never an abort and never an approval.

The core's whole-file invariant stays: a patch is never split, so a single
file that cannot fit safely is named as unreviewed instead.
"""

from __future__ import annotations

import dataclasses
import fnmatch
from collections.abc import Callable, Sequence

from autop_runner.executor import review_diff as rd

# The runtime rejects a turn before it starts once its input reaches this
# many UTF-16 code units. The margin must stay positive: a zero margin turns
# prompt framing or encoding drift into another hard `turn/start` failure.
REVIEW_RUNTIME_INPUT_MAX_CHARS = 1_048_576
REVIEW_INPUT_SAFETY_MARGIN_CHARS = 65_536
REVIEW_INPUT_MAX_CHARS = (
    REVIEW_RUNTIME_INPUT_MAX_CHARS - REVIEW_INPUT_SAFETY_MARGIN_CHARS
)

# Worst-case paid calls per chunk, reserved before the first one (core
# 3ad2da6, Reviewer-App mode): the call, one runtime-startup retry, one stdin
# invocation-fault retry, one strict-verdict reformat and that reformat's own
# startup retry — the chunk's single invocation-fault retry is shared with the
# reformat (review.py), so five bound every path.
INVOCATIONS_PER_CHUNK = 5

# d209ab4: the deterministic no-verdict endings the plane explains on the PR.
# The invocation ceiling is deliberately absent: it degrades to a partial
# review (307aa9d), whose verdict carries its own remediation.
ABORT_DIFF_COVERAGE = "diff-coverage"
ABORT_ALL_FILES_EXCLUDED = "all-files-excluded"
INVALID_CHUNK_LIMIT = "invalid review chunk limit"
CONTEXT_OVER_INPUT_LIMIT = "review context exceeds the runtime-safe input limit"

# The core's partial-coverage job record bounds (untrusted GitHub paths).
PARTIAL_REVIEW_JOB_PATHS_MAX = 100
PARTIAL_REVIEW_JOB_PATH_BYTES_MAX = 16_000

_DIFF_DELIMITER = "\n=== DIFF ===\n"
_TRUNCATION_MARKER = "\n[… review context truncated by the receiver for runtime safety]"


def input_max_chars(margin: int = REVIEW_INPUT_SAFETY_MARGIN_CHARS) -> int:
    """The effective cap for a configured margin (config.REVIEW_INPUT_MAX_CHARS)."""
    return max(1, REVIEW_RUNTIME_INPUT_MAX_CHARS - max(1, int(margin)))


# ── UTF-16 measurement and clipping ──────────────────────────────────────────


def input_units(text: str) -> int:
    """Count runtime input the way the JavaScript-facing turn cap does.

    Python's ``len`` counts a non-BMP code point once while a JS runtime counts
    its UTF-16 surrogate pair twice, so UTF-16 code units are conservative for
    every input, including GitHub-supplied paths and emoji in a PR body.
    """
    return len((text or "").encode("utf-16-le", "surrogatepass")) // 2


def _prefix_end(text: str, limit: int) -> int:
    """Largest prefix boundary whose UTF-16 measure does not exceed ``limit``."""
    used = 0
    for index, char in enumerate(text):
        units = 2 if ord(char) > 0xFFFF else 1
        if used + units > limit:
            return index
        used += units
    return len(text)


def _suffix_start(text: str, limit: int) -> int:
    """Smallest suffix boundary whose UTF-16 measure does not exceed ``limit``."""
    used = 0
    for index in range(len(text) - 1, -1, -1):
        units = 2 if ord(text[index]) > 0xFFFF else 1
        if used + units > limit:
            return index + 1
        used += units
    return 0


def clip_input_units(text: str, limit: int) -> str:
    """Keep both ends of oversized plane/runner-authored context within a cap."""
    if limit <= 0:
        return ""
    if input_units(text) <= limit:
        return text
    marker_units = input_units(_TRUNCATION_MARKER)
    if marker_units >= limit:
        return text[: _prefix_end(text, limit)]
    remaining = limit - marker_units
    head_limit = remaining // 2
    head_end = _prefix_end(text, head_limit)
    tail_start = _suffix_start(text, remaining - head_limit)
    return text[:head_end] + _TRUNCATION_MARKER + text[tail_start:]


def runtime_safe_context(
    context: str, input_prefix: str = "", *, max_chars: int = REVIEW_INPUT_MAX_CHARS
) -> str:
    """Bound the non-diff context before whole-file partitioning.

    A title/body, prior finding or spec block may itself be unbounded. Keep
    the final real diff delimiter and trim only what precedes it, retaining
    both the PR summary and the anchor blocks nearest the diff. The caller
    still partitions the diff afterwards; this never discards a patch.
    """
    prefix, marker, diff = context.rpartition(_DIFF_DELIMITER)
    if not marker:
        return clip_input_units(context, max_chars - input_units(input_prefix))
    available = max_chars - input_units(input_prefix + marker)
    return f"{clip_input_units(prefix, available)}{marker}{diff}"


def diff_input_limit(
    context: str,
    input_prefix: str,
    *,
    scope: bool,
    max_chars: int = REVIEW_INPUT_MAX_CHARS,
) -> int:
    """Maximum UTF-8 diff bytes that are safe inside one review input.

    UTF-8 diff bytes bound the diff's UTF-16 units from above. A PR-review
    chunk also carries a path scope; every path already appears at least once
    in its mandatory ``diff --git`` header, so reserving a second diff-sized
    slice covers that scope safely.
    """
    prefix, marker, _diff = context.rpartition(_DIFF_DELIMITER)
    fixed = input_prefix + (prefix + marker if marker else context)
    remaining = max_chars - input_units(fixed)
    return max(0, remaining // 2 if scope else remaining)


# ── provider inputs ──────────────────────────────────────────────────────────


def chunk_scope(chunk: rd.ReviewChunk, index: int, total: int) -> str:
    if total <= 1:
        return ""
    return (
        "\n\n=== REVIEW CHUNK SCOPE ===\n"
        f"This is chunk {index} of {total}. Review only these complete changed files:\n"
        + "\n".join(f"- {path}" for path in chunk.paths)
    )


def provider_input(task: str, chunk: rd.ReviewChunk, index: int, total: int) -> str:
    """One exact PR-review input, shared by planning and invocation."""
    return (
        f"{task}\n\n## PR context and diff\n{chunk.context}"
        f"{chunk_scope(chunk, index, total)}"
    )


_HIGH_SIGNAL_SUFFIXES = (
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".java",
    ".rb",
    ".rs",
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".php",
    ".swift",
    ".kt",
    ".kts",
    ".sql",
    ".sh",
)
# The core's config.RESTRICTED_PATH_PATTERNS (the plane's copy in
# atc/flows/review_context.py is the policy check). Here they only rank: a
# chunk touching a never-auto-approve path is reviewed first.
_RESTRICTED_PATTERNS = (
    ".github/workflows/*",
    ".github/actions/*",
    "migrations/*",
    "*/migrations/*",
    ".env*",
    "*/.env*",
    "*.pem",
    "*.key",
)


def chunk_priority(chunk: rd.ReviewChunk, index: int) -> tuple[int, int, int, int]:
    """Deterministic partial-review ordering: risk, code, patch size, order."""
    restricted = any(
        fnmatch.fnmatch(path, pat)
        for path in chunk.paths
        for pat in _RESTRICTED_PATTERNS
    )
    source = any(
        path.rsplit("/", 1)[-1].endswith(_HIGH_SIGNAL_SUFFIXES) for path in chunk.paths
    )
    return (-int(restricted), -int(source), -len(chunk.diff.encode("utf-8")), index)


def job_coverage(
    required_invocations: int | None,
    invocation_limit: int | None,
    paths: Sequence[str],
) -> dict:
    """Bound untrusted path detail before it becomes durable job state."""
    included: list[str] = []
    used = 0
    for path in paths[:PARTIAL_REVIEW_JOB_PATHS_MAX]:
        path_bytes = len(path.encode("utf-8", "surrogatepass"))
        if used + path_bytes > PARTIAL_REVIEW_JOB_PATH_BYTES_MAX:
            continue
        included.append(path)
        used += path_bytes
    coverage: dict = {"unreviewed_paths": included}
    if required_invocations is not None:
        coverage = {
            "required_invocations": required_invocations,
            "invocation_limit": invocation_limit,
            **coverage,
        }
    if len(included) < len(paths):
        coverage["unreviewed_paths_omitted"] = len(paths) - len(included)
    return coverage


# ── the plan ─────────────────────────────────────────────────────────────────

Rechunk = Callable[[int], tuple[list[rd.ReviewChunk] | None, str, tuple[str, ...]]]


@dataclasses.dataclass(frozen=True)
class ReviewPlan:
    """The chunks to spend calls on, and what the review will not cover."""

    chunks: list[rd.ReviewChunk]
    oversized: tuple[str, ...]
    # Every unreviewed path: oversized files, budget omissions, input-cap
    # omissions. Non-empty means the verdict can never be an approval.
    partial_paths: tuple[str, ...] = ()
    # The original worst-case call count when the budget forced the subset.
    partial_required: int | None = None
    invocation_limit: int = 0

    @property
    def coverage(self) -> dict | None:
        """The durable `review_coverage` record (None: complete coverage)."""
        if not self.partial_paths:
            return None
        return job_coverage(
            self.partial_required,
            self.invocation_limit if self.partial_required is not None else None,
            self.partial_paths,
        )


def plan_review(
    chunks: list[rd.ReviewChunk],
    oversized: tuple[str, ...],
    *,
    context: str,
    task: str,
    rechunk: Rechunk,
    max_bytes: int,
    invocation_limit: int,
    retry_suffix: str,
    max_chars: int = REVIEW_INPUT_MAX_CHARS,
    log_line: Callable[[str], None] = lambda _line: None,
) -> ReviewPlan:
    """The core's pr_review planning block (307aa9d), deterministic and done
    before any provider call.

    Reserve the whole worst-case budget first. When it does not fit, coalesce
    complete files up to the input-safe size (``rechunk``) and re-plan; when
    it still does not fit, spend the calls on the highest-signal chunks and
    name every other path. Finally verify the exact assembled inputs
    (including the reformat retry) against the cap: a surprising path or
    non-BMP character can only reduce coverage, never reach the runtime
    oversized.
    """
    input_prefix = f"{task}\n\n## PR context and diff\n"
    provider = [c for c in chunks if c.paths] if oversized else list(chunks)
    required = len(provider) * INVOCATIONS_PER_CHUNK
    initial_required = required
    partial_required: int | None = None
    partial_paths = tuple(oversized)
    if required and required > invocation_limit:
        available = max(0, invocation_limit // INVOCATIONS_PER_CHUNK)
        if available:
            reviewable = sum(len(c.diff.encode("utf-8")) for c in provider)
            adaptive_limit = min(
                diff_input_limit(
                    context, input_prefix, scope=True, max_chars=max_chars
                ),
                max(max_bytes, reviewable),
            )
            if adaptive_limit > max_bytes:
                adaptive, failure, adaptive_oversized = rechunk(adaptive_limit)
                if adaptive is not None:
                    chunks, oversized = adaptive, adaptive_oversized
                    partial_paths = tuple(oversized)
                    provider = (
                        [c for c in chunks if c.paths] if oversized else list(chunks)
                    )
                    required = len(provider) * INVOCATIONS_PER_CHUNK
                else:
                    log_line(f"adaptive review plan unavailable — {failure}")
        if required > invocation_limit:
            selected = {
                index
                for index, _c in sorted(
                    enumerate(provider),
                    key=lambda item: chunk_priority(item[1], item[0]),
                )[:available]
            }
            omitted = tuple(
                path
                for index, c in enumerate(provider)
                if index not in selected
                for path in c.paths
            )
            provider = [c for index, c in enumerate(provider) if index in selected]
            partial_paths = tuple(dict.fromkeys((*oversized, *omitted)))
            partial_required = initial_required
            log_line(
                f"partial review plan — requires {initial_required}, limit "
                f"{invocation_limit}; {len(omitted)} path(s) unreviewed"
            )

    def too_big(candidates: list[rd.ReviewChunk]) -> set[int]:
        return {
            index
            for index, c in enumerate(candidates, start=1)
            if input_units(
                provider_input(task, c, index, len(candidates)) + retry_suffix
            )
            > max_chars
        }

    unsafe = too_big(provider)
    input_limited = tuple(
        path
        for index, c in enumerate(provider, start=1)
        if index in unsafe
        for path in c.paths
    )
    if input_limited:
        provider = [
            c for index, c in enumerate(provider, start=1) if index not in unsafe
        ]
        partial_paths = tuple(dict.fromkeys((*partial_paths, *input_limited)))
        if initial_required > invocation_limit:
            partial_required = initial_required
        log_line(
            f"{len(input_limited)} path(s) exceed the runtime-safe review input limit"
        )

    # The unreviewed-files block goes into every chunk, so it can itself push a
    # full chunk over the cap: drop such chunks (naming their paths) until the
    # annotated plan fits.
    while partial_paths and provider:
        annotated = [
            dataclasses.replace(
                c,
                context=rd.with_unreviewed_oversized_files(
                    c.context,
                    partial_paths,
                    required_invocations=partial_required,
                    invocation_limit=(
                        invocation_limit if partial_required is not None else None
                    ),
                ),
            )
            for c in provider
        ]
        unsafe = too_big(annotated)
        if not unsafe:
            provider = annotated
            break
        newly = tuple(
            path
            for index, c in enumerate(provider, start=1)
            if index in unsafe
            for path in c.paths
        )
        partial_paths = tuple(dict.fromkeys((*partial_paths, *newly)))
        provider = [
            c for index, c in enumerate(provider, start=1) if index not in unsafe
        ]
        log_line(
            f"partial-coverage context exceeds the runtime-safe limit for "
            f"{len(newly)} path(s)"
        )
    return ReviewPlan(
        chunks=provider,
        oversized=tuple(oversized),
        partial_paths=partial_paths,
        partial_required=partial_required,
        invocation_limit=invocation_limit,
    )
