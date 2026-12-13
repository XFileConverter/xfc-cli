"""Terminal output: colours, symbols and a live status line with a progress bar.

Colours follow ``--color`` (``auto``, ``always``, ``never``), then the ``color`` setting of the CLI,
then the environment: ``NO_COLOR`` turns them off, ``FORCE_COLOR`` on, otherwise they are used on a
terminal (not ``TERM=dumb``). stdout and stderr are decided separately, so
``xfc-cli formats | less`` prints plain text while errors on the terminal are still coloured.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import unicodedata
from typing import TextIO

MODES = ("auto", "always", "never")

_CODES = {
    "bold": "1",
    "dim": "2",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
}


def _enable_windows_vt(stream: TextIO) -> bool:
    """Turns on ANSI escape processing of a Windows console (Windows 10 and later)."""
    try:
        import ctypes
        import msvcrt

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # noqa: BLE001 - no console, or an old Windows: plain text
        return False


def _isatty(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _can_encode(stream: TextIO, text: str) -> bool:
    try:
        text.encode(getattr(stream, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return False
    return True


class Painter:
    """Colours and symbols for one stream."""

    def __init__(self, stream: TextIO, mode: str = "auto") -> None:
        self.stream = stream
        self.tty = _isatty(stream)
        self.enabled = self._decide(mode)
        fancy = _can_encode(stream, "✓✗━─⠋→·…")
        self.ok = "✓" if fancy else "+"
        self.fail = "✗" if fancy else "x"
        self.arrow = "→" if fancy else "->"
        self.dot = "·" if fancy else "-"
        self.ellipsis = "…" if fancy else "..."
        self.bar_full, self.bar_empty = ("━", "─") if fancy else ("#", "-")
        self.spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if fancy else "|/-\\"

    def _decide(self, mode: str) -> bool:
        if mode == "never":
            return False
        if mode == "always":
            return self._vt()
        if os.environ.get("NO_COLOR"):
            return False
        if os.environ.get("FORCE_COLOR"):
            return self._vt()
        if not self.tty or os.environ.get("TERM") == "dumb":
            return False
        return self._vt()

    def _vt(self) -> bool:
        return sys.platform != "win32" or not self.tty or _enable_windows_vt(self.stream)

    def __call__(self, text: str, *styles: str) -> str:
        if not self.enabled or not styles or not text:
            return text
        codes = ";".join(_CODES[s] for s in styles)
        return f"\033[{codes}m{text}\033[0m"


out = Painter(sys.stdout)
err = Painter(sys.stderr)


def setup(mode: str = "auto") -> None:
    """Decides colours for stdout and stderr (call once the streams and the mode are known)."""
    global out, err
    out = Painter(sys.stdout, mode)
    err = Painter(sys.stderr, mode)


# ---- messages on stderr ---------------------------------------------------------------------

PROG = "xfc-cli"


def _message(label: str, style: tuple[str, ...], text: str, prefix: str | None) -> None:
    lead = f"{PROG}: " + (f"{prefix}: " if prefix else "")
    print(f"{lead}{err(label + ':', *style)} {text}", file=sys.stderr)


def error(text: str, prefix: str | None = None) -> None:
    _message("error", ("red", "bold"), text, prefix)


def warning(text: str, prefix: str | None = None) -> None:
    _message("warning", ("yellow", "bold"), text, prefix)


def hint(text: str) -> None:
    _message("hint", ("cyan", "bold"), text, None)


def note(text: str) -> None:
    print(f"{PROG}: {text}", file=sys.stderr)


def confirm(question: str, default: bool) -> bool:
    """Asks on the terminal; an empty answer means ``default``, end of input means no.

    The question goes to stderr (``input()`` would write it to stdout, into a redirected or piped
    output) and the answer is read from stdin."""
    choices = "[Y/n]" if default else "[y/N]"
    sys.stderr.write(f"{err(question, 'bold')} {choices} ")
    sys.stderr.flush()
    line = sys.stdin.readline()
    if not line:  # end of input
        sys.stderr.write("\n")
        return False
    answer = line.strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def size(n: int) -> str:
    """1536 -> '1.5 KB'."""
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"  # pragma: no cover


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s" if seconds < 10 else f"{seconds:.0f}s"
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}" if m < 60 else f"{m // 60}:{m % 60:02d}:{s:02d}"


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def width(text: str) -> int:
    """Columns ``text`` takes on a terminal: wide (CJK) characters count 2, combining marks 0."""
    return sum(_char_width(ch) for ch in text)


def pad(text: str, columns: int) -> str:
    """``text`` padded with spaces to ``columns`` display columns (``str.ljust`` by width)."""
    return text + " " * max(0, columns - width(text))


def table(rows: list[tuple[str, ...]], painter: Painter | None = None) -> None:
    """Columns padded to their widest cell; the first row is the (dimmed) header."""
    if len(rows) <= 1:
        return
    p = painter or out
    widths = [max(width(r[i]) for r in rows) for i in range(len(rows[0]))]
    for n, r in enumerate(rows):
        cells = [pad(c, w) for c, w in zip(r, widths, strict=True)]
        line = "  ".join(cells).rstrip()
        if n == 0:
            line = p(line, "dim")
        elif p.enabled:
            line = "  ".join([p(cells[0], "bold"), *cells[1:]]).rstrip()
        print(line)


# ---- status line ----------------------------------------------------------------------------


class Status:
    """One live line on stderr: spinner, label, progress bar, percentage, detail and elapsed time.

    Drawn only when stderr is a terminal; a ticker thread keeps the spinner and clock moving while
    nothing reports progress (a worker starting, an environment being built). Thread-safe.
    """

    BAR = 24
    INTERVAL = 0.1

    def __init__(self, enabled: bool = True) -> None:
        self.p = err
        self.enabled = enabled and self.p.tty
        self.lock = threading.Lock()
        self.label = ""
        self.detail = ""
        self.fraction: float | None = None
        self.started = 0.0
        self.active = False
        self.shown = False
        self.frame = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- public API --

    def start(self, label: str, detail: str = "") -> None:
        with self.lock:
            self.label, self.detail, self.fraction = label, detail, None
            self.started = time.monotonic()
            self.active = True
            self._draw()
        if self.enabled and self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._tick, daemon=True)
            self._thread.start()

    def update(self, fraction: float | None = None, detail: str | None = None) -> None:
        with self.lock:
            if fraction is not None:
                self.fraction = max(0.0, min(1.0, fraction))
            if detail is not None:
                self.detail = detail
            self._draw()

    def elapsed(self) -> float:
        return time.monotonic() - self.started if self.started else 0.0

    def clear(self) -> None:
        """Removes the line (the status stays active and comes back with the next draw)."""
        with self.lock:
            self._erase()

    def stop(self) -> None:
        with self.lock:
            self.active = False
            self._erase()
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=1)
            self._thread = None

    def __enter__(self) -> Status:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- drawing --

    def _tick(self) -> None:
        while not self._stop.wait(self.INTERVAL):
            with self.lock:
                self.frame += 1
                self._draw()

    def _erase(self) -> None:
        if self.enabled and self.shown:
            sys.stderr.write("\r\033[2K" if self.p.enabled else "\r" + " " * self._cols() + "\r")
            sys.stderr.flush()
            self.shown = False

    @staticmethod
    def _cols() -> int:
        return max(20, shutil.get_terminal_size((80, 24)).columns - 1)

    def _draw(self) -> None:
        if not self.enabled or not self.active:
            return
        p = self.p
        cols = self._cols()
        spin = p.spinner[self.frame % len(p.spinner)]
        clock = duration(self.elapsed())
        if self.fraction is not None:
            filled = round(self.fraction * self.BAR)
            bar_plain = p.bar_full * filled + p.bar_empty * (self.BAR - filled)
            bar = p(p.bar_full * filled, "cyan") + p(p.bar_empty * (self.BAR - filled), "dim")
            pct = f"{self.fraction * 100:3.0f}%"
        else:
            bar_plain = bar = pct = ""
        # fixed parts: "S " + label + "  " + bar + " " + pct + "  " + detail + "  " + clock
        fixed = 2 + (width(bar_plain) + 1 + len(pct) + 2 if bar_plain else 0) + 2 + len(clock)
        room = cols - fixed
        label = self.label
        detail = self.detail
        if room < width(label) + (2 + width(detail) if detail else 0):
            label = _cut(label, max(8, room // 2), p.ellipsis)
            room_detail = room - width(label) - 2
            detail = _cut(detail, room_detail, p.ellipsis) if room_detail >= 4 else ""
        if room < width(label):  # very narrow terminal: drop the bar
            bar_plain = bar = pct = ""
            label = _cut(label, max(4, cols - 4 - len(clock)), p.ellipsis)
        parts = [p(spin, "cyan"), " ", p(label, "bold")]
        if bar_plain:
            parts += ["  ", bar, " ", pct]
        if detail:
            parts += ["  ", p(detail, "dim")]
        parts += ["  ", p(clock, "dim")]
        line = "".join(parts)
        if not p.enabled:  # no escape codes at all: pad over the previous line
            line = pad(_cut(line, cols, ""), cols)
        sys.stderr.write("\r" + line + ("\033[K" if p.enabled else ""))
        sys.stderr.flush()
        self.shown = True


def _cut(text: str, columns: int, ellipsis: str) -> str:
    """``text`` cut to ``columns`` display columns, ending in ``ellipsis`` when it was cut."""
    if width(text) <= columns:
        return text
    if columns <= width(ellipsis):
        ellipsis = ""
    room = columns - width(ellipsis)
    kept: list[str] = []
    used = 0
    for ch in text:
        w = _char_width(ch)
        if used + w > room:
            break
        kept.append(ch)
        used += w
    return "".join(kept) + ellipsis
