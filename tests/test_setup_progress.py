import io
import re
import threading

import pytest

from autop_runner.setup.progress import Step, elapsed


class FakeTerminal:
    """A writer that says it is a terminal and records every write."""

    def __init__(self, encoding="utf-8"):
        self.encoding = encoding
        self.writes: list[str] = []
        self.closed = threading.Event()

    def isatty(self):
        return True

    def write(self, text):
        assert not self.closed.is_set(), "written after the step ended"
        self.writes.append(text)

    def flush(self):
        pass


def test_a_plain_writer_gets_one_start_and_one_finish_line():
    out = io.StringIO()
    with Step("Enroll this machine", writer=out) as step:
        assert not step.live
    lines = out.getvalue().splitlines()
    assert lines[0] == "Enroll this machine..."
    assert re.fullmatch(r"Enroll this machine: done in \d+s", lines[1])
    assert len(lines) == 2
    assert "\r" not in out.getvalue() and "\x1b" not in out.getvalue()


def test_a_plain_failure_says_how_long_it_took_and_reraises():
    out = io.StringIO()
    with pytest.raises(RuntimeError, match="boom"), Step("Start", writer=out):
        raise RuntimeError("boom")
    assert re.fullmatch(r"Start: failed after \d+s", out.getvalue().splitlines()[1])


def test_a_terminal_spins_in_place_and_ends_on_a_check_line():
    term = FakeTerminal()
    with Step("Start the runner", writer=term, tick=0.01) as step:
        assert step.live
        while len(term.writes) < 3:
            threading.Event().wait(0.01)
    term.closed.set()
    count = len(term.writes)
    threading.Event().wait(0.05)
    assert len(term.writes) == count  # the spinner was joined
    frames = term.writes[:-1]
    assert frames and all(w.startswith("\r") for w in frames)
    assert re.fullmatch(r"\r[-\\|/] Start the runner \(\d+s\)", frames[0])
    assert term.writes[-1].startswith("\r✓ Start the runner")
    assert re.search(r"\(\d+s\)\n$", term.writes[-1])


def test_a_terminal_failure_ends_on_a_cross_line_and_reraises():
    term = FakeTerminal()
    with pytest.raises(ValueError), Step("Enroll", writer=term, tick=0.01):
        raise ValueError("no")
    term.closed.set()
    assert term.writes[-1].startswith("\r✗ Enroll (")


def test_without_spin_a_terminal_gets_the_label_once_then_the_mark():
    term = FakeTerminal()
    with Step("Pull img", writer=term, spin=False):
        pass
    assert term.writes[0] == "Pull img...\n"
    assert term.writes[-1].startswith("\r✓ Pull img (")
    assert len(term.writes) == 2


def test_plain_on_a_terminal_gets_one_start_and_one_finish_line():
    """`--yes` on a terminal still logs: no spinner, no carriage return."""
    term = FakeTerminal()
    with Step("Start the runner", writer=term, tick=0.01, plain=True) as step:
        assert not step.live
        threading.Event().wait(0.05)
    with (
        pytest.raises(ValueError),
        Step("Pull img", writer=term, spin=False, plain=True),
    ):
        raise ValueError("no")
    text = "".join(term.writes)
    assert "\r" not in text and "\x1b" not in text
    lines = text.splitlines()
    assert lines[0] == "Start the runner..."
    assert re.fullmatch(r"Start the runner: done in \d+s", lines[1])
    assert lines[2] == "Pull img..."
    assert re.fullmatch(r"Pull img: failed after \d+s", lines[3])
    assert len(lines) == 4


def test_an_ascii_terminal_gets_words_instead_of_marks():
    term = FakeTerminal(encoding="ascii")
    with Step("Start", writer=term, spin=False):
        pass
    with pytest.raises(KeyError), Step("Wait", writer=term, spin=False):
        raise KeyError("x")
    assert term.writes[1].startswith("\rok Start (")
    assert term.writes[-1].startswith("\rFAILED Wait (")


def test_elapsed_is_seconds_then_minutes():
    assert elapsed(7.9) == "7s"
    assert elapsed(65) == "1m 05s"
    assert elapsed(600) == "10m 00s"
