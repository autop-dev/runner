"""The shared version-1 gate declaration contract."""

import tomllib
from types import SimpleNamespace

import pytest

from autop_runner.executor import gatedecl

LOCAL = 'version = 1\n[[gate]]\nname = "lint"\nrun = "lint"\n'
CI = (
    'version = 1\n[[gate]]\nname = "functions"\nrun = "test"\n'
    'where = "ci"\nci_check = "Functions tests"\n'
)
EXAMPLE = LOCAL + CI.split("\n", 1)[1]


def _toml_error(text):
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"toml: {str(exc).splitlines()[0]}"
    raise AssertionError("fixture must be invalid TOML")


@pytest.mark.parametrize(
    ("case", "text", "expected"),
    [
        ("V1", EXAMPLE, None),
        ("V2", "", "version: required"),
        ("V3", LOCAL.replace("version = 1", "version = 2"), "version: unsupported 2"),
        ("V4", "version = 1\n", "gate: required"),
        ("V5", CI, "gate: at least one local gate is required"),
        (
            "V6",
            'version = 1\n[[gate]]\nname = "remote"\nrun = "test"\nwhere = "ci"\n',
            'gate[1].ci_check: required when where = "ci"',
        ),
        (
            "V7",
            LOCAL.replace('run = "lint"', 'run = "lint"\nci_check = "Lint"'),
            'gate[1].ci_check: only for where = "ci"',
        ),
        (
            "V8",
            LOCAL + '[[gate]]\nname = "Lint"\nrun = "other"\n',
            "gate[2].name: duplicate",
        ),
        (
            "V9",
            LOCAL.replace('run = "lint"', 'run = "lint"\nneeds = ["node"]'),
            "gate[1].needs: unknown key",
        ),
        (
            "V10",
            LOCAL.replace('run = "lint"', 'run = "lint"\nwhere = "remote"'),
            'gate[1].where: must be "local" or "ci"',
        ),
        (
            "V11",
            LOCAL.replace('run = "lint"', 'run = """one\ntwo"""'),
            "gate[1].run: must be one line",
        ),
        ("V12", "not TOML", _toml_error("not TOML")),
        (
            "V13",
            LOCAL + "#" + "x" * (16 * 1024) + "\n",
            "file: larger than 16 KiB",
        ),
    ],
)
def test_validation_cases(case, text, expected):
    result = gatedecl.parse(text)
    if expected is not None:
        assert result == expected
    else:
        assert isinstance(result, gatedecl.Declaration)
        assert [gate.name for gate in result.local()] == ["lint"]
        assert [gate.name for gate in result.ci()] == ["functions"]


def test_read_uses_base_not_worktree(monkeypatch, tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".github").mkdir()
    (clone / ".github" / "autop-gates.toml").write_text("version = 2\n")
    seen = []

    def fake_sh(argv, **kwargs):
        seen.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=LOCAL, stderr="")

    monkeypatch.setattr(gatedecl.gitops, "sh", fake_sh)
    result = gatedecl.read(clone, "epic/059-declared-gates")

    assert isinstance(result, gatedecl.Declaration)
    assert seen == [
        (
            ["git", "show", "origin/epic/059-declared-gates:.github/autop-gates.toml"],
            {"cwd": str(clone)},
        )
    ]


def _gate(name="lint", run="lint", extra=""):
    return f'[[gate]]\nname = "{name}"\nrun = "{run}"\n{extra}'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("version = 1\ngate = []\n", "gate: required"),
        (
            "version = 1\n" + "".join(_gate(f"g{i}") for i in range(51)),
            "gate: at most 50 gates",
        ),
        ("version = 1\n" + _gate(name="  "), "gate[1].name: must not be empty"),
        (
            "version = 1\n" + _gate(name="n" * 81),
            "gate[1].name: must be at most 80 characters",
        ),
        (
            "version = 1\n" + _gate(run="r" * 501),
            "gate[1].run: must be at most 500 characters",
        ),
        ("version = 1\n" + _gate(run="a\\rb"), "gate[1].run: must be one line"),
        ("version = 1\n" + _gate(run="a\\u0000b"), "gate[1].run: must not contain NUL"),
        (
            "version = 1\n"
            + _gate()
            + _gate("f", "f", 'where = "ci"\nci_check = "' + "c" * 201 + '"\n'),
            "gate[2].ci_check: must be at most 200 characters",
        ),
        (
            "version = 1\n" + _gate(extra='why = "' + "w" * 201 + '"\n'),
            "gate[1].why: must be at most 200 characters",
        ),
    ],
)
def test_contract_limits(text, expected):
    assert gatedecl.parse(text) == expected


def test_contract_limits_are_inclusive_and_count_after_strip():
    text = (
        "version = 1\n"
        + "".join(_gate(f"g{i}") for i in range(49))
        + _gate(" " + "n" * 80 + " ", " " + "r" * 500 + " ")
    )

    result = gatedecl.parse(text)

    assert isinstance(result, gatedecl.Declaration)
    assert len(result.gates) == 50
    assert result.gates[-1].name == "n" * 80
    assert result.gates[-1].run == "r" * 500


def test_invalid_read_becomes_an_outcome_fact(monkeypatch, tmp_path):
    monkeypatch.setattr(gatedecl, "read", lambda *args: "gate[1].needs: unknown key")

    declared, facts = gatedecl.load(tmp_path, "main")

    assert declared is None
    assert facts == {"gates_declaration": "invalid: gate[1].needs: unknown key"}
