"""Background Dev Server Manager Tool for Zelyr.

Provides deterministic, workspace-scoped lifecycle management for local
development servers. A server is launched in its own process group so the
entire tree can be terminated cleanly, logs are captured to a bounded file,
and readiness can be verified via a TCP port probe or an HTTP health URL.

Actions:
- ``start``: launch a command inside the workspace and optionally wait for a
  port or health URL to become ready.
- ``status``: report whether a tracked server is still running and reachable.
- ``logs``: return a bounded stdout/stderr tail for diagnosis.
- ``stop`` / ``stop_all``: gracefully terminate the process group and clean up
  tracking/log state (SIGTERM then SIGKILL fallback).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

DEV_SERVER_LOG_ROOT = Path(tempfile.gettempdir()) / "zelyr_dev_servers"
DEFAULT_HOST = "127.0.0.1"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1", ""}
DEFAULT_READY_TIMEOUT = 15.0
DEFAULT_MAX_LOG_CHARS = 3000
HARD_MAX_LOG_CHARS = 20000
HARD_READY_TIMEOUT = 120.0
TERMINATE_GRACE_SECONDS = 5.0

_SERVERS: Dict[str, "ManagedServer"] = {}
_SERVERS_LOCK = threading.RLock()


@dataclass
class ManagedServer:
    """In-process bookkeeping for one launched development server."""

    server_id: str
    pid: int
    command: str
    cwd: str
    host: str
    port: Optional[int]
    health_url: Optional[str]
    log_path: str
    log_dir: str
    started_at: float = field(default_factory=time.time)
    status: str = "starting"
    process: Optional[subprocess.Popen] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe descriptor without the live process handle."""
        return {
            "server_id": self.server_id,
            "pid": self.pid,
            "command": self.command,
            "cwd": self.cwd,
            "host": self.host,
            "port": self.port,
            "health_url": self.health_url,
            "log_path": self.log_path,
            "started_at": self.started_at,
            "status": self.status,
        }


def _parse_port(value: Any) -> Optional[int]:
    """Coerce an optional port value into a valid TCP port, else None."""
    if value is None or value == "":
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def _port_in_command(command: str) -> Optional[int]:
    """Best-effort extraction of an explicit --port / PORT= style value."""
    if not command:
        return None
    patterns = (
        r"(?:--port|-p)\s*[= ]\s*(\d{2,5})",
        r"\bPORT\s*=\s*(\d{2,5})\b",
    )
    for pat in patterns:
        m = re.search(pat, command)
        if m:
            port = _parse_port(m.group(1))
            if port is not None:
                return port
    return None


def _is_loopback(host: str) -> bool:
    """Return True when *host* resolves to a loopback-only bind address."""
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def _resolve_workspace_root(explicit: Optional[str]) -> Path:
    """Resolve the authorized workspace root from argument or environment."""
    raw = (explicit or os.environ.get("ZELYR_WORKSPACE_ROOT") or os.getcwd()).strip()
    return Path(raw).expanduser().resolve(strict=False)


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except Exception:
        return False


def _read_tail(log_path: str, max_chars: int) -> tuple[str, bool]:
    """Read the bounded tail of a log file, returning (text, truncated)."""
    try:
        data = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return "", False
    if max_chars > 0 and len(data) > max_chars:
        return data[-max_chars:], True
    return data, False


def _port_open(host: str, port: Optional[int], timeout: float = 0.5) -> bool:
    """Return True when a TCP connection can be established to host:port."""
    if not port:
        return False
    probe_host = host if _is_loopback(host) and host else "127.0.0.1"
    try:
        with socket.create_connection((probe_host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _http_ready(url: Optional[str], timeout: float = 1.0) -> bool:
    """Return True when the health URL returns a non-5xx HTTP response."""
    if not url:
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ZelyrDevServer/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback health check
            return 200 <= int(getattr(resp, "status", 200)) < 500
    except urllib.error.HTTPError as exc:
        return int(getattr(exc, "code", 500)) < 500
    except Exception:
        return False


def _process_alive(process: Optional[subprocess.Popen], pid: Optional[int]) -> bool:
    """Return True when the tracked process is still alive."""
    if process is not None:
        try:
            return process.poll() is None
        except Exception:
            return False
    if pid:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    return False


def _terminate_server(server: ManagedServer) -> Dict[str, Any]:
    """Terminate a server's process group with SIGTERM -> SIGKILL fallback."""
    proc = server.process
    pid = server.pid
    terminated = False
    forced = False
    if proc is not None or pid:
        try:
            target_pgid = os.getpgid(pid) if pid else None
        except Exception:
            target_pgid = None
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not _process_alive(proc, pid):
                break
            try:
                if target_pgid:
                    os.killpg(target_pgid, sig)
                elif pid:
                    os.kill(pid, sig)
            except ProcessLookupError:
                break
            except Exception:
                try:
                    if proc is not None:
                        proc.terminate() if sig == signal.SIGTERM else proc.kill()
                except Exception:
                    pass
            deadline = time.monotonic() + (TERMINATE_GRACE_SECONDS if sig == signal.SIGTERM else 1.0)
            while time.monotonic() < deadline:
                if not _process_alive(proc, pid):
                    break
                time.sleep(0.05)
            if not _process_alive(proc, pid):
                terminated = True
                forced = sig == signal.SIGKILL
                break
            if sig == signal.SIGTERM:
                terminated = True
        try:
            if proc is not None:
                proc.wait(timeout=1.0)
        except Exception:
            pass
    shutil.rmtree(server.log_dir, ignore_errors=True)
    server.status = "stopped"
    return {
        "server_id": server.server_id,
        "pid": pid,
        "terminated": terminated,
        "forced_kill": forced,
        "status": "stopped",
    }


class ManageDevServerTool(BaseTool):
    """Workspace-scoped lifecycle manager for local development servers."""

    REQUIRED_RING: int = 0

    def __init__(self) -> None:
        super().__init__(
            tool_id="manage_dev_server",
            name="manage_dev_server",
            description=(
                "Tier 1 Background Dev Server Lifecycle: Start, inspect, read logs from, and stop "
                "workspace-scoped local development servers on loopback (127.0.0.1). "
                "Actions: 'start' (launch a command with optional port/health_url readiness wait), "
                "'status' (running + reachability), 'logs' (bounded stdout/stderr tail), "
                "'stop' (terminate one server group), 'stop_all' (terminate every tracked server)."
            ),
            tier=1,
            is_core=False,
            requires_bridge=False,
            requires_window=False,
            token_cost=180,
        )
        self.parameters = [
            ToolParameter(
                name="action",
                type="string",
                description="Lifecycle action: 'start', 'status', 'logs', 'stop', or 'stop_all'.",
                required=True,
            ),
            ToolParameter(
                name="server_id",
                type="string",
                description="Server identifier returned by 'start' (required for status/logs/stop).",
                required=False,
                default="",
            ),
            ToolParameter(
                name="command",
                type="string",
                description="Shell command to launch for action='start' (e.g. 'python3 app.py').",
                required=False,
                default="",
            ),
            ToolParameter(
                name="cwd",
                type="string",
                description="Working directory inside the workspace (default: workspace root).",
                required=False,
                default="",
            ),
            ToolParameter(
                name="workspace_root",
                type="string",
                description="Authorized workspace root used to confine cwd (defaults to ZELYR_WORKSPACE_ROOT or cwd).",
                required=False,
                default="",
            ),
            ToolParameter(
                name="port",
                type="integer",
                description="Port the server should listen on; used for readiness probing.",
                required=False,
                default=None,
            ),
            ToolParameter(
                name="host",
                type="string",
                description="Bind host for readiness probing. Loopback (127.0.0.1/localhost) is allowed by default.",
                required=False,
                default=DEFAULT_HOST,
            ),
            ToolParameter(
                name="health_url",
                type="string",
                description="Optional http(s) URL probed until it responds (e.g. http://127.0.0.1:8000/health).",
                required=False,
                default="",
            ),
            ToolParameter(
                name="ready_timeout_s",
                type="number",
                description=f"Seconds to wait for readiness after launch (default {DEFAULT_READY_TIMEOUT:g}, max {HARD_READY_TIMEOUT:g}).",
                required=False,
                default=DEFAULT_READY_TIMEOUT,
            ),
            ToolParameter(
                name="max_chars",
                type="integer",
                description=f"Maximum log tail characters for action='logs' (default {DEFAULT_MAX_LOG_CHARS}, max {HARD_MAX_LOG_CHARS}).",
                required=False,
                default=DEFAULT_MAX_LOG_CHARS,
            ),
        ]

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        """Dispatch a dev-server lifecycle action."""
        merged: Dict[str, Any] = {}
        if isinstance(params, dict):
            merged.update(params)
        merged.update(kwargs)
        action = str(merged.get("action") or "").strip().lower()

        if action == "start":
            return self._start(merged)
        if action == "status":
            return self._status(merged)
        if action == "logs":
            return self._logs(merged)
        if action == "stop":
            return self._stop(merged)
        if action == "stop_all":
            return self._stop_all()
        return ToolResult(
            success=False,
            error=f"Unknown dev server action '{action}'. Supported: start, status, logs, stop, stop_all.",
            error_type="INVALID_ARGUMENTS",
            allowed_actions=["start", "status", "logs", "stop", "stop_all"],
        )

    # ── start ────────────────────────────────────────────────────────────────
    def _start(self, args: Dict[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult(
                success=False,
                error="'command' is required for action='start'.",
                error_type="INVALID_ARGUMENTS",
            )

        ws_root = _resolve_workspace_root(args.get("workspace_root"))
        raw_cwd = str(args.get("cwd") or "").strip()
        cwd_path = Path(raw_cwd).expanduser().resolve(strict=False) if raw_cwd else ws_root
        if not cwd_path.is_dir():
            return ToolResult(
                success=False,
                error=f"Working directory does not exist: {cwd_path}",
                error_type="PATH_NOT_FOUND",
            )
        if not _within(cwd_path, ws_root):
            return ToolResult(
                success=False,
                error=f"Working directory '{cwd_path}' escapes workspace root '{ws_root}'.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Launch dev servers only from inside the authorized workspace root.",
            )

        host = str(args.get("host") or DEFAULT_HOST).strip() or DEFAULT_HOST
        port = _parse_port(args.get("port")) or _port_in_command(command)
        health_url = str(args.get("health_url") or "").strip() or None
        if health_url and port is None:
            parsed = urllib.parse.urlparse(health_url)
            port = _parse_port(parsed.port)

        try:
            ready_timeout = float(args.get("ready_timeout_s") or DEFAULT_READY_TIMEOUT)
        except (TypeError, ValueError):
            ready_timeout = DEFAULT_READY_TIMEOUT
        ready_timeout = max(0.0, min(ready_timeout, HARD_READY_TIMEOUT))

        server_id = f"srv_{uuid.uuid4().hex[:12]}"
        log_dir = DEV_SERVER_LOG_ROOT / server_id
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "server.log"

        env = dict(os.environ)
        env.setdefault("PYTHONUNBUFFERED", "1")
        try:
            log_handle = open(log_path, "w", encoding="utf-8", errors="replace")
        except Exception as exc:
            shutil.rmtree(log_dir, ignore_errors=True)
            return ToolResult(
                success=False,
                error=f"Failed to open server log file: {exc}",
                error_type="SERVER_START_FAILED",
            )

        popen_kwargs: Dict[str, Any] = {
            "shell": True,
            "cwd": str(cwd_path),
            "start_new_session": True,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "env": env,
        }
        if hasattr(os, "setsid"):
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(command, **popen_kwargs)
        except Exception as exc:
            log_handle.close()
            shutil.rmtree(log_dir, ignore_errors=True)
            return ToolResult(
                success=False,
                error=f"Failed to launch dev server: {exc}",
                error_type="SERVER_START_FAILED",
                output={"server_id": server_id, "command": command, "cwd": str(cwd_path)},
            )
        finally:
            try:
                log_handle.close()
            except Exception:
                pass

        server = ManagedServer(
            server_id=server_id,
            pid=int(proc.pid),
            command=command,
            cwd=str(cwd_path),
            host=host,
            port=port,
            health_url=health_url,
            log_path=str(log_path),
            log_dir=str(log_dir),
            process=proc,
        )
        with _SERVERS_LOCK:
            _SERVERS[server_id] = server

        ready = False
        exited_early = False
        deadline = time.monotonic() + ready_timeout
        while True:
            if proc.poll() is not None:
                exited_early = True
                break
            if health_url and _http_ready(health_url):
                ready = True
                break
            if port is not None and _port_open(host, port):
                ready = True
                break
            if ready_timeout <= 0 or time.monotonic() >= deadline:
                break
            time.sleep(0.1)

        if exited_early:
            exit_code = proc.returncode
            tail, _ = _read_tail(str(log_path), DEFAULT_MAX_LOG_CHARS)
            with _SERVERS_LOCK:
                _SERVERS.pop(server_id, None)
            shutil.rmtree(log_dir, ignore_errors=True)
            return ToolResult(
                success=False,
                error=(
                    f"SERVER_START_FAILED: dev server '{command}' exited early with code {exit_code}. "
                    f"stderr tail:\n{tail or '(no output captured)'}"
                ),
                error_type="SERVER_START_FAILED",
                output={
                    "server_id": server_id,
                    "pid": int(proc.pid),
                    "exit_code": exit_code,
                    "command": command,
                    "cwd": str(cwd_path),
                    "stderr_tail": tail,
                },
                remedy_hint="Read the stderr tail, fix the command or application error, and retry start.",
            )

        initial_tail, truncated = _read_tail(str(log_path), DEFAULT_MAX_LOG_CHARS)
        if ready:
            server.status = "running"
            status_label = "running"
        else:
            server.status = "running_not_ready"
            status_label = "running_not_ready"
            if ready_timeout > 0 and (port is not None or health_url):
                # Server is still alive; surface a clear non-fatal readiness warning.
                return ToolResult(
                    success=True,
                    output={
                        "server_id": server_id,
                        "pid": int(proc.pid),
                        "port": port,
                        "host": host,
                        "status": status_label,
                        "ready": False,
                        "command": command,
                        "cwd": str(cwd_path),
                        "initial_output": initial_tail,
                        "logs_truncated": truncated,
                        "warning": (
                            f"Server process is running but readiness was not confirmed within "
                            f"{ready_timeout:g}s. Use action='logs' or action='status' to diagnose."
                        ),
                    },
                    metadata={"ready": False},
                )

        return ToolResult(
            success=True,
            output={
                "server_id": server_id,
                "pid": int(proc.pid),
                "port": port,
                "host": host,
                "status": status_label,
                "ready": ready,
                "command": command,
                "cwd": str(cwd_path),
                "health_url": health_url,
                "initial_output": initial_tail,
                "logs_truncated": truncated,
            },
            metadata={"ready": ready},
        )

    # ── status ───────────────────────────────────────────────────────────────
    def _status(self, args: Dict[str, Any]) -> ToolResult:
        server = self._lookup(args)
        if isinstance(server, ToolResult):
            return server
        alive = _process_alive(server.process, server.pid)
        port_ok = _port_open(server.host, server.port) if server.port else None
        health_ok = _http_ready(server.health_url) if server.health_url else None
        if not alive:
            server.status = "exited"
        elif health_ok is True or port_ok is True or (port_ok is None and health_ok is None):
            server.status = "running"
        else:
            server.status = "running_not_ready"
        return ToolResult(
            success=True,
            output={
                **server.to_dict(),
                "process_alive": alive,
                "port_listening": port_ok,
                "health_ok": health_ok,
            },
        )

    # ── logs ─────────────────────────────────────────────────────────────────
    def _logs(self, args: Dict[str, Any]) -> ToolResult:
        server = self._lookup(args)
        if isinstance(server, ToolResult):
            return server
        try:
            max_chars = int(args.get("max_chars") or DEFAULT_MAX_LOG_CHARS)
        except (TypeError, ValueError):
            max_chars = DEFAULT_MAX_LOG_CHARS
        max_chars = max(200, min(max_chars, HARD_MAX_LOG_CHARS))
        tail, truncated = _read_tail(server.log_path, max_chars)
        return ToolResult(
            success=True,
            output={
                "server_id": server.server_id,
                "log_path": server.log_path,
                "tail": tail,
                "truncated": truncated,
                "max_chars": max_chars,
            },
        )

    # ── stop ─────────────────────────────────────────────────────────────────
    def _stop(self, args: Dict[str, Any]) -> ToolResult:
        server = self._lookup(args)
        if isinstance(server, ToolResult):
            return server
        with _SERVERS_LOCK:
            _SERVERS.pop(server.server_id, None)
        result = _terminate_server(server)
        return ToolResult(success=True, output=result)

    def _stop_all(self) -> ToolResult:
        with _SERVERS_LOCK:
            servers = list(_SERVERS.values())
            _SERVERS.clear()
        results = [_terminate_server(s) for s in servers]
        return ToolResult(
            success=True,
            output={"stopped_count": len(results), "servers": results},
        )

    def _lookup(self, args: Dict[str, Any]) -> Any:
        server_id = str(args.get("server_id") or "").strip()
        if not server_id:
            with _SERVERS_LOCK:
                tracked = list(_SERVERS.keys())
            return ToolResult(
                success=False,
                error="'server_id' is required for this action.",
                error_type="INVALID_ARGUMENTS",
                output={"tracked_server_ids": tracked},
            )
        with _SERVERS_LOCK:
            server = _SERVERS.get(server_id)
            tracked = list(_SERVERS.keys())
        if server is None:
            return ToolResult(
                success=False,
                error=f"No tracked dev server with id '{server_id}'.",
                error_type="SERVER_NOT_FOUND",
                output={"tracked_server_ids": tracked},
            )
        return server
