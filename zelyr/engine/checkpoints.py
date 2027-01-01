"""Non-destructive pre-edit file checkpoints for one-command ``/undo``.

Snapshots live in ``<config_dir>/checkpoints/`` (0o700) with 0o600 metadata
JSONL and snapshot blobs. The 30 most recent checkpoints are retained. This
never touches git history/stash.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

CHECKPOINTS_DIRNAME = "checkpoints"
CHECKPOINT_INDEX_FILENAME = "checkpoints.jsonl"
MAX_CHECKPOINTS = 30


def _resolve_root(config_dir: Optional[Any] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    from zelyr.compat import config_dir as _cfg

    return Path(_cfg()).expanduser()


def _dir(config_dir: Optional[Any]) -> Path:
    path = _resolve_root(config_dir) / CHECKPOINTS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _index_path(config_dir: Optional[Any]) -> Path:
    return _dir(config_dir) / CHECKPOINT_INDEX_FILENAME


def _read_index(config_dir: Optional[Any]) -> List[Dict[str, Any]]:
    path = _index_path(config_dir)
    if not path.is_file():
        return []
    records: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and item.get("id"):
                records.append(item)
    except OSError:
        return []
    return records


def _write_index(config_dir: Optional[Any], records: List[Dict[str, Any]]) -> None:
    path = _index_path(config_dir)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _prune(config_dir: Optional[Any], records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if len(records) <= MAX_CHECKPOINTS:
        return records
    root = _dir(config_dir)
    keep = records[-MAX_CHECKPOINTS:]
    dropped = records[:-MAX_CHECKPOINTS]
    for item in dropped:
        snapshot = item.get("snapshot")
        if snapshot:
            try:
                (root / str(snapshot)).unlink(missing_ok=True)
            except OSError:
                pass
    return keep


def record_file_checkpoint(
    path: Any,
    reason: str = "edit_file",
    *,
    config_dir: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Snapshot a file's exact bytes/mode before an edit; returns the record."""
    target = Path(str(path)).expanduser()
    root = _dir(config_dir)
    checkpoint_id = f"cp_{time.strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}"
    snapshot_name = f"{checkpoint_id}.snapshot"
    existed = target.is_file()
    payload = b""
    mode = 0o600
    if existed:
        try:
            payload = target.read_bytes()
            mode = target.stat().st_mode & 0o7777
        except OSError:
            return None
    digest = hashlib.sha256(payload).hexdigest()
    record = {
        "id": checkpoint_id,
        "path": str(target),
        "reason": str(reason or "edit_file"),
        "existed": existed,
        "mode": mode,
        "size": len(payload),
        "sha256": digest,
        "snapshot": snapshot_name,
        "created_at": time.time(),
    }
    if existed:
        snap_path = root / snapshot_name
        try:
            snap_path.write_bytes(payload)
            os.chmod(snap_path, 0o600)
        except OSError:
            return None
    records = _read_index(config_dir)
    records.append(record)
    records = _prune(config_dir, records)
    try:
        _write_index(config_dir, records)
    except OSError:
        return None
    return record


def list_checkpoints(
    limit: int = 10,
    *,
    config_dir: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Return checkpoints newest-first (metadata only)."""
    records = _read_index(config_dir)
    try:
        cap = max(1, int(limit))
    except (TypeError, ValueError):
        cap = 10
    return list(reversed(records[-cap:]))


def _atomic_restore(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def undo_last_checkpoint(
    checkpoint_id: Optional[str] = None,
    *,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Restore the most recent (or specified) checkpoint's exact file state."""
    records = _read_index(config_dir)
    if not records:
        return {"ok": False, "error": "No file checkpoints recorded yet."}
    target_record: Optional[Dict[str, Any]] = None
    if checkpoint_id:
        wanted = str(checkpoint_id).strip()
        for item in reversed(records):
            if item.get("id") == wanted:
                target_record = item
                break
        if target_record is None:
            return {"ok": False, "error": f"Checkpoint '{wanted}' not found."}
    else:
        target_record = records[-1]

    path = Path(str(target_record.get("path") or "")).expanduser()
    root = _dir(config_dir)
    if not str(path):
        return {"ok": False, "error": "Checkpoint has no path."}
    try:
        if target_record.get("existed"):
            snapshot = root / str(target_record.get("snapshot") or "")
            if not snapshot.is_file():
                return {
                    "ok": False,
                    "error": f"Snapshot for checkpoint '{target_record['id']}' is missing.",
                }
            data = snapshot.read_bytes()
            expected = str(target_record.get("sha256") or "")
            if expected and hashlib.sha256(data).hexdigest() != expected:
                return {
                    "ok": False,
                    "error": f"Snapshot for checkpoint '{target_record['id']}' is corrupted.",
                }
            _atomic_restore(path, data, int(target_record.get("mode") or 0o600))
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                return {"ok": False, "error": f"Could not remove created file: {exc}"}
    except OSError as exc:
        return {"ok": False, "error": f"Restore failed: {exc}"}

    return {
        "ok": True,
        "checkpoint": target_record["id"],
        "path": str(path),
        "restored": bool(target_record.get("existed")),
        "reason": target_record.get("reason"),
        "mode": int(target_record.get("mode") or 0o600),
    }


def diff_checkpoint(
    checkpoint_id: Optional[str] = None,
    *,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Return a unified diff between a checkpoint snapshot and the current file."""
    import difflib

    records = _read_index(config_dir)
    if not records:
        return {"ok": False, "error": "No file checkpoints recorded yet."}
    target_record: Optional[Dict[str, Any]] = None
    if checkpoint_id:
        wanted = str(checkpoint_id).strip()
        for item in reversed(records):
            if item.get("id") == wanted:
                target_record = item
                break
        if target_record is None:
            return {"ok": False, "error": f"Checkpoint '{wanted}' not found."}
    else:
        target_record = records[-1]

    path = Path(str(target_record.get("path") or "")).expanduser()
    root = _dir(config_dir)
    snapshot = ""
    if target_record.get("existed"):
        snap_path = root / str(target_record.get("snapshot") or "")
        try:
            snapshot = snap_path.read_text(encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"Could not read snapshot: {exc}"}
    current = ""
    current_exists = path.is_file()
    if current_exists:
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"Could not read current file: {exc}"}
    diff_lines = list(
        difflib.unified_diff(
            snapshot.splitlines(keepends=True),
            current.splitlines(keepends=True),
            fromfile=f"{path} (checkpoint {target_record['id']})",
            tofile=f"{path} (current)",
        )
    )
    diff_text = "".join(diff_lines)
    return {
        "ok": True,
        "checkpoint": target_record["id"],
        "path": str(path),
        "changed": bool(diff_text),
        "existed": bool(target_record.get("existed")),
        "current_exists": current_exists,
        "diff": diff_text,
    }


__all__ = [
    "record_file_checkpoint",
    "list_checkpoints",
    "undo_last_checkpoint",
    "diff_checkpoint",
    "MAX_CHECKPOINTS",
]
