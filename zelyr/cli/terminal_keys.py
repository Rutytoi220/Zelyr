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
# Decoded to Keys.ControlJ (a single non-Escape key) so they route directly
# to the newline handler without triggering eager Escape or Enter/Settings.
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


def _build_kitty_csi_u_map() -> dict[str, object]:
    """Build CSI-u mappings for Ctrl+a..z, Ctrl+Alt+a..z, Esc, Tab, Backspace, and punctuation."""
    mapping: dict[str, object] = {
        "\x1b[27u": Keys.Escape,
        "\x1b[27;1u": Keys.Escape,
        "\x1b[9u": Keys.Tab,
        "\x1b[9;2u": Keys.BackTab,
        "\x1b[13u": Keys.ControlM,
        "\x1b[127u": Keys.Backspace,
        "\x1b[32;5u": Keys.ControlAt,
        "\x1b[91;5u": Keys.Escape,
        "\x1b[92;5u": Keys.ControlBackslash,
        "\x1b[93;5u": Keys.ControlSquareClose,
        "\x1b[94;5u": Keys.ControlCircumflex,
        "\x1b[95;5u": Keys.ControlUnderscore,
        "\x1b[47;5u": Keys.ControlUnderscore,
    }
    for code in range(ord("a"), ord("z") + 1):
        ch = chr(code)
        ctrl_key = getattr(Keys, f"Control{ch.upper()}")
        mapping[f"\x1b[{code};5u"] = ctrl_key
        mapping[f"\x1b[{code};5:1u"] = ctrl_key
        mapping[f"\x1b[{code};5;{code}u"] = ctrl_key
        mapping[f"\x1b[{code};7u"] = (Keys.Escape, ctrl_key)
    return mapping


_KITTY_CSI_U_KEYS: dict[str, object] = _build_kitty_csi_u_map()


def install_alt_hjkl_sequences() -> None:
    """Register CSI-u Alt+H/J/K/L, modified Enter, and Ctrl/Esc sequences (idempotent)."""
    changed = False
    for sequence, char in _CSI_U_ALT_KEYS.items():
        if ANSI_SEQUENCES.get(sequence) != (Keys.Escape, char):
            ANSI_SEQUENCES[sequence] = (Keys.Escape, char)
            changed = True

    for sequence in _MODIFIED_ENTER_SEQUENCES:
        if ANSI_SEQUENCES.get(sequence) != Keys.ControlJ:
            ANSI_SEQUENCES[sequence] = Keys.ControlJ
            changed = True

    for sequence, key_val in _KITTY_CSI_U_KEYS.items():
        if ANSI_SEQUENCES.get(sequence) != key_val:
            ANSI_SEQUENCES[sequence] = key_val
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
