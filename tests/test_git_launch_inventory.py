"""Closed review inventory of process boundaries, including dynamic commands.

This deliberately fingerprints whole process-capable modules, not just calls
whose argv happens to contain a literal 'git'. A new branch in an existing
non-Git wrapper must be reviewed too. It is a change detector, not a Python or
shell security proof. See docs/runner-git-launches.md before updating entries.
"""

import ast
import hashlib
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "tests/fixtures/git_launch_inventory.json"
PROCESS_MODULES = {"subprocess", "asyncio", "multiprocessing", "pty"}
PROCESS_NAMES = {
    # Existing command wrappers must also be inventoried at new call sites;
    # an indirect shell command need not contain a literal Git argv element.
    "sh",
    "_execute",
    "_run",
    "_run_command",
    "_subprocess_run",
    "_command",
    "_command_with_stderr",
    "run",
    "call",
    "check_call",
    "check_output",
    "Popen",
    "popen",
    "system",
    "getoutput",
    "getstatusoutput",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "posix_spawn",
    "posix_spawnp",
    "create_subprocess_exec",
    "create_subprocess_shell",
}


def process_capable(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] in PROCESS_MODULES for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in PROCESS_MODULES:
                return True
            if any(alias.name in PROCESS_NAMES for alias in node.names):
                return True
        if (
            isinstance(node, (ast.Attribute, ast.Name))
            and getattr(node, "attr", getattr(node, "id", "")) in PROCESS_NAMES
        ):
            return True
        # Git argv and generated shell scripts, including code stored in
        # constants rather than directly at a subprocess call.
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and (node.value == "git" or "#!/" in node.value)
        ):
            return True
    return False


def inventory(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix == ".py":
            tree = ast.parse(path.read_text())
            if not process_capable(tree):
                continue
            # Formatting/comments do not require re-approval; executable
            # expressions, imports, defaults and embedded scripts do.
            source = ast.dump(tree, include_attributes=False).encode()
        elif path.suffix in {".sh", ".tmpl"} or path.read_bytes()[:2] == b"#!":
            source = path.read_bytes()
        else:
            continue
        result[path.relative_to(root).as_posix()] = hashlib.sha256(source).hexdigest()
    return result


def test_process_boundaries_match_reviewed_git_inventory():
    entries = json.loads(INVENTORY.read_text())
    actual = inventory(ROOT / "autop_runner")
    expected = {name: item["sha256"] for name, item in entries.items()}
    changed = sorted(
        name
        for name in actual.keys() | expected.keys()
        if actual.get(name) != expected.get(name)
    )
    assert not changed, (
        "Review changed/new launch surfaces against spec 095 and update "
        "docs/runner-git-launches.md and the inventory: " + ", ".join(changed)
    )
    assert all(item["reason"].strip() for item in entries.values())


@pytest.mark.parametrize(
    "source",
    [
        'import subprocess as sp\nsp.run(["git", "status"])',
        "from subprocess import run as launch\nlaunch(command)",
        "import os as operating\noperating.execv(binary, args)",
        'from os import system as shell\nshell("git status")',
        "def tool(argv, run):\n    return run(argv)",
        "async def tool():\n    await asyncio.create_subprocess_shell(command)",
        'SCRIPT = "#!/bin/sh\\nexec git status\\n"',
        "from autop_runner.executor.gitops import sh as launch\n"
        'launch(["bash", "-c", "git status"])',
    ],
)
def test_new_python_launch_surface_requires_review(tmp_path, source):
    (tmp_path / "new.py").write_text(source)
    assert "new.py" in inventory(tmp_path)


@pytest.mark.parametrize("name", ["hook.sh", "hook", "hook.tmpl"])
def test_new_shell_launch_surface_requires_review(tmp_path, name):
    (tmp_path / name).write_text("#!/bin/sh\nexec git status\n")
    assert name in inventory(tmp_path)


def test_existing_dynamic_wrapper_cannot_gain_git_without_review(tmp_path):
    path = tmp_path / "tool.py"
    path.write_text(
        "import subprocess\ndef tool(argv):\n    return subprocess.run(argv)\n"
    )
    before = inventory(tmp_path)
    path.write_text(
        path.read_text().replace(
            "subprocess.run(argv)", 'subprocess.run(["git", *argv])'
        )
    )
    assert inventory(tmp_path) != before


def test_removing_inspection_changes_inventory(tmp_path):
    path = tmp_path / "tool.py"
    path.write_text(
        "import subprocess\ndef tool(argv):\n    env = inspect(repo)\n"
        "    return subprocess.run(argv, env=env)\n"
    )
    before = inventory(tmp_path)
    path.write_text(path.read_text().replace("env = inspect(repo)", "env = {}"))
    assert inventory(tmp_path) != before
