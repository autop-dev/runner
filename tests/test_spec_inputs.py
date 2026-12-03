"""Plane/runner input contract parity, with no reads or network authority."""

import hashlib
import json

import pytest

from autop_runner.executor.spec_inputs import (
    CORE_FILES,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    SpecInputError,
    parse_manifest,
    validate_files,
)


def packet(inputs=None):
    inputs = inputs or {
        "inputs/tower.svg": "\ufeff<svg/>\r\n",
        "contracts/a.md": "é\r\n",
    }
    return {
        **dict.fromkeys(CORE_FILES, "# pinned\r\n"),
        "inputs.json": json.dumps(
            {
                "version": 1,
                "files": [
                    {"path": path, "sha256": hashlib.sha256(text.encode()).hexdigest()}
                    for path, text in inputs.items()
                ],
            }
        ),
        **inputs,
    }


def test_declared_spec_inputs_validate_exact_bytes():
    files = packet()
    prepared = validate_files(files)
    assert prepared == {path: text.encode() for path, text in files.items()}
    assert prepared["inputs/tower.svg"].startswith(b"\xef\xbb\xbf")
    assert prepared["contracts/a.md"].endswith(b"\r\n")
    assert files["inputs/tower.svg"].startswith("\ufeff")  # no mutation


def test_legacy_four_file_packets_keep_empty_missing_documents():
    assert validate_files({"spec.md": "# old"}) == {
        "spec.md": b"# old",
        "plan.md": b"",
        "tasks.md": b"",
        "constitution.md": b"",
    }
    assert validate_files({}) == dict.fromkeys(CORE_FILES, b"")


@pytest.mark.parametrize(
    "path",
    [
        "",
        7,
        "/inputs/x",
        "inputs//x",
        "inputs/./x",
        "inputs/../x",
        "inputs/x/",
        "inputs\\x",
        "spec.md",
        "inputs.json",
        "other/x",
        "Inputs/x",
        "inputs/.git/config",
        "inputs/.GIT/config",
        "inputs/x\x00",
        "inputs/x\n",
        "inputs/\u202ex",
        "inputs/\ue000",
        "inputs/\u0378",
        "inputs/\u2028",
        "inputs/\ud800",
        "inputs/" + "a" * 241,
        "inputs/" + "😀" * 70,
    ],
)
def test_manifest_rejects_unsafe_paths(path):
    raw = json.dumps(
        {"version": 1, "files": [{"path": path, "sha256": "a" * 64}]}
    ).encode()
    with pytest.raises(SpecInputError) as caught:
        parse_manifest(raw)
    error = str(caught.value)
    assert len(error) < 350 and "\x00" not in error and "\u202e" not in error
    error.encode("utf-8")


@pytest.mark.parametrize(
    "paths",
    [
        ["inputs/a", "inputs/a"],
        ["inputs/A", "inputs/a"],
        ["inputs/é", "inputs/e\u0301"],
        ["inputs/ß", "inputs/ss"],
        ["inputs/a", "inputs/a/b"],
        ["inputs/a/b", "inputs/a"],
    ],
)
def test_manifest_rejects_collisions_on_case_or_normalization_insensitive_disks(paths):
    raw = json.dumps(
        {"version": 1, "files": [{"path": p, "sha256": "a" * 64} for p in paths]}
    ).encode()
    with pytest.raises(SpecInputError, match="duplicate"):
        parse_manifest(raw)


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"\xff",
        b"[]",
        b"{}",
        b'{"version":1,"files":[]}',
        b'{"version":true,"files":[]}',
        b'{"version":2,"files":[]}',
        b'{"version":1,"version":1,"files":[]}',
        b'{"version":1,"files":{},"extra":1}',
        b'{"version":1,"files":[{"path":"inputs/a"}]}',
        b'{"version":1,"files":[{"path":"inputs/a","sha256":"A"}]}',
        b'{"version":1,"files":[{"path":"inputs/a","path":"inputs/b","sha256":"a"}]}',
        pytest.param(b" " * (16 * 1024 + 1), id="manifest-too-large"),
        pytest.param(b"[" * 1500, id="manifest-too-deep"),
    ],
)
def test_manifest_rejects_invalid_json_schema_and_size(raw):
    with pytest.raises(SpecInputError):
        parse_manifest(raw)


@pytest.mark.parametrize("digest", [None, 7, "a" * 63, "a" * 65, "A" * 64, "g" * 64])
def test_manifest_requires_lowercase_sha256(digest):
    raw = json.dumps(
        {"version": 1, "files": [{"path": "inputs/x", "sha256": digest}]}
    ).encode()
    with pytest.raises(SpecInputError, match="sha256"):
        parse_manifest(raw)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "extra",
        "core",
        "wrong-hash",
        "nul",
        "surrogate",
        "type",
        "manifest-type",
    ],
)
def test_packet_rejects_missing_undeclared_or_invalid_content(case):
    files = packet()
    if case == "missing":
        files.pop("contracts/a.md")
    elif case == "extra":
        files["inputs/undeclared"] = "extra"
    elif case == "core":
        files.pop("spec.md")
    elif case == "manifest-type":
        files["inputs.json"] = None
    else:
        files["contracts/a.md"] = {
            "wrong-hash": "different private contents",
            "nul": "secret\x00",
            "surrogate": "secret\ud800",
            "type": 9,
        }[case]
    with pytest.raises(SpecInputError) as caught:
        validate_files(files)
    assert "private contents" not in str(caught.value) and "secret" not in str(
        caught.value
    )


@pytest.mark.parametrize(
    "files", [None, [], {"inputs/a": "x"}, {"spec.md": None}, {"spec.md": "\ud800"}]
)
def test_legacy_packet_also_fails_closed(files):
    with pytest.raises(SpecInputError):
        validate_files(files)


def test_count_file_and_combined_limits_have_inclusive_boundaries():
    sixteen = {f"inputs/{i}": "x" for i in range(16)}
    assert len(validate_files(packet(sixteen))) == 21
    with pytest.raises(SpecInputError, match="more than 16"):
        validate_files(packet({**sixteen, "inputs/17": "x"}))
    at_total = {f"inputs/{i}": "a" * MAX_FILE_BYTES for i in range(4)}
    prepared = validate_files(packet(at_total))
    assert sum(len(prepared[p]) for p in at_total) == MAX_TOTAL_BYTES
    with pytest.raises(SpecInputError, match="exceed"):
        validate_files(packet({**at_total, "inputs/extra": "x"}))
    with pytest.raises(SpecInputError, match="exceeds"):
        validate_files(packet({"inputs/big": "é" * (MAX_FILE_BYTES // 2 + 1)}))
