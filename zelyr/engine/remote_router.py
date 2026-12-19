"""Shared policy-gated command router for all Zelyr remote channels.

Telegram, Discord, Stoat, WhatsApp, and the mobile HTTP gateway all funnel text
through :func:`dispatch_remote_message` so command semantics stay consistent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from zelyr.engine.remote_files import (
    DEFAULT_MAX_FILE_BYTES,
    RemoteAttachment,
    default_allowed_file_roots,
    extract_natural_file_intent,
    guess_mime_type,
    search_shareable_files,
    validate_shareable_file,
)

REMOTE_HELP = (
    "Available commands: /status, /heartbeat, /flow list, /flow run <name>, "
    "/usage, /undo, /send <path>"
)


@dataclass
class RemoteReply:
    """Structured reply returned by :func:`dispatch_remote_message_rich`."""

    text: str
    attachments: List[RemoteAttachment] = field(default_factory=list)
    choices: List[Dict[str, Any]] = field(default_factory=list)
    card: Optional[Dict[str, Any]] = None
    thought: Optional[str] = None


_THINK_CLOSED_RE = re.compile(r"<think\b[^>]*>(.*?)</think>", re.IGNORECASE | re.DOTALL)
_THINK_UNCLOSED_RE = re.compile(r"<think\b[^>]*>(.*)$", re.IGNORECASE | re.DOTALL)
_THINK_STRAY_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)


def extract_think_blocks(text: str) -> tuple[str, Optional[str]]:
    """Strip closed and unclosed ``<think>`` blocks, returning ``(visible_text, thought)``."""
    raw = str(text or "")
    thoughts: List[str] = []

    def _collect(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if inner:
            thoughts.append(inner)
        return ""

    cleaned = _THINK_CLOSED_RE.sub(_collect, raw)
    unclosed = _THINK_UNCLOSED_RE.search(cleaned)
    if unclosed:
        inner = unclosed.group(1).strip()
        if inner:
            thoughts.append(inner)
        cleaned = cleaned[: unclosed.start()]
    cleaned = _THINK_STRAY_CLOSE_RE.sub("", cleaned).strip()
    thought = "\n\n".join(thoughts).strip() or None
    return cleaned, thought


_BOX_BORDER_LINE_RE = re.compile(r"^[\s╭╮╰╯─┌┐└┘├┤┬┴┼│]+$")


def strip_box_drawing(text: str) -> str:
    """Convert terminal box-drawing art into clean, mobile-friendly lines."""
    cleaned: List[str] = []
    for raw_line in str(text or "").splitlines():
        if _BOX_BORDER_LINE_RE.match(raw_line):
            continue
        line = re.sub(r"^[╭╰┌└│├]\s*", "", raw_line)
        line = re.sub(r"\s*[╮╯┐┘│┤]$", "", line)
        line = line.strip()
        if line:
            cleaned.append(line)
    return "\n".join(cleaned)


def _status_reply(config_dir: Optional[Any]) -> RemoteReply:
    from zelyr.config import get_config
    from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

    try:
        cfg = get_config()
        provider = str(getattr(cfg, "provider", "ollama"))
        model = str(getattr(cfg, "ollama_model", "unknown"))
        telemetry = collect_subsystem_telemetry(config_dir=config_dir, config=cfg)
        mem = telemetry.get("memory") or {}
        routines = telemetry.get("routines") or {}
        mcp = telemetry.get("mcp_servers") or {}
        skills_cnt = int(telemetry.get("skills", {}).get("count", 0))
        mem_used = int(mem.get("used_chars", 0))
        mem_budget = int(mem.get("budget_chars", 0))
        mem_pct = mem.get("pct_used", 0)
        r_en = int(routines.get("enabled", 0))
        r_tot = int(routines.get("total", 0))
        r_alerts = int(routines.get("recent_failures", 0))
        mcp_cnt = int(mcp.get("configured", 0))
        text = (
            f"Zelyr status · {provider} / {model}\n"
            f"Memory {mem_used}/{mem_budget} chars ({mem_pct}%)\n"
            f"Skills {skills_cnt} · MCP {mcp_cnt} · Routines {r_en}/{r_tot} (alerts={r_alerts})"
        )
        card = {
            "kind": "status",
            "title": "PC Status",
            "subtitle": f"{provider} / {model}",
            "badge": "Live",
            "metrics": [
                {"label": "Memory", "value": f"{mem_pct}% ({mem_used}/{mem_budget})"},
                {"label": "Skills", "value": str(skills_cnt)},
                {"label": "MCP Servers", "value": str(mcp_cnt)},
                {"label": "Routines", "value": f"{r_en}/{r_tot}"},
            ],
            "note": f"Routine alerts: {r_alerts}",
        }
        return RemoteReply(text=text, card=card)
    except Exception as exc:
        return RemoteReply(f"Status unavailable: {exc}")


def _status_text(config_dir: Optional[Any]) -> str:
    return _status_reply(config_dir).text


def _heartbeat_reply(config_dir: Optional[Any]) -> RemoteReply:
    from zelyr.engine.skills_and_memory import run_heartbeat_check

    try:
        result = run_heartbeat_check(config_dir)
    except Exception as exc:
        return RemoteReply(f"Heartbeat unavailable: {exc}")
    if not result.get("available"):
        return RemoteReply(
            "No HEARTBEAT.md configured.",
            card={
                "kind": "heartbeat",
                "title": "System Health",
                "subtitle": "Heartbeat diagnostics",
                "badge": "Not configured",
                "items": [{"label": "Status", "value": "No HEARTBEAT.md configured"}],
            },
        )
    if result.get("ok"):
        return RemoteReply(
            "HEARTBEAT_OK",
            card={
                "kind": "heartbeat",
                "title": "System Health",
                "subtitle": "Heartbeat diagnostics",
                "badge": "OK",
                "items": [{"label": "Status", "value": "All checks passing"}],
            },
        )
    alerts = int(result.get("alerts", 0))
    lines = [f"HEARTBEAT_ALERT ({alerts} anomaly(ies))"]
    items = []
    for check in result.get("checks") or []:
        if not check.get("ok"):
            detail = f"{check.get('check')}: {check.get('detail')}"
            lines.append(f"⚠ {detail}")
            items.append({"label": str(check.get("check") or "Alert"), "value": str(check.get("detail") or "")})
    return RemoteReply(
        "\n".join(lines),
        card={
            "kind": "heartbeat",
            "title": "System Health",
            "subtitle": "Heartbeat diagnostics",
            "badge": f"{alerts} alert(s)",
            "items": items,
        },
    )


def _heartbeat_text(config_dir: Optional[Any]) -> str:
    return _heartbeat_reply(config_dir).text


def _flow_reply(command: str, config_dir: Optional[Any]) -> RemoteReply:
    from zelyr.engine.workflows import WorkflowStore, run_workflow

    stripped = command.strip()
    if stripped.lower() in ("/flow list", "/flow", "/flow ls"):
        names = WorkflowStore(config_dir).names()
        text = "Workflows: " + (", ".join(names) if names else "(none configured)")
        card = {
            "kind": "flows",
            "title": "Workflows",
            "subtitle": "Configured automation flows",
            "badge": f"{len(names)} flow(s)",
            "items": [{"label": n, "value": "Ready"} for n in names] if names else [{"label": "Status", "value": "No flows configured"}],
        }
        return RemoteReply(text=text, card=card)
    prefix = "/flow run "
    if stripped.lower().startswith(prefix):
        name = stripped[len(prefix) :].strip()
        if not name:
            return RemoteReply("Usage: /flow run <name>")
        try:
            result = asyncio.run(run_workflow(name, config_dir=config_dir))
        except Exception as exc:
            return RemoteReply(f"Workflow failed to start: {exc}")
        output = str(result.get("output") or "").strip()
        summary = f"{name} -> {result.get('status')} ({len(result.get('steps') or [])} step(s))"
        if output:
            summary += f"\n{output[:1500]}"
        if not result.get("ok") and result.get("error"):
            summary += f"\nError: {result.get('error')}"
        return RemoteReply(summary)
    return RemoteReply("Usage: /flow list | /flow run <name>")


def _flow_text(command: str, config_dir: Optional[Any]) -> str:
    return _flow_reply(command, config_dir).text


def _usage_reply(usage: Optional[Mapping[str, Any]]) -> RemoteReply:
    from zelyr.config import get_config
    from zelyr.engine.skills_and_memory import build_usage_report, render_usage_text

    try:
        cfg = get_config()
        provider = str(getattr(cfg, "provider", "ollama"))
        model = str(getattr(cfg, "ollama_model", "unknown"))
        base_url = (
            cfg.get_effective_ollama_base_url()
            if hasattr(cfg, "get_effective_ollama_base_url")
            else getattr(cfg, "ollama_base_url", None)
        )
        report = build_usage_report(usage or {}, provider, model, base_url)
        u = report.get("usage") or {}
        turns = int(u.get("turns", 0))
        prompt_t = int(u.get("prompt_tokens", 0))
        comp_t = int(u.get("completion_tokens", 0))
        cached_t = int(u.get("cached_tokens", 0))
        total_t = int(u.get("total_tokens", 0))
        if report.get("mode") == "local":
            note = str(report.get("message") or "$0.00 — Local model")
        else:
            cost = report.get("cost") or {}
            note = f"Estimated session total: ${float(cost.get('total', 0.0)):.4f}"
        card = {
            "kind": "usage",
            "title": "Token Usage",
            "subtitle": f"{report.get('provider', provider)} / {report.get('model', model)}",
            "badge": f"{turns} turn(s)",
            "metrics": [
                {"label": "Prompt", "value": f"{prompt_t:,}"},
                {"label": "Completion", "value": f"{comp_t:,}"},
                {"label": "Cached", "value": f"{cached_t:,}"},
                {"label": "Total", "value": f"{total_t:,}"},
            ],
            "note": note,
        }
        return RemoteReply(text=render_usage_text(report), card=card)
    except Exception as exc:
        return RemoteReply(f"Usage unavailable: {exc}")


def _usage_text(usage: Optional[Mapping[str, Any]]) -> str:
    return _usage_reply(usage).text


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


def dispatch_remote_message_rich(
    text: str,
    *,
    source: str = "remote",
    session_id: Optional[str] = None,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
    config_dir: Optional[Any] = None,
    usage: Optional[Mapping[str, Any]] = None,
    allowed_file_roots: Optional[Sequence[Any]] = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> RemoteReply:
    """Route a remote message and return structured text + optional file attachments."""
    command = str(text or "").strip()
    if not command:
        return RemoteReply("Zelyr remote ready. Try /status, /heartbeat, /flow list, /usage, or /send <path>.")
    lowered = command.lower()
    if lowered == "/send" or lowered == "/send@zelyr":
        return RemoteReply("Usage: /send <path>")
    if lowered.startswith("/send "):
        raw_target = command[len("/send ") :].strip()
        if len(raw_target) >= 2 and raw_target[0] == raw_target[-1] and raw_target[0] in ("'", '"'):
            raw_target = raw_target[1:-1].strip()
        if not raw_target:
            return RemoteReply("Usage: /send <path>")
        real_path, err = validate_shareable_file(
            raw_target,
            allowed_roots=allowed_file_roots,
            max_bytes=max_file_bytes,
        )
        if real_path is None:
            return RemoteReply(f"File download refused: {err}")
        size_bytes = real_path.stat().st_size
        att = RemoteAttachment(
            path=real_path,
            filename=real_path.name,
            size_bytes=size_bytes,
            mime_type=guess_mime_type(real_path),
        )
        return RemoteReply(
            text=f"Ready to download {att.filename} ({att.size_bytes} bytes).",
            attachments=[att],
        )
    if lowered in ("/status", "/status@zelyr"):
        return _status_reply(config_dir)
    if lowered in ("/heartbeat", "/heartbeat@zelyr"):
        return _heartbeat_reply(config_dir)
    if lowered.startswith("/flow"):
        return _flow_reply(command, config_dir)
    if lowered in ("/usage", "/usage@zelyr"):
        return _usage_reply(usage)
    if lowered == "/undo" or lowered.startswith("/undo "):
        return RemoteReply(_undo_text(command))
    if lowered in ("/approvals", "/pending"):
        from zelyr.engine.approvals import list_pending_approvals

        tickets = list_pending_approvals(config_dir)
        if not tickets:
            return RemoteReply("No pending approvals.")
        return RemoteReply(
            "Pending approvals:\n"
            + "\n".join(f"  {t.get('id')}  {t.get('tool')}  {t.get('reason')}" for t in tickets)
        )
    if lowered.startswith("/approve ") or lowered.startswith("/deny "):
        from zelyr.engine.approvals import resolve_approval

        parts = command.split()
        approval_id = parts[1] if len(parts) > 1 else ""
        if not approval_id:
            return RemoteReply("Usage: /approve <apr_id> or /deny <apr_id>")
        approved = lowered.startswith("/approve ")
        result = resolve_approval(approval_id, approved=approved, config_dir=config_dir)
        if not result.get("ok"):
            return RemoteReply(f"Approval failed: {result.get('error')}")
        if not approved:
            return RemoteReply(f"Approval {approval_id} denied.")
        execution = result.get("execution") or {}
        output = execution.get("result")
        if isinstance(output, dict):
            inner = output.get("result")
            if isinstance(inner, dict):
                output = inner.get("output") or inner.get("error") or ""
            else:
                output = output.get("output") or output.get("error") or ""
        return RemoteReply(
            f"Approval {approval_id} {result.get('status')}; "
            f"execution={execution.get('status')}: {str(output)[:1500]}"
        )
    if lowered.startswith("/"):
        return RemoteReply(f"Unknown command ({source}). {REMOTE_HELP}")

    file_intent = extract_natural_file_intent(command)
    if file_intent is not None:
        if file_intent.get("explicit_path") or file_intent.get("is_sensitive"):
            target = file_intent.get("explicit_path") or file_intent.get("query") or ""
            real_path, err = validate_shareable_file(
                target,
                allowed_roots=allowed_file_roots,
                max_bytes=max_file_bytes,
            )
            if real_path is None:
                return RemoteReply(f"File download refused: {err}")
            size_bytes = real_path.stat().st_size
            att = RemoteAttachment(
                path=real_path,
                filename=real_path.name,
                size_bytes=size_bytes,
                mime_type=guess_mime_type(real_path),
            )
            return RemoteReply(text=f"Here's {att.filename}.", attachments=[att])

        matches = search_shareable_files(
            str(file_intent.get("query") or ""),
            allowed_roots=allowed_file_roots,
            root_hint=file_intent.get("root_hint"),
            max_results=5,
        )
        if len(matches) == 1:
            real_path, err = validate_shareable_file(
                matches[0],
                allowed_roots=allowed_file_roots,
                max_bytes=max_file_bytes,
            )
            if real_path is None:
                return RemoteReply(f"File download refused: {err}")
            size_bytes = real_path.stat().st_size
            att = RemoteAttachment(
                path=real_path,
                filename=real_path.name,
                size_bytes=size_bytes,
                mime_type=guess_mime_type(real_path),
            )
            return RemoteReply(text=f"Here's {att.filename}.", attachments=[att])
        if len(matches) > 1:
            roots_list = (
                [Path(os.path.realpath(os.path.expanduser(str(r)))) for r in allowed_file_roots]
                if allowed_file_roots is not None
                else default_allowed_file_roots()
            )
            choices: List[Dict[str, Any]] = []
            for m_path in matches:
                root_name = ""
                rel_path = m_path.name
                for r in roots_list:
                    try:
                        rel_path = m_path.relative_to(r).as_posix()
                        root_name = r.name
                        break
                    except ValueError:
                        continue
                try:
                    sz = m_path.stat().st_size
                except OSError:
                    sz = 0
                choices.append({
                    "name": m_path.name,
                    "rel_path": rel_path,
                    "root": root_name,
                    "size_bytes": sz,
                    "mime_type": guess_mime_type(m_path),
                })
            return RemoteReply(
                text=f"Found {len(choices)} matching files. Tap one to download:",
                choices=choices,
            )
        if file_intent.get("root_hint") or "." in str(file_intent.get("query") or ""):
            return RemoteReply(f"No shareable file matching '{file_intent.get('query')}' was found in your allowed folders.")

    try:
        if orchestrator_runner is not None:
            reply = orchestrator_runner(command)
            if hasattr(reply, "__await__"):
                reply = asyncio.run(reply)
            raw_reply = str(reply or "").strip()
        else:
            raw_reply = _bounded_orchestrator_text(command, config_dir, source)
        clean_reply, thought = extract_think_blocks(raw_reply)
        return RemoteReply(clean_reply or "(no response)", thought=thought)
    except Exception as exc:
        return RemoteReply(f"Zelyr execution error: {exc}")


def dispatch_remote_message(
    text: str,
    *,
    source: str = "remote",
    session_id: Optional[str] = None,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
    config_dir: Optional[Any] = None,
    usage: Optional[Mapping[str, Any]] = None,
    allowed_file_roots: Optional[Sequence[Any]] = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> str:
    """Route a remote message to a command handler or a bounded LLM turn."""
    return dispatch_remote_message_rich(
        text,
        source=source,
        session_id=session_id,
        orchestrator_runner=orchestrator_runner,
        config_dir=config_dir,
        usage=usage,
        allowed_file_roots=allowed_file_roots,
        max_file_bytes=max_file_bytes,
    ).text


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
