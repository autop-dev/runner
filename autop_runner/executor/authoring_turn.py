"""`authoring_turn`, runner side: split and validate the agent's turn result.

Spec 042 US5 (S5.2, S5.3). The agent ends every turn with its reply in
Markdown followed by one fenced `json` block, the turn result. The last such
block is the result and everything before it is the reply. Validation here is
structural and local: it guards what leaves this machine (sizes, shapes, the
packet's repositories, no string the redaction would alter). The plane
re-validates a proposal against the pinned spec (US4); this module never reads
a file or the network, so whether an anchor exists in spec.md is the plane's
check alone. The item rules follow control@77ee733's `contracts/turn-result.md`
(R026).

`parse` returns `(result, None, warnings)` or `(None, rule, warnings)`; a rule
naming one item reads `items[i]: <rule>`. Unknown keys are dropped and listed
in `warnings` for the executor's events (R023).
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

from autop_runner.redact import redact_text

MAX_TOTAL_BYTES = 512 * 1024
MAX_BODY_BYTES = 60 * 1024
MAX_REPLY_BYTES = 64 * 1024
MAX_CHOICES = 6
MAX_CHOICE_CHARS = 120
MAX_TITLE_CHARS = 200
MAX_SESSION_CHARS = 256
MAX_SIZE_UPPER_BOUND = 300
MIN_STORIES, MAX_STORIES = 2, 100
MAX_ITEMS = 101  # 1 to 101 items (turn-result.md)
MAX_WARNINGS = 50
MAX_WARNING_CHARS = 100
MAX_TEXT_CHARS = 1024 * 1024  # bounds the fence scan; a valid turn is far below

KINDS = ("ask", "propose")
ITEM_KINDS = ("epic", "story", "standalone")
PRIORITIES = ("P0", "P1", "P2", "P3")

_TOP_KEYS = {
    "ask": ("kind", "reply", "choices", "provider_session"),
    "propose": ("kind", "reply", "choices", "provider_session", "spec", "proposal"),
}
_SPEC_KEYS = ("sha", "path")
_ITEM_KEYS = (
    "index",
    "kind",
    "repo",
    "title",
    "body",
    "priority",
    "spec_anchor",
    "parent",
    "blocked_by",
    "integration_branch",
    "human",
    "size_upper_bound",
    "verification_minutes",
    "assignees",
)

_OPEN = re.compile(r" {0,3}```[ \t]*json[ \t]*\r?")
_CLOSE = re.compile(r" {0,3}```[ \t]*\r?")
_SHA = re.compile(r"[0-9a-f]{40}")
_SPEC_PATH = re.compile(r"specs/([A-Za-z0-9_][A-Za-z0-9._-]*)/spec\.md")
_ANCHOR = re.compile(r"user-story-[1-9][0-9]*")
_ISSUE_REF = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#[1-9][0-9]*")
_BRANCH = re.compile(r"epic/[0-9]{3,}-[a-z0-9][a-z0-9-]*")
_USER_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
# The body's `## Size budget` section up to the next heading, and its first
# `upper bound <= N` (or the skill's `upper bound N`): the plane's reading.
_BUDGET = re.compile(
    r"^##[ \t]+Size budget[ \t]*\r?$(.*?)(?=^\#{1,6}[ \t]|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
_UPPER = re.compile(
    r"upper bound[ \t]*(?:<=[ \t]*)?(?:([0-9]++)(?!\w|[.,][0-9]))?", re.IGNORECASE
)


class _Invalid(Exception):
    pass


def split(text: str, *, include_after: bool = True) -> tuple[str, str | None]:
    """The text around the last fenced `json` block, and that block's body.

    Prose after the block is kept in the reply unless the caller's contract
    defines only the prose before the block as the reply.
    """
    last = _last_fence(text)
    if last is None or re.search(
        r"^ {0,3}```[ \t]*json", text[last[3] :], re.MULTILINE
    ):  # an unclosed block after it is a cut-off result, never an example
        return text.strip(), None
    start, body_start, body_end, end = last
    before = text[:start].strip()
    after = text[end:].strip() if include_after else ""
    return "\n\n".join(part for part in (before, after) if part), text[
        body_start:body_end
    ]


def _last_fence(text: str) -> tuple[int, int, int, int] | None:
    """Offsets (start, body start, body end, end) of the last closed block.

    One pass over the lines: a lazy-body regex rescans the rest of the text
    from every unclosed opener, quadratic in the number of openers.
    """
    last = opened = None
    body = start = 0
    for line in text.split("\n"):
        end = start + len(line)
        if opened is None:
            if end < len(text) and _OPEN.fullmatch(line):  # needs its newline
                opened, body = start, end + 1
        elif _CLOSE.fullmatch(line):
            last, opened = (opened, body, start, end), None
        start = end + 1
    return last


def parse(
    text: str,
    *,
    repos: set[str],
    control: str,
    extra: tuple[str, ...] = (),
    org: str | None = None,
) -> tuple[dict | None, str | None, list[str]]:
    """`extra` holds exact secrets this process knows (the runner token);
    `org`, unless None, is the only owner an `owner/repo#N` blocker may name
    (an empty one allows none, as on the plane)."""
    warnings: list[str] = []
    try:
        return _checked(text, repos, control, extra, warnings, org)
    finally:  # redacted whole, then cut: a cut secret no longer matches `extra`
        shown = [
            redact_text(w, extra, max_len=sys.maxsize)[:MAX_WARNING_CHARS]
            for w in warnings[:MAX_WARNINGS]
        ]
        if len(warnings) > MAX_WARNINGS:  # every dropped key is still counted
            shown.append(f"dropped {len(warnings) - MAX_WARNINGS} more unknown keys")
        warnings[:] = shown


def _checked(
    text: str,
    repos: set[str],
    control: str,
    extra: tuple[str, ...],
    warnings: list[str],
    org: str | None,
) -> tuple[dict | None, str | None, list[str]]:
    try:
        # GitHub names are case-insensitive; the packet's spelling is kept.
        allowed = {name.lower(): name for name in (*repos, control) if name}
        result = _parse(text, allowed, warnings, extra, org)
    except _Invalid as exc:
        return None, str(exc), warnings
    except UnicodeEncodeError:  # a lone surrogate escape in the JSON
        return None, "invalid_json", warnings
    return result, None, warnings


def _parse(
    text: str,
    allowed: dict[str, str],
    warnings: list[str],
    extra: tuple[str, ...],
    org: str | None,
) -> dict:
    if len(text) > MAX_TEXT_CHARS:
        raise _Invalid("total_too_large")
    prose, block = split(text)
    if block is None:
        raise _Invalid("no_terminal_block")
    if len(block.encode()) > MAX_TOTAL_BYTES:
        raise _Invalid("total_too_large")
    try:
        raw = json.loads(block)
    except (ValueError, RecursionError):  # deep nesting below the size cap
        raise _Invalid("invalid_json") from None
    if not isinstance(raw, dict):
        raise _Invalid("not_an_object")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise _Invalid("unknown_kind")
    raw = _known(raw, _TOP_KEYS[kind], "", warnings)

    reply = prose or raw.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        raise _Invalid("reply_empty")
    if len(reply.encode()) > MAX_REPLY_BYTES:
        raise _Invalid("reply_too_large")
    result: dict[str, Any] = {"kind": kind, "reply": reply.strip()}

    if raw.get("choices") is not None:
        choices = raw["choices"]
        if not isinstance(choices, list) or not all(
            isinstance(c, str) and c.strip() and len(c) <= MAX_CHOICE_CHARS
            for c in choices
        ):
            raise _Invalid("choices_invalid")
        if len(choices) > MAX_CHOICES:
            raise _Invalid("choices_too_many")
        result["choices"] = choices
    session = raw.get("provider_session")
    if session is not None:
        if not isinstance(session, str) or not 0 < len(session) <= MAX_SESSION_CHARS:
            raise _Invalid("provider_session_invalid")
        result["provider_session"] = session

    if kind == "propose":
        items = _proposal(raw.get("proposal"), allowed, warnings, org)
        result["proposal"] = items
        spec = raw.get("spec")
        if spec is not None:
            result["spec"] = _spec(spec, warnings)
            _pinned(items, result["spec"]["path"])
        elif any(item.get("spec_anchor") for item in items):
            raise _Invalid("spec_missing")

    # Measured as the plane measures it (json.dumps' default separators), with
    # room for the longest session id the executor may set afterwards.
    room = {**result, "provider_session": "x" * MAX_SESSION_CHARS}
    size = len(json.dumps(room, ensure_ascii=False).encode())
    if size > MAX_TOTAL_BYTES:
        raise _Invalid("total_too_large")
    if any(
        redact_text(s, extra, max_len=sys.maxsize) != s for s in _strings(result)
    ):  # rejected, never masked: a leaked token must not reach the plane
        raise _Invalid("redaction_would_alter")
    if any("\x00" in s for s in _strings(result)):  # the plane refuses a NUL
        raise _Invalid("invalid_json")
    return result


def _known(value: dict, keys: tuple[str, ...], where: str, warnings: list[str]) -> dict:
    for key in value:
        if key not in keys:
            warnings.append(f"dropped unknown key {where}{key}")
    return {k: v for k, v in value.items() if k in keys}


def _spec(spec: Any, warnings: list[str]) -> dict:
    if not isinstance(spec, dict):
        raise _Invalid("spec_invalid")
    spec = _known(spec, _SPEC_KEYS, "spec.", warnings)
    sha, path = spec.get("sha"), spec.get("path")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise _Invalid("spec_sha")
    if not isinstance(path, str) or not _SPEC_PATH.fullmatch(path) or ".." in path:
        raise _Invalid("spec_path")
    return {"sha": sha, "path": path}


def _pinned(items: list[dict], path: str) -> None:
    """With a pinned spec every item names its story and every epic the
    spec's own branch, `epic/<spec directory>`."""
    spec_dir = _SPEC_PATH.fullmatch(path).group(1)  # type: ignore[union-attr]
    for i, item in enumerate(items):
        if item.get("spec_anchor") is None:
            raise _Invalid(f"items[{i}]: anchor_missing")
        if item["kind"] == "epic" and item["integration_branch"] != f"epic/{spec_dir}":
            raise _Invalid(f"items[{i}]: integration_branch")


def _budget(body: str) -> int | None:
    section = _BUDGET.search(body)
    upper = _UPPER.search(section.group(1)) if section else None
    if not upper or not upper.group(1):
        return None
    digits = upper.group(1).lstrip("0") or "0"
    return int(digits) if len(digits) <= 9 else None


def _proposal(
    value: Any, allowed: dict[str, str], warnings: list[str], org: str | None
) -> list[dict]:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_ITEMS:
        raise _Invalid("proposal_invalid")
    items = []
    for i, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise _Invalid(f"items[{i}]: not_an_object")
        items.append(_item(i, _known(raw, _ITEM_KEYS, f"items[{i}].", warnings)))
    for i, item in enumerate(items):
        if item["repo"].lower() not in allowed:
            raise _Invalid(f"items[{i}]: repo_outside_project")
        item["repo"] = allowed[item["repo"].lower()]
        parent = item.get("parent")
        if item["kind"] == "story" and parent is None:
            raise _Invalid(f"items[{i}]: parent")
        if parent is not None and (
            item["kind"] != "story"
            or not 0 <= parent < len(items)
            or items[parent]["kind"] != "epic"
        ):
            raise _Invalid(f"items[{i}]: parent")
        branch = item.get("integration_branch")  # a story may leave it out
        if (
            parent is not None
            and branch is not None
            and branch != items[parent].get("integration_branch")
        ):
            raise _Invalid(f"items[{i}]: integration_branch")
        for ref in item["blocked_by"]:
            if isinstance(ref, int) and not (0 <= ref < len(items) and ref != i):
                raise _Invalid(f"items[{i}]: blocked_by")
            owner = ref.split("/")[0] if isinstance(ref, str) else None
            if owner is not None and org is not None and owner.lower() != org.lower():
                raise _Invalid(f"items[{i}]: blocked_by")
    for i, item in enumerate(items):
        if item["kind"] == "epic":
            stories = sum(1 for other in items if other.get("parent") == i)
            if not MIN_STORIES <= stories <= MAX_STORIES:
                raise _Invalid(f"items[{i}]: children_count")
    if _cyclic(items):
        raise _Invalid("blocked_by_cycle")
    return items


def _item(i: int, raw: dict) -> dict:
    def bad(rule: str) -> _Invalid:
        return _Invalid(f"items[{i}]: {rule}")

    if not _is_int(raw.get("index")) or raw["index"] != i:
        raise bad("index")
    if raw.get("kind") not in ITEM_KINDS:
        raise bad("kind")
    if not isinstance(raw.get("repo"), str):
        raise bad("repo_outside_project")
    title, body = raw.get("title"), raw.get("body")
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > MAX_TITLE_CHARS
        or "\n" in title
        or "\r" in title
    ):
        raise bad("title")
    if not isinstance(body, str) or not body.strip():
        raise bad("body")
    if len(body.encode()) > MAX_BODY_BYTES:
        raise bad("body_too_large")
    if raw.get("priority") not in PRIORITIES:
        raise bad("priority")
    anchor = raw.get("spec_anchor")
    if anchor is not None and not (
        isinstance(anchor, str) and _ANCHOR.fullmatch(anchor)
    ):
        raise bad("spec_anchor")
    item = {k: raw[k] for k in ("index", "kind", "repo", "title", "body", "priority")}
    item["spec_anchor"] = anchor
    if raw.get("parent") is not None:
        if not _is_int(raw["parent"]):
            raise bad("parent")
        item["parent"] = raw["parent"]
    blocked = raw.get("blocked_by")
    blocked = [] if blocked is None else blocked
    if not isinstance(blocked, list) or not all(
        _is_int(ref) or (isinstance(ref, str) and _ISSUE_REF.fullmatch(ref))
        for ref in blocked
    ):
        raise bad("blocked_by")
    item["blocked_by"] = blocked
    branch = raw.get("integration_branch")
    if branch is not None or item["kind"] == "epic":
        if not (isinstance(branch, str) and _BRANCH.fullmatch(branch)):
            raise bad("integration_branch")
        item["integration_branch"] = branch
    if raw.get("human") is not None:
        if not isinstance(raw["human"], bool):
            raise bad("human")
        item["human"] = raw["human"]
    if "assignees" in raw:
        assignees = raw["assignees"]
        if (
            not isinstance(assignees, list)
            or len(assignees) > 10
            or not all(
                isinstance(login, str)
                and _USER_LOGIN.fullmatch(login.removeprefix("@"))
                and login.removeprefix("@") != "filer"
                for login in assignees
            )
        ):
            raise bad("bad_assignee")
        item["assignees"] = assignees
    # Stories and standalone items; an epic's size fields are dropped, as the
    # plane ignores them.
    if item["kind"] != "epic":
        bound = raw.get("size_upper_bound")
        if bound is None:
            raise bad("size_budget_missing")
        if not _is_int(bound) or bound < 0:
            raise bad("size_upper_bound")
        if bound > MAX_SIZE_UPPER_BOUND:
            raise bad("size_over_300")
        if _budget(body) != bound:  # the body's `upper bound <= N`
            raise bad("size_budget_missing")
        item["size_upper_bound"] = bound
        minutes = raw.get("verification_minutes")
        if minutes is not None and (not _is_int(minutes) or minutes < 0):
            raise bad("verification_minutes")
        item["verification_minutes"] = minutes
    return item


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _cyclic(items: list[dict]) -> bool:
    state = [0] * len(items)  # 0 unseen, 1 on the path, 2 done

    def visit(i: int) -> bool:
        state[i] = 1
        for ref in items[i]["blocked_by"]:
            if not _is_int(ref):
                continue
            if state[ref] == 1 or (state[ref] == 0 and visit(ref)):
                return True
        state[i] = 2
        return False

    return any(state[i] == 0 and visit(i) for i in range(len(items)))


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
