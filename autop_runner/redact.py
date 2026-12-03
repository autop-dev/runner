"""Source-side redaction of everything the runner sends to Autop.

The runner is the first line (it is where secrets live: the provider CLI's
login, per-job GitHub tokens); the plane redacts again before storing
(`atc/redact.py`, same patterns). Raw output stays on this machine; only the
redacted form crosses the protocol (FR-014, FR-023).
"""

from __future__ import annotations

import re
from typing import Any

MARK = "[redacted]"
MAX_STRING = 8_192
MAX_DEPTH = 6
MAX_ITEMS = 200

_PATTERNS = [
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bautop_(?:runner|enroll)_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
        re.DOTALL,
    ),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
    re.compile(r"(?i)(?<=authorization: )(?:bearer|token|basic) \S+"),
]


def redact_text(
    value: str, extra: tuple[str, ...] = (), *, max_len: int = MAX_STRING
) -> str:
    # `max_len` bounds the regex work; a caller that clips afterwards to a
    # larger byte budget (the 12,000-byte partial review output, core
    # 99ef7f8) passes its own bound and must never ship the result whole.
    if len(value) > max_len:
        value = value[:max_len] + "…[truncated]"
    for secret in extra:  # exact values this process knows are secret
        if secret:
            value = value.replace(secret, MARK)
    for pattern in _PATTERNS:
        value = pattern.sub(MARK, value)
    return value


def redact(
    value: Any,
    extra: tuple[str, ...] = (),
    depth: int = 0,
    *,
    max_string: int = MAX_STRING,
    max_items: int = MAX_ITEMS,
) -> Any:
    # `max_string` and `max_items` widen the per-string and per-collection
    # bounds for one outcome kind only (the authoring turn's issue bodies and
    # dependency lists, spec 042 S6.4); the patterns still apply.
    if depth > MAX_DEPTH:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value, extra, max_len=max_string)
    if isinstance(value, dict):
        return {
            redact_text(str(k), extra): redact(
                v, extra, depth + 1, max_string=max_string, max_items=max_items
            )
            for k, v in list(value.items())[:max_items]
        }
    if isinstance(value, list):
        return [
            redact(v, extra, depth + 1, max_string=max_string, max_items=max_items)
            for v in value[:max_items]
        ]
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_text(str(value), extra, max_len=max_string)
