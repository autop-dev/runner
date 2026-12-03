"""Open-source guard for references to private repositories and products."""

from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess

import pytest

from autop_runner.executor.fixes import SUITE_REPAIR_SCOPE
from autop_runner.executor.prompts import CODING_CONTRACT

ROOT = pathlib.Path(__file__).resolve().parents[1]
REFERENCE_DIGESTS = frozenset(
    {
        "415dfa6871c990d64701066d24b7260a6f2849e93def7fecb5d5f0d9e8c8bdcf",
        "bc486186a1a78cdf2a7675680aaaf60b410a840c6732393fcbccd2dd5ac24907",
        "a6368fc03511d3742b2af11f15248efaaccad8a7dea5e257f7be0756c4214a0b",
        "304e70674c6427fe873f55a86bf243faa96cd28a546ae65a176d3d36dc4c2e52",
        "32ed1e64fbc58ca5c03052f14cfa7085b2696b55f0a09cdca78289aa3cca6c8f",
        "54c5aee7536a923ba6a4530b274bfe41ed453fa6368db80fa95c38a07389d905",
    }
)
WORD_RUNS = (re.compile(r"[a-z0-9]+"), re.compile(r"[a-z0-9-]+"))
LOCK_FILES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock"}


def _tracked_text_files() -> list[pathlib.Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    paths = []
    for name in result.stdout.split(b"\0"):
        if not name:
            continue
        path = ROOT / name.decode()
        if path.suffix == ".lock" or path.name in LOCK_FILES:
            continue
        paths.append(path)
    return paths


def _reference_locations(
    paths: list[pathlib.Path], *, relative_to: pathlib.Path
) -> list[tuple[pathlib.Path, int]]:
    locations: set[tuple[pathlib.Path, int]] = set()
    for path in paths:
        data = path.read_bytes()
        if b"\0" in data:
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(text.lower().splitlines(), start=1):
            for pattern in WORD_RUNS:
                for match in pattern.finditer(line):
                    digest = hashlib.sha256(match.group().encode()).hexdigest()
                    if digest in REFERENCE_DIGESTS:
                        locations.add((path.relative_to(relative_to), line_number))
    return sorted(locations, key=lambda item: (str(item[0]), item[1]))


def _assert_no_listed_reference(
    paths: list[pathlib.Path], *, relative_to: pathlib.Path
) -> None:
    locations = _reference_locations(paths, relative_to=relative_to)
    assert not locations, "listed reference found at:\n" + "\n".join(
        f"{path}:{line}" for path, line in locations
    )


def test_repository_names_no_listed_reference():
    _assert_no_listed_reference(_tracked_text_files(), relative_to=ROOT)


def test_no_local_workspace_paths_or_issue_design_notes():
    forbidden = (b"~/" + b"Projects/", b"-feature-" + b"design.md")
    tracked = _tracked_text_files()
    violations = [
        (path, item)
        for path in tracked
        for item in forbidden
        if item in (str(path.relative_to(ROOT)).encode() + path.read_bytes())
    ]
    assert violations == []


def test_guard_reports_file_and_line_without_the_word(tmp_path):
    listed_word = bytes((112, 114, 111, 115, 112, 105, 110)).decode()
    sample = tmp_path / "sample.txt"
    sample.write_text(f"safe\n{listed_word}\n")

    with pytest.raises(AssertionError) as caught:
        _assert_no_listed_reference([sample], relative_to=tmp_path)

    message = str(caught.value)
    assert "sample.txt:2" in message
    assert listed_word not in message


def test_prompt_files_changed_only_on_citation_lines():
    prompt_digests = {
        "autop_runner/executor/fixes.py": hashlib.sha256(
            SUITE_REPAIR_SCOPE.encode()
        ).hexdigest(),
        "autop_runner/executor/prompts.py": hashlib.sha256(
            CODING_CONTRACT.encode()
        ).hexdigest(),
    }

    assert prompt_digests == {
        "autop_runner/executor/fixes.py": (
            "b7971377a1f17213d73447b6403f44c7a1ee16f49de8f5b06a5543ac73591986"
        ),
        "autop_runner/executor/prompts.py": (
            "73d2caa2f3307082326f4d6779a67d53a0aab1b8c00e1a120204857933dc779e"
        ),
    }
