"""Deterministic, privacy-safe, zero-LLM Active Context Resolver for Zelyr.

Gathers cheap OS context when the user uses vague/deictic references such as
"this file", "that window", "open it", or "what's on my screen":
- Active window title & app class (Hyprland ``hyprctl`` -> X11 fallback).
- Optional clipboard snippet (strictly capped + secret-filtered).
- Recently modified workspace files (bounded depth, count, and recency).
- Active browser tab URL/title when the DOM bridge is already connected.

Every probe degrades silently with short timeouts when running headless or
when optional OS tools/bridges are unavailable.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_ACTIVE_CONTEXT_MAX_TOKENS = 300
DEFAULT_CLIPBOARD_MAX_CHARS = 240
DEFAULT_RECENT_FILES_LIMIT = 5
DEFAULT_RECENT_FILES_MAX_AGE_S = 86400
DEFAULT_PROBE_TIMEOUT_S = 0.5

DEICTIC_REFERENCE_RE = re.compile(
    r"\b("
    r"this\s+(?:file|doc|document|code|script|window|app|tab|page|folder|dir|error|log|snippet)"
    r"|that\s+(?:file|doc|document|code|script|window|app|tab|page|folder|dir|error|log|snippet)"
    r"|current\s+(?:file|window|app|tab|page)"
    r"|open\s+it|fix\s+it|explain\s+it|read\s+it|edit\s+it|summarize\s+it|check\s+it"
    r"|on\s+my\s+screen|what'?s\s+on\s+(?:my|the)\s+screen"
    r"|selected\s+text|my\s+clipboard|what\s+i\s+copied|copied\s+text"
    r"|the\s+active\s+(?:window|tab|file)"
    r")\b",
    re.IGNORECASE,
)

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN\s+[A-Z0-9\s]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[bpars]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{25,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[^\s'\"]{8,}", re.IGNORECASE),
)

_SKIP_DIRS = {
    ".git",
    ".venv",
    "test_venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "target",
    "dist",
    "build",
    "htmlcov",
    "spotless-arms",
}


def needs_active_context(query: str) -> bool:
    """Return True if ``query`` contains deictic references needing OS context."""
    return bool(DEICTIC_REFERENCE_RE.search(str(query or "")))


def is_secret_like(text: str) -> bool:
    """Return True if ``text`` resembles an API key, token, credential, or private key."""
    s = str(text or "")
    if not s:
        return False
    return any(pat.search(s) for pat in _SECRET_PATTERNS)


def _get_hyprland_active_window(timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> Optional[Dict[str, Any]]:
    if not shutil.which("hyprctl"):
        return None
    try:
        res = subprocess.run(
            ["hyprctl", "activewindow", "-j"],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout.decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and (data.get("title") or data.get("class")):
                data.setdefault("source", "hyprland")
                return data
    except Exception:
        pass
    return None


def _get_x11_active_window(timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> Optional[Dict[str, Any]]:
    if not shutil.which("xdotool"):
        return None
    try:
        wid_res = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if wid_res.returncode != 0 or not wid_res.stdout:
            return None
        wid = wid_res.stdout.decode("utf-8", errors="ignore").strip()
        if not wid:
            return None
        name_res = subprocess.run(
            ["xdotool", "getwindowname", wid],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        title = name_res.stdout.decode("utf-8", errors="ignore").strip() if name_res.returncode == 0 else ""
        w_class = ""
        if shutil.which("xprop"):
            cls_res = subprocess.run(
                ["xprop", "-id", wid, "WM_CLASS"],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            if cls_res.returncode == 0 and cls_res.stdout:
                raw_cls = cls_res.stdout.decode("utf-8", errors="ignore")
                m = re.findall(r'"([^"]+)"', raw_cls)
                if m:
                    w_class = m[-1]
        if title or w_class:
            return {"title": title, "class": w_class, "workspace": "", "source": "x11"}
    except Exception:
        pass
    return None


def get_active_window_sync(timeout: float = DEFAULT_PROBE_TIMEOUT_S) -> Optional[Dict[str, Any]]:
    """Query active window metadata via Hyprland ``hyprctl`` with X11 ``xdotool`` fallback."""
    data = _get_hyprland_active_window(timeout=timeout)
    if data is not None:
        return data
    return _get_x11_active_window(timeout=timeout)


def get_clipboard_snippet(
    max_chars: int = DEFAULT_CLIPBOARD_MAX_CHARS,
    timeout: float = DEFAULT_PROBE_TIMEOUT_S,
) -> Optional[str]:
    """Read a privacy-filtered, strictly capped clipboard snippet (or None)."""
    commands = [
        (["wl-paste", "--no-newline"], "wl-paste"),
        (["xclip", "-selection", "clipboard", "-o"], "xclip"),
        (["xsel", "--clipboard", "--output"], "xsel"),
    ]
    raw = ""
    for cmd, exe in commands:
        if not shutil.which(exe):
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
            if proc.returncode == 0 and proc.stdout:
                raw = proc.stdout.decode("utf-8", errors="ignore")
                break
        except Exception:
            continue

    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        return None
    if len(cleaned) > 4096:
        return None
    if is_secret_like(cleaned):
        return None
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def get_recent_files(
    workspace: Optional[Path] = None,
    *,
    limit: int = DEFAULT_RECENT_FILES_LIMIT,
    max_age_seconds: int = DEFAULT_RECENT_FILES_MAX_AGE_S,
    max_depth: int = 2,
) -> List[str]:
    """Return newest-first relative paths of recently modified files in ``workspace``."""
    root = Path(workspace) if workspace is not None else Path.cwd()
    if not root.is_dir():
        return []
    now = time.time()
    found: List[tuple[float, str]] = []

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name in _SKIP_DIRS:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            _walk(Path(entry.path), depth + 1)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_size > 50 * 1024 * 1024:
                                continue
                            if (now - st.st_mtime) <= max_age_seconds:
                                rel = str(Path(entry.path).relative_to(root))
                                found.append((st.st_mtime, rel))
                    except OSError:
                        continue
        except OSError:
            return

    _walk(root, 0)
    found.sort(key=lambda item: item[0], reverse=True)
    return [rel for _, rel in found[: max(1, int(limit))]]


def get_active_browser_tab(bridge: Optional[Any] = None) -> Optional[Dict[str, str]]:
    """Return active browser tab ``{title, url}`` only when the DOM bridge is already connected."""
    target = bridge
    if target is None:
        try:
            from zelyr.tools.browser_extension import BrowserExtensionBridge

            target = getattr(BrowserExtensionBridge, "_instance", None)
        except Exception:
            return None
    if target is None:
        return None
    try:
        if not target.is_connected():
            return None
    except Exception:
        return None

    tab = getattr(target, "last_active_tab", None) or getattr(target, "active_tab", None)
    if isinstance(tab, dict):
        title = str(tab.get("title") or "").strip()[:100]
        url = str(tab.get("url") or "").strip()[:180]
        if title or url:
            return {"title": title, "url": url}
    return None


_FILE_EXCERPT_RE = re.compile(
    r"\b(?:what\s+is\s+this\s+file|what'?s\s+this\s+file|about|explain|summarize|summary|recent\s+file|last\s+edited)\b",
    re.IGNORECASE,
)


def is_file_content_question(query: str) -> bool:
    """Return True if the user asks what a recent/active file is about."""
    return bool(_FILE_EXCERPT_RE.search(str(query or "")))


def get_file_excerpt(path: Path, max_chars: int = 320) -> Optional[str]:
    """Read a tiny, secret-safe, non-binary excerpt from the start of ``path``."""
    try:
        raw_bytes = path.read_bytes()[:4096]
    except OSError:
        return None
    if not raw_bytes or b"\x00" in raw_bytes:
        return None
    text = raw_bytes.decode("utf-8", errors="ignore")
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned or is_secret_like(cleaned):
        return None
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def resolve_active_context(
    query: str = "",
    *,
    workspace: Optional[Path] = None,
    include_clipboard: bool = True,
    include_recent_files: bool = True,
    include_browser_tab: bool = True,
    max_tokens: int = DEFAULT_ACTIVE_CONTEXT_MAX_TOKENS,
    bridge: Optional[Any] = None,
) -> str:
    """Resolve compact, deterministic OS context capped strictly at ``max_tokens``."""
    lines: List[str] = []

    win = get_active_window_sync()
    if isinstance(win, dict):
        title = str(win.get("title") or "").strip()[:100]
        w_class = str(win.get("class") or "").strip()[:60]
        ws_raw = win.get("workspace", "")
        w_id = ws_raw.get("id", "") if isinstance(ws_raw, dict) else ws_raw
        if title or w_class:
            lines.append(f'[Active Window: title="{title}", class="{w_class}", workspace={w_id}]')

    if include_browser_tab:
        tab = get_active_browser_tab(bridge=bridge)
        if tab:
            lines.append(f'[Browser Tab: title="{tab["title"]}", url="{tab["url"]}"]')

    if include_recent_files:
        recent = get_recent_files(workspace=workspace)
        if recent:
            lines.append(f"[Recent Files: {', '.join(recent)}]")
            if is_file_content_question(query):
                root = Path(workspace) if workspace is not None else Path.cwd()
                for rel_candidate in recent:
                    excerpt = get_file_excerpt(root / rel_candidate, max_chars=320)
                    if excerpt:
                        lines.append(f"[Excerpt ({rel_candidate}): {excerpt}]")
                        break

    if include_clipboard:
        clip = get_clipboard_snippet()
        if clip:
            lines.append(f"[Clipboard: {clip}]")

    if not lines:
        return ""

    block = "\n".join(lines)
    max_chars = max(32, int(max_tokens) * 4)
    if _estimate_tokens(block) > max_tokens or len(block) > max_chars:
        block = block[: max_chars - 3].rstrip() + "..."
    return block
