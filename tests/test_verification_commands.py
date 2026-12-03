"""Final verification commands keep real output observable (control C17)."""

import io
import json
import pathlib
import shlex

import pytest

from autop_runner.executor import runtime_prep
from autop_runner.tools import tool_output, verification_guard


@pytest.mark.parametrize("background", [True, False])
@pytest.mark.parametrize(
    "assignment",
    [
        "ATC_TEST_DATABASE_URL=postgresql://atc:atc@127.0.0.1:5481/atc_test",
        "ATC_TEST_DATABASE_URL='postgresql://atc:atc@127.0.0.1:5481/atc_test'",
        "env URL=https://example.test/path?name=value",
    ],
)
def test_url_assignment_preserves_foreground_and_background_test_detection(
    monkeypatch, capsys, assignment, background
):
    tool_input = {
        "command": f"{assignment} autop-tool-output .venv/bin/pytest -v",
        "run_in_background": background,
    }
    monkeypatch.setattr(
        verification_guard.sys,
        "stdin",
        io.StringIO(json.dumps({"tool_input": tool_input})),
    )
    verification_guard.main()
    decision = json.loads(capsys.readouterr().out)
    if background:
        assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert decision["hookSpecificOutput"]["permissionDecisionReason"] == (
            verification_guard.BACKGROUND_REASON
        )
    else:
        assert decision == {}


@pytest.mark.parametrize(
    "command",
    [
        ".venv/bin/pytest -q 2>&1 | tail -40",
        "(docker ps || docker run postgres) && sleep 6; .venv/bin/pytest -q | tail -15",
        "pytest -v",
        "python3.13 -u -m pytest -q",
        "python -m unittest discover -s tests -v",
        "npm test",
        "pnpm run test:unit",
        "npx playwright test --reporter=line",
        "autop-tool-output pytest -v | tail -20",
        "autop-tool-output pytest -v > result.log",
        "autop-tool-output pytest -v 2>&1",
        "autop-tool-output pytest -v &",
        "cd repo && autop-tool-output pytest -v",
        "autop-tool-output pytest -v\ngit push",
        "bash -lc 'pytest -q | tail -20'",
        "autop-tool-output sh -c 'pytest -v'",
        "bash -c 'autop-tool-output pytest -v'",
        "env CI=1 uv run pytest -q",
    ],
)
def test_hidden_or_untracked_tests_are_denied_before_execution(command):
    assert verification_guard.denial(command) == verification_guard.REASON


@pytest.mark.parametrize(
    "command",
    [
        "autop-tool-output .venv/bin/pytest -v",
        "ATC_TEST_DATABASE_URL=local autop-tool-output .venv/bin/pytest -q",
        "env CI=true autop-tool-output npm test\n",
        "autop-tool-output python3.13 -m unittest discover -s tests -v",
        "autop-tool-output uv run pytest -v",
        "autop-tool-output pnpm test --reporter=verbose",
        "autop-tool-output npx playwright test --reporter=line",
        "git diff | head -40",
        "rg 'pytest -q' tests",
        "echo 'pytest -q | tail -40'",
        "python -c 'print(\"pytest -q\")'",
        "cat <<'EOF'\npytest -q\nEOF",
        "npm install pytest-helper",
    ],
)
def test_observable_tests_and_inert_test_text_are_allowed(command):
    assert verification_guard.denial(command) is None


def test_hook_returns_actionable_denial_without_echoing_command_secrets(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        verification_guard.sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {"tool_input": {"command": "SECRET=canary pytest -q | tail -40"}}
            )
        ),
    )
    verification_guard.main()
    output = capsys.readouterr().out
    decision = json.loads(output)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert "autop-tool-output" in decision["permissionDecisionReason"]
    assert "canary" not in output


@pytest.mark.parametrize("payload", ["null", "[]", "{", '{"tool_input": null}'])
def test_unrecognized_hook_input_does_not_block_unrelated_tools(
    monkeypatch, capsys, payload
):
    monkeypatch.setattr(verification_guard.sys, "stdin", io.StringIO(payload))
    verification_guard.main()
    assert json.loads(capsys.readouterr().out) == {}


def _hook(monkeypatch, capsys, payload) -> tuple[dict, str]:
    """Run the PreToolUse hook on one payload; return (decision, raw output)."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(verification_guard.sys, "stdin", io.StringIO(raw))
    verification_guard.main()
    output = capsys.readouterr().out
    return json.loads(output), output


# The incident's request (job b7446aa0): a valid wrapped full suite detached
# by the Bash tool's structured flag rather than by any shell syntax.
OBSERVED_BACKGROUND_SUITE = "autop-tool-output .venv/bin/pytest -v"

SUPPORTED_FOREGROUND_COMMANDS = [
    OBSERVED_BACKGROUND_SUITE,
    "ATC_TEST_DATABASE_URL=local autop-tool-output .venv/bin/pytest -q",
    "env CI=true autop-tool-output npm test\n",
    "command autop-tool-output py.test tests",
    "exec autop-tool-output python3.13 -m pytest -q",
    "autop-tool-output python3.13 -m unittest discover -s tests -v",
    "autop-tool-output uv run pytest -v",
    "autop-tool-output poetry run pytest -v",
    "autop-tool-output pnpm test --reporter=verbose",
    "autop-tool-output yarn test:unit",
    "autop-tool-output npx playwright test --reporter=line",
    "autop-tool-output npx vitest run --reporter=verbose",
    "autop-tool-output jest --verbose",
    "autop-tool-output cargo test",
    "autop-tool-output go test -v ./...",
    "autop-tool-output dotnet test",
]


@pytest.mark.parametrize(
    "command",
    [
        *SUPPORTED_FOREGROUND_COMMANDS,
        # An unwrapped or nested test is refused with the foreground guidance
        # too when it also asks to detach.
        "pytest -v",
        "bash -c 'autop-tool-output pytest -v'",
        "autop-tool-output pytest -v &",
    ],
)
def test_explicit_background_verification_is_denied_before_launch(
    monkeypatch, capsys, command
):
    decision, _ = _hook(
        monkeypatch,
        capsys,
        {"tool_input": {"command": command, "run_in_background": True}},
    )
    assert decision == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": verification_guard.BACKGROUND_REASON,
        }
    }
    reason = verification_guard.BACKGROUND_REASON
    assert "foreground" in reason and "autop-tool-output" in reason
    assert "run_in_background" in reason
    # One refusal also carries the command-text rules, so the agent reaches an
    # admitted command without a second denial.
    assert "without a pipeline, redirection" in reason


@pytest.mark.parametrize("flag", ["absent", False])
@pytest.mark.parametrize("command", SUPPORTED_FOREGROUND_COMMANDS)
def test_foreground_flags_preserve_supported_commands(
    monkeypatch, capsys, command, flag
):
    tool_input = {"command": command}
    if flag != "absent":
        tool_input["run_in_background"] = flag
    assert _hook(monkeypatch, capsys, {"tool_input": tool_input})[0] == {}
    assert verification_guard.denial(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "autop-tool-output pytest -v | tail -20",
        "autop-tool-output pytest -v > result.log",
        "cd repo && autop-tool-output pytest -v",
        "autop-tool-output pytest -v &",
        "bash -c 'autop-tool-output pytest -v'",
    ],
)
def test_foreground_flag_keeps_the_command_text_guards(monkeypatch, capsys, command):
    tool_input = {"command": command, "run_in_background": False}
    decision, _ = _hook(monkeypatch, capsys, {"tool_input": tool_input})
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == verification_guard.REASON


@pytest.mark.parametrize(
    "payload",
    [
        # Unrelated background work keeps its current policy.
        {"tool_input": {"command": "npm run dev", "run_in_background": True}},
        {"tool_input": {"command": "sleep 30", "run_in_background": True}},
        {"tool_input": {"command": "docker compose up db", "run_in_background": True}},
        # Inert text that mentions tests is not a test invocation.
        {"tool_input": {"command": "rg 'pytest -q' tests", "run_in_background": True}},
        {
            "tool_input": {
                "command": "echo 'autop-tool-output pytest -v'",
                "run_in_background": True,
            }
        },
        {
            "tool_input": {
                "command": "cat <<'EOF'\npytest -q\nEOF",
                "run_in_background": True,
            }
        },
        {
            "tool_input": {
                "command": "npm install pytest-helper",
                "run_in_background": True,
            }
        },
        # Uncertain input keeps failing open.
        {"tool_input": {"run_in_background": True}},
        {"tool_input": {"command": 5, "run_in_background": True}},
        {"tool_input": {"command": "pytest -v '", "run_in_background": True}},
        {
            "tool_input": {
                "command": OBSERVED_BACKGROUND_SUITE,
                "run_in_background": "true",
            }
        },
        {"tool_input": [OBSERVED_BACKGROUND_SUITE], "run_in_background": True},
        '{"tool_input": {"command": "pytest -v", "run_in_background": true}',
        "null",
    ],
)
def test_background_flag_preserves_unrelated_and_uncertain_input(
    monkeypatch, capsys, payload
):
    assert _hook(monkeypatch, capsys, payload)[0] == {}


def test_background_denial_does_not_echo_command_canary(monkeypatch, capsys):
    canary = "ghp_" + "c" * 36
    command = f"AUTOP_CANARY_TOKEN={canary} autop-tool-output .venv/bin/pytest -v"
    decision, output = _hook(
        monkeypatch,
        capsys,
        {"tool_input": {"command": command, "run_in_background": True}},
    )
    hook = decision["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny"
    assert hook["permissionDecisionReason"] == verification_guard.BACKGROUND_REASON
    assert "foreground" in hook["permissionDecisionReason"]
    assert "autop-tool-output" in hook["permissionDecisionReason"]
    assert canary not in output
    assert "AUTOP_CANARY_TOKEN" not in output
    assert ".venv/bin/pytest -v" not in output


def test_review_only_runs_get_the_verification_hook_without_publication_hooks():
    settings = json.loads(
        runtime_prep.publish_guard_settings(publish=False, verification=True)
    )
    assert "Stop" not in settings["hooks"]
    hook = settings["hooks"]["PreToolUse"][0]
    assert hook["matcher"] == "Bash"
    argv = shlex.split(hook["hooks"][0]["command"])
    assert pathlib.Path(argv[1]).is_file()
    assert argv[1].endswith("tools/verification_guard.py")


@pytest.mark.parametrize(
    "command,expected",
    [
        (["pytest", "-q"], ["pytest", "-q", "--verbosity=1"]),
        (
            [".venv/bin/pytest", "-qq", "tests"],
            [".venv/bin/pytest", "-qq", "tests", "--verbosity=1"],
        ),
        (
            ["python3.13", "-u", "-m", "pytest", "-q"],
            ["python3.13", "-u", "-m", "pytest", "-q", "--verbosity=1"],
        ),
        (["pytest", "--", "-q"], ["pytest", "--verbosity=1", "--", "-q"]),
        (["npm", "test"], ["npm", "test"]),
        (["python", "script.py"], ["python", "script.py"]),
    ],
)
def test_pytest_reports_each_case_without_changing_test_selection(command, expected):
    assert tool_output.progress_command(command) == expected


@pytest.mark.parametrize(
    "lines,status",
    [
        ([b"test_first PASSED\n", b"test_second FAILED\n"], 1),
        # Summary words are never completion authority: the exit status is.
        ([b"test_first PASSED\n", b"== 2 passed in 0.1s ==\n"], 1),
        ([b"test_error_path PASSED\n", b"FAILED (expected) error text\n"], 0),
        ([b"collecting\n", b"no summary line\n"], 3),
    ],
)
def test_test_output_updates_marker_before_completion_and_preserves_failure(
    tmp_path, monkeypatch, capsys, lines, status
):
    command = [".venv/bin/pytest", "-q", "tests/test_feature.py"]
    marker = tool_output.progress_path(tmp_path, command)
    captured = {}
    chunks = iter([*lines, b""])

    class Stdout:
        def read1(self, _size):
            # The second read occurs while the command is still running.
            if captured.get("read"):
                assert marker.read_text().endswith(f":{captured['read']}")
            # The bounded external result is printed only on completion.
            assert capsys.readouterr().out == ""
            chunk = next(chunks)
            captured["read"] = captured.get("read", 0) + len(chunk)
            return chunk

    class Process:
        stdout = Stdout()

        def wait(self):
            return status

    def popen(argv, **kwargs):
        captured.update(argv=argv, env=kwargs["env"])
        return Process()

    monkeypatch.setattr(tool_output.subprocess, "Popen", popen)
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("PYTHONUNBUFFERED", "0")
    assert tool_output.main(command) == status
    assert lines[-1].decode() in capsys.readouterr().out
    assert captured["argv"] == [*command, "--verbosity=1"]
    assert captured["env"]["PYTHONUNBUFFERED"] == "1"
    assert marker.exists()  # keyed by original command, as seen by the runtime


@pytest.mark.parametrize("command,admitted", [("cat file", True), ("pytest -q", False)])
def test_hook_records_execution_only_for_admitted_tools(
    monkeypatch, capsys, tmp_path, command, admitted
):
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path))
    tool_id = "tool/../../opaque"
    _hook(
        monkeypatch,
        capsys,
        {"tool_use_id": tool_id, "tool_input": {"command": command}},
    )
    path = verification_guard.launch_path(tmp_path, tool_id)
    assert path.parent == tmp_path
    assert path.exists() is admitted


def test_unwritable_execution_evidence_refuses_launch(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AUTOP_TOOL_OUTPUT_DIR", str(tmp_path / "absent"))
    decision, _ = _hook(
        monkeypatch, capsys, {"tool_use_id": "a", "tool_input": {"command": "cat file"}}
    )
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
