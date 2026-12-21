"""Keep executor GitHub CLI calls behind ``autop_runner.forge``."""

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from autop_runner.forge import host


@dataclass(frozen=True)
class GhCall:
    line: int


@dataclass(frozen=True)
class ForgeLiteral:
    line: int


GH_ALLOWANCE = {}

LITERAL_EXCEPTIONS = {
    "executor/authoring_prompt.py": (1, "agent prompt wording; out of scope"),
}

_FORGE_LITERAL_RE = re.compile(r"github\\?\.com|refs/pull/")


def scan(source: str) -> list[GhCall]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        first = node.elts[0]
        if isinstance(first, ast.Constant) and first.value == "gh":
            found.append(GhCall(node.lineno))
    return sorted(found, key=lambda call: call.line)


def scan_literals(source: str) -> list[ForgeLiteral]:
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            docstrings.add(id(node.body[0].value))
    found = [
        ForgeLiteral(node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and _FORGE_LITERAL_RE.search(node.value)
    ]
    return sorted(found, key=lambda literal: literal.line)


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


def literal_errors(
    literals: dict[str, list[ForgeLiteral]], exceptions: dict[str, tuple[int, str]]
) -> list[str]:
    errors = []
    for path in sorted(set(literals) | set(exceptions)):
        found = literals.get(path, [])
        exception = exceptions.get(path)
        details = ", ".join(f"line {literal.line}" for literal in found)
        if exception is None:
            errors.append(f"{path}: {details} (no exception)")
            continue
        allowed, reason = exception
        if not reason.strip():
            errors.append(f"{path}: exception has no reason")
        if len(found) != allowed:
            errors.append(f"{path}: expected {allowed} literal(s), found {len(found)}")
    return errors


def _tree_calls() -> dict[str, list[GhCall]]:
    root = Path(__file__).parents[1] / "autop_runner" / "executor"
    found = {}
    for path in root.rglob("*.py"):
        calls = scan(path.read_text())
        if calls:
            found[path.relative_to(root).as_posix()] = calls
    return found


def _tree_literals() -> dict[str, list[ForgeLiteral]]:
    package = Path(__file__).parents[1] / "autop_runner"
    paths = [package / "config.py"]
    paths.extend((package / "executor").rglob("*.py"))
    paths.extend((package / "credentials").rglob("*.py"))
    found = {}
    for path in paths:
        literals = scan_literals(path.read_text())
        if literals:
            found[path.relative_to(package).as_posix()] = literals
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


def test_no_forge_literals_outside_host():
    assert literal_errors(_tree_literals(), LITERAL_EXCEPTIONS) == []


def test_literal_tree_flags_gh_wrapper(monkeypatch):
    read_text = Path.read_text
    wrapper = Path(__file__).parents[1] / "autop_runner/credentials/gh_wrapper.py"
    literal_line = len(read_text(wrapper).splitlines()) + 2

    def read_with_forge_literal(path):
        source = read_text(path)
        if path.name == "gh_wrapper.py":
            return source + '\nFORGE_HOST = "github.com"\n'
        return source

    monkeypatch.setattr(Path, "read_text", read_with_forge_literal)

    literals = _tree_literals()
    assert literal_errors(literals, LITERAL_EXCEPTIONS) == [
        f"credentials/gh_wrapper.py: line {literal_line} (no exception)"
    ]


def test_literal_rule_flags_code_and_skips_docstrings():
    source = '''\
"""github.com module documentation."""
CODE = "github.com"

def ref(number):
    """A refs/pull/ example in documentation."""
    return f"refs/pull/{number}/head"
'''
    assert scan_literals(source) == [ForgeLiteral(2), ForgeLiteral(6)]


def test_host_values_are_todays():
    assert host.WEB_BASE == "https://github.com/"
    assert host.ORIGIN_RE.pattern == (
        r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"(?P<name>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
    )
    assert host.CREDENTIAL_HOST == "github.com"
    assert host.CREDENTIAL_URL == "https://github.com"
    assert host.REPO_PREFIXES == ("https://github.com/", "github.com/")
    assert host.push_url("acme/app") == "https://github.com/acme/app"
    assert host.pull_head_ref(31) == "refs/pull/31/head"
