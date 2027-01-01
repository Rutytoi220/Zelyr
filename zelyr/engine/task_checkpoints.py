"""Minimal persistent task checkpoint store for pausing and resuming headless runs.

Stores compact, secret-scrubbed JSON checkpoints atomically (0o600) under
``<config_dir>/checkpoints/<task_id>.json``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.compat import config_dir

_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|secret|token|password|passwd|bearer|cookie|credential|authorization)",
    re.IGNORECASE,
)
_BINARY_KEY_RE = re.compile(r"(?:_b64|base64|image_data|screenshot_data)$", re.IGNORECASE)
_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{128,}")
_TEXT_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"), "[REDACTED:api_key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}"), "[REDACTED:google_api_key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}"), "[REDACTED:github_token]"),
    (re.compile(r"(?i)([?&](?:token|key|api[_-]?key|access_token|secret)=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b((?:api[_-]?key|secret|token|password|passwd)\s*[=:]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,;'\"\]\}]+)"), r"\1[REDACTED]"),
)
_MAX_STR_LEN = 2000


def get_checkpoints_dir() -> Path:
    """Resolve checkpoint directory (respects ZELYR_CHECKPOINTS_DIR / ZELYR_CONFIG_DIR)."""
    override = os.environ.get("ZELYR_CHECKPOINTS_DIR", "").strip()
    if override:
        base = Path(os.path.expanduser(override))
    else:
        cfg_override = os.environ.get("ZELYR_CONFIG_DIR", "").strip()
        base = (Path(os.path.expanduser(cfg_override)) if cfg_override else config_dir()) / "checkpoints"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _sanitize_value(val: Any, key_hint: str = "") -> Any:
    """Recursively strip secrets and oversized binary/base64 image payloads."""
    if key_hint and _SECRET_KEY_RE.search(key_hint):
        return "[REDACTED]"
    if key_hint and _BINARY_KEY_RE.search(key_hint) and isinstance(val, str):
        return f"[BINARY_OMITTED:{len(val)}_chars]"
    if isinstance(val, dict):
        return {str(k): _sanitize_value(v, str(k)) for k, v in val.items()}
    if isinstance(val, list):
        return [_sanitize_value(item) for item in val[:40]]
    if isinstance(val, str):
        cleaned = _DATA_URI_RE.sub("[IMAGE_DATA_OMITTED]", val)
        for pat, repl in _TEXT_SECRET_PATTERNS:
            cleaned = pat.sub(repl, cleaned)
        if len(cleaned) > _MAX_STR_LEN:
            return cleaned[:_MAX_STR_LEN] + f"...[truncated {len(cleaned) - _MAX_STR_LEN} chars]"
        return cleaned
    return val


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        if not hasattr(os, "fchmod"):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_checkpoint(
    *,
    goal: str,
    status: str,
    step_count: int = 0,
    provider: str = "ollama",
    model: str = "",
    cwd: Optional[str] = None,
    actions: Optional[List[Dict[str, Any]]] = None,
    messages: Optional[List[Dict[str, Any]]] = None,
    last_outcome: str = "",
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist a sanitized task checkpoint atomically and return its metadata."""
    now = time.time()
    tid = str(task_id or f"chk_{int(now)}_{uuid.uuid4().hex[:6]}").strip()
    tid = re.sub(r"[^a-zA-Z0-9._\-]", "_", tid)
    path = get_checkpoints_dir() / f"{tid}.json"
    existing_created = now
    if path.exists():
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and isinstance(prev.get("created_at"), (int, float)):
                existing_created = float(prev["created_at"])
        except Exception:
            pass

    payload: Dict[str, Any] = {
        "task_id": tid,
        "goal": _sanitize_value(str(goal or "")),
        "created_at": existing_created,
        "updated_at": now,
        "status": str(status or "paused"),
        "step_count": int(step_count or 0),
        "provider": str(provider or "ollama"),
        "model": str(model or ""),
        "cwd": str(cwd or os.getcwd()),
        "actions": _sanitize_value(list(actions or [])),
        "messages": _sanitize_value(list(messages or [])),
        "last_outcome": _sanitize_value(str(last_outcome or status or "")),
    }
    _atomic_write_json(path, payload)
    payload["path"] = str(path)
    return payload


def _resolve_checkpoint_path(id_or_path: str) -> Path:
    raw = str(id_or_path or "").strip()
    if not raw:
        raise FileNotFoundError("Checkpoint ID or path cannot be empty.")
    cand = Path(os.path.expanduser(raw))
    if cand.is_file():
        return cand
    if raw.lower() == "latest":
        latest = resolve_latest_checkpoint()
        if latest is None:
            raise FileNotFoundError(f"No checkpoints found in {get_checkpoints_dir()}.")
        return Path(latest["path"])
    name = raw if raw.endswith(".json") else f"{raw}.json"
    cdir_resolved = get_checkpoints_dir().resolve()
    by_id = (cdir_resolved / name).resolve()
    if by_id.parent != cdir_resolved:
        raise ValueError(f"Invalid checkpoint ID (path traversal rejected): {raw!r}")
    if by_id.is_file():
        return by_id
    raise FileNotFoundError(f"Checkpoint '{raw}' not found in {cdir_resolved}.")


def load_checkpoint(id_or_path: str) -> Dict[str, Any]:
    """Load a checkpoint by task_id, 'latest', or explicit file path."""
    path = _resolve_checkpoint_path(id_or_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid checkpoint format in {path}.")
    data["path"] = str(path)
    return data


def list_checkpoints(limit: int = 20) -> List[Dict[str, Any]]:
    """List saved checkpoints newest first."""
    cdir = get_checkpoints_dir()
    items: List[Dict[str, Any]] = []
    for p in cdir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data.get("task_id"):
                continue
            items.append({
                "task_id": data["task_id"],
                "status": data.get("status", "unknown"),
                "step_count": int(data.get("step_count") or 0),
                "provider": data.get("provider", ""),
                "model": data.get("model", ""),
                "goal": str(data.get("goal") or "")[:100],
                "updated_at": float(data.get("updated_at") or p.stat().st_mtime),
                "path": str(p),
            })
        except Exception:
            continue
    items.sort(key=lambda d: d["updated_at"], reverse=True)
    return items[: max(1, int(limit))]


def resolve_latest_checkpoint() -> Optional[Dict[str, Any]]:
    """Return the most recently updated checkpoint metadata, or None."""
    items = list_checkpoints(limit=1)
    return items[0] if items else None


def format_resume_prompt(checkpoint: Dict[str, Any]) -> str:
    """Build a concise continuation prompt summarizing already-completed actions."""
    goal = str(checkpoint.get("goal") or "").strip()
    actions = checkpoint.get("actions") or []
    step_count = int(checkpoint.get("step_count") or 0)
    lines = [
        "[RESUMING FROM CHECKPOINT]",
        f"Checkpoint ID: {checkpoint.get('task_id')} (completed {step_count} step(s), previous status: {checkpoint.get('status')}).",
        f"Original goal: {goal}",
    ]
    if actions:
        lines.append("Already-completed tool calls (do NOT repeat unless needed to verify):")
        for idx, act in enumerate(actions[-15:], 1):
            if isinstance(act, dict):
                name = act.get("name") or act.get("tool") or "tool"
                args = act.get("arguments") if "arguments" in act else act.get("args", {})
                args_str = json.dumps(args, ensure_ascii=False)[:180]
                lines.append(f"  {idx}. {name}({args_str})")
    lines.append("Continue from where you left off and finish the remaining steps cleanly.")
    return "\n".join(lines)
