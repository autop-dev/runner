from __future__ import annotations

import hashlib
import importlib.metadata
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APACHE_2_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
RUNNER_DESCRIPTION = (
    "The Autop runner: runs coding-agent jobs on your own machine with the CLI "
    "you already use, and only connects out. Installs the `autop` command."
)
NON_SOURCE_SUFFIXES = {".md", ".rst", ".txt"}
PROVENANCE_EXCLUSIONS = {"LICENSE", "NOTICE"}
THIRD_PARTY_HEADER = re.compile(
    r"\bcopy"
    r"right\b|spdx-filecopy"
    r"righttext|spdx-license-"
    r"identifier|\blicen[cs]e\s*:|\blicen[cs]ed "
    r"under(?: the)?\b|\bdistributed under(?: the)?\b|"
    r"\bthis source code form is subject to\b|"
    r"\bthis program is free software\b|\bgnu general public licen[cs]e\b",
    re.IGNORECASE,
)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


def _tracked_text_files() -> list[tuple[str, Path]]:
    files = []
    for relative in _git("ls-files").splitlines():
        path = ROOT / relative
        if (
            relative in PROVENANCE_EXCLUSIONS
            or path.suffix in NON_SOURCE_SUFFIXES
            or not path.is_file()
        ):
            continue
        with path.open("rb") as source:
            if b"\0" in source.read(8192):
                continue
        files.append((relative, path))
    return files


def _unlisted_headers(files: list[tuple[str, Path]], notice: str) -> list[str]:
    violations = []
    for display_name, path in files:
        first_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[
            :30
        ]
        if any(
            THIRD_PARTY_HEADER.search(line) for line in first_lines
        ) and not re.search(
            rf"(?<![\w./-]){re.escape(display_name)}(?![\w./-])", notice
        ):
            violations.append(display_name)
    return violations


def test_license_is_unmodified_apache() -> None:
    assert (
        hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == APACHE_2_SHA256
    )


def test_pyproject_declares_apache_and_no_proprietary_classifier() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = metadata["project"]

    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    assert not any(
        item.startswith("License ::") for item in project.get("classifiers", [])
    )
    assert project["description"] == RUNNER_DESCRIPTION
    assert "setuptools>=77" in metadata["build-system"]["requires"]
    assert (ROOT / "NOTICE").read_text() == (
        "Autop runner\n"
        "Copyright 2026 The Autop Authors\n\n"
        "Parts of this software are derived from the Autopilot project by the same authors.\n"
    )


def test_built_wheel_reports_apache_and_ships_both_files(tmp_path: Path) -> None:
    backend_version = importlib.metadata.version("setuptools")
    match = re.match(r"(\d+)(?:\.(\d+))?", backend_version)
    assert match is not None
    if tuple(int(value or 0) for value in match.groups()) < (77,):
        pytest.skip(
            f"setuptools {backend_version} is older than the required PEP 639 floor (77)"
        )

    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            ".",
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=True,
    )
    wheel = next(tmp_path.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata_name = next(
            name for name in names if name.endswith(".dist-info/METADATA")
        )
        wheel_metadata = archive.read(metadata_name).decode()

    assert "License-Expression: Apache-2.0" in wheel_metadata
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in names)
    assert any(name.endswith(".dist-info/licenses/NOTICE") for name in names)


def test_readme_and_policy_files() -> None:
    readme = (ROOT / "README.md").read_text()
    lifecycle = "The issue lifecycle is **Implementation"
    required_header = [
        RUNNER_DESCRIPTION,
        "https://github.com/autop-dev/autop",
        "https://github.com/autop-dev/autop/issues/new/choose",
        "[SECURITY.md](SECURITY.md)",
        "[Apache-2.0](LICENSE)",
    ]
    assert all(item in readme for item in required_header)
    assert [readme.index(item) for item in required_header] == sorted(
        readme.index(item) for item in required_header
    )
    assert readme.index(required_header[-1]) < readme.index(lifecycle)

    assert (ROOT / "SECURITY.md").read_text() == (
        "# Security policy\n\n"
        "Please report a suspected vulnerability privately:\n"
        "https://github.com/autop-dev/runner/security/advisories/new\n\n"
        "Do not open a public issue, discussion or pull request for it.\n\n"
        "Include what you can: the component and version or commit, what you did, what\n"
        "happened, and what you expected. Do not include real tokens, keys or\n"
        "enrolment values; describe where they appeared instead.\n\n"
        "Autop is maintained by one person alongside their own projects. You will get\n"
        "an acknowledgement, and a fix or an explanation as soon as it is practical.\n\n"
        "Reports about the product as a whole are welcome in any Autop repository.\n"
    )
    assert (ROOT / "CONTRIBUTING.md").read_text() == (
        "# Contributing\n\n"
        "Feedback is the most useful contribution, and you do not need to write code.\n\n"
        "- A step in the setup confused you, a workflow is missing, or you want Autop to\n"
        "  do something new: [tell us here](https://github.com/autop-dev/autop/issues/new/choose).\n"
        "  Say what you were trying to get done and how you handle it today.\n"
        "- A security problem: see [SECURITY.md](SECURITY.md).\n\n"
        "Autop is maintained by one person alongside their own projects, so replies can\n"
        "take a while.\n\n"
        "## Code changes\n\n"
        "Open an issue first for anything larger than a small fix, so the approach can be\n"
        "agreed before you spend time on it. Working rules and the checks a change must\n"
        "pass are in [AGENTS.md](AGENTS.md). Contributions are accepted under the\n"
        "Apache-2.0 licence of this repository.\n"
    )


def test_no_proprietary_wording() -> None:
    forbidden = "proprie" + "tary"
    occurrences = []
    for relative in _git("ls-files").splitlines():
        path = ROOT / relative
        if not path.is_file():
            continue
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1
        ):
            if forbidden in line.lower():
                if path == Path(__file__) and line.lstrip().startswith("def test_"):
                    continue
                occurrences.append(f"{relative}:{number}")
    assert occurrences == []


def test_no_unlisted_third_party_header() -> None:
    notice = (ROOT / "NOTICE").read_text()
    assert _unlisted_headers(_tracked_text_files(), notice) == []


@pytest.mark.parametrize(
    "header",
    [
        pytest.param("# Copyright 2026 Another Project\n", id="copyright"),
        pytest.param("# copyright 2026 Another Project\n", id="lowercase-copyright"),
        pytest.param(
            "# SPDX-FileCopyrightText: 2026 Another Project\n",
            id="spdx-file-copyright-text",
        ),
        pytest.param("# License: MIT\n", id="license-field"),
        pytest.param("# Licensed under the MIT License\n", id="licence-only"),
        pytest.param(
            "# Distributed under the Boost Software License, Version 1.0.\n",
            id="boost-licence-only",
        ),
        pytest.param(
            "# This program is free software: you can redistribute it and/or modify\n"
            "# it under the terms of the GNU General Public License as published by\n"
            "# the Free Software Foundation, either version 3 of the License.\n",
            id="gpl-licence-only",
        ),
        pytest.param(
            "# This Source Code Form is subject to the terms of the Mozilla Public\n"
            "# License, v. 2.0.\n",
            id="mpl-2.0",
        ),
    ],
)
def test_tracked_extensionless_script_header_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    relative = "bin/vendor-tool"
    unlisted = tmp_path / relative
    unlisted.parent.mkdir()
    unlisted.write_text(f"#!/bin/sh\n{header}")

    def git_ls_files(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert argv == ["git", "ls-files"]
        assert kwargs["cwd"] == tmp_path
        return subprocess.CompletedProcess(argv, 0, stdout=f"{relative}\n")

    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    monkeypatch.setattr(subprocess, "run", git_ls_files)

    assert _unlisted_headers(_tracked_text_files(), "") == [relative]


def test_similarly_named_notice_path_does_not_exempt_header(tmp_path: Path) -> None:
    relative = "bin/vendor-tool"
    source = tmp_path / relative
    source.parent.mkdir()
    source.write_text("# Copyright 2026 Another Project\n")

    assert _unlisted_headers(
        [(relative, source)], "Third-party source: bin/vendor-tool-extra\n"
    ) == [relative]
