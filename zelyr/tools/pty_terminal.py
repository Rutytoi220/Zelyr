"""Unified Interactive TUI & Stateful PTY Session Tool (`interact_with_terminal`).

Allows `NativeOrchestrator` to operate any interactive terminal application or
persistent REPL/TUI (`ssh`, `htop`, `vim`, `nmtui`, `python`, `psql`,
interactive prompts, etc.) across multiple turns through a clean 2D virtual
terminal screen buffer without raw ANSI escape clutter.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from zelyr.engine.pty_sessions import (
    DEFAULT_PTY_COLS,
    DEFAULT_PTY_ROWS,
    DEFAULT_READ_TIMEOUT,
    PTYSessionError,
    PTYSessionLimitError,
    PTYSessionManager,
    PTYSessionNotFoundError,
    get_default_pty_session_manager,
)
from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

VALID_PTY_ACTIONS = ("open", "send", "read", "resize", "list", "close")


class InteractWithTerminalTool(BaseTool):
    """Stateful pseudo-terminal (PTY) and full-screen TUI actuator tool."""

    REQUIRED_RING: int = 0

    def __init__(self, session_manager: Optional[PTYSessionManager] = None) -> None:
        super().__init__(
            tool_id="interact_with_terminal",
            name="interact_with_terminal",
            description=(
                "Operate persistent interactive terminal and full-screen TUI sessions "
                "(ssh, htop, vim, nmtui, python, psql, interactive CLI wizards) across "
                "multiple turns via a stateful PTY and clean VT100 virtual screen buffer. "
                "Actions: 'open' (spawn command and return session_id + screen), "
                "'send' (send text and/or special keys like Up/Down/Enter/Ctrl+C and wait for redraw), "
                "'read' (snapshot current screen without sending input), "
                "'resize' (update cols/rows via TIOCSWINSZ), "
                "'list' (list active PTY sessions), 'close' (terminate session and close FDs). "
                "open/send/read accept wait_for/wait_regex to block until a prompt renders."
            ),
            tier=1,
            is_core=False,
            requires_bridge=False,
            requires_window=False,
            token_cost=200,
        )
        self._session_manager = session_manager
        self.parameters = [
            ToolParameter(
                name="action",
                type="string",
                description="PTY lifecycle action: 'open', 'send', 'read', 'resize', 'list', or 'close'.",
                required=True,
                enum=list(VALID_PTY_ACTIONS),
            ),
            ToolParameter(
                name="session_id",
                type="string",
                description=(
                    "Target PTY session_id or session name alias (returned by 'open', or optional custom ID on 'open'; "
                    "required for 'send', 'read', 'resize', and 'close')."
                ),
                required=False,
            ),
            ToolParameter(
                name="name",
                type="string",
                description="Optional human-readable session alias (e.g. 'prod-ssh') when action='open'.",
                required=False,
            ),
            ToolParameter(
                name="command",
                type="string",
                description="Executable or command line to launch when action='open' (e.g. 'python3 -i' or 'htop').",
                required=False,
            ),
            ToolParameter(
                name="args",
                type="array",
                description="Optional list of string arguments passed to 'command' when action='open'.",
                required=False,
            ),
            ToolParameter(
                name="cwd",
                type="string",
                description="Optional working directory for action='open'.",
                required=False,
            ),
            ToolParameter(
                name="text",
                type="string",
                description="Raw UTF-8 text to write to the terminal when action='send'.",
                required=False,
            ),
            ToolParameter(
                name="keys",
                type="array",
                description=(
                    "Ordered list of keystrokes to send when action='send' "
                    "(e.g. ['Down', 'Down', 'Enter'], ['Ctrl+C'], ['Esc', ':wq', 'Enter'])."
                ),
                required=False,
            ),
            ToolParameter(
                name="cols",
                type="integer",
                description=f"Terminal width in columns (default {DEFAULT_PTY_COLS}).",
                required=False,
                default=DEFAULT_PTY_COLS,
            ),
            ToolParameter(
                name="rows",
                type="integer",
                description=f"Terminal height in rows (default {DEFAULT_PTY_ROWS}).",
                required=False,
                default=DEFAULT_PTY_ROWS,
            ),
            ToolParameter(
                name="timeout",
                type="number",
                description=f"Maximum seconds to wait for terminal screen output to settle (default {DEFAULT_READ_TIMEOUT}).",
                required=False,
                default=DEFAULT_READ_TIMEOUT,
            ),
            ToolParameter(
                name="wait_for",
                type="string",
                description="Optional screen text to wait for on open/send/read before returning a snapshot.",
                required=False,
            ),
            ToolParameter(
                name="wait_regex",
                type="boolean",
                description="Treat 'wait_for' as a Python regular expression (default False).",
                required=False,
                default=False,
            ),
        ]

    @property
    def manager(self) -> PTYSessionManager:
        return self._session_manager or get_default_pty_session_manager()

    @property
    def schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(VALID_PTY_ACTIONS),
                    "description": "PTY action: 'open', 'send', 'read', 'resize', 'list', or 'close'.",
                },
                "session_id": {
                    "type": "string",
                    "description": "PTY session_id or session name alias (required for send, read, resize, close; optional for open).",
                },
                "name": {
                    "type": "string",
                    "description": "Optional human-readable session alias (e.g. 'prod-ssh') when action='open'.",
                },
                "command": {
                    "type": "string",
                    "description": "Executable or command string to spawn when action='open'.",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional argument list for 'command' when action='open'.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory for action='open'.",
                },
                "text": {
                    "type": "string",
                    "description": "Optional literal text to write when action='send'.",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of keystrokes for action='send' (Enter, Tab, Esc, Up, Down, "
                        "Left, Right, Home, End, PgUp, PgDn, Backspace, Delete, Ctrl+C, Ctrl+D, "
                        "Ctrl+Z, Ctrl+L, Ctrl+W, F1-F12, or single characters)."
                    ),
                },
                "cols": {
                    "type": "integer",
                    "description": f"Terminal width in columns (default {DEFAULT_PTY_COLS}).",
                },
                "rows": {
                    "type": "integer",
                    "description": f"Terminal height in rows (default {DEFAULT_PTY_ROWS}).",
                },
                "timeout": {
                    "type": "number",
                    "description": f"Max seconds to wait for screen redraw settle (default {DEFAULT_READ_TIMEOUT}).",
                },
                "wait_for": {
                    "type": "string",
                    "description": "Optional screen text to wait for after open/send/read (substring or regex).",
                },
                "wait_regex": {
                    "type": "boolean",
                    "description": "Treat 'wait_for' as a regular expression (default False).",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        }

    async def execute(self, params: Dict[str, Any]) -> ToolResult:  # type: ignore[override]
        args = dict(params or {})
        action = str(args.get("action") or "").strip().lower()
        if action not in VALID_PTY_ACTIONS:
            return ToolResult(
                success=False,
                error=f"Invalid action {action!r}. Must be one of: {', '.join(VALID_PTY_ACTIONS)}.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Specify action as one of 'open', 'send', 'read', 'resize', 'list', or 'close'.",
            )

        try:
            if action == "open":
                return await self._handle_open(args)
            if action == "send":
                return await self._handle_send(args)
            if action == "read":
                return await self._handle_read(args)
            if action == "resize":
                return await self._handle_resize(args)
            if action == "list":
                return self._handle_list()
            if action == "close":
                return self._handle_close(args)
        except PTYSessionNotFoundError as exc:
            return ToolResult(
                success=False,
                error=str(exc),
                error_type="SESSION_NOT_FOUND",
                remedy_hint="Call interact_with_terminal with action='list' or action='open' first.",
            )
        except PTYSessionLimitError as exc:
            return ToolResult(
                success=False,
                error=str(exc),
                error_type="SESSION_LIMIT_REACHED",
                remedy_hint="Close an unused PTY session via action='close' before opening a new one.",
            )
        except (PTYSessionError, ValueError) as exc:
            return ToolResult(
                success=False,
                error=str(exc),
                error_type="PTY_OPERATION_ERROR",
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                error=f"Unexpected PTY error during action={action!r}: {exc}",
                error_type="PTY_EXECUTION_ERROR",
            )

        return ToolResult(success=False, error=f"Unhandled action: {action!r}", error_type="INVALID_ARGUMENTS")

    @staticmethod
    def _parse_wait_args(
        args: Dict[str, Any],
    ) -> Tuple[Optional[str], bool, Optional[ToolResult]]:
        wait_for = args.get("wait_for")
        if wait_for is not None and not isinstance(wait_for, str):
            return None, False, ToolResult(
                success=False,
                error="'wait_for' must be a string when provided.",
                error_type="INVALID_ARGUMENTS",
            )
        wait_regex = args.get("wait_regex", False)
        if not isinstance(wait_regex, bool):
            return None, False, ToolResult(
                success=False,
                error="'wait_regex' must be a boolean.",
                error_type="INVALID_ARGUMENTS",
            )
        return wait_for, wait_regex, None

    async def _handle_open(self, args: Dict[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult(
                success=False,
                error="'command' is required when action='open'.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Pass a non-empty 'command' (e.g. 'python3 -i', 'htop', 'ssh host').",
            )

        raw_cmd_args = args.get("args")
        cmd_args: Optional[List[str]] = None
        if raw_cmd_args is not None:
            if not isinstance(raw_cmd_args, list):
                return ToolResult(
                    success=False,
                    error="'args' must be a list of strings when provided.",
                    error_type="INVALID_ARGUMENTS",
                )
            cmd_args = [str(item) for item in raw_cmd_args]

        cwd = str(args["cwd"]).strip() if args.get("cwd") else None
        cols = int(args["cols"]) if args.get("cols") is not None else None
        rows = int(args["rows"]) if args.get("rows") is not None else None
        timeout = float(args["timeout"]) if args.get("timeout") is not None else None
        req_sid = str(args["session_id"]).strip() if args.get("session_id") else None
        req_name = str(args["name"]).strip() if args.get("name") is not None and str(args.get("name")).strip() else None
        wait_for, wait_regex, wait_err = self._parse_wait_args(args)
        if wait_err is not None:
            return wait_err

        snap = await self.manager.open_session(
            command,
            args=cmd_args,
            cwd=cwd,
            cols=cols,
            rows=rows,
            timeout=timeout,
            session_id=req_sid,
            name=req_name,
            wait_for=wait_for,
            wait_regex=wait_regex,
        )

        # If opened inside an authorized ExecutionPolicyEngine context, mark this
        # session_id approved so subsequent safe navigation keystrokes don't nag.
        try:
            from zelyr.engine.execution_policy import (
                get_active_policy_decision,
                register_approved_pty_session,
            )

            active_dec = get_active_policy_decision()
            if (
                active_dec is not None
                and active_dec.allowed
                and active_dec.tool_id == "interact_with_terminal"
            ):
                register_approved_pty_session(snap["session_id"])
                if snap.get("name"):
                    register_approved_pty_session(str(snap["name"]))
        except Exception:
            pass

        return ToolResult(success=True, output=snap)

    async def _handle_send(self, args: Dict[str, Any]) -> ToolResult:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return ToolResult(
                success=False,
                error="'session_id' is required when action='send'.",
                error_type="INVALID_ARGUMENTS",
            )

        text = args.get("text")
        if text is not None and not isinstance(text, str):
            return ToolResult(
                success=False,
                error="'text' must be a string when provided.",
                error_type="INVALID_ARGUMENTS",
            )

        raw_keys = args.get("keys")
        keys: Optional[List[str]] = None
        if raw_keys is not None:
            if not isinstance(raw_keys, list):
                return ToolResult(
                    success=False,
                    error="'keys' must be a list of key strings when provided.",
                    error_type="INVALID_ARGUMENTS",
                )
            keys = [str(k) for k in raw_keys]

        if not text and not keys:
            return ToolResult(
                success=False,
                error="action='send' requires at least one of 'text' or 'keys'.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Provide 'text' (e.g. 'ls') and/or 'keys' (e.g. ['Down', 'Enter']).",
            )

        timeout = float(args["timeout"]) if args.get("timeout") is not None else None
        wait_for, wait_regex, wait_err = self._parse_wait_args(args)
        if wait_err is not None:
            return wait_err
        snap = await self.manager.send(
            session_id,
            text=text,
            keys=keys,
            timeout=timeout,
            wait_for=wait_for,
            wait_regex=wait_regex,
        )
        return ToolResult(success=True, output=snap)

    async def _handle_read(self, args: Dict[str, Any]) -> ToolResult:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return ToolResult(
                success=False,
                error="'session_id' is required when action='read'.",
                error_type="INVALID_ARGUMENTS",
            )
        timeout = float(args["timeout"]) if args.get("timeout") is not None else None
        wait_for, wait_regex, wait_err = self._parse_wait_args(args)
        if wait_err is not None:
            return wait_err
        snap = await self.manager.read(
            session_id,
            timeout=timeout,
            wait_for=wait_for,
            wait_regex=wait_regex,
        )
        return ToolResult(success=True, output=snap)

    async def _handle_resize(self, args: Dict[str, Any]) -> ToolResult:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return ToolResult(
                success=False,
                error="'session_id' is required when action='resize'.",
                error_type="INVALID_ARGUMENTS",
            )
        if args.get("cols") is None or args.get("rows") is None:
            return ToolResult(
                success=False,
                error="Both 'cols' and 'rows' are required when action='resize'.",
                error_type="INVALID_ARGUMENTS",
            )
        cols = int(args["cols"])
        rows = int(args["rows"])
        timeout = float(args["timeout"]) if args.get("timeout") is not None else None
        snap = await self.manager.resize(session_id, cols=cols, rows=rows, timeout=timeout)
        return ToolResult(success=True, output=snap)

    def _handle_list(self) -> ToolResult:
        sessions = self.manager.list_sessions()
        return ToolResult(
            success=True,
            output={
                "sessions": sessions,
                "count": len(sessions),
            },
        )

    def _handle_close(self, args: Dict[str, Any]) -> ToolResult:
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            return ToolResult(
                success=False,
                error="'session_id' is required when action='close'.",
                error_type="INVALID_ARGUMENTS",
            )
        result = self.manager.close(session_id)
        return ToolResult(success=True, output=result)


__all__ = ["InteractWithTerminalTool", "VALID_PTY_ACTIONS"]
