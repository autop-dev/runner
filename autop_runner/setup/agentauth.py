"""`autop agent auth|status`: sign the runner's agent CLIs in, and prove it.

A login is only as good as the call it makes. Runner 0.1.2 started jobs with a
`CLAUDE_CODE_OAUTH_TOKEN` that was terminal control codes, and every job ended
in `API Error: 400` with the setup reporting success. Every login made here
is checked with one tiny call through the installed container (R009): the
runner's image, env file and mounts, so what passes here is what jobs get.
Installation no longer invokes this check (C65); the worker reports provider
availability independently of setup.

Where each provider's login lives:

* **claude** — `CLAUDE_CODE_OAUTH_TOKEN` (a subscription token from
  `claude setup-token`, pasted) or `ANTHROPIC_API_KEY`, in the agent env file
  Docker reads (`agentenv`). Choosing one removes the other: Claude Code
  prefers the API key whenever both are set.
* **codex** — Codex's own home, bind-mounted writable at `~/.codex`:
  `codex login --device-auth` (a ChatGPT plan; it refreshes by rewriting the
  file) or `codex login --with-api-key` (the key on stdin). Codex keeps the
  login; nothing goes in the env file.
* **gemini** — `GEMINI_API_KEY` in the env file.

The runner process still never reads any of it (D34): values pass from the
operator's hidden prompt to the file or to the CLI's stdin, and the check's
output is reduced to one redacted line.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable

from autop_runner.executor.provider_auth import (
    SECRETISH,  # noqa: F401 — re-exported: `agentauth.SECRETISH` stays
    TIMEOUT_SECONDS,
    claude_error_result,
    redacted_line,
)
from autop_runner.setup import EXIT_CONFIG, EXIT_OK, agentenv, container
from autop_runner.setup.layout import Spot, layout, make_private
from autop_runner.setup.progress import Step
from autop_runner.setup.prompts import Abort, Prompter

PROMPT = "Reply with the single word ok."
CHECK_TIMEOUT = TIMEOUT_SECONDS  # 180 s, one constant with the worker's probe
# The probe each provider answers; argv only, nothing secret.
PROBES: dict[str, tuple[str, ...]] = {
    "claude": (
        "claude",
        "-p",
        PROMPT,
        "--model",
        "haiku",
        "--max-turns",
        "1",
        "--output-format",
        "json",
    ),
    "codex": (
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--sandbox",
        "read-only",
        PROMPT,
    ),
    "gemini": ("gemini", "-p", PROMPT),
}
PROVIDERS = tuple(PROBES)
# A provider's login variables in the env file: a new one replaces the others.
GROUPS = {
    "claude": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"),
    "codex": (),
    "gemini": ("GEMINI_API_KEY",),
}
CODEX_TARGET = "/home/autop/.codex"
# ChatGPT refuses `codex login --device-auth` until the account allows device
# codes, and its refusal does not say where the switch is.
DEVICE_CODE_SETTING = (
    "In ChatGPT, open chatgpt.com → Settings → Security and login (the last "
    "section) and turn on “Enable device code sign-in for Codex, Excel, "
    "PowerPoint, and Word”. In a Business or Enterprise workspace an admin may "
    "have to allow it."
)
DEVICE_CODE_REFUSALS = (
    "device code authorization is not enabled",
    "device code sign-in is not enabled",
    "device authorization is disabled",
)
DIRECT_HOST_LOGINS = {
    "claude": "`claude` then `/login`",
    "codex": "`codex login`",
    "gemini": "`gemini` and follow its login prompt",
}


@dataclasses.dataclass(frozen=True)
class Method:
    provider: str
    key: str
    label: str
    # The env-file variable it fills; None when the CLI keeps its own login.
    variable: str | None = None
    # The shape a pasted value must have (an `agentenv.PREFIXES` key).
    shape: str | None = None


METHODS: dict[str, tuple[Method, ...]] = {
    "claude": (
        Method(
            "claude",
            "subscription",
            "Claude subscription (claude setup-token)",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ),
        Method(
            "claude",
            "api-key",
            "Anthropic API key",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_API_KEY",
        ),
    ),
    "codex": (
        Method("codex", "subscription", "ChatGPT sign-in (codex login --device-auth)"),
        Method("codex", "api-key", "OpenAI API key", None, "OPENAI_API_KEY"),
    ),
    "gemini": (
        Method(
            "gemini", "api-key", "Gemini API key", "GEMINI_API_KEY", "GEMINI_API_KEY"
        ),
    ),
}
METHOD_KEYS = ("subscription", "api-key")


@dataclasses.dataclass(frozen=True)
class Check:
    provider: str
    ok: bool
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class Outcome:
    check: Check
    # The env file changed: a running runner needs a new container to see it.
    env_changed: bool


def check(
    spot: Spot,
    provider: str,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Check:
    """One tiny call through the installed container. Exit 0 and no error
    result is a pass; the failure is one redacted line."""
    cli, *args = PROBES[provider]
    argv = container.agent_argv(spot, cli, *args, tty=False)
    try:
        done = run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=CHECK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return Check(provider, False, f"no answer within {CHECK_TIMEOUT}s")
    except OSError as exc:
        return Check(provider, False, f"could not run docker: {exc}")
    stdout = done.stdout or ""
    error = claude_error_result(stdout) if provider == "claude" else None
    if done.returncode == 0 and error is None:
        return Check(provider, True)
    cause = (
        error
        or container._last_meaningful(done.stderr)
        or container._last_meaningful(stdout)
        or f"exit {done.returncode}"
    )
    return Check(provider, False, redacted_line(cause))


def say_check(ask: Prompter, result: Check) -> None:
    if result.ok:
        ask.say(f"✓ {result.provider}: the login answers")
    else:
        ask.say(f"✗ {result.provider}: {result.detail}")


def _paste(ask: Prompter, method: Method, *, tries: int = 3) -> str:
    """A hidden paste that must have the method's shape; a wrong one is
    refused with the reason, never echoed."""
    assert method.shape is not None
    prefix = agentenv.PREFIXES.get(method.shape, "")
    hint = f" ({prefix}…)" if prefix else ""
    for _ in range(tries):
        value = ask.secret(f"Paste the {method.label}{hint}, hidden")
        reason = agentenv.problem(method.shape, value)
        if reason is None:
            return value
        ask.say(f"That is not a usable {method.label}: {reason}.")
    raise agentenv.LoginFailed(f"no usable {method.label} after {tries} tries")


def _setup_token(
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
    host_claude: Callable[[], bool],
) -> None:
    """Show `claude setup-token` on the terminal — the host's CLI when there
    is one, else the image's. Its token is read from the operator's paste,
    never from its output (that is how 0.1.2 stored control codes)."""
    ask.say(
        "`claude setup-token` prints a sign-in link: sign in with the Claude "
        "account this runner should use, then copy the token it shows "
        "(sk-ant-oat01-…)."
    )
    if not ask.confirm("Run `claude setup-token` now?", default=True):
        ask.say("Run `claude setup-token` on any machine, then paste its token.")
        return
    argv = (
        ["claude", "setup-token"]
        if host_claude()
        else container.agent_argv(spot, "claude", "setup-token", tty=True)
    )
    with ask.screen() as stdin:
        agentenv.run_interactive(argv, run=run, stdin=stdin)


def _require_codex_home(spot: Spot) -> pathlib.Path:
    """An install rendered before the Codex mount would log Codex in to a
    container that forgets it on exit."""
    assert spot.codex_home is not None and spot.compose is not None
    if CODEX_TARGET not in spot.compose.read_text():
        raise agentenv.LoginFailed(
            "this install has no Codex home yet: run `autop runner setup` once "
            "(it adds the mount), then `autop agent auth codex`"
        )
    make_private(spot.codex_home)
    return spot.codex_home


def _codex(
    method: Method,
    spot: Spot,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> Check:
    """Codex keeps its own login in its mounted home. The previous one is set
    aside by rename, untouched and unread, and put back if the new one fails."""
    home = _require_codex_home(spot)
    auth = home / "auth.json"
    kept = home / "auth.json.autop-previous"
    had = auth.exists()
    if had:
        os.replace(auth, kept)
    try:
        if method.key == "subscription":
            ask.say(
                "Codex then shows a link and a one-time code: open the link, sign "
                "in with the ChatGPT account this runner should use, enter the "
                "code. Never share the code with anyone."
            )
            refusal = False
            tail = ""
            window = max(map(len, DEVICE_CODE_REFUSALS)) - 1

            def show_login(text: str) -> None:
                nonlocal refusal, tail
                ask.say(text, end="")
                seen = tail + text.lower()
                refusal |= any(phrase in seen for phrase in DEVICE_CODE_REFUSALS)
                # Only enough overlap to recognize a phrase split across
                # reads; no saved transcript or provider credential.
                tail = seen[-window:]

            try:
                with ask.screen() as stdin:
                    agentenv.run_interactive(
                        container.agent_argv(
                            spot, "codex", "login", "--device-auth", tty=True
                        ),
                        run=run,
                        stdin=stdin,
                        output=show_login,
                    )
            except agentenv.LoginFailed as exc:
                if refusal:
                    raise agentenv.LoginFailed(
                        f"{exc}. {DEVICE_CODE_SETTING} Then run "
                        "`autop agent auth codex` again, or use "
                        "`--method api-key`."
                    ) from exc
                raise
        else:
            value = _paste(ask, method)
            container._run(
                run,
                container.agent_argv(
                    spot, "codex", "login", "--with-api-key", tty=False
                ),
                what="codex login",
                input=f"{value}\n",
            )
        result = check(spot, "codex", run=run)
    except BaseException:
        _put_back(auth, kept, had)
        raise
    if result.ok:
        kept.unlink(missing_ok=True)
    else:
        _put_back(auth, kept, had)
    return result


def _put_back(auth: pathlib.Path, kept: pathlib.Path, had: bool) -> None:
    if had:
        os.replace(kept, auth)
    else:
        auth.unlink(missing_ok=True)


def choose_method(provider: str, key: str | None, ask: Prompter) -> Method:
    methods = METHODS[provider]
    if key is not None:
        for method in methods:
            if method.key == key:
                return method
        offered = ", ".join(m.key for m in methods)
        raise Abort(f"{provider} signs in with {offered}, not {key}")
    if len(methods) == 1:
        return methods[0]
    labels = [m.label for m in methods]
    label = ask.choose(f"How should {provider} sign in?", labels, default=labels[0])
    return methods[labels.index(label)]


def authorize(
    provider: str,
    method_key: str | None,
    spot: Spot,
    agent_env: pathlib.Path,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    host_claude: Callable[[], bool] = agentenv.claude_available,
) -> Outcome:
    """Sign `provider` in and check it. A login that fails its check is put
    back as it was: a typo never replaces a working login."""
    method = choose_method(provider, method_key, ask)
    if provider == "codex":
        return Outcome(_codex(method, spot, ask, run=run), env_changed=False)
    assert method.variable is not None
    if method.key == "subscription":
        _setup_token(spot, ask, run=run, host_claude=host_claude)
    value = _paste(ask, method)
    previous = agentenv.set_variable(
        agent_env, method.variable, value, drop=GROUPS[provider]
    )
    try:
        result = check(spot, provider, run=run)
    except BaseException:
        agentenv.restore(agent_env, previous)
        raise
    if not result.ok:
        agentenv.restore(agent_env, previous)
        return Outcome(result, env_changed=False)
    return Outcome(result, env_changed=True)


def env_path(spot: Spot) -> pathlib.Path:
    """The env file the installed compose file names (the wizard's default
    unless an install chose another)."""
    if spot.compose is not None and spot.compose.exists():
        found = re.search(r"^\s*- path: (.+)$", spot.compose.read_text(), re.MULTILINE)
        if found:
            return pathlib.Path(found.group(1).strip())
    return agentenv.DEFAULT_PATH


def runtimes(spot: Spot) -> list[str]:
    """The runtimes this runner offers, from its non-secret config."""
    try:
        data = json.loads(spot.config.read_text())
    except (OSError, ValueError):
        return []
    return [r for r in data.get("runtimes") or [] if r in PROVIDERS]


NOT_INSTALLED = (
    "No container runner is installed under {home} (no {compose}). Run "
    "`autop runner setup` first. A direct-host runner uses your own CLI "
    "logins instead: `claude` then /login, `codex login`, `gemini`."
)


def main(
    args,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ask: Prompter | None = None,
) -> int:
    ask = ask or Prompter.open(assume_yes=False)
    if os.environ.get("AUTOP_EXECUTION", "").strip() == "direct-host":
        selected = (
            [args.provider] if getattr(args, "provider", None) else list(PROVIDERS)
        )
        commands = ", ".join(DIRECT_HOST_LOGINS[provider] for provider in selected)
        ask.say(
            "Direct-host execution uses this user's shared agent CLI accounts; "
            f"sign in with the CLIs themselves: {commands}. No container login "
            "was read or changed."
        )
        return EXIT_OK
    spot = layout("container", home=args.home.expanduser().absolute())
    assert spot.compose is not None
    if not spot.compose.exists():
        ask.say(NOT_INSTALLED.format(home=args.home, compose=spot.compose))
        return EXIT_CONFIG
    agent_env = env_path(spot)
    try:
        if args.agent_command == "status":
            return _status(spot, agent_env, ask, run=run)
        offered = runtimes(spot) or list(PROVIDERS)
        provider = args.provider or ask.choose(
            "Which agent CLI should this runner sign in?",
            list(PROVIDERS),
            default=offered[0],
        )
        outcome = authorize(provider, args.method, spot, agent_env, ask, run=run)
    except (Abort, agentenv.LoginFailed, container.DockerFailed) as exc:
        ask.say(f"agent: {exc}")
        return EXIT_CONFIG
    say_check(ask, outcome.check)
    if not outcome.check.ok:
        ask.say("The previous login was kept.")
        return EXIT_CONFIG
    if outcome.env_changed:
        return _restart(spot, ask, args.no_restart, run=run)
    return EXIT_OK


def _restart(
    spot: Spot,
    ask: Prompter,
    skip: bool,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> int:
    command = " ".join(container.compose_argv(spot, "up", "-d", "--force-recreate"))
    if skip or not ask.confirm(
        "Restart the runner with the new login now? It finishes its current job first.",
        default=True,
    ):
        ask.say(f"Jobs use the new login after `{command}`.")
        return EXIT_OK
    try:
        with Step("Restart the runner", writer=ask.writer, plain=not ask.interactive):
            container.up(spot, run=run, recreate=True)
    except container.DockerFailed as exc:
        ask.say(f"agent: {exc}")
        return EXIT_CONFIG
    return EXIT_OK


def _status(
    spot: Spot,
    agent_env: pathlib.Path,
    ask: Prompter,
    *,
    run: Callable[..., subprocess.CompletedProcess],
) -> int:
    """Names and file presence only, then one check per offered runtime."""
    found = agentenv.inspect(agent_env)
    if found is None:
        ask.say(f"env file {agent_env}: missing")
    else:
        names = ", ".join(found.variables) or "no variables"
        state = "" if found.usable else f" ({found.problem})"
        ask.say(f"env file {agent_env}: {names}{state}")
    assert spot.codex_home is not None
    codex_login = (spot.codex_home / "auth.json").exists()
    ask.say(
        f"codex home {spot.codex_home}: {'login present' if codex_login else 'no login'}"
    )
    offered = runtimes(spot)
    if not offered:
        ask.say(f"No runtimes in {spot.config}.")
        return EXIT_CONFIG
    failed = False
    for provider in offered:
        result = check(spot, provider, run=run)
        say_check(ask, result)
        if not result.ok:
            failed = True
            ask.say(f"  fix: autop agent auth {provider}")
    return EXIT_CONFIG if failed else EXIT_OK
