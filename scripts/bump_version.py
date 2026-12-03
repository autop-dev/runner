"""Raise `autop_runner.__version__` for the "Cut a release" workflow (R011).

    python3 scripts/bump_version.py patch|minor|major

Rewrites the one declared version (pyproject reads it dynamically) and prints
`version=<new>` for `$GITHUB_OUTPUT`. Refuses anything but a plain x.y.z, so a
pre-release or a hand-edited version is never bumped by guesswork.
"""

from __future__ import annotations

import pathlib
import re
import sys

INIT = pathlib.Path(__file__).resolve().parent.parent / "autop_runner" / "__init__.py"
DECLARED = re.compile(r'^__version__ = "(\d+)\.(\d+)\.(\d+)"$', re.MULTILINE)
PARTS = ("major", "minor", "patch")


def next_version(current: tuple[int, int, int], part: str) -> str:
    major, minor, patch = current
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"bump one of {', '.join(PARTS)}, not {part!r}")


def bump(path: pathlib.Path, part: str) -> str:
    text = path.read_text()
    found = DECLARED.findall(text)
    if len(found) != 1:
        raise ValueError(f"{path} must declare exactly one x.y.z __version__")
    new = next_version(tuple(map(int, found[0])), part)
    path.write_text(DECLARED.sub(f'__version__ = "{new}"', text))
    return new


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(f"version={bump(INIT, argv[0])}")
    except ValueError as exc:
        print(f"bump_version: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
