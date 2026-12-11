"""Shared policy-gated command router for all Zelyr remote channels.

Telegram, Discord, Stoat, WhatsApp, and the mobile HTTP gateway all funnel text
through :func:`dispatch_remote_message` so command semantics stay consistent.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Mapping, Optional

REMOTE_HELP = (
    "Available commands: /status, /heartbeat, /flow list, /flow run <name>, "
    "/usage, /undo"
)


def _status_text(config_dir: Optional[Any]) -> str:
    from zelyr.config import get_config
    from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

    try:
        cfg = get_config()
        telemetry = collect_subsystem_telemetry(config_dir=config_dir, config=cfg)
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


def _heartbeat_text(config_dir: Optional[Any]) -> str:
    from zelyr.engine.skills_and_memory import run_heartbeat_check

    try:
        result = run_heartbeat_check(config_dir)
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


def _flow_text(command: str, config_dir: Optional[Any]) -> str:
    from zelyr.engine.workflows import WorkflowStore, run_workflow

    stripped = command.strip()
    if stripped.lower() in ("/flow list", "/flow", "/flow ls"):
        names = WorkflowStore(config_dir).names()
        return "Workflows: " + (", ".join(names) if names else "(none configured)")
    prefix = "/flow run "
    if stripped.lower().startswith(prefix):
        name = stripped[len(prefix) :].strip()
        if not name:
            return "Usage: /flow run <name>"
        try:
            result = asyncio.run(run_workflow(name, config_dir=config_dir))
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


def _usage_text(usage: Optional[Mapping[str, Any]]) -> str:
    from zelyr.config import get_config
    from zelyr.engine.skills_and_memory import build_usage_report, render_usage_text

    try:
        cfg = get_config()
        report = build_usage_report(
            usage or {},
            getattr(cfg, "provider", "ollama"),
            getattr(cfg, "ollama_model", "unknown"),
            cfg.get_effective_ollama_base_url()
            if hasattr(cfg, "get_effective_ollama_base_url")
            else getattr(cfg, "ollama_base_url", None),
        )
        return render_usage_text(report)
    except Exception as exc:
        return f"Usage unavailable: {exc}"


def _undo_text(command: str) -> str:
    from zelyr.engine.checkpoints import list_checkpoints, undo_last_checkpoint

    parts = command.split()
    if len(parts) > 1 and parts[1].lower() == "diff":
        from zelyr.engine.checkpoints import diff_checkpoint

        checkpoint_id = parts[2] if len(parts) > 2 and parts[2].startswith("cp_") else None
        result = diff_checkpoint(checkpoint_id)
        if not result.get("ok"):
            return f"Diff failed: {result.get('error')}"
        return str(result.get("diff") or "No changes since checkpoint.")
    if len(parts) > 1 and parts[1].lower() in ("list", "ls"):
        records = list_checkpoints(limit=10)
        if not records:
            return "No file checkpoints recorded yet."
        return "Recent checkpoints:\n" + "\n".join(
            f"  {rec.get('id')}  {rec.get('path')}" for rec in records
        )
    checkpoint_id = parts[1] if len(parts) > 1 and parts[1].startswith("cp_") else None
    result = undo_last_checkpoint(checkpoint_id)
    if not result.get("ok"):
        return f"Undo failed: {result.get('error')}"
    return f"Restored {result.get('path')} from checkpoint {result.get('checkpoint')}"


def _bounded_orchestrator_text(prompt: str, config_dir: Optional[Any], source: str = "remote") -> str:
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import get_config

    orchestrator = NativeOrchestrator(
        max_steps=8,
        config=get_config(),
        headless_approval=True,
        approval_source=f"remote:{source}",
    )
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are Zelyr responding over a remote channel. Be concise; "
                    "policy and capability rings are enforced by the runtime."
                ),
            },
            {"role": "user", "content": prompt},
        ]
    }

    async def _collect() -> str:
        parts = []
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

    return asyncio.run(_collect())


def dispatch_remote_message(
    text: str,
    *,
    source: str = "remote",
    session_id: Optional[str] = None,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
    config_dir: Optional[Any] = None,
    usage: Optional[Mapping[str, Any]] = None,
) -> str:
    """Route a remote message to a command handler or a bounded LLM turn."""
    command = str(text or "").strip()
    if not command:
        return "Zelyr remote ready. Try /status, /heartbeat, /flow list, or /usage."
    lowered = command.lower()
    if lowered in ("/status", "/status@zelyr"):
        return _status_text(config_dir)
    if lowered in ("/heartbeat", "/heartbeat@zelyr"):
        return _heartbeat_text(config_dir)
    if lowered.startswith("/flow"):
        return _flow_text(command, config_dir)
    if lowered in ("/usage", "/usage@zelyr"):
        return _usage_text(usage)
    if lowered == "/undo" or lowered.startswith("/undo "):
        return _undo_text(command)
    if lowered in ("/approvals", "/pending"):
        from zelyr.engine.approvals import list_pending_approvals

        tickets = list_pending_approvals(config_dir)
        if not tickets:
            return "No pending approvals."
        return "Pending approvals:\n" + "\n".join(
            f"  {t.get('id')}  {t.get('tool')}  {t.get('reason')}" for t in tickets
        )
    if lowered.startswith("/approve ") or lowered.startswith("/deny "):
        from zelyr.engine.approvals import resolve_approval

        parts = command.split()
        approval_id = parts[1] if len(parts) > 1 else ""
        if not approval_id:
            return "Usage: /approve <apr_id> or /deny <apr_id>"
        approved = lowered.startswith("/approve ")
        result = resolve_approval(approval_id, approved=approved, config_dir=config_dir)
        if not result.get("ok"):
            return f"Approval failed: {result.get('error')}"
        if not approved:
            return f"Approval {approval_id} denied."
        execution = result.get("execution") or {}
        output = execution.get("result")
        if isinstance(output, dict):
            inner = output.get("result")
            if isinstance(inner, dict):
                output = inner.get("output") or inner.get("error") or ""
            else:
                output = output.get("output") or output.get("error") or ""
        return (
            f"Approval {approval_id} {result.get('status')}; "
            f"execution={execution.get('status')}: {str(output)[:1500]}"
        )
    if lowered.startswith("/"):
        return f"Unknown command ({source}). {REMOTE_HELP}"
    try:
        if orchestrator_runner is not None:
            reply = orchestrator_runner(command)
            if hasattr(reply, "__await__"):
                reply = asyncio.run(reply)
            return str(reply or "").strip() or "(no response)"
        return _bounded_orchestrator_text(command, config_dir, source)
    except Exception as exc:
        return f"Zelyr execution error: {exc}"


def _telegram_send(message: str, config_dir: Optional[Any], transport: Optional[Callable[..., Any]]) -> List[str]:
    from zelyr.engine.telegram_bridge import TelegramBridge

    bridge = TelegramBridge(config_dir, transport=transport) if transport else TelegramBridge(config_dir)
    return bridge.send_message(message)


def _discord_send(message: str, config_dir: Optional[Any], transport: Optional[Callable[..., Any]]) -> List[str]:
    from zelyr.engine.chat_bridges import DiscordBridge, DiscordConfigStore, chunk_text

    config = DiscordConfigStore(config_dir).load()
    token = str(config.get("bot_token") or "")
    channels = [str(c) for c in (config.get("allowed_channel_ids") or [])]
    primary = str(config.get("channel_id") or "")
    if primary and primary not in channels:
        channels.insert(0, primary)
    if not token or not channels:
        raise RuntimeError("Discord is not configured.")
    bridge = DiscordBridge(config_dir, transport=transport) if transport else DiscordBridge(config_dir)
    sent = []
    for chunk in chunk_text(message, 2000):
        for channel_id in channels:
            bridge.transport(
                "POST",
                f"{bridge.base_url}/channels/{channel_id}/messages",
                {"content": chunk},
                {"Authorization": f"Bot {token}"},
            )
            sent.append(channel_id)
    return sent


def _stoat_send(message: str, config_dir: Optional[Any], transport: Optional[Callable[..., Any]]) -> List[str]:
    from zelyr.engine.chat_bridges import StoatBridge, StoatConfigStore, chunk_text

    config = StoatConfigStore(config_dir).load()
    token = str(config.get("bot_token") or "")
    api_url = str(config.get("api_url") or StoatBridge.default_api).rstrip("/")
    channels = [str(c) for c in (config.get("allowed_channel_ids") or [])]
    primary = str(config.get("channel_id") or "")
    if primary and primary not in channels:
        channels.insert(0, primary)
    if not token or not channels:
        raise RuntimeError("Stoat is not configured.")
    bridge = StoatBridge(config_dir, transport=transport) if transport else StoatBridge(config_dir)
    sent = []
    for chunk in chunk_text(message, 2000):
        for channel_id in channels:
            bridge.transport(
                "POST",
                f"{api_url}/channels/{channel_id}/messages",
                {"content": chunk},
                {"x-bot-token": token},
            )
            sent.append(channel_id)
    return sent


def _whatsapp_send(message: str, config_dir: Optional[Any], transport: Optional[Callable[..., Any]]) -> List[str]:
    from zelyr.engine.gateway import WhatsAppConfigStore
    from zelyr.engine.chat_bridges import chunk_text

    config = WhatsAppConfigStore(config_dir).load()
    phones = [str(p) for p in (config.get("allowed_phone_numbers") or [])]
    if not phones:
        raise RuntimeError("WhatsApp has no allowed phone numbers.")
    api_url = str(config.get("api_url") or "https://graph.facebook.com/v20.0").rstrip("/")
    mode = str(config.get("mode") or "bridge")
    sender = transport or (lambda url, data=None: __import__("zelyr.engine.gateway", fromlist=["_default_transport"])._default_transport(url, data))
    sent = []
    for chunk in chunk_text(message, 4000):
        for phone in phones:
            if mode == "cloud":
                url = f"{api_url}/{config.get('phone_number_id') or ''}/messages"
                payload = {"messaging_product": "whatsapp", "to": phone, "text": {"body": chunk}}
            else:
                url = f"{api_url}/message/sendText"
                payload = {"number": phone, "text": chunk, "to": phone}
            sender(url, payload)
            sent.append(phone)
    return sent


def send_remote_notification(
    message: str,
    *,
    channels: Optional[List[str]] = None,
    config_dir: Optional[Any] = None,
    transports: Optional[Dict[str, Callable[..., Any]]] = None,
) -> Dict[str, Any]:
    """Deliver a notification to configured remote channels (offline-injectable)."""
    from zelyr.engine.chat_bridges import DiscordConfigStore, StoatConfigStore
    from zelyr.engine.gateway import WhatsAppConfigStore
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    text = str(message or "").strip()
    result: Dict[str, Any] = {"ok": True, "sent": [], "skipped": [], "errors": []}
    if not text:
        return result

    requested: List[str]
    if not channels or any(str(c).lower() == "all" for c in channels):
        requested = ["telegram", "discord", "stoat", "whatsapp"]
    else:
        requested = [str(c).strip().lower() for c in channels if str(c).strip()]

    configured = {
        "telegram": bool(
            TelegramConfigStore(config_dir).load().get("bot_token")
            and TelegramConfigStore(config_dir).load().get("allowed_chat_id")
        ),
        "discord": bool(DiscordConfigStore(config_dir).load().get("bot_token")),
        "stoat": bool(StoatConfigStore(config_dir).load().get("bot_token")),
        "whatsapp": bool(WhatsAppConfigStore(config_dir).load().get("allowed_phone_numbers")),
    }
    senders = {
        "telegram": _telegram_send,
        "discord": _discord_send,
        "stoat": _stoat_send,
        "whatsapp": _whatsapp_send,
    }
    transports = transports or {}
    for channel in requested:
        if channel not in senders:
            result["skipped"].append(channel)
            continue
        if not configured.get(channel):
            result["skipped"].append(channel)
            continue
        try:
            delivered = senders[channel](text, config_dir, transports.get(channel))
            result["sent"].append({"channel": channel, "targets": delivered})
        except Exception as exc:
            result["errors"].append({"channel": channel, "error": str(exc)})
            result["ok"] = False
    return result


__all__ = ["dispatch_remote_message", "send_remote_notification", "REMOTE_HELP"]
