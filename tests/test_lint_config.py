"""Development-tool and verification configuration stays aligned."""

import pathlib
import re
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_ruff_pins_agree():
    py = (ROOT / "pyproject.toml").read_text()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    dev = re.search(r'"ruff==([^"]+)"', py)
    ci_pin = re.search(r"RUFF_VERSION:\s*\"?([0-9][^\"\s]*)\"?", ci)
    assert dev and ci_pin
    assert dev.group(1) == ci_pin.group(1)


def test_pytest_gate_uses_pinned_work_stealing_workers():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    dependencies = config["project"]["optional-dependencies"]["dev"]
    assert "pytest-xdist==3.8.0" in dependencies
    assert config["tool"]["pytest"]["ini_options"]["addopts"] == [
        "-n",
        "auto",
        "--dist",
        "worksteal",
    ]


def test_ci_and_documented_local_gate_use_verbose_pytest():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    gates = (ROOT / ".github" / "autop-gates.toml").read_text()
    agents = (ROOT / "AGENTS.md").read_text()
    assert "- run: .venv/bin/pytest -v" in ci
    assert 'run = ".venv/bin/pytest -v"' in gates
    assert ".venv/bin/pytest -v" in agents
