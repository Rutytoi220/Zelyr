"""Safe, allowlist-bounded file attachment validation and opaque token store.

Used by ``zelyr/engine/remote_router.py`` (``/send <path>``) and
``zelyr/engine/gateway.py`` (``GET /v1/files/<token>``) so remote clients can
download explicitly requested files without exposing host paths, secrets,
directory traversal, symlink escapes, or oversized payloads.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
import difflib
import mimetypes
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

DEFAULT_MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_FILE_TTL_SECONDS = 900.0  # 15 minutes
MAX_STORED_TOKENS = 256

_DEFAULT_ROOT_NAMES = ("Documents", "Downloads", "Desktop")

_BLOCKED_DIR_NAMES = frozenset({
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".zelyr",
    ".axiom",
})

_BLOCKED_CONFIG_SUBPATHS = (
    (".config", "zelyr"),
    (".config", "axiom"),
)

_BLOCKED_EXACT_FILENAMES = frozenset({
    ".env",
    "config.toml",
    "gateway.json",
    "telegram.json",
    "whatsapp.json",
    "discord.json",
    "stoat.json",
    "cookies",
    "cookies.sqlite",
    "login data",
    "logins.json",
    "key4.db",
    "web data",
})

_BLOCKED_FILENAME_PREFIXES = (
    ".env.",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "secrets",
)

_BLOCKED_EXTENSIONS = frozenset({
    ".pem",
    ".key",
    ".token",
    ".kdbx",
    ".p12",
    ".pfx",
})


def default_allowed_file_roots() -> List[Path]:
    """Return resolved existing safe default roots (never '/')."""
    home = Path.home()
    roots: List[Path] = []
    for name in _DEFAULT_ROOT_NAMES:
        candidate = home / name
        if candidate.is_dir():
            real = Path(os.path.realpath(str(candidate)))
            if str(real) != "/" and real not in roots:
                roots.append(real)
    return roots


def _normalize_roots(allowed_roots: Optional[Sequence[Any]]) -> Tuple[List[Path], Optional[str]]:
    if allowed_roots is None:
        roots = default_allowed_file_roots()
    else:
        roots = []
        for raw in allowed_roots:
            raw_str = str(raw or "").strip()
            if not raw_str or "\x00" in raw_str:
                continue
            real = Path(os.path.realpath(os.path.expanduser(raw_str)))
            if str(real) == "/":
                return [], "Refusing overly broad root '/' in allowed_file_roots."
            if real.is_dir() and real not in roots:
                roots.append(real)
    if not roots:
        return [], "No valid allowed file download directories exist."
    return roots, None


def _is_blocked_secret_path(real_path: Path) -> Optional[str]:
    parts_lower = tuple(p.lower() for p in real_path.parts)
    for part in parts_lower:
        if part in _BLOCKED_DIR_NAMES:
            return f"Access to protected directory '{part}' is blocked."
    for i in range(len(parts_lower) - 1):
        pair = (parts_lower[i], parts_lower[i + 1])
        if pair in _BLOCKED_CONFIG_SUBPATHS:
            return f"Access to protected config directory '{pair[0]}/{pair[1]}' is blocked."

    name_lower = real_path.name.lower()
    if name_lower in _BLOCKED_EXACT_FILENAMES:
        return f"Access to protected file '{real_path.name}' is blocked."
    for prefix in _BLOCKED_FILENAME_PREFIXES:
        if name_lower.startswith(prefix):
            return f"Access to sensitive file '{real_path.name}' is blocked."
    if real_path.suffix.lower() in _BLOCKED_EXTENSIONS:
        return f"Access to sensitive file type '{real_path.suffix}' is blocked."
    return None


def validate_shareable_file(
    raw_path: Any,
    *,
    allowed_roots: Optional[Sequence[Any]] = None,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> Tuple[Optional[Path], Optional[str]]:
    """Validate that ``raw_path`` resolves to a safe, bounded regular file inside ``allowed_roots``."""
    raw = str(raw_path or "").strip()
    if not raw:
        return None, "File path is required."
    if "\x00" in raw:
        return None, "Invalid file path."

    roots, root_err = _normalize_roots(allowed_roots)
    if root_err is not None:
        return None, root_err

    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        # Resolve relative paths against the first allowed root only.
        candidate_str = os.path.join(str(roots[0]), expanded)
    else:
        candidate_str = expanded

    real_path = Path(os.path.realpath(candidate_str))

    secret_reason = _is_blocked_secret_path(real_path)
    if secret_reason is not None:
        return None, secret_reason

    within_root = False
    for root in roots:
        try:
            real_path.relative_to(root)
            within_root = True
            break
        except ValueError:
            continue
    if not within_root:
        return None, "File is outside allowed download directories (symlink escapes and '..' traversal are blocked)."

    if not real_path.exists():
        return None, f"File not found: {real_path.name}"
    if not real_path.is_file():
        return None, "Target path is not a regular file."

    try:
        size_bytes = real_path.stat().st_size
    except OSError as exc:
        return None, f"Cannot inspect file: {exc}"

    eff_max = max(1, int(max_bytes))
    if size_bytes > eff_max:
        return None, f"File exceeds maximum allowed size ({size_bytes} > {eff_max} bytes)."

    return real_path, None


def guess_mime_type(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


@dataclass(frozen=True)
class RemoteAttachment:
    """Validated file attachment metadata (internal ``path`` is never serialized publicly)."""

    path: Path
    filename: str
    size_bytes: int
    mime_type: str
    token: str = ""

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "token": self.token,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "mime_type": self.mime_type,
            "download_url": f"/v1/files/{self.token}",
        }


@dataclass
class _StoredFileEntry:
    real_path: Path
    expires_at: float
    allowed_roots: Optional[List[Path]]
    max_bytes: int


class RemoteFileStore:
    """Thread-safe in-memory store mapping opaque download tokens to validated files."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_FILE_TTL_SECONDS,
        max_tokens: int = MAX_STORED_TOKENS,
    ) -> None:
        self._ttl_seconds = float(ttl_seconds)
        self._max_tokens = max(1, int(max_tokens))
        self._lock = threading.Lock()
        self._entries: Dict[str, _StoredFileEntry] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [tok for tok, entry in self._entries.items() if entry.expires_at <= now]
        for tok in expired:
            self._entries.pop(tok, None)
        while len(self._entries) >= self._max_tokens:
            oldest_key = next(iter(self._entries))
            self._entries.pop(oldest_key, None)

    def register(
        self,
        raw_path: Any,
        *,
        allowed_roots: Optional[Sequence[Any]] = None,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> Tuple[Optional[RemoteAttachment], Optional[str]]:
        real_path, err = validate_shareable_file(
            raw_path,
            allowed_roots=allowed_roots,
            max_bytes=max_bytes,
        )
        if real_path is None:
            return None, err

        norm_roots = (
            [Path(os.path.realpath(os.path.expanduser(str(r)))) for r in allowed_roots]
            if allowed_roots is not None
            else None
        )
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._entries[token] = _StoredFileEntry(
                real_path=real_path,
                expires_at=now + self._ttl_seconds,
                allowed_roots=norm_roots,
                max_bytes=max_bytes,
            )

        size_bytes = real_path.stat().st_size
        return (
            RemoteAttachment(
                path=real_path,
                filename=real_path.name,
                size_bytes=size_bytes,
                mime_type=guess_mime_type(real_path),
                token=token,
            ),
            None,
        )

    def resolve(self, token: str) -> Tuple[Optional[RemoteAttachment], Optional[str]]:
        tok = str(token or "").strip()
        if not tok:
            return None, "Missing download token."

        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(tok)
            if entry is None:
                return None, "Invalid or expired download token."
            if entry.expires_at <= now:
                self._entries.pop(tok, None)
                return None, "Download token has expired."

        # Re-validate on every download so post-registration swaps/symlinks fail closed.
        real_path, err = validate_shareable_file(
            entry.real_path,
            allowed_roots=entry.allowed_roots,
            max_bytes=entry.max_bytes,
        )
        if real_path is None:
            with self._lock:
                self._entries.pop(tok, None)
            return None, err or "File is no longer shareable."

        size_bytes = real_path.stat().st_size
        return (
            RemoteAttachment(
                path=real_path,
                filename=real_path.name,
                size_bytes=size_bytes,
                mime_type=guess_mime_type(real_path),
                token=tok,
            ),
            None,
        )


_NON_FILE_CHAT_NOUNS = frozenset({
    "a",
    "an",
    "the",
    "me",
    "us",
    "notification",
    "notifications",
    "alert",
    "alerts",
    "message",
    "messages",
    "email",
    "emails",
    "mail",
    "text",
    "joke",
    "jokes",
    "story",
    "stories",
    "poem",
    "summary",
    "overview",
    "example",
    "examples",
    "help",
    "info",
    "information",
    "status",
    "update",
    "updates",
    "reply",
    "response",
    "answer",
    "idea",
    "ideas",
    "thought",
    "thoughts",
    "link",
    "links",
    "ping",
    "reminder",
    "reminders",
})

_FILE_INTENT_RE = re.compile(
    r"^\s*(?:please\s+|hey\s+|bro\s+|yo\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|just\s+)*"
    r"(?:send(?:\s+over)?|give|grab|fetch|get|share|download|attach|pull)\s+"
    r"(?:(?:me|us)\s+)?(?:the\s+file\s+|file\s+|my\s+|the\s+|a\s+)?(.+?)\s*[?!.]*\s*$",
    re.IGNORECASE,
)

_FROM_ROOT_RE = re.compile(
    r"^(.+?)\s+(?:from|in)\s+(?:my\s+|the\s+)?(documents|downloads|desktop)\s*(?:folder|dir|directory)?$",
    re.IGNORECASE,
)


def _select_root(roots: List[Path], root_name: Optional[str]) -> Tuple[Optional[Path], Optional[str]]:
    if not roots:
        return None, "No valid allowed file download directories exist."
    if not root_name or not str(root_name).strip():
        return roots[0], None
    wanted = str(root_name).strip().lower()
    for r in roots:
        if r.name.lower() == wanted:
            return r, None
    return None, f"Unknown file root '{root_name}'."


def _is_hidden_or_blocked(path: Path, roots: Sequence[Path]) -> bool:
    if path.name.startswith("."):
        return True
    if _is_blocked_secret_path(path) is not None:
        return True
    try:
        real = Path(os.path.realpath(str(path)))
    except OSError:
        return True
    if _is_blocked_secret_path(real) is not None:
        return True
    for r in roots:
        try:
            real.relative_to(r)
            return False
        except ValueError:
            continue
    return True


def list_shareable_files(
    allowed_roots: Optional[Sequence[Any]] = None,
    *,
    root: Optional[str] = None,
    subpath: str = "",
    query: str = "",
    max_entries: int = 100,
    max_depth: int = 3,
) -> Dict[str, Any]:
    """List safe subdirectories and shareable files inside ``allowed_roots``."""
    roots, root_err = _normalize_roots(allowed_roots)
    if root_err is not None:
        return {"ok": False, "error": root_err, "roots": [], "dirs": [], "files": []}

    chosen_root, sel_err = _select_root(roots, root)
    if chosen_root is None:
        return {
            "ok": False,
            "error": sel_err or "Invalid root.",
            "roots": [r.name for r in roots],
            "dirs": [],
            "files": [],
        }

    raw_sub = str(subpath or "").strip().replace("\\", "/")
    if "\x00" in raw_sub:
        return {"ok": False, "error": "Invalid directory path.", "roots": [r.name for r in roots], "dirs": [], "files": []}
    raw_sub = raw_sub.strip("/")
    if raw_sub:
        parts = [p for p in raw_sub.split("/") if p]
        if any(p in (".", "..") or p.startswith(".") for p in parts):
            return {
                "ok": False,
                "error": "Directory traversal and hidden directories are blocked.",
                "roots": [r.name for r in roots],
                "dirs": [],
                "files": [],
            }
        target_dir = Path(os.path.realpath(str(chosen_root.joinpath(*parts))))
    else:
        parts = []
        target_dir = chosen_root

    try:
        rel_dir = target_dir.relative_to(chosen_root)
    except ValueError:
        return {
            "ok": False,
            "error": "Directory is outside allowed download directories.",
            "roots": [r.name for r in roots],
            "dirs": [],
            "files": [],
        }
    if _is_blocked_secret_path(target_dir) is not None:
        return {
            "ok": False,
            "error": "Access to protected directory is blocked.",
            "roots": [r.name for r in roots],
            "dirs": [],
            "files": [],
        }
    if not target_dir.is_dir():
        return {
            "ok": False,
            "error": "Directory not found.",
            "roots": [r.name for r in roots],
            "dirs": [],
            "files": [],
        }

    q_lower = str(query or "").strip().lower()
    limit = max(1, min(int(max_entries), 500))
    depth_cap = max(1, min(int(max_depth), 6))
    dirs_out: List[Dict[str, str]] = []
    files_out: List[Dict[str, Any]] = []
    truncated = False

    if not q_lower:
        try:
            entries = sorted(target_dir.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            entries = []
        for entry in entries:
            if len(dirs_out) + len(files_out) >= limit:
                truncated = True
                break
            if _is_hidden_or_blocked(entry, roots):
                continue
            real_entry = Path(os.path.realpath(str(entry)))
            try:
                rel_entry = real_entry.relative_to(chosen_root).as_posix()
            except ValueError:
                continue
            if real_entry.is_dir():
                dirs_out.append({"name": entry.name, "rel_path": rel_entry, "root": chosen_root.name})
            elif real_entry.is_file():
                try:
                    st = real_entry.stat()
                except OSError:
                    continue
                if st.st_size > DEFAULT_MAX_FILE_BYTES:
                    continue
                files_out.append({
                    "name": entry.name,
                    "rel_path": rel_entry,
                    "root": chosen_root.name,
                    "size_bytes": st.st_size,
                    "mime_type": guess_mime_type(real_entry),
                    "modified_ts": int(st.st_mtime),
                })
    else:
        base_depth = len(target_dir.parts)
        for cur_root, dirnames, filenames in os.walk(str(target_dir), followlinks=False):
            cur_path = Path(cur_root)
            rel_depth = len(cur_path.parts) - base_depth
            # Prune hidden, blocked, or overly deep subdirectories in-place.
            kept_dirs: List[str] = []
            if rel_depth < depth_cap:
                for dname in sorted(dirnames, key=str.lower):
                    dpath = cur_path / dname
                    if not dpath.is_symlink() and not _is_hidden_or_blocked(dpath, roots):
                        kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames, key=str.lower):
                fpath = cur_path / fname
                if _is_hidden_or_blocked(fpath, roots):
                    continue
                real_f = Path(os.path.realpath(str(fpath)))
                if not real_f.is_file():
                    continue
                try:
                    rel_entry = real_f.relative_to(chosen_root).as_posix()
                except ValueError:
                    continue
                if q_lower not in fname.lower() and q_lower not in rel_entry.lower():
                    continue
                try:
                    st = real_f.stat()
                except OSError:
                    continue
                if st.st_size > DEFAULT_MAX_FILE_BYTES:
                    continue
                files_out.append({
                    "name": fname,
                    "rel_path": rel_entry,
                    "root": chosen_root.name,
                    "size_bytes": st.st_size,
                    "mime_type": guess_mime_type(real_f),
                    "modified_ts": int(st.st_mtime),
                })
                if len(files_out) >= limit:
                    truncated = True
                    break
            if truncated:
                break

    clean_sub = "" if rel_dir == Path(".") else rel_dir.as_posix()
    return {
        "ok": True,
        "roots": [r.name for r in roots],
        "active_root": chosen_root.name,
        "dir": clean_sub,
        "dirs": dirs_out,
        "files": files_out,
        "truncated": truncated,
    }


def search_shareable_files(
    query_text: str,
    *,
    allowed_roots: Optional[Sequence[Any]] = None,
    root_hint: Optional[str] = None,
    max_results: int = 5,
    max_depth: int = 4,
) -> List[Path]:
    """Search ``allowed_roots`` for safe regular files matching ``query_text``."""
    roots, root_err = _normalize_roots(allowed_roots)
    if root_err is not None or not roots:
        return []

    q_raw = str(query_text or "").strip().lower()
    # Strip simple glob wildcards (e.g., "Cambridge*.pdf") before fuzzy matching.
    q_raw = re.sub(r"\s+", " ", q_raw.replace("*", " ").replace("?", " ")).strip()
    if not q_raw:
        return []

    search_roots = roots
    if root_hint:
        hint_lower = root_hint.strip().lower()
        hinted = [r for r in roots if r.name.lower() == hint_lower]
        if hinted:
            search_roots = hinted

    tokens = [tok for tok in re.split(r"[\s/_-]+", q_raw) if tok]
    q_stem = Path(q_raw.replace(" ", "")).stem.lower() if "." in q_raw else q_raw
    # Also derive the first significant word token (e.g. "cambridge" from "cambridge statement of results .pdf")
    _STOP_WORDS = {"statement", "of", "results", "file", "the", "my", "pdf", "doc", "docx", "txt"}
    sig_tokens = [re.sub(r"\.[a-z0-9]+$", "", t) for t in tokens if t not in _STOP_WORDS and len(t) >= 4]
    scored: List[Tuple[int, float, str, Path]] = []
    depth_cap = max(1, min(int(max_depth), 6))

    for root in search_roots:
        base_depth = len(root.parts)
        for cur_root, dirnames, filenames in os.walk(str(root), followlinks=False):
            cur_path = Path(cur_root)
            rel_depth = len(cur_path.parts) - base_depth
            kept: List[str] = []
            if rel_depth < depth_cap:
                for dname in sorted(dirnames, key=str.lower):
                    dpath = cur_path / dname
                    if not dpath.is_symlink() and not _is_hidden_or_blocked(dpath, roots):
                        kept.append(dname)
            dirnames[:] = kept

            for fname in filenames:
                fpath = cur_path / fname
                if _is_hidden_or_blocked(fpath, roots):
                    continue
                real_f = Path(os.path.realpath(str(fpath)))
                if not real_f.is_file():
                    continue
                try:
                    if real_f.stat().st_size > DEFAULT_MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                name_l = fname.lower()
                stem_l = real_f.stem.lower()
                if name_l == q_raw:
                    score = 0
                    neg_sim = -1.0
                elif stem_l == q_stem and q_stem:
                    score = 1
                    neg_sim = -0.99
                elif q_raw in name_l:
                    score = 2
                    neg_sim = -0.95
                elif tokens and all(tok in name_l for tok in tokens):
                    score = 3
                    neg_sim = -0.90
                else:
                    # Fuzzy filename match (handles typos like CAMBDRIGE.pdf -> CANDBRIDGE.pdf / CANDBRIDGE-1.pdf)
                    sim_full = difflib.SequenceMatcher(None, q_raw, name_l).ratio()
                    sim_stem = difflib.SequenceMatcher(None, q_stem, stem_l).ratio() if q_stem else 0.0
                    # Compare stem against prefix stripped of trailing copy suffixes (-1, _copy, (1))
                    stem_base = re.sub(r"(?:[-_\s]+\d+|\s*\(\d+\))$", "", stem_l)
                    sim_base = difflib.SequenceMatcher(None, q_stem, stem_base).ratio() if (q_stem and stem_base) else 0.0
                    sim_tok = max(
                        (difflib.SequenceMatcher(None, t, stem_base or stem_l).ratio() for t in sig_tokens),
                        default=0.0,
                    )
                    best_sim = max(sim_full, sim_stem, sim_base, sim_tok)
                    if best_sim < 0.58:
                        continue
                    score = 4
                    neg_sim = -best_sim
                scored.append((score, neg_sim, name_l, real_f))

    scored.sort(key=lambda item: (item[0], item[1], len(item[2]), item[2]))
    seen: set[Path] = set()
    results: List[Path] = []
    for _, _, _, p in scored:
        if p in seen:
            continue
        seen.add(p)
        results.append(p)
        if len(results) >= max(1, int(max_results)):
            break
    return results


@dataclass
class RemoteFileTurnContext:
    """Per-turn context enabling sandboxed `find_shareable_files` & `send_file` AI tools."""

    file_store: Optional[RemoteFileStore] = None
    allowed_roots: Optional[List[Path]] = None
    max_bytes: int = DEFAULT_MAX_FILE_BYTES
    attachments: List[RemoteAttachment] = field(default_factory=list)


_REMOTE_FILE_CTX: contextvars.ContextVar[Optional[RemoteFileTurnContext]] = contextvars.ContextVar(
    "zelyr_remote_file_ctx", default=None
)


def get_remote_file_context() -> Optional[RemoteFileTurnContext]:
    return _REMOTE_FILE_CTX.get()


@contextlib.contextmanager
def bind_remote_file_context(
    *,
    file_store: Optional[RemoteFileStore] = None,
    allowed_roots: Optional[Sequence[Any]] = None,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> Iterator[RemoteFileTurnContext]:
    """Bind a per-turn remote file context for `find_shareable_files` and `send_file` tools."""
    norm_roots = (
        [Path(os.path.realpath(os.path.expanduser(str(r)))) for r in allowed_roots]
        if allowed_roots is not None
        else None
    )
    ctx = RemoteFileTurnContext(
        file_store=file_store,
        allowed_roots=norm_roots,
        max_bytes=max(1, int(max_bytes)),
    )
    tok = _REMOTE_FILE_CTX.set(ctx)
    try:
        yield ctx
    finally:
        _REMOTE_FILE_CTX.reset(tok)


def run_find_shareable_files_tool(
    query: str,
    folder: Optional[str] = None,
    *,
    max_results: int = 10,
) -> Dict[str, Any]:
    """Sandboxed AI tool helper: fuzzy-search `allowed_file_roots` for safe shareable files."""
    ctx = get_remote_file_context()
    allowed_roots = ctx.allowed_roots if ctx is not None else None
    roots, root_err = _normalize_roots(allowed_roots)
    if root_err is not None:
        return {"ok": False, "error": root_err, "files": [], "searched_folders": []}

    matches = search_shareable_files(
        query,
        allowed_roots=roots,
        root_hint=folder or None,
        max_results=max_results,
    )
    items: List[Dict[str, Any]] = []
    for m in matches:
        root_name = ""
        rel_path = m.name
        for r in roots:
            try:
                rel_path = m.relative_to(r).as_posix()
                root_name = r.name
                break
            except ValueError:
                continue
        try:
            sz = m.stat().st_size
        except OSError:
            sz = 0
        items.append({
            "name": m.name,
            "path": f"{root_name}/{rel_path}" if root_name else rel_path,
            "rel_path": rel_path,
            "root": root_name,
            "size_bytes": sz,
            "mime_type": guess_mime_type(m),
        })
    result: Dict[str, Any] = {
        "ok": True,
        "query": str(query or ""),
        "searched_folders": [folder] if folder else [r.name for r in roots],
        "files": items,
    }
    if items:
        result["hint"] = "Use this exact path (or rel_path + root) when calling send_file."
    return result


def run_send_file_tool(path: str, root: Optional[str] = None) -> Dict[str, Any]:
    """Sandboxed AI tool helper: validate, register, and attach a shareable file to the reply."""
    ctx = get_remote_file_context()
    allowed_roots = ctx.allowed_roots if ctx is not None else None
    max_bytes = ctx.max_bytes if ctx is not None else DEFAULT_MAX_FILE_BYTES
    roots, root_err = _normalize_roots(allowed_roots)
    if root_err is not None:
        return {"ok": False, "error": root_err}

    raw_path = str(path or "").strip()
    if not raw_path or "\x00" in raw_path:
        return {"ok": False, "error": "File path is required."}

    candidate: Any = raw_path
    if root and str(root).strip():
        chosen_root, sel_err = _select_root(roots, root)
        if chosen_root is None:
            return {"ok": False, "error": sel_err or f"Unknown root '{root}'."}
        if os.path.isabs(os.path.expanduser(raw_path)):
            return {"ok": False, "error": "Relative path required when root is specified."}
        candidate = chosen_root / raw_path
    elif not os.path.isabs(os.path.expanduser(raw_path)):
        norm_rel = raw_path.replace("\\", "/").lstrip("./")
        if "/" in norm_rel:
            first, rest = norm_rel.split("/", 1)
            matched_root = next((r for r in roots if r.name.lower() == first.lower()), None)
            if matched_root is not None and rest:
                candidate = matched_root / rest

    real_path, err = validate_shareable_file(candidate, allowed_roots=roots, max_bytes=max_bytes)
    if real_path is None:
        err_msg = err or "File is not shareable."
        resp: Dict[str, Any] = {"ok": False, "error": err_msg}
        lower_err = err_msg.lower()
        is_not_found = (
            "not found" in lower_err
            or "does not exist" in lower_err
            or "no such file" in lower_err
        )
        if is_not_found:
            fuzzy = search_shareable_files(
                raw_path,
                allowed_roots=roots,
                root_hint=root or None,
                max_results=3,
            )
            suggestions: List[Dict[str, str]] = []
            for m in fuzzy:
                r_name = ""
                r_rel = m.name
                for r in roots:
                    try:
                        r_rel = m.relative_to(r).as_posix()
                        r_name = r.name
                        break
                    except ValueError:
                        continue
                suggestions.append({
                    "name": m.name,
                    "path": f"{r_name}/{r_rel}" if r_name else r_rel,
                    "rel_path": r_rel,
                    "root": r_name,
                })
            if suggestions:
                resp["suggestions"] = suggestions
                resp["hint"] = (
                    f"Did you mean {suggestions[0]['path']}? "
                    "Call send_file with the exact path (or rel_path and root)."
                )
        return resp

    if ctx is not None and ctx.file_store is not None:
        stored, reg_err = ctx.file_store.register(real_path, allowed_roots=roots, max_bytes=max_bytes)
        if stored is None:
            return {"ok": False, "error": reg_err or "Could not register file."}
        ctx.attachments.append(stored)
        return {"ok": True, "attached": True, "file": stored.to_public_dict()}

    att = RemoteAttachment(
        path=real_path,
        filename=real_path.name,
        size_bytes=real_path.stat().st_size,
        mime_type=guess_mime_type(real_path),
    )
    if ctx is not None:
        ctx.attachments.append(att)
    return {
        "ok": True,
        "attached": True,
        "file": {
            "filename": att.filename,
            "size_bytes": att.size_bytes,
            "mime_type": att.mime_type,
        },
    }


__all__ = [
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_FILE_TTL_SECONDS",
    "RemoteAttachment",
    "RemoteFileStore",
    "RemoteFileTurnContext",
    "bind_remote_file_context",
    "default_allowed_file_roots",
    "get_remote_file_context",
    "guess_mime_type",
    "list_shareable_files",
    "run_find_shareable_files_tool",
    "run_send_file_tool",
    "search_shareable_files",
    "validate_shareable_file",
]
