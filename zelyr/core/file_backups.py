"""Atomic, symlink-safe pre-edit file backups and conflict-aware Undo.

All mutating file tools (``manage_workspace_file``, ``edit_file``, ``file_write``,
``write_file``) share this single persistence path.

Layout under ``ZELYR_BACKUP_DIR`` (default ``~/.cache/zelyr_backups``)::

    <backup_dir>/
      blobs/<backup_id>.bak   (0o600, exclusive creation — never overwritten)
      meta/<backup_id>.json   (0o600, atomic replace)
      locks/<sha256(path)>.lock

Raw original file contents are never returned in tool summaries or SSE payloads.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None  # type: ignore[assignment]

_BACKUP_ID_RE = re.compile(r"^bk_[a-zA-Z0-9_]+$")

_LOCK_TABLE_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}

# Context variables scoped to a single tool invocation (e.g. gateway SSE wrapper).
current_tool_call_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "zelyr_current_tool_call_id", default=None
)
current_backup_records: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar(
    "zelyr_current_backup_records", default=None
)


class BackupError(RuntimeError):
    """Base error for backup/undo failures with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def get_backup_dir() -> Path:
    """Return the configured backup root, honoring ``ZELYR_BACKUP_DIR``."""
    override = os.environ.get("ZELYR_BACKUP_DIR", "").strip()
    root = Path(override).expanduser() if override else (Path.home() / ".cache" / "zelyr_backups")
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("blobs", "meta", "locks"):
        p = root / sub
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_thread_lock(key: str) -> threading.Lock:
    with _LOCK_TABLE_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def path_lock(canonical_path: Path) -> Iterator[None]:
    """Acquire an intra-process and advisory cross-process lock for *canonical_path*."""
    key = hashlib.sha256(str(canonical_path).encode("utf-8", errors="replace")).hexdigest()
    t_lock = _get_thread_lock(key)
    lock_file = get_backup_dir() / "locks" / f"{key}.lock"
    with t_lock:
        fd = None
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            yield
        finally:
            if fd is not None:
                try:
                    if _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def _is_symlink_lstat(path: Path) -> bool:
    try:
        st = os.lstat(str(path))
        return stat.S_ISLNK(st.st_mode)
    except FileNotFoundError:
        return False


def _assert_not_symlink(path: Path, label: str = "target") -> None:
    if _is_symlink_lstat(path):
        raise BackupError(
            "symlink_rejected",
            f"Refusing to follow symlink for {label} path: {path}",
        )


def _assert_contained(path: Path, root: Optional[Path], label: str = "target") -> None:
    if root is None:
        return
    resolved_root = Path(root).expanduser().resolve(strict=False)
    resolved_path = path.resolve(strict=False)
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise BackupError(
            "path_containment",
            f"{label} path '{resolved_path}' escapes allowed root '{resolved_root}'.",
        ) from exc


def _read_regular_bytes(path: Path, label: str = "target") -> bytes:
    """Read raw bytes safely, refusing symlinks (using ``O_NOFOLLOW`` when available)."""
    _assert_not_symlink(path, label=label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise BackupError("symlink_rejected" if _is_symlink_lstat(path) else "io_error", str(exc)) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BackupError("not_regular_file", f"{label} path is not a regular file: {path}")
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    """Write *data* atomically to *path* via temp file + fsync + ``os.replace``."""
    _assert_not_symlink(path, label="target")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_blob_exclusive(blob_path: Path, data: bytes) -> None:
    """Write a backup blob with exclusive creation (never overwrites an existing backup)."""
    _assert_not_symlink(blob_path, label="backup")
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(blob_path), flags, 0o600)
    except FileExistsError as exc:
        raise BackupError("backup_collision", f"Backup already exists: {blob_path.name}") from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            blob_path.unlink()
        except OSError:
            pass
        raise


def _write_metadata_atomic(meta_path: Path, record: Dict[str, Any]) -> None:
    """Atomically persist metadata JSON with ``0o600`` permissions."""
    payload = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(meta_path, payload, mode=0o600)


def _read_metadata(backup_id: str) -> tuple[Path, Dict[str, Any]]:
    if not isinstance(backup_id, str) or not _BACKUP_ID_RE.match(backup_id):
        raise BackupError("invalid_backup_id", f"Invalid backup_id format: {backup_id!r}")
    meta_path = get_backup_dir() / "meta" / f"{backup_id}.json"
    _assert_not_symlink(meta_path, label="metadata")
    if not meta_path.is_file():
        raise BackupError("not_found", f"Backup metadata not found for '{backup_id}'.")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError("metadata_corrupted", f"Failed to parse metadata for '{backup_id}': {exc}") from exc
    if not isinstance(data, dict):
        raise BackupError("metadata_corrupted", f"Metadata for '{backup_id}' is not a JSON object.")
    return meta_path, data


def compact_backup_event(record: Dict[str, Any]) -> Dict[str, Any]:
    """Return compact UI/SSE backup metadata (never includes file contents)."""
    status = str(record.get("status") or "failed")
    return {
        "backup_id": record.get("backup_id"),
        "backup_action": record.get("action"),
        "undo_available": status == "available",
        "undo_status": status,
    }


def _publish_to_context(record: Dict[str, Any]) -> None:
    bucket = current_backup_records.get()
    if isinstance(bucket, list):
        bucket.append(compact_backup_event(record))


@dataclass
class BackupHandle:
    """Represents a prepared pre-edit backup awaiting commit or failure finalization."""

    record: Dict[str, Any]
    meta_path: Path
    target_path: Path
    _lock_ctx: Any
    _finalized: bool = False

    @property
    def backup_id(self) -> str:
        return str(self.record["backup_id"])

    @property
    def backup_path(self) -> Optional[str]:
        val = self.record.get("backup_path")
        return str(val) if val else None

    @property
    def pre_bytes_sha256(self) -> Optional[str]:
        val = self.record.get("pre_sha256")
        return str(val) if val else None

    def _release_lock(self) -> None:
        if self._lock_ctx is not None:
            try:
                self._lock_ctx.__exit__(None, None, None)
            finally:
                self._lock_ctx = None

    def finalize_success(self, post_bytes: Optional[bytes] = None) -> Dict[str, Any]:
        """Compute ``post_sha256``, mark backup ``available``, and release the lock."""
        if self._finalized:
            return self.record
        try:
            if post_bytes is not None:
                post_sha = _sha256_bytes(post_bytes)
            else:
                post_sha = _sha256_bytes(_read_regular_bytes(self.target_path, label="target"))
            self.record["post_sha256"] = post_sha
            self.record["status"] = "available"
            _write_metadata_atomic(self.meta_path, self.record)
            _publish_to_context(self.record)
            self._finalized = True
            return self.record
        finally:
            self._release_lock()

    def finalize_failure(self, error: str, *, cleanup_if_untouched: bool = True) -> Dict[str, Any]:
        """Mark attempt ``failed`` (cleaning unused blob if file was untouched) and release lock."""
        if self._finalized:
            return self.record
        try:
            untouched = False
            if self.record.get("action") == "modify" and self.record.get("pre_sha256"):
                try:
                    if not _is_symlink_lstat(self.target_path) and self.target_path.is_file():
                        cur_sha = _sha256_bytes(_read_regular_bytes(self.target_path, label="target"))
                        untouched = cur_sha == self.record["pre_sha256"]
                except Exception:
                    untouched = False
            elif self.record.get("action") == "create":
                untouched = not self.target_path.exists() and not _is_symlink_lstat(self.target_path)

            if cleanup_if_untouched and untouched:
                b_path_str = self.record.get("backup_path")
                if b_path_str:
                    b_path = Path(b_path_str)
                    try:
                        if b_path.exists() and not _is_symlink_lstat(b_path):
                            b_path.unlink()
                    except OSError:
                        pass
                    self.record["backup_path"] = None

            self.record["status"] = "failed"
            self.record["error"] = str(error)[:500]
            _write_metadata_atomic(self.meta_path, self.record)
            _publish_to_context(self.record)
            self._finalized = True
            return self.record
        finally:
            self._release_lock()

    def abort_if_open(self, error: str = "aborted") -> None:
        if not self._finalized:
            self.finalize_failure(error, cleanup_if_untouched=True)


def prepare_file_backup(
    target_path: Path,
    *,
    tool_name: str,
    tool_call_id: Optional[str] = None,
    workspace_root: Optional[Path] = None,
) -> BackupHandle:
    """Create an exclusive atomic pre-edit snapshot and lock *target_path*.

    Caller MUST invoke ``handle.finalize_success(...)`` or ``handle.finalize_failure(...)``
    (or ``handle.abort_if_open()`` in a ``finally`` block) to release the lock.
    """
    raw_path = Path(target_path).expanduser()
    # Check symlink BEFORE resolving so we never silently follow a symlink target.
    _assert_not_symlink(raw_path, label="target")
    canonical = raw_path.resolve(strict=False)
    _assert_not_symlink(canonical, label="target")
    _assert_contained(canonical, workspace_root, label="target")

    lock_ctx = path_lock(canonical)
    lock_ctx.__enter__()
    try:
        # Re-check symlink under lock to narrow TOCTOU window.
        _assert_not_symlink(raw_path, label="target")
        backup_root = get_backup_dir()
        eff_call_id = tool_call_id or current_tool_call_id.get()
        backup_id = f"bk_{int(time.time() * 1000)}_{secrets.token_hex(6)}"
        meta_path = backup_root / "meta" / f"{backup_id}.json"

        exists = canonical.exists() or _is_symlink_lstat(canonical)
        if exists:
            data = _read_regular_bytes(canonical, label="target")
            pre_sha = _sha256_bytes(data)
            blob_path = backup_root / "blobs" / f"{backup_id}.bak"
            _write_blob_exclusive(blob_path, data)
            file_mode: Optional[int] = os.lstat(str(canonical)).st_mode & 0o7777
            record: Dict[str, Any] = {
                "backup_id": backup_id,
                "tool_call_id": eff_call_id,
                "tool_name": str(tool_name),
                "original_path": str(canonical),
                "action": "modify",
                "backup_path": str(blob_path),
                "pre_sha256": pre_sha,
                "post_sha256": None,
                "file_mode": file_mode,
                "created_at": _utc_now_iso(),
                "status": "pending",
            }
        else:
            record = {
                "backup_id": backup_id,
                "tool_call_id": eff_call_id,
                "tool_name": str(tool_name),
                "original_path": str(canonical),
                "action": "create",
                "backup_path": None,
                "pre_sha256": None,
                "post_sha256": None,
                "file_mode": None,
                "created_at": _utc_now_iso(),
                "status": "pending",
            }

        _write_metadata_atomic(meta_path, record)
        return BackupHandle(
            record=record,
            meta_path=meta_path,
            target_path=canonical,
            _lock_ctx=lock_ctx,
        )
    except Exception:
        lock_ctx.__exit__(None, None, None)
        raise


def undo_backup(
    backup_id: str,
    *,
    workspace_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Conflict-aware, symlink-safe Undo for a single ``backup_id``."""
    try:
        meta_path, record = _read_metadata(backup_id)
    except BackupError as exc:
        return {
            "ok": False,
            "backup_id": backup_id,
            "status": "failed",
            "error": exc.code,
            "message": exc.message,
            "original_path": None,
        }

    orig_str = record.get("original_path")
    if not isinstance(orig_str, str) or not orig_str:
        return {
            "ok": False,
            "backup_id": backup_id,
            "status": "failed",
            "error": "metadata_corrupted",
            "message": f"Backup '{backup_id}' is missing original_path.",
            "original_path": None,
        }

    status = str(record.get("status") or "")
    if status == "undone":
        return {
            "ok": False,
            "backup_id": backup_id,
            "status": "undone",
            "error": "already_undone",
            "message": f"Backup '{backup_id}' has already been undone.",
            "original_path": orig_str,
        }
    if status != "available":
        return {
            "ok": False,
            "backup_id": backup_id,
            "status": status or "failed",
            "error": "not_available",
            "message": f"Backup '{backup_id}' is not available to undo (status={status!r}).",
            "original_path": orig_str,
        }

    target_path = Path(orig_str)
    with path_lock(target_path):
        # Re-read metadata under lock in case another caller just undid it.
        try:
            meta_path, record = _read_metadata(backup_id)
        except BackupError as exc:
            return {
                "ok": False,
                "backup_id": backup_id,
                "status": "failed",
                "error": exc.code,
                "message": exc.message,
                "original_path": orig_str,
            }
        status = str(record.get("status") or "")
        if status == "undone":
            return {
                "ok": False,
                "backup_id": backup_id,
                "status": "undone",
                "error": "already_undone",
                "message": f"Backup '{backup_id}' has already been undone.",
                "original_path": orig_str,
            }
        if status != "available":
            return {
                "ok": False,
                "backup_id": backup_id,
                "status": status or "failed",
                "error": "not_available",
                "message": f"Backup '{backup_id}' is not available to undo (status={status!r}).",
                "original_path": orig_str,
            }

        try:
            _assert_contained(target_path, workspace_root, label="target")
            _assert_not_symlink(target_path, label="target")
        except BackupError as exc:
            return {
                "ok": False,
                "backup_id": backup_id,
                "status": "conflict",
                "error": exc.code,
                "message": exc.message,
                "original_path": str(target_path),
            }

        action = str(record.get("action") or "")
        post_sha = record.get("post_sha256")
        if action == "modify":
            blob_str = record.get("backup_path")
            pre_sha = record.get("pre_sha256")
            if not isinstance(blob_str, str) or not blob_str or not isinstance(pre_sha, str) or not pre_sha:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": "backup_missing",
                    "message": f"Backup metadata for '{backup_id}' is missing backup_path or pre_sha256.",
                    "original_path": str(target_path),
                }
            blob_path = Path(blob_str)
            blobs_root = (get_backup_dir() / "blobs").resolve(strict=False)
            try:
                _assert_not_symlink(blob_path, label="backup")
                _assert_contained(blob_path, blobs_root, label="backup")
            except BackupError as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": exc.code,
                    "message": exc.message,
                    "original_path": str(target_path),
                }
            if not blob_path.is_file():
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": "backup_missing",
                    "message": f"Backup blob is missing for '{backup_id}': {blob_path.name}",
                    "original_path": str(target_path),
                }
            try:
                backup_bytes = _read_regular_bytes(blob_path, label="backup")
            except BackupError as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": exc.code,
                    "message": exc.message,
                    "original_path": str(target_path),
                }
            if _sha256_bytes(backup_bytes) != pre_sha:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": "backup_corrupted",
                    "message": f"Backup integrity check failed for '{backup_id}' (SHA-256 mismatch).",
                    "original_path": str(target_path),
                }

            if not target_path.exists():
                record["status"] = "conflict"
                _write_metadata_atomic(meta_path, record)
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": "external_modification",
                    "message": f"Refusing to overwrite: target file no longer exists at {target_path}.",
                    "original_path": str(target_path),
                }

            try:
                cur_bytes = _read_regular_bytes(target_path, label="target")
            except BackupError as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": exc.code,
                    "message": exc.message,
                    "original_path": str(target_path),
                }
            if _sha256_bytes(cur_bytes) != post_sha:
                record["status"] = "conflict"
                _write_metadata_atomic(meta_path, record)
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": "external_modification",
                    "message": (
                        f"Refusing to undo '{target_path.name}': file was modified externally after Zelyr's edit."
                    ),
                    "original_path": str(target_path),
                }

            mode = record.get("file_mode")
            eff_mode = int(mode) if isinstance(mode, int) else None
            try:
                atomic_write_bytes(target_path, backup_bytes, mode=eff_mode)
            except Exception as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": "restore_failed",
                    "message": f"Failed to restore '{target_path.name}': {exc}",
                    "original_path": str(target_path),
                }

            record["status"] = "undone"
            record["undone_at"] = _utc_now_iso()
            _write_metadata_atomic(meta_path, record)
            return {
                "ok": True,
                "backup_id": backup_id,
                "status": "undone",
                "error": None,
                "message": f"Restored {target_path.name} to its previous content.",
                "original_path": str(target_path),
            }

        elif action == "create":
            if not target_path.exists():
                record["status"] = "conflict"
                _write_metadata_atomic(meta_path, record)
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": "external_modification",
                    "message": f"Refusing to undo create: '{target_path.name}' no longer exists.",
                    "original_path": str(target_path),
                }
            try:
                cur_bytes = _read_regular_bytes(target_path, label="target")
            except BackupError as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": exc.code,
                    "message": exc.message,
                    "original_path": str(target_path),
                }
            if _sha256_bytes(cur_bytes) != post_sha:
                record["status"] = "conflict"
                _write_metadata_atomic(meta_path, record)
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "conflict",
                    "error": "external_modification",
                    "message": (
                        f"Refusing to delete '{target_path.name}': file was modified externally after creation."
                    ),
                    "original_path": str(target_path),
                }
            try:
                target_path.unlink()
            except Exception as exc:
                return {
                    "ok": False,
                    "backup_id": backup_id,
                    "status": "failed",
                    "error": "delete_failed",
                    "message": f"Failed to delete '{target_path.name}': {exc}",
                    "original_path": str(target_path),
                }
            record["status"] = "undone"
            record["undone_at"] = _utc_now_iso()
            _write_metadata_atomic(meta_path, record)
            return {
                "ok": True,
                "backup_id": backup_id,
                "status": "undone",
                "error": None,
                "message": f"Removed newly created file {target_path.name}.",
                "original_path": str(target_path),
            }

        return {
            "ok": False,
            "backup_id": backup_id,
            "status": "failed",
            "error": "unknown_action",
            "message": f"Unsupported backup action: {action!r}",
            "original_path": str(target_path),
        }


def find_latest_backup_for_path(target_path: Path) -> Optional[Dict[str, Any]]:
    """Return the most recent ``available`` metadata record for *target_path*, if any."""
    canonical = str(Path(target_path).expanduser().resolve(strict=False))
    meta_dir = get_backup_dir() / "meta"
    if not meta_dir.is_dir():
        return None
    matches: List[Dict[str, Any]] = []
    for p in meta_dir.glob("bk_*.json"):
        if _is_symlink_lstat(p):
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (
            isinstance(rec, dict)
            and rec.get("original_path") == canonical
            and rec.get("status") == "available"
        ):
            matches.append(rec)
    if not matches:
        return None
    matches.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return matches[0]


__all__ = [
    "BackupError",
    "BackupHandle",
    "atomic_write_bytes",
    "compact_backup_event",
    "current_backup_records",
    "current_tool_call_id",
    "find_latest_backup_for_path",
    "get_backup_dir",
    "path_lock",
    "prepare_file_backup",
    "undo_backup",
]
