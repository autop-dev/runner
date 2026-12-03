"""The ruff version is pinned in two places; this keeps them from drifting."""

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_ruff_pins_agree():
    py = (ROOT / "pyproject.toml").read_text()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    dev = re.search(r'"ruff==([^"]+)"', py)
    ci_pin = re.search(r"RUFF_VERSION:\s*\"?([0-9][^\"\s]*)\"?", ci)
    assert dev and ci_pin
    assert dev.group(1) == ci_pin.group(1)
