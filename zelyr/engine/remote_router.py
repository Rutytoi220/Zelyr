"""Shared policy-gated command router for all Zelyr remote channels.

Telegram, Discord, Stoat, WhatsApp, and the mobile HTTP gateway all funnel text
through :func:`dispatch_remote_message` so command semantics stay consistent.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Mapping, Optional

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


def _bounded_orchestrator_text(prompt: str, config_dir: Optional[Any]) -> str:
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import get_config

    orchestrator = NativeOrchestrator(max_steps=8, config=get_config())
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
    if lowered.startswith("/"):
        return f"Unknown command ({source}). {REMOTE_HELP}"
    try:
        if orchestrator_runner is not None:
            reply = orchestrator_runner(command)
            if hasattr(reply, "__await__"):
                reply = asyncio.run(reply)
            return str(reply or "").strip() or "(no response)"
        return _bounded_orchestrator_text(command, config_dir)
    except Exception as exc:
        return f"Zelyr execution error: {exc}"


__all__ = ["dispatch_remote_message", "REMOTE_HELP"]
