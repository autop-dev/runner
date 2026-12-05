"""CI is the pull-request gate only (control C80): no run on a push to main,
none on a draft head, and the image build only when its inputs change."""

import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
CI = (WORKFLOWS / "ci.yml").read_text()
DEPLOY = (WORKFLOWS / "deploy-check.yml").read_text()
DRAFT_SKIP = "if: github.event_name != 'pull_request' || github.event.pull_request.draft == false"
TYPES = "types: [opened, synchronize, reopened, ready_for_review]"


def _triggers(text: str) -> list[str]:
    on = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    return re.findall(r"^  ([\w-]+):", on, re.MULTILINE)


def _jobs(text: str) -> list[str]:
    return re.findall(r"^  ([\w-]+):$", text.split("\njobs:\n", 1)[1], re.MULTILINE)


def test_ci_runs_on_pull_requests_and_dispatch_only():
    assert _triggers(CI) == ["pull_request", "workflow_dispatch"]
    assert not re.search(r"^\s+push:", CI, re.MULTILINE)
    assert "branches: [main]" in CI and TYPES in CI


def test_every_ci_job_skips_draft_heads():
    for text in (CI, DEPLOY):
        jobs = _jobs(text)
        assert jobs and text.count(DRAFT_SKIP) == len(jobs)


def test_the_image_build_runs_only_when_its_inputs_change():
    assert "docker build" not in CI
    assert _triggers(DEPLOY) == ["pull_request", "workflow_dispatch"]
    assert not re.search(r"^\s+push:", DEPLOY, re.MULTILINE)
    assert TYPES in DEPLOY
    for path in ("deploy/**", "pyproject.toml", "autop_runner/setup/**"):
        assert f'- "{path}"' in DEPLOY, path
    assert "docker build -f deploy/Dockerfile" in DEPLOY


def test_compose_validation_prepares_required_env_files(tmp_path, monkeypatch):
    """Exercise CI's preparation against Compose's default env-file paths."""
    step = DEPLOY.split("- name: Compose file validates\n", 1)[1]
    preparation = step.split("run: |\n", 1)[1].split("AUTOP_REPOS_DIR=", 1)[0]
    monkeypatch.setenv("HOME", str(tmp_path))
    subprocess.run(["bash", "-e", "-c", preparation], check=True)

    compose = (ROOT / "deploy" / "compose.yml").read_text()
    paths = re.findall(r"path: \$\{AUTOP_\w+_ENV_FILE:-\$\{HOME\}(/[^}]+)\}", compose)
    assert len(paths) == 2
    for path in paths:
        assert (tmp_path / path.lstrip("/")).read_bytes() == b""
