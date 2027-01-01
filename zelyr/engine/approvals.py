"""Remote/headless policy approval queue (pending_approvals.json, 0o600)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

APPROVALS_FILENAME = "pending_approvals.json"
DEFAULT_TTL_SECONDS = 1800


def _resolve_root(config_dir: Optional[Any] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    from zelyr.compat import config_dir as _cfg

    return Path(_cfg()).expanduser()


def _path(config_dir: Optional[Any]) -> Path:
    root = _resolve_root(config_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root / APPROVALS_FILENAME


def _load(config_dir: Optional[Any]) -> Dict[str, Any]:
    path = _path(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"approvals": {}}
    if not isinstance(data, dict):
        return {"approvals": {}}
    approvals = data.get("approvals")
    if not isinstance(approvals, dict):
        data["approvals"] = {}
    return data


def _save(config_dir: Optional[Any], data: Mapping[str, Any]) -> None:
    path = _path(config_dir)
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


def _prune_expired(data: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    ts = time.time() if now is None else float(now)
    approvals = data.setdefault("approvals", {})
    for key in list(approvals.keys()):
        ticket = approvals.get(key)
        if not isinstance(ticket, dict):
            approvals.pop(key, None)
            continue
        if str(ticket.get("status") or "pending") != "pending":
            continue
        try:
            expires = float(ticket.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires = 0
        if expires and expires < ts:
            approvals.pop(key, None)
    return data


def _summary(args: Mapping[str, Any]) -> str:
    for key in ("command", "path", "url", "query", "tool"):
        value = args.get(key)
        if value:
            return f"{key}={str(value)[:120]}"
    text = json.dumps(dict(args), ensure_ascii=False)
    return text[:120]


def create_approval_request(
    tool_name: str,
    args: Mapping[str, Any],
    reason: str,
    *,
    source: str = "remote",
    config_dir: Optional[Any] = None,
    notify_transports: Optional[Mapping[str, Any]] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Dict[str, Any]:
    """Persist a pending policy ticket and notify configured remote channels."""
    approval_id = f"apr_{secrets.token_hex(4)}"
    now = time.time()
    ticket = {
        "id": approval_id,
        "tool": str(tool_name),
        "args": dict(args or {}),
        "reason": str(reason or ""),
        "source": str(source or "remote"),
        "status": "pending",
        "created_at": now,
        "expires_at": now + max(1, int(ttl_seconds)),
    }
    data = _prune_expired(_load(config_dir), now)
    data.setdefault("approvals", {})[approval_id] = ticket
    _save(config_dir, data)

    notification = None
    try:
        from zelyr.engine.remote_router import send_remote_notification

        message = (
            f"Approval required [{approval_id}]: {ticket['tool']} — {_summary(ticket['args'])}. "
            f"Reply /approve {approval_id} or /deny {approval_id}"
        )
        notification = send_remote_notification(
            message,
            config_dir=config_dir,
            transports=dict(notify_transports or {}),
        )
    except Exception as exc:
        notification = {"ok": False, "error": str(exc)}
    return {"ok": True, "approval": ticket, "notification": notification}


def list_pending_approvals(config_dir: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Return unexpired pending approval tickets newest-first."""
    data = _prune_expired(_load(config_dir))
    _save(config_dir, data)
    tickets = [
        ticket
        for ticket in (data.get("approvals") or {}).values()
        if isinstance(ticket, dict) and str(ticket.get("status")) == "pending"
    ]
    return sorted(tickets, key=lambda item: item.get("created_at") or 0, reverse=True)


def _execute_deferred(tool_name: str, args: Mapping[str, Any]) -> Dict[str, Any]:
    """Execute an approved tool call; hard-denied destructive commands stay blocked."""
    from zelyr.engine.native_accel import audit_command_safety

    if tool_name == "execute_command":
        command = str(args.get("command") or "")
        safe, reason = audit_command_safety(command)
        if not safe:
            return {
                "ok": False,
                "status": "blocked",
                "error": f"Hard-denied command cannot be approved: {reason}",
            }
    try:
        from zelyr.core.plugins import execute_tool

        result = asyncio.run(
            execute_tool(
                tool_name,
                confirm_callback=lambda _decision: True,
                **dict(args),
            )
        )
    except Exception as exc:
        return {"ok": False, "status": "failed", "error": str(exc)}
    parsed: Any = result
    try:
        parsed = json.loads(result)
    except Exception:
        pass
    success = True
    if isinstance(parsed, dict):
        success = bool(parsed.get("success", True)) and str(parsed.get("status") or "") not in (
            "error",
            "denied",
            "blocked",
            "failed",
        )
    return {"ok": success, "status": "completed" if success else "failed", "result": parsed}


def resolve_approval(
    approval_id: str,
    *,
    approved: bool,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Approve (execute deferred call) or deny a pending approval ticket."""
    wanted = str(approval_id or "").strip()
    data = _prune_expired(_load(config_dir))
    approvals = data.setdefault("approvals", {})
    ticket = approvals.get(wanted)
    if not isinstance(ticket, dict):
        _save(config_dir, data)
        return {"ok": False, "error": f"Approval '{wanted}' not found or expired."}
    if str(ticket.get("status")) != "pending":
        return {"ok": False, "error": f"Approval '{wanted}' is already {ticket.get('status')}."}

    if not approved:
        ticket["status"] = "denied"
        ticket["resolved_at"] = time.time()
        approvals[wanted] = ticket
        _save(config_dir, data)
        return {"ok": True, "status": "denied", "approval": ticket}

    execution = _execute_deferred(str(ticket.get("tool") or ""), ticket.get("args") or {})
    ticket["status"] = "approved" if execution.get("ok") else "blocked"
    ticket["resolved_at"] = time.time()
    ticket["result_status"] = execution.get("status")
    approvals[wanted] = ticket
    _save(config_dir, data)
    response = {
        "ok": bool(execution.get("ok")),
        "status": ticket["status"],
        "approval": ticket,
        "execution": execution,
    }
    if not execution.get("ok"):
        response["error"] = execution.get("error")
    return response


__all__ = [
    "create_approval_request",
    "list_pending_approvals",
    "resolve_approval",
    "DEFAULT_TTL_SECONDS",
]
