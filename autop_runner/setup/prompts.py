"""Every question the installer asks.

Piped installs (`curl … | sh`) leave stdin pointing at the script, so prompts
read the controlling terminal instead. Without a terminal — `--yes`, CI, a
service — answers come from defaults and a question with no default is an
error, because a hang in an installer is worse than a refusal.

Every question is printed without a newline, so the answer is typed on the
same line. Secrets go through `secret()`, which turns the terminal's echo off
for the read (and back on however it ends) and never reaches the transcript
the installer prints.

A child that takes over the screen (`claude setup-token`, `codex login`) gets
the terminal by its device name through `screen()`, never the `/dev/tty`
reader: on macOS, kqueue refuses the `/dev/tty` cloning device with EINVAL,
and Claude Code (Bun) registers its stdin with kqueue at startup, so it died
before showing its sign-in link (runner 0.1.5).
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import termios
from collections.abc import Callable, Iterator
from typing import TextIO


def terminal_device(
    *,
    isatty: Callable[[int], bool] = os.isatty,
    ttyname: Callable[[int], str] = os.ttyname,
) -> str | None:
    """The operator's terminal by device name (`/dev/ttys003`, `/dev/pts/0`),
    from the first standard descriptor that is one; None without a terminal.
    A piped install (`curl … | sh`) has its script on stdin and the terminal
    on stdout and stderr, which is why all three are tried."""
    for fd in (0, 1, 2):
        if isatty(fd):
            try:
                return ttyname(fd)
            except OSError:
                continue
    return None


class Abort(RuntimeError):
    """The installer cannot continue without an answer it has no way to get."""


@dataclasses.dataclass
class Prompter:
    interactive: bool
    reader: TextIO | None = None
    writer: TextIO | None = None
    # The terminal's device name for `screen()`; None in tests, whose
    # scripted reader then stands in for it.
    terminal: str | None = None

    @classmethod
    def open(cls, *, assume_yes: bool) -> Prompter:
        """A prompter bound to /dev/tty, or a non-interactive one."""
        if assume_yes:
            return cls(interactive=False)
        try:
            reader = open("/dev/tty")  # noqa: SIM115 — closed with the process
            writer = open("/dev/tty", "w")  # noqa: SIM115
        except OSError:
            return cls(interactive=False)
        return cls(
            interactive=True, reader=reader, writer=writer, terminal=terminal_device()
        )

    @contextlib.contextmanager
    def screen(self) -> Iterator[TextIO | None]:
        """Stdin for a child that takes over the screen: the terminal, opened
        by its device name for the child's lifetime. Never the `/dev/tty`
        reader when a device name is known (see the module docstring); the
        reader only when there is none, which is the tests' scripted seam."""
        if self.terminal is None:
            yield self.reader
            return
        with open(self.terminal) as terminal:
            yield terminal

    def say(self, text: str = "", *, end: str = "\n") -> None:
        stream = self.writer
        print(text, file=stream if stream is not None else None, end=end, flush=True)

    def ask(self, question: str, *, default: str | None) -> str:
        if not self.interactive:
            if default is None:
                raise Abort(f"{question} needs an answer; pass it as a flag")
            return default
        suffix = f" [{default}]" if default else ""
        self.say(f"{question}{suffix}: ", end="")
        answer = (self._readline() or "").strip()
        if answer:
            return answer
        if default is None:
            raise Abort(f"{question} needs an answer")
        return default

    def confirm(self, question: str, *, default: bool) -> bool:
        if not self.interactive:
            return default
        self.say(f"{question} [{'Y/n' if default else 'y/N'}]: ", end="")
        answer = (self._readline() or "").strip().lower()
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        return default

    def choose(self, question: str, options: list[str], *, default: str) -> str:
        if not self.interactive:
            return default
        while True:
            self.say(question)
            for index, option in enumerate(options, start=1):
                self.say(f"  {index}) {option}")
            answer = self.ask("Choice", default=default).strip()
            if answer in options:
                return answer
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1]
            self.say(f"'{answer}' is not one of them.")

    def secret(self, question: str) -> str:
        """Hidden input. The reader is the terminal itself, so echo is cleared
        on that descriptor for the one read and restored on every exit path,
        Ctrl-C included. A reader that is not a terminal is the tests' scripted
        seam and is read as is."""
        if not self.interactive:
            raise Abort(f"{question} cannot be read without a terminal")
        reader = self.reader
        if reader is None or not reader.isatty():
            return (self._readline() or "").strip()
        fd = reader.fileno()
        old = termios.tcgetattr(fd)
        new = termios.tcgetattr(fd)
        new[3] &= ~termios.ECHO
        try:
            # FLUSH, as getpass does: a key pressed while an earlier step ran
            # must not be read as the secret.
            termios.tcsetattr(fd, termios.TCSAFLUSH, new)
            # Only now: nothing pasted at the prompt can be echoed.
            self.say(f"{question}: ", end="")
            return reader.readline().strip()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            # The operator's Enter was not echoed either.
            self.say("")

    def _readline(self) -> str | None:
        return None if self.reader is None else self.reader.readline()
