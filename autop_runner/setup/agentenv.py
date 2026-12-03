"""The customer's agent login — the one file the runner must not look inside.

Docker reads `~/.config/autop/agent.env` and sets its variables in the
container; the agent CLI inherits them. The runner process never reads them
(D34). The setup commands that *write* the file (`autop runner setup`,
`autop agent auth`) touch values only to put one there: `inspect` reports modes
and variable *names*, `set_variable` replaces one variable and carries the
other lines through unparsed, and the previous text is held only to put it back
when the new login fails its check (R009). No value is ever logged or printed.

`claude setup-token` is an interactive screen: it runs on the operator's
terminal and the operator pastes the token it shows. Capturing its output
stored terminal control codes as the token (runner 0.1.2), so nothing here
reads a token from a child's output any more, and every pasted value passes
`problem` before it is written.
"""

from __future__ import annotations

import codecs
import dataclasses
import logging
import os
import pathlib
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable

DEFAULT_PATH = pathlib.Path("~/.config/autop/agent.env").expanduser()
# What the runtimes read; `claude setup-token` fills the first one.
KNOWN_VARIABLES = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
)
# The shape each variable's value must have. A prefix catches a value pasted
# into the wrong prompt; the character class catches quotes, spaces and the
# terminal control codes a captured screen leaves behind.
PREFIXES = {
    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat",
    "ANTHROPIC_API_KEY": "sk-ant-api",
    "OPENAI_API_KEY": "sk-",
    "GEMINI_API_KEY": "AIza",
}
TOKEN_CHARS = re.compile(r"^[A-Za-z0-9_\-.]+$")
MIN_LENGTH = 20
HEADER = (
    "# Agent login for the Autop runner container. Docker passes these to the\n"
    "# agent CLIs; the runner never reads them. Change with `autop agent auth`.\n"
)
log = logging.getLogger("autop.setup")


class LoginFailed(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Existing:
    path: pathlib.Path
    variables: tuple[str, ...]
    usable: bool
    problem: str = ""

    def __repr__(self) -> str:  # never let a value reach a log or a traceback
        return (
            f"Existing(path={self.path!r}, variables={self.variables!r}, "
            f"usable={self.usable!r})"
        )


def _name(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.split("=", 1)[0].strip()


def inspect(path: pathlib.Path) -> Existing | None:
    """Mode and variable names only. `None` when there is no file. A file
    naming no variable is usable: a Codex-only login lives in Codex's own home,
    not here."""
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        return None
    names = [n for n in map(_name, path.read_text().splitlines()) if n]
    if mode & 0o077:
        return Existing(path, tuple(names), False, f"{path} must be chmod 600")
    return Existing(path, tuple(names), True)


def problem(variable: str, value: str) -> str | None:
    """Why `value` cannot be `variable`, without quoting the value; None when
    its shape is right. Shape only — the login check proves it works."""
    if not value:
        return "nothing was pasted"
    if value[0] in "\"'" or value[-1] in "\"'":
        return "paste the value without quotes"
    if not TOKEN_CHARS.match(value):
        return (
            "it contains spaces, quotes or terminal control characters; "
            "copy only the token itself"
        )
    prefix = PREFIXES.get(variable, "")
    if prefix and not value.startswith(prefix):
        return f"a {variable} starts with {prefix}…"
    if len(value) < MIN_LENGTH:
        return f"it is {len(value)} characters, too short for a {variable}"
    return None


def _atomic(path: pathlib.Path, text: str) -> None:
    """0700 directory, 0600 file from the first byte, replaced atomically."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)  # mkdir's mode is umask-subject; force it
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def ensure(path: pathlib.Path) -> None:
    """The file Docker requires (`env_file: required: true`), empty but for a
    header when no login has been added yet."""
    if not path.exists():
        _atomic(path, HEADER)


def set_variable(
    path: pathlib.Path, variable: str, value: str, *, drop: Iterable[str] = ()
) -> str | None:
    """Put `variable=value` in the file, keeping every other line as it is and
    removing `drop` (a provider's other login variables: Claude Code prefers
    ANTHROPIC_API_KEY over CLAUDE_CODE_OAUTH_TOKEN, so a switch must remove
    the old one). Returns the previous text for `restore`, None if there was no
    file. The value is checked first; a bad one never reaches the file."""
    reason = problem(variable, value)
    if reason is not None:
        raise LoginFailed(f"not a usable {variable}: {reason}")
    removed = {variable, *drop}
    try:
        previous: str | None = path.read_text()
    except FileNotFoundError:
        previous = None
    kept = [
        line
        for line in (previous if previous is not None else HEADER).splitlines()
        if _name(line) not in removed
    ]
    _atomic(path, "\n".join([*kept, f"{variable}={value}"]) + "\n")
    return previous


def restore(path: pathlib.Path, previous: str | None) -> None:
    """Put back what `set_variable` replaced (a login that failed its check)."""
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        _atomic(path, previous)


def claude_available(which: Callable[[str], str | None] = shutil.which) -> bool:
    return which("claude") is not None


def run_interactive(
    argv: list[str],
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    stdin=None,
    output: Callable[[str], None] | None = None,
) -> None:
    """Run a provider's own login screen on the operator's terminal. Its output
    is inherited, or streamed to `output` for immediate display, never saved."""
    log.info("running `%s` on the terminal", " ".join(argv))
    try:
        if output is None:
            done = run(argv, check=False, stdin=stdin)
        else:
            done = _stream_interactive(argv, run=run, stdin=stdin, output=output)
    except OSError as exc:
        raise LoginFailed(f"could not run `{' '.join(argv)}`: {exc}") from exc
    if done.returncode != 0:
        raise LoginFailed(f"`{' '.join(argv)}` exited {done.returncode}")


def _stream_interactive(argv, *, run, stdin, output):
    """Relay both Docker terminal output and host stderr without buffering the
    login screen until exit. Stdin and the container's TTY stay interactive."""
    reader, writer = os.pipe()
    errors = []

    def relay():
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        with os.fdopen(reader, "rb") as stream:
            while chunk := stream.read1(4096):
                try:
                    output(decode.decode(chunk))
                except Exception as exc:  # noqa: BLE001 — re-raised after the join
                    # Still drain the pipe so the child cannot block on a
                    # full buffer if the terminal disappears.
                    errors.append(exc)
                    break
            if errors:
                while stream.read1(4096):
                    pass
            else:
                try:
                    output(decode.decode(b"", final=True))
                except Exception as exc:  # noqa: BLE001 — re-raised after the join
                    errors.append(exc)

    with os.fdopen(writer, "wb") as stream:
        thread = threading.Thread(target=relay)
        thread.start()
        try:
            return run(argv, check=False, stdin=stdin, stdout=stream, stderr=stream)
        finally:
            stream.close()
            thread.join()
            if errors:
                raise errors[0]
