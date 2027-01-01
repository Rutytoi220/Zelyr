"""Declarative event-action wiring engine and safe self-editable settings layer.

Allows Zelyr to dynamically wire any named event to any registered action handler
and edit non-security user preferences, while enforcing a hard code-level blocklist
on privacy, permissions, auth tokens, allowlists, and safety gates.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from zelyr.compat import config_dir

logger = logging.getLogger(__name__)

KNOWN_EVENTS: tuple[str, ...] = (
    "ui.send.clicked",
    "task.completed",
    "task.failed",
    "message.received",
)

SUPPORTED_ACTIONS: tuple[str, ...] = (
    "play_sound",
    "notify",
    "log",
    "set_setting",
)

_EVENT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-*]{0,95}$")
_SETTING_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-]{0,95}$")

# Hard code-level blocklist: any setting key containing one of these tokens
# (split on '.', '_', '-', or case boundary) or matching a prefix is immutable.
PROTECTED_SETTING_TOKENS: frozenset[str] = frozenset({
    "privacy",
    "permission",
    "permissions",
    "approval",
    "approvals",
    "ring",
    "sandbox",
    "policy",
    "policies",
    "token",
    "tokens",
    "secret",
    "secrets",
    "auth",
    "authentication",
    "authorization",
    "password",
    "passwd",
    "passphrase",
    "apikey",
    "bearer",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "allowlist",
    "whitelist",
    "blocklist",
    "denylist",
    "security",
    "autopilot",
    "bypass",
})

PROTECTED_SETTING_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "gateway_token",
    "disable_safety",
    "caller_ring",
    "allowed_tools",
    "auth_mode",
    "private_key",
    "signing_key",
    "access_token",
    "refresh_token",
    "bearer_token",
    "csrf",
)

_DEFAULT_AUDIO_PLAYERS: tuple[tuple[str, list[str]], ...] = (
    ("pw-play", ["pw-play", "--"]),
    ("paplay", ["paplay", "--"]),
    ("aplay", ["aplay", "-q", "--"]),
    ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-i"]),
    ("mpv", ["mpv", "--no-video", "--really-quiet", "--"]),
)


def _resolve_state_dir() -> Path:
    override = os.environ.get("ZELYR_CONFIG_DIR", "").strip()
    if override:
        base = Path(os.path.expanduser(override))
    else:
        base = config_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_wiring_path() -> Path:
    override = os.environ.get("ZELYR_WIRING_PATH", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return _resolve_state_dir() / "wiring.json"


def get_settings_path() -> Path:
    override = os.environ.get("ZELYR_SETTINGS_PATH", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return _resolve_state_dir() / "settings.json"


def _read_json_file(path: Path, default: Any) -> Any:
    try:
        if not path.exists():
            return default
        data = json.loads(path.read_text(encoding="utf-8"))
        return data
    except Exception as exc:
        logger.warning("[wiring] Failed reading %s: %s", path, exc)
        return default


def _atomic_write_json(path: Path, data: Any) -> None:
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


def is_protected_setting(key: str) -> bool:
    """Return True if a setting key touches privacy, permissions, auth, or safety."""
    norm = str(key or "").strip().lower()
    if not norm:
        return False
    if any(sub in norm for sub in PROTECTED_SETTING_SUBSTRINGS):
        return True
    tokens = [tok for tok in re.split(r"[._\-/\s]+", norm) if tok]
    return any(tok in PROTECTED_SETTING_TOKENS for tok in tokens)


def list_settings() -> Dict[str, Any]:
    data = _read_json_file(get_settings_path(), {})
    return data if isinstance(data, dict) else {}


def get_setting(key: str, default: Any = None) -> Dict[str, Any]:
    norm_key = str(key or "").strip()
    if not norm_key:
        return {"ok": False, "error": "Missing 'key'. Example: {\"op\": \"get_setting\", \"key\": \"ui.theme\"}"}
    settings = list_settings()
    found = norm_key in settings
    return {
        "ok": True,
        "key": norm_key,
        "value": settings.get(norm_key, default),
        "found": found,
        "protected": is_protected_setting(norm_key),
    }


def set_setting(key: str, value: Any) -> Dict[str, Any]:
    norm_key = str(key or "").strip()
    if not norm_key or not _SETTING_KEY_RE.match(norm_key):
        return {
            "ok": False,
            "error": (
                f"Invalid setting key {key!r}. "
                'Example: {"op": "set_setting", "key": "ui.sound_enabled", "value": "true"}'
            ),
        }
    if is_protected_setting(norm_key):
        return {
            "ok": False,
            "error_type": "PROTECTED_SETTING",
            "error": (
                f"Setting '{norm_key}' is protected (privacy/permissions/auth/safety) "
                "and cannot be modified through self-editing tools."
            ),
        }
    settings = list_settings()
    settings[norm_key] = value
    path = get_settings_path()
    _atomic_write_json(path, settings)
    return {"ok": True, "key": norm_key, "value": value, "path": str(path)}


def _find_audio_player() -> Optional[list[str]]:
    for binary, argv in _DEFAULT_AUDIO_PLAYERS:
        if shutil.which(binary):
            return list(argv)
    return None


def _handle_play_sound(value: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sound_ref = str(value or "").strip()
    if not sound_ref:
        return {"ok": False, "error": "play_sound requires a file path in 'value'."}
    sound_path = Path(os.path.expanduser(sound_ref))
    if not sound_path.is_file():
        return {"ok": False, "error": f"Sound file not found: {sound_path}"}
    player = _find_audio_player()
    if not player:
        return {
            "ok": False,
            "error": "No audio player found on PATH (checked pw-play, paplay, aplay, ffplay, mpv).",
        }
    try:
        proc = subprocess.Popen(
            [*player, str(sound_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {
            "ok": True,
            "action": "play_sound",
            "player": player[0],
            "path": str(sound_path),
            "pid": proc.pid,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to play sound {sound_path}: {exc}"}


def _handle_notify(value: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    msg = str(value or payload.get("message") or "").strip()
    if not msg:
        return {"ok": False, "error": "notify requires a message in 'value'."}
    if os.environ.get("ZELYR_DISABLE_NOTIFY") == "1":
        return {"ok": True, "action": "notify", "skipped": True, "message": msg}
    if not shutil.which("notify-send"):
        return {"ok": False, "error": "notify-send is not installed on PATH."}
    try:
        subprocess.Popen(
            ["notify-send", "--", "Zelyr", msg],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"ok": True, "action": "notify", "message": msg}
    except Exception as exc:
        return {"ok": False, "error": f"notify-send failed: {exc}"}


def _handle_log(value: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    entry = str(value or "").strip() or json.dumps(payload, default=str)
    logger.info("[wiring:log] %s", entry)
    log_path = get_wiring_path().parent / "wiring_events.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry + "\n")
    except OSError:
        pass
    return {"ok": True, "action": "log", "message": entry}


def _handle_set_setting(value: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    raw = str(value or "").strip()
    if "=" not in raw:
        return {"ok": False, "error": "set_setting action expects 'key=value' in 'value'."}
    k, v = raw.split("=", 1)
    return set_setting(k.strip(), v.strip())


ActionHandler = Callable[[str, Dict[str, Any]], Dict[str, Any]]

_ACTION_HANDLERS: Dict[str, ActionHandler] = {
    "play_sound": _handle_play_sound,
    "notify": _handle_notify,
    "log": _handle_log,
    "set_setting": _handle_set_setting,
}


def register_action(name: str, handler: ActionHandler) -> None:
    """Register or override a named action handler dynamically."""
    norm = str(name or "").strip().lower()
    if not norm:
        raise ValueError("Action name must be non-empty.")
    _ACTION_HANDLERS[norm] = handler


def list_rules(event: Optional[str] = None) -> List[Dict[str, Any]]:
    raw = _read_json_file(get_wiring_path(), [])
    rules = raw if isinstance(raw, list) else []
    if event:
        target = str(event).strip()
        return [r for r in rules if isinstance(r, dict) and r.get("event") == target]
    return [r for r in rules if isinstance(r, dict)]


def add_rule(event: str, action: str, value: str, rule_id: Optional[str] = None) -> Dict[str, Any]:
    ev = str(event or "").strip()
    act = str(action or "").strip().lower()
    val = str(value if value is not None else "").strip()
    if not ev or not _EVENT_NAME_RE.match(ev):
        return {
            "ok": False,
            "error": (
                f"Invalid event name {event!r}. Known events: {', '.join(KNOWN_EVENTS)}. "
                'Example: {"op": "wire", "event": "ui.send.clicked", "action": "play_sound", "value": "/path/to/sound.wav"}'
            ),
        }
    if act not in _ACTION_HANDLERS:
        return {
            "ok": False,
            "error": (
                f"Unsupported action {action!r}. Supported actions: {', '.join(sorted(_ACTION_HANDLERS))}. "
                'Example: {"op": "wire", "event": "ui.send.clicked", "action": "play_sound", "value": "/path/to/sound.wav"}'
            ),
        }
    if not val:
        return {
            "ok": False,
            "error": (
                f"Missing 'value' for action '{act}'. "
                f'Example: {{"op": "wire", "event": "{ev}", "action": "{act}", "value": "..."}}'
            ),
        }

    rules = list_rules()
    rid = str(rule_id or uuid.uuid4().hex[:8]).strip()
    rule = {"id": rid, "event": ev, "action": act, "value": val}
    rules = [r for r in rules if r.get("id") != rid]
    rules.append(rule)
    path = get_wiring_path()
    _atomic_write_json(path, rules)
    return {"ok": True, "rule": rule, "path": str(path)}


def remove_rule(rule_id: str) -> Dict[str, Any]:
    rid = str(rule_id or "").strip()
    if not rid:
        return {"ok": False, "error": 'Missing rule id. Example: {"op": "unwire", "id": "<rule_id>"}'}
    rules = list_rules()
    kept = [r for r in rules if r.get("id") != rid]
    if len(kept) == len(rules):
        return {"ok": False, "error": f"Rule '{rid}' not found."}
    path = get_wiring_path()
    _atomic_write_json(path, kept)
    return {"ok": True, "removed": rid, "path": str(path)}


def emit(event: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Emit a named event and execute every matching persisted wiring rule."""
    ev = str(event or "").strip()
    data = dict(payload or {})
    matched: List[Dict[str, Any]] = []
    for rule in list_rules():
        pattern = str(rule.get("event") or "").strip()
        if not pattern:
            continue
        if pattern == ev or fnmatch(ev, pattern):
            act = str(rule.get("action") or "").strip().lower()
            val = str(rule.get("value") or "")
            handler = _ACTION_HANDLERS.get(act)
            if handler is None:
                res = {"ok": False, "error": f"Unknown action '{act}'"}
            else:
                try:
                    res = handler(val, data)
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
            matched.append({"rule_id": rule.get("id"), "action": act, "value": val, "result": res})
    return {"ok": True, "event": ev, "triggered": len(matched), "results": matched}
