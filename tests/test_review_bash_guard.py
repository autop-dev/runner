"""R048: the read-only reviewer's Bash guard (shop-web#344)."""

import json
import shlex
import subprocess
import sys

import pytest

from autop_runner.executor import runtime_prep
from autop_runner.tools import review_bash_guard as guard

HOME = "/Users/runner"
REPO = "example-shop/shop-web"


@pytest.fixture(autouse=True)
def review_env(monkeypatch):
    monkeypatch.setenv("HOME", HOME)
    monkeypatch.setenv(guard.REPO_ENV, REPO)
    monkeypatch.delenv(guard.READ_REPOS_ENV, raising=False)
    monkeypatch.delenv(guard.SPEC_DIR_ENV, raising=False)


# The two commands that stalled the reviews of shop-web#344, verbatim.
INCIDENT = [
    "gh api 'repos/example-shop/control/contents/specs?ref="
    "49ee125d0e9b169cac7c3c241f22ae1c54be5b4e' -q '.[].name' 2>&1 | grep -i 2050; "
    "ls ~/code 2>/dev/null | head; find ~ -maxdepth 4 -type d "
    "-name '2050-phone-fallback*' 2>/dev/null | head",
    'find ~ -maxdepth 6 -type d -name "2050-phone-fallback*" 2>/dev/null | head',
]


@pytest.mark.parametrize("command", INCIDENT)
def test_the_incident_commands_are_refused(command):
    assert guard.denial(command)


@pytest.mark.parametrize(
    "command",
    [
        "find ~ -name spec.md",
        "find ~/ -name spec.md",
        "find $HOME -type d",
        'find "${HOME}" -type d',
        "find / -name spec.md",
        "find /Users -maxdepth 3",
        "find -L ~ -name x",
        "find . ~ -name x",
        "du -sh ~",
        "ls -laR ~",
        "ls --recursive /",
        "grep -rn FR-001 ~",
        "grep -R spec $HOME",
        "rg FR-001 ~",
        "tree ~",
        "fd spec.md /",
        "find ~otheruser -name x",
        "mdfind 2050-phone-fallback",
        "locate spec.md",
        "timeout 30 find ~ -name x",
        "env LC_ALL=C find ~ -name x",
        "bash -lc 'find ~ -name x | head'",
        "cd /tmp && find ~ -name x",
    ],
)
def test_machine_wide_crawls_are_refused(command):
    reason = guard.denial(command)
    assert reason and "SPEC section" in reason


@pytest.mark.parametrize(
    "command",
    [
        "find . -name '*.ts'",
        "find src tests -type f",
        "find ~/code/shop-web/src -name '*.ts'",
        "ls ~/code",
        "ls -la ~",
        "grep -rn PhoneRestartRequiredError src",
        "grep -i 2050 notes.txt",
        "rg PhoneAuthFlow src",
        "du -sh node_modules",
        "git diff HEAD~1 -- src",
        "cat ~/.gitconfig",
        "npx vitest run tests/identity-us32.test.ts",
    ],
)
def test_bounded_commands_pass(command):
    assert guard.denial(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/example-shop/control/contents/specs",
        "gh api /repos/example-shop/shop-api/pulls/592",
        "gh pr view 592 --repo example-shop/shop-api",
        "gh pr view 592 -R example-shop/shop-api",
        "gh pr view 592 --repo=example-shop/shop-api",
        "gh repo clone example-shop/control",
        "gh repo view https://github.com/example-shop/control",
    ],
)
def test_reads_of_another_repository_are_refused(command):
    reason = guard.denial(command)
    assert reason and REPO in reason


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/example-shop/shop-web/pulls/344/files",
        "gh api repos/example-shop/shop-web/contents/src?ref=73f0194",
        "gh pr view 344 --repo example-shop/shop-web --comments",
        "gh pr view 344 -R github.com/example-shop/shop-web",
        "gh repo view github.com/example-shop/shop-web",
        "gh pr diff 344",
        "gh api graphql -f query=x",
    ],
)
def test_reads_of_the_reviewed_repository_pass(command):
    assert guard.denial(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/org/api/contents/proto",
        "gh repo view --repo org/api",
        "gh repo view org/api",
        "gh pr view 42 -R ORG/API",
        "gh pr view 1 -R github.com/org/api",
        "gh pr view 1 --repo github.com/org/api",
        "gh pr view 1 --repo=github.com/org/api",
        "gh pr view 1 -Rgithub.com/org/api",
        "gh pr view 1 -R GITHUB.COM/ORG/API",
        "gh pr view 1 -R https://github.com/org/api",
        "gh repo view github.com/org/api",
    ],
)
def test_reads_of_a_declared_repository_pass(monkeypatch, command):
    """runner#195: the guard must preserve the broker's declared read scope."""
    monkeypatch.setenv(guard.REPO_ENV, "org/envoy")
    monkeypatch.setenv(guard.READ_REPOS_ENV, " org/api, ")

    assert guard.denial(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/org/other/contents/proto",
        "gh pr view 1 -R github.com/org/other",
        "gh pr view 1 -R ghe.example/org/api",
        "gh pr view 1 --repo=github.com.evil/org/api",
        "gh pr view 1 -Rgithub.com/org/api/extra",
        "gh pr view 1 -R https://ghe.example/org/api",
        "gh repo view github.com/org/other",
        "gh repo view ghe.example/org/api",
    ],
)
def test_reads_of_an_undeclared_repository_still_fail(monkeypatch, command):
    monkeypatch.setenv(guard.REPO_ENV, "org/envoy")
    monkeypatch.setenv(guard.READ_REPOS_ENV, "org/api")

    reason = guard.denial(command)

    assert reason and "undeclared repository" in reason


@pytest.mark.parametrize(
    "launcher",
    [
        "autop-tool-output",
        "/tmp/job/bin/autop-tool-output",
        "CI=true autop-tool-output",
        "env LC_ALL=C autop-tool-output",
        "timeout 30 autop-tool-output",
        "autop-tool-output timeout 30",
        "autop-tool-output bash -lc",
    ],
)
@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("find ~ -name spec.md", True),
        ("gh api repos/example-shop/control/contents/specs", True),
        ("find src -name '*.py'", False),
        ("gh api repos/example-shop/shop-web/pulls/344/files", False),
    ],
)
def test_output_wrapper_preserves_review_boundaries(launcher, command, denied):
    if launcher.endswith("bash -lc"):
        command = shlex.quote(command)
    reason = guard.denial(f"{launcher} {command}")
    if denied:
        assert reason and "SPEC section" in reason
    else:
        assert reason is None


def test_without_a_review_repository_only_crawls_are_refused(monkeypatch):
    monkeypatch.delenv(guard.REPO_ENV)
    assert guard.denial("gh api repos/example-shop/control/contents") is None
    assert guard.denial("find ~ -name x")


def test_the_reason_names_the_staged_spec(monkeypatch):
    monkeypatch.setenv(guard.SPEC_DIR_ENV, "/tmp/autop-review-spec-x/.autop/spec")
    reason = guard.denial("find ~ -name spec.md")
    assert "`/tmp/autop-review-spec-x/.autop/spec`" in reason


@pytest.mark.parametrize("command", ["find ~ -name 'x", "cat <<EOF\nfind ~\nEOF"])
def test_unparsable_or_heredoc_input_fails_open(command):
    assert guard.denial(command) is None


def _hook(payload: str, env: dict) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", "autop_runner.tools.review_bash_guard"],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return json.loads(done.stdout)


def test_hook_denies_with_claude_pre_tool_use_shape(tmp_path):
    env = {"HOME": HOME, guard.REPO_ENV: REPO, "PATH": "/usr/bin:/bin"}
    denied = _hook(json.dumps({"tool_input": {"command": INCIDENT[1]}}), env)
    output = denied["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    assert "home" in output["permissionDecisionReason"]
    assert _hook(json.dumps({"tool_input": {"command": "ls src"}}), env) == {}
    assert _hook("not json", env) == {}


def test_review_settings_add_the_guard_after_verification():
    hooks = json.loads(
        runtime_prep.publish_guard_settings(
            publish=False, verification=True, review=True
        )
    )["hooks"]
    commands = [entry["hooks"][0]["command"] for entry in hooks["PreToolUse"]]
    assert [entry["matcher"] for entry in hooks["PreToolUse"]] == ["Bash", "Bash"]
    assert commands[0].endswith("verification_guard.py")
    assert commands[1].endswith("review_bash_guard.py")
    assert "Stop" not in hooks
    other = json.loads(runtime_prep.publish_guard_settings(verification=True))
    assert "review_bash_guard" not in json.dumps(other)
