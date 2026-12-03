import io
import os
import pty
import select
import termios
import threading
import time

import pytest

from autop_runner.setup.prompts import Abort, Prompter, terminal_device


def scripted(*answers: str, interactive: bool = True) -> Prompter:
    return Prompter(
        interactive=interactive,
        reader=io.StringIO("".join(a + "\n" for a in answers)),
        writer=io.StringIO(),
    )


def test_ask_returns_the_answer_and_falls_back_to_the_default():
    p = scripted("~/work/repos", "")
    assert p.ask("Clones directory", default="~/autop/repos") == "~/work/repos"
    assert p.ask("Clones directory", default="~/autop/repos") == "~/autop/repos"


@pytest.mark.parametrize(
    ("typed", "default", "expected"),
    [("y", False, True), ("n", True, False), ("", True, True), ("", False, False)],
)
def test_confirm(typed, default, expected):
    assert scripted(typed).confirm("Clone it?", default=default) is expected


def test_choose_accepts_a_number_or_a_name_and_repeats_on_nonsense():
    p = scripted("nonsense", "2")
    assert (
        p.choose(
            "Variable",
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            default="ANTHROPIC_API_KEY",
        )
        == "OPENAI_API_KEY"
    )
    assert (
        scripted("ANTHROPIC_API_KEY").choose(
            "Variable",
            ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            default="OPENAI_API_KEY",
        )
        == "ANTHROPIC_API_KEY"
    )


def test_non_interactive_takes_defaults_and_refuses_to_invent_an_answer():
    p = scripted(interactive=False)
    assert p.ask("Clones directory", default="~/autop/repos") == "~/autop/repos"
    assert p.confirm("Clone it?", default=False) is False
    with pytest.raises(Abort, match="needs an answer"):
        p.ask("Runner name", default=None)


def test_secret_reads_without_echo_and_is_not_written_to_the_transcript():
    written = io.StringIO()
    p = Prompter(
        interactive=True, reader=io.StringIO("autop_enroll_secret\n"), writer=written
    )
    assert p.secret("Enrollment token") == "autop_enroll_secret"
    assert "autop_enroll_secret" not in written.getvalue()


def test_ask_and_confirm_prompt_on_the_same_line():
    p = scripted("~/work/repos")
    p.ask("Clones directory", default="~/autop/repos")
    assert p.writer.getvalue() == "Clones directory [~/autop/repos]: "
    p = scripted("y")
    p.confirm("Clone it?", default=False)
    assert p.writer.getvalue() == "Clone it? [y/N]: "
    p = scripted("2")
    p.choose("Variable", ["A", "B"], default="A")
    assert p.writer.getvalue().endswith("Choice [A]: ")


def _operator(master, slave, shown, done, typed):
    """The terminal's other end: it must keep reading, or a drain of the
    slave's output (tcsetattr TCSADRAIN/TCSAFLUSH) waits forever. It types
    `typed` once echo is off."""
    deadline = time.monotonic() + 10
    while not done.is_set() and time.monotonic() < deadline:
        if select.select([master], [], [], 0.01)[0]:
            shown.extend(os.read(master, 1024))
        if typed and not termios.tcgetattr(slave)[3] & termios.ECHO:
            os.write(master, typed)
            typed = b""
    while select.select([master], [], [], 0.05)[0]:
        shown.extend(os.read(master, 1024))


def _on_a_terminal(test, typed=b""):
    """Run `test(reader, writer, slave)` against a pseudo-terminal and return
    what the terminal showed."""
    master, slave = pty.openpty()
    reader = os.fdopen(os.dup(slave), "r")
    writer = os.fdopen(os.dup(slave), "w")
    shown = bytearray()
    done = threading.Event()
    try:
        assert termios.tcgetattr(slave)[3] & termios.ECHO
        typing = threading.Thread(
            target=_operator, args=(master, slave, shown, done, typed), daemon=True
        )
        typing.start()
        try:
            test(reader, writer, slave)
        finally:
            done.set()
            typing.join(5)
        return bytes(shown)
    finally:
        done.set()
        reader.close()
        writer.close()
        os.close(slave)
        os.close(master)


def test_secret_on_a_terminal_prints_the_question_and_disables_echo():
    def read(reader, writer, slave):
        p = Prompter(interactive=True, reader=reader, writer=writer)
        assert p.secret("Enrollment token") == "autop_enroll_x"
        assert termios.tcgetattr(slave)[3] & termios.ECHO

    shown = _on_a_terminal(read, typed=b"autop_enroll_x\n")
    assert shown.startswith(b"Enrollment token: ")
    assert b"autop_enroll_x" not in shown
    # The unechoed Enter is replaced by the wizard's own newline (the pty's
    # output processing turns it into CR LF).
    assert shown.replace(b"\r", b"") == b"Enrollment token: \n"


class Interrupted:
    """The terminal as a reader whose read is cut short by Ctrl-C."""

    def __init__(self, reader):
        self.reader = reader

    def isatty(self):
        return True

    def fileno(self):
        return self.reader.fileno()

    def readline(self):
        raise KeyboardInterrupt


def test_secret_interrupted_on_a_terminal_restores_echo_and_ends_the_line():
    def read(reader, writer, slave):
        p = Prompter(interactive=True, reader=Interrupted(reader), writer=writer)
        with pytest.raises(KeyboardInterrupt):
            p.secret("Enrollment token")
        assert termios.tcgetattr(slave)[3] & termios.ECHO

    shown = _on_a_terminal(read)
    assert shown.replace(b"\r", b"") == b"Enrollment token: \n"


def test_secret_without_a_terminal_still_aborts():
    with pytest.raises(Abort, match="cannot be read without a terminal"):
        Prompter(interactive=False).secret("Enrollment token")


# ── the terminal a child screen reads ────────────────────────────────────────


def test_terminal_device_is_the_first_standard_descriptor_that_is_a_terminal():
    # A piped install: the script on stdin, the terminal on stdout.
    device = terminal_device(
        isatty=lambda fd: fd != 0, ttyname=lambda fd: f"/dev/ttys00{fd}"
    )
    assert device == "/dev/ttys001"
    assert terminal_device(isatty=lambda fd: False, ttyname=os.ttyname) is None


def test_terminal_device_skips_a_descriptor_whose_name_cannot_be_read():
    def ttyname(fd):
        if fd == 0:
            raise OSError("no name")
        return f"/dev/ttys00{fd}"

    assert terminal_device(isatty=lambda fd: True, ttyname=ttyname) == "/dev/ttys001"


def test_screen_without_a_device_name_is_the_scripted_reader():
    p = scripted("y")
    with p.screen() as stdin:
        assert stdin is p.reader
    assert not p.reader.closed


def test_screen_opens_the_terminal_by_device_name_and_closes_it_after():
    """Never `/dev/tty`: kqueue refuses it on macOS and Claude Code (Bun)
    dies on startup. The child gets a descriptor on the device itself."""
    master, slave = pty.openpty()
    try:
        device = os.ttyname(slave)
        reader = os.fdopen(os.dup(slave), "r")
        p = Prompter(
            interactive=True, reader=reader, writer=io.StringIO(), terminal=device
        )
        with p.screen() as stdin:
            assert stdin is not reader
            assert stdin.name == device and stdin.isatty()
            assert os.fstat(stdin.fileno()).st_rdev == os.fstat(slave).st_rdev
        assert stdin.closed
        assert not reader.closed
        reader.close()
    finally:
        os.close(slave)
        os.close(master)
