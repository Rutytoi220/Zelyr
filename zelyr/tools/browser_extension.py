"""Zelyr Browser Extension Local WebSocket Automation Bridge.

Provides zero-friction local browser automation via a WebSocket daemon on ws://127.0.0.1:41144.
Compatible with Zen Browser (Firefox/Gecko) and Chromium browsers running the Zelyr WebExtension.
"""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import time
import uuid
from typing import Any, Deque, Dict, Iterable, List, Optional, Set, Tuple

import websockets
try:
    from websockets.asyncio.server import Server as WebSocketServer, serve as ws_serve
except ImportError:
    from websockets.server import WebSocketServer, serve as ws_serve  # type: ignore[no-redef]

logger = logging.getLogger("zelyr.browser_bridge")

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 41144
MAX_WS_MESSAGE_BYTES = 1024 * 1024  # 1 MiB strict frame cap
AUTH_HANDSHAKE_TIMEOUT_SECONDS = 3.0
MAX_COMPLETED_WS_IDS = 512

_CHROME_EXT_ORIGIN_RE = re.compile(r"^chrome-extension://([a-p]{32})/?$")
_MOZ_EXT_ORIGIN_RE = re.compile(r"^moz-extension://([0-9a-f-]{36})/?$", re.IGNORECASE)


def default_bridge_token_path() -> Path:
    """Return user-private path for the fallback WebSocket bridge shared secret."""
    override = os.environ.get("ZELYR_BROWSER_WS_TOKEN_FILE", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(os.path.expanduser(data_home)) if data_home else Path.home() / ".local" / "share"
    return base / "zelyr" / "browser_ws.token"


def get_or_create_bridge_token(token_path: Optional[Path] = None) -> str:
    """Load or atomically create a 0600 per-installation shared secret for the WS bridge."""
    env_token = os.environ.get("ZELYR_BROWSER_WS_TOKEN", "").strip()
    if env_token:
        if len(env_token) < 16:
            raise ValueError("ZELYR_BROWSER_WS_TOKEN must be at least 16 characters.")
        return env_token

    path = Path(token_path) if token_path is not None else default_bridge_token_path()
    try:
        st_parent = os.lstat(path.parent)
        if stat.S_ISLNK(st_parent.st_mode):
            raise PermissionError(f"Refusing to follow symlink for WS token directory: {path.parent}")
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(path), flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(path, 0o600)
            return token
        except FileExistsError:
            st = os.lstat(path)

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"WS bridge token path must be a regular non-symlink file: {path}")
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise PermissionError(f"WS bridge token file has insecure permissions ({oct(stat.S_IMODE(st.st_mode))}): {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"WS bridge token file is not owned by current user: {path}")

    existing = path.read_text(encoding="utf-8").strip()
    if len(existing) < 16:
        raise ValueError(f"WS bridge token file contains a weak/short secret: {path}")
    return existing


def _extract_ws_headers(websocket: Any) -> Dict[str, str]:
    """Extract lowercase HTTP upgrade headers across websockets v11–v15 APIs."""
    headers_obj = None
    req = getattr(websocket, "request", None)
    if req is not None:
        headers_obj = getattr(req, "headers", None)
    if headers_obj is None:
        headers_obj = getattr(websocket, "request_headers", None)
    if headers_obj is None:
        return {}
    try:
        return {str(k).lower(): str(v) for k, v in headers_obj.items()}
    except Exception:
        return {}


def _is_allowed_ws_origin(origin: Optional[str], allowed_origins: Optional[Iterable[str]] = None) -> bool:
    """Validate optional browser Origin header against extension allowlist.

    Rejects all http://, https://, file://, null, and arbitrary web origins.
    """
    if origin is None or str(origin).strip() == "":
        # Non-browser clients (e.g. local authenticated test clients) omit Origin;
        # they still must pass per-installation shared-secret authentication.
        return True
    raw = str(origin).strip()
    norm = raw.rstrip("/") + "/"
    if allowed_origins is not None:
        allowed_set = {str(o).strip().rstrip("/") + "/" for o in allowed_origins if str(o).strip()}
        return norm in allowed_set
    if _CHROME_EXT_ORIGIN_RE.match(raw):
        try:
            from zelyr.tools.browser_native_host import load_manifest_allowed_origins
            manifest_origins = load_manifest_allowed_origins()
            if manifest_origins:
                return norm in {o.rstrip("/") + "/" for o in manifest_origins}
        except Exception:
            pass
        return True
    if _MOZ_EXT_ORIGIN_RE.match(raw):
        return True
    return False


class BrowserResult(dict):
    """Dictionary subclass providing attribute-style access for tool results."""

    @property
    def success(self) -> bool:
        return bool(self.get("success", False))

    @property
    def error(self) -> Optional[str]:
        return self.get("error")

    @property
    def remedy_hint(self) -> Optional[str]:
        return self.get("remedy_hint")

    @property
    def allowed_actions(self) -> List[str]:
        return self.get("allowed_actions") or []

    @property
    def output(self) -> Any:
        return (
            self.get("summary")
            or self.get("elements")
            or self.get("result")
            or self.get("tabs")
            or self.get("tab")
            or self.get("content")
            or ({"tab_id": self.get("tab_id"), "title": self.get("title"), "url": self.get("url")} if "tab_id" in self else None)
            or ({"closed_tab_id": self.get("closed_tab_id"), "title": self.get("title")} if "closed_tab_id" in self else None)
            or ({"clicked_id": self.get("clicked_id"), "tag": self.get("tag"), "text": self.get("text")} if "clicked_id" in self else None)
            or ({"element_id": self.get("element_id"), "element_type": self.get("element_type"), "value": self.get("value"), "text": self.get("text"), "submitted": self.get("submitted")} if "element_id" in self and "element_type" in self else None)
            or ({"element_id": self.get("element_id"), "text": self.get("text"), "submitted": self.get("submitted")} if "element_id" in self and "submitted" in self else None)
            or ({"screenshot_path": self.get("screenshot_path"), "format": self.get("format", "png"), "length": self.get("length")} if "screenshot_path" in self else None)
            or ({"format": self.get("format"), "data_url_prefix": self.get("data_url_prefix"), "length": self.get("length")} if "data_url_prefix" in self else None)
            or ({"scrollY": self.get("scrollY"), "innerHeight": self.get("innerHeight"), "scrollHeight": self.get("scrollHeight")} if "scrollY" in self else None)
            or ({"pinned": self.get("pinned"), "tab_id": self.get("tab_id")} if "pinned" in self else None)
            or self
        )


def _is_client_open(client: Any) -> bool:
    """Returns True if client WebSocket connection is open."""
    if client is None:
        return False
    state = getattr(client, "state", None)
    if state is not None:
        name = getattr(state, "name", str(state))
        return name == "OPEN"
    return bool(getattr(client, "open", True) and not getattr(client, "closed", False))


class BrowserExtensionBridge:
    """Manages WebSocket connections from browser extensions and routes commands."""

    _instance: Optional[BrowserExtensionBridge] = None

    def __init__(
        self,
        host: str = DEFAULT_BRIDGE_HOST,
        port: int = DEFAULT_BRIDGE_PORT,
        *,
        auth_token: Optional[str] = None,
        token_path: Optional[Path] = None,
        require_auth: bool = True,
        allowed_origins: Optional[Iterable[str]] = None,
        auth_timeout: float = AUTH_HANDSHAKE_TIMEOUT_SECONDS,
    ):
        self.host = host
        self.port = port
        self._client: Optional[Any] = None
        self.active_clients: Set[Any] = set()
        self._pending_requests: Dict[str, asyncio.Future] = {}
        self._completed_ids: Set[str] = set()
        self._completed_order: Deque[str] = deque()
        self.server: Optional[WebSocketServer] = None
        self._lock: Optional[asyncio.Lock] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._last_activity: float = time.monotonic()
        self.require_auth = bool(require_auth)
        self.allowed_origins = list(allowed_origins) if allowed_origins is not None else None
        self.auth_timeout = float(auth_timeout)
        self.connected_origin: Optional[str] = None
        self._token_path = token_path
        if auth_token is not None:
            if len(str(auth_token)) < 16:
                raise ValueError("WebSocket bridge auth_token must be at least 16 characters.")
            self._auth_token: Optional[str] = str(auth_token)
        elif self.require_auth:
            self._auth_token = get_or_create_bridge_token(token_path=token_path)
        else:
            self._auth_token = None

    @property
    def auth_token(self) -> Optional[str]:
        """Return configured bridge shared secret (never logged)."""
        return self._auth_token

    def _record_completed_id(self, msg_id: str) -> None:
        if msg_id in self._completed_ids:
            return
        self._completed_ids.add(msg_id)
        self._completed_order.append(msg_id)
        while len(self._completed_order) > MAX_COMPLETED_WS_IDS:
            oldest = self._completed_order.popleft()
            self._completed_ids.discard(oldest)

    def _verify_token(self, candidate: Optional[str]) -> bool:
        if not self.require_auth:
            return True
        if not self._auth_token or not isinstance(candidate, str) or not candidate:
            return False
        return hmac.compare_digest(candidate, self._auth_token)

    @property
    def pending_requests(self) -> Dict[str, asyncio.Future]:
        return self._pending_requests

    @pending_requests.setter
    def pending_requests(self, val: Dict[str, asyncio.Future]) -> None:
        self._pending_requests = val

    def _get_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._lock is None:
            self._lock = asyncio.Lock()
        elif loop is not None and getattr(self._lock, "_loop", None) not in (None, loop):
            self._lock = asyncio.Lock()
        return self._lock

    @classmethod
    def get_instance(cls, host: str = DEFAULT_BRIDGE_HOST, port: int = DEFAULT_BRIDGE_PORT) -> BrowserExtensionBridge:
        if cls._instance is None:
            cls._instance = cls(host=host, port=port)
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    def is_connected(self) -> bool:
        """Returns True if at least one browser extension is actively connected."""
        if self._client is not None:
            if _is_client_open(self._client):
                return True
            self._client = None

        self.active_clients = {
            c for c in self.active_clients
            if _is_client_open(c)
        }
        if self.active_clients and self._client is None:
            self._client = next(iter(self.active_clients))
        return len(self.active_clients) > 0

    @property
    def client_count(self) -> int:
        return len(self.active_clients)

    async def _authenticate_client(self, websocket: Any) -> Tuple[bool, Optional[str]]:
        """Validate Origin header and per-installation shared secret before activating client."""
        headers = _extract_ws_headers(websocket)
        origin = headers.get("origin")
        if not _is_allowed_ws_origin(origin, allowed_origins=self.allowed_origins):
            logger.warning("[Zelyr Extension Bridge] Rejected disallowed WebSocket origin: %s", origin)
            try:
                await websocket.close(code=4403, reason="Origin not allowed")
            except Exception:
                pass
            return False, origin

        if not self.require_auth:
            return True, origin

        # 1. Check upgrade headers (Authorization: Bearer <token> or X-Zelyr-Token)
        header_token: Optional[str] = None
        auth_hdr = headers.get("authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            header_token = auth_hdr[7:].strip()
        elif headers.get("x-zelyr-token"):
            header_token = headers["x-zelyr-token"].strip()

        if header_token is not None:
            if self._verify_token(header_token):
                return True, origin
            logger.warning("[Zelyr Extension Bridge] Rejected WebSocket client with invalid auth header.")
            try:
                await websocket.close(code=4401, reason="Invalid authentication token")
            except Exception:
                pass
            return False, origin

        # 2. Otherwise require explicit initial auth frame within auth_timeout
        try:
            raw_first = await asyncio.wait_for(websocket.recv(), timeout=self.auth_timeout)
        except (asyncio.TimeoutError, websockets.ConnectionClosed, ConnectionResetError):
            try:
                await websocket.close(code=4401, reason="Authentication handshake timed out")
            except Exception:
                pass
            return False, origin

        if isinstance(raw_first, bytes):
            raw_len = len(raw_first)
        else:
            raw_len = len(str(raw_first).encode("utf-8"))
        if raw_len > MAX_WS_MESSAGE_BYTES:
            try:
                await websocket.close(code=1009, reason="Message too big")
            except Exception:
                pass
            return False, origin

        try:
            first_msg = json.loads(raw_first)
        except Exception:
            first_msg = None

        if (
            isinstance(first_msg, dict)
            and (first_msg.get("type") == "auth" or first_msg.get("action") == "auth")
            and self._verify_token(first_msg.get("token"))
        ):
            try:
                await websocket.send(json.dumps({"type": "auth_ok", "success": True}))
            except Exception:
                pass
            return True, origin

        logger.warning("[Zelyr Extension Bridge] Rejected unauthenticated WebSocket client.")
        try:
            await websocket.close(code=4401, reason="Authentication required")
        except Exception:
            pass
        return False, origin

    async def _listen(self, websocket: Any, *args: Any) -> None:
        """Handles incoming WebSocket connection from a browser extension."""
        authed, client_origin = await self._authenticate_client(websocket)
        if not authed:
            return

        # Promote new authenticated client before closing previous one so old connection teardown
        # does not cancel in-flight requests bound to the replacement connection.
        old_client = self._client if (self._client is not None and self._client != websocket) else None
        self._client = websocket
        self.connected_origin = client_origin
        self.active_clients.add(websocket)
        if old_client is not None:
            try:
                if _is_client_open(old_client):
                    await old_client.close()
            except Exception:
                pass
        remote = getattr(websocket, "remote_address", "client")
        logger.info("[Zelyr Extension Bridge] Authenticated browser extension connected: %s", remote)

        try:
            async for raw_message in websocket:
                self._last_activity = time.monotonic()
                msg_bytes = len(raw_message) if isinstance(raw_message, bytes) else len(str(raw_message).encode("utf-8"))
                if msg_bytes > MAX_WS_MESSAGE_BYTES:
                    logger.warning("[Zelyr Extension Bridge] Dropping oversized WebSocket frame (%d bytes).", msg_bytes)
                    continue
                try:
                    data = json.loads(raw_message)
                    if not isinstance(data, dict):
                        logger.warning("[Zelyr Extension Bridge] Ignoring non-object JSON payload.")
                        continue

                    msg_id = data.get("id")
                    # Resolve pending request replies FIRST (including explicit send_command("ping") -> pong)
                    if isinstance(msg_id, str) and msg_id:
                        if msg_id in self._completed_ids:
                            logger.warning("[Zelyr Extension Bridge] Ignoring replayed response id '%s'.", msg_id)
                            continue
                        if msg_id in self._pending_requests:
                            future = self._pending_requests.pop(msg_id)
                            self._record_completed_id(msg_id)
                            if not future.done():
                                future.set_result(data)
                            continue

                    # Handle unsolicited heartbeat ping frames from browser extension
                    msg_type = data.get("type")
                    msg_action = data.get("action")
                    if msg_type == "ping" or msg_action == "ping":
                        logger.debug("Heartbeat ping received from extension.")
                        pong_payload = {"type": "pong", "id": data.get("id"), "action": "pong", "success": True}
                        await websocket.send(json.dumps(pong_payload))
                        continue

                    # Silently consume unsolicited pong replies from extension
                    if msg_type == "pong" or msg_action == "pong":
                        logger.debug("Heartbeat pong received from extension.")
                        continue
                except json.JSONDecodeError:
                    logger.warning("[Zelyr Extension Bridge] Received invalid JSON payload.")
        except (websockets.ConnectionClosed, ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            is_active = (self._client == websocket)
            if is_active:
                self._client = None
                self.connected_origin = None
            self.active_clients.discard(websocket)
            if is_active or len(self.active_clients) == 0:
                for req_id, fut in list(self._pending_requests.items()):
                    self._record_completed_id(req_id)
                    if not fut.done():
                        fut.set_exception(ConnectionResetError("Browser extension disconnected mid-command."))
                self._pending_requests.clear()
            logger.info("[Zelyr Extension Bridge] Browser extension disconnected: %s", remote)

    _handle_client = _listen

    async def _heartbeat_loop(self) -> None:
        """Periodically sends ping frames to keep connection alive if idle for > 15s."""
        try:
            while True:
                await asyncio.sleep(5.0)
                if self.is_connected() and self._client is not None:
                    idle_time = time.monotonic() - self._last_activity
                    if idle_time >= 15.0:
                        try:
                            ping_payload = {"id": "heartbeat", "action": "ping"}
                            await self._client.send(json.dumps(ping_payload))
                            self._last_activity = time.monotonic()
                        except Exception as exc:
                            logger.debug("[Zelyr Extension Bridge] Heartbeat ping failed: %s", exc)
        except asyncio.CancelledError:
            pass

    async def ping(self) -> bool:
        """Sends an immediate heartbeat ping to the connected browser extension."""
        if not self.is_connected() or self._client is None:
            return False
        try:
            ping_payload = {"id": "heartbeat", "action": "ping"}
            await self._client.send(json.dumps(ping_payload))
            self._last_activity = time.monotonic()
            return True
        except Exception:
            return False

    async def start_server(self) -> None:
        """Starts the WebSocket server on 127.0.0.1:41144 with socket reuse."""
        async with self._get_lock():
            if self.server is not None:
                return
            try:
                self.server = await ws_serve(
                    self._listen,
                    self.host,
                    self.port,
                    reuse_address=True,
                    max_size=MAX_WS_MESSAGE_BYTES,
                )
                logger.info("[Zelyr Extension Bridge] Daemon listening on ws://%s:%d", self.host, self.port)
                self._last_activity = time.monotonic()
                if self._heartbeat_task is None or self._heartbeat_task.done():
                    self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            except OSError as exc:
                logger.warning("[Zelyr Extension Bridge] Failed to bind ws://%s:%d: %s", self.host, self.port, exc)

    async def stop_server(self) -> None:
        """Closes all client connections and shuts down the server."""
        async with self._get_lock():
            if self._heartbeat_task is not None and not self._heartbeat_task.done():
                self._heartbeat_task.cancel()
                try:
                    await self._heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._heartbeat_task = None

            for fut in list(self._pending_requests.values()):
                if not fut.done():
                    fut.set_exception(ConnectionResetError("Browser extension disconnected mid-command."))
            self._pending_requests.clear()

            if self._client is not None:
                try:
                    await self._client.close()
                except Exception:
                    pass
                self._client = None

            for client in list(self.active_clients):
                try:
                    await client.close()
                except Exception:
                    pass
            self.active_clients.clear()

            if self.server is not None:
                server = self.server
                self.server = None
                try:
                    server_loop = server.get_loop()
                    running_loop = asyncio.get_running_loop()
                    if server_loop is running_loop:
                        server.close()
                        await server.wait_closed()
                    elif server_loop.is_closed():
                        # The owning loop is gone; scheduling Server._close here
                        # would create an orphan coroutine that can never run.
                        logger.debug(
                            "[Zelyr Extension Bridge] Dropping server owned by a closed event loop."
                        )
                    else:
                        # Owned by another live loop: close there without awaiting
                        # from this loop, which prevents cross-loop task leakage.
                        server_loop.call_soon_threadsafe(server.close)
                except Exception as exc:
                    logger.debug("[Zelyr Extension Bridge] Error closing server: %s", exc)
            logger.info("[Zelyr Extension Bridge] Daemon shut down.")

    async def ensure_server(self) -> None:
        """Ensures the daemon is listening."""
        if self.server is None:
            await self.start_server()

    async def send_command(self, action: str, timeout: float = 8.5, **kwargs: Any) -> BrowserResult:
        """Dispatches an action to the connected extension and waits for response."""
        await self.ensure_server()

        if not self.is_connected():
            return BrowserResult({
                "success": False,
                "error": (
                    f"No browser extension connected on ws://{self.host}:{self.port}. "
                    "Ensure the Zelyr extension is loaded in Zen Browser (about:debugging) or Chromium. "
                    "Do not ask for --remote-debugging-port flags."
                ),
                "port": self.port,
                "action": action,
            })

        msg_id = f"ext_{uuid.uuid4().hex[:10]}"
        kwargs.pop("action", None)
        payload = {
            "id": msg_id,
            "action": action,
            **kwargs,
        }

        from zelyr.tools.browser_native_host import validate_browser_command
        ok_cmd, cmd_err = validate_browser_command(payload)
        if not ok_cmd:
            return BrowserResult({
                "id": msg_id,
                "success": False,
                "status": "error",
                "error_type": "POLICY_DENIED",
                "error": cmd_err,
                "action": action,
            })

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending_requests[msg_id] = future

        client = self._client or next(iter(self.active_clients))
        try:
            await client.send(json.dumps(payload))
            self._last_activity = time.monotonic()
        except (websockets.ConnectionClosed, ConnectionResetError, BrokenPipeError) as exc:
            self._pending_requests.pop(msg_id, None)
            raise ConnectionResetError("Browser extension disconnected mid-command.") from exc
        except Exception as exc:
            self._pending_requests.pop(msg_id, None)
            return BrowserResult({
                "success": False,
                "error": f"Failed to send '{action}' to browser extension: {exc}",
                "action": action,
            })

        try:
            response = await asyncio.wait_for(future, timeout=timeout)
            if not isinstance(response, dict):
                return BrowserResult({
                    "id": msg_id,
                    "success": False,
                    "status": "error",
                    "error": f"Browser extension returned malformed response for '{action}'.",
                    "action": action,
                })
            return BrowserResult(response)
        except asyncio.TimeoutError:
            return BrowserResult({
                "id": msg_id,
                "success": False,
                "status": "timed_out",
                "timed_out": True,
                "error": f"Command '{action}' timed out after {timeout}s awaiting extension response",
                "action": action,
            })
        except asyncio.CancelledError:
            raise
        finally:
            self._pending_requests.pop(msg_id, None)


def get_bridge() -> BrowserExtensionBridge:
    """Returns the singleton BrowserExtensionBridge instance."""
    return BrowserExtensionBridge.get_instance()


async def interact_with_browser(
    action: str,
    query: str = "",
    selector: str = "",
    text: str = "",
    url: str = "",
    tab_id: Any = None,
    element_id: Optional[int] = None,
    submit: bool = False,
    timeout: float = 8.5,
    **kwargs: Any,
) -> BrowserResult:
    """Interacts with browser via local WebExtension WebSocket bridge.

    Actions:
      - navigate_url: Navigates current tab to URL in-place without opening a new tab.
      - capture_tab_screenshot: Captures visible viewport as PNG.
      - get_page_snapshot: Inspects active tab, numbers interactive elements, and returns compact summary.
      - click_element: Clicks element by numeric snapshot ID (element_id).
      - fill_element: Types text into element by numeric ID, or selects dropdown/checkbox, optionally submitting form.
      - list_tabs: Query list of open tabs with IDs, titles, URLs, active state.
      - switch_tab: Matches tab titles or URLs against query and switches focus.
      - open_tab: Opens a new tab with given URL.
      - close_tab: Closes the tab matching tab_id or query.
      - get_active_tab: Returns details of currently focused tab.
      - click: Evaluates document.querySelector(selector).click() in active tab.
      - type: Dispatches synthetic input/typing to selector in active tab.
      - get_dom: Returns text and structure content of active tab.
    """
    bridge = get_bridge()
    cmd_args: Dict[str, Any] = dict(kwargs)
    if query:
        cmd_args["query"] = query
    if selector:
        cmd_args["selector"] = selector
    if text:
        cmd_args["text"] = text
    if url:
        cmd_args["url"] = url
    if tab_id is not None and tab_id != "":
        cmd_args["tab_id"] = tab_id
    if element_id is not None and element_id != "":
        cmd_args["element_id"] = element_id
    if submit:
        cmd_args["submit"] = submit

    return await bridge.send_command(action, timeout=timeout, **cmd_args)


_SUPPORTED_BROWSERS: Dict[str, Dict[str, Any]] = {
    "firefox": {"family": "gecko", "bins": ("firefox",), "ext_url": "about:addons"},
    "zen": {"family": "gecko", "bins": ("zen-browser", "zen"), "ext_url": "about:addons"},
    "floorp": {"family": "gecko", "bins": ("floorp",), "ext_url": "about:addons"},
    "chromium": {"family": "chromium", "bins": ("chromium", "chromium-browser"), "ext_url": "chrome://extensions"},
    "chrome": {"family": "chromium", "bins": ("google-chrome", "google-chrome-stable", "chrome"), "ext_url": "chrome://extensions"},
    "brave": {"family": "chromium", "bins": ("brave-browser", "brave"), "ext_url": "brave://extensions"},
}

DEFAULT_EXTENSION_DIR = Path(__file__).resolve().parent / "extension"
DEFAULT_XPI_PATH = Path.home() / ".local" / "share" / "zelyr" / "extensions" / "zelyr-browser-bridge.xpi"


def detect_installed_browsers() -> List[Dict[str, Any]]:
    """Detect supported Gecko and Chromium-family browsers on ``PATH``."""
    import shutil

    found: List[Dict[str, Any]] = []
    for name, meta in _SUPPORTED_BROWSERS.items():
        binary = next((shutil.which(b) for b in meta["bins"] if shutil.which(b)), None)
        found.append(
            {
                "browser": name,
                "family": meta["family"],
                "installed": bool(binary),
                "binary": binary,
                "extensions_url": meta["ext_url"],
            }
        )
    return found


def install_browser_bridge(
    browser: str,
    *,
    launch: bool = False,
    xpi_path: Optional[Path] = None,
    extension_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return guided install steps (and optionally launch the browser) for the Zelyr Browser Bridge.

    Designed as a single callable backend entrypoint for both ``zelyr browser install``
    and future GUI/TUI "Install browser bridge" buttons.
    """
    import shutil
    import subprocess

    key = (browser or "").strip().lower()
    if key not in _SUPPORTED_BROWSERS:
        valid = ", ".join(sorted(_SUPPORTED_BROWSERS))
        raise ValueError(f"Unsupported browser {browser!r}. Choose one of: {valid}")

    meta = _SUPPORTED_BROWSERS[key]
    family = meta["family"]
    binary = next((shutil.which(b) for b in meta["bins"] if shutil.which(b)), None)
    xpi = Path(xpi_path) if xpi_path else DEFAULT_XPI_PATH
    ext_dir = Path(extension_dir) if extension_dir else DEFAULT_EXTENSION_DIR

    mv3_notes: List[str] = []
    if family == "gecko":
        launch_cmd = [binary, str(xpi)] if binary else None
        steps = [
            f"Package extension first if needed: uv run zelyr browser package --zip",
            f"Open {xpi} in {key.title()} (or drag it onto an {meta['ext_url']} tab).",
            "For permanent unsigned installs on Floorp/Zen/Firefox Dev/ESR, set about:config -> xpinstall.signatures.required = false or use policies.json.",
            "Copy your bridge auth token (`zelyr browser token`) into the extension popup and click Reconnect now.",
        ]
        if key == "firefox":
            steps.insert(
                2,
                "Note: Standard Firefox Release requires AMO signing (web-ext sign --channel=unlisted) for permanent installs.",
            )
    else:
        launch_cmd = [binary, meta["ext_url"]] if binary else None
        steps = [
            f"Open {meta['ext_url']} in {key.title()}.",
            "Enable Developer mode (top-right toggle).",
            f"Click 'Load unpacked' and select: {ext_dir}",
            "Copy your bridge auth token (`zelyr browser token`) into the extension popup and click Reconnect now.",
        ]
        mv3_notes = [
            "manifest.json includes background.scripts alongside service_worker for Gecko compatibility (Chromium MV3 ignores background.scripts with a warning).",
            "manifest.json includes browser_specific_settings.gecko (Chromium logs an unrecognized-key warning but loads the extension).",
        ]

    launched = False
    if launch and launch_cmd:
        subprocess.Popen(
            launch_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        launched = True

    return {
        "success": True,
        "browser": key,
        "family": family,
        "installed": bool(binary),
        "binary": binary,
        "xpi_path": str(xpi),
        "extension_dir": str(ext_dir),
        "extensions_url": meta["ext_url"],
        "launch_command": launch_cmd,
        "launched": launched,
        "steps": steps,
        "mv3_notes": mv3_notes,
    }


def __getattr__(name: str) -> Any:
    if name == "InteractWithBrowserTool":
        from zelyr.tools.browser_cdp import InteractWithBrowserTool
        return InteractWithBrowserTool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
