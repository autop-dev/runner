"""One line per long installer step, so the wizard never looks hung.

On a terminal a step redraws `<frame> <label> (<elapsed>)` in place and ends on
a ✓ or ✗ line carrying the elapsed time; with `spin=False` it prints its label
once and leaves the screen to the child (Docker draws its own pull progress).
Anywhere else — no terminal, CI, a service, or `plain=True` for `--yes` even on
a terminal — it prints exactly one start line and one finish line, with no
carriage return or escape sequence.

A label never carries a secret: it is printed as is.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import TextIO

FRAMES = "-\\|/"


def elapsed(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _marks(writer: TextIO) -> tuple[str, str]:
    try:
        "✓✗".encode(getattr(writer, "encoding", None) or "utf-8")
    except (LookupError, UnicodeEncodeError):
        return "ok", "FAILED"
    return "✓", "✗"


class Step:
    def __init__(
        self,
        label: str,
        *,
        writer: TextIO | None,
        spin: bool = True,
        plain: bool = False,
        tick: float = 0.25,
    ) -> None:
        self.label = label
        self.writer = writer
        self.spin = spin
        self.tick = tick
        stream = self._stream()
        self.live = not plain and bool(getattr(stream, "isatty", lambda: False)())
        self.ok, self.failed = _marks(stream)
        self._started = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _stream(self) -> TextIO:
        # Resolved per write, as `Prompter.say` does with print(file=None).
        return self.writer if self.writer is not None else sys.stdout

    def _write(self, text: str) -> None:
        stream = self._stream()
        stream.write(text)
        stream.flush()

    def _elapsed(self) -> str:
        return elapsed(time.monotonic() - self._started)

    def _animate(self) -> None:
        frame = 0
        while not self._stop.is_set():
            self._write(f"\r{FRAMES[frame % 4]} {self.label} ({self._elapsed()})")
            frame += 1
            self._stop.wait(self.tick)

    def __enter__(self) -> Step:
        self._started = time.monotonic()
        if self.live and self.spin:
            self._thread = threading.Thread(target=self._animate, daemon=True)
            self._thread.start()
        else:
            self._write(f"{self.label}...\n")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
            self._thread = None
        if self.live:
            mark = self.ok if exc_type is None else self.failed
            self._write(f"\r{mark} {self.label} ({self._elapsed()})\n")
        elif exc_type is None:
            self._write(f"{self.label}: done in {self._elapsed()}\n")
        else:
            self._write(f"{self.label}: failed after {self._elapsed()}\n")
