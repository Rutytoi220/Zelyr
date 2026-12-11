"""Tailscale/mobile HTTP gateway + WhatsApp channel webhooks.

All endpoints are stdlib ``ThreadingHTTPServer`` based. Secrets live in
``<config_dir>/gateway.json`` and ``<config_dir>/whatsapp.json`` (0o600, 0o700
dirs). Bearer auth gates every ``/v1/*`` endpoint except ``/v1/health``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import parse_qs, urlparse

GATEWAY_CONFIG_FILENAME = "gateway.json"
WHATSAPP_CONFIG_FILENAME = "whatsapp.json"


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
        payload = {
            "bearer_token": str(data.get("bearer_token") or secrets.token_urlsafe(32)),
            "host": str(data.get("host") or "127.0.0.1"),
            "port": int(data.get("port") or 41146),
        }
        _write_private_json(self.path, payload)
        return self.path

    def setup(self, *, host: str = "127.0.0.1", port: int = 41146, rotate: bool = False) -> Dict[str, Any]:
        current = self.load()
        token = current.get("bearer_token")
        if rotate or not token:
            token = secrets.token_urlsafe(32)
        payload = {"bearer_token": token, "host": host or "127.0.0.1", "port": int(port or 41146)}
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


def create_gateway_server(
    host: str = "127.0.0.1",
    port: int = 41146,
    *,
    config_dir: Optional[Any] = None,
    transport: Optional[Callable[..., Dict[str, Any]]] = None,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
) -> ThreadingHTTPServer:
    """Create the bearer-authenticated mobile/Tailscale gateway server."""
    from zelyr.engine.remote_router import dispatch_remote_message
    from zelyr.engine.workflows import WorkflowStore, run_workflow

    gateway_store = GatewayConfigStore(config_dir)
    gateway_config = gateway_store.load()
    whatsapp_store = WhatsAppConfigStore(config_dir)
    reply_transport = transport or _default_transport

    class _Handler(BaseHTTPRequestHandler):
        server_version = "ZelyrGateway/1.0"

        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _reply(self, status: int, payload: Any, *, content_type: str = "application/json") -> None:
            if content_type == "application/json":
                body = json.dumps(payload, default=str).encode("utf-8")
            else:
                body = str(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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

            if path == "/v1/health":
                self._reply(200, {"ok": True, "service": "zelyr-gateway"})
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
                    self._reply(200, {"ok": True, "status": telemetry})
                except Exception as exc:
                    self._reply(500, {"ok": False, "error": str(exc)})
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

            self._reply(404, {"ok": False, "error": "Not found"})

        # ── POST ───────────────────────────────────────────────────────────
        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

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

            if path == "/v1/chat":
                body = self._body()
                message = str(body.get("message") or "")
                session_id = str(body.get("session_id") or "")
                if not message.strip():
                    self._reply(400, {"ok": False, "error": "message is required"})
                    return
                reply = dispatch_remote_message(
                    message,
                    source="gateway",
                    session_id=session_id or None,
                    config_dir=config_dir,
                    orchestrator_runner=orchestrator_runner,
                )
                self._reply(200, {"ok": True, "reply": reply, "session_id": session_id})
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

            self._reply(404, {"ok": False, "error": "Not found"})

    server = ThreadingHTTPServer((str(host), int(port)), _Handler)
    server.gateway_config_store = gateway_store  # type: ignore[attr-defined]
    server.whatsapp_config_store = whatsapp_store  # type: ignore[attr-defined]
    server.zelyr_config_dir = config_dir  # type: ignore[attr-defined]
    return server


def detect_tailscale_ipv4() -> Optional[str]:
    """Return this host's Tailscale IPv4 address, or None when unavailable."""
    import ipaddress
    import subprocess

    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        candidate = line.strip()
        try:
            parsed = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if parsed.version == 4:
            return str(parsed)
    return None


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
        "bearer_token": token,
        "endpoints": {
            "health": f"{base_url}/v1/health",
            "status": f"{base_url}/v1/status",
            "chat": f"{base_url}/v1/chat",
            "flows": f"{base_url}/v1/flows",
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


__all__ = [
    "GatewayConfigStore",
    "WhatsAppConfigStore",
    "create_gateway_server",
    "detect_tailscale_ipv4",
    "build_pair_bundle",
    "bridge_status",
    "render_bridge_service_unit",
    "write_bridge_unit",
]
