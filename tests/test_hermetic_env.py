"""The suite's own environment is hermetic (tests/conftest.py scrub).

The runner verifies this repository from inside its agent session, which
exports the live pre-PR guard scope and state directory, the run deadline,
the token socket, and `GIT_CONFIG_*` overrides naming the job's credential
helper. None of that may reach a test or the hook and git children it spawns.
"""

import os
import pathlib
import subprocess
import sys

from autop_runner import gitenv
from autop_runner.credentials.env import STRIPPED

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_KEYS = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "MOONSHOT_API_KEY",
)


def test_no_runner_session_variable_reaches_the_suite():
    leaked = sorted(
        key
        for key in os.environ
        if key.startswith(("AUTOP_", "AUTOPILOT_", "ATC_", "CLAUDE_CODE_"))
        or key in STRIPPED
        or key in PROVIDER_KEYS
        or key == "CLAUDECODE"
    )

    assert leaked == []


def test_no_git_location_or_config_override_reaches_the_suite():
    leaked = sorted(
        key
        for key in os.environ
        if key in gitenv.GIT_LOCATION_KEYS or key.startswith("GIT_CONFIG_")
    )

    assert leaked == []
    assert os.environ["GIT_TERMINAL_PROMPT"] == "0"


def test_scrub_drops_author_and_committer_variables():
    """Spec 027 S2.2: the plane names the identity; the machine's never leaks."""
    assert gitenv.GIT_IDENTITY_PREFIXES == ("GIT_AUTHOR_", "GIT_COMMITTER_")
    env = gitenv.scrub(
        {
            "PATH": "/bin",
            "GIT_AUTHOR_NAME": "Operator",
            "GIT_AUTHOR_EMAIL": "op@home.example",
            "GIT_AUTHOR_DATE": "2001-01-01T00:00:00",
            "GIT_COMMITTER_NAME": "Operator",
            "GIT_COMMITTER_EMAIL": "op@home.example",
            "GIT_EDITOR": "true",
        }
    )
    assert env == {"PATH": "/bin", "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"}


def test_the_scrub_runs_before_any_test_of_an_agent_session(tmp_path):
    """CI exports none of these, so the two checks above pass trivially there;
    a child suite started with an agent session's variables proves the scrub.
    The outer run's own PYTEST_* options must not select or deselect it."""
    session_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")},
        "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": "autop-dev/runner#feat/issue-14",
        "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": str(tmp_path / "guards"),
        "AUTOP_RUN_DEADLINE": "1",
        "AUTOP_RUNNER_TOKEN": "sentinel",
        "AUTOPILOT_STATE": "sentinel",
        "ATC_URL": "sentinel",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_MESSAGING_TOKEN": "sentinel",
        "CLAUDE_CODE_OAUTH_TOKEN": "sentinel",
        "ANTHROPIC_API_KEY": "sentinel",
        "GH_TOKEN": "sentinel",
        "GIT_DIR": str(tmp_path / "elsewhere.git"),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "!false",
        "GIT_TERMINAL_PROMPT": "1",
    }

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-v",
            # Two assertions verify the child's own startup without an xdist pool.
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
            # Keep the child out of the shared numbered-directory cleanup.
            "--basetemp",
            str(tmp_path / "child"),
            f"{__file__}::test_no_runner_session_variable_reaches_the_suite",
            f"{__file__}::test_no_git_location_or_config_override_reaches_the_suite",
        ],
        cwd=REPO_ROOT,
        env=session_env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
