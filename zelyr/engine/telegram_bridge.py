"""Outbound-only Telegram remote bridge for Zelyr.

Uses stdlib ``urllib.request`` HTTPS long-polling against the Telegram Bot API.
No inbound ports are opened. A strict allowlisted ``allowed_chat_id`` gate drops
every unauthorized update. The transport callable is injectable so tests are
100% offline.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urlencode

TELEGRAM_CONFIG_FILENAME = "telegram.json"
TELEGRAM_MAX_MESSAGE = 4000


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
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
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


class TelegramConfigStore:
    """Read/write `<config_dir>/telegram.json` (0o600)."""

    def __init__(self, config_dir: Optional[Any] = None) -> None:
        self.config_dir = _resolve_root(config_dir)
        self.path = self.config_dir / TELEGRAM_CONFIG_FILENAME

    def load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: Mapping[str, Any]) -> Path:
        payload = {
            "bot_token": str(data.get("bot_token") or ""),
            "allowed_chat_id": str(data.get("allowed_chat_id") or ""),
            "last_update_id": int(data.get("last_update_id") or 0),
        }
        _write_private_json(self.path, payload)
        return self.path

    def setup(self, token: str, chat_id: str) -> Dict[str, Any]:
        payload = {
            "bot_token": str(token or "").strip(),
            "allowed_chat_id": str(chat_id or "").strip(),
            "last_update_id": 0,
        }
        self.save(payload)
        return payload


def _default_transport(url: str, data: Optional[Mapping[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
    """HTTPS POST via urllib.request; errors are sanitised (never echo the token)."""
    import urllib.error
    import urllib.request

    body = urlencode(dict(data or {})).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram API HTTP {exc.code}") from None
    except Exception as exc:
        raise RuntimeError(f"Telegram API request failed: {type(exc).__name__}") from None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("Telegram API returned invalid JSON") from None
    return parsed if isinstance(parsed, dict) else {"ok": False}


class TelegramBridge:
    """Long-polling outbound bridge with strict chat-ID allowlisting."""

    def __init__(
        self,
        config_dir: Optional[Any] = None,
        *,
        transport: Optional[Callable[..., Dict[str, Any]]] = None,
        orchestrator_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.store = TelegramConfigStore(config_dir)
        self.config_dir = self.store.config_dir
        self.config = self.store.load()
        self.transport = transport or _default_transport
        self.orchestrator_factory = orchestrator_factory
        self.usage: Dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "turns": 0,
            "estimated": True,
        }
        self.last_replies: List[str] = []

    # ── API helpers ────────────────────────────────────────────────────────
    def _api_url(self, method: str) -> str:
        token = str(self.config.get("bot_token") or "").strip()
        return f"https://api.telegram.org/bot{token}/{method}"

    def _api(self, method: str, payload: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        return self.transport(self._api_url(method), dict(payload or {}), 30.0)

    @staticmethod
    def _chunks(text: str, limit: int = TELEGRAM_MAX_MESSAGE) -> List[str]:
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

    def send_message(self, text: str, chat_id: Optional[str] = None) -> List[str]:
        target = str(chat_id or self.config.get("allowed_chat_id") or "").strip()
        sent: List[str] = []
        if not target:
            return sent
        for chunk in self._chunks(text):
            self._api("sendMessage", {"chat_id": target, "text": chunk})
            sent.append(chunk)
        self.last_replies.extend(sent)
        return sent

    # ── Commands ───────────────────────────────────────────────────────────
    def handle_message(self, text: str) -> str:
        """Delegate routing to the shared remote command router."""
        from zelyr.engine.remote_router import dispatch_remote_message

        return dispatch_remote_message(
            text,
            source="telegram",
            config_dir=self.config_dir,
            orchestrator_runner=self._orchestrator_text,
            usage=self.usage,
        )

    def _status_text(self) -> str:
        from zelyr.config import get_config
        from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

        try:
            cfg = get_config()
            telemetry = collect_subsystem_telemetry(config_dir=self.config_dir, config=cfg)
            mem = telemetry.get("memory") or {}
            routines = telemetry.get("routines") or {}
            mcp = telemetry.get("mcp_servers") or {}
            return (
                f"Zelyr status · {getattr(cfg, 'provider', 'ollama')} / "
                f"{getattr(cfg, 'ollama_model', 'unknown')}\n"
                f"Memory {mem.get('used_chars', 0)}/{mem.get('budget_chars', 0)} chars "
                f"({mem.get('pct_used', 0)}%)\n"
                f"Skills {telemetry.get('skills', {}).get('count', 0)} · "
                f"MCP {mcp.get('configured', 0)} · "
                f"Routines {routines.get('enabled', 0)}/{routines.get('total', 0)} "
                f"(alerts={routines.get('recent_failures', 0)})"
            )
        except Exception as exc:
            return f"Status unavailable: {exc}"

    def _heartbeat_text(self) -> str:
        from zelyr.engine.skills_and_memory import run_heartbeat_check

        try:
            result = run_heartbeat_check(self.config_dir)
        except Exception as exc:
            return f"Heartbeat unavailable: {exc}"
        if not result.get("available"):
            return "No HEARTBEAT.md configured."
        if result.get("ok"):
            return "HEARTBEAT_OK"
        lines = [f"HEARTBEAT_ALERT ({result.get('alerts', 0)} anomaly(ies))"]
        for check in result.get("checks") or []:
            if not check.get("ok"):
                lines.append(f"⚠ {check.get('check')}: {check.get('detail')}")
        return "\n".join(lines)

    def _flow_text(self, command: str) -> str:
        from zelyr.engine.workflows import WorkflowStore, run_workflow

        stripped = command.strip()
        if stripped.lower() in ("/flow list", "/flow", "/flow ls"):
            names = WorkflowStore(self.config_dir).names()
            return "Workflows: " + (", ".join(names) if names else "(none configured)")
        prefix = "/flow run "
        if stripped.lower().startswith(prefix):
            name = stripped[len(prefix) :].strip()
            if not name:
                return "Usage: /flow run <name>"
            try:
                result = asyncio.run(run_workflow(name, config_dir=self.config_dir))
            except Exception as exc:
                return f"Workflow failed to start: {exc}"
            output = str(result.get("output") or "").strip()
            summary = f"{name} -> {result.get('status')} ({len(result.get('steps') or [])} step(s))"
            if output:
                summary += f"\n{output[:1500]}"
            if not result.get("ok") and result.get("error"):
                summary += f"\nError: {result.get('error')}"
            return summary
        return "Usage: /flow list | /flow run <name>"

    def _usage_text(self) -> str:
        from zelyr.config import get_config
        from zelyr.engine.skills_and_memory import build_usage_report, render_usage_text

        try:
            cfg = get_config()
            report = build_usage_report(
                self.usage,
                getattr(cfg, "provider", "ollama"),
                getattr(cfg, "ollama_model", "unknown"),
                cfg.get_effective_ollama_base_url()
                if hasattr(cfg, "get_effective_ollama_base_url")
                else getattr(cfg, "ollama_base_url", None),
            )
            return render_usage_text(report)
        except Exception as exc:
            return f"Usage unavailable: {exc}"

    def _orchestrator_text(self, prompt: str) -> str:
        try:
            if self.orchestrator_factory is not None:
                orchestrator = self.orchestrator_factory()
            else:
                from zelyr.agents.native_orchestrator import NativeOrchestrator
                from zelyr.config import get_config

                orchestrator = NativeOrchestrator(max_steps=8, config=get_config())
            payload = {
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are Zelyr responding over Telegram. Be concise; policy "
                            "and capability rings are enforced by the runtime."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ]
            }

            async def _collect() -> str:
                parts: List[str] = []
                async for chunk in orchestrator.generate_stream(payload):
                    if isinstance(chunk, str):
                        parts.append(chunk)
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                            parts.append(delta["content"])
                return "".join(parts).strip()

            reply = asyncio.run(_collect())
        except Exception as exc:
            return f"Zelyr execution error: {exc}"
        self.usage["prompt_tokens"] += max(1, len(prompt) // 4)
        self.usage["completion_tokens"] += max(1, len(reply) // 4)
        self.usage["turns"] += 1
        return reply or "(no response)"

    # ── Polling ────────────────────────────────────────────────────────────
    def poll_once(self, timeout: int = 0) -> Dict[str, Any]:
        if not self.config.get("bot_token") or not self.config.get("allowed_chat_id"):
            return {"ok": False, "error": "Telegram is not configured. Run `zelyr telegram setup`."}
        offset = int(self.config.get("last_update_id") or 0) + 1
        try:
            response = self._api(
                "getUpdates",
                {"offset": offset, "timeout": int(timeout), "allowed_updates": json.dumps(["message"])},
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not response.get("ok"):
            return {"ok": False, "error": str(response.get("description") or "getUpdates failed")}

        allowed = str(self.config.get("allowed_chat_id") or "").strip()
        processed = 0
        ignored = 0
        for update in response.get("result") or []:
            if not isinstance(update, Mapping):
                continue
            try:
                update_id = int(update.get("update_id") or 0)
            except (TypeError, ValueError):
                update_id = 0
            if update_id:
                self.config["last_update_id"] = max(
                    int(self.config.get("last_update_id") or 0), update_id
                )
            message = update.get("message")
            if not isinstance(message, Mapping):
                continue
            chat = message.get("chat") if isinstance(message.get("chat"), Mapping) else {}
            chat_id = str((chat or {}).get("id") or "").strip()
            if not allowed or chat_id != allowed:
                ignored += 1
                continue
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            reply = self.handle_message(text)
            try:
                self.send_message(reply, chat_id=allowed)
            except Exception:
                pass
            processed += 1

        try:
            self.store.save(self.config)
        except OSError:
            pass
        return {
            "ok": True,
            "processed": processed,
            "ignored": ignored,
            "last_update_id": int(self.config.get("last_update_id") or 0),
            "replies": list(self.last_replies),
        }

    def serve(self, interval: float = 3.0, max_iterations: Optional[int] = None) -> Dict[str, Any]:
        iterations = 0
        summary: Dict[str, Any] = {"ok": True, "polls": 0, "processed": 0, "ignored": 0}
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            result = self.poll_once(timeout=1)
            summary["polls"] += 1
            if result.get("ok"):
                summary["processed"] += int(result.get("processed") or 0)
                summary["ignored"] += int(result.get("ignored") or 0)
            else:
                summary["ok"] = False
                summary["error"] = result.get("error")
                break
            if max_iterations is not None and iterations >= max_iterations:
                break
            time.sleep(max(0.0, float(interval)))
        return summary


__all__ = ["TelegramBridge", "TelegramConfigStore", "TELEGRAM_CONFIG_FILENAME"]
