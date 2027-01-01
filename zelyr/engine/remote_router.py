"""Shared policy-gated command router for all Zelyr remote channels.

Telegram, Discord, Stoat, WhatsApp, and the mobile HTTP gateway all funnel text
through :func:`dispatch_remote_message` so command semantics stay consistent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from zelyr.engine.remote_files import (
    DEFAULT_MAX_FILE_BYTES,
    RemoteAttachment,
    RemoteFileStore,
    bind_remote_file_context,
    guess_mime_type,
    validate_shareable_file,
)

REMOTE_HELP = (
    "Available commands: /status, /heartbeat, /model, /flow list, /flow run <name>, "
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
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)


_SENSITIVE_ARG_KEY_RE = re.compile(
    r"(token|bearer|pass(?:word|wd)?|secret|api_?key|auth(?:orization)?|cookie|private_?key)",
    re.IGNORECASE,
)


def _redact_and_format_args(raw_args: Any, max_len: int = 120) -> str:
    if raw_args is None or raw_args == {} or raw_args == "":
        return ""
    if isinstance(raw_args, Mapping):
        safe: Dict[str, Any] = {}
        for k, v in raw_args.items():
            ks = str(k)
            if _SENSITIVE_ARG_KEY_RE.search(ks):
                safe[ks] = "***"
            else:
                vs = str(v)
                safe[ks] = vs[:80] + "…" if len(vs) > 80 else vs
        text = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
    else:
        text = str(raw_args).strip()
        text = re.sub(
            r"(?i)(token|bearer|password|secret|api_key)\s*[:=]\s*\S+",
            r"\1=***",
            text,
        )
    return text[:max_len] + "…" if len(text) > max_len else text


def sanitize_tool_calls(raw_calls: Optional[Sequence[Any]]) -> List[Dict[str, Any]]:
    """Return compact, redacted tool-call summaries safe for WebUI display."""
    out: List[Dict[str, Any]] = []
    for item in raw_calls or ():
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("tool") or "").strip()
        if not name:
            continue
        entry: Dict[str, Any] = {
            "name": name[:64],
            "args": _redact_and_format_args(item.get("args") if "args" in item else item.get("arguments")),
            "ok": bool(item.get("ok", True)),
        }
        if item.get("duration_ms") is not None:
            try:
                entry["duration_ms"] = int(item["duration_ms"])
            except (TypeError, ValueError):
                pass
        if item.get("summary"):
            s = str(item["summary"]).strip()
            entry["summary"] = s[:120] + "…" if len(s) > 120 else s
        elif item.get("error"):
            err_s = str(item["error"]).strip()
            if err_s:
                entry["error"] = err_s[:120] + "…" if len(err_s) > 120 else err_s
                entry["summary"] = entry["error"]
        if item.get("error") and "error" not in entry:
            err_s = str(item["error"]).strip()
            if err_s:
                entry["error"] = err_s[:120] + "…" if len(err_s) > 120 else err_s
        out.append(entry)
    return out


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


def _extract_inline_json_tool_call(
    text: str,
    known_tools: set[str],
) -> Optional[tuple[str, Dict[str, Any]]]:
    """Parse standalone or embedded `{"name": "<tool>", "arguments": {...}}` JSON tool calls."""
    cleaned = _THINK_CLOSED_RE.sub("", str(text or ""))
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned).strip()
    if "{" not in cleaned:
        return None
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        pos = cleaned.find("{", idx)
        if pos == -1:
            return None
        try:
            obj, end = decoder.raw_decode(cleaned, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        idx = end
        if not isinstance(obj, Mapping):
            continue
        if isinstance(obj.get("function"), Mapping):
            fn = obj["function"]
            t_name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
        else:
            t_name = str(obj.get("name") or obj.get("tool") or "").strip()
            raw_args = obj.get("arguments") if "arguments" in obj else obj.get("args", obj.get("parameters"))
        if not t_name or t_name not in known_tools:
            continue
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                args_dict = dict(parsed) if isinstance(parsed, Mapping) else {}
            except Exception:
                args_dict = {}
        elif isinstance(raw_args, Mapping):
            args_dict = dict(raw_args)
        else:
            args_dict = {}
        return t_name, args_dict


async def _execute_remote_file_tool_async(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from zelyr.tools.remote_file_tools import FindShareableFilesTool, SendFileTool

    if name == "find_shareable_files":
        res = await FindShareableFilesTool().execute(**args)
    elif name == "send_file":
        res = await SendFileTool().execute(**args)
    else:
        return {"ok": False, "error": f"Unsupported remote tool: {name}"}
    return {
        "ok": bool(res.success),
        "output": res.output,
        "error": res.error,
    }


def _extract_tool_error_and_summary(tool_res: Any) -> tuple[str, str]:
    """Extract concise `(error, summary)` strings from a tool execution result mapping."""
    if not isinstance(tool_res, Mapping):
        return "", ""
    err = str(tool_res.get("error") or "").strip()
    summary = str(tool_res.get("summary") or "").strip()
    raw_out = tool_res.get("output")
    if isinstance(raw_out, Mapping):
        if not err:
            err = str(raw_out.get("error") or "").strip()
        if not summary:
            summary = str(raw_out.get("hint") or "").strip()
    elif not err and isinstance(raw_out, str) and not bool(tool_res.get("ok", True)):
        raw_str = raw_out.strip()
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, Mapping):
                err = str(parsed.get("error") or "").strip()
                if not summary:
                    summary = str(parsed.get("hint") or "").strip()
        except Exception:
            err = raw_str
    if not summary and err:
        summary = err
    return err, summary


def _format_breaker_reply(t_name: str, tool_res: Any, err: str) -> str:
    """Format a clear user-facing explanation when the duplicate-failure breaker trips."""
    parts = [f"Stopped retrying `{t_name}` after it failed repeatedly."]
    if err:
        parts.append(f"Reason: {err}")
    suggestions: List[Any] = []
    if isinstance(tool_res, Mapping):
        if isinstance(tool_res.get("suggestions"), list):
            suggestions = tool_res["suggestions"]
        else:
            raw_out = tool_res.get("output")
            if isinstance(raw_out, Mapping) and isinstance(raw_out.get("suggestions"), list):
                suggestions = raw_out["suggestions"]
            elif isinstance(raw_out, str):
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, Mapping) and isinstance(parsed.get("suggestions"), list):
                        suggestions = parsed["suggestions"]
                except Exception:
                    pass
    if suggestions:
        labels = []
        for s in suggestions[:3]:
            if isinstance(s, Mapping) and (s.get("path") or s.get("rel_path") or s.get("name")):
                labels.append(str(s.get("path") or s.get("rel_path") or s.get("name")))
        if labels:
            parts.append("Closest matches: " + ", ".join(labels) + ".")
    return " ".join(parts)


def run_remote_turn_loop(
    messages: List[Dict[str, Any]],
    *,
    step_runner: Callable[[List[Dict[str, Any]]], Any],
    tool_executor: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    known_tools: Optional[set[str]] = None,
    max_turns: int = 6,
) -> tuple[str, List[Dict[str, Any]]]:
    """Run a multi-step remote turn loop that intercepts plain-text JSON tool calls."""
    eff_known = set(known_tools) if known_tools is not None else {"find_shareable_files", "send_file"}
    exec_fn = tool_executor or (lambda n, a: asyncio.run(_execute_remote_file_tool_async(n, a)))
    recorded_calls: List[Dict[str, Any]] = []
    failure_counts: Dict[tuple[str, str], int] = {}
    error_counts: Dict[tuple[str, str], int] = {}
    conv = [dict(m) for m in messages]

    for _ in range(max(1, int(max_turns))):
        step_out = step_runner(conv)
        if hasattr(step_out, "__await__"):
            step_out = asyncio.run(step_out)

        step_text = ""
        explicit_calls: List[tuple[str, Dict[str, Any]]] = []
        if isinstance(step_out, tuple) and len(step_out) == 2:
            step_text = str(step_out[0] or "")
            for c in step_out[1] or []:
                if isinstance(c, Mapping) and c.get("name"):
                    recorded_calls.append(dict(c))
        elif isinstance(step_out, Mapping):
            step_text = str(step_out.get("content") or step_out.get("reply") or "")
            for c in step_out.get("tool_calls") or []:
                if isinstance(c, Mapping):
                    fn = c.get("function") if isinstance(c.get("function"), Mapping) else c
                    cn = str(fn.get("name") or "").strip()
                    ca = fn.get("arguments") if "arguments" in fn else fn.get("args", {})
                    if isinstance(ca, str):
                        try:
                            ca = json.loads(ca)
                        except Exception:
                            ca = {}
                    if cn in eff_known:
                        explicit_calls.append((cn, dict(ca) if isinstance(ca, Mapping) else {}))
        else:
            step_text = str(step_out or "")

        if not explicit_calls:
            parsed = _extract_inline_json_tool_call(step_text, eff_known)
            if parsed is not None:
                explicit_calls.append(parsed)

        if not explicit_calls:
            return step_text.strip(), sanitize_tool_calls(recorded_calls)

        t_name, t_args = explicit_calls[0]
        tool_res = exec_fn(t_name, t_args)
        ok = bool(tool_res.get("ok", True)) if isinstance(tool_res, Mapping) else True
        err_text, summary_text = _extract_tool_error_and_summary(tool_res)
        call_entry: Dict[str, Any] = {
            "name": t_name,
            "args": t_args,
            "ok": ok,
        }
        if err_text:
            call_entry["error"] = err_text
        if summary_text:
            call_entry["summary"] = summary_text
        recorded_calls.append(call_entry)

        if not ok:
            norm_args = json.dumps(t_args, sort_keys=True, ensure_ascii=False, default=str)
            arg_key = (t_name, norm_args)
            failure_counts[arg_key] = failure_counts.get(arg_key, 0) + 1
            err_key = (t_name, err_text.lower()) if err_text else None
            if err_key is not None:
                error_counts[err_key] = error_counts.get(err_key, 0) + 1
            if failure_counts[arg_key] >= 2 or (err_key is not None and error_counts[err_key] >= 2):
                return _format_breaker_reply(t_name, tool_res, err_text), sanitize_tool_calls(recorded_calls)

        conv.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "function": {
                        "name": t_name,
                        "arguments": t_args,
                    },
                }
            ],
        })
        conv.append({
            "role": "tool",
            "name": t_name,
            "tool_name": t_name,
            "content": json.dumps(tool_res, ensure_ascii=False),
        })

    return "Completed requested tool steps.", sanitize_tool_calls(recorded_calls)


def _bounded_orchestrator_result(
    prompt: str, config_dir: Optional[Any], source: str = "remote"
) -> tuple[str, List[Dict[str, Any]]]:
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import get_config
    from zelyr.tool_registry import ToolRegistry
    from zelyr.tools.remote_file_tools import FindShareableFilesTool, SendFileTool, register_remote_file_tools

    registry = ToolRegistry()
    # Trigger lazy loading of builtin tools before registering remote file tools
    try:
        builtin_schemas = list(registry.get_schemas() or [])
    except Exception:
        builtin_schemas = []
    register_remote_file_tools(registry)

    orchestrator = NativeOrchestrator(
        max_steps=8,
        config=get_config(),
        tool_registry=registry,
        headless_approval=True,
        approval_source=f"remote:{source}",
    )

    remote_schemas = []
    for t in (FindShareableFilesTool(), SendFileTool()):
        if hasattr(t, "to_openai_schema"):
            remote_schemas.append(t.to_openai_schema())
        else:
            remote_schemas.append({
                "type": "function",
                "function": {
                    "name": t.tool_id,
                    "description": t.description,
                    "parameters": t.schema,
                },
            })
    base_messages: List[Dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are Zelyr responding over a remote channel. Be concise; "
                "policy and capability rings are enforced by the runtime. "
                "To locate or share files from Documents, Downloads, or Desktop, "
                "use find_shareable_files (pass a plain filename keyword in `query`, not a glob) "
                "and then send_file with the exact `path` returned by find_shareable_files to attach the file for download."
            ),
        },
        {"role": "user", "content": prompt},
    ]

    def _step(conv: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
        payload: Dict[str, Any] = {"messages": conv}
        if remote_schemas:
            existing_tools = list(builtin_schemas)
            existing_names = {
                str((s.get("function") or {}).get("name") or "")
                for s in existing_tools
                if isinstance(s, Mapping)
            }
            for rs in remote_schemas:
                rname = str((rs.get("function") or {}).get("name") or "")
                if rname and rname not in existing_names:
                    existing_tools.append(rs)
            payload["tools"] = existing_tools

        async def _collect() -> tuple[str, List[Dict[str, Any]]]:
            parts: List[str] = []
            calls: List[Dict[str, Any]] = []
            async for chunk in orchestrator.generate_stream(payload):
                if isinstance(chunk, str):
                    parts.append(chunk)
                    continue
                if not isinstance(chunk, dict):
                    continue
                ev = str(chunk.get("event") or chunk.get("type") or "").lower()
                if ev in ("tool_call", "tool_start"):
                    calls.append({
                        "name": chunk.get("name") or chunk.get("tool") or "",
                        "args": chunk.get("args") or chunk.get("arguments") or {},
                        "ok": True,
                    })
                elif ev in ("tool_result", "tool_end"):
                    t_name = str(chunk.get("name") or chunk.get("tool") or "")
                    t_ok = bool(chunk.get("ok", not chunk.get("error")))
                    for prev in reversed(calls):
                        if prev.get("name") == t_name:
                            prev["ok"] = t_ok
                            if chunk.get("duration_ms") is not None:
                                prev["duration_ms"] = chunk.get("duration_ms")
                            if chunk.get("error"):
                                prev["error"] = str(chunk.get("error"))
                            if chunk.get("summary"):
                                prev["summary"] = str(chunk.get("summary"))
                            break
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        continue
                    if isinstance(delta.get("content"), str):
                        parts.append(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        if not isinstance(tc, Mapping):
                            continue
                        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else tc
                        t_name = str(fn.get("name") or "").strip()
                        if t_name:
                            calls.append({
                                "name": t_name,
                                "args": fn.get("arguments") if "arguments" in fn else fn.get("args", {}),
                                "ok": True,
                            })
            return "".join(parts).strip(), sanitize_tool_calls(calls)

        return asyncio.run(_collect())

    return run_remote_turn_loop(
        base_messages,
        step_runner=_step,
        known_tools={"find_shareable_files", "send_file"},
        max_turns=6,
    )


def _bounded_orchestrator_text(prompt: str, config_dir: Optional[Any], source: str = "remote") -> str:
    text, _ = _bounded_orchestrator_result(prompt, config_dir, source)
    return text


_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


def list_local_ollama_models(base_url: Optional[str] = None, timeout: float = 2.0) -> List[str]:
    """Query local Ollama `/api/tags` with proxy bypass and short timeout."""
    import urllib.request

    url = f"{(base_url or 'http://127.0.0.1:11434').rstrip('/')}/api/tags"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = []
        for item in data.get("models") or []:
            if isinstance(item, Mapping) and item.get("name"):
                models.append(str(item["name"]))
        return models
    except Exception:
        return []


def _model_reply(
    command: str,
    config_dir: Optional[Any] = None,
    *,
    model_lister: Optional[Callable[[], List[str]]] = None,
    model_switcher: Optional[Callable[[str], tuple[bool, str]]] = None,
) -> RemoteReply:
    from zelyr.config import get_config

    cfg = get_config()
    provider = str(getattr(cfg, "provider", "ollama") or "ollama")
    active = str(getattr(cfg, "ollama_model", "unknown") or "unknown")
    base_url = (
        cfg.get_effective_ollama_base_url()
        if hasattr(cfg, "get_effective_ollama_base_url")
        else getattr(cfg, "ollama_base_url", "http://127.0.0.1:11434")
    )

    parts = command.strip().split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not arg or arg.lower() in ("list", "ls"):
        models = model_lister() if model_lister is not None else list_local_ollama_models(base_url)
        if active and active != "unknown" and active not in models and models:
            models = [active, *models]
        summary = (
            f"Active model: {provider} / {active}\n"
            + ("Available: " + ", ".join(models) if models else "No local Ollama models detected (or Ollama is unreachable).")
        )
        card = {
            "kind": "models",
            "title": "Models",
            "subtitle": f"{provider} / {active}",
            "badge": f"{len(models)} local",
            "models": models,
            "active_model": active,
            "note": "Tap a model to switch." if models else "Start Ollama to list local models.",
        }
        return RemoteReply(text=summary, card=card)

    wanted = arg
    if not _MODEL_NAME_RE.match(wanted):
        return RemoteReply(f"Invalid model name: '{wanted}'.")

    if model_switcher is not None:
        ok, msg = model_switcher(wanted)
        return RemoteReply(msg if ok else f"Model switch failed: {msg}")

    models = model_lister() if model_lister is not None else list_local_ollama_models(base_url)
    if models and wanted not in models:
        return RemoteReply(
            f"Model '{wanted}' is not installed locally. Available: {', '.join(models[:10])}"
        )

    try:
        setattr(cfg, "ollama_model", wanted)
        if hasattr(cfg, "save"):
            cfg.save()
    except Exception as exc:
        return RemoteReply(f"Could not save model '{wanted}': {exc}")

    return RemoteReply(
        f"Switched active model to {provider} / {wanted}.",
        card={
            "kind": "models",
            "title": "Model Updated",
            "subtitle": f"{provider} / {wanted}",
            "badge": "Active",
            "models": models or [wanted],
            "active_model": wanted,
        },
    )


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
    file_store: Optional[RemoteFileStore] = None,
    history: Optional[Sequence[Mapping[str, Any]]] = None,
    model_lister: Optional[Callable[[], List[str]]] = None,
    model_switcher: Optional[Callable[[str], tuple[bool, str]]] = None,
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
    if lowered == "/model" or lowered == "/model@zelyr" or lowered.startswith("/model "):
        return _model_reply(command, config_dir, model_lister=model_lister, model_switcher=model_switcher)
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

    try:
        tool_calls: List[Dict[str, Any]] = []
        with bind_remote_file_context(
            file_store=file_store,
            allowed_roots=allowed_file_roots,
            max_bytes=max_file_bytes,
        ) as file_ctx:
            if orchestrator_runner is not None:
                reply = orchestrator_runner(command)
                if hasattr(reply, "__await__"):
                    reply = asyncio.run(reply)
                if isinstance(reply, RemoteReply):
                    raw_reply = str(reply.text or "").strip()
                    tool_calls = sanitize_tool_calls(reply.tool_calls)
                elif isinstance(reply, Mapping):
                    raw_reply = str(reply.get("reply") or reply.get("text") or "").strip()
                    tool_calls = sanitize_tool_calls(reply.get("tool_calls"))
                else:
                    raw_reply = str(reply or "").strip()
            else:
                raw_reply, tool_calls = _bounded_orchestrator_result(command, config_dir, source)
            attached = list(file_ctx.attachments)
        clean_reply, thought = extract_think_blocks(raw_reply)
        return RemoteReply(
            clean_reply or "(no response)",
            attachments=attached,
            thought=thought,
            tool_calls=tool_calls,
        )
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
