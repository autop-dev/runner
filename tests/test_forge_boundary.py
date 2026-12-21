"""Keep executor GitHub CLI calls behind ``autop_runner.forge``."""

import ast
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GhCall:
    line: int


GH_ALLOWANCE = {}


def scan(source: str) -> list[GhCall]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        first = node.elts[0]
        if isinstance(first, ast.Constant) and first.value == "gh":
            found.append(GhCall(node.lineno))
    return sorted(found, key=lambda call: call.line)


def allowance_errors(
    calls: dict[str, list[GhCall]], allowance: dict[str, int]
) -> list[str]:
    errors = []
    for path in sorted(set(calls) | set(allowance)):
        found = calls.get(path, [])
        allowed = allowance.get(path)
        details = ", ".join(f"line {call.line}" for call in found)
        if allowed is None:
            errors.append(f"{path}: {details} (no allowance)")
        elif len(found) > allowed:
            errors.append(
                f"{path}: {details} (above allowance {allowed}: {len(found)})"
            )
        elif len(found) < allowed:
            errors.append(
                f"{path}: below allowance: lower it from {allowed} to {len(found)}"
            )
    return errors


def _tree_calls() -> dict[str, list[GhCall]]:
    root = Path(__file__).parents[1] / "autop_runner" / "executor"
    found = {}
    for path in root.rglob("*.py"):
        calls = scan(path.read_text())
        if calls:
            found[path.relative_to(root).as_posix()] = calls
    return found


def test_tree_matches_allowance():
    assert allowance_errors(_tree_calls(), GH_ALLOWANCE) == []
    assert (
        not {
            "review_diff.py",
            "review_worktree.py",
            "review_completion.py",
            "implement_publish.py",
            "implement_recovery.py",
            "implementation_hold.py",
            "issue_mention.py",
        }
        & GH_ALLOWANCE.keys()
    )


def test_gh_allowance_is_empty():
    assert GH_ALLOWANCE == {}


def test_count_above_allowance_fails():
    calls = {"new.py": scan('["gh", "api"]\n["gh", "pr", "view"]\n')}
    assert allowance_errors(calls, {"new.py": 1}) == [
        "new.py: line 1, line 2 (above allowance 1: 2)"
    ]


def test_file_without_allowance_fails():
    calls = {"new.py": scan('["gh", "api"]\n')}
    assert allowance_errors(calls, {}) == ["new.py: line 1 (no allowance)"]


def test_count_below_allowance_fails():
    calls = {"new.py": scan('["gh", "api"]\n')}
    assert allowance_errors(calls, {"new.py": 2}) == [
        "new.py: below allowance: lower it from 2 to 1"
    ]
