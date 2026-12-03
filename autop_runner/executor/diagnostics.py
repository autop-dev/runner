"""Redaction and classification of git/gh diagnostics before they become
evidence.

Ported from dispatcher.py `_redact_diagnostic` / `_bounded_diagnostic` (14342)
and the PR-lookup error classifiers (`_pr_lookup_retryable`,
`_PR_LOOKUP_AUTH_ERROR`, 3295). Split out of `publication` so the outcome
types, the remote observations (`remote_proof`) and the publisher can all
redact without importing each other.

git and gh print their HTTPS remote verbatim in failures; with the per-job
broker there is no token in the remote URL, but a customer's own credential
helper or a mis-set remote could still put one there, so every diagnostic is
redacted here and again by the worker (`autop_runner.redact`) and the plane.
"""

from __future__ import annotations

import re
import subprocess

from autop_runner.redact import redact_text

REVIEW_FAILURE_DETAIL_MAX_CHARS = 320

_GH_TRANSIENT_ERROR = re.compile(
    r"(?:rate limit|\b(?:HTTP|status)\s*5\d{2}\b|\b5\d{2}\b|"
    r"bad gateway|service unavailable|gateway timeout|timed? out|timeout|"
    r"network|connection|temporary|TLS|EOF|dial tcp|could not resolve|"
    r"connection reset)",
    re.IGNORECASE,
)
# fb0ed26 (#439) added Git's own rejections; Autop adds git's "no
# credential" line, which is what a helper that printed nothing produces.
_GH_AUTH_ERROR = re.compile(
    r"(?:\b(?:HTTP|status)\s*(?:401|403)\b|"
    r"bad credentials|invalid username or token|password authentication|"
    r"could not read (?:username|password)|"
    r"authentication|authorization|forbidden)",
    re.IGNORECASE,
)
_CREDENTIAL_BEARING_URL = re.compile(r"(?i)(https?://)[^@\s/]+@")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b((?:[a-z][a-z0-9_]*)?(?:token|secret|password|passwd|private_key|api_key))"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_AUTHORIZATION_CREDENTIAL = re.compile(
    r"(?i)(\bauthorization\s*:\s*(?:bearer|token|basic)\s+)[^\s,;]+"
)
_BARE_GITHUB_TOKEN = re.compile(
    r"(?<![a-z0-9_])(?:github_pat_[a-z0-9_]{8,}|gh[pousr]_[a-z0-9_]{8,})(?![a-z0-9_])",
    re.IGNORECASE,
)


def redact_diagnostic(value, *, max_len: int | None = None) -> str:
    """Remove credential shapes without discarding diagnostic detail."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str):
        return ""
    redacted = _CREDENTIAL_BEARING_URL.sub(r"\1[REDACTED]@", value)
    redacted = _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", redacted)
    redacted = _AUTHORIZATION_CREDENTIAL.sub(r"\1[REDACTED]", redacted)
    redacted = _BARE_GITHUB_TOKEN.sub("[REDACTED]", redacted)
    if max_len is not None:
        return redact_text(redacted, max_len=max_len)
    return redact_text(redacted)


def bounded_diagnostic(value, limit: int = REVIEW_FAILURE_DETAIL_MAX_CHARS) -> str:
    """Redact *before* truncating: a token whose closing `@` falls beyond the
    excerpt would otherwise survive into a public reason."""
    compact = " ".join(redact_diagnostic(value).split())
    return compact[:limit] + ("…" if len(compact) > limit else "")


def bounded_tail_diagnostic(value, limit: int = REVIEW_FAILURE_DETAIL_MAX_CHARS) -> str:
    """Normalize a diagnostic while preserving its terminating explanation.

    Core 99ef7f8 (#382): prefer a complete word after the nominal cut.
    Provider errors put the diagnosis at their tail; showing it as "(co" is
    neither searchable nor actionable. `compact` has single spaces only, so
    keeping the text after its first tail-space stays bounded."""
    compact = " ".join(redact_diagnostic(value).split())
    if len(compact) <= limit:
        return compact
    if limit <= 0:
        return ""
    if limit == 1:
        return "…"
    tail = compact[-(limit - 1) :]
    boundary = re.search(r"\s+", tail)
    if boundary is not None:
        tail = tail[boundary.end() :]
    return "…" + tail


# The evidence marker a verified-dirty review worktree reason carries (0272b4b).
PORCELAIN_MARK = "git status --porcelain:"


def bounded_dirty_detail(value, limit: int = REVIEW_FAILURE_DETAIL_MAX_CHARS) -> str:
    """Bound a dirty reason without truncating away its porcelain proof: the
    evidence after the marker is kept whole and the prefix gives way."""
    compact = " ".join(redact_diagnostic(value).split())
    at = compact.find(PORCELAIN_MARK)
    if at < 0:
        return bounded_diagnostic(compact, limit)
    evidence = compact[at:]
    if len(evidence) >= limit:
        return evidence[:limit] + ("…" if len(evidence) > limit else "")
    prefix = compact[:at].rstrip(" ;")
    prefix_limit = limit - len(evidence) - 2
    if prefix_limit < 2:
        return evidence
    if len(prefix) > prefix_limit:
        prefix = prefix[: prefix_limit - 1].rstrip() + "…"
    return f"{prefix}; {evidence}" if prefix else evidence


def gh_retryable(p: subprocess.CompletedProcess) -> bool:
    """A silent or transient-looking `gh` failure is worth one more read."""
    diagnostic = f"{p.stderr or ''}\n{p.stdout or ''}".strip()
    return not diagnostic or bool(_GH_TRANSIENT_ERROR.search(diagnostic))


def gh_auth_fault(p: subprocess.CompletedProcess) -> bool:
    diagnostic = f"{p.stderr or ''}\n{p.stdout or ''}"
    return "rate limit" not in diagnostic.lower() and bool(
        _GH_AUTH_ERROR.search(diagnostic)
    )
