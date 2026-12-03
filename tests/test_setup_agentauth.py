import io
import json
import os
import pty
import subprocess
import threading

import pytest

from autop_runner import cli
from autop_runner.setup import agentauth, agentenv
from autop_runner.setup.layout import compose_yaml, layout
from autop_runner.setup.prompts import Abort, Prompter

DIGEST = "ghcr.io/autop-dev/runner@sha256:" + "c" * 64
OAUTH = "sk-ant-oat01-" + "a" * 90
API_KEY = "sk-ant-api03-" + "b" * 90
OPENAI = "sk-proj-" + "c" * 60
GEMINI = "AIza" + "d" * 35
OK = json.dumps({"type": "result", "is_error": False, "result": "ok"})
REFUSED = json.dumps(
    {
        "type": "result",
        "is_error": True,
        "result": "API Error: 400 status code (no body)",
    }
)


def done(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class Docker:
    """Records every docker call; the login checks answer from `checks`."""

    def __init__(self, *checks):
        self.calls = []
        self.checks = list(checks)

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if "--entrypoint" in argv:
            args = argv[argv.index("runner") + 1 :]
            if args[:1] in (["-p"], ["exec"]):
                return self.checks.pop(0)
        return done()

    def argvs(self):
        return [argv for argv, _ in self.calls]


def installed(tmp_path, runtimes=("claude",), codex_mount=True, runner_uid=501):
    spot = layout("container", home=tmp_path / "autop")
    spot.state.mkdir(parents=True)
    spot.host_state.mkdir(parents=True)
    agent_env = tmp_path / "config" / "agent.env"
    text = compose_yaml(
        spot,
        image_ref=DIGEST,
        repos_dir=tmp_path / "repos",
        uid=runner_uid,
        gid=20,
        agent_env=agent_env,
    )
    if not codex_mount:
        text = "\n".join(
            line for line in text.splitlines() if agentauth.CODEX_TARGET not in line
        )
    spot.compose.write_text(text)
    spot.config.write_text(json.dumps({"runtimes": list(runtimes)}))
    agentenv.ensure(agent_env)
    return spot, agent_env


def asker(*lines):
    reader = io.StringIO("".join(f"{line}\n" for line in lines))
    return Prompter(interactive=True, reader=reader, writer=io.StringIO())


def said(ask):
    return ask.writer.getvalue()


# ── the check ────────────────────────────────────────────────────────────────


def test_check_is_one_call_through_the_installed_container(tmp_path):
    spot, _ = installed(tmp_path)
    docker = Docker(done(OK))
    assert agentauth.check(spot, "claude", run=docker) == agentauth.Check(
        "claude", True
    )
    [(argv, kwargs)] = docker.calls
    assert argv[:4] == ["docker", "compose", "-f", str(spot.compose)]
    assert argv[4:18] == [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--user",
        "1001:20",
        "--env",
        "AUTOP_RUNNER_TOKEN=",
        "--env",
        "AUTOP_URL=",
        "--entrypoint",
        "claude",
        "runner",
        "-p",
    ]
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["timeout"] == agentauth.CHECK_TIMEOUT


def test_provider_commands_use_the_migrated_non_colliding_account(tmp_path):
    spot, _ = installed(tmp_path, runner_uid=1001)
    argv = agentauth.container.agent_argv(spot, "codex", "login", tty=True)
    assert argv[argv.index("--user") + 1] == "1002:20"


def test_a_refused_claude_call_is_reported_in_claudes_own_words(tmp_path):
    spot, _ = installed(tmp_path)
    result = agentauth.check(spot, "claude", run=Docker(done(REFUSED, code=1)))
    assert not result.ok
    assert result.detail == "API Error: 400 status code (no body)"


def test_an_is_error_result_fails_even_with_exit_zero(tmp_path):
    spot, _ = installed(tmp_path)
    assert not agentauth.check(spot, "claude", run=Docker(done(REFUSED))).ok


def test_a_failure_line_never_carries_a_credential(tmp_path):
    spot, _ = installed(tmp_path)
    failed = done(stderr=f"Incorrect API key provided: {OPENAI}\n", code=1)
    result = agentauth.check(spot, "codex", run=Docker(failed))
    assert OPENAI not in result.detail
    assert "[redacted]" in result.detail


def test_a_check_that_hangs_is_a_failure(tmp_path):
    spot, _ = installed(tmp_path)

    def hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    result = agentauth.check(spot, "gemini", run=hangs)
    assert not result.ok and "no answer" in result.detail


# ── claude and gemini: the env file ──────────────────────────────────────────


def test_claude_subscription_shows_setup_token_and_reads_the_paste(tmp_path):
    spot, agent_env = installed(tmp_path)
    docker = Docker(done(OK))
    # "" picks the default method (subscription); the next line answers the
    # "Run `claude setup-token` now?" confirm with the default, yes.
    ask = asker("", "", OAUTH)
    outcome = agentauth.authorize(
        "claude", None, spot, agent_env, ask, run=docker, host_claude=lambda: False
    )
    assert outcome.check.ok and outcome.env_changed
    setup_token, _probe = docker.argvs()
    # The image's CLI on the terminal: a tty, no `-T`, never captured.
    assert setup_token[-4:] == ["--entrypoint", "claude", "runner", "setup-token"]
    assert "-T" not in setup_token
    assert "capture_output" not in docker.calls[0][1]
    assert f"CLAUDE_CODE_OAUTH_TOKEN={OAUTH}" in agent_env.read_text()
    assert OAUTH not in said(ask)
    assert all(OAUTH not in " ".join(argv) for argv in docker.argvs())


def test_the_hosts_claude_runs_setup_token_when_there_is_one(tmp_path):
    spot, agent_env = installed(tmp_path)
    docker = Docker(done(OK))
    agentauth.authorize(
        "claude",
        "subscription",
        spot,
        agent_env,
        asker("", OAUTH),
        run=docker,
        host_claude=lambda: True,
    )
    assert docker.argvs()[0] == ["claude", "setup-token"]


def test_setup_token_reads_the_terminal_by_device_name_not_the_reader(tmp_path):
    """The reader is `/dev/tty`, which kqueue refuses on macOS; Claude Code
    (Bun) exited 1 with `EINVAL: invalid argument, kqueue` before it showed
    the sign-in link (0.1.5). The child gets the terminal device itself."""
    spot, agent_env = installed(tmp_path)
    master, slave = pty.openpty()
    try:
        ask = asker("", OAUTH)
        ask.terminal = os.ttyname(slave)
        docker = Docker(done(OK))
        agentauth.authorize(
            "claude",
            "subscription",
            spot,
            agent_env,
            ask,
            run=docker,
            host_claude=lambda: True,
        )
        _argv, kwargs = docker.calls[0]
        assert kwargs["stdin"] is not ask.reader
        assert kwargs["stdin"].name == os.ttyname(slave)
        assert kwargs["stdin"].closed
        # The paste that follows still comes from the prompter's reader.
        assert f"CLAUDE_CODE_OAUTH_TOKEN={OAUTH}" in agent_env.read_text()
    finally:
        os.close(slave)
        os.close(master)


def test_a_paste_of_the_wrong_shape_is_refused_and_asked_again(tmp_path):
    spot, agent_env = installed(tmp_path)
    junk = "\x1b[?25h\x1b[0m" + "x" * 30
    ask = asker("n", junk, f'"{OAUTH}"', OAUTH)
    outcome = agentauth.authorize(
        "claude", "subscription", spot, agent_env, ask, run=Docker(done(OK))
    )
    assert outcome.check.ok
    out = said(ask)
    assert out.count("That is not a usable") == 2
    assert junk not in out and OAUTH not in out


def test_three_bad_pastes_change_nothing(tmp_path):
    spot, agent_env = installed(tmp_path)
    before = agent_env.read_text()
    with pytest.raises(agentenv.LoginFailed, match="after 3 tries"):
        agentauth.authorize(
            "claude",
            "api-key",
            spot,
            agent_env,
            asker("bad", "bad", "bad"),
            run=Docker(),
        )
    assert agent_env.read_text() == before


def test_a_login_that_fails_its_check_puts_the_previous_one_back(tmp_path):
    spot, agent_env = installed(tmp_path)
    agentenv.set_variable(agent_env, "CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    before = agent_env.read_text()
    outcome = agentauth.authorize(
        "claude",
        "api-key",
        spot,
        agent_env,
        asker(API_KEY),
        run=Docker(done(REFUSED, code=1)),
    )
    assert not outcome.check.ok and not outcome.env_changed
    assert agent_env.read_text() == before


def test_an_api_key_replaces_the_subscription_token(tmp_path):
    spot, agent_env = installed(tmp_path)
    agentenv.set_variable(agent_env, "CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    agentauth.authorize(
        "claude", "api-key", spot, agent_env, asker(API_KEY), run=Docker(done(OK))
    )
    text = agent_env.read_text()
    assert f"ANTHROPIC_API_KEY={API_KEY}" in text
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in text


def test_gemini_signs_in_with_its_key_and_keeps_claudes(tmp_path):
    spot, agent_env = installed(tmp_path)
    agentenv.set_variable(agent_env, "CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    docker = Docker(done("ok\n"))
    outcome = agentauth.authorize(
        "gemini", None, spot, agent_env, asker(GEMINI), run=docker
    )
    assert outcome.check.ok
    text = agent_env.read_text()
    assert f"GEMINI_API_KEY={GEMINI}" in text and OAUTH in text
    assert docker.argvs()[0][-4:] == ["gemini", "runner", "-p", agentauth.PROMPT]


def test_an_unknown_method_is_refused(tmp_path):
    with pytest.raises(Abort, match="api-key, not subscription"):
        agentauth.choose_method("gemini", "subscription", asker())


# ── codex: its own home ──────────────────────────────────────────────────────


def test_codex_device_sign_in_runs_on_the_terminal_into_the_mounted_home(tmp_path):
    spot, agent_env = installed(tmp_path)
    before = agent_env.read_text()
    docker = Docker(done("ok\n"))
    outcome = agentauth.authorize(
        "codex", "subscription", spot, agent_env, asker(), run=docker
    )
    assert outcome.check.ok and not outcome.env_changed
    login, probe = docker.argvs()
    assert login[-4:] == ["codex", "runner", "login", "--device-auth"]
    assert "-T" not in login
    assert probe[probe.index("runner") + 1 :][:2] == ["exec", "--skip-git-repo-check"]
    assert agent_env.read_text() == before
    assert (spot.codex_home).is_dir()
    assert agentauth.CODEX_TARGET in spot.compose.read_text()


def test_codex_api_key_goes_to_codex_login_on_stdin_only(tmp_path):
    spot, agent_env = installed(tmp_path)
    docker = Docker(done("ok\n"))
    agentauth.authorize("codex", "api-key", spot, agent_env, asker(OPENAI), run=docker)
    (login, kwargs), _ = docker.calls
    assert login[-2:] == ["login", "--with-api-key"] and "-T" in login
    assert kwargs["input"] == f"{OPENAI}\n"
    assert all(OPENAI not in " ".join(argv) for argv in docker.argvs())
    assert OPENAI not in agent_env.read_text()


def test_a_failed_codex_login_puts_the_previous_one_back(tmp_path):
    spot, agent_env = installed(tmp_path)
    spot.codex_home.mkdir()
    (spot.codex_home / "auth.json").write_text("previous")

    def login_overwrites(argv, **kwargs):
        if "login" in argv:
            (spot.codex_home / "auth.json").write_text("new")
            return done()
        return done(stderr="401 Unauthorized", code=1)

    outcome = agentauth.authorize(
        "codex", "subscription", spot, agent_env, asker(), run=login_overwrites
    )
    assert not outcome.check.ok
    assert (spot.codex_home / "auth.json").read_text() == "previous"
    assert not (spot.codex_home / "auth.json.autop-previous").exists()


def test_a_codex_sign_in_needs_the_mount_an_older_install_lacks(tmp_path):
    spot, agent_env = installed(tmp_path, codex_mount=False)
    docker = Docker()
    with pytest.raises(agentenv.LoginFailed, match="autop runner setup"):
        agentauth.authorize(
            "codex", "subscription", spot, agent_env, asker(), run=docker
        )
    assert docker.calls == []


# ── autop agent ──────────────────────────────────────────────────────────────


def parse(*argv):
    return cli._parser().parse_args(["agent", *argv])


def test_agent_auth_without_an_install_points_at_setup(tmp_path):
    ask = asker()
    args = parse("auth", "claude", "--home", str(tmp_path / "none"))
    assert agentauth.main(args, run=Docker(), ask=ask) == 1
    assert "autop runner setup" in said(ask)


def test_agent_auth_restarts_the_runner_on_a_new_container(tmp_path):
    installed(tmp_path)
    docker = Docker(done(OK))
    ask = asker(API_KEY, "")
    args = parse(
        "auth", "claude", "--method", "api-key", "--home", str(tmp_path / "autop")
    )
    assert agentauth.main(args, run=docker, ask=ask) == 0
    assert docker.argvs()[-1][-3:] == ["up", "-d", "--force-recreate"]
    out = said(ask)
    assert "✓ claude: the login answers" in out
    assert "finishes its current job first" in out


def test_agent_auth_no_restart_prints_the_command_instead(tmp_path):
    installed(tmp_path)
    docker = Docker(done(OK))
    ask = asker(API_KEY)
    args = parse(
        "auth",
        "claude",
        "--method",
        "api-key",
        "--no-restart",
        "--home",
        str(tmp_path / "autop"),
    )
    assert agentauth.main(args, run=docker, ask=ask) == 0
    assert not any("up" in argv for argv in docker.argvs())
    assert "up -d --force-recreate" in said(ask)


def test_agent_auth_reports_a_failed_check_and_keeps_the_old_login(tmp_path):
    _, agent_env = installed(tmp_path)
    before = agent_env.read_text()
    ask = asker(API_KEY)
    args = parse(
        "auth", "claude", "--method", "api-key", "--home", str(tmp_path / "autop")
    )
    assert agentauth.main(args, run=Docker(done(REFUSED, code=1)), ask=ask) == 1
    out = said(ask)
    assert "✗ claude: API Error: 400" in out
    assert "previous login was kept" in out
    assert agent_env.read_text() == before


def test_agent_status_names_logins_and_checks_each_offered_runtime(tmp_path):
    _spot, agent_env = installed(tmp_path, runtimes=("claude", "codex"))
    agentenv.set_variable(agent_env, "CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    ask = asker()
    docker = Docker(done(OK), done(stderr="Not logged in", code=1))
    args = parse("status", "--home", str(tmp_path / "autop"))
    assert agentauth.main(args, run=docker, ask=ask) == 1
    out = said(ask)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in out and OAUTH not in out
    assert "codex home" in out and "no login" in out
    assert "✓ claude" in out
    assert "✗ codex: Not logged in" in out
    assert "fix: autop agent auth codex" in out


def test_successful_codex_device_sign_in_does_not_print_the_refusal_hint(tmp_path):
    spot, agent_env = installed(tmp_path)
    ask = asker()
    agentauth.authorize(
        "codex", "subscription", spot, agent_env, ask, run=Docker(done("ok\n"))
    )
    assert "one-time code" in said(ask)
    assert "Settings → Security and login" not in said(ask)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("refusal", agentauth.DEVICE_CODE_REFUSALS)
def test_a_refused_device_code_says_where_to_allow_it(tmp_path, stream, refusal):
    spot, agent_env = installed(tmp_path)
    spot.codex_home.mkdir()
    (spot.codex_home / "auth.json").write_text("previous")
    ask = asker()
    displayed = threading.Event()

    class Terminal(io.StringIO):
        def write(self, text):
            result = super().write(text)
            if refusal[:10] in self.getvalue():
                displayed.set()
            return result

    ask.writer = Terminal()

    def refused(argv, **kwargs):
        assert kwargs["stdin"] is ask.reader
        assert "-T" not in argv
        fd = kwargs[stream].fileno()
        os.write(fd, refusal[:10].encode())
        assert displayed.wait(5), "login output must reach the terminal before exit"
        os.write(fd, f"{refusal[10:]} for this account\n".encode())
        # Redirected subprocess output is delivered through the file
        # descriptors, never returned as CompletedProcess.stderr/stdout.
        return subprocess.CompletedProcess(argv, 1)

    with pytest.raises(agentenv.LoginFailed) as caught:
        agentauth.authorize("codex", "subscription", spot, agent_env, ask, run=refused)
    message = str(caught.value)
    assert "Security and login" in message and "--method api-key" in message
    ask.say(message)
    assert said(ask).index(refusal) < said(ask).index("Security and login")
    assert (spot.codex_home / "auth.json").read_text() == "previous"
    assert not (spot.codex_home / "auth.json.autop-previous").exists()


def test_a_non_device_codex_failure_keeps_the_error_without_the_hint(tmp_path):
    spot, agent_env = installed(tmp_path)
    ask = asker()

    def refused(argv, **kwargs):
        os.write(
            kwargs["stderr"].fileno(),
            b"Permission denied: /home/autop/.codex/config.toml\n",
        )
        return subprocess.CompletedProcess(argv, 1)

    with pytest.raises(agentenv.LoginFailed) as caught:
        agentauth.authorize("codex", "subscription", spot, agent_env, ask, run=refused)
    message = str(caught.value)
    ask.say(message)
    assert said(ask).index("Permission denied") < said(ask).index("exited 1")
    assert "Security and login" not in said(ask)
    assert not (spot.codex_home / "auth.json").exists()


@pytest.mark.parametrize("command", ["auth", "status"])
def test_direct_host_agent_commands_ignore_a_stale_container(
    command, tmp_path, monkeypatch
):
    installed(tmp_path)
    monkeypatch.setenv("AUTOP_EXECUTION", "direct-host")
    ask = asker()
    extra = ("codex",) if command == "auth" else ()
    args = parse(command, *extra)
    docker = Docker()

    assert agentauth.main(args, run=docker, ask=ask) == 0
    assert docker.calls == []
    assert "shared agent CLI accounts" in said(ask)
    assert "codex login" in said(ask)
