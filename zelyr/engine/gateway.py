"""Tailscale/mobile HTTP gateway + WhatsApp channel webhooks.

All endpoints are stdlib ``ThreadingHTTPServer`` based. Secrets live in
``<config_dir>/gateway.json`` and ``<config_dir>/whatsapp.json`` (0o600, 0o700
dirs). Bearer auth gates every ``/v1/*`` endpoint except ``/v1/health``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence
from urllib.parse import parse_qs, quote, urlparse

from zelyr.engine.remote_files import (
    DEFAULT_MAX_FILE_BYTES,
    RemoteFileStore,
    default_allowed_file_roots,
    list_shareable_files,
)

GATEWAY_CONFIG_FILENAME = "gateway.json"
WHATSAPP_CONFIG_FILENAME = "whatsapp.json"

_PWA_DIR = Path(__file__).resolve().parent / "gateway_pwa"
_PWA_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' blob: data:; connect-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
)
_PWA_ROUTES: Dict[str, tuple[str, str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8", "public, max-age=300"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8", "public, max-age=300"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "no-cache"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8", "no-cache"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400"),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=86400"),
}


def _resolve_root(config_dir: Optional[Any] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    from zelyr.compat import config_dir as _cfg

    return Path(_cfg()).expanduser()


def _write_private_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


_UI_SETTINGS_DEFAULTS: Dict[str, Any] = {
    "safety_mode": "ask",
    "wayland_sandbox": "direct",
    "tool_schema_mode": "auto",
    "auto_syntax_check": True,
    "show_thinking": True,
}
_UI_SETTINGS_ENUMS: Dict[str, tuple[str, ...]] = {
    "safety_mode": ("ask", "autopilot"),
    "wayland_sandbox": ("direct", "headless"),
    "tool_schema_mode": ("auto", "compact", "full"),
}
_UI_SETTINGS_BOOLS = ("auto_syntax_check", "show_thinking")


def _read_ui_settings(config_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Return safe, non-secret UI settings merged with beginner-friendly defaults."""
    cfg_path = _resolve_root(config_dir) / "config.json"
    raw = _read_json(cfg_path)
    out = dict(_UI_SETTINGS_DEFAULTS)

    if raw.get("safety_mode") in _UI_SETTINGS_ENUMS["safety_mode"]:
        out["safety_mode"] = str(raw["safety_mode"])
    elif raw.get("auth_mode") == "autopilot":
        out["safety_mode"] = "autopilot"

    for key in ("wayland_sandbox", "tool_schema_mode"):
        val = raw.get(key)
        if isinstance(val, str) and val in _UI_SETTINGS_ENUMS[key]:
            out[key] = val

    for key in _UI_SETTINGS_BOOLS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]

    try:
        from zelyr.core.wayland_sandbox import detect_headless_backends

        backends = [name for name, _ in detect_headless_backends()]
    except Exception:
        backends = []

    return {"settings": out, "wayland_backends": backends}


def _update_ui_settings(config_dir: Optional[Any], updates: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and persist only allowlisted UI settings keys in ``config.json`` (0600)."""
    if not isinstance(updates, Mapping):
        raise ValueError("Settings payload must be a JSON object.")

    cfg_path = _resolve_root(config_dir) / "config.json"
    data = _read_json(cfg_path)

    for key, val in updates.items():
        if key in _UI_SETTINGS_ENUMS:
            allowed = _UI_SETTINGS_ENUMS[key]
            if not isinstance(val, str) or val not in allowed:
                raise ValueError(f"Invalid value for '{key}': expected one of {', '.join(allowed)}.")
            data[key] = val
            if key == "safety_mode":
                data["auth_mode"] = "autopilot" if val == "autopilot" else "basic"
        elif key in _UI_SETTINGS_BOOLS:
            if not isinstance(val, bool):
                raise ValueError(f"Invalid value for '{key}': expected a boolean.")
            data[key] = val
        # Ignore unknown/secret keys strictly (allowlist enforced).

    _write_private_json(cfg_path, data)
    return _read_ui_settings(config_dir)


def _resolve_runtime_stream_settings(
    config_dir: Optional[Any],
    body: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute effective runtime flags for ``/v1/chat/stream`` from ``config.json`` + request body."""
    ui_info = _read_ui_settings(config_dir)
    s = ui_info["settings"]
    mode = str(s.get("tool_schema_mode") or "auto")
    if mode == "compact":
        compact_schemas: Optional[bool] = True
    elif mode == "full":
        compact_schemas = False
    else:
        compact_schemas = None

    if isinstance(body, Mapping) and isinstance(body.get("think"), bool):
        show_thinking = bool(body["think"])
    else:
        show_thinking = bool(s.get("show_thinking", True))

    return {
        "safety_mode": s.get("safety_mode", "ask"),
        "tool_schema_mode": mode,
        "compact_schemas": compact_schemas,
        "show_thinking": show_thinking,
        "wayland_sandbox": s.get("wayland_sandbox", "direct"),
        "wayland_backends": ui_info.get("wayland_backends", []),
    }


class GatewayConfigStore:
    """Read/write `<config_dir>/gateway.json` with an auto-generated bearer token."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.path = self.config_dir / GATEWAY_CONFIG_FILENAME

    def load(self) -> Dict[str, Any]:
        data = _read_json(self.path)
        if not data.get("bearer_token"):
            data["bearer_token"] = secrets.token_urlsafe(32)
            data.setdefault("host", "127.0.0.1")
            data.setdefault("port", 41146)
            self.save(data)
        return data

    def save(self, data: Mapping[str, Any]) -> Path:
        payload: Dict[str, Any] = {
            "bearer_token": str(data.get("bearer_token") or secrets.token_urlsafe(32)),
            "host": str(data.get("host") or "127.0.0.1"),
            "port": int(data.get("port") or 41146),
        }
        if data.get("allowed_file_roots"):
            roots = data.get("allowed_file_roots")
            if isinstance(roots, (list, tuple)):
                payload["allowed_file_roots"] = [str(r) for r in roots if str(r).strip()]
        if data.get("max_file_bytes") is not None:
            try:
                payload["max_file_bytes"] = max(1, int(data["max_file_bytes"]))
            except (TypeError, ValueError):
                pass
        _write_private_json(self.path, payload)
        return self.path

    def setup(self, *, host: str = "127.0.0.1", port: int = 41146, rotate: bool = False) -> Dict[str, Any]:
        current = self.load()
        token = current.get("bearer_token")
        if rotate or not token:
            token = secrets.token_urlsafe(32)
        payload: Dict[str, Any] = {
            **current,
            "bearer_token": token,
            "host": host or "127.0.0.1",
            "port": int(port or 41146),
        }
        self.save(payload)
        return payload


class WhatsAppConfigStore:
    """Read/write `<config_dir>/whatsapp.json` (0o600)."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.path = self.config_dir / WHATSAPP_CONFIG_FILENAME

    def load(self) -> Dict[str, Any]:
        return _read_json(self.path)

    def save(self, data: Mapping[str, Any]) -> Path:
        phones = data.get("allowed_phone_numbers") or []
        if isinstance(phones, str):
            phones = [phones]
        payload = {
            "mode": str(data.get("mode") or "bridge"),
            "api_url": str(data.get("api_url") or ""),
            "api_token": str(data.get("api_token") or ""),
            "verify_token": str(data.get("verify_token") or ""),
            "phone_number_id": str(data.get("phone_number_id") or ""),
            "allowed_phone_numbers": [str(p).strip() for p in phones if str(p).strip()],
        }
        _write_private_json(self.path, payload)
        return self.path

    def setup(self, **kwargs: Any) -> Dict[str, Any]:
        current = self.load()
        merged = {**current, **{k: v for k, v in kwargs.items() if v is not None}}
        self.save(merged)
        return self.load()


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _default_transport(url: str, data: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    import urllib.request

    body = json.dumps(dict(data or {})).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except Exception as exc:
        raise RuntimeError(f"WhatsApp transport failed: {type(exc).__name__}") from None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_whatsapp_payload(body: Mapping[str, Any]) -> list[Dict[str, Any]]:
    """Normalize Evolution API and Meta Cloud API webhook payloads."""
    events: list[Dict[str, Any]] = []
    raw_data = body.get("data")
    data_items = raw_data if isinstance(raw_data, list) else [raw_data]
    for data in data_items:
        if not isinstance(data, Mapping):
            continue
        key = data.get("key") if isinstance(data.get("key"), Mapping) else {}
        message = data.get("message") if isinstance(data.get("message"), Mapping) else {}
        remote = str((key or {}).get("remoteJid") or "")
        text = message.get("conversation")
        if not text and isinstance(message.get("extendedTextMessage"), Mapping):
            text = message["extendedTextMessage"].get("text")
        if remote and isinstance(text, str):
            events.append({"phone": remote.split("@")[0], "text": text, "id": key.get("id")})

    entries = body.get("entry")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            for change in entry.get("changes") or []:
                value = change.get("value") if isinstance(change, Mapping) else {}
                if not isinstance(value, Mapping):
                    continue
                for message in value.get("messages") or []:
                    if not isinstance(message, Mapping):
                        continue
                    text_obj = message.get("text") if isinstance(message.get("text"), Mapping) else {}
                    text = text_obj.get("body")
                    sender = message.get("from")
                    if isinstance(text, str) and sender:
                        events.append({"phone": str(sender), "text": text, "id": message.get("id")})
    return events


DEFAULT_PAIR_TTL_SECONDS = 90
DEFAULT_QR_PAIR_TTL_SECONDS = 180
MAX_PENDING_PAIRS = 5
MAX_CONFIRM_ATTEMPTS = 2
logger = logging.getLogger(__name__)


def build_qr_pairing_uri(host_url: str, pairing_id: str, nonce: str) -> str:
    """Build the canonical ``zelyr://pair`` URI encoded in desktop QR codes."""
    clean_host = str(host_url or "").strip().rstrip("/")
    return (
        f"zelyr://pair?host={quote(clean_host, safe='')}"
        f"&id={quote(str(pairing_id).strip(), safe='')}"
        f"&nonce={quote(str(nonce).strip(), safe='')}"
    )


def render_qr_terminal(uri: str) -> str:
    """Render a compact Unicode QR code for terminal display when ``segno`` is available."""
    try:
        import io
        import segno  # type: ignore[import-not-found]

        qr = segno.make(str(uri or ""), error="m")
        buf = io.StringIO()
        qr.terminal(out=buf, compact=True, border=1)
        return buf.getvalue().rstrip("\n")
    except Exception:
        return ""


class _SlidingWindowRateLimiter:
    """Lightweight thread-safe per-key sliding-window rate limiter."""

    def __init__(self, *, max_calls: int = 20, window_seconds: float = 60.0) -> None:
        self._max_calls = max(1, int(max_calls))
        self._window = max(1.0, float(window_seconds))
        self._lock = threading.Lock()
        self._hits: Dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            kept = [t for t in self._hits.get(key, ()) if t >= cutoff]
            if len(kept) >= self._max_calls:
                self._hits[key] = kept
                return False
            kept.append(now)
            self._hits[key] = kept
            return True


class PairingManager:
    """In-memory, TTL-bounded 3-number matching pairing manager (Google-style approval)."""

    def __init__(self, *, ttl_seconds: int = DEFAULT_PAIR_TTL_SECONDS, max_pending: int = MAX_PENDING_PAIRS) -> None:
        self._ttl_seconds = max(10, int(ttl_seconds))
        self._max_pending = max(1, int(max_pending))
        self._lock = threading.Lock()
        self._requests: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _generate_three_choices() -> tuple[str, list[str]]:
        target_code = f"{secrets.randbelow(90) + 10:02d}"
        choices = [target_code]
        while len(choices) < 3:
            decoy = f"{secrets.randbelow(90) + 10:02d}"
            if decoy not in choices:
                choices.append(decoy)
        secrets.SystemRandom().shuffle(choices)
        return target_code, choices

    def _prune_locked(self, now: float) -> None:
        for req in list(self._requests.values()):
            if req["status"] == "pending" and now >= req["expires_at"]:
                req["status"] = "expired"
                req["issued_token"] = None
                req["nonce"] = ""
        # Drop resolved/expired entries older than 5 minutes past expiry to bound memory.
        stale = [pid for pid, req in self._requests.items() if now >= req["expires_at"] + 300.0]
        for pid in stale:
            self._requests.pop(pid, None)

    def create_request(self, device_name: str, *, ttl_seconds: Optional[int] = None) -> Dict[str, Any]:
        now = time.monotonic()
        eff_ttl = max(10, int(ttl_seconds)) if ttl_seconds is not None else self._ttl_seconds
        clean_name = " ".join(str(device_name or "Android Device").split()).strip()[:64] or "Android Device"

        with self._lock:
            self._prune_locked(now)
            pending_count = sum(1 for r in self._requests.values() if r["status"] == "pending")
            if pending_count >= self._max_pending:
                raise RuntimeError("Too many pending pairing requests. Please wait or respond first.")

            target_code, choices = self._generate_three_choices()
            pair_id = secrets.token_urlsafe(24)
            self._requests[pair_id] = {
                "kind": "request",
                "pair_id": pair_id,
                "device_name": clean_name,
                "target_code": target_code,
                "choices": choices,
                "status": "pending",
                "created_at": now,
                "expires_at": now + eff_ttl,
                "issued_token": None,
                "token_consumed": False,
                "nonce": "",
                "attempts": 0,
                "max_attempts": 1,
            }
            return {
                "pair_id": pair_id,
                "device_name": clean_name,
                "code": target_code,
                "choices": list(choices),
                "expires_in": eff_ttl,
            }

    def start_qr_session(
        self,
        *,
        host_url: str,
        ttl_seconds: Optional[int] = None,
        max_attempts: int = MAX_CONFIRM_ATTEMPTS,
    ) -> Dict[str, Any]:
        """Create a short-lived QR + 3-number confirmation session (desktop-initiated)."""
        now = time.monotonic()
        wall_now = int(time.time())
        eff_ttl = max(10, int(ttl_seconds)) if ttl_seconds is not None else DEFAULT_QR_PAIR_TTL_SECONDS
        eff_attempts = max(1, min(3, int(max_attempts)))
        clean_host = str(host_url or "").strip().rstrip("/")

        with self._lock:
            self._prune_locked(now)
            pending_count = sum(1 for r in self._requests.values() if r["status"] == "pending")
            if pending_count >= self._max_pending:
                raise RuntimeError("Too many pending pairing requests. Please wait or regenerate.")

            target_code, choices = self._generate_three_choices()
            pairing_id = secrets.token_urlsafe(24)
            nonce = secrets.token_urlsafe(16)
            qr_uri = build_qr_pairing_uri(clean_host, pairing_id, nonce)
            self._requests[pairing_id] = {
                "kind": "qr",
                "pair_id": pairing_id,
                "device_name": "Pending Mobile Device",
                "target_code": target_code,
                "choices": choices,
                "status": "pending",
                "created_at": now,
                "expires_at": now + eff_ttl,
                "issued_token": None,
                "token_consumed": False,
                "nonce": nonce,
                "attempts": 0,
                "max_attempts": eff_attempts,
                "host_url": clean_host,
            }
            return {
                "pairing_id": pairing_id,
                "pair_id": pairing_id,
                "nonce": nonce,
                "target_number": target_code,
                "code": target_code,
                "choices": list(choices),
                "expires_in": eff_ttl,
                "expires_at": wall_now + eff_ttl,
                "qr_uri": qr_uri,
                "host_url": clean_host,
            }

    def list_pending(self) -> list[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            out: list[Dict[str, Any]] = []
            for req in self._requests.values():
                if req["status"] != "pending":
                    continue
                out.append({
                    "pair_id": req["pair_id"],
                    "device_name": req["device_name"],
                    "choices": list(req["choices"]),
                    "expires_in": max(0, int(req["expires_at"] - now)),
                })
            return out

    def get_status(self, pair_id: str, *, nonce: Optional[str] = None) -> Dict[str, Any]:
        pid = str(pair_id or "").strip()
        if not pid:
            return {"status": "expired"}
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            req = self._requests.get(pid)
            if req is None:
                return {"status": "expired"}
            status = req["status"]
            if req.get("kind") == "qr":
                out: Dict[str, Any] = {
                    "status": status,
                    "expires_in": max(0, int(req["expires_at"] - now)) if status == "pending" else 0,
                }
                if (
                    status == "pending"
                    and nonce
                    and req.get("nonce")
                    and secrets.compare_digest(str(nonce).strip(), str(req["nonce"]))
                ):
                    out["choices"] = list(req["choices"])
                    out["attempts_remaining"] = max(0, int(req["max_attempts"]) - int(req["attempts"]))
                return out
            if status == "approved" and not req["token_consumed"]:
                token = req["issued_token"]
                req["issued_token"] = None
                req["token_consumed"] = True
                return {"status": "approved", "token": "" if token is None else str(token)}
            return {"status": status}

    def confirm_qr_session(
        self,
        pairing_id: str,
        *,
        nonce: str,
        selected_number: str,
        device_name: str,
        token_issuer: Callable[[], str],
    ) -> Dict[str, Any]:
        """Confirm a QR pairing session using the mobile-selected 2-digit number."""
        pid = str(pairing_id or "").strip()
        prov_nonce = str(nonce or "").strip()
        prov_num = str(selected_number or "").strip()
        clean_name = " ".join(str(device_name or "Android Device").split()).strip()[:64] or "Android Device"
        now = time.monotonic()

        with self._lock:
            self._prune_locked(now)
            req = self._requests.get(pid)
            if req is None or req.get("kind") != "qr" or req["status"] == "expired":
                return {"ok": False, "status": "expired", "error": "Pairing session expired or not found."}
            if req["status"] != "pending":
                return {"ok": False, "status": req["status"], "error": f"Pairing session already {req['status']}."}
            expected_nonce = str(req.get("nonce") or "")
            if not prov_nonce or not expected_nonce or not secrets.compare_digest(prov_nonce, expected_nonce):
                return {"ok": False, "status": "rejected", "error": "Invalid pairing nonce."}

            if prov_num and secrets.compare_digest(prov_num, str(req["target_code"])):
                req["status"] = "confirmed"
                req["device_name"] = clean_name
                req["nonce"] = ""
                req["token_consumed"] = True
                issued = token_issuer()
                return {
                    "ok": True,
                    "status": "confirmed",
                    "device_name": clean_name,
                    "token": "" if issued is None else str(issued),
                }

            req["attempts"] = int(req.get("attempts", 0)) + 1
            remaining = max(0, int(req.get("max_attempts", MAX_CONFIRM_ATTEMPTS)) - req["attempts"])
            if remaining <= 0:
                req["status"] = "rejected"
                req["nonce"] = ""
                req["issued_token"] = None
                return {
                    "ok": False,
                    "status": "rejected",
                    "attempts_remaining": 0,
                    "error": "Wrong number; pairing session invalidated.",
                }
            return {
                "ok": False,
                "status": "retry",
                "attempts_remaining": remaining,
                "error": f"Number did not match ({remaining} attempt remaining).",
            }

    def respond(
        self,
        pair_id: str,
        *,
        choice: Optional[str] = None,
        action: Optional[str] = None,
        token_issuer: Callable[[], str],
    ) -> Dict[str, Any]:
        pid = str(pair_id or "").strip()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            req = self._requests.get(pid)
            if req is None or req["status"] == "expired":
                return {"ok": False, "status": "expired", "error": "Pairing request expired or not found."}
            if req["status"] != "pending":
                return {"ok": False, "status": req["status"], "error": f"Pairing request already {req['status']}."}
            if str(action or "").strip().lower() == "deny":
                req["status"] = "denied"
                req["issued_token"] = None
                return {"ok": True, "status": "denied"}

            provided = str(choice or "").strip()
            if not provided or not secrets.compare_digest(provided, req["target_code"]):
                req["status"] = "denied"
                req["issued_token"] = None
                return {"ok": True, "status": "denied", "error": "Wrong code; request denied."}

            req["status"] = "approved"
            req["issued_token"] = token_issuer()
            return {"ok": True, "status": "approved"}


def _parse_notify_action(stdout: str, choices: Sequence[str]) -> tuple[Optional[str], Optional[str]]:
    """Parse ``notify-send --wait --action=...`` output into ``(choice, action)``.

    Handles both action IDs (``c0``/``c1``/``c2``) and direct numeric labels
    (e.g. ``"42"``), plus ``"deny"``, ``"default"`` (notification body click), and empty output.
    """
    raw = str(stdout or "").strip()
    if not raw:
        return None, None
    picked = raw.splitlines()[-1].strip()
    low = picked.lower()
    if low == "deny":
        return None, "deny"
    if low == "default":
        return None, "default"
    if picked in ("c0", "c1", "c2"):
        idx = int(picked[1])
        if idx < len(choices):
            return str(choices[idx]), None
        return None, None
    for c in choices:
        if picked == str(c):
            return str(c), None
    return None, None


def _open_approve_terminal(port: int) -> bool:
    """Launch a small terminal running ``zelyr gateway approve`` when inline actions aren't used."""
    zelyr_bin = shutil.which("zelyr")
    approve_cmd = (
        [zelyr_bin, "gateway", "approve", "--port", str(int(port))]
        if zelyr_bin
        else [sys.executable, "-m", "zelyr", "gateway", "approve", "--port", str(int(port))]
    )
    for term, flag in (
        ("kitty", "-e"),
        ("foot", "-e"),
        ("alacritty", "-e"),
        ("wezterm", "start"),
        ("konsole", "-e"),
        ("gnome-terminal", "--"),
        ("xterm", "-e"),
    ):
        term_bin = shutil.which(term)
        if not term_bin:
            continue
        try:
            subprocess.Popen(
                [term_bin, flag, *approve_cmd],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except Exception as exc:
            logger.debug("Failed launching %s for pairing approval: %s", term, exc)
    return False


def _dispatch_pair_notification(
    pair_info: Mapping[str, Any],
    *,
    pairing_manager: PairingManager,
    token_issuer: Callable[[], str],
    port: int = 41146,
) -> None:
    """Spawn a daemon thread displaying a 3-number notify-send approval dialog (Linux-first)."""
    if os.environ.get("ZELYR_DISABLE_NOTIFY") == "1":
        return
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        logger.warning("notify-send not found; run 'zelyr gateway approve --port %d' to approve pairing.", port)
        return

    choices = list(pair_info.get("choices") or ())
    if len(choices) != 3:
        return
    pair_id = str(pair_info["pair_id"])
    device_name = str(pair_info.get("device_name") or "Android Device")
    ttl_sec = max(10, int(pair_info.get("expires_in") or DEFAULT_PAIR_TTL_SECONDS))

    def _run() -> None:
        cmd = [
            notify_bin,
            "--wait",
            f"--expire-time={ttl_sec * 1000}",
            "--app-name=Zelyr",
            "--action=default=Open approval prompt",
            f"--action=c0={choices[0]}",
            f"--action=c1={choices[1]}",
            f"--action=c2={choices[2]}",
            "--action=deny=Deny",
            "Zelyr Pairing Request",
            f'Allow "{device_name}"? Tap the matching number shown on your phone.',
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=ttl_sec + 5,
                check=False,
            )
        except Exception as exc:
            logger.warning("notify-send failed for pairing request: %s", exc)
            return
        logger.info(
            "Pairing notify-send finished: rc=%s stdout=%r stderr=%r",
            proc.returncode,
            (proc.stdout or "").strip(),
            (proc.stderr or "").strip(),
        )
        choice, action = _parse_notify_action(proc.stdout or "", choices)
        if choice is not None:
            pairing_manager.respond(pair_id, choice=choice, token_issuer=token_issuer)
        elif action == "deny":
            pairing_manager.respond(pair_id, action="deny", token_issuer=token_issuer)
        elif action == "default":
            opened = _open_approve_terminal(port)
            if not opened:
                logger.warning(
                    "Could not open terminal for pairing approval; run 'zelyr gateway approve --port %d'.",
                    port,
                )

    threading.Thread(target=_run, daemon=True, name="zelyr-pair-notify").start()


def _is_localhost_client(client_address: Any) -> bool:
    if not client_address:
        return False
    ip = str(client_address[0] or "").strip().lower()
    return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def create_gateway_server(
    host: str = "127.0.0.1",
    port: int = 41146,
    *,
    config_dir: Optional[Any] = None,
    transport: Optional[Callable[..., Dict[str, Any]]] = None,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
    allowed_file_roots: Optional[Sequence[Any]] = None,
    max_file_bytes: Optional[int] = None,
    extra_hosts: Optional[Sequence[str]] = None,
    session_db_path: Optional[Any] = None,
    model_lister: Optional[Callable[[], list[str]]] = None,
    model_switcher: Optional[Callable[[str], tuple[bool, str]]] = None,
) -> ThreadingHTTPServer:
    """Create the bearer-authenticated mobile/Tailscale gateway server."""
    from zelyr.engine.remote_router import (
        dispatch_remote_message,
        dispatch_remote_message_rich,
        extract_think_blocks,
        list_local_ollama_models,
        strip_box_drawing,
    )
    from zelyr.engine.workflows import WorkflowStore, run_workflow
    from zelyr.memory.sessions import SessionManager

    gateway_store = GatewayConfigStore(config_dir)
    gateway_config = gateway_store.load()
    whatsapp_store = WhatsAppConfigStore(config_dir)
    reply_transport = transport or _default_transport
    file_store = RemoteFileStore()
    pairing_manager = PairingManager()
    pair_rate_limiter = _SlidingWindowRateLimiter(max_calls=20, window_seconds=60.0)
    token_issuer: Callable[[], str] = lambda: str(gateway_config.get("bearer_token") or "")
    eff_db = session_db_path or (Path(config_dir) / "sessions.db" if config_dir is not None else None)
    session_mgr = SessionManager(db_path=eff_db)
    session_mgr.import_legacy_memory_sessions(config_dir=config_dir)
    session_id_re = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

    def _public_session(rec: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(rec.get("session_id") or ""),
            "title": str(rec.get("title") or "New Session"),
            "model": str(rec.get("model_name") or ""),
            "message_count": int(rec.get("message_count") or 0),
            "updated_at": float(rec.get("updated_at") or 0.0),
            "created_at": float(rec.get("created_at") or 0.0),
        }

    eff_allowed_roots = (
        list(allowed_file_roots)
        if allowed_file_roots is not None
        else gateway_config.get("allowed_file_roots")
    )
    eff_max_file_bytes = int(
        max_file_bytes
        if max_file_bytes is not None
        else (gateway_config.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES)
    )

    class _Handler(BaseHTTPRequestHandler):
        server_version = "ZelyrGateway/1.0"

        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _reply_bytes(
            self,
            status: int,
            body: bytes,
            *,
            content_type: str,
            extra_headers: Optional[Mapping[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _reply(self, status: int, payload: Any, *, content_type: str = "application/json") -> None:
            if content_type == "application/json":
                body = json.dumps(payload, default=str).encode("utf-8")
            else:
                body = str(payload).encode("utf-8")
            self._reply_bytes(status, body, content_type=content_type)

        def _authorized(self) -> bool:
            header = str(self.headers.get("Authorization") or "")
            expected = str(gateway_config.get("bearer_token") or "")
            if not expected or not header.startswith("Bearer "):
                return False
            provided = header[len("Bearer ") :].strip()
            return bool(provided) and secrets.compare_digest(provided, expected)

        def _body(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            try:
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        # ── GET ────────────────────────────────────────────────────────────
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if path in _PWA_ROUTES:
                filename, mime_type, cache_ctrl = _PWA_ROUTES[path]
                asset_path = _PWA_DIR / filename
                if not asset_path.is_file():
                    self._reply(404, {"ok": False, "error": "WebUI asset not found"})
                    return
                self._reply_bytes(
                    200,
                    asset_path.read_bytes(),
                    content_type=mime_type,
                    extra_headers={
                        "Content-Security-Policy": _PWA_CSP,
                        "Cache-Control": cache_ctrl,
                        "Referrer-Policy": "no-referrer",
                    },
                )
                return

            if path == "/v1/health":
                self._reply(200, {"ok": True, "service": "zelyr-gateway"})
                return

            if path == "/v1/pair/status":
                pid = (query.get("id") or [""])[0]
                nonce_q = (query.get("nonce") or [None])[0]
                self._reply(200, pairing_manager.get_status(pid, nonce=nonce_q))
                return

            if path.startswith("/v1/pair/status/") or path.startswith("/pair/status/"):
                prefix = "/v1/pair/status/" if path.startswith("/v1/pair/status/") else "/pair/status/"
                pid = path[len(prefix) :].strip()
                nonce_q = (query.get("nonce") or [None])[0]
                self._reply(200, pairing_manager.get_status(pid, nonce=nonce_q))
                return

            if path == "/v1/pair/pending":
                if not _is_localhost_client(self.client_address):
                    self._reply(403, {"ok": False, "error": "Localhost only"})
                    return
                self._reply(200, {"ok": True, "pending": pairing_manager.list_pending()})
                return

            if path == "/v1/channels/whatsapp":
                config = whatsapp_store.load()
                mode = (query.get("hub.mode") or [""])[0]
                token = (query.get("hub.verify_token") or [""])[0]
                challenge = (query.get("hub.challenge") or [""])[0]
                expected = str(config.get("verify_token") or "")
                if mode == "subscribe" and expected and secrets.compare_digest(token, expected):
                    self._reply(200, challenge, content_type="text/plain")
                else:
                    self._reply(403, {"ok": False, "error": "Verification failed."})
                return

            if not self._authorized():
                self._reply(401, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/v1/status":
                from zelyr.config import get_config
                from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

                try:
                    cfg = get_config()
                    telemetry = collect_subsystem_telemetry(config_dir=config_dir, config=cfg)
                    ui_info = _read_ui_settings(config_dir)
                    payload: Dict[str, Any] = {
                        "ok": True,
                        "status": telemetry,
                        "wayland_sandbox": ui_info["settings"]["wayland_sandbox"],
                        "wayland_backends": ui_info["wayland_backends"],
                    }
                    raw_accent = str(getattr(getattr(cfg, "tui", None), "accent", "") or "").strip()
                    if not raw_accent:
                        raw_accent = str(gateway_store.load().get("accent") or "").strip()
                    if re.fullmatch(r"#[0-9a-fA-F]{6}", raw_accent):
                        payload["accent"] = raw_accent.lower()
                    self._reply(200, payload)
                except Exception as exc:
                    self._reply(500, {"ok": False, "error": str(exc)})
                return

            if path == "/v1/models":
                from zelyr.config import get_config

                cfg = get_config()
                provider = str(getattr(cfg, "provider", "ollama") or "ollama")
                active = str(getattr(cfg, "ollama_model", "unknown") or "unknown")
                base_url = (
                    cfg.get_effective_ollama_base_url()
                    if hasattr(cfg, "get_effective_ollama_base_url")
                    else getattr(cfg, "ollama_base_url", "http://127.0.0.1:11434")
                )
                models = model_lister() if model_lister is not None else list_local_ollama_models(base_url)
                self._reply(
                    200,
                    {"ok": True, "provider": provider, "active_model": active, "models": models},
                )
                return

            if path == "/v1/ollama/status":
                from zelyr.config import get_config as _get_config
                from zelyr.core.ollama_runtime import get_ollama_status

                base_url = str(getattr(_get_config(), "ollama_base_url", "http://127.0.0.1:11434") or "http://127.0.0.1:11434")
                self._reply(200, {"ok": True, **get_ollama_status(base_url)})
                return

            if path == "/v1/settings":
                self._reply(200, {"ok": True, **_read_ui_settings(config_dir)})
                return

            if path == "/v1/sessions":
                rows = session_mgr.list_sessions(limit=50)
                self._reply(200, {"ok": True, "sessions": [_public_session(r) for r in rows]})
                return

            if path.startswith("/v1/sessions/"):
                sid = path[len("/v1/sessions/") :].strip()
                if not session_id_re.match(sid):
                    self._reply(400, {"ok": False, "error": "Invalid session id."})
                    return
                rec = session_mgr.get_session(sid)
                if rec is None:
                    self._reply(404, {"ok": False, "error": "Session not found."})
                    return
                raw_msgs = session_mgr.get_messages(sid)
                pub_msgs = []
                for m in raw_msgs:
                    role = str(m.get("role") or "user")
                    content = str(m.get("content") or "")
                    item: Dict[str, Any] = {
                        "role": role,
                        "content": content,
                        "timestamp": m.get("timestamp"),
                    }
                    if role == "assistant":
                        vis, thought = extract_think_blocks(content)
                        item["content"] = vis
                        if thought:
                            item["thought"] = thought
                        if m.get("tool_calls"):
                            item["tool_calls"] = list(m["tool_calls"])
                    pub_msgs.append(item)
                self._reply(200, {"ok": True, "session": _public_session(rec), "messages": pub_msgs})
                return

            if path == "/v1/flows":
                store = WorkflowStore(config_dir)
                items = []
                for name in store.names():
                    try:
                        data = store.load(name)
                        items.append(
                            {
                                "name": name,
                                "trigger": str((data.get("trigger") or {}).get("type") or "manual"),
                                "nodes": len(data.get("nodes") or []),
                            }
                        )
                    except Exception:
                        items.append({"name": name, "trigger": "invalid", "nodes": 0})
                self._reply(200, {"ok": True, "count": len(items), "flows": items})
                return

            if path == "/v1/files/list":
                qs = parse_qs(parsed.query)
                root_arg = (qs.get("root") or [""])[0]
                dir_arg = (qs.get("dir") or [""])[0]
                q_arg = (qs.get("q") or [""])[0]
                res = list_shareable_files(
                    eff_allowed_roots,
                    root=root_arg or None,
                    subpath=dir_arg,
                    query=q_arg,
                )
                if not res.get("ok"):
                    err_l = str(res.get("error") or "").lower()
                    code = 403 if ("blocked" in err_l or "outside" in err_l or "traversal" in err_l) else 400
                    self._reply(code, res)
                    return
                self._reply(200, res)
                return

            if path.startswith("/v1/files/"):
                token = path[len("/v1/files/") :].strip()
                if not token or "/" in token:
                    self._reply(404, {"ok": False, "error": "Invalid download token."})
                    return
                att, err = file_store.resolve(token)
                if att is None:
                    code = 403 if err and "blocked" in err.lower() else 404
                    self._reply(code, {"ok": False, "error": err or "Invalid or expired download token."})
                    return
                try:
                    raw_bytes = att.path.read_bytes()
                except OSError as exc:
                    self._reply(404, {"ok": False, "error": f"File unavailable: {exc}"})
                    return
                safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", att.filename) or "download"
                self._reply_bytes(
                    200,
                    raw_bytes,
                    content_type=att.mime_type,
                    extra_headers={
                        "Content-Disposition": f"attachment; filename=\"{safe_name}\"; filename*=UTF-8''{quote(att.filename)}",
                        "Cache-Control": "no-store",
                    },
                )
                return

            self._reply(404, {"ok": False, "error": "Not found"})

        # ── POST ───────────────────────────────────────────────────────────
        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path in ("/v1/pair/start", "/pair/start"):
                client_ip = str(self.client_address[0] or "unknown")
                if not _is_localhost_client(self.client_address) and not self._authorized():
                    self._reply(403, {"ok": False, "error": "Localhost or bearer authorization required"})
                    return
                if not pair_rate_limiter.allow(f"start:{client_ip}"):
                    self._reply(429, {"ok": False, "error": "Too many pairing attempts. Please wait and try again."})
                    return
                body = self._body()
                bind_port = int(self.server.server_address[1])
                raw_host = str(body.get("host_url") or "").strip()
                if not raw_host:
                    ts_ip = detect_tailscale_ipv4()
                    raw_host = f"http://{ts_ip}:{bind_port}" if ts_ip else f"http://127.0.0.1:{bind_port}"
                ttl_raw = body.get("ttl_seconds")
                ttl_val = int(ttl_raw) if isinstance(ttl_raw, (int, float)) else None
                try:
                    info = pairing_manager.start_qr_session(host_url=raw_host, ttl_seconds=ttl_val)
                except RuntimeError as exc:
                    self._reply(429, {"ok": False, "error": str(exc)})
                    return
                self._reply(200, {"ok": True, **info})
                return

            if path in ("/v1/pair/confirm", "/pair/confirm"):
                client_ip = str(self.client_address[0] or "unknown")
                if not pair_rate_limiter.allow(f"confirm:{client_ip}"):
                    self._reply(429, {"ok": False, "error": "Too many pairing attempts. Please wait and try again."})
                    return
                body = self._body()
                res = pairing_manager.confirm_qr_session(
                    str(body.get("pairing_id") or body.get("pair_id") or ""),
                    nonce=str(body.get("nonce") or ""),
                    selected_number=str(body.get("selected_number") or body.get("choice") or ""),
                    device_name=str(body.get("device_name") or "Android Device"),
                    token_issuer=token_issuer,
                )
                status = str(res.get("status") or "")
                if res.get("ok"):
                    code = 200
                elif status == "expired":
                    code = 404
                elif status == "retry":
                    code = 400
                else:
                    code = 409
                self._reply(code, res)
                return

            if path == "/v1/pair/request":
                body = self._body()
                device_name = str(body.get("device_name") or "Android Device")
                try:
                    info = pairing_manager.create_request(device_name)
                except RuntimeError as exc:
                    self._reply(429, {"ok": False, "error": str(exc)})
                    return
                _dispatch_pair_notification(
                    info,
                    pairing_manager=pairing_manager,
                    token_issuer=token_issuer,
                    port=int(self.server.server_address[1]),
                )
                self._reply(
                    200,
                    {
                        "pair_id": info["pair_id"],
                        "code": info["code"],
                        "expires_in": info["expires_in"],
                    },
                )
                return

            if path == "/v1/pair/respond":
                if not _is_localhost_client(self.client_address):
                    self._reply(403, {"ok": False, "error": "Localhost only"})
                    return
                body = self._body()
                res = pairing_manager.respond(
                    str(body.get("pair_id") or ""),
                    choice=body.get("choice"),
                    action=body.get("action"),
                    token_issuer=token_issuer,
                )
                code = 200 if res.get("ok") else (404 if res.get("status") == "expired" else 409)
                self._reply(code, res)
                return

            if path == "/v1/channels/whatsapp":
                config = whatsapp_store.load()
                allowed = {_digits(p) for p in (config.get("allowed_phone_numbers") or [])}
                body = self._body()
                events = _parse_whatsapp_payload(body)
                processed = 0
                ignored = 0
                for event in events:
                    phone = _digits(event.get("phone"))
                    if not allowed or phone not in allowed:
                        ignored += 1
                        continue
                    reply = dispatch_remote_message(
                        str(event.get("text") or ""),
                        source="whatsapp",
                        config_dir=config_dir,
                        orchestrator_runner=orchestrator_runner,
                    )
                    processed += 1
                    target_url = str(config.get("api_url") or "https://graph.facebook.com/v20.0")
                    if str(config.get("mode") or "bridge") == "cloud":
                        url = f"{target_url.rstrip('/')}/{config.get('phone_number_id') or ''}/messages"
                        payload = {
                            "messaging_product": "whatsapp",
                            "to": phone,
                            "text": {"body": reply},
                        }
                    else:
                        url = f"{target_url.rstrip('/')}/message/sendText"
                        payload = {"number": phone, "text": reply, "to": phone}
                    try:
                        reply_transport(url, payload)
                    except Exception:
                        pass
                self._reply(200, {"ok": True, "processed": processed, "ignored": ignored})
                return

            if not self._authorized():
                self._reply(401, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/v1/backups/undo":
                body = self._body()
                backup_id = str(body.get("backup_id") or "").strip()
                if not backup_id:
                    self._reply(
                        400,
                        {
                            "ok": False,
                            "backup_id": "",
                            "status": "failed",
                            "error": "invalid_backup_id",
                            "message": "backup_id is required.",
                            "original_path": None,
                        },
                    )
                    return
                from zelyr.core.file_backups import undo_backup

                res = undo_backup(backup_id)
                if res.get("ok"):
                    code = 200
                elif res.get("error") == "not_found":
                    code = 404
                elif res.get("error") == "invalid_backup_id":
                    code = 400
                elif res.get("error") in (
                    "external_modification",
                    "already_undone",
                    "symlink_rejected",
                    "backup_corrupted",
                    "backup_missing",
                    "not_available",
                ):
                    code = 409
                else:
                    code = 500
                self._reply(code, res)
                return

            if path == "/v1/ollama/start":
                from zelyr.config import get_config as _get_config
                from zelyr.core.ollama_runtime import ensure_ollama_running, get_ollama_status

                base_url = str(getattr(_get_config(), "ollama_base_url", "http://127.0.0.1:11434") or "http://127.0.0.1:11434")
                started = ensure_ollama_running(base_url, timeout_s=8.0)
                st = get_ollama_status(base_url)
                code = 200 if started else (409 if not st.get("installed") else 500)
                self._reply(code, {"ok": bool(started), **st})
                return

            if path == "/v1/ollama/install":
                from zelyr.core.ollama_runtime import install_ollama

                res = install_ollama()
                self._reply(200 if res.get("ok") else 409, res)
                return

            if path == "/v1/settings":
                body = self._body()
                try:
                    updated = _update_ui_settings(config_dir, body)
                except ValueError as exc:
                    self._reply(400, {"ok": False, "error": str(exc)})
                    return
                self._reply(200, {"ok": True, **updated})
                return

            if path == "/v1/sessions":
                body = self._body()
                title = " ".join(str(body.get("title") or "New Session").split()).strip()[:120] or "New Session"
                sid = session_mgr.create_session(title=title)
                rec = session_mgr.get_session(sid) or {"session_id": sid, "title": title}
                self._reply(200, {"ok": True, "session": _public_session(rec)})
                return

            if path == "/v1/chat":
                body = self._body()
                message = str(body.get("message") or "")
                raw_sid = str(body.get("session_id") or "").strip()
                if not message.strip():
                    self._reply(400, {"ok": False, "error": "message is required"})
                    return
                if raw_sid and not session_id_re.match(raw_sid):
                    self._reply(400, {"ok": False, "error": "Invalid session_id"})
                    return
                eff_sid = raw_sid or session_mgr.create_session()
                sess_rec = session_mgr.get_session(eff_sid)
                if sess_rec is None:
                    session_mgr.create_session(session_id=eff_sid)
                    sess_rec = session_mgr.get_session(eff_sid)

                prior_msgs = session_mgr.get_messages(eff_sid)
                rich = dispatch_remote_message_rich(
                    message,
                    source="gateway",
                    session_id=eff_sid,
                    config_dir=config_dir,
                    orchestrator_runner=orchestrator_runner,
                    allowed_file_roots=eff_allowed_roots,
                    max_file_bytes=eff_max_file_bytes,
                    file_store=file_store,
                    history=prior_msgs,
                    model_lister=model_lister,
                    model_switcher=model_switcher,
                )
                public_attachments = []
                reply_text = strip_box_drawing(rich.text) if rich.card is not None else rich.text
                for att in rich.attachments:
                    if att.token:
                        public_attachments.append(att.to_public_dict())
                        continue
                    stored, reg_err = file_store.register(
                        att.path,
                        allowed_roots=eff_allowed_roots,
                        max_bytes=eff_max_file_bytes,
                    )
                    if stored is not None:
                        public_attachments.append(stored.to_public_dict())
                    elif reg_err:
                        reply_text = f"File download refused: {reg_err}"

                session_mgr.append_message(eff_sid, "user", message.strip())
                stored_assistant = (
                    f"<think>{rich.thought}</think>\n{rich.text}" if rich.thought else rich.text
                )
                session_mgr.append_message(
                    eff_sid,
                    "assistant",
                    stored_assistant,
                    tool_calls=rich.tool_calls or None,
                )
                cur_title = str((sess_rec or {}).get("title") or "New Session")
                if cur_title == "New Session" and not message.strip().startswith("/"):
                    auto_title = " ".join(message.strip().split())[:48]
                    if auto_title:
                        session_mgr.rename_session(eff_sid, auto_title)
                        cur_title = auto_title

                chat_resp: Dict[str, Any] = {
                    "ok": True,
                    "reply": reply_text,
                    "session_id": eff_sid,
                    "title": cur_title,
                    "attachments": public_attachments,
                    "choices": list(rich.choices),
                }
                if rich.card is not None:
                    chat_resp["card"] = rich.card
                if rich.thought:
                    chat_resp["thought"] = rich.thought
                if rich.tool_calls:
                    chat_resp["tool_calls"] = list(rich.tool_calls)
                self._reply(200, chat_resp)
                return

            if path == "/v1/chat/stream":
                body = self._body()
                message = str(body.get("message") or "")
                raw_sid = str(body.get("session_id") or "").strip()
                if not message.strip():
                    self._reply(400, {"ok": False, "error": "message is required"})
                    return
                if raw_sid and not session_id_re.match(raw_sid):
                    self._reply(400, {"ok": False, "error": "Invalid session_id"})
                    return
                eff_sid = raw_sid or session_mgr.create_session()
                sess_rec = session_mgr.get_session(eff_sid)
                if sess_rec is None:
                    session_mgr.create_session(session_id=eff_sid)
                    sess_rec = session_mgr.get_session(eff_sid)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                def _sse_emit(event: str, payload: Dict[str, Any]) -> None:
                    chunk = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()

                try:
                    prior_msgs = session_mgr.get_messages(eff_sid)
                    stripped_msg = message.strip()
                    if orchestrator_runner is None and not stripped_msg.startswith("/"):
                        import asyncio as _asyncio

                        from zelyr.agents.completion_guard import (
                            apply_browser_access_contradiction_guard,
                            apply_goal_substitution_guard,
                            apply_grounded_completion_guard,
                            synthesize_step_limit_summary,
                        )
                        from zelyr.agents.native_orchestrator import NativeOrchestrator
                        from zelyr.config import get_config as _get_config

                        cfg = _get_config()
                        orch = NativeOrchestrator(max_steps=8)
                        recorded_calls: list[Dict[str, Any]] = []
                        orig_exec = orch.execute_tool

                        async def _streaming_exec(t_name: str, **kwargs: Any) -> Any:
                            import time as _time
                            import uuid as _uuid

                            from zelyr.core.file_backups import (
                                current_backup_records,
                                current_tool_call_id,
                            )

                            call_id = f"tc_{_uuid.uuid4().hex[:10]}"
                            name_str = str(t_name)
                            try:
                                args_preview = json.dumps(kwargs, ensure_ascii=False, default=str)[:2000]
                            except Exception:
                                args_preview = str(kwargs)[:2000]

                            # Concise 1-line summary (command or path/action)
                            summary = ""
                            for k in ("command", "cmd", "path", "query", "url"):
                                if kwargs.get(k):
                                    summary = str(kwargs[k])
                                    break
                            if not summary and kwargs.get("action"):
                                summary = str(kwargs["action"])
                            summary = " ".join(summary.split())[:120]

                            _sse_emit("tool", {
                                "id": call_id,
                                "name": name_str,
                                "status": "running",
                                "summary": summary,
                                "args": args_preview,
                            })
                            backup_bucket: list[Dict[str, Any]] = []
                            tok_cid = current_tool_call_id.set(call_id)
                            tok_bks = current_backup_records.set(backup_bucket)
                            t_start = _time.monotonic()
                            try:
                                res = await orig_exec(t_name, **kwargs)
                                dur_ms = round((_time.monotonic() - t_start) * 1000)
                                res_preview = str(res if res is not None else "")[:2000]
                                recorded_calls.append({"id": call_id, "name": name_str, "args": kwargs, "ok": True})
                                ev_payload: Dict[str, Any] = {
                                    "id": call_id,
                                    "name": name_str,
                                    "status": "done",
                                    "summary": summary,
                                    "args": args_preview,
                                    "result": res_preview,
                                    "duration_ms": dur_ms,
                                }
                                if backup_bucket:
                                    ev_payload.update(backup_bucket[-1])
                                _sse_emit("tool", ev_payload)
                                return res
                            except Exception as t_exc:
                                dur_ms = round((_time.monotonic() - t_start) * 1000)
                                err_preview = str(t_exc)[:2000]
                                recorded_calls.append({
                                    "id": call_id,
                                    "name": name_str,
                                    "args": kwargs,
                                    "ok": False,
                                    "error": err_preview,
                                })
                                ev_payload = {
                                    "id": call_id,
                                    "name": name_str,
                                    "status": "error",
                                    "summary": summary,
                                    "args": args_preview,
                                    "result": err_preview,
                                    "duration_ms": dur_ms,
                                }
                                if backup_bucket:
                                    ev_payload.update(backup_bucket[-1])
                                _sse_emit("tool", ev_payload)
                                raise
                            finally:
                                current_tool_call_id.reset(tok_cid)
                                current_backup_records.reset(tok_bks)

                        orch.execute_tool = _streaming_exec
                        rt_settings = _resolve_runtime_stream_settings(config_dir, body)
                        eff_think = bool(rt_settings["show_thinking"])
                        if rt_settings["compact_schemas"] is not None:
                            try:
                                cfg.compact_schemas = bool(rt_settings["compact_schemas"])
                            except Exception:
                                pass
                            if getattr(orch, "config", None) is not None:
                                try:
                                    orch.config.compact_schemas = bool(rt_settings["compact_schemas"])
                                except Exception:
                                    pass
                        history_msgs: list[Dict[str, Any]] = [
                            {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
                            for m in prior_msgs[-12:]
                        ]
                        history_msgs.append({"role": "user", "content": stripped_msg})
                        payload_stream: Dict[str, Any] = {
                            "model": str(getattr(cfg, "ollama_model", "gemma4:e4b") or "gemma4:e4b"),
                            "messages": history_msgs,
                            "stream": True,
                            "think": eff_think,
                        }
                        if rt_settings["compact_schemas"] is not None:
                            payload_stream["compact_schemas"] = bool(rt_settings["compact_schemas"])

                        thought_parts: list[str] = []
                        token_parts: list[str] = []
                        in_think = False
                        reached_step_limit = False

                        def _emit_token(raw_text: str) -> None:
                            nonlocal reached_step_limit
                            if not raw_text:
                                return
                            if "Reached maximum autonomous ReAct steps" in raw_text:
                                reached_step_limit = True
                                cleaned = re.sub(
                                    r"\s*\[Notice:\s*Reached maximum autonomous ReAct steps\s*\(\d+\)\.\]\s*",
                                    "",
                                    raw_text,
                                    flags=re.IGNORECASE,
                                )
                                if not cleaned:
                                    return
                                raw_text = cleaned
                            token_parts.append(raw_text)
                            _sse_emit("token", {"delta": raw_text})

                        def _emit_mixed(text_chunk: str) -> None:
                            nonlocal in_think
                            rem = text_chunk
                            while rem:
                                if not in_think:
                                    idx_open = rem.find("<think>")
                                    if idx_open == -1:
                                        _emit_token(rem)
                                        break
                                    before = rem[:idx_open]
                                    if before:
                                        _emit_token(before)
                                    in_think = True
                                    rem = rem[idx_open + 7 :]
                                else:
                                    idx_close = rem.find("</think>")
                                    if idx_close == -1:
                                        if rem:
                                            thought_parts.append(rem)
                                            if eff_think:
                                                _sse_emit("thought", {"delta": rem})
                                        break
                                    inside = rem[:idx_close]
                                    if inside:
                                        thought_parts.append(inside)
                                        if eff_think:
                                            _sse_emit("thought", {"delta": inside})
                                    in_think = False
                                    rem = rem[idx_close + 8 :]

                        async def _run_stream() -> None:
                            try:
                                from zelyr.core.ollama_runtime import ensure_ollama_running, is_local_ollama_url

                                ollama_url = str(getattr(cfg, "ollama_base_url", "http://127.0.0.1:11434") or "http://127.0.0.1:11434")
                                if is_local_ollama_url(ollama_url):
                                    ensure_ollama_running(ollama_url, timeout_s=8.0)
                            except Exception:
                                pass
                            async for chunk in orch.generate_stream(payload_stream):
                                choices = chunk.get("choices") or []
                                if not choices:
                                    continue
                                delta = choices[0].get("delta") or {}
                                r_delta = delta.get("reasoning_content") or delta.get("thinking")
                                if isinstance(r_delta, str) and r_delta:
                                    thought_parts.append(r_delta)
                                    if eff_think:
                                        _sse_emit("thought", {"delta": r_delta})
                                c_delta = delta.get("content")
                                if isinstance(c_delta, str) and c_delta:
                                    _emit_mixed(c_delta)

                        _asyncio.run(_run_stream())

                        full_thought = "".join(thought_parts).strip()
                        full_reply = "".join(token_parts).strip()
                        if reached_step_limit:
                            synthesized = synthesize_step_limit_summary(
                                stripped_msg, full_reply, recorded_calls
                            )
                            if not full_reply:
                                full_reply = synthesized
                                _sse_emit("token", {"delta": synthesized})
                        guarded, guard_hit = apply_grounded_completion_guard(full_reply, recorded_calls)
                        sub_guarded, sub_hit = apply_goal_substitution_guard(stripped_msg, guarded, recorded_calls)
                        if sub_hit:
                            guarded = sub_guarded
                            guard_hit = True
                        br_guarded, br_hit = apply_browser_access_contradiction_guard(guarded, recorded_calls)
                        if br_hit:
                            guarded = br_guarded
                            guard_hit = True
                        if guard_hit:
                            corr = f"\n\n> {guarded}"
                            _sse_emit("token", {"delta": corr})
                            full_reply = f"{full_reply}{corr}".strip()

                        session_mgr.append_message(eff_sid, "user", stripped_msg)
                        stored_assistant = (
                            f"<think>{full_thought}</think>\n{full_reply}" if full_thought else full_reply
                        )
                        session_mgr.append_message(
                            eff_sid,
                            "assistant",
                            stored_assistant,
                            tool_calls=recorded_calls or None,
                        )
                        cur_title = str((sess_rec or {}).get("title") or "New Session")
                        if cur_title == "New Session":
                            auto_title = " ".join(stripped_msg.split())[:48]
                            if auto_title:
                                session_mgr.rename_session(eff_sid, auto_title)
                                cur_title = auto_title
                        _sse_emit("done", {"session_id": eff_sid, "title": cur_title})
                        return

                    rich = dispatch_remote_message_rich(
                        message,
                        source="gateway",
                        session_id=eff_sid,
                        config_dir=config_dir,
                        orchestrator_runner=orchestrator_runner,
                        allowed_file_roots=eff_allowed_roots,
                        max_file_bytes=eff_max_file_bytes,
                        file_store=file_store,
                        history=prior_msgs,
                        model_lister=model_lister,
                        model_switcher=model_switcher,
                    )
                    reply_text = strip_box_drawing(rich.text) if rich.card is not None else rich.text

                    if rich.thought:
                        step = 48
                        for i in range(0, len(rich.thought), step):
                            _sse_emit("thought", {"delta": rich.thought[i : i + step]})

                    for tc in rich.tool_calls or []:
                        t_name = str(tc.get("name") or "").strip() if isinstance(tc, dict) else ""
                        if t_name:
                            _sse_emit("tool", {"name": t_name, "status": "running"})
                            _sse_emit("tool", {"name": t_name, "status": "done"})

                    if reply_text:
                        step = 24
                        for i in range(0, len(reply_text), step):
                            _sse_emit("token", {"delta": reply_text[i : i + step]})

                    session_mgr.append_message(eff_sid, "user", message.strip())
                    stored_assistant = (
                        f"<think>{rich.thought}</think>\n{rich.text}" if rich.thought else rich.text
                    )
                    session_mgr.append_message(
                        eff_sid,
                        "assistant",
                        stored_assistant,
                        tool_calls=rich.tool_calls or None,
                    )
                    cur_title = str((sess_rec or {}).get("title") or "New Session")
                    if cur_title == "New Session" and not message.strip().startswith("/"):
                        auto_title = " ".join(message.strip().split())[:48]
                        if auto_title:
                            session_mgr.rename_session(eff_sid, auto_title)
                            cur_title = auto_title

                    _sse_emit("done", {"session_id": eff_sid, "title": cur_title})
                except Exception as exc:
                    try:
                        _sse_emit("error", {"message": str(exc)})
                    except Exception:
                        pass
                return

            if path == "/v1/files/share":
                body = self._body()
                req_root = str(body.get("root") or "").strip()
                req_path = str(body.get("path") or "").strip()
                if not req_path or "\x00" in req_path:
                    self._reply(400, {"ok": False, "error": "path is required"})
                    return
                candidate: Any = req_path
                if req_root:
                    roots_pool = (
                        [Path(os.path.realpath(os.path.expanduser(str(r)))) for r in eff_allowed_roots]
                        if eff_allowed_roots is not None
                        else default_allowed_file_roots()
                    )
                    matched_root = next((r for r in roots_pool if r.name.lower() == req_root.lower()), None)
                    if matched_root is None:
                        self._reply(400, {"ok": False, "error": f"Unknown file root '{req_root}'."})
                        return
                    if os.path.isabs(req_path):
                        self._reply(403, {"ok": False, "error": "Relative path required when root is specified."})
                        return
                    candidate = matched_root / req_path
                stored, reg_err = file_store.register(
                    candidate,
                    allowed_roots=eff_allowed_roots,
                    max_bytes=eff_max_file_bytes,
                )
                if stored is None:
                    err_l = str(reg_err or "").lower()
                    code = 403 if ("blocked" in err_l or "outside" in err_l or "traversal" in err_l) else 404
                    self._reply(code, {"ok": False, "error": reg_err or "File not shareable."})
                    return
                self._reply(200, {"ok": True, "attachment": stored.to_public_dict()})
                return

            flow_prefix = "/v1/flows/"
            if path.startswith(flow_prefix) and path.endswith("/run"):
                name = path[len(flow_prefix) : -len("/run")].strip("/")
                if not name:
                    self._reply(400, {"ok": False, "error": "flow name is required"})
                    return
                try:
                    result = asyncio.run(run_workflow(name, config_dir=config_dir))
                except Exception as exc:
                    self._reply(404, {"ok": False, "error": str(exc)})
                    return
                self._reply(200, result)
                return

            if path == "/v1/files/list":
                qs = parse_qs(parsed.query)
                root_arg = (qs.get("root") or [""])[0]
                dir_arg = (qs.get("dir") or [""])[0]
                q_arg = (qs.get("q") or [""])[0]
                res = list_shareable_files(
                    eff_allowed_roots,
                    root=root_arg or None,
                    subpath=dir_arg,
                    query=q_arg,
                )
                if not res.get("ok"):
                    err_l = str(res.get("error") or "").lower()
                    code = 403 if ("blocked" in err_l or "outside" in err_l or "traversal" in err_l) else 400
                    self._reply(code, res)
                    return
                self._reply(200, res)
                return

            if path.startswith("/v1/files/"):
                token = path[len("/v1/files/") :].strip()
                if not token or "/" in token:
                    self._reply(404, {"ok": False, "error": "Invalid download token."})
                    return
                att, err = file_store.resolve(token)
                if att is None:
                    code = 403 if err and "blocked" in err.lower() else 404
                    self._reply(code, {"ok": False, "error": err or "Invalid or expired download token."})
                    return
                try:
                    raw_bytes = att.path.read_bytes()
                except OSError as exc:
                    self._reply(404, {"ok": False, "error": f"File unavailable: {exc}"})
                    return
                safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", att.filename) or "download"
                self._reply_bytes(
                    200,
                    raw_bytes,
                    content_type=att.mime_type,
                    extra_headers={
                        "Content-Disposition": f"attachment; filename=\"{safe_name}\"; filename*=UTF-8''{quote(att.filename)}",
                        "Cache-Control": "no-store",
                    },
                )
                return

            self._reply(404, {"ok": False, "error": "Not found"})

        # ── PATCH / DELETE ─────────────────────────────────────────────────
        def do_PATCH(self) -> None:  # noqa: N802
            if not self._authorized():
                self._reply(401, {"ok": False, "error": "Unauthorized"})
                return
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path.startswith("/v1/sessions/"):
                sid = path[len("/v1/sessions/") :].strip()
                if not session_id_re.match(sid):
                    self._reply(400, {"ok": False, "error": "Invalid session id."})
                    return
                body = self._body()
                title = " ".join(str(body.get("title") or "").split()).strip()
                if not title:
                    self._reply(400, {"ok": False, "error": "title is required"})
                    return
                if not session_mgr.rename_session(sid, title):
                    self._reply(404, {"ok": False, "error": "Session not found."})
                    return
                rec = session_mgr.get_session(sid) or {"session_id": sid, "title": title}
                self._reply(200, {"ok": True, "session": _public_session(rec)})
                return
            self._reply(404, {"ok": False, "error": "Not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._authorized():
                self._reply(401, {"ok": False, "error": "Unauthorized"})
                return
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path.startswith("/v1/sessions/"):
                sid = path[len("/v1/sessions/") :].strip()
                if not session_id_re.match(sid):
                    self._reply(400, {"ok": False, "error": "Invalid session id."})
                    return
                if not session_mgr.delete_session(sid):
                    self._reply(404, {"ok": False, "error": "Session not found."})
                    return
                self._reply(200, {"ok": True, "deleted": sid})
                return
            self._reply(404, {"ok": False, "error": "Not found"})

    class _GatewayServer(ThreadingHTTPServer):
        """Primary listener that also drives optional secondary listeners (same handler/state)."""

        daemon_threads = True
        extra_servers: list
        extra_bind_errors: Dict[str, str]

        def serve_forever(self, poll_interval: float = 0.5) -> None:  # type: ignore[override]
            import threading

            for extra in getattr(self, "extra_servers", ()):
                threading.Thread(
                    target=extra.serve_forever,
                    kwargs={"poll_interval": poll_interval},
                    daemon=True,
                ).start()
            super().serve_forever(poll_interval)

        def shutdown(self) -> None:
            for extra in getattr(self, "extra_servers", ()):
                try:
                    extra.shutdown()
                except Exception:
                    pass
            super().shutdown()

        def server_close(self) -> None:
            for extra in getattr(self, "extra_servers", ()):
                try:
                    extra.server_close()
                except Exception:
                    pass
            super().server_close()

    server = _GatewayServer((str(host), int(port)), _Handler)
    server.extra_servers = []
    server.extra_bind_errors = {}
    bound_hosts = {str(host)}
    for extra_host in extra_hosts or ():
        extra_host = str(extra_host or "").strip()
        # Never bind wildcard addresses via the auto-extra path.
        if not extra_host or extra_host in bound_hosts or extra_host in ("0.0.0.0", "::"):
            continue
        try:
            extra_server = ThreadingHTTPServer((extra_host, int(server.server_address[1])), _Handler)
            extra_server.daemon_threads = True
        except OSError as exc:
            server.extra_bind_errors[extra_host] = str(exc)
            continue
        server.extra_servers.append(extra_server)
        bound_hosts.add(extra_host)
    server.gateway_config_store = gateway_store  # type: ignore[attr-defined]
    server.whatsapp_config_store = whatsapp_store  # type: ignore[attr-defined]
    server.zelyr_config_dir = config_dir  # type: ignore[attr-defined]
    server.file_store = file_store  # type: ignore[attr-defined]
    server.pairing_manager = pairing_manager  # type: ignore[attr-defined]
    return server


def detect_lan_ipv4() -> Optional[str]:
    """Return primary non-loopback LAN IPv4 via a non-transmitting UDP socket, or None."""
    import ipaddress
    import socket as _socket

    try:
        with _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM) as sock:
            sock.connect(("1.1.1.1", 80))
            ip_str = str(sock.getsockname()[0] or "").strip()
        parsed = ipaddress.ip_address(ip_str)
        if parsed.version == 4 and not parsed.is_loopback and not parsed.is_unspecified:
            return ip_str
    except Exception:
        pass
    return None


def detect_tailscale_serve_url(
    *,
    runner: Optional[Callable[[list, float], Any]] = None,
) -> Optional[str]:
    """Return the active ``tailscale serve`` HTTPS URL (``https://*.ts.net``), or None."""
    import shutil

    run = runner or _default_tailscale_runner
    if runner is None and shutil.which("tailscale") is None:
        return None
    try:
        res = run(["tailscale", "serve", "status"], 3.0)
        if getattr(res, "returncode", 1) != 0:
            return None
        out = str(getattr(res, "stdout", "") or "")
        match = re.search(r"https://[a-zA-Z0-9._-]+\.ts\.net(?::\d+)?", out)
        return match.group(0).rstrip("/") if match else None
    except Exception:
        return None


def resolve_reachable_gateway_host(
    port: int = 41146,
    *,
    tailscale_serve_fn: Optional[Callable[[], Optional[str]]] = None,
    tailscale_ip_fn: Optional[Callable[[], Optional[str]]] = None,
    lan_ip_fn: Optional[Callable[[], Optional[str]]] = None,
) -> Dict[str, str]:
    """Pick the best phone-reachable gateway URL and scope.

    Priority:
      1. Active ``tailscale serve`` HTTPS URL (``Tailscale``)
      2. ``tailscale0`` IPv4 in ``100.64.0.0/10`` (``Tailscale``)
      3. Primary LAN IPv4 (``LAN``)
      4. Fallback ``127.0.0.1`` (``Local only``)
    """
    ts_serve = (tailscale_serve_fn or detect_tailscale_serve_url)()
    if ts_serve:
        clean = str(ts_serve).strip().rstrip("/")
        parsed = urlparse(clean)
        return {"url": clean, "host": parsed.hostname or clean, "scope": "Tailscale"}

    ts_ip = (tailscale_ip_fn or detect_tailscale_ipv4)()
    if ts_ip and ts_ip != "127.0.0.1":
        return {"url": f"http://{ts_ip}:{int(port)}", "host": ts_ip, "scope": "Tailscale"}

    lan_ip = (lan_ip_fn or detect_lan_ipv4)()
    if lan_ip and lan_ip != "127.0.0.1":
        return {"url": f"http://{lan_ip}:{int(port)}", "host": lan_ip, "scope": "LAN"}

    return {"url": f"http://127.0.0.1:{int(port)}", "host": "127.0.0.1", "scope": "Local only"}


def start_qr_pairing_over_http(
    port: int = 41146,
    *,
    host_url: Optional[str] = None,
    config_dir: Optional[Any] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Start a live QR + 3-number pairing session on the local gateway daemon."""
    import urllib.error
    import urllib.request

    base = f"http://127.0.0.1:{int(port)}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    eff_host = host_url or resolve_reachable_gateway_host(port)["url"]
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    try:
        tok = str(GatewayConfigStore(config_dir).load().get("bearer_token") or "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
    except Exception:
        pass
    req = urllib.request.Request(
        f"{base}/v1/pair/start",
        data=json.dumps({"host_url": eff_host}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code} starting QR session (try restarting gateway)"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def poll_qr_pairing_status(
    port: int,
    pairing_id: str,
    *,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Poll ``GET /v1/pair/status/<pairing_id>`` without exposing secrets."""
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(
            f"http://127.0.0.1:{int(port)}/v1/pair/status/{quote(str(pairing_id), safe='')}",
            timeout=timeout,
        ) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def detect_tailscale_ipv4(*, runner: Optional[Callable[[list, float], Any]] = None) -> Optional[str]:
    """Return this host's Tailscale IPv4 (strictly inside 100.64.0.0/10), or None."""
    import ipaddress
    import shutil

    cgnat = ipaddress.ip_network("100.64.0.0/10")
    run = runner or _default_tailscale_runner
    if runner is None and shutil.which("tailscale") is None:
        return None

    def _pick(candidates: Any) -> Optional[str]:
        for cand in candidates or ():
            try:
                parsed = ipaddress.ip_address(str(cand).strip())
            except ValueError:
                continue
            if parsed.version == 4 and parsed in cgnat:
                return str(parsed)
        return None

    try:
        st = run(["tailscale", "status", "--json"], 3.0)
        if getattr(st, "returncode", 1) == 0:
            data = json.loads(getattr(st, "stdout", "") or "{}")
            if str(data.get("BackendState") or "") != "Running":
                return None
            self_info = data.get("Self") if isinstance(data.get("Self"), Mapping) else {}
            picked = _pick(self_info.get("TailscaleIPs"))
            if picked:
                return picked
        else:
            return None
    except Exception:
        return None

    try:
        proc = run(["tailscale", "ip", "-4"], 3.0)
    except Exception:
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    return _pick((getattr(proc, "stdout", "") or "").splitlines())


def build_pair_bundle(
    config_dir: Optional[Any] = None,
    *,
    host: str = "AUTO",
    port: int = 41146,
) -> Dict[str, Any]:
    """Initialize gateway credentials and return a mobile client pairing bundle."""
    store = GatewayConfigStore(config_dir)
    existing = store.load()
    resolved_host = str(host or "AUTO")
    if resolved_host.upper() == "AUTO":
        resolved_host = detect_tailscale_ipv4() or "127.0.0.1"
    config = store.setup(host=resolved_host, port=int(port or 41146))
    token = config["bearer_token"]
    base_url = f"http://{config['host']}:{config['port']}"
    return {
        "ok": True,
        "path": str(store.path),
        "host": config["host"],
        "port": config["port"],
        "base_url": base_url,
        "pwa_url": f"{base_url}/",
        "tailscale_serve_cmd": f"tailscale serve --bg {config['port']}",
        "bearer_token": token,
        "endpoints": {
            "webui": f"{base_url}/",
            "health": f"{base_url}/v1/health",
            "status": f"{base_url}/v1/status",
            "chat": f"{base_url}/v1/chat",
            "flows": f"{base_url}/v1/flows",
            "files": f"{base_url}/v1/files/<token>",
        },
        "curl_health": f"curl -sS {base_url}/v1/health",
        "curl_status": (
            f"curl -sS -H 'Authorization: Bearer {token}' {base_url}/v1/status"
        ),
        "token_source": "existing" if existing.get("bearer_token") else "generated",
    }


def bridge_status(config_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Report readiness/allowlists for every remote channel in one payload."""
    from zelyr.engine.chat_bridges import DiscordConfigStore, StoatConfigStore
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    gateway = GatewayConfigStore(config_dir).load()
    telegram = TelegramConfigStore(config_dir).load()
    discord = DiscordConfigStore(config_dir).load()
    stoat = StoatConfigStore(config_dir).load()
    whatsapp = WhatsAppConfigStore(config_dir).load()
    channels = {
        "gateway": {
            "configured": bool(gateway.get("bearer_token")),
            "host": gateway.get("host") or "127.0.0.1",
            "port": int(gateway.get("port") or 41146),
        },
        "telegram": {
            "configured": bool(telegram.get("bot_token") and telegram.get("allowed_chat_id")),
            "allowed_chat_id": str(telegram.get("allowed_chat_id") or ""),
        },
        "discord": {
            "configured": bool(discord.get("bot_token")),
            "channels": list(discord.get("allowed_channel_ids") or []),
            "users": list(discord.get("allowed_user_ids") or []),
        },
        "stoat": {
            "configured": bool(stoat.get("bot_token")),
            "channels": list(stoat.get("allowed_channel_ids") or []),
            "users": list(stoat.get("allowed_user_ids") or []),
        },
        "whatsapp": {
            "configured": bool(whatsapp.get("allowed_phone_numbers")),
            "mode": whatsapp.get("mode") or "bridge",
            "phones": list(whatsapp.get("allowed_phone_numbers") or []),
        },
    }
    return {"ok": True, "configured_count": sum(1 for c in channels.values() if c["configured"]), "channels": channels}


def render_bridge_service_unit(
    *,
    host: str = "127.0.0.1",
    port: int = 41146,
    interval: float = 3.0,
    python_executable: Optional[str] = None,
) -> str:
    """Render the single `zelyr-bridge.service` systemd user unit."""
    exe = python_executable or os.environ.get("ZELYR_BRIDGE_PYTHON") or "python3"
    return (
        "[Unit]\n"
        "Description=Zelyr Remote Bridge Supervisor (gateway + chat channels)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exe} -m zelyr.cli.main bridge serve "
        f"--host {host} --port {int(port)} --interval {float(interval)}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "Environment=ZELYR_DISABLE_NOTIFY=1\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def write_bridge_unit(
    unit_dir: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 41146,
    interval: float = 3.0,
) -> Dict[str, Any]:
    """Write `zelyr-bridge.service` into a systemd user unit directory with .bak."""
    import shutil

    directory = Path(str(unit_dir)).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "zelyr-bridge.service"
    backup = None
    if target.is_file():
        backup = target.with_name(target.name + ".bak")
        try:
            shutil.copy2(target, backup)
            os.chmod(backup, 0o644)
        except OSError:
            backup = None
    content = render_bridge_service_unit(host=host, port=port, interval=interval)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(content, encoding="utf-8")
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        pass
    tmp.replace(target)
    try:
        os.chmod(target, 0o644)
    except OSError:
        pass
    return {
        "path": str(target),
        "backup": str(backup) if backup else None,
        "unit": content,
    }


def _default_tailscale_runner(cmd: list[str], timeout: float) -> Any:
    import subprocess

    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def _parse_serve_https_targets(serve_data: Mapping[str, Any]) -> Dict[int, str]:
    """Extract ``{https_port: proxy_target}`` from ``tailscale serve status --json``."""
    targets: Dict[int, str] = {}
    web = serve_data.get("Web")
    if not isinstance(web, Mapping):
        return targets
    for host_port, entry in web.items():
        if not isinstance(entry, Mapping):
            continue
        hp_str = str(host_port or "")
        if ":" in hp_str:
            port_part = hp_str.rsplit(":", 1)[-1].strip()
        else:
            port_part = "443"
        try:
            port_num = int(port_part)
        except ValueError:
            continue
        handlers = entry.get("Handlers")
        if not isinstance(handlers, Mapping):
            continue
        root_handler = handlers.get("/")
        if isinstance(root_handler, Mapping) and root_handler.get("Proxy"):
            targets[port_num] = str(root_handler["Proxy"]).strip()
        elif handlers:
            first = next(iter(handlers.values()), None)
            if isinstance(first, Mapping) and first.get("Proxy"):
                targets[port_num] = str(first["Proxy"]).strip()
    return targets


def _matches_local_target(proxy_url: str, local_port: int) -> bool:
    norm = str(proxy_url or "").strip().rstrip("/").lower()
    return norm in (
        f"http://127.0.0.1:{int(local_port)}",
        f"http://localhost:{int(local_port)}",
    )


def _public_ts_url(dns_name: str, https_port: int) -> str:
    clean_dns = dns_name.strip().rstrip(".")
    if https_port == 443:
        return f"https://{clean_dns}/"
    return f"https://{clean_dns}:{https_port}/"


def ensure_tailscale_serve(
    local_port: int,
    *,
    https_port: Optional[int] = None,
    runner: Optional[Callable[[list[str], float], Any]] = None,
) -> Dict[str, Any]:
    """Ensure Tailscale Serve proxies an HTTPS port to ``http://127.0.0.1:<local_port>``.

    Safe and idempotent: never overwrites an HTTPS port already mapped to a
    different service, never hangs (bounded timeouts + DEVNULL stdin), and
    supports an injectable ``runner`` for deterministic offline tests.
    """
    import shutil

    run = runner or _default_tailscale_runner
    if runner is None and shutil.which("tailscale") is None:
        return {
            "status": "unavailable",
            "public_url": None,
            "https_port": None,
            "message": "Tailscale CLI not found; serving locally only.",
            "action_cmd": None,
            "disable_cmd": None,
        }

    try:
        st_proc = run(["tailscale", "status", "--json"], 5.0)
    except Exception as exc:
        return {
            "status": "not_running",
            "public_url": None,
            "https_port": None,
            "message": f"Tailscale status check failed: {type(exc).__name__}",
            "action_cmd": None,
            "disable_cmd": None,
        }

    if getattr(st_proc, "returncode", 1) != 0:
        return {
            "status": "not_running",
            "public_url": None,
            "https_port": None,
            "message": "Tailscale is not running; serving locally only.",
            "action_cmd": None,
            "disable_cmd": None,
        }

    try:
        st_data = json.loads(getattr(st_proc, "stdout", "") or "{}")
    except json.JSONDecodeError:
        st_data = {}

    if str(st_data.get("BackendState") or "") != "Running":
        return {
            "status": "not_running",
            "public_url": None,
            "https_port": None,
            "message": f"Tailscale BackendState is {st_data.get('BackendState') or 'unknown'}; serving locally only.",
            "action_cmd": None,
            "disable_cmd": None,
        }

    self_info = st_data.get("Self") if isinstance(st_data.get("Self"), Mapping) else {}
    dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".")
    if not dns_name:
        return {
            "status": "error",
            "public_url": None,
            "https_port": None,
            "message": "Tailscale DNSName is unavailable (MagicDNS may be disabled).",
            "action_cmd": None,
            "disable_cmd": None,
        }

    occupied: Dict[int, str] = {}
    try:
        srv_proc = run(["tailscale", "serve", "status", "--json"], 5.0)
        if getattr(srv_proc, "returncode", 1) == 0:
            raw_srv = (getattr(srv_proc, "stdout", "") or "").strip()
            if raw_srv:
                parsed_srv = json.loads(raw_srv)
                if isinstance(parsed_srv, Mapping):
                    occupied = _parse_serve_https_targets(parsed_srv)
    except Exception:
        occupied = {}

    if https_port is not None:
        req_port = int(https_port)
        if req_port in occupied:
            if _matches_local_target(occupied[req_port], local_port):
                return {
                    "status": "reused",
                    "public_url": _public_ts_url(dns_name, req_port),
                    "https_port": req_port,
                    "message": f"Reusing existing Tailscale Serve on HTTPS port {req_port}.",
                    "action_cmd": None,
                    "disable_cmd": f"tailscale serve --https={req_port} off",
                }
            return {
                "status": "port_conflict",
                "public_url": None,
                "https_port": req_port,
                "message": (
                    f"Tailscale HTTPS port {req_port} is already serving {occupied[req_port]}; "
                    "refusing to overwrite it."
                ),
                "action_cmd": None,
                "disable_cmd": None,
            }
        target_port = req_port
    else:
        for occ_port, occ_target in sorted(occupied.items()):
            if _matches_local_target(occ_target, local_port):
                return {
                    "status": "reused",
                    "public_url": _public_ts_url(dns_name, occ_port),
                    "https_port": occ_port,
                    "message": f"Reusing existing Tailscale Serve on HTTPS port {occ_port}.",
                    "action_cmd": None,
                    "disable_cmd": f"tailscale serve --https={occ_port} off",
                }
        if 443 not in occupied:
            target_port = 443
        elif 8443 not in occupied:
            target_port = 8443
        else:
            return {
                "status": "port_conflict",
                "public_url": None,
                "https_port": None,
                "message": (
                    f"Tailscale HTTPS ports 443 ({occupied.get(443)}) and 8443 ({occupied.get(8443)}) "
                    "are already in use; pass --https-port <port>."
                ),
                "action_cmd": None,
                "disable_cmd": None,
            }

    cmd = [
        "tailscale",
        "serve",
        "--bg",
        "--yes",
        f"--https={target_port}",
        f"http://127.0.0.1:{int(local_port)}",
    ]
    try:
        proc = run(cmd, 10.0)
    except Exception as exc:
        return {
            "status": "error",
            "public_url": None,
            "https_port": target_port,
            "message": f"Failed to run tailscale serve: {type(exc).__name__}",
            "action_cmd": None,
            "disable_cmd": None,
        }

    combined = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
    if getattr(proc, "returncode", 1) != 0 and "flag provided but not defined: -yes" in combined:
        retry_cmd = [c for c in cmd if c != "--yes"]
        try:
            proc = run(retry_cmd, 10.0)
            combined = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
        except Exception as exc:
            return {
                "status": "error",
                "public_url": None,
                "https_port": target_port,
                "message": f"Failed to run tailscale serve: {type(exc).__name__}",
                "action_cmd": None,
                "disable_cmd": None,
            }

    if getattr(proc, "returncode", 1) != 0:
        url_match = re.search(r"https://login\.tailscale\.com/\S+", combined)
        if url_match:
            consent_url = url_match.group(0).rstrip(").,;\"'")
            return {
                "status": "needs_https_enable",
                "public_url": None,
                "https_port": target_port,
                "message": "Enable Tailscale Serve/HTTPS once in your tailnet to expose the phone URL.",
                "action_cmd": consent_url,
                "disable_cmd": None,
            }
        lowered = combined.lower()
        if any(tok in lowered for tok in ("access denied", "serve config denied", "must be root", "permission denied")):
            return {
                "status": "access_denied",
                "public_url": None,
                "https_port": target_port,
                "message": "Tailscale Serve permission denied. Run the one-time operator command below.",
                "action_cmd": "sudo tailscale set --operator=$USER",
                "disable_cmd": None,
            }
        return {
            "status": "error",
            "public_url": None,
            "https_port": target_port,
            "message": combined.strip()[:300] or f"tailscale serve exited with code {getattr(proc, 'returncode', 1)}",
            "action_cmd": None,
            "disable_cmd": None,
        }

    return {
        "status": "configured",
        "public_url": _public_ts_url(dns_name, target_port),
        "https_port": target_port,
        "message": f"Tailscale Serve configured on HTTPS port {target_port}.",
        "action_cmd": None,
        "disable_cmd": f"tailscale serve --https={target_port} off",
    }


__all__ = [
    "GatewayConfigStore",
    "WhatsAppConfigStore",
    "create_gateway_server",
    "detect_lan_ipv4",
    "detect_tailscale_ipv4",
    "detect_tailscale_serve_url",
    "poll_qr_pairing_status",
    "resolve_reachable_gateway_host",
    "start_qr_pairing_over_http",
    "ensure_tailscale_serve",
    "build_pair_bundle",
    "bridge_status",
    "render_bridge_service_unit",
    "write_bridge_unit",
]
