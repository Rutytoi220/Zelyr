"""Outbound REST polling bridges for Discord and Stoat (stdlib only).

Both bridges use injectable transports, strict channel/user allowlists, bot
self-loop filtering, and 2000-char safe chunking. Routing is delegated to the
shared remote command router.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import urlencode

DISCORD_CONFIG_FILENAME = "discord.json"
STOAT_CONFIG_FILENAME = "stoat.json"
MAX_CHUNK = 2000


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


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, Iterable):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def chunk_text(text: str, limit: int = MAX_CHUNK) -> List[str]:
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    remaining = text
    while len(remaining) > limit:
        split = remaining.rfind("\n", 0, limit)
        if split <= 0:
            split = limit
        chunks.append(remaining[:split])
        remaining = remaining[split:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _default_transport(
    method: str,
    url: str,
    data: Optional[Mapping[str, Any]] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> Any:
    import urllib.request

    body = None
    request_headers = dict(headers or {})
    if data is not None:
        body = json.dumps(dict(data)).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, method=method.upper(), headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except Exception as exc:
        raise RuntimeError(f"Bridge transport failed: {type(exc).__name__}") from None
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


class _BridgeConfigStore:
    filename = "bridge.json"
    fields: tuple[str, ...] = ()

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.path = self.config_dir / self.filename

    def load(self) -> Dict[str, Any]:
        return _read_json(self.path)

    def save(self, data: Mapping[str, Any]) -> Path:
        payload: Dict[str, Any] = {}
        for field in self.fields:
            value = data.get(field)
            if field in ("allowed_channel_ids", "allowed_user_ids"):
                payload[field] = _as_list(value)
            elif field == "last_message_ids":
                payload[field] = {
                    str(k): str(v) for k, v in (value or {}).items() if str(k)
                }
            else:
                payload[field] = "" if value is None else str(value)
        _write_private_json(self.path, payload)
        return self.path

    def setup(self, **kwargs: Any) -> Dict[str, Any]:
        current = self.load()
        merged = dict(current)
        for key, value in kwargs.items():
            if value is None:
                continue
            if key in ("allowed_channel_ids", "allowed_user_ids"):
                merged[key] = _as_list(value)
            else:
                merged[key] = value
        self.save(merged)
        return self.load()


class DiscordConfigStore(_BridgeConfigStore):
    filename = DISCORD_CONFIG_FILENAME
    fields = (
        "bot_token",
        "channel_id",
        "allowed_channel_ids",
        "allowed_user_ids",
        "bot_user_id",
        "last_message_ids",
    )


class StoatConfigStore(_BridgeConfigStore):
    filename = STOAT_CONFIG_FILENAME
    fields = (
        "bot_token",
        "api_url",
        "channel_id",
        "allowed_channel_ids",
        "allowed_user_ids",
        "bot_user_id",
        "last_message_ids",
    )


class _BasePollingBridge:
    def __init__(
        self,
        config_dir: Optional[Any] = None,
        *,
        transport: Optional[Callable[..., Any]] = None,
        orchestrator_runner: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.transport = transport or _default_transport
        self.orchestrator_runner = orchestrator_runner
        self.last_replies: List[str] = []

    def _route(self, text: str, source: str) -> str:
        from zelyr.engine.remote_router import dispatch_remote_message

        return dispatch_remote_message(
            text,
            source=source,
            config_dir=self.config_dir,
            orchestrator_runner=self.orchestrator_runner,
        )

    def _allowed_channels(self, config: Mapping[str, Any]) -> List[str]:
        channels = _as_list(config.get("allowed_channel_ids"))
        primary = str(config.get("channel_id") or "").strip()
        if primary and primary not in channels:
            channels.insert(0, primary)
        return channels

    def _allowed_users(self, config: Mapping[str, Any]) -> set[str]:
        return set(_as_list(config.get("allowed_user_ids")))


class DiscordBridge(_BasePollingBridge):
    base_url = "https://discord.com/api/v10"

    def __init__(self, config_dir: Optional[Any] = None, **kwargs: Any) -> None:
        super().__init__(config_dir, **kwargs)
        self.store = DiscordConfigStore(self.config_dir)

    def poll_once(self) -> Dict[str, Any]:
        config = self.store.load()
        token = str(config.get("bot_token") or "")
        if not token:
            return {"ok": False, "error": "Discord is not configured. Run `zelyr discord setup`."}
        channels = self._allowed_channels(config)
        if not channels:
            return {"ok": False, "error": "No Discord channel configured."}
        allowed_users = self._allowed_users(config)
        bot_user = str(config.get("bot_user_id") or "")
        last_ids = dict(config.get("last_message_ids") or {})
        processed = 0
        skipped = 0
        for channel_id in channels:
            after = str(last_ids.get(channel_id) or "0")
            query = urlencode({"after": after or "0", "limit": 20})
            url = f"{self.base_url}/channels/{channel_id}/messages?{query}"
            try:
                response = self.transport(
                    "GET", url, None, {"Authorization": f"Bot {token}"}
                )
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            messages = response if isinstance(response, list) else response.get("messages") or []
            for message in messages:
                if not isinstance(message, Mapping):
                    continue
                message_id = str(message.get("id") or "")
                if message_id and message_id > str(last_ids.get(channel_id) or ""):
                    last_ids[channel_id] = message_id
                author = message.get("author") if isinstance(message.get("author"), Mapping) else {}
                author_id = str((author or {}).get("id") or "")
                if author and (author.get("bot") or (bot_user and author_id == bot_user)):
                    skipped += 1
                    continue
                if allowed_users and author_id not in allowed_users:
                    skipped += 1
                    continue
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                reply = self._route(content, "discord")
                for chunk in chunk_text(reply):
                    try:
                        self.transport(
                            "POST",
                            f"{self.base_url}/channels/{channel_id}/messages",
                            {"content": chunk},
                            {"Authorization": f"Bot {token}"},
                        )
                    except Exception:
                        pass
                    self.last_replies.append(chunk)
                processed += 1
        config["last_message_ids"] = last_ids
        try:
            self.store.save(config)
        except OSError:
            pass
        return {"ok": True, "processed": processed, "skipped": skipped, "channels": channels}

    def serve(self, interval: float = 3.0, max_iterations: Optional[int] = None) -> Dict[str, Any]:
        summary = {"ok": True, "polls": 0, "processed": 0, "skipped": 0}
        iterations = 0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            result = self.poll_once()
            summary["polls"] += 1
            if not result.get("ok"):
                summary["ok"] = False
                summary["error"] = result.get("error")
                break
            summary["processed"] += int(result.get("processed") or 0)
            summary["skipped"] += int(result.get("skipped") or 0)
            if max_iterations is not None and iterations >= max_iterations:
                break
            time.sleep(max(0.0, float(interval)))
        return summary


class StoatBridge(_BasePollingBridge):
    default_api = "https://stoat.chat/api"

    def __init__(self, config_dir: Optional[Any] = None, **kwargs: Any) -> None:
        super().__init__(config_dir, **kwargs)
        self.store = StoatConfigStore(self.config_dir)

    def poll_once(self) -> Dict[str, Any]:
        config = self.store.load()
        token = str(config.get("bot_token") or "")
        if not token:
            return {"ok": False, "error": "Stoat is not configured. Run `zelyr stoat setup`."}
        api_url = str(config.get("api_url") or self.default_api).rstrip("/")
        channels = self._allowed_channels(config)
        if not channels:
            return {"ok": False, "error": "No Stoat channel configured."}
        allowed_users = self._allowed_users(config)
        bot_user = str(config.get("bot_user_id") or "")
        last_ids = dict(config.get("last_message_ids") or {})
        processed = 0
        skipped = 0
        for channel_id in channels:
            url = f"{api_url}/channels/{channel_id}/messages"
            try:
                response = self.transport("GET", url, None, {"x-bot-token": token})
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            messages = response if isinstance(response, list) else response.get("messages") or []
            for message in messages:
                if not isinstance(message, Mapping):
                    continue
                message_id = str(message.get("_id") or message.get("id") or "")
                if message_id and message_id > str(last_ids.get(channel_id) or ""):
                    last_ids[channel_id] = message_id
                author = message.get("author") if isinstance(message.get("author"), Mapping) else {}
                author_id = str(
                    message.get("author_id")
                    or (author or {}).get("id")
                    or (author or {}).get("_id")
                    or ""
                )
                if (author and author.get("bot")) or (bot_user and author_id == bot_user):
                    skipped += 1
                    continue
                if allowed_users and author_id not in allowed_users:
                    skipped += 1
                    continue
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                reply = self._route(content, "stoat")
                for chunk in chunk_text(reply):
                    try:
                        self.transport(
                            "POST",
                            f"{api_url}/channels/{channel_id}/messages",
                            {"content": chunk},
                            {"x-bot-token": token},
                        )
                    except Exception:
                        pass
                    self.last_replies.append(chunk)
                processed += 1
        config["last_message_ids"] = last_ids
        try:
            self.store.save(config)
        except OSError:
            pass
        return {"ok": True, "processed": processed, "skipped": skipped, "channels": channels}

    def serve(self, interval: float = 3.0, max_iterations: Optional[int] = None) -> Dict[str, Any]:
        summary = {"ok": True, "polls": 0, "processed": 0, "skipped": 0}
        iterations = 0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            result = self.poll_once()
            summary["polls"] += 1
            if not result.get("ok"):
                summary["ok"] = False
                summary["error"] = result.get("error")
                break
            summary["processed"] += int(result.get("processed") or 0)
            summary["skipped"] += int(result.get("skipped") or 0)
            if max_iterations is not None and iterations >= max_iterations:
                break
            time.sleep(max(0.0, float(interval)))
        return summary


__all__ = [
    "DiscordBridge",
    "DiscordConfigStore",
    "StoatBridge",
    "StoatConfigStore",
    "chunk_text",
]
