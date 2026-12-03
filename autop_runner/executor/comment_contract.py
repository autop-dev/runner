"""Strict runner-side wire contract for unified-comment interpretation."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from autop_runner.protocol import COMMENT_INTERPRET

MAX_BUNDLE_BYTES, MAX_RESULT_BYTES = 32 * 1024, 8 * 1024
TEMPLATES = frozenset({"code", "review", "explain", "code_review", "review_fix_review"})
REASONS = frozenset({"unsupported", "insufficient_context"})
PACKET_FIELDS = frozenset(
    ["request", "instruction", "context", "facts", "route", "min_protocol"]
)
REQUEST_FIELDS = frozenset(
    ["id", "revision", "source_digest", "surface", "number", "target_kind", "head_sha"]
)
FACT_FIELDS = frozenset(["id", "text", "source"])
RESULT_FIELDS = frozenset(
    [
        "request_id",
        "revision",
        "source_digest",
        "kind",
        "template",
        "question",
        "reason_code",
        "fact_ids",
    ]
)
_DIGEST, _SHA = re.compile(r"[0-9a-f]{64}"), re.compile(r"[0-9a-f]{40}")
_CONTEXT_OPEN = "BEGIN UNTRUSTED COMMENT CONTEXT\n"
_CONTEXT_CLOSE = "\nEND UNTRUSTED COMMENT CONTEXT"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object key")
        value[key] = item
    return value


def _uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _json_size(value: object) -> int | None:
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return len(raw.encode())
    except (TypeError, ValueError, UnicodeEncodeError):
        return None


def _valid_fact(fact: object) -> bool:
    if not isinstance(fact, Mapping) or set(fact) != FACT_FIELDS:
        return False
    fact_id, text, source = fact["id"], fact["text"], fact["source"]
    return (
        all(isinstance(item, str) and "\x00" not in item for item in fact.values())
        and bool(fact_id)
        and bool(source)
        and len(text) <= 1000
    )


def parse_packet(value: Any) -> dict[str, Any] | None:
    """Return an exact, bounded interpretation packet, else ``None``."""
    if not isinstance(value, Mapping) or set(value) != PACKET_FIELDS:
        return None
    request = value["request"]
    if not isinstance(request, Mapping) or set(request) != REQUEST_FIELDS:
        return None
    revision, number, head = (
        request["revision"],
        request["number"],
        request["head_sha"],
    )
    if not (
        _uuid(request["id"])
        and type(revision) is int
        and revision > 0
        and isinstance(request["source_digest"], str)
        and _DIGEST.fullmatch(request["source_digest"])
        and request["surface"] in ("issue_comment", "review_body", "review_comment")
        and type(number) is int
        and number > 0
        and request["target_kind"] in ("issue", "pr")
        and (request["surface"] == "issue_comment" or request["target_kind"] == "pr")
        and (head is None or (isinstance(head, str) and _SHA.fullmatch(head)))
    ):
        return None
    instruction, context, facts = (
        value["instruction"],
        value["context"],
        value["facts"],
    )
    if not (
        isinstance(instruction, str)
        and instruction.strip()
        and "\x00" not in instruction
        and isinstance(context, str)
        and "\x00" not in context
        and context.startswith(_CONTEXT_OPEN)
        and context.endswith(_CONTEXT_CLOSE)
        and isinstance(facts, list)
        and len(facts) <= 32
        and all(_valid_fact(fact) for fact in facts)
    ):
        return None
    fact_ids = [fact["id"] for fact in facts]
    route = value["route"]
    full = route.get("full") if isinstance(route, Mapping) else None
    size = _json_size({"instruction": instruction, "context": context, "facts": facts})
    if (
        len(set(fact_ids)) != len(fact_ids)
        or size is None
        or size > MAX_BUNDLE_BYTES
        or type(value["min_protocol"]) is not int
        or value["min_protocol"] != COMMENT_INTERPRET
        or not isinstance(route, Mapping)
        or route.get("flow") != "retro"
        or not isinstance(full, Mapping)
        or full.get("provider") not in ("claude", "codex")
        or bool(full.get("backend"))
        or (full.get("provider") == "codex" and bool(full.get("extra_args")))
        or route.get("cheap") is not None
        or route.get("fallbacks") != []
    ):
        return None
    return dict(value)


def parse_result(text: str, packet: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate one complete model result against its packet identity."""
    parsed = parse_packet(packet)
    try:
        if (
            parsed is None
            or not isinstance(text, str)
            or len(text.encode()) > MAX_RESULT_BYTES
            or "\x00" in text
        ):
            return None
        value = json.loads(text, object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError):
        return None
    if (
        not isinstance(value, dict)
        or set(value) != RESULT_FIELDS
        or _json_size(value) is None
    ):
        return None
    request = parsed["request"]
    if not (
        value["request_id"] == request["id"]
        and type(value["revision"]) is int
        and value["revision"] == request["revision"]
        and value["source_digest"] == request["source_digest"]
        and value["kind"] in ("plan", "clarify", "refuse")
    ):
        return None
    fact_ids, supplied = value["fact_ids"], {f["id"] for f in parsed["facts"]}
    if (
        not isinstance(fact_ids, list)
        or len(fact_ids) > 32
        or any(not isinstance(item, str) or item not in supplied for item in fact_ids)
        or len(set(fact_ids)) != len(fact_ids)
    ):
        return None
    template, question, reason = (
        value["template"],
        value["question"],
        value["reason_code"],
    )
    if value["kind"] == "plan":
        valid = (
            isinstance(template, str)
            and template in TEMPLATES
            and question is None
            and reason is None
            and (template == "explain" or not fact_ids)
            and (template != "review_fix_review" or request["target_kind"] == "pr")
        )
    elif value["kind"] == "clarify":
        valid = (
            template is None
            and reason is None
            and isinstance(question, str)
            and bool(question.strip())
            and "\x00" not in question
            and len(question) <= 400
            and not fact_ids
        )
    else:
        valid = (
            template is None
            and question is None
            and isinstance(reason, str)
            and reason in REASONS
            and not fact_ids
        )
    return value if valid else None
