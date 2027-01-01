"""Deterministic, zero-LLM post-edit syntax checks for config & Python files.

Supports ``.json``, ``.jsonc`` (stripping ``//`` and ``/* ... */`` comments
outside quoted strings plus trailing commas before ``}``/``]``), ``.toml``
(stdlib ``tomllib`` on Python 3.11+ with optional ``tomli`` fallback on 3.10),
and ``.py`` (``ast.parse``).

Unsupported extensions return ``None`` immediately with zero overhead.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Optional

try:
    import tomllib as _tomllib  # type: ignore[import-not-found]
except ImportError:  # Python 3.10 fallback
    try:
        import tomli as _tomllib  # type: ignore[import-not-found,no-redef]
    except ImportError:
        _tomllib = None  # type: ignore[assignment]

_SUPPORTED_SUFFIXES = frozenset({".json", ".jsonc", ".toml", ".py"})
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def strip_jsonc(text: str) -> str:
    """Strip ``//`` line comments, ``/* ... */`` block comments, and trailing commas.

    Quoted string literals are preserved verbatim so URLs like ``https://`` are
    never mangled. Line breaks inside stripped block comments are preserved so
    reported JSON line numbers match the original file.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
                i += 2 if i + 1 < n else 1
                continue

        out.append(ch)
        i += 1

    cleaned = "".join(out)
    # Remove trailing commas outside strings using a simple single-pass guard.
    final: list[str] = []
    i = 0
    m = len(cleaned)
    in_string = False
    escaped = False
    while i < m:
        ch = cleaned[i]
        if in_string:
            final.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            final.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < m and cleaned[j] in " \t\r\n":
                j += 1
            if j < m and cleaned[j] in "}]":
                i += 1
                continue
        final.append(ch)
        i += 1
    return "".join(final)


def _is_auto_syntax_check_enabled() -> bool:
    """Return False only when ``auto_syntax_check`` is explicitly disabled in config.json."""
    try:
        from zelyr.compat import config_dir as _cfg

        cfg_path = Path(_cfg()).expanduser() / "config.json"
        if cfg_path.is_file():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "auto_syntax_check" in data:
                return bool(data["auto_syntax_check"])
    except Exception:
        pass
    return True


def check_file_syntax(path: Path) -> Optional[str]:
    """Validate syntax of *path* based on its extension.

    Returns ``None`` if valid, unsupported, or disabled via ``auto_syntax_check: false``,
    or a concise single-line error string describing the syntax error if invalid.
    """
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        return None
    if not _is_auto_syntax_check_enabled():
        return None
    if not p.is_file():
        return None

    try:
        text = p.read_text(encoding="utf-8")
    except Exception as exc:
        return f"Could not read file for syntax check: {exc}"

    if suffix == ".json":
        try:
            json.loads(text)
            return None
        except json.JSONDecodeError as exc:
            return f"JSON syntax error at line {exc.lineno}, col {exc.colno}: {exc.msg}"

    if suffix == ".jsonc":
        try:
            json.loads(strip_jsonc(text))
            return None
        except json.JSONDecodeError as exc:
            return f"JSONC syntax error at line {exc.lineno}, col {exc.colno}: {exc.msg}"

    if suffix == ".toml":
        if _tomllib is None:
            return None
        try:
            _tomllib.loads(text)
            return None
        except Exception as exc:
            msg = " ".join(str(exc).splitlines()).strip()
            return f"TOML syntax error: {msg}"

    if suffix == ".py":
        try:
            ast.parse(text, filename=str(p))
            return None
        except SyntaxError as exc:
            line = exc.lineno if exc.lineno is not None else "?"
            col = exc.offset if exc.offset is not None else "?"
            return f"Python syntax error at line {line}, col {col}: {exc.msg}"

    return None


__all__ = ["check_file_syntax", "strip_jsonc"]
