import stat
import subprocess

import pytest

from autop_runner.setup import agentenv


def test_inspect_reports_variable_names_and_never_values(tmp_path):
    path = tmp_path / "agent.env"
    path.write_text(
        "# mine\nCLAUDE_CODE_OAUTH_TOKEN=sk-ant-secret\nOPENAI_API_KEY=sk-oai\n"
    )
    path.chmod(0o600)
    found = agentenv.inspect(path)
    assert found is not None
    assert found.variables == ("CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY")
    assert found.usable is True
    assert "secret" not in repr(found)


def test_inspect_refuses_a_group_or_world_readable_file(tmp_path):
    path = tmp_path / "agent.env"
    path.write_text("ANTHROPIC_API_KEY=x\n")
    path.chmod(0o644)
    found = agentenv.inspect(path)
    assert found is not None and found.usable is False
    assert "600" in found.problem


def test_inspect_is_none_when_there_is_no_file(tmp_path):
    assert agentenv.inspect(tmp_path / "nope.env") is None


OAUTH = "sk-ant-oat01-" + "a" * 90


def test_inspect_accepts_a_file_without_variables(tmp_path):
    """A Codex-only login lives in Codex's home: the env file may be empty."""
    path = tmp_path / "agent.env"
    agentenv.ensure(path)
    found = agentenv.inspect(path)
    assert found is not None and found.usable and found.variables == ()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_ensure_never_touches_an_existing_file(tmp_path):
    path = tmp_path / "agent.env"
    path.write_text("ANTHROPIC_API_KEY=keep\n")
    agentenv.ensure(path)
    assert path.read_text() == "ANTHROPIC_API_KEY=keep\n"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("", "nothing was pasted"),
        ('"' + OAUTH + '"', "without quotes"),
        # What 0.1.2 stored: the tail of `claude setup-token`'s screen.
        ("\x1b[?25h\x1b[?1049l\x1b[0m" + "x" * 20, "control characters"),
        ("sk-ant-oat01-abc def" + "a" * 20, "control characters"),
        ("sk-ant-api03-" + "a" * 90, "starts with sk-ant-oat"),
        ("sk-ant-oat01-a", "too short"),
    ],
)
def test_problem_refuses_a_value_of_the_wrong_shape_without_quoting_it(value, reason):
    found = agentenv.problem("CLAUDE_CODE_OAUTH_TOKEN", value)
    assert found is not None and reason in found
    if value:
        assert value not in found


def test_problem_accepts_each_providers_shape():
    assert agentenv.problem("CLAUDE_CODE_OAUTH_TOKEN", OAUTH) is None
    assert agentenv.problem("ANTHROPIC_API_KEY", "sk-ant-api03-" + "b" * 80) is None
    assert agentenv.problem("OPENAI_API_KEY", "sk-proj-" + "c" * 60) is None
    assert agentenv.problem("GEMINI_API_KEY", "AIza" + "d" * 35) is None


def test_set_variable_replaces_one_login_and_keeps_every_other_line(tmp_path):
    path = tmp_path / "agent.env"
    path.write_text(
        "# mine\nANTHROPIC_API_KEY=sk-ant-api-old\nGEMINI_API_KEY=AIza-keep\n"
    )
    path.chmod(0o600)
    previous = agentenv.set_variable(
        path,
        "CLAUDE_CODE_OAUTH_TOKEN",
        OAUTH,
        drop=("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
    )
    # Claude Code prefers the API key: switching to the token must remove it.
    assert path.read_text() == (
        f"# mine\nGEMINI_API_KEY=AIza-keep\nCLAUDE_CODE_OAUTH_TOKEN={OAUTH}\n"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    agentenv.restore(path, previous)
    assert path.read_text() == previous


def test_set_variable_refuses_a_bad_value_before_touching_the_file(tmp_path):
    path = tmp_path / "agent.env"
    path.write_text("CLAUDE_CODE_OAUTH_TOKEN=working\n")
    with pytest.raises(agentenv.LoginFailed, match="not a usable") as caught:
        agentenv.set_variable(path, "CLAUDE_CODE_OAUTH_TOKEN", "\x1b[0mjunk")
    assert "junk" not in str(caught.value)
    assert path.read_text() == "CLAUDE_CODE_OAUTH_TOKEN=working\n"


def test_set_variable_on_a_new_file_and_its_restore_removes_it(tmp_path):
    path = tmp_path / "config" / "agent.env"
    previous = agentenv.set_variable(path, "GEMINI_API_KEY", "AIza" + "e" * 35)
    assert previous is None
    assert path.read_text().startswith("# Agent login")
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    agentenv.restore(path, previous)
    assert not path.exists()


def test_run_interactive_shows_the_screen_and_never_captures_it():
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0)

    agentenv.run_interactive(["claude", "setup-token"], run=fake_run, stdin=None)
    assert seen["argv"] == ["claude", "setup-token"]
    assert "capture_output" not in seen and "stdout" not in seen


def test_run_interactive_raises_when_the_cli_fails():
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1)

    with pytest.raises(agentenv.LoginFailed, match="exited 1"):
        agentenv.run_interactive(["claude", "setup-token"], run=fake_run)


def test_streamed_login_closes_output_when_the_process_cannot_start():
    streams = []

    def fake_run(argv, **kwargs):
        streams.extend([kwargs["stdout"], kwargs["stderr"]])
        raise FileNotFoundError("docker not found")

    with pytest.raises(agentenv.LoginFailed, match="docker not found"):
        agentenv.run_interactive(
            ["docker", "compose", "run"], run=fake_run, output=lambda text: None
        )
    assert all(stream.closed for stream in streams)
