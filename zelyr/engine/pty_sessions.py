"""Stateful pseudo-terminal (PTY) session engine and virtual VT100/ANSI screen buffer.

Provides persistent, multi-turn interactive terminal and full-screen TUI
execution (`ssh`, `htop`, `vim`, `nmtui`, `python`, `psql`, interactive wizards,
etc.) without per-program hardcoding:

- Spawns child processes attached to a real pseudo-terminal (`pty.openpty()`)
  with `asyncio.create_subprocess_exec(..., start_new_session=True)`,
  controlling-TTY binding (`TIOCSCTTY`), and `TIOCSWINSZ` window geometry
  (default `120x36`).
- Maintains a clean 2D virtual terminal screen grid per session (`pyte` when
  installed, with a built-in pure-Python VT100/ANSI emulator fallback) so
  callers receive structured rows, dimensions, and `(row, col)` cursor
  coordinates free of raw `\x1b[...` escape clutter.
- Encodes raw text and special terminal keys (`Enter`, `Tab`, `Esc`, `Up`,
  `Down`, `Left`, `Right`, `Home`, `End`, `PgUp`, `PgDn`, `Backspace`,
  `Delete`, `Ctrl+C`, `Ctrl+D`, `Ctrl+Z`, `Ctrl+L`, `Ctrl+W`, `F1`-`F12`, etc.).
- Performs quiescent settle reading (`120ms` quiet settle window bounded by
  `timeout`, default `3.0s`) so full-screen TUIs finish redrawing before a
  snapshot is returned.
- Enforces strict resource hygiene: max concurrent sessions (`8`), idle TTL
  reaping, and deterministic process-group + file-descriptor cleanup on
  `close(session_id)` and `close_all()`.
"""

from __future__ import annotations

import asyncio
import atexit
import codecs
from collections import deque
import concurrent.futures
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
import importlib.util
import logging
import os
from pathlib import Path
try:
    import pty
except ImportError:  # pragma: no cover - Windows fallback
    pty = None  # type: ignore[assignment]
import re
import secrets
import shlex
import shutil
import signal
import struct
import subprocess
try:
    import termios
except ImportError:  # pragma: no cover - Windows fallback
    termios = None  # type: ignore[assignment]
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)

DEFAULT_PTY_COLS: int = 120
DEFAULT_PTY_ROWS: int = 36
MIN_PTY_COLS: int = 10
MAX_PTY_COLS: int = 500
MIN_PTY_ROWS: int = 4
MAX_PTY_ROWS: int = 200

DEFAULT_SETTLE_SECONDS: float = 0.12
DEFAULT_READ_TIMEOUT: float = 3.0
HARD_MAX_TIMEOUT: float = 120.0
MAX_CONCURRENT_PTY_SESSIONS: int = 8
DEFAULT_IDLE_TTL_SECONDS: float = 900.0
TERMINATE_GRACE_SECONDS: float = 0.4
DEFAULT_TRANSCRIPT_MAXLEN: int = 200

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RESIDUAL_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_].*?\x1b\\|[@-Z\\-_])"
)
_SECRET_FLAG_VALUE_RE = re.compile(
    r"(--(?:password|passwd|token|secret|api-key|apikey))(?:\s+|=)([^\s'\"]+)",
    re.IGNORECASE,
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z0-9_]*(?:TOKEN|API_KEY|SECRET|PASSWORD|PASSWD))\s*=\s*([^\s'\"]+)",
    re.IGNORECASE,
)


def _redact_secret_text(value: Any) -> str:
    """Redact common CLI secret flags and env-style token/password assignments."""
    text = str(value or "")
    if not text:
        return ""
    from zelyr.engine.native_accel import redact_secret_text

    redacted = redact_secret_text(text)
    redacted = _SECRET_FLAG_VALUE_RE.sub(
        lambda m: f"{m.group(1)}=[REDACTED]" if "=" in m.group(0) else f"{m.group(1)} [REDACTED]",
        redacted,
    )
    redacted = _SECRET_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", redacted)
    return redacted


def _redact_secret_args(args: Sequence[str]) -> List[str]:
    """Redact flag/value secret pairs across an argument list."""
    redacted: List[str] = []
    redact_next = False
    for raw in args:
        item = str(raw)
        if redact_next:
            redacted.append("[REDACTED]")
            redact_next = False
            continue
        low = item.lower()
        if low in ("--password", "--passwd", "--token", "--secret", "--api-key", "--apikey"):
            redacted.append(item)
            redact_next = True
            continue
        redacted.append(_redact_secret_text(item))
    return redacted


_HAS_PYTE = importlib.util.find_spec("pyte") is not None


class PTYSessionError(RuntimeError):
    """Base error raised by PTYSessionManager operations."""


class PTYSessionNotFoundError(PTYSessionError, KeyError):
    """Raised when referencing an unknown or closed PTY session_id."""

    def __str__(self) -> str:
        return PTYSessionError.__str__(self)


class PTYSessionLimitError(PTYSessionError):
    """Raised when attempting to open more than max_sessions concurrent PTYs."""


def _clamp_dimensions(cols: Optional[int], rows: Optional[int]) -> Tuple[int, int]:
    c = DEFAULT_PTY_COLS if cols is None else int(cols)
    r = DEFAULT_PTY_ROWS if rows is None else int(rows)
    c = max(MIN_PTY_COLS, min(MAX_PTY_COLS, c))
    r = max(MIN_PTY_ROWS, min(MAX_PTY_ROWS, r))
    return c, r


def _clamp_timeout(timeout: Optional[float], default: float = DEFAULT_READ_TIMEOUT) -> float:
    if timeout is None or isinstance(timeout, bool):
        return default
    val = float(timeout)
    if val <= 0:
        return 0.05
    return min(HARD_MAX_TIMEOUT, max(0.05, val))


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    """Apply TIOCSWINSZ terminal dimensions to a PTY file descriptor."""
    if fcntl is None or termios is None:
        return
    packed = struct.pack("HHHH", int(rows), int(cols), 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def get_winsize(fd: int) -> Tuple[int, int]:
    """Read `(rows, cols)` from a PTY file descriptor via TIOCGWINSZ."""
    if fcntl is None or termios is None:
        return 24, 80
    raw = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
    rows, cols, _, _ = struct.unpack("HHHH", raw)
    return int(rows), int(cols)


def _make_controlling_tty() -> None:
    """Bind stdin (slave PTY) as the new session's controlling terminal in child."""
    if fcntl is None or termios is None:
        return
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


# ── Keystroke & Text Encoding ────────────────────────────────────────────────

_STATIC_KEY_MAP: Dict[str, bytes] = {
    "enter": b"\r",
    "return": b"\r",
    "cr": b"\r",
    "lf": b"\n",
    "tab": b"\t",
    "shift+tab": b"\x1b[Z",
    "backtab": b"\x1b[Z",
    "esc": b"\x1b",
    "escape": b"\x1b",
    "space": b" ",
    "backspace": b"\x7f",
    "bs": b"\x7f",
    "delete": b"\x1b[3~",
    "del": b"\x1b[3~",
    "insert": b"\x1b[2~",
    "ins": b"\x1b[2~",
    "pgup": b"\x1b[5~",
    "pageup": b"\x1b[5~",
    "page_up": b"\x1b[5~",
    "pgdn": b"\x1b[6~",
    "pagedown": b"\x1b[6~",
    "page_down": b"\x1b[6~",
    "f1": b"\x1bOP",
    "f2": b"\x1bOQ",
    "f3": b"\x1bOR",
    "f4": b"\x1bOS",
    "f5": b"\x1b[15~",
    "f6": b"\x1b[17~",
    "f7": b"\x1b[18~",
    "f8": b"\x1b[19~",
    "f9": b"\x1b[20~",
    "f10": b"\x1b[21~",
    "f11": b"\x1b[23~",
    "f12": b"\x1b[24~",
}

_CURSOR_KEY_NORMAL: Dict[str, bytes] = {
    "up": b"\x1b[A",
    "arrowup": b"\x1b[A",
    "down": b"\x1b[B",
    "arrowdown": b"\x1b[B",
    "right": b"\x1b[C",
    "arrowright": b"\x1b[C",
    "left": b"\x1b[D",
    "arrowleft": b"\x1b[D",
    "home": b"\x1b[H",
    "end": b"\x1b[F",
}

_CURSOR_KEY_APP: Dict[str, bytes] = {
    "up": b"\x1bOA",
    "arrowup": b"\x1bOA",
    "down": b"\x1bOB",
    "arrowdown": b"\x1bOB",
    "right": b"\x1bOC",
    "arrowright": b"\x1bOC",
    "left": b"\x1bOD",
    "arrowleft": b"\x1bOD",
    "home": b"\x1bOH",
    "end": b"\x1bOF",
}

_CTRL_KEY_RE = re.compile(r"^(?:ctrl|control|c)[+-]([a-zA-Z@\[\\\]\^_\?])$", re.IGNORECASE)
_ALT_KEY_RE = re.compile(r"^(?:alt|meta|m)[+-](.+)$", re.IGNORECASE)


def encode_key_token(key: str, *, application_cursor_keys: bool = False) -> bytes:
    """Encode a single named keystroke or 1-character literal into terminal bytes."""
    if not isinstance(key, str) or key == "":
        raise ValueError("Key token must be a non-empty string.")

    # Single literal character (e.g. 'q', 'j', 'k', '/', '\n')
    if len(key) == 1:
        return key.encode("utf-8")

    norm = key.strip().lower().replace(" ", "")
    cursor_table = _CURSOR_KEY_APP if application_cursor_keys else _CURSOR_KEY_NORMAL
    if norm in cursor_table:
        return cursor_table[norm]
    if norm in _STATIC_KEY_MAP:
        return _STATIC_KEY_MAP[norm]

    ctrl_match = _CTRL_KEY_RE.match(norm)
    if ctrl_match:
        ch = ctrl_match.group(1).upper()
        if ch == "?":
            return b"\x7f"
        code = ord(ch) & 0x1F
        return bytes([code])

    alt_match = _ALT_KEY_RE.match(key.strip())
    if alt_match:
        inner = encode_key_token(
            alt_match.group(1),
            application_cursor_keys=application_cursor_keys,
        )
        return b"\x1b" + inner

    raise ValueError(
        f"Unsupported key token: {key!r}. Supported keys include Enter, Tab, Esc, "
        "Up, Down, Left, Right, Home, End, PgUp, PgDn, Backspace, Delete, "
        "Ctrl+A..Ctrl+Z, F1..F12, or single characters."
    )


def encode_terminal_input(
    text: Optional[str] = None,
    keys: Optional[Sequence[str]] = None,
    *,
    application_cursor_keys: bool = False,
) -> bytes:
    """Encode optional raw text followed by optional named keystrokes into PTY bytes."""
    chunks: List[bytes] = []
    if text is not None:
        if not isinstance(text, str):
            raise ValueError("'text' must be a string when provided.")
        if text:
            chunks.append(text.encode("utf-8"))
    if keys is not None:
        if isinstance(keys, (str, bytes)) or not isinstance(keys, Iterable):
            raise ValueError("'keys' must be a list of key strings when provided.")
        for token in keys:
            chunks.append(
                encode_key_token(
                    token,
                    application_cursor_keys=application_cursor_keys,
                )
            )
    return b"".join(chunks)


# ── Pure-Python VT100 / ANSI Virtual Terminal Screen ─────────────────────────


class BuiltinVT100Screen:
    """Pure-Python stateful VT100/xterm virtual screen buffer.

    Supports primary and alternate screen buffers, cursor positioning (CUP/HVP,
    CUU/CUD/CUF/CUB, CHA/VPA, CNL/CPL), carriage returns, line feeds, scroll
    regions (DECSTBM), line/screen clearing (EL/ED/ECH/IL/DL/DCH/ICH), DECCKM
    application cursor mode tracking, and streaming escape-sequence parsing so
    chunk boundaries never leak partial ANSI sequences.
    """

    def __init__(self, cols: int = DEFAULT_PTY_COLS, rows: int = DEFAULT_PTY_ROWS) -> None:
        self.cols, self.rows = _clamp_dimensions(cols, rows)
        self._grid: List[List[str]] = self._blank_grid(self.rows, self.cols)
        self._alt_grid: Optional[List[List[str]]] = None
        self._saved_primary_cursor: Tuple[int, int] = (0, 0)
        self._saved_cursor: Tuple[int, int] = (0, 0)
        self.cursor_row: int = 0
        self.cursor_col: int = 0
        self._pending_wrap: bool = False
        self._scroll_top: int = 0
        self._scroll_bottom: int = self.rows - 1
        self.application_cursor_keys: bool = False

        # Streaming parser state
        self._state: str = "ground"
        self._csi_buf: List[str] = []
        self._osc_esc: bool = False

    @staticmethod
    def _blank_row(cols: int) -> List[str]:
        return [" "] * cols

    @classmethod
    def _blank_grid(cls, rows: int, cols: int) -> List[List[str]]:
        return [cls._blank_row(cols) for _ in range(rows)]

    def reset(self) -> None:
        self._grid = self._blank_grid(self.rows, self.cols)
        self._alt_grid = None
        self.cursor_row = 0
        self.cursor_col = 0
        self._pending_wrap = False
        self._scroll_top = 0
        self._scroll_bottom = self.rows - 1
        self.application_cursor_keys = False
        self._state = "ground"
        self._csi_buf.clear()
        self._osc_esc = False

    def resize(self, rows: int, cols: int) -> None:
        new_cols, new_rows = _clamp_dimensions(cols, rows)
        if new_cols == self.cols and new_rows == self.rows:
            return

        def _resize_grid(grid: List[List[str]]) -> List[List[str]]:
            out: List[List[str]] = []
            for r in range(new_rows):
                if r < len(grid):
                    old_row = grid[r]
                    if new_cols <= len(old_row):
                        out.append(old_row[:new_cols])
                    else:
                        out.append(old_row + [" "] * (new_cols - len(old_row)))
                else:
                    out.append(self._blank_row(new_cols))
            return out

        self._grid = _resize_grid(self._grid)
        if self._alt_grid is not None:
            self._alt_grid = _resize_grid(self._alt_grid)
        self.cols = new_cols
        self.rows = new_rows
        self.cursor_row = min(self.rows - 1, max(0, self.cursor_row))
        self.cursor_col = min(self.cols - 1, max(0, self.cursor_col))
        self._pending_wrap = False
        self._scroll_top = 0
        self._scroll_bottom = self.rows - 1

    def _active_grid(self) -> List[List[str]]:
        return self._alt_grid if self._alt_grid is not None else self._grid

    def _scroll_up(self, count: int = 1) -> None:
        grid = self._active_grid()
        top = max(0, min(self._scroll_top, self.rows - 1))
        bot = max(top, min(self._scroll_bottom, self.rows - 1))
        span = bot - top + 1
        n = min(span, max(1, count))
        for r in range(top, bot + 1 - n):
            grid[r] = grid[r + n]
        for r in range(bot + 1 - n, bot + 1):
            grid[r] = self._blank_row(self.cols)

    def _scroll_down(self, count: int = 1) -> None:
        grid = self._active_grid()
        top = max(0, min(self._scroll_top, self.rows - 1))
        bot = max(top, min(self._scroll_bottom, self.rows - 1))
        span = bot - top + 1
        n = min(span, max(1, count))
        for r in range(bot, top + n - 1, -1):
            grid[r] = grid[r - n]
        for r in range(top, top + n):
            grid[r] = self._blank_row(self.cols)

    def _linefeed(self) -> None:
        self._pending_wrap = False
        if self.cursor_row == self._scroll_bottom:
            self._scroll_up(1)
        elif self.cursor_row < self.rows - 1:
            self.cursor_row += 1

    def _reverse_index(self) -> None:
        self._pending_wrap = False
        if self.cursor_row == self._scroll_top:
            self._scroll_down(1)
        elif self.cursor_row > 0:
            self.cursor_row -= 1

    def _put_char(self, ch: str) -> None:
        if self._pending_wrap:
            self.cursor_col = 0
            self._linefeed()
        grid = self._active_grid()
        grid[self.cursor_row][self.cursor_col] = ch
        if self.cursor_col >= self.cols - 1:
            self._pending_wrap = True
        else:
            self.cursor_col += 1

    def feed(self, text: str) -> None:
        """Feed decoded terminal characters into the VT100 state machine."""
        for ch in text:
            state = self._state
            if state == "ground":
                code = ord(ch)
                if ch == "\x1b":
                    self._state = "esc"
                elif ch == "\r":
                    self.cursor_col = 0
                    self._pending_wrap = False
                elif ch in ("\n", "\v", "\f"):
                    self._linefeed()
                elif ch == "\b":
                    self._pending_wrap = False
                    if self.cursor_col > 0:
                        self.cursor_col -= 1
                elif ch == "\t":
                    self._pending_wrap = False
                    next_stop = ((self.cursor_col // 8) + 1) * 8
                    self.cursor_col = min(self.cols - 1, next_stop)
                elif code < 0x20 or code == 0x7F:
                    # Ignore BEL, NUL, SO/SI, and non-printable control chars
                    continue
                else:
                    self._put_char(ch)

            elif state == "esc":
                if ch == "[":
                    self._csi_buf.clear()
                    self._state = "csi"
                elif ch == "]":
                    self._osc_esc = False
                    self._state = "osc"
                elif ch in ("P", "X", "^", "_"):
                    self._osc_esc = False
                    self._state = "st_string"
                elif ch in ("(", ")", "*", "+", "-", ".", "/"):
                    self._state = "charset"
                elif ch == "#":
                    self._state = "charset"
                else:
                    self._handle_esc_final(ch)
                    self._state = "ground"

            elif state == "charset":
                # Consume single designator byte (e.g. ESC ( B)
                self._state = "ground"

            elif state == "osc":
                if ch == "\x07":
                    self._state = "ground"
                elif self._osc_esc:
                    self._osc_esc = False
                    if ch == "\\":
                        self._state = "ground"
                    elif ch == "\x1b":
                        self._osc_esc = True
                elif ch == "\x1b":
                    self._osc_esc = True

            elif state == "st_string":
                if self._osc_esc:
                    self._osc_esc = False
                    if ch == "\\":
                        self._state = "ground"
                    elif ch == "\x1b":
                        self._osc_esc = True
                elif ch == "\x1b":
                    self._osc_esc = True

            elif state == "csi":
                code = ord(ch)
                if 0x40 <= code <= 0x7E:
                    params_raw = "".join(self._csi_buf)
                    self._csi_buf.clear()
                    self._state = "ground"
                    self._handle_csi(params_raw, ch)
                elif ch == "\x1b":
                    self._csi_buf.clear()
                    self._state = "esc"
                elif code < 0x20:
                    if ch == "\r":
                        self.cursor_col = 0
                        self._pending_wrap = False
                    elif ch in ("\n", "\v", "\f"):
                        self._linefeed()
                    elif ch == "\b" and self.cursor_col > 0:
                        self.cursor_col -= 1
                else:
                    self._csi_buf.append(ch)
                    if len(self._csi_buf) > 128:
                        self._csi_buf.clear()
                        self._state = "ground"

    def _handle_esc_final(self, ch: str) -> None:
        if ch == "M":
            self._reverse_index()
        elif ch == "D":
            self._linefeed()
        elif ch == "E":
            self.cursor_col = 0
            self._linefeed()
        elif ch == "7":
            self._saved_cursor = (self.cursor_row, self.cursor_col)
        elif ch == "8":
            r, c = self._saved_cursor
            self.cursor_row = min(self.rows - 1, max(0, r))
            self.cursor_col = min(self.cols - 1, max(0, c))
            self._pending_wrap = False
        elif ch == "c":
            self.reset()

    @staticmethod
    def _parse_csi_ints(raw: str, default: int = 1) -> List[int]:
        cleaned = raw.lstrip("?>=!")
        # Strip any trailing intermediate bytes (space..slash)
        cleaned = re.sub(r"[ -/]+$", "", cleaned)
        if not cleaned:
            return [default]
        parts = cleaned.split(";")
        out: List[int] = []
        for p in parts:
            sub = p.split(":", 1)[0].strip()
            if not sub:
                out.append(default)
            else:
                try:
                    out.append(int(sub))
                except ValueError:
                    out.append(default)
        return out

    def _handle_csi(self, raw: str, final: str) -> None:
        is_private = raw.startswith("?")
        grid = self._active_grid()

        if final in ("H", "f"):
            vals = self._parse_csi_ints(raw, default=1)
            r = vals[0] if len(vals) >= 1 else 1
            c = vals[1] if len(vals) >= 2 else 1
            self.cursor_row = min(self.rows - 1, max(0, r - 1))
            self.cursor_col = min(self.cols - 1, max(0, c - 1))
            self._pending_wrap = False

        elif final == "A":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_row = max(0, self.cursor_row - n)
            self._pending_wrap = False

        elif final in ("B", "e"):
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_row = min(self.rows - 1, self.cursor_row + n)
            self._pending_wrap = False

        elif final in ("C", "a"):
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_col = min(self.cols - 1, self.cursor_col + n)
            self._pending_wrap = False

        elif final == "D":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_col = max(0, self.cursor_col - n)
            self._pending_wrap = False

        elif final == "E":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_row = min(self.rows - 1, self.cursor_row + n)
            self.cursor_col = 0
            self._pending_wrap = False

        elif final == "F":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_row = max(0, self.cursor_row - n)
            self.cursor_col = 0
            self._pending_wrap = False

        elif final in ("G", "`"):
            c = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_col = min(self.cols - 1, c - 1)
            self._pending_wrap = False

        elif final == "d":
            r = max(1, self._parse_csi_ints(raw, 1)[0])
            self.cursor_row = min(self.rows - 1, r - 1)
            self._pending_wrap = False

        elif final == "J":
            mode = self._parse_csi_ints(raw, default=0)[0]
            self._pending_wrap = False
            if mode == 0:
                for c in range(self.cursor_col, self.cols):
                    grid[self.cursor_row][c] = " "
                for r in range(self.cursor_row + 1, self.rows):
                    grid[r] = self._blank_row(self.cols)
            elif mode == 1:
                for r in range(0, self.cursor_row):
                    grid[r] = self._blank_row(self.cols)
                for c in range(0, self.cursor_col + 1):
                    grid[self.cursor_row][c] = " "
            elif mode in (2, 3):
                for r in range(self.rows):
                    grid[r] = self._blank_row(self.cols)

        elif final == "K":
            mode = self._parse_csi_ints(raw, default=0)[0]
            self._pending_wrap = False
            row = grid[self.cursor_row]
            if mode == 0:
                for c in range(self.cursor_col, self.cols):
                    row[c] = " "
            elif mode == 1:
                for c in range(0, self.cursor_col + 1):
                    row[c] = " "
            elif mode == 2:
                grid[self.cursor_row] = self._blank_row(self.cols)

        elif final == "X":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            row = grid[self.cursor_row]
            for c in range(self.cursor_col, min(self.cols, self.cursor_col + n)):
                row[c] = " "

        elif final == "P":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            row = grid[self.cursor_row]
            del row[self.cursor_col : min(self.cols, self.cursor_col + n)]
            while len(row) < self.cols:
                row.append(" ")

        elif final == "@":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            row = grid[self.cursor_row]
            for _ in range(min(n, self.cols - self.cursor_col)):
                row.insert(self.cursor_col, " ")
            del row[self.cols :]

        elif final == "L":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            if self._scroll_top <= self.cursor_row <= self._scroll_bottom:
                bot = self._scroll_bottom
                for _ in range(min(n, bot - self.cursor_row + 1)):
                    del grid[bot]
                    grid.insert(self.cursor_row, self._blank_row(self.cols))

        elif final == "M":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            if self._scroll_top <= self.cursor_row <= self._scroll_bottom:
                bot = self._scroll_bottom
                for _ in range(min(n, bot - self.cursor_row + 1)):
                    del grid[self.cursor_row]
                    grid.insert(bot, self._blank_row(self.cols))

        elif final == "S":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self._scroll_up(n)

        elif final == "T":
            n = max(1, self._parse_csi_ints(raw, 1)[0])
            self._scroll_down(n)

        elif final == "r" and not is_private:
            vals = self._parse_csi_ints(raw, default=0)
            top = (vals[0] if len(vals) >= 1 and vals[0] > 0 else 1) - 1
            bot = (vals[1] if len(vals) >= 2 and vals[1] > 0 else self.rows) - 1
            top = max(0, min(self.rows - 1, top))
            bot = max(top, min(self.rows - 1, bot))
            self._scroll_top = top
            self._scroll_bottom = bot
            self.cursor_row = 0
            self.cursor_col = 0
            self._pending_wrap = False

        elif final == "s" and not is_private:
            self._saved_cursor = (self.cursor_row, self.cursor_col)

        elif final == "u" and not is_private:
            r, c = self._saved_cursor
            self.cursor_row = min(self.rows - 1, max(0, r))
            self.cursor_col = min(self.cols - 1, max(0, c))
            self._pending_wrap = False

        elif final in ("h", "l") and is_private:
            enable = final == "h"
            modes = self._parse_csi_ints(raw, default=0)
            for m in modes:
                if m == 1:
                    self.application_cursor_keys = enable
                elif m in (47, 1047, 1049):
                    if enable:
                        if m == 1049:
                            self._saved_primary_cursor = (self.cursor_row, self.cursor_col)
                        if self._alt_grid is None:
                            self._alt_grid = self._blank_grid(self.rows, self.cols)
                        if m == 1049:
                            self.cursor_row = 0
                            self.cursor_col = 0
                            self._pending_wrap = False
                    else:
                        self._alt_grid = None
                        if m == 1049:
                            r, c = self._saved_primary_cursor
                            self.cursor_row = min(self.rows - 1, max(0, r))
                            self.cursor_col = min(self.cols - 1, max(0, c))
                            self._pending_wrap = False

    def display_lines(self) -> List[str]:
        grid = self._active_grid()
        return ["".join(row).rstrip() for row in grid]

    def render_text(self) -> str:
        lines = self.display_lines()
        while lines and not lines[-1]:
            lines.pop()
        return _strip_ansi_clean("\n".join(lines))


class _VirtualTerminalBuffer:
    """Unified screen buffer wrapper using `pyte` if installed, else `BuiltinVT100Screen`."""

    def __init__(self, cols: int = DEFAULT_PTY_COLS, rows: int = DEFAULT_PTY_ROWS) -> None:
        self.cols, self.rows = _clamp_dimensions(cols, rows)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pyte_screen: Any = None
        self._pyte_stream: Any = None
        self._fallback: Optional[BuiltinVT100Screen] = None
        self._app_cursor_keys: bool = False
        self.backend: str = "builtin_vt100"

        if _HAS_PYTE:
            try:
                import pyte  # type: ignore[import-not-found]

                self._pyte_screen = pyte.Screen(self.cols, self.rows)
                self._pyte_stream = pyte.Stream(self._pyte_screen)
                self.backend = "pyte"
            except Exception:
                self._pyte_screen = None
                self._pyte_stream = None

        if self._pyte_screen is None:
            self._fallback = BuiltinVT100Screen(cols=self.cols, rows=self.rows)

    @property
    def application_cursor_keys(self) -> bool:
        if self._fallback is not None:
            return self._fallback.application_cursor_keys
        if self._pyte_screen is not None:
            try:
                import pyte.modes as pyte_modes  # type: ignore[import-not-found]

                return pyte_modes.DECCKM in getattr(self._pyte_screen, "mode", set())
            except Exception:
                return self._app_cursor_keys
        return self._app_cursor_keys

    def feed_bytes(self, data: bytes) -> None:
        if not data:
            return
        if b"\x1b[?1h" in data:
            self._app_cursor_keys = True
        elif b"\x1b[?1l" in data:
            self._app_cursor_keys = False
        text = self._decoder.decode(data, final=False)
        if not text:
            return
        if self._pyte_stream is not None:
            self._pyte_stream.feed(text)
        elif self._fallback is not None:
            self._fallback.feed(text)

    def resize(self, rows: int, cols: int) -> None:
        new_cols, new_rows = _clamp_dimensions(cols, rows)
        self.cols = new_cols
        self.rows = new_rows
        if self._pyte_screen is not None:
            self._pyte_screen.resize(lines=new_rows, columns=new_cols)
        elif self._fallback is not None:
            self._fallback.resize(rows=new_rows, cols=new_cols)

    @property
    def cursor(self) -> Dict[str, int]:
        if self._pyte_screen is not None:
            cur = self._pyte_screen.cursor
            return {
                "row": min(self.rows - 1, max(0, int(getattr(cur, "y", 0)))),
                "col": min(self.cols - 1, max(0, int(getattr(cur, "x", 0)))),
            }
        assert self._fallback is not None
        return {
            "row": self._fallback.cursor_row,
            "col": self._fallback.cursor_col,
        }

    def render_text(self) -> str:
        if self._pyte_screen is not None:
            lines = [str(line).rstrip() for line in self._pyte_screen.display]
            while lines and not lines[-1]:
                lines.pop()
            return _strip_ansi_clean("\n".join(lines))
        assert self._fallback is not None
        return self._fallback.render_text()


def _strip_ansi_clean(text: str) -> str:
    """Strip VT100/ANSI escape sequences using Rust native_accel when available."""
    from zelyr.engine.native_accel import strip_ansi_sequences

    return _RESIDUAL_ANSI_RE.sub("", strip_ansi_sequences(text))


# ── Managed PTY Session & Manager ────────────────────────────────────────────


@dataclass
class PTYSession:
    """Bookkeeping for a single live or recently exited interactive PTY session."""

    session_id: str
    command: str
    argv: List[str]
    cwd: str
    pid: int
    master_fd: int
    process: asyncio.subprocess.Process
    buffer: _VirtualTerminalBuffer
    created_at: float
    last_active_at: float
    name: Optional[str] = None
    master_closed: bool = False
    eof_reached: bool = False

    @property
    def rows(self) -> int:
        return self.buffer.rows

    @property
    def cols(self) -> int:
        return self.buffer.cols

    @property
    def exit_code(self) -> Optional[int]:
        return self.process.returncode

    @property
    def alive(self) -> bool:
        if self.process.returncode is not None:
            return False
        try:
            pid_done, status = os.waitpid(self.pid, os.WNOHANG)
            if pid_done == self.pid:
                return False
            _ = status
        except ChildProcessError:
            # Already reaped by asyncio child watcher
            return self.process.returncode is None
        except OSError:
            return False
        return True

    def touch(self) -> None:
        self.last_active_at = time.monotonic()

    def snapshot(self) -> Dict[str, Any]:
        alive = self.alive
        return {
            "session_id": self.session_id,
            "name": self.name,
            "command": self.command,
            "pid": self.pid,
            "alive": alive,
            "exit_code": self.process.returncode,
            "rows": self.rows,
            "cols": self.cols,
            "cursor": self.buffer.cursor,
            "screen_text": self.buffer.render_text(),
            "idle_seconds": round(max(0.0, time.monotonic() - self.last_active_at), 3),
            "backend": self.buffer.backend,
        }


class PTYSessionManager:
    """Lifecycle manager for concurrent interactive PTY sessions."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_CONCURRENT_PTY_SESSIONS,
        idle_ttl_seconds: float = DEFAULT_IDLE_TTL_SECONDS,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    ) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self.settle_seconds = max(0.02, float(settle_seconds))
        self._sessions: Dict[str, PTYSession] = {}
        self._transcripts: Dict[str, deque[Dict[str, Any]]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _summarize_screen(screen_text: str, *, max_lines: int = 2, max_chars: int = 160) -> str:
        lines = [line.strip() for line in (screen_text or "").splitlines() if line.strip()]
        if not lines:
            return "(empty screen)"
        tail = " | ".join(lines[-max_lines:])
        if len(tail) > max_chars:
            return tail[: max_chars - 1].rstrip() + "…"
        return tail

    def _record_transcript_event(
        self,
        session_id: str,
        event: str,
        *,
        detail: str = "",
        summary: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        entry: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "detail": detail,
            "summary": summary,
        }
        if extra:
            entry.update(extra)
        with self._lock:
            buf = self._transcripts.get(session_id)
            if buf is None:
                buf = deque(maxlen=DEFAULT_TRANSCRIPT_MAXLEN)
                self._transcripts[session_id] = buf
            buf.append(entry)

    def get_transcript(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Return up to `limit` most recent transcript events for an active `session_id` or `name`."""
        sess = self._get_session(session_id)
        with self._lock:
            buf = self._transcripts.get(sess.session_id)
            if buf is None:
                raise PTYSessionNotFoundError(
                    f"No active PTY session found matching session_id or name {session_id!r}."
                )
            entries = list(buf)
        lim = int(limit)
        if lim <= 0:
            return []
        return entries[-lim:]

    def export_transcript(
        self,
        session_id: str,
        output_path: Optional[Union[str, Path]] = None,
        config_dir: Optional[Union[str, Path]] = None,
        *,
        limit: int = DEFAULT_TRANSCRIPT_MAXLEN,
    ) -> Path:
        """Export recorded transcript events and final screen snapshot as a Markdown file (0o600)."""
        entries = self.get_transcript(session_id, limit=limit)
        snap = self.read_sync(session_id)
        sid = str(snap.get("session_id") or session_id)
        safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "_", sid).strip("._-") or "pty_session"
        now_utc = datetime.now(timezone.utc)

        if output_path is not None and str(output_path).strip():
            dest = Path(str(output_path).strip()).expanduser()
            if not dest.is_absolute():
                dest = Path.cwd() / dest
            dest.parent.mkdir(parents=True, exist_ok=True)
        else:
            if config_dir is not None and str(config_dir).strip():
                cfg_root = Path(str(config_dir).strip()).expanduser()
            else:
                from zelyr.config import get_config_dir

                cfg_root = get_config_dir()
            transcripts_dir = cfg_root / "pty_transcripts"
            transcripts_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(transcripts_dir, 0o700)
            except OSError:
                pass
            stamp = now_utc.strftime("%Y%m%d-%H%M%S")
            dest = transcripts_dir / f"{safe_sid}-{stamp}.md"

        status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
        cur = snap.get("cursor") or {}
        lines = [
            f"# PTY Session Transcript: {sid}",
            "",
            f"- **Command:** `{snap.get('command', '')}`",
            f"- **Status:** {status_lbl}",
            f"- **Dimensions:** {snap.get('cols', 0)}x{snap.get('rows', 0)} (cursor={cur.get('row', 0)},{cur.get('col', 0)})",
            f"- **Exported At (UTC):** {now_utc.isoformat()}",
            f"- **Recorded Events:** {len(entries)}",
            "",
            "## Event Timeline",
            "",
        ]
        if not entries:
            lines.append("_No recorded events._")
        else:
            for ev in entries:
                ts = ev.get("timestamp", "")
                ev_name = ev.get("event", "?")
                detail = ev.get("detail", "")
                summary = ev.get("summary") or ""
                entry_line = f"- `{ts}` **{ev_name}** {detail}".rstrip()
                if summary:
                    entry_line += f" — `{summary}`"
                lines.append(entry_line)

        screen_txt = str(snap.get("screen_text") or "").rstrip("\n") or "(empty screen)"
        lines.extend(
            [
                "",
                "## Final Screen Snapshot",
                "",
                "```text",
                screen_txt,
                "```",
                "",
            ]
        )
        payload = "\n".join(lines)

        tmp_name = f".{dest.name}.{secrets.token_hex(6)}.tmp"
        tmp_path = dest.parent / tmp_name
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, dest)
            os.chmod(dest, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return dest

    def distill_to_skill(
        self,
        session_id: str,
        skill_name: Optional[str] = None,
        config_dir: Optional[Union[str, Path]] = None,
        *,
        limit: int = DEFAULT_TRANSCRIPT_MAXLEN,
    ) -> Path:
        """Distill a recorded PTY session transcript into ``<config_dir>/skills/<slug>/SKILL.md``."""
        import json as _json

        entries = self.get_transcript(session_id, limit=limit)
        sess = self.get_session(session_id)
        sid = sess.session_id

        if skill_name is not None and str(skill_name).strip():
            raw_slug = str(skill_name).strip().lower()
            slug = re.sub(r"[^a-z0-9_-]+", "-", raw_slug).strip("-_")
            if not slug:
                raise ValueError(f"Invalid skill_name {skill_name!r}: must contain alphanumeric characters.")
        elif sess.name:
            slug = re.sub(r"[^a-z0-9_-]+", "-", sess.name.lower()).strip("-_") or f"pty-{sid}"
        else:
            cmd_stem = Path(sess.command or "pty").stem.lower()
            cmd_slug = re.sub(r"[^a-z0-9_-]+", "-", cmd_stem).strip("-_") or "pty"
            short_id = re.sub(r"[^a-z0-9_-]+", "", sid.removeprefix("pty_").lower())[:8] or "session"
            slug = f"{cmd_slug}-session-{short_id}"

        if config_dir is not None and str(config_dir).strip():
            cfg_root = Path(str(config_dir).strip()).expanduser()
        else:
            from zelyr.config import get_config_dir

            cfg_root = get_config_dir()

        skills_root = cfg_root / "skills"
        skills_root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(skills_root, 0o700)
        except OSError:
            pass
        skill_dir = skills_root / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(skill_dir, 0o700)
        except OSError:
            pass
        target = skill_dir / "SKILL.md"

        exec_command = str(sess.argv[0]) if sess.argv else _redact_secret_text(sess.command or "terminal")
        raw_cmd_args = list(sess.argv[1:]) if len(sess.argv) > 1 else []
        cmd_args = _redact_secret_args(raw_cmd_args)
        cmd_basename = Path(exec_command or "terminal").name
        cmd_stem = Path(exec_command or "terminal").stem
        desc = f"Replay recorded PTY workflow for {cmd_basename} ({len(entries)} step(s))."
        triggers = f"pty, {cmd_stem}, {slug}"
        lines = [
            "---",
            f"name: {slug}",
            f"description: {_json.dumps(desc)}",
            f"triggers: {_json.dumps(triggers)}",
            "---",
            "",
            f"# {slug}",
            "",
            "## Goal",
            "",
            f"Replay and verify the `{cmd_basename}` PTY workflow distilled from session `{sid}` ({sess.cols}x{sess.rows}).",
            "",
            "## Steps",
            "",
        ]
        trajectory: List[Dict[str, Any]] = []
        step_num = 1
        has_open = any(ev.get("event") == "open" for ev in entries)
        if not has_open:
            lines.append(
                f"{step_num}. **Open PTY session:** `interact_with_terminal(action=\"open\", "
                f"command={exec_command!r}, args={cmd_args!r}, cols={sess.cols}, rows={sess.rows})`"
            )
            trajectory.append(
                {
                    "action": "open",
                    "command": exec_command,
                    "args": cmd_args,
                    "cols": sess.cols,
                    "rows": sess.rows,
                }
            )
            step_num += 1
        last_marker = ""
        for ev in entries:
            ev_name = str(ev.get("event") or "").lower()
            detail = _redact_secret_text(str(ev.get("detail") or "").strip())
            summary = _redact_secret_text(str(ev.get("summary") or "").strip())
            if summary and summary != "(empty screen)":
                last_marker = summary
            if ev_name == "open":
                line = (
                    f"{step_num}. **Open PTY session:** `interact_with_terminal(action=\"open\", "
                    f"command={exec_command!r}, args={cmd_args!r}, cols={sess.cols}, rows={sess.rows})`"
                )
                step_obj: Dict[str, Any] = {
                    "action": "open",
                    "command": exec_command,
                    "args": cmd_args,
                    "cols": sess.cols,
                    "rows": sess.rows,
                }
            elif ev_name == "send":
                line = f"{step_num}. **Send input:** `interact_with_terminal(action=\"send\", ...)` ({detail})"
                raw_text = ev.get("text")
                raw_keys = ev.get("keys")
                step_obj = {
                    "action": "send",
                    "inputs": _redact_secret_text(raw_text) if raw_text is not None else "",
                    "keys": [str(k) for k in raw_keys] if isinstance(raw_keys, list) else [],
                }
            elif ev_name == "resize":
                line = f"{step_num}. **Resize terminal:** `interact_with_terminal(action=\"resize\", ...)` ({detail})"
                step_obj = {
                    "action": "resize",
                    "cols": int(ev.get("cols") or sess.cols),
                    "rows": int(ev.get("rows") or sess.rows),
                }
            elif ev_name == "close":
                line = f"{step_num}. **Close PTY session:** `interact_with_terminal(action=\"close\")` ({detail})"
                step_obj = {"action": "close"}
            else:
                line = f"{step_num}. **{ev_name or 'step'}:** {detail}"
                step_obj = {"action": ev_name or "step", "detail": detail}
            if summary and summary != "(empty screen)":
                step_obj["expected"] = summary
            trajectory.append(step_obj)
            if summary:
                line += f"\n   - Screen checkpoint: `{summary}`"
            lines.append(line)
            step_num += 1

        verification_note = (
            f"Confirm terminal output displays expected marker `{last_marker}` and session exits or settles cleanly."
            if last_marker
            else f"Confirm `{cmd_basename}` settles cleanly with expected prompt/status."
        )
        trajectory_json = _json.dumps(trajectory, ensure_ascii=False, indent=2)
        lines.extend(
            [
                "",
                "## Verification",
                "",
                f"- {verification_note}",
                "",
                "## Cached Trajectory",
                "",
                "```json",
                trajectory_json,
                "```",
                "",
                "## Usage",
                "",
                f"- Run on a schedule with `/routine add {slug} \"<schedule>\"`.",
                "",
            ]
        )
        payload = "\n".join(lines)

        tmp_name = f".{target.name}.{secrets.token_hex(6)}.tmp"
        tmp_path = skill_dir / tmp_name
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            os.chmod(target, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target

    def has_active_sessions(self) -> bool:
        with self._lock:
            return any(sess.alive for sess in self._sessions.values())

    def _get_session(self, session_id: str) -> PTYSession:
        needle = str(session_id or "").strip()
        if not needle:
            raise PTYSessionNotFoundError("'session_id' must be a non-empty string.")
        with self._lock:
            sess = self._sessions.get(needle)
            if sess is None:
                for candidate in self._sessions.values():
                    if candidate.name == needle:
                        sess = candidate
                        break
        if sess is None:
            raise PTYSessionNotFoundError(
                f"No active PTY session found matching session_id or name {needle!r}."
            )
        return sess

    def get_session(self, session_id: str) -> PTYSession:
        return self._get_session(session_id)

    def cleanup_idle_sessions(self, *, now: Optional[float] = None) -> List[str]:
        """Close and evict any PTY sessions idle longer than `idle_ttl_seconds`."""
        ts = float(now if now is not None else time.monotonic())
        expired_ids: List[str] = []
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if (ts - sess.last_active_at) > self.idle_ttl_seconds:
                    expired_ids.append(sid)
        for sid in expired_ids:
            self.close(sid)
        return expired_ids

    def _allocate_session_id_locked(self, requested_id: Optional[str] = None) -> str:
        if requested_id is not None and str(requested_id).strip():
            cand = str(requested_id).strip()
            if not _SESSION_ID_RE.match(cand):
                raise PTYSessionError(
                    f"Invalid session_id {cand!r}: use 1-64 alphanumeric, '_', '-', or '.' characters."
                )
            if cand in self._sessions or any(s.name == cand for s in self._sessions.values()):
                raise PTYSessionError(f"PTY session {cand!r} already exists.")
            return cand
        while True:
            cand = f"pty_{secrets.token_hex(4)}"
            if cand not in self._sessions and not any(s.name == cand for s in self._sessions.values()):
                return cand

    async def open_session(
        self,
        command: str,
        *,
        args: Optional[Sequence[str]] = None,
        cwd: Optional[str] = None,
        cols: Optional[int] = None,
        rows: Optional[int] = None,
        timeout: Optional[float] = None,
        session_id: Optional[str] = None,
        name: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        wait_for: Optional[str] = None,
        wait_regex: bool = False,
    ) -> Dict[str, Any]:
        """Spawn a persistent interactive PTY subprocess and return initial settled screen."""
        self._validate_wait_for(wait_for, wait_regex)
        self.cleanup_idle_sessions()

        clean_name: Optional[str] = None
        if name is not None:
            cand_name = str(name).strip()
            if cand_name:
                if not _SESSION_ID_RE.match(cand_name):
                    raise ValueError(
                        f"Invalid session name {cand_name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$."
                    )
                clean_name = cand_name
            elif str(name) != "":
                raise ValueError("Invalid session name: cannot be whitespace only.")

        cmd_raw = str(command or "").strip()
        if not cmd_raw:
            raise PTYSessionError("'command' must be a non-empty string for action='open'.")

        if args is not None:
            if isinstance(args, (str, bytes)) or not isinstance(args, Iterable):
                raise PTYSessionError("'args' must be a list of argument strings when provided.")
            argv = [cmd_raw, *[str(a) for a in args]]
            display_cmd = " ".join(shlex.quote(part) for part in argv)
        else:
            try:
                argv = shlex.split(cmd_raw)
            except ValueError as exc:
                raise PTYSessionError(f"Failed to parse command {cmd_raw!r}: {exc}") from exc
            if not argv:
                raise PTYSessionError("'command' resolved to empty argv.")
            display_cmd = cmd_raw

        exe = argv[0]
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else os.getcwd()
        if not os.path.isdir(resolved_cwd):
            raise PTYSessionError(f"Working directory does not exist: {resolved_cwd}")

        if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
            exe_candidate = Path(exe)
            if not exe_candidate.is_absolute():
                exe_candidate = (Path(resolved_cwd) / exe_candidate).resolve()
            if not exe_candidate.exists():
                raise PTYSessionError(f"Executable not found: {exe}")
            argv[0] = str(exe_candidate)
        else:
            which_exe = shutil.which(exe)
            if which_exe is None:
                raise PTYSessionError(f"Executable not found in PATH: {exe}")
            argv[0] = which_exe

        eff_cols, eff_rows = _clamp_dimensions(cols, rows)
        eff_timeout = _clamp_timeout(timeout, DEFAULT_READ_TIMEOUT)

        with self._lock:
            # Reap dead sessions first if at capacity so finished sessions don't block new opens
            if len(self._sessions) >= self.max_sessions:
                dead_ids = [sid for sid, s in self._sessions.items() if not s.alive]
                for dead_id in dead_ids:
                    self.close(dead_id)
            if len(self._sessions) >= self.max_sessions:
                raise PTYSessionLimitError(
                    f"Maximum concurrent PTY sessions ({self.max_sessions}) reached. "
                    "Close an active session before opening another."
                )
            if clean_name is not None:
                for existing in self._sessions.values():
                    if existing.name == clean_name or existing.session_id == clean_name:
                        raise ValueError(
                            f"Active PTY session already uses name {clean_name!r}."
                        )
            sid = self._allocate_session_id_locked(session_id)
            if clean_name is not None and sid == clean_name:
                raise ValueError(f"Session name {clean_name!r} conflicts with session_id.")

        master_fd = -1
        slave_fd = -1
        try:
            master_fd, slave_fd = pty.openpty()
            _set_winsize(slave_fd, eff_rows, eff_cols)
            os.set_blocking(master_fd, False)

            child_env = os.environ.copy()
            child_env.pop("CI", None)
            # Do NOT export static COLUMNS/LINES env vars: programs (shutil.get_terminal_size,
            # ncurses, rich, click) prioritize COLUMNS/LINES over live TIOCGWINSZ on resize!
            child_env.pop("COLUMNS", None)
            child_env.pop("LINES", None)
            if child_env.get("TERM") in (None, "", "dumb"):
                child_env["TERM"] = "xterm-256color"
            else:
                child_env.setdefault("TERM", "xterm-256color")
            child_env.setdefault("COLORTERM", "truecolor")
            if env:
                for k, v in env.items():
                    child_env[str(k)] = str(v)

            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=resolved_cwd,
                env=child_env,
                start_new_session=True,
                preexec_fn=_make_controlling_tty,
            )
            os.close(slave_fd)
            slave_fd = -1
        except Exception:
            if slave_fd >= 0:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass
            if master_fd >= 0:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            raise

        now = time.monotonic()
        sess = PTYSession(
            session_id=sid,
            name=clean_name,
            command=display_cmd,
            argv=argv,
            cwd=resolved_cwd,
            pid=int(proc.pid),
            master_fd=master_fd,
            process=proc,
            buffer=_VirtualTerminalBuffer(cols=eff_cols, rows=eff_rows),
            created_at=now,
            last_active_at=now,
        )
        with self._lock:
            self._sessions[sid] = sess
            self._transcripts[sid] = deque(maxlen=DEFAULT_TRANSCRIPT_MAXLEN)

        await self._drain_until_settled(
            sess,
            timeout=eff_timeout,
            wait_for_first_byte=True,
        )
        if wait_for is not None:
            await self._wait_for_screen(
                sess,
                wait_for,
                wait_regex,
                timeout=eff_timeout,
            )
        snap = self._wait_snapshot(sess, wait_for, wait_regex)
        self._record_transcript_event(
            sid,
            "open",
            detail=(
                f"name={clean_name} command={display_cmd} size={eff_cols}x{eff_rows}"
                if clean_name
                else f"command={display_cmd} size={eff_cols}x{eff_rows}"
            ),
            summary=self._summarize_screen(snap.get("screen_text", "")),
            extra={
                "command": display_cmd,
                "cols": eff_cols,
                "rows": eff_rows,
                **({"name": clean_name} if clean_name else {}),
            },
        )
        return snap

    async def send(
        self,
        session_id: str,
        *,
        text: Optional[str] = None,
        keys: Optional[Sequence[str]] = None,
        timeout: Optional[float] = None,
        wait_for: Optional[str] = None,
        wait_regex: bool = False,
    ) -> Dict[str, Any]:
        """Write encoded text and/or special keystrokes to `session_id` and await settled screen."""
        self._validate_wait_for(wait_for, wait_regex)
        self.cleanup_idle_sessions()
        sess = self.get_session(session_id)
        if sess.master_closed:
            raise PTYSessionError(f"PTY session {sess.session_id!r} is already closed.")

        payload = encode_terminal_input(
            text=text,
            keys=keys,
            application_cursor_keys=sess.buffer.application_cursor_keys,
        )
        if not payload:
            raise PTYSessionError("action='send' requires non-empty 'text' or 'keys'.")

        # Drain any pending unread output prior to sending input
        self._drain_available_nonblocking(sess)

        await self._write_all(sess, payload)
        sess.touch()

        eff_timeout = _clamp_timeout(timeout, DEFAULT_READ_TIMEOUT)
        await self._drain_until_settled(
            sess,
            timeout=eff_timeout,
            wait_for_first_byte=True,
        )
        if wait_for is not None:
            await self._wait_for_screen(
                sess,
                wait_for,
                wait_regex,
                timeout=eff_timeout,
            )
        snap = self._wait_snapshot(sess, wait_for, wait_regex)
        detail_parts: List[str] = []
        if text:
            detail_parts.append(f"text={text!r}")
        if keys:
            detail_parts.append(f"keys={list(keys)}")
        self._record_transcript_event(
            sess.session_id,
            "send",
            detail=" ".join(detail_parts) or "input",
            summary=(
                f"exited({snap.get('exit_code')})"
                if not snap.get("alive")
                else self._summarize_screen(snap.get("screen_text", ""))
            ),
            extra={
                "text": text,
                "keys": list(keys) if keys is not None else None,
                "alive": snap.get("alive"),
                "exit_code": snap.get("exit_code"),
            },
        )
        return snap

    async def read(
        self,
        session_id: str,
        *,
        timeout: Optional[float] = None,
        wait_for: Optional[str] = None,
        wait_regex: bool = False,
    ) -> Dict[str, Any]:
        """Read current virtual terminal screen for `session_id` without sending input."""
        self._validate_wait_for(wait_for, wait_regex)
        self.cleanup_idle_sessions()
        sess = self.get_session(session_id)
        eff_timeout = _clamp_timeout(timeout, DEFAULT_READ_TIMEOUT)
        await self._drain_until_settled(
            sess,
            timeout=eff_timeout,
            wait_for_first_byte=False,
        )
        if wait_for is not None:
            await self._wait_for_screen(
                sess,
                wait_for,
                wait_regex,
                timeout=eff_timeout,
            )
        sess.touch()
        return self._wait_snapshot(sess, wait_for, wait_regex)

    def read_sync(self, session_id: str) -> Dict[str, Any]:
        """Synchronously drain buffered PTY output and return the current screen snapshot."""
        self.cleanup_idle_sessions()
        sess = self.get_session(session_id)
        self._drain_available_nonblocking(sess)
        sess.touch()
        return sess.snapshot()

    @staticmethod
    def _run_coro_sync(coro: Any) -> Dict[str, Any]:
        """Execute a PTY coroutine from sync code whether or not a loop is running."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    def open_session_sync(
        self,
        command: str,
        args: Optional[Sequence[str]] = None,
        cwd: Optional[str] = None,
        cols: int = DEFAULT_PTY_COLS,
        rows: int = DEFAULT_PTY_ROWS,
        name: Optional[str] = None,
        wait_for: Optional[str] = None,
        wait_regex: bool = False,
        timeout: float = DEFAULT_READ_TIMEOUT,
    ) -> Dict[str, Any]:
        """Synchronously open a PTY session and return its initial settled snapshot."""
        coro = self.open_session(
            command=command,
            args=list(args) if args is not None else None,
            cwd=cwd,
            cols=cols,
            rows=rows,
            name=name,
            timeout=timeout,
            wait_for=wait_for,
            wait_regex=wait_regex,
        )
        return self._run_coro_sync(coro)

    def send_sync(
        self,
        session_id: str,
        text: Optional[str] = None,
        keys: Optional[Sequence[str]] = None,
        wait_for: Optional[str] = None,
        wait_regex: bool = False,
        timeout: float = DEFAULT_READ_TIMEOUT,
    ) -> Dict[str, Any]:
        """Synchronously send text/keys to `session_id` and return the settled screen snapshot."""
        coro = self.send(
            session_id,
            text=text,
            keys=keys,
            timeout=timeout,
            wait_for=wait_for,
            wait_regex=wait_regex,
        )
        return self._run_coro_sync(coro)

    async def resize(
        self,
        session_id: str,
        *,
        cols: int,
        rows: int,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Update TIOCSWINSZ and virtual terminal dimensions for `session_id`."""
        self.cleanup_idle_sessions()
        sess = self.get_session(session_id)
        eff_cols, eff_rows = _clamp_dimensions(cols, rows)
        sess.buffer.resize(rows=eff_rows, cols=eff_cols)
        if not sess.master_closed:
            try:
                _set_winsize(sess.master_fd, eff_rows, eff_cols)
            except OSError as exc:
                logger.debug("TIOCSWINSZ failed for %s: %s", sess.session_id, exc)
            if sess.alive:
                try:
                    os.killpg(sess.pid, signal.SIGWINCH)
                except OSError:
                    pass
        sess.touch()
        eff_timeout = _clamp_timeout(timeout, 0.5)
        await self._drain_until_settled(
            sess,
            timeout=eff_timeout,
            wait_for_first_byte=False,
        )
        snap = sess.snapshot()
        self._record_transcript_event(
            sess.session_id,
            "resize",
            detail=f"size={eff_cols}x{eff_rows}",
            summary=self._summarize_screen(snap.get("screen_text", "")),
            extra={"cols": eff_cols, "rows": eff_rows},
        )
        return snap

    def resize_sync(
        self,
        session_id: str,
        cols: int,
        rows: int,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Synchronously update TIOCSWINSZ and virtual terminal dimensions for `session_id`."""
        coro = self.resize(
            session_id,
            cols=cols,
            rows=rows,
            timeout=timeout,
        )
        return self._run_coro_sync(coro)

    def list_sessions(self) -> List[Dict[str, Any]]:
        """Return summary metadata for all tracked PTY sessions."""
        self.cleanup_idle_sessions()
        now = time.monotonic()
        items: List[Dict[str, Any]] = []
        with self._lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            self._drain_available_nonblocking(sess)
            items.append(
                {
                    "session_id": sess.session_id,
                    "name": sess.name,
                    "command": sess.command,
                    "pid": sess.pid,
                    "cwd": sess.cwd,
                    "alive": sess.alive,
                    "exit_code": sess.exit_code,
                    "rows": sess.rows,
                    "cols": sess.cols,
                    "idle_seconds": round(max(0.0, now - sess.last_active_at), 3),
                }
            )
        return items

    def close(self, session_id: str) -> Dict[str, Any]:
        """Synchronously terminate the PTY session's process group and close FDs cleanly."""
        needle = str(session_id or "").strip()
        if not needle:
            raise PTYSessionNotFoundError("'session_id' must be a non-empty string.")
        with self._lock:
            sess = self._sessions.pop(needle, None)
            if sess is None:
                for key, candidate in list(self._sessions.items()):
                    if candidate.name == needle:
                        sess = self._sessions.pop(key)
                        break
        if sess is None:
            raise PTYSessionNotFoundError(
                f"No active PTY session found matching session_id or name {needle!r}."
            )
        canonical_sid = sess.session_id
        self._record_transcript_event(
            canonical_sid,
            "close",
            detail="session closed",
            summary=f"exit_code={sess.exit_code}",
            extra={"exit_code": sess.exit_code},
        )
        with self._lock:
            self._transcripts.pop(canonical_sid, None)
        return self._teardown_session(sess)

    def close_all(self) -> int:
        """Close every tracked PTY session, reaping child process groups and FDs."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._transcripts.clear()
        for sess in sessions:
            try:
                self._teardown_session(sess)
            except Exception as exc:
                logger.debug("Error closing PTY session %s: %s", sess.session_id, exc)
        return len(sessions)

    def _teardown_session(self, sess: PTYSession) -> Dict[str, Any]:
        # Revoke any policy session approval associated with this session_id
        try:
            from zelyr.engine.execution_policy import revoke_approved_pty_session

            revoke_approved_pty_session(sess.session_id)
            if sess.name:
                revoke_approved_pty_session(sess.name)
        except Exception:
            pass

        # 1. Close master_fd first (delivers SIGHUP/EOF to foreground process group on slave)
        if not sess.master_closed and sess.master_fd >= 0:
            sess.master_closed = True
            try:
                loop = asyncio.get_running_loop()
                loop.remove_reader(sess.master_fd)
            except Exception:
                pass
            try:
                os.close(sess.master_fd)
            except OSError:
                pass

        # 2. Terminate entire child process group (SIGTERM -> grace -> SIGKILL)
        pgid = sess.pid
        if self._is_pgid_or_pid_alive(sess):
            for sig in (signal.SIGHUP, signal.SIGTERM):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    break
                except OSError:
                    try:
                        sess.process.terminate()
                    except Exception:
                        pass

            deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
            while time.monotonic() < deadline:
                if not self._is_pgid_or_pid_alive(sess):
                    break
                time.sleep(0.02)

            if self._is_pgid_or_pid_alive(sess):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    try:
                        sess.process.kill()
                    except Exception:
                        pass
                kill_deadline = time.monotonic() + 0.3
                while time.monotonic() < kill_deadline:
                    if not self._is_pgid_or_pid_alive(sess):
                        break
                    time.sleep(0.01)

        return {
            "session_id": sess.session_id,
            "closed": True,
            "pid": sess.pid,
            "exit_code": sess.process.returncode,
        }

    @staticmethod
    def _is_pgid_or_pid_alive(sess: PTYSession) -> bool:
        try:
            pid_done, _ = os.waitpid(sess.pid, os.WNOHANG)
            if pid_done == sess.pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass

        if sess.process.returncode is not None:
            # Also check if any process remains in the child's process group
            try:
                os.killpg(sess.pid, 0)
                return True
            except OSError:
                return False

        try:
            os.killpg(sess.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    async def _write_all(self, sess: PTYSession, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        deadline = time.monotonic() + 3.0
        while offset < len(view):
            if sess.master_closed:
                raise PTYSessionError(f"PTY session {sess.session_id!r} closed during write.")
            try:
                written = os.write(sess.master_fd, view[offset:])
                if written == 0:
                    await asyncio.sleep(0.01)
                else:
                    offset += written
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise PTYSessionError(f"Timed out writing input to PTY session {sess.session_id!r}.")
                await asyncio.sleep(0.01)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    sess.eof_reached = True
                    raise PTYSessionError(
                        f"PTY session {sess.session_id!r} process has already exited."
                    ) from exc
                raise

    def _drain_available_nonblocking(self, sess: PTYSession) -> int:
        """Drain all currently buffered bytes from `sess.master_fd` without blocking."""
        if sess.master_closed or sess.eof_reached:
            return 0
        total = 0
        while True:
            try:
                chunk = os.read(sess.master_fd, 65536)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EIO, errno.EBADF):
                    sess.eof_reached = True
                    break
                raise
            if not chunk:
                sess.eof_reached = True
                break
            total += len(chunk)
            sess.buffer.feed_bytes(chunk)
        return total

    @staticmethod
    def _validate_wait_for(wait_for: Optional[str], wait_regex: bool) -> None:
        if wait_for is None:
            return
        if not isinstance(wait_for, str) or not wait_for:
            raise PTYSessionError("'wait_for' must be a non-empty string when provided.")
        if wait_regex:
            try:
                re.compile(wait_for)
            except re.error as exc:
                raise PTYSessionError(f"Invalid wait_regex pattern {wait_for!r}: {exc}") from exc

    @staticmethod
    def _screen_matches(sess: PTYSession, wait_for: str, wait_regex: bool) -> bool:
        text = sess.buffer.render_text()
        if wait_regex:
            return re.search(wait_for, text) is not None
        return wait_for in text

    def _wait_snapshot(
        self,
        sess: PTYSession,
        wait_for: Optional[str],
        wait_regex: bool,
    ) -> Dict[str, Any]:
        snap = sess.snapshot()
        if wait_for is not None:
            snap["wait_for"] = wait_for
            snap["matched"] = self._screen_matches(sess, wait_for, wait_regex)
        return snap

    async def _wait_for_screen(
        self,
        sess: PTYSession,
        wait_for: str,
        wait_regex: bool,
        *,
        timeout: float,
    ) -> None:
        """Poll the rendered screen until `wait_for` matches, the process exits, or timeout."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            self._drain_available_nonblocking(sess)
            if self._screen_matches(sess, wait_for, wait_regex):
                return
            if not sess.alive or sess.eof_reached or sess.master_closed:
                await self._try_reap_process_async(sess)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.02, remaining))

    async def _drain_until_settled(
        self,
        sess: PTYSession,
        *,
        timeout: float,
        wait_for_first_byte: bool,
    ) -> None:
        """Drain PTY stdout until output settles for `settle_seconds` or `timeout` elapses."""
        if sess.master_closed or sess.eof_reached:
            return

        start = time.monotonic()
        deadline = start + timeout
        settle = min(self.settle_seconds, timeout)
        initial_wait_cap = min(timeout, max(settle * 3.0, min(1.0, timeout)))

        saw_data = self._drain_available_nonblocking(sess) > 0
        last_data_at = time.monotonic() if saw_data else start
        if sess.eof_reached:
            await self._try_reap_process_async(sess)
            return

        loop = asyncio.get_running_loop()
        readable_event = asyncio.Event()
        reader_registered = False

        def _on_readable() -> None:
            readable_event.set()

        try:
            try:
                loop.add_reader(sess.master_fd, _on_readable)
                reader_registered = True
            except (NotImplementedError, PermissionError, OSError):
                reader_registered = False

            while True:
                now = time.monotonic()
                if now >= deadline:
                    self._drain_available_nonblocking(sess)
                    break

                if sess.eof_reached or sess.master_closed:
                    break

                if saw_data or not wait_for_first_byte:
                    quiet_for = now - last_data_at
                    if quiet_for >= settle:
                        break
                    wait_slice = min(deadline - now, settle - quiet_for)
                else:
                    # Waiting for initial output after open/send
                    if not sess.alive:
                        self._drain_available_nonblocking(sess)
                        break
                    elapsed = now - start
                    if elapsed >= initial_wait_cap:
                        break
                    wait_slice = min(
                        deadline - now,
                        initial_wait_cap - elapsed,
                        0.05,
                    )

                if reader_registered:
                    readable_event.clear()
                    # Re-check immediately after clearing event to avoid edge race
                    n_pre = self._drain_available_nonblocking(sess)
                    if n_pre > 0:
                        saw_data = True
                        last_data_at = time.monotonic()
                        continue
                    if sess.eof_reached:
                        break
                    try:
                        await asyncio.wait_for(readable_event.wait(), timeout=max(0.005, wait_slice))
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(min(0.015, max(0.005, wait_slice)))

                n = self._drain_available_nonblocking(sess)
                if n > 0:
                    saw_data = True
                    last_data_at = time.monotonic()
                elif not sess.alive and sess.eof_reached:
                    break
        finally:
            if reader_registered and not sess.master_closed:
                try:
                    loop.remove_reader(sess.master_fd)
                except Exception:
                    pass

        if sess.eof_reached or not sess.alive:
            await self._try_reap_process_async(sess)

    @staticmethod
    async def _try_reap_process_async(sess: PTYSession) -> None:
        if sess.process.returncode is not None:
            return
        try:
            await asyncio.wait_for(sess.process.wait(), timeout=0.05)
        except asyncio.TimeoutError:
            pass
        except Exception:
            pass


def extract_pty_subcommand_rest(raw_text: str, subcommand: str) -> str:
    """Return the raw argument tail of `/pty <subcommand> <rest>` preserving spaces/quotes."""
    stripped = str(raw_text or "").strip()
    if stripped.lower().startswith("/pty"):
        stripped = stripped[4:].lstrip()
    if stripped.lower().startswith(subcommand.lower()):
        stripped = stripped[len(subcommand) :].lstrip()
    return stripped


def parse_pty_open_command(raw_command: str) -> tuple[str, list[str], Optional[str]]:
    """Parse `[--name <alias>] <command...>` safely with `shlex.split`."""
    tokens = shlex.split(str(raw_command or ""))
    session_name: Optional[str] = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--name":
            if idx + 1 >= len(tokens) or not tokens[idx + 1].strip():
                raise ValueError("Usage: /pty open [--name <alias>] <command...>")
            session_name = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--name="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise ValueError("Usage: /pty open [--name <alias>] <command...>")
            session_name = val
            idx += 1
        else:
            break
    rest = tokens[idx:]
    if not rest:
        raise ValueError("Usage: /pty open [--name <alias>] <command...>")
    return rest[0], rest[1:], session_name


def parse_pty_send_command(raw_args: str) -> tuple[str, Optional[str], list[str]]:
    """Parse `<session_id> (<text> | --key <KeyName> | --keys <K1,K2,...>)` for `/pty send`."""
    head_tail = str(raw_args or "").strip().split(None, 1)
    if len(head_tail) < 2 or not head_tail[1].strip():
        raise ValueError("Usage: /pty send <session_id> <text|--key KeyName|--keys K1,K2,...>")
    session_id = head_tail[0]
    payload = head_tail[1].strip()

    def _split_csv_keys(raw_csv: str) -> list[str]:
        parts = [part.strip() for part in str(raw_csv).split(",")]
        if not parts or any(not part for part in parts):
            raise ValueError("Usage: /pty send <session_id> --keys <Key1,Key2,...> (non-empty keys required)")
        return parts

    if payload in ("--key", "--keys") or payload.startswith(("--key ", "--key=", "--keys ", "--keys=")):
        tokens = shlex.split(payload)
        keys: list[str] = []
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--key":
                if idx + 1 >= len(tokens) or not tokens[idx + 1]:
                    raise ValueError("Usage: /pty send <session_id> --key <KeyName>")
                keys.append(tokens[idx + 1])
                idx += 2
            elif tok.startswith("--key="):
                val = tok.split("=", 1)[1]
                if not val:
                    raise ValueError("Usage: /pty send <session_id> --key <KeyName>")
                keys.append(val)
                idx += 1
            elif tok == "--keys":
                if idx + 1 >= len(tokens) or not tokens[idx + 1].strip():
                    raise ValueError("Usage: /pty send <session_id> --keys <Key1,Key2,...>")
                keys.extend(_split_csv_keys(tokens[idx + 1]))
                idx += 2
            elif tok.startswith("--keys="):
                keys.extend(_split_csv_keys(tok.split("=", 1)[1]))
                idx += 1
            else:
                raise ValueError(f"Unexpected argument with --key/--keys: {tok}")
        if not keys:
            raise ValueError("Usage: /pty send <session_id> --key <KeyName>")
        return session_id, None, keys
    return session_id, payload, ["Enter"]


_DEFAULT_PTY_MANAGER: Optional[PTYSessionManager] = None
_DEFAULT_MANAGER_LOCK = threading.Lock()


def get_default_pty_manager() -> PTYSessionManager:
    """Return the process-wide singleton PTYSessionManager."""
    global _DEFAULT_PTY_MANAGER
    if _DEFAULT_PTY_MANAGER is None:
        with _DEFAULT_MANAGER_LOCK:
            if _DEFAULT_PTY_MANAGER is None:
                _DEFAULT_PTY_MANAGER = PTYSessionManager()
    return _DEFAULT_PTY_MANAGER


def get_default_pty_session_manager() -> PTYSessionManager:
    """Backwards-compatible alias for :func:`get_default_pty_manager`."""
    return get_default_pty_manager()


def _atexit_close_all_pty_sessions() -> None:
    mgr = _DEFAULT_PTY_MANAGER
    if mgr is not None:
        try:
            mgr.close_all()
        except Exception:
            pass


atexit.register(_atexit_close_all_pty_sessions)


__all__ = [
    "BuiltinVT100Screen",
    "DEFAULT_IDLE_TTL_SECONDS",
    "DEFAULT_PTY_COLS",
    "DEFAULT_PTY_ROWS",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_SETTLE_SECONDS",
    "DEFAULT_TRANSCRIPT_MAXLEN",
    "MAX_CONCURRENT_PTY_SESSIONS",
    "PTYSession",
    "PTYSessionError",
    "PTYSessionLimitError",
    "PTYSessionManager",
    "PTYSessionNotFoundError",
    "encode_key_token",
    "encode_terminal_input",
    "extract_pty_subcommand_rest",
    "get_default_pty_manager",
    "get_default_pty_session_manager",
    "get_winsize",
    "parse_pty_open_command",
    "parse_pty_send_command",
]
