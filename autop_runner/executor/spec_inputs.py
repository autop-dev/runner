"""Revalidate pinned input packets without fetching or staging anything.

Mirror the plane's spec_inputs contract. A UTF-8 round trip preserves BOM and
CRLF bytes; hashes are checked against those bytes, never normalized text.
The validator is independently usable before protocol 12 staging ships.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

MANIFEST = "inputs.json"
VERSION = 1
MAX_MANIFEST_BYTES = 16 * 1024
MAX_FILES = 16
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 256 * 1024
MAX_PATH_CHARS = 240
ROOTS = ("inputs", "contracts")
MAX_NAME_BYTES = 255  # NAME_MAX of the runner's disk, per component
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Control, format (bidi overrides), line/paragraph separators, private-use
# and unassigned code points: never in a staged name or a diagnostic.
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cn"})


class SpecInputError(ValueError):
    """A declaration or a declared file the job must not run with."""


def _label(path: Any) -> str:
    """A path for a diagnostic: bounded and printable, whatever was declared."""
    text = path if isinstance(path, str) else type(path).__name__
    return "".join("?" if unicodedata.category(c) in _HIDDEN else c for c in text)[
        :MAX_PATH_CHARS
    ]


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):  # json keeps the last; a reader may see the first
        raise SpecInputError(f"{MANIFEST} repeats a key")
    return doc


def check_path(path: Any) -> str:
    """The declared path, or SpecInputError: a nonempty POSIX relative path of
    at most 240 characters under `inputs/` or `contracts/`."""
    if not isinstance(path, str) or not path:
        raise SpecInputError("a declared input path is not a nonempty string")
    try:
        # First: a lone surrogate (`\ud800` in JSON) is no name, and must not
        # reach a diagnostic (the packet is jsonb).
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise SpecInputError("declared input path is not UTF-8") from None
    if len(path) > MAX_PATH_CHARS:
        raise SpecInputError(f"declared input path is too long: {_label(path)}")
    parts = path.split("/")
    if (
        "\\" in path
        or any(unicodedata.category(c) in _HIDDEN for c in path)
        or any(part in {"", ".", ".."} for part in parts)
        or any(len(part.encode()) > MAX_NAME_BYTES for part in parts)
        # Git metadata would make a staged directory a repository of its own.
        or any(part.casefold() == ".git" for part in parts)
    ):
        raise SpecInputError(f"declared input path is unsafe: {_label(path)}")
    # The four documents and the manifest sit at the feature root, so this
    # rule is also what keeps a declaration from overwriting them.
    if len(parts) < 2 or parts[0] not in ROOTS:
        raise SpecInputError(
            f"declared input path is not under inputs/ or contracts/: {_label(path)}"
        )
    return path


def parse_manifest(raw: bytes) -> list[tuple[str, str]]:
    """The manifest's (path, sha256) entries, or SpecInputError."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SpecInputError(f"{MANIFEST} exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        doc = json.loads(
            raw.decode("utf-8", errors="strict"), object_pairs_hook=_no_duplicate_keys
        )
    except SpecInputError:
        raise
    except (ValueError, RecursionError):  # also UnicodeDecodeError
        raise SpecInputError(f"{MANIFEST} is not valid UTF-8 JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"version", "files"}:
        raise SpecInputError(f"{MANIFEST} must be an object of version and files")
    if type(doc["version"]) is not int or doc["version"] != VERSION:
        raise SpecInputError(f"{MANIFEST} version is not {VERSION}")
    files = doc["files"]
    if not isinstance(files, list) or not files:
        raise SpecInputError(f"{MANIFEST} files must be a nonempty list")
    if len(files) > MAX_FILES:
        raise SpecInputError(f"{MANIFEST} declares more than {MAX_FILES} files")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise SpecInputError(f"{MANIFEST} entries must be objects of path, sha256")
        path = check_path(entry["path"])
        digest = entry["sha256"]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise SpecInputError(f"declared input has an invalid sha256: {path}")
        # Canonical caseless (Unicode 3.13 D145): one name on a normalisation-
        # or case-insensitive runner disk; and no declared file may also be
        # another one's directory.
        key = unicodedata.normalize(
            "NFD", unicodedata.normalize("NFD", path).casefold()
        )
        prefixes = {"/".join(key.split("/")[:n]) for n in range(1, key.count("/") + 1)}
        if key in seen or prefixes & seen or any(s.startswith(key + "/") for s in seen):
            raise SpecInputError(f"declared input path is a duplicate: {path}")
        seen.add(key)
        entries.append((path, digest))
    return entries


CORE_FILES = ("spec.md", "plan.md", "tasks.md", "constitution.md")


def _bytes(name: str, text: Any) -> bytes:
    if not isinstance(text, str) or "\x00" in text:
        raise SpecInputError(f"spec file is not NUL-free UTF-8 text: {_label(name)}")
    try:
        return text.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise SpecInputError(f"spec file is not UTF-8: {_label(name)}") from None


def validate_files(files: Mapping[str, str]) -> dict[str, bytes]:
    """Return a fully checked byte set, or refuse before any filesystem write.

    Legacy packets may omit core files (stage them empty). With a manifest,
    every core and declared file must be present; unknown files are refused.
    The manifest and core documents do not count toward the declared total.
    """
    if not isinstance(files, Mapping):
        raise SpecInputError("spec files must be an object")
    core = {name: _bytes(name, files.get(name, "")) for name in CORE_FILES}
    if MANIFEST not in files:
        if set(files) - set(CORE_FILES):
            raise SpecInputError("spec files contain undeclared inputs")
        return core
    raw = _bytes(MANIFEST, files[MANIFEST])
    entries = parse_manifest(raw)
    expected = set(CORE_FILES) | {MANIFEST} | {path for path, _ in entries}
    if set(files) != expected:
        raise SpecInputError("spec files do not match the declared input set")
    result = {**core, MANIFEST: raw}
    total = 0
    for path, digest in entries:
        data = _bytes(path, files[path])
        if len(data) > MAX_FILE_BYTES:
            raise SpecInputError(
                f"declared input exceeds {MAX_FILE_BYTES} bytes: {path}"
            )
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise SpecInputError(f"declared inputs exceed {MAX_TOTAL_BYTES} bytes")
        if hashlib.sha256(data).hexdigest() != digest:
            raise SpecInputError(f"declared input does not match its sha256: {path}")
        result[path] = data
    return result
