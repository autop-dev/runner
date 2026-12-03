"""The "Cut a release" workflow (R011, C89): the version bump it commits and the
workflow's shape — main only, one at a time, and release.yml dispatched for
the commit directly, with no CI run on main (control C80)."""

import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "cut-release.yml").read_text()
spec = importlib.util.spec_from_file_location(
    "bump_version", ROOT / "scripts" / "bump_version.py"
)
bump_version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump_version)


@pytest.mark.parametrize(
    ("part", "expected"),
    [("patch", "0.1.4"), ("minor", "0.2.0"), ("major", "1.0.0")],
)
def test_each_part_raises_the_version(part, expected):
    assert bump_version.next_version((0, 1, 3), part) == expected


def test_an_unknown_part_is_refused():
    with pytest.raises(ValueError, match="patch"):
        bump_version.next_version((0, 1, 3), "build")


def test_bump_rewrites_only_the_declared_version(tmp_path):
    init = tmp_path / "__init__.py"
    init.write_text('"""Docs mention 0.1.3."""\n\n__version__ = "0.1.3"\n')
    assert bump_version.bump(init, "patch") == "0.1.4"
    assert init.read_text() == '"""Docs mention 0.1.3."""\n\n__version__ = "0.1.4"\n'


def test_a_version_that_is_not_plain_xyz_is_not_bumped(tmp_path):
    init = tmp_path / "__init__.py"
    init.write_text('__version__ = "0.2.0rc1"\n')
    with pytest.raises(ValueError, match="exactly one"):
        bump_version.bump(init, "patch")
    assert init.read_text() == '__version__ = "0.2.0rc1"\n'


def test_main_prints_the_output_line_for_github(tmp_path, monkeypatch, capsys):
    init = tmp_path / "__init__.py"
    init.write_text('__version__ = "0.1.3"\n')
    monkeypatch.setattr(bump_version, "INIT", init)
    assert bump_version.main(["minor"]) == 0
    assert capsys.readouterr().out == "version=0.2.0\n"


def test_the_repository_declares_a_bumpable_version():
    found = bump_version.DECLARED.findall(
        (ROOT / "autop_runner" / "__init__.py").read_text()
    )
    assert len(found) == 1


def test_the_workflow_runs_on_main_only_one_at_a_time_and_dispatches_release():
    assert "workflow_dispatch:" in WORKFLOW
    assert "options: [patch, minor, major]" in WORKFLOW
    assert "if: github.ref == 'refs/heads/main'" in WORKFLOW
    assert "cancel-in-progress: false" in WORKFLOW
    assert "contents: write" in WORKFLOW and "actions: write" in WORKFLOW
    # GitHub starts no workflow for a GITHUB_TOKEN push, so release.yml's
    # `push` trigger never sees this commit: the button dispatches it, after
    # the push, on main.
    push = WORKFLOW.index("git push origin HEAD:main")
    release = WORKFLOW.index("gh workflow run release.yml --ref main")
    assert push < release
    # It never publishes: that stays release.yml's, under its environment.
    for word in ("packages: write", "id-token: write", "gh release", "docker push"):
        assert word not in WORKFLOW


def test_the_workflow_neither_dispatches_nor_waits_for_ci():
    # main runs no CI (control C80); the code being released passed ci.yml in
    # its pull request, and the bump commit changes only the declared version.
    code = [line for line in WORKFLOW.splitlines() if not line.lstrip().startswith("#")]
    assert not any("ci.yml" in line for line in code)
    for word in ("gh run watch", "gh run list", "workflow_run"):
        assert word not in WORKFLOW
    runs = [line for line in WORKFLOW.splitlines() if "gh workflow run" in line]
    assert [line.strip() for line in runs] == ["gh workflow run release.yml --ref main"]
    # No CI run completes inside the job any more: a short timeout suffices.
    assert "timeout-minutes: 10" in WORKFLOW


def test_a_push_to_main_cuts_a_patch_unless_it_raised_the_version():
    # Control C89: every merged change releases without a click; docs and
    # tests alone do not, and a hand-made bump is release.yml's to publish.
    assert "push:\n    branches: [main]" in WORKFLOW
    assert 'paths-ignore: ["**/*.md", "tests/**"]' in WORKFLOW
    assert "BUMP: ${{ inputs.bump || 'patch' }}" in WORKFLOW
    assert 'git diff --quiet "$BEFORE" "$AFTER" -- autop_runner/__init__.py' in WORKFLOW
    assert WORKFLOW.count("if: steps.gate.outputs.cut == 'true'") == 2


def test_the_bump_retries_from_the_new_tip_when_main_moved():
    loop = WORKFLOW[WORKFLOW.index("for attempt in 1 2 3") :]
    reset = loop.index("git reset -q --hard origin/main")
    assert (
        reset < loop.index("bump_version.py") < loop.index("git push origin HEAD:main")
    )
