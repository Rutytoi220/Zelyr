"""Terminal input compatibility shims.

Modern terminals (Kitty, Ghostty, WezTerm, Foot, ...) can report ``Alt``
combinations using the Kitty keyboard protocol (CSI-u), for example
``\\x1b[104;3u`` for ``Alt+h``.  prompt_toolkit does not understand those
sequences out of the box, so they are decoded as plain bracket text and the
``Alt+H/J/K/L`` key bindings never fire.

This module teaches prompt_toolkit's VT100 parser to treat the CSI-u Alt
sequences as ``Escape`` + the corresponding character, which is exactly the
same key tuple that ``ESC h`` produces on a traditional terminal.
"""

from __future__ import annotations

from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.keys import Keys

# CSI-u sequence -> (character).  Both lowercase and uppercase modifier 3
# (Alt) encodings are covered for h/j/k/l.
_CSI_U_ALT_KEYS: dict[str, str] = {
    "\x1b[104;3u": "h",
    "\x1b[104;3:1u": "h",
    "\x1b[72;3u": "H",
    "\x1b[72;3:1u": "H",
    "\x1b[106;3u": "j",
    "\x1b[106;3:1u": "j",
    "\x1b[74;3u": "J",
    "\x1b[74;3:1u": "J",
    "\x1b[107;3u": "k",
    "\x1b[107;3:1u": "k",
    "\x1b[75;3u": "K",
    "\x1b[75;3:1u": "K",
    "\x1b[108;3u": "l",
    "\x1b[108;3:1u": "l",
    "\x1b[76;3u": "L",
    "\x1b[76;3:1u": "L",
}


# CSI-u / modifyOtherKeys sequences for Shift+Enter and Ctrl+Enter.
# Decoded to (Keys.Escape, Keys.Enter) so they route to the newline handler
# without conflicting with plain Enter (\r) or bare Escape.
_MODIFIED_ENTER_SEQUENCES: tuple[str, ...] = (
    "\x1b[13;2u",
    "\x1b[13;2:1u",
    "\x1b[13;2;13u",
    "\x1b[13;2:1;13u",
    "\x1b[27;2;13~",
    "\x1b[13;5u",
    "\x1b[13;5:1u",
    "\x1b[13;5;13u",
    "\x1b[27;5;13~",
)


def install_alt_hjkl_sequences() -> None:
    """Register CSI-u Alt+H/J/K/L and modified Enter sequences with prompt_toolkit (idempotent)."""
    changed = False
    for sequence, char in _CSI_U_ALT_KEYS.items():
        if ANSI_SEQUENCES.get(sequence) != (Keys.Escape, char):
            ANSI_SEQUENCES[sequence] = (Keys.Escape, char)
            changed = True

    for sequence in _MODIFIED_ENTER_SEQUENCES:
        if ANSI_SEQUENCES.get(sequence) != (Keys.Escape, Keys.Enter):
            ANSI_SEQUENCES[sequence] = (Keys.Escape, Keys.Enter)
            changed = True

    if not changed:
        return

    # The parser caches whether a prefix can grow into a longer match.  Those
    # negative entries would hide the freshly added sequences, so drop them.
    try:
        from prompt_toolkit.input.vt100_parser import (
            _IS_PREFIX_OF_LONGER_MATCH_CACHE,
        )

        _IS_PREFIX_OF_LONGER_MATCH_CACHE.clear()
    except Exception:
        pass


# Importing the module should be enough to make the keys work.
install_alt_hjkl_sequences()
