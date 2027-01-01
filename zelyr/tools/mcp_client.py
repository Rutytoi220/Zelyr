"""Lightweight stdio MCP (Model Context Protocol) client bridge for Zelyr.

This is intentionally dependency-free: it speaks newline-delimited JSON-RPC 2.0
over a child process's stdin/stdout and exposes discovered tools through the
normal :class:`zelyr.tool_registry.ToolRegistry` surface.

Every bridged tool is marked ``is_external=True`` so the central
ExecutionPolicyEngine classifies it as ``EXTERNAL_ACTION`` and requires
confirmation unless an explicit trusted policy override allowlists it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shlex
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

logger = logging.getLogger("zelyr.tools.mcp_client")

# MCP protocol eras. The 2026-07-28 revision is stateless and discovered via
# `server/discover`; older servers still require `initialize` + initialization
# notification before tool calls.
LEGACY_PROTOCOL_VERSION = "2024-11-05"
STATELESS_PROTOCOL_VERSION = "2026-07-28"
PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"


def _protocol_meta(params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Return params with the stateless protocol ``_meta`` marker attached."""
    payload: Dict[str, Any] = dict(params or {})
    meta = dict(payload.get("_meta") or {})
    meta.setdefault(PROTOCOL_VERSION_META_KEY, STATELESS_PROTOCOL_VERSION)
    payload["_meta"] = meta
    return payload


def _looks_like_discovery_result(result: Any) -> bool:
    """Recognize a real ``server/discover`` payload vs. an empty fallback."""
    if not isinstance(result, Mapping):
        return False
    return any(
        key in result
        for key in (
            "protocolVersion",
            "protocolVersions",
            "serverInfo",
            "capabilities",
            "supportedVersions",
            "server",
        )
    )


def _safe_tool_fragment(value: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", str(value or "").strip()).strip("_")
    return cleaned or "tool"


def _normalize_server_spec(spec: Any) -> Tuple[List[str], List[str]]:
    """Return ``(command_argv, args)`` from a trusted MCP server config entry."""
    if isinstance(spec, str):
        return shlex.split(spec), []
    if isinstance(spec, (list, tuple)):
        return [str(x) for x in spec if str(x)], []
    if isinstance(spec, Mapping):
        command = spec.get("command") or spec.get("cmd") or ""
        args = spec.get("args") or []
        if isinstance(command, (list, tuple)):
            argv = [str(x) for x in command if str(x)]
            extra = [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])]
            return argv, extra
        cmd_argv = shlex.split(str(command)) if isinstance(command, str) else []
        extra = [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])]
        return cmd_argv, extra
    raise ValueError(f"Invalid MCP server config: {spec!r}")


MCP_PRESETS: Dict[str, Dict[str, Any]] = {
    "git": {
        "name": "git",
        "command": "uvx",
        "args": ["mcp-server-git"],
        "description": "Git repository inspection and operations via uvx.",
    },
    "fetch": {
        "name": "fetch",
        "command": "uvx",
        "args": ["mcp-server-fetch"],
        "description": "Fetch and convert web pages for the model via uvx.",
    },
    "filesystem": {
        "name": "filesystem",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "{workspace}"],
        "description": "Scoped filesystem access for the current workspace via npx.",
    },
    "spotless": {
        "name": "spotless",
        "command": "spotless",
        "args": ["serve-mcp"],
        "env": {
            "SPOTLESS_PLUGINS": "arms",
            "SPOTLESS_DRY_RUN": "1",
            "SPOTLESS_TIER": "4b",
        },
        "description": "Spotless desktop vision-action plugin (dry-run by default).",
    },
}


def list_mcp_presets() -> List[str]:
    """Return the curated MCP preset names."""
    return list(MCP_PRESETS.keys())


def resolve_mcp_preset(preset: Any, workspace: Optional[Any] = None) -> Dict[str, Any]:
    """Resolve a curated preset name into a concrete server config entry."""
    key = str(preset or "").strip().lower()
    if key not in MCP_PRESETS:
        raise KeyError(
            f"Unknown MCP preset '{preset}'. Available: {', '.join(MCP_PRESETS)}"
        )
    spec = MCP_PRESETS[key]
    root = str(workspace or Path.cwd()).strip() or str(Path.cwd())
    args = [str(a).replace("{workspace}", root) for a in spec.get("args") or []]
    entry: Dict[str, Any] = {
        "command": spec["command"],
        "args": args,
        "preset": key,
    }
    if isinstance(spec.get("env"), dict):
        entry["env"] = dict(spec["env"])
    return entry


def get_mcp_servers(config: Any) -> Dict[str, Any]:
    """Return the configured MCP server mapping from a config object/mapping."""
    if config is None:
        return {}
    servers = getattr(config, "mcp_servers", None)
    if servers is None and isinstance(config, Mapping):
        servers = config.get("mcp_servers") or config.get("mcpServers") or {}
    return dict(servers or {}) if isinstance(servers, Mapping) else {}


def set_mcp_servers(config: Any, servers: Mapping[str, Any]) -> None:
    """Assign the MCP server mapping on a config object/mapping."""
    payload = dict(servers or {})
    if config is None:
        return
    if isinstance(config, Mapping):
        config["mcp_servers"] = payload
    else:
        config.mcp_servers = payload


def save_config_secure(config: Any) -> Optional[Path]:
    """Persist config to ``config.json`` with owner-only permissions."""
    if config is None or not hasattr(config, "save"):
        return None
    config.save()
    path = getattr(config, "_config_source_path", None)
    return Path(path) if path else None


def add_mcp_preset(
    config: Any,
    preset: Any,
    *,
    workspace: Optional[Any] = None,
    server_name: Optional[str] = None,
    persist: bool = True,
) -> str:
    """Add a curated MCP preset to config and optionally persist it."""
    entry = resolve_mcp_preset(preset, workspace=workspace)
    name = str(server_name or entry.pop("preset", None) or preset).strip()
    servers = get_mcp_servers(config)
    stored = dict(entry)
    stored["preset"] = str(preset).strip().lower()
    servers[name] = stored
    set_mcp_servers(config, servers)
    if persist:
        save_config_secure(config)
    return name


_MCP_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _validate_mcp_server_name(name: Any) -> str:
    """Validate and return a safe MCP server name."""
    cleaned = str(name or "").strip()
    if not cleaned or not _MCP_SERVER_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            "Invalid MCP server name. Use 1-64 characters matching "
            "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$."
        )
    return cleaned


def _resolve_mcp_config_path(config_dir: Optional[Any] = None) -> Path:
    """Resolve `<config_dir>/config.json` safely."""
    if config_dir is not None:
        return Path(config_dir).expanduser() / "config.json"
    from zelyr.config import get_config_dir

    return Path(get_config_dir()).expanduser() / "config.json"


def _load_raw_config_json(cfg_path: Path) -> Dict[str, Any]:
    """Load `<config_dir>/config.json` without clobbering unrelated settings."""
    if not cfg_path.is_file():
        return {}
    raw_text = cfg_path.read_text(encoding="utf-8")
    if not raw_text.strip():
        return {}
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {cfg_path}, got {type(parsed).__name__}.")
    return dict(parsed)


def _write_raw_config_json(cfg_path: Path, data: Mapping[str, Any]) -> Path:
    """Atomically write `<config_dir>/config.json` with 0o700 dir and 0o600 file perms."""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cfg_path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(
        dir=str(cfg_path.parent),
        prefix=f".{cfg_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(data), fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, cfg_path)
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cfg_path


def upsert_mcp_server(
    name: str,
    command: str,
    args: Optional[List[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    config_dir: Optional[Any] = None,
) -> Path:
    """Create or update a stdio MCP server entry in `<config_dir>/config.json` (`0o600`)."""
    server_name = _validate_mcp_server_name(name)
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("MCP server command must be non-empty.")

    cfg_path = _resolve_mcp_config_path(config_dir=config_dir)
    data = _load_raw_config_json(cfg_path)
    if isinstance(data.get("mcp_servers"), Mapping):
        map_key = "mcp_servers"
    elif isinstance(data.get("mcpServers"), Mapping):
        map_key = "mcpServers"
    else:
        map_key = "mcp_servers"

    servers = dict(data.get(map_key) or {})
    entry: Dict[str, Any] = {
        "command": cmd,
        "args": [str(a) for a in (args or [])],
    }
    if env:
        clean_env = {str(k).strip(): str(v) for k, v in env.items() if str(k).strip()}
        if clean_env:
            entry["env"] = clean_env

    servers[server_name] = entry
    data[map_key] = servers
    return _write_raw_config_json(cfg_path, data)


def remove_mcp_server(
    config_or_name: Any = None,
    name: Any = None,
    *,
    persist: bool = True,
    config_dir: Optional[Any] = None,
) -> bool:
    """Remove a named MCP server from a config object or `<config_dir>/config.json` (`0o600`)."""
    # Legacy/object signature: `remove_mcp_server(cfg, name, persist=...)`
    if config_or_name is not None and not isinstance(config_or_name, (str, Path)):
        target = str(name or "").strip()
        servers = get_mcp_servers(config_or_name)
        if not target or target not in servers:
            return False
        del servers[target]
        set_mcp_servers(config_or_name, servers)
        if persist:
            save_config_secure(config_or_name)
        return True

    # File-backed signature: `remove_mcp_server(name, config_dir=...)`
    raw_target = config_or_name if config_or_name is not None else name
    target = _validate_mcp_server_name(raw_target)
    resolved_dir = config_dir
    if resolved_dir is None and config_or_name is not None and name is not None:
        resolved_dir = name

    cfg_path = _resolve_mcp_config_path(config_dir=resolved_dir)
    if not cfg_path.is_file():
        return False

    data = _load_raw_config_json(cfg_path)
    removed = False
    for key in ("mcp_servers", "mcpServers"):
        section = data.get(key)
        if isinstance(section, dict) and target in section:
            updated = dict(section)
            del updated[target]
            data[key] = updated
            removed = True

    if not removed:
        return False
    _write_raw_config_json(cfg_path, data)
    return True


@dataclass
class MCPToolInfo:
    """Discovered MCP tool metadata."""

    server: str
    name: str
    description: str = ""
    input_schema: Dict[str, Any] | None = None


class MCPStdioClient:
    """Async JSON-RPC 2.0 client for one stdio MCP server process."""

    def __init__(self, name: str, command: Any, args: Optional[Iterable[Any]] = None):
        self.name = str(name or "mcp")
        argv, extra_args = _normalize_server_spec(command)
        self.command = argv
        self.args = [str(a) for a in extra_args] + [str(a) for a in (args or [])]
        self.process: Optional[asyncio.subprocess.Process] = None
        self._request_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._read_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._running = False
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}
        self.protocol_version: str = LEGACY_PROTOCOL_VERSION
        self.stateless: bool = False

    @property
    def argv(self) -> List[str]:
        return [*self.command, *self.args]

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    async def connect(self, *, timeout: float = 10.0) -> bool:
        if not self.command:
            logger.error("[%s] Empty MCP command", self.name)
            return False
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._running = True
            self._read_task = asyncio.create_task(self._read_loop())
            self._stderr_task = asyncio.create_task(self._drain_stderr())

            # Preferred: stateless 2026-07-28 discovery. Servers that do not
            # implement `server/discover` return an error or an unrecognized
            # payload, so we fall back to the legacy handshake below.
            discover = await self.request(
                "server/discover",
                _protocol_meta({"capabilities": {}, "clientInfo": {"name": "zelyr", "version": "11.5"}}),
                timeout=timeout,
            )
            discover_result = discover.get("result") if isinstance(discover, Mapping) else None
            if "error" not in discover and _looks_like_discovery_result(discover_result):
                result = dict(discover_result or {})
                self.stateless = True
                self.protocol_version = str(
                    result.get("protocolVersion") or STATELESS_PROTOCOL_VERSION
                )
                self.server_info = dict(
                    result.get("serverInfo") or result.get("server") or {}
                )
                self.capabilities = dict(result.get("capabilities") or {})
                logger.info(
                    "[%s] MCP server discovered (stateless %s)",
                    self.name,
                    self.protocol_version,
                )
                return True

            # Legacy stateful handshake.
            init = await self.request(
                "initialize",
                {
                    "protocolVersion": LEGACY_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "zelyr", "version": "11.5"},
                },
                timeout=timeout,
            )
            if "error" in init:
                logger.error("[%s] MCP initialize failed: %s", self.name, init["error"])
                await self.close()
                return False
            result = init.get("result", {}) if isinstance(init.get("result"), dict) else {}
            self.stateless = False
            self.protocol_version = str(result.get("protocolVersion") or LEGACY_PROTOCOL_VERSION)
            self.server_info = dict(result.get("serverInfo") or {})
            self.capabilities = dict(result.get("capabilities") or {})
            await self.notify("notifications/initialized", {})
            logger.info("[%s] MCP server initialized (legacy %s)", self.name, self.protocol_version)
            return True
        except Exception as exc:
            logger.error("[%s] Failed to connect MCP server: %s", self.name, exc)
            await self.close()
            return False

    async def _drain_stderr(self) -> None:
        if self.process is None or self.process.stderr is None:
            return
        try:
            while self._running:
                line = await self.process.stderr.readline()
                if not line:
                    return
                logger.debug("[%s] stderr: %s", self.name, line.decode("utf-8", "replace").rstrip())
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _read_loop(self) -> None:
        if self.process is None or self.process.stdout is None:
            return
        try:
            while self._running:
                line = await self.process.stdout.readline()
                if not line:
                    break
                try:
                    payload = json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
                req_id = payload.get("id")
                if req_id is not None:
                    fut = self._pending.pop(int(req_id), None)
                    if fut is not None and not fut.done():
                        fut.set_result(payload)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("[%s] read loop ended: %s", self.name, exc)
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("MCP server disconnected"))
            self._pending.clear()

    async def _send(self, payload: Dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None or not self._running:
            raise RuntimeError("MCP process not running")
        raw = json.dumps(payload, ensure_ascii=False) + "\n"
        async with self._lock:
            self.process.stdin.write(raw.encode("utf-8"))
            await self.process.stdin.drain()

    async def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        if not self._running:
            return {"error": {"message": "MCP process not running"}}
        req_id = self._next_id()
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            return {"error": {"message": f"Timeout waiting for MCP method {method}"}}
        except Exception as exc:
            self._pending.pop(req_id, None)
            return {"error": {"message": str(exc)}}

    async def list_tools(self) -> List[Dict[str, Any]]:
        params = _protocol_meta() if self.stateless else {}
        response = await self.request("tools/list", params)
        if "error" in response:
            logger.error("[%s] tools/list failed: %s", self.name, response["error"])
            return []
        result = response.get("result", {})
        tools = result.get("tools", []) if isinstance(result, dict) else []
        return [dict(t) for t in tools if isinstance(t, dict)]

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None, *, timeout: float = 30.0) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "name": str(name),
            "arguments": dict(arguments or {}),
        }
        if self.stateless:
            params = _protocol_meta(params)
        response = await self.request(
            "tools/call",
            params,
            timeout=timeout,
        )
        if "error" in response:
            return {"success": False, "error": str((response.get("error") or {}).get("message") or response["error"])}
        result = response.get("result", {})
        if not isinstance(result, dict):
            return {"success": False, "error": "Malformed MCP tools/call result"}
        content = result.get("content") or []
        text_parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_parts.append(str(item.get("text") or ""))
        text = "\n".join(text_parts)
        if bool(result.get("isError")):
            return {"success": False, "error": text or "MCP tool returned an error"}
        return {"success": True, "output": text, "metadata": {"server": self.name, "tool": name}}

    async def close(self) -> None:
        self._running = False
        for task in (self._read_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._read_task = None
        self._stderr_task = None
        if self.process is not None:
            try:
                if self.process.returncode is None:
                    self.process.terminate()
                    try:
                        await asyncio.wait_for(self.process.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        self.process.kill()
            except ProcessLookupError:
                pass
            except Exception:
                pass
            self.process = None


class MCPBridgedTool(BaseTool):
    """External MCP tool exposed through the normal Zelyr ToolRegistry."""

    def __init__(self, server_name: str, client: MCPStdioClient, tool_def: Mapping[str, Any]):
        raw_name = str(tool_def.get("name") or "").strip()
        safe_name = _safe_tool_fragment(raw_name)
        tool_id = f"mcp_{_safe_tool_fragment(server_name)}_{safe_name}"
        description = str(tool_def.get("description") or f"MCP tool {raw_name} from {server_name}").strip()
        super().__init__(
            tool_id=tool_id,
            name=tool_id,
            description=f"[MCP:{server_name}] {description}",
            tier=2,
            is_core=False,
            requires_bridge=True,
            token_cost=max(50, min(250, len(description) // 4 + 50)),
        )
        self.is_external = True
        self.source_id = f"mcp:{server_name}"
        self.source_type = "mcp_stdio"
        self.external_tool_name = raw_name
        self.source_endpoint = " ".join(client.argv)
        self.required_ring = 1
        self._server_name = server_name
        self._client = client
        self._mcp_tool_name = raw_name
        self._preserved_input_schema = (
            dict(tool_def.get("inputSchema") or {})
            if isinstance(tool_def.get("inputSchema"), Mapping)
            else {"type": "object", "properties": {}}
        )
        props = self._preserved_input_schema.get("properties") if isinstance(self._preserved_input_schema, Mapping) else {}
        required = self._preserved_input_schema.get("required") if isinstance(self._preserved_input_schema, Mapping) else []
        if isinstance(props, Mapping):
            required_set = set(required or ())
            for key, prop in props.items():
                if not isinstance(prop, Mapping):
                    continue
                self.parameters.append(
                    ToolParameter(
                        str(key),
                        str(prop.get("type") or "string"),
                        str(prop.get("description") or ""),
                        required=str(key) in required_set,
                        default=prop.get("default"),
                        enum=prop.get("enum"),
                    )
                )

    @property
    def schema(self) -> Dict[str, Any]:
        return dict(self._preserved_input_schema or {"type": "object", "properties": {}})

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        args = dict(params or {})
        args.update(kwargs)
        try:
            response = await self._client.call_tool(self._mcp_tool_name, args, timeout=30.0)
            if not response.get("success"):
                return ToolResult(
                    False,
                    error=str(response.get("error") or "MCP tool call failed"),
                    error_type="MCP_TOOL_ERROR",
                )
            return ToolResult(True, output=response.get("output", ""), metadata=response.get("metadata") or {})
        except asyncio.TimeoutError:
            return ToolResult(False, error=f"MCP tool {self.tool_id} timed out", error_type="MCP_TIMEOUT")
        except Exception as exc:
            return ToolResult(False, error=str(exc), error_type="MCP_TOOL_ERROR")


def _run_coroutine_sync(coro: Any) -> Any:
    """Run a coroutine to completion even if called from a live event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


async def _probe_mcp_server(name: str, spec: Any, timeout: float) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "name": name,
        "command": "",
        "ok": False,
        "protocol_version": "",
        "stateless": False,
        "is_external": True,
        "tools": [],
        "error": "",
    }
    try:
        command = spec
        extra_args: List[str] = []
        if isinstance(spec, Mapping):
            command = spec.get("command") or spec.get("cmd") or ""
            extra_args = [str(a) for a in (spec.get("args") or [])]
        client = MCPStdioClient(name, command, extra_args)
    except Exception as exc:
        result["error"] = f"invalid config: {exc}"
        return result
    result["command"] = " ".join(client.argv)
    try:
        connected = await asyncio.wait_for(client.connect(timeout=timeout), timeout=timeout + 1.0)
        result["protocol_version"] = client.protocol_version
        result["stateless"] = bool(client.stateless)
        if not connected:
            result["error"] = "handshake failed"
            return result
        tools = await asyncio.wait_for(client.list_tools(), timeout=timeout)
        result["tools"] = [str(t.get("name")) for t in tools if isinstance(t, Mapping) and t.get("name")]
        result["ok"] = True
    except asyncio.TimeoutError:
        result["error"] = f"timed out after {timeout}s"
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        try:
            await client.close()
        except Exception:
            pass
    return result


def probe_mcp_servers(
    config: Any = None,
    server_name: Optional[Any] = None,
    timeout: float = 5.0,
) -> List[Dict[str, Any]]:
    """Spawn configured stdio MCP servers and list their discovered tools.

    Supports stateless ``2026-07-28`` ``server/discover`` servers and legacy
    ``initialize`` handshakes.  Spawn/handshake/timeout failures are reported
    per server instead of raising.
    """
    from zelyr.config import get_config

    cfg = config if config is not None else get_config()
    servers = get_mcp_servers(cfg)
    if server_name is not None:
        needle = str(server_name).strip().lower()
        servers = {
            str(name): spec
            for name, spec in servers.items()
            if needle and str(name).lower().startswith(needle)
        }
        if not servers:
            return [
                {
                    "name": str(server_name),
                    "command": "",
                    "ok": False,
                    "protocol_version": "",
                    "stateless": False,
                    "is_external": True,
                    "tools": [],
                    "error": "No configured MCP server matched.",
                }
            ]
    results: List[Dict[str, Any]] = []
    for name, spec in servers.items():
        results.append(_run_coroutine_sync(_probe_mcp_server(str(name), spec, max(0.5, float(timeout)))))
    return results


class MCPStdioBridge:
    """Start configured stdio MCP servers and register their tools."""

    def __init__(self, config: Any = None, tool_registry: Any = None, *, event_bus: Any = None):
        self.config = config
        self.registry = tool_registry
        self.event_bus = event_bus
        self.clients: Dict[str, MCPStdioClient] = {}
        self.bridged_tools: Dict[str, List[str]] = {}

    def _server_configs(self) -> Dict[str, Any]:
        cfg = self.config
        if cfg is None:
            return {}
        servers = getattr(cfg, "mcp_servers", None)
        if servers is None and isinstance(cfg, Mapping):
            servers = cfg.get("mcp_servers") or cfg.get("mcpServers") or {}
        return dict(servers or {}) if isinstance(servers, Mapping) else {}

    async def start_all(self) -> List[str]:
        registered: List[str] = []
        for name, spec in self._server_configs().items():
            try:
                registered.extend(await self.start_server(str(name), spec))
            except Exception as exc:
                logger.error("[mcp:%s] failed to start: %s", name, exc)
        return registered

    async def start_server(self, name: str, spec: Any) -> List[str]:
        if name in self.clients:
            return list(self.bridged_tools.get(name, ()))
        try:
            command = spec
            extra_args: List[str] = []
            if isinstance(spec, Mapping):
                command = spec.get("command") or spec.get("cmd") or ""
                extra_args = [str(a) for a in (spec.get("args") or [])]
            client = MCPStdioClient(name, command, extra_args)
        except Exception as exc:
            logger.error("[mcp:%s] invalid config: %s", name, exc)
            return []
        if not await client.connect():
            return []
        self.clients[name] = client
        self.bridged_tools[name] = []
        try:
            tools = await client.list_tools()
        except Exception as exc:
            logger.error("[mcp:%s] tools/list failed: %s", name, exc)
            tools = []
        for tool_def in tools:
            bridged = MCPBridgedTool(name, client, tool_def)
            if self.registry is not None and hasattr(self.registry, "register_tool"):
                try:
                    self.registry.register_tool(bridged.tool_id, bridged)
                except Exception as exc:
                    logger.debug("[mcp:%s] could not register %s: %s", name, bridged.tool_id, exc)
                    continue
            self.bridged_tools[name].append(bridged.tool_id)
        return list(self.bridged_tools.get(name, ()))

    async def stop_all(self) -> None:
        for name, client in list(self.clients.items()):
            try:
                await client.close()
            except Exception:
                pass
            for tool_id in self.bridged_tools.get(name, ()):
                try:
                    if self.registry is not None and hasattr(self.registry, "unregister_tool"):
                        self.registry.unregister_tool(tool_id)
                except Exception:
                    pass
        self.clients.clear()
        self.bridged_tools.clear()

    async def close(self) -> None:
        await self.stop_all()

    def get_status(self) -> Dict[str, Any]:
        servers = []
        for name, client in self.clients.items():
            servers.append(
                {
                    "name": name,
                    "transport": "stdio",
                    "command": list(client.argv),
                    "protocol": client.protocol_version,
                    "stateless": client.stateless,
                    "tools_count": len(self.bridged_tools.get(name, ())),
                }
            )
        return {
            "connected_servers": servers,
            "bridged_tools_count": sum(len(v) for v in self.bridged_tools.values()),
        }


# Friendly aliases for integrations that use slightly different names.
StdioMCPClient = MCPStdioClient
MCPClient = MCPStdioClient
MCPClientBridge = MCPStdioBridge
MCPBridge = MCPStdioBridge
McpStdioBridge = MCPStdioBridge


async def start_mcp_servers(config: Any = None, tool_registry: Any = None, *, event_bus: Any = None) -> MCPStdioBridge:
    """Convenience entry point used by CLI/TUI startup paths."""
    bridge = MCPStdioBridge(config=config, tool_registry=tool_registry, event_bus=event_bus)
    await bridge.start_all()
    return bridge


__all__ = [
    "MCP_PRESETS",
    "LEGACY_PROTOCOL_VERSION",
    "STATELESS_PROTOCOL_VERSION",
    "list_mcp_presets",
    "resolve_mcp_preset",
    "get_mcp_servers",
    "set_mcp_servers",
    "save_config_secure",
    "add_mcp_preset",
    "upsert_mcp_server",
    "remove_mcp_server",
    "MCPToolInfo",
    "MCPStdioClient",
    "StdioMCPClient",
    "MCPClient",
    "MCPBridgedTool",
    "probe_mcp_servers",
    "MCPStdioBridge",
    "MCPClientBridge",
    "MCPBridge",
    "McpStdioBridge",
    "start_mcp_servers",
]
