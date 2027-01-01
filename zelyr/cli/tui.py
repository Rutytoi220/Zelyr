"""Zelyr Opencode-tier Full-Screen TUI Engine.

A continuous, full-screen interactive terminal interface built natively on
``prompt_toolkit`` using a root ``FloatContainer``, ``HSplit`` layout,
and asynchronous non-blocking event loops.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import httpx
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText, fragment_list_to_text, to_formatted_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Frame, TextArea
import re
from prompt_toolkit.layout.margins import Margin, ScrollbarMargin
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory
from zelyr.cli import terminal_keys  # noqa: F401  (installs Kitty CSI-u Alt+HJKL)
from zelyr.cli.copy_mode import (
    COPY_MODE_ALL,
    COPY_MODE_RESPONSE,
    copy_mode_label,
    format_turn_transcript,
    normalize_copy_mode,
)
from zelyr.compat import config_dir
from zelyr.config import (
    DEFAULT_NUM_CTX,
    format_num_ctx,
    format_num_ctx_short,
    get_config,
    mask_secret,
    normalize_model_preset_name,
    normalize_ollama_url,
    parse_num_ctx_value,
    sync_orchestrator_to_config,
)

logger = logging.getLogger(__name__)

# The cron scheduler is an optional component: ``zelyr.core.scheduler`` imports
# ``apscheduler`` and the removed ``zelyr.core.pipeline`` module at module
# scope.  The TUI only uses it to render a job count in the footer, so a
# missing backend must degrade that badge instead of breaking the whole app.
_scheduler_warning_emitted = False


def get_scheduler_job_count() -> tuple[int, bool]:
    """Return ``(job_count, available)`` without raising from the TUI footer."""
    global _scheduler_warning_emitted
    try:
        from zelyr.core.scheduler import get_active_jobs

        return len(get_active_jobs()), True
    except Exception as exc:
        if not _scheduler_warning_emitted:
            _scheduler_warning_emitted = True
            logger.warning(
                "Cron scheduler unavailable; the TUI will show no scheduled jobs: %s",
                exc,
            )
        return 0, False


TAG_REGEX = re.compile(r'</?(?:function|highlight)(?:\s+[^>]*)?>', re.IGNORECASE)

class StreamingTagFilter:
    """Filter that strips <function>, </function>, and <highlight...> tags from streaming chunks."""
    PARTIAL_TAG_PREFIXES = ('<f', '<F', '</f', '</F', '<h', '<H', '</h', '</H', '<', '</')

    def __init__(self):
        self._buffer = ""

    def filter(self, chunk: str) -> str:
        self._buffer += chunk
        self._buffer = TAG_REGEX.sub('', self._buffer)
        
        last_lt = self._buffer.rfind('<')
        if last_lt != -1 and '>' not in self._buffer[last_lt:]:
            tail = self._buffer[last_lt:]
            if any(tail.lower().startswith(p.lower()) for p in self.PARTIAL_TAG_PREFIXES) and len(tail) < 150:
                to_emit = self._buffer[:last_lt]
                self._buffer = tail
                return to_emit
        
        to_emit = self._buffer
        self._buffer = ""
        return to_emit

    def flush(self) -> str:
        res = TAG_REGEX.sub('', self._buffer)
        self._buffer = ""
        return res

def strip_xml_tags(text: str) -> str:
    """Strip <function>, </function>, and <highlight...> tags while preserving inner text."""
    if not text:
        return text
    return TAG_REGEX.sub('', text)


def _compact_args(arguments: Any, max_chars: int = 64) -> str:
    """Render a compact one-line tool argument summary without dumping large JSON."""
    if isinstance(arguments, str):
        raw = arguments.strip()
    elif isinstance(arguments, dict):
        try:
            raw = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            raw = str(arguments)
    else:
        raw = str(arguments or "")
    raw = raw.replace("\n", " ").strip()
    if len(raw) > max_chars:
        raw = raw[: max(0, max_chars - 1)].rstrip() + "…"
    return raw


def _tool_event_summary(name: str, arguments: Any) -> str:
    """Return the exact command/args for a tool event, for the copy transcript."""
    if isinstance(arguments, dict):
        for key in ("command", "cmd", "path", "url", "query", "action", "text"):
            value = arguments.get(key)
            if value not in (None, ""):
                return str(value)
        try:
            return json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return str(arguments)
    return str(arguments or "").strip()


def probe_ollama_server(base_url: str, timeout: float = 3.0) -> tuple[bool, list[str]]:
    """Probe an Ollama endpoint and return ``(reachable, model_names)``."""
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=timeout)
        if resp.status_code != 200:
            return False, []
        payload = resp.json()
        return True, [str(item.get("name")) for item in payload.get("models", []) if item.get("name")]
    except Exception:
        return False, []


def endpoint_badge(base_url: str, model: str = "") -> str:
    """Render a compact non-local host badge for the top/sub-bar."""
    url = str(base_url or "").rstrip("/")
    host = re.sub(r"^https?://", "", url)
    if host in {"127.0.0.1:11434", "localhost:11434"}:
        return ""
    return f"{model} @ {host}".strip()


def update_auto_scroll(current_scroll: int, max_scroll: int) -> bool:
    """Update and return whether streaming should follow the bottom."""
    global AUTO_SCROLL
    AUTO_SCROLL = int(current_scroll) >= int(max_scroll)
    return AUTO_SCROLL


def copy_text_to_clipboard(text: str) -> str:
    """Copy text using Wayland/X11 tools, then fall back to OSC 52."""
    payload = str(text or "")
    if not payload:
        return "empty"
    for command in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(command[0]):
            try:
                proc = subprocess.run(command, input=payload, text=True, timeout=3)
                if proc.returncode == 0:
                    return command[0]
            except Exception:
                continue
    import base64

    b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    try:
        sys.stdout.write(f"\033]52;c;{b64}\a")
        sys.stdout.flush()
        return "osc52"
    except Exception:
        return "failed"


def resolve_copy_payload(
    tokens: list[str],
    cfg: Any,
    transcripts: Optional[list[dict[str, Any]]] = None,
    responses: Optional[list[str]] = None,
    last_response: str = "",
) -> tuple[str, str, Optional[str]]:
    """Resolve ``/copy``/``Ctrl+Y`` arguments into ``(text, mode, error)``.

    ``tokens`` may contain an optional 1-based index plus ``--all`` or
    ``--response`` to override the persisted ``copy_mode`` for one call.
    """
    turn_list = TURN_TRANSCRIPTS if transcripts is None else transcripts
    response_list = RESPONSE_HISTORY if responses is None else responses
    override: Optional[str] = None
    index: Optional[int] = None
    for token in tokens:
        low = str(token or "").strip().lower()
        if low in ("--all", "all", "everything", "full", "tools"):
            override = COPY_MODE_ALL
        elif low in ("--response", "response", "reply", "clean"):
            override = COPY_MODE_RESPONSE
        else:
            try:
                parsed = int(low)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                index = parsed

    mode = override or normalize_copy_mode(getattr(cfg, "copy_mode", COPY_MODE_RESPONSE))
    turn: Optional[dict[str, Any]] = None
    if turn_list:
        if index is not None and index <= len(turn_list):
            turn = turn_list[-index]
        elif index is None:
            turn = turn_list[-1]
    if turn is not None:
        text = format_turn_transcript(turn, mode)
        if text.strip():
            return text, mode, None

    fallback = ""
    if response_list:
        if index is not None and index <= len(response_list):
            fallback = response_list[-index]
        elif index is None:
            fallback = response_list[-1]
    if not fallback:
        fallback = str(last_response or "")
    if not fallback.strip():
        return "", mode, "No response to copy."
    return fallback, mode, None


def format_you_turn(text: str) -> str:
    """Render a website-style user turn: ``you ›`` with hanging indent."""
    cleaned = str(text or "").strip()
    lines = cleaned.splitlines() or [""]
    prefix = "  you ›  "
    indent = " " * len(prefix)
    body = "\n".join([prefix + lines[0], *(indent + ln for ln in lines[1:])])
    return f"\n{body}\n"


def format_zelyr_turn(text: str) -> str:
    """Render a website-style assistant turn: ``Zelyr. ›``."""
    return f"\n  Zelyr. ›  {str(text or '').strip()}\n"


def format_thought_duration(seconds: float) -> str:
    """Format a thinking duration compactly: ``0.8s`` below 10s, else ``12s``."""
    duration = max(0.0, float(seconds or 0.0))
    if duration < 10:
        return f"{duration:.1f}s"
    return f"{int(round(duration))}s"


def estimate_thinking_tokens(text: str) -> int:
    """Estimate reasoning tokens when the backend does not report a count."""
    return max(1, round(len(str(text or "")) / 4))


def _format_thought_body(
    text: str,
    width: int = 80,
    gutter: str = "  │ ",
) -> str:
    """Word-wrap thinking body paragraphs with a persistent ``│ `` gutter."""
    import textwrap

    wrap_width = max(20, int(width) - len(gutter) - 2)
    out_lines: list[str] = []
    for raw_line in str(text or "").rstrip().splitlines() or [""]:
        if not raw_line.strip():
            out_lines.append(gutter.rstrip())
            continue
        wrapped = textwrap.wrap(
            raw_line,
            width=wrap_width,
            break_long_words=True,
            break_on_hyphens=False,
        )
        for wline in wrapped or [""]:
            out_lines.append(f"{gutter}{wline}")
    return "\n".join(out_lines) + "\n"


def render_thinking_block(
    thinking_text: str,
    duration_seconds: float,
    tokens: Optional[int] = None,
    *,
    expanded: bool,
    streaming: bool = False,
    width: int = 80,
) -> str:
    """Render a thinking block with word-wrapped gutter and no marker/text bleed."""
    token_count = int(tokens) if tokens and int(tokens) > 0 else estimate_thinking_tokens(thinking_text)
    duration = format_thought_duration(duration_seconds)
    if streaming:
        lines = [f"\n  │ Thinking... {duration}\n"]
        if expanded and str(thinking_text or "").strip():
            lines.append(_format_thought_body(thinking_text, width=width))
        return "".join(lines)

    marker = "▾" if expanded else "▸"
    lines = [f"\n  {marker} Thought for {duration}, {token_count} tokens\n"]
    if expanded and str(thinking_text or "").strip():
        lines.append(_format_thought_body(thinking_text, width=width))
    return "".join(lines)


def format_tool_strip(
    tool_name: str,
    arguments: Any = None,
    *,
    status: str = "running",
    duration_ms: Optional[float] = None,
) -> str:
    """Render a single-line execution-tree tool row with status glyph and duration."""
    glyph = {"running": "⟳", "success": "✓", "error": "✗"}.get(status, "⟳")
    args = _compact_args(arguments)
    suffix = f"{args}  " if args else ""
    timing = f" {int(duration_ms)}ms" if duration_ms is not None else ""
    return f"\n  ├ tool  {tool_name}  {suffix}({glyph}{timing})"


def format_tool_done(tool_count: int) -> str:
    """Render the closing branch for a completed execution tree."""
    return f"\n  └ done  ({int(tool_count)} tool call{'s' if int(tool_count) != 1 else ''})"


class OverflowOnlyScrollbarMargin(ScrollbarMargin):
    """Show a scrollbar only when the wrapped content exceeds the viewport height."""

    def create_margin(self, window_render_info: Any, width: int, height: int) -> Any:
        try:
            if window_render_info.content_height <= window_render_info.window_height:
                return []
        except Exception:
            pass
        return super().create_margin(window_render_info, width, height)


class PaddingMargin(Margin):
    """Reserve a fixed number of blank columns without drawing extra glyphs."""

    def __init__(self, width: int = 1) -> None:
        self.width = max(0, int(width))

    def get_width(self, get_ui_content: Any) -> int:
        return self.width

    def create_margin(self, window_render_info: Any, width: int, height: int) -> Any:
        return [("", " " * width)] * height


def toggle_thinking_display() -> bool:
    """Toggle compact vs expanded reasoning display for the current TUI session."""
    global THINKING_EXPANDED
    THINKING_EXPANDED = not THINKING_EXPANDED
    return THINKING_EXPANDED


def format_ansi_diff_preview(diff_text: str) -> str:
    """Colorize unified diff lines (+ green, - red, @@ cyan) for terminal policy approval."""
    styled: list[str] = []
    for line in str(diff_text or "").splitlines():
        if line.startswith("@@"):
            styled.append(f"  \033[36m{line}\033[0m")
        elif line.startswith("+"):
            styled.append(f"  \033[32m{line}\033[0m")
        elif line.startswith("-"):
            styled.append(f"  \033[31m{line}\033[0m")
        elif line.startswith("... (+"):
            styled.append(f"  \033[2m{line}\033[0m")
        else:
            styled.append(f"  {line}")
    return "\n".join(styled)


def confirm_policy_decision_ui(
    policy_decision: Any,
    *,
    session_allowlist: set[str] | None = None,
    input_fn: Any = None,
    isatty_fn: Any = None,
    workspace_root: Any = None,
    output_fn: Any = None,
) -> bool:
    """Prompt for a REQUIRE_CONFIRMATION decision before tool dispatch.

    Returns True for ``y``/``a`` and False for ``n``, Esc, EOF, or non-TTY.
    ``a`` adds the tool to the session-scoped allowlist.
    """
    tool_id = str(getattr(policy_decision, "tool_id", "") or "")
    if session_allowlist is not None and tool_id in session_allowlist:
        return True
    tty_check = isatty_fn if isatty_fn is not None else (lambda: sys.stdin.isatty())
    try:
        if not tty_check():
            return False
    except Exception:
        return False
    from zelyr.cli.repl import format_policy_confirmation
    from zelyr.engine.execution_policy import build_file_edit_diff_preview

    emit = output_fn if output_fn is not None else print
    emit(f"\n[Policy confirmation] {format_policy_confirmation(policy_decision)}")
    norm_args = (
        getattr(policy_decision, "normalized_arguments", None)
        or getattr(policy_decision, "arguments", None)
        or {}
    )
    diff_preview = build_file_edit_diff_preview(
        tool_id,
        norm_args,
        workspace_root=workspace_root if workspace_root is not None else Path.cwd(),
    )
    if diff_preview:
        emit(format_ansi_diff_preview(diff_preview))
    emit("  [y]es approve once · [a]lways allow this tool for this session · [n]o deny")
    ask = input_fn if input_fn is not None else input
    try:
        ans = str(ask("  Approve exact action? [y/a/N]: ") or "").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if ans in ("y", "yes", "approve"):
        return True
    if ans in ("a", "always", "session", "allow"):
        if session_allowlist is not None and tool_id:
            session_allowlist.add(tool_id)
        return True
    return False

# ---------------------------------------------------------------------------

class CognitiveLexer(Lexer):
    def lex_document(self, document):
        lines = document.lines
        line_styles = []
        in_thought = False
        
        for line in lines:
            fragments = []
            rest = line
            stripped = line.strip()
            leading = line[: len(line) - len(line.lstrip())]

            # Website-style transcript prefixes and execution tree rows.
            if stripped.startswith("you ›"):
                fragments.append(("", leading))
                fragments.append(("class:user_accent", "you ›"))
                fragments.append(("class:text", stripped[len("you ›"):]))
                line_styles.append(fragments)
                continue
            if stripped.startswith("Zelyr. ›"):
                fragments.append(("", leading))
                fragments.append(("class:assistant_name", "Zelyr"))
                fragments.append(("class:assistant_dot", "."))
                fragments.append(("class:assistant_name", " ›"))
                fragments.append(("class:content", stripped[len("Zelyr. ›"):]))
                line_styles.append(fragments)
                continue
            if stripped.startswith("Zelyr."):
                fragments.append(("", leading))
                fragments.append(("class:hero_text", "Zelyr"))
                fragments.append(("class:hero_dot", "."))
                fragments.append(("class:text", stripped[len("Zelyr."):]))
                line_styles.append(fragments)
                continue
            if stripped.startswith(("│ Thinking", "│ ", "▾ Thought", "▸ Thought")):
                fragments.append(("", leading))
                fragments.append(("class:thinking", stripped))
                line_styles.append(fragments)
                continue
            if stripped.startswith("Your AI."):
                fragments.append(("", leading))
                fragments.append(("class:hero_text", "Your AI."))
                fragments.append(("class:text", " Your machine. "))
                fragments.append(("class:hero_dot", "Your rules."))
                line_styles.append(fragments)
                continue
            if stripped.startswith(("/model · /context", "Tip:")):
                fragments.append(("", leading))
                fragments.append(("class:muted", stripped))
                line_styles.append(fragments)
                continue
            if stripped.startswith(("├", "└", "│")):
                fragments.append(("", leading))
                fragments.append(("class:tree", stripped))
                line_styles.append(fragments)
                continue

            while True:
                if "🚨 **[Homelab Alert]**" in rest or "🚨 [Homelab Alert]" in rest or "Homelab Alert" in rest:
                    fragments.append(("class:critical-alert", rest))
                    break
                if rest.startswith("[Webhook:") or rest.startswith("[Watcher:"):
                    fragments.append(("class:cron-alert", rest))
                    break
                from zelyr.config import resolve_tui_spinner

                sp_icon, _, _ = resolve_tui_spinner(get_config())
                if f"[{sp_icon}" in rest or "[⚙" in rest:
                    fragments.append(("class:pipeline-step", rest))
                    break
                if rest.startswith("[Cron]"):
                    fragments.append(("class:cron-alert", rest))
                    break
                if rest.startswith("[Pipeline]") or "[System]" in rest or "[Daemon" in rest:
                    fragments.append(("class:pipeline-step", rest))
                    break
                if in_thought:
                    idx = rest.find("\u200c")
                    if idx != -1:
                        fragments.append(("class:reasoning", rest[:idx+1]))
                        rest = rest[idx+1:]
                        in_thought = False
                    else:
                        fragments.append(("class:reasoning", rest))
                        break
                else:
                    idx = rest.find("\u200b")
                    if idx != -1:
                        fragments.append(("class:content", rest[:idx+1]))
                        rest = rest[idx+1:]
                        in_thought = True
                    else:
                        fragments.append(("class:content", rest))
                        break
            line_styles.append(fragments)
            
        def get_line(lineno):
            return line_styles[lineno] if lineno < len(line_styles) else [("", "")]
        return get_line

# Constants & Global State
# ---------------------------------------------------------------------------

VERSION = "v11.2"
MODEL_LABEL = "Core · MiMo-V2.6 (local) · Bazzite-Wayland"
CURRENT_EFFORT = "medium"
CURRENT_COGNITIVE_MODE = "Standard"

execution_trace: list[Any] = []
last_ai_response = ""
current_tool_status = ""
MODAL_VISIBLE: bool = False
active_modal: str | None = None
effort_index: int = 1
model_list: list[str] = []
filtered_model_list: list[str] = []
model_index: int = 0

CURRENT_SESSION_ID: str = ""
CURRENT_SESSION_TITLE: str = "New Conversation"
THINKING_EXPANDED: bool = False
THINKING_ENABLED: bool = True
THOUGHT_START: float = 0.0
ACTIVE_PROGRESS: Any = None
CURRENT_NUM_CTX: Optional[int] = None
THINKING_BLOCKS: list[dict[str, Any]] = []
RESPONSE_HISTORY: list[str] = []
TURN_TRANSCRIPTS: list[dict[str, Any]] = []
LAST_SUGGESTED_LEARN_SLUG: Optional[str] = None
PROMPT_HISTORY_STRINGS: list[str] = []
PROMPT_HISTORY_INDEX: int = 0
PROMPT_HISTORY_DRAFT: str = ""
AUTO_SCROLL: bool = True
MOUSE_CAPTURE: bool = True
SETTINGS_INDEX: int = 0
SETTINGS_EDITING: bool = False
ACTIVE_SPOTLESS_TIER: Optional[str] = None
MCP_MENU_INDEX: int = 0
MCP_MENU_ITEMS: list[dict[str, Any]] = []
GATEWAY_MENU_INDEX: int = 0
GATEWAY_QR_SESSION: Optional[dict[str, Any]] = None
GATEWAY_QR_STATUS: str = ""
GATEWAY_MENU_MESSAGE: str = ""
CONVERSATIONS: list[dict[str, Any]] = []
CONVERSATION_INDEX: int = 0
CONVERSATION_FILTER: str = ""
CONVERSATION_RENAMING: bool = False
COMMAND_FILTER: str = ""


def get_display_num_ctx() -> int:
    """Return the active display context, honoring an in-session /context override."""
    if CURRENT_NUM_CTX is not None:
        return int(CURRENT_NUM_CTX)
    try:
        return get_config().get_effective_num_ctx()
    except Exception:
        return DEFAULT_NUM_CTX

from zelyr.core.plugins import get_tui_hints
TOOL_STATE_MAP = get_tui_hints()
if not TOOL_STATE_MAP:
    TOOL_STATE_MAP = {"default": "Working..."}

COMMAND_REGISTRY: dict[str, str] = {
    "/settings": "Open the interactive settings menu",
    "/model": "Switch model",
    "/context": "Show or set context size",
    "/ollama": "Show or set the Ollama server (local or remote PC)",
    "/host": "Alias for /ollama",
    "/preset": "Save, list, or switch model and context presets",
    "/provider": "Set cloud provider (ollama/openrouter/openai/anthropic/custom)",
    "/key": "Store an API key for a cloud provider",
    "/mouse": "Toggle terminal mouse capture for native drag selection",
    "/vim": "Toggle Vim keybindings (on/off)",
    "/skills": "List installed PC skill playbooks",
    "/skill": "Manage SKILL.md playbooks (list, show, match, replay, export, import, new, remove)",
    "/memory": "Show MEMORY.md profile budget and usage",
    "/usage": "Show session token counts and local/cloud cost estimate (/usage [reset])",
    "/flow": "Run declarative event-driven workflows (/flow [list|new <name>|generate <prompt>|run <name>|history])",
    "/briefing": "Executive workstation briefing (goals, approvals, heartbeat, git)",
    "/fix": "Run a bounded self-repair loop (/fix <issue>)",
    "/init": "Bootstrap SOUL.md, HEARTBEAT.md, and starter workflows",
    "/goal": "Manage durable multi-step goals (/goal [list|add <title>|step <id>])",
    "/distill": "Distill durable user facts from this session into MEMORY.md",
    "/approvals": "List pending remote policy approval tickets",
    "/approve": "Approve and execute a pending tool call (/approve <apr_id>)",
    "/deny": "Deny a pending tool call (/deny <apr_id>)",
    "/soul": "Inspect or initialize SOUL.md persona and operating boundaries (/soul [show|init|edit-path])",
    "/heartbeat": "Inspect, initialize, or run HEARTBEAT.md proactive checks (/heartbeat [status|init|run])",
    "/recall": "Search MEMORY.md, SKILL.md playbooks, and past sessions",
    "/learn": "Distill the current session into a reusable SKILL.md playbook",
    "/routine": "Schedule, run, and inspect SKILL.md playbooks & history",
    "/mcp": "Manage stdio MCP servers (list, add, remove, probe) and presets",
    "/pty": "Inspect, launch, and control active PTY terminal sessions",
    "/gateway": "Control background mobile gateway (/gateway [status|start|stop|restart|logs|autostart on|off])",
    "/status": "Live runtime status",
    "/progress": "Multi-step plan progress",
    "/policy": "Execution policy status",
    "/undo": "Rollback last file edit",
    "/doctor": "Run readiness diagnostics",
    "/clear": "Clear the screen",
    "/stop": "Stop the active model/tool turn",
    "/resume": "Reload or switch conversation history",
    "/help": "List commands",
    "/exit": "Quit Zelyr",
    "/conversations": "Browse, switch, rename, or delete saved conversations",
    "/sessions": "Alias for /conversations",
    "/new": "Save current conversation and start a new one",
    "/save": "Save current conversation and optionally set its title",
    "/rename": "Rename the active conversation",
    "/switch": "Load a conversation by ID prefix or title",
    "/delete": "Delete a saved conversation",
    "/session": "Switch or create a session (Usage: /session <name>)",
    "/quit": "Exit Zelyr TUI",
    "/cwd": "Print the current working directory",
    "/ver": "Print the Zelyr version",
    "/copy": "Copy the last AI response to the clipboard",
    "/copymode": "Set copy scope: response only or everything incl. tools",
    "/effort": "Adjust reasoning effort tier",
    "/mode": "Cycle cognitive mode",
}

# Curated order for the slash palette. Internal/debug commands remain
# executable but stay out of the top-level autocomplete surface.
SLASH_PALETTE: tuple[tuple[str, str], ...] = tuple(
    (cmd, COMMAND_REGISTRY[cmd])
    for cmd in (
        "/settings",
        "/model",
        "/context",
        "/ollama",
        "/preset",
        "/provider",
        "/key",
        "/skills",
        "/skill",
        "/memory",
        "/usage",
        "/flow",
        "/briefing",
        "/fix",
        "/init",
        "/goal",
        "/distill",
        "/approvals",
        "/approve",
        "/deny",
        "/soul",
        "/heartbeat",
        "/recall",
        "/learn",
        "/routine",
        "/mcp",
        "/pty",
        "/gateway",
        "/status",
        "/progress",
        "/policy",
        "/undo",
        "/doctor",
        "/copymode",
        "/clear",
        "/resume",
        "/conversations",
        "/new",
        "/help",
        "/exit",
    )
)

SHORTCUT_REGISTRY: tuple[tuple[str, str], ...] = (
    ("Enter", "Send message"),
    ("Alt+Enter / Ctrl+J", "Insert a newline in the composer"),
    ("Ctrl+O", "Collapse or expand thinking blocks"),
    ("Ctrl+Y", "Copy the last turn (scope set by /copymode)"),
    ("Alt+HJKL", "Move cursor / navigate history and modals"),
    ("Ctrl+T", "Toggle thinking mode on/off"),
    ("Ctrl+N", "Start a new conversation"),
    ("Ctrl+H / Ctrl+G", "Open saved conversations"),
    ("Ctrl+M", "Open model picker"),
    ("Ctrl+P / ?", "Open command & keyboard shortcut palette"),
    ("Ctrl+L", "Clear viewport / redraw"),
    ("Esc", "Dismiss modal or cancel generation"),
    ("Ctrl+C", "Cancel generation, or exit when idle"),
)

AGENT_REGISTRY: dict[str, str] = {
    "MiMo-V2.6": "Local vision & system automation (Active)",
    "Orchestrator": "Task planner & delegator",
    "Qwen-Coder": "Code generation & review",
}

from zelyr.core.config import get_model_routing, get_cognitive_modes

_models = get_model_routing()
_cog_modes = get_cognitive_modes()

EFFORT_TIERS = []
for m_id in ["low", "medium", "balanced", "high", "max", "ultra"]:
    if m_id in _models:
        label = "ULTRA" if m_id == "ultra" else m_id
        EFFORT_TIERS.append({"id": m_id, "label": label, "category": "compute", "desc": f"Compute tier mapped to {_models[m_id]}"})

for c_id, c_data in _cog_modes.items():
    EFFORT_TIERS.append({"id": c_id, "label": c_id, "category": "cognitive", "desc": "Custom cognitive override active."})


def render_effort_modal_content() -> FormattedText:
    """Render the Claude Code-style interactive effort & cognitive slider."""
    tier = EFFORT_TIERS[effort_index]
    is_ultra = tier["id"] == "ultra"
    t_val = time.time()

    width = 80
    height = 9
    xc = width / 2
    yc = height / 2

    canvas_chars = [[" " for _ in range(width)] for _ in range(height)]

    def put_string(y: int, x: int, s: str) -> None:
        for i, c in enumerate(s):
            if x + i < width:
                canvas_chars[y][x + i] = c

    put_string(0, 2, "Faster")
    put_string(0, 39, "Smarter")

    labels = [t["label"] for t in EFFORT_TIERS]
    positions = [2, 10, 21, 30, 39, 50, 67]

    for x in range(width):
        canvas_chars[3][x] = "─"

    canvas_chars[3][47] = "┊"

    for i, p in enumerate(positions):
        label = labels[i]
        put_string(2, p, label)
        canvas_chars[3][p + len(label) // 2] = "┼"
        if i == effort_index:
            canvas_chars[4][p + len(label) // 2] = "▲"

    put_string(6, 2, tier["desc"])
    put_string(8, 2, "←/→ to adjust · Enter to confirm · Esc to cancel")

    fragments = []
    for y in range(height):
        for x in range(width):
            c = canvas_chars[y][x]

            if is_ultra:
                dist = math.sqrt((2 * (x - xc)) ** 2 + (y - yc) ** 2)
                intensity = math.sin(dist * 0.6 - t_val * 5.0)
                if intensity < -0.5:
                    bg = "bg:#1a0033"
                elif intensity < 0:
                    bg = "bg:#4b0082"
                elif intensity < 0.5:
                    bg = "bg:#9932cc"
                else:
                    bg = "bg:#d8b4fe"
            else:
                bg = ""

            fg = "fg:#ffffff"
            for i, p in enumerate(positions):
                label = labels[i]
                if y == 2 and p <= x < p + len(label):
                    if i == effort_index:
                        if label == "ULTRA":
                            fg = "fg:#ff55ff bold"
                        elif i > 4:
                            fg = "fg:#ffff00 bold"
                        else:
                            fg = "fg:#a78bfa bold"
                    else:
                        fg = "fg:#666666"

            if y == 3:
                fg = "fg:#888888" if not is_ultra else "fg:#ff77ff bold"
            if y == 4 and c == "▲":
                fg = "fg:#ffffff bold"
            if y == 8:
                fg = "fg:#888888"

            style = f"{fg} {bg}".strip()
            fragments.append((style, c))
        if y < height - 1:
            fragments.append(("", "\n"))

    return FormattedText(fragments)



class SlashCommandCompleter(Completer):
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        word = text.split()[-1] if text.split() else text
        if word.startswith('/'):
            query = word.lower()
            for cmd, desc in SLASH_PALETTE:
                if cmd.startswith(query):
                    yield Completion(
                        cmd,
                        start_position=-len(word),
                        display=cmd,
                        display_meta=desc
                    )


# ---------------------------------------------------------------------------
# Antigravity-style slash menu + usage telemetry renderers
# ---------------------------------------------------------------------------
SLASH_MENU_MAX_ROWS = 6
SESSION_USAGE: Dict[str, Any] = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_tokens": 0,
    "turns": 0,
    "estimated": False,
}
# Unified dismissible overlay (Context Usage / Token & Cost Usage).
active_overlay_title: Optional[str] = None
active_overlay_content: Optional[List[Tuple[str, str]]] = None
# Backwards-compatible alias used by older tests/callers.
CONTEXT_CARD_LINES: Optional[List[Tuple[str, str]]] = None

SLASH_MENU_WIDTH = 58
OVERLAY_WIDTH = 80
OVERLAY_INNER_WIDTH = OVERLAY_WIDTH - 2


def _cw(text: str) -> int:
    return get_cwidth(str(text))


def _pad_cells(text: str, width: int) -> str:
    """Pad text with spaces to an exact terminal cell width."""
    text = str(text)
    current = _cw(text)
    if current >= width:
        return text
    return text + " " * (width - current)


def _truncate_cells(text: str, width: int) -> str:
    """Truncate text to at most ``width`` terminal cells."""
    text = str(text)
    if _cw(text) <= width:
        return text
    out = ""
    used = 0
    for ch in text:
        cw = _cw(ch)
        if used + cw > width:
            break
        out += ch
        used += cw
    return out


_FORMATTED_TEXT_REPR_RE = re.compile(r"FormattedText\(")


def _strip_formatted_text_repr(text: str) -> str:
    """Defensively unwrap a previously-stringified ``FormattedText([...])`` repr."""
    text = str(text or "")
    if "FormattedText(" not in text:
        return text
    parts = re.findall(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"", text)
    joined = "".join(first or second for first, second in parts)
    return joined or _FORMATTED_TEXT_REPR_RE.sub("", text)


def _plain_meta(meta: Any) -> str:
    """Extract plain text from str / FormattedText / fragment display_meta."""
    if meta is None:
        return ""
    if isinstance(meta, str):
        return _strip_formatted_text_repr(meta).strip()
    try:
        text = fragment_list_to_text(to_formatted_text(meta))
    except Exception:
        text = str(meta)
    return _strip_formatted_text_repr(text).strip()


def _menu_item_pair(item: Any) -> Tuple[str, str]:
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return str(item[0]), _plain_meta(item[1])
    cmd = getattr(item, "text", None) or getattr(item, "display", None) or item
    return str(cmd).strip(), _plain_meta(getattr(item, "display_meta", ""))


def render_slash_menu(
    items: List[Any],
    selected_index: int,
    *,
    max_rows: int = SLASH_MENU_MAX_ROWS,
) -> "FormattedText":
    """Render the bordered slash-command popup with active row, overflow, and hints."""
    pairs = [_menu_item_pair(item) for item in (items or [])]
    pairs = [(cmd, desc) for cmd, desc in pairs if cmd]
    if not pairs:
        return FormattedText([])
    total = len(pairs)
    index = max(0, min(int(selected_index), total - 1))
    start = 0
    if total > max_rows:
        start = max(0, min(index - max_rows // 2, total - max_rows))
    end = min(total, start + max_rows)
    cmd_width = max(12, min(max(_cw(cmd) for cmd, _ in pairs), 24))
    desc_width = SLASH_MENU_WIDTH - 2 - 2 - cmd_width - 2

    lines: List[Tuple[str, str]] = []
    title = "╭─ Commands "
    lines.append(
        ("class:slash-menu.border", title + "─" * (SLASH_MENU_WIDTH - _cw(title) - 1) + "╮\n")
    )
    for pos in range(start, end):
        cmd, desc = pairs[pos]
        is_active = pos == index
        marker = "> " if is_active else "  "
        row_style = "class:slash-menu.active" if is_active else "class:slash-menu.row"
        cmd_style = "class:slash-menu.active.cmd" if is_active else "class:slash-menu.cmd"
        desc_style = "class:slash-menu.active.desc" if is_active else "class:slash-menu.desc"
        inner = (
            marker
            + _pad_cells(_truncate_cells(cmd, cmd_width), cmd_width)
            + "  "
            + _pad_cells(_truncate_cells(desc, desc_width), desc_width)
        )
        lines.append(("class:slash-menu.border", "│"))
        lines.append((row_style, marker))
        lines.append((cmd_style, inner[2 : 2 + cmd_width]))
        lines.append(("class:slash-menu.border", "  "))
        lines.append((desc_style, inner[2 + cmd_width + 2 :]))
        lines.append(("class:slash-menu.border", "│\n"))
    if end < total:
        more_text = _pad_cells(f"  ↓ {total - end} more", SLASH_MENU_WIDTH - 2)
        lines.append(("class:slash-menu.more", "│" + more_text + "│\n"))
    lines.append(("class:slash-menu.border", "├" + "─" * (SLASH_MENU_WIDTH - 2) + "┤\n"))
    hint = _pad_cells(
        " ↑/↓ Navigate · enter Select · tab Complete · esc Close", SLASH_MENU_WIDTH - 2
    )
    lines.append(("class:slash-menu.hint", "│" + hint + "│\n"))
    lines.append(("class:slash-menu.border", "╰" + "─" * (SLASH_MENU_WIDTH - 2) + "╯"))
    return FormattedText(lines)


def _context_breakdown(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    ctx = snapshot.get("context") or {}
    max_tokens = int(snapshot.get("num_ctx") or 0) or 1
    used = max(0, int(ctx.get("total_estimated_tokens") or 0))
    system = max(0, int(ctx.get("system_prompt_tokens") or 0))
    messages = max(0, int((snapshot.get("conversation") or {}).get("estimated_tokens") or 0))
    if system + messages > used:
        used = system + messages
    tools = max(0, used - system - messages)
    free = max(0, max_tokens - used)
    return {
        "max_tokens": max_tokens,
        "used": used,
        "system": system,
        "messages": messages,
        "tools": tools,
        "free": free,
        "pct": (used / max_tokens * 100.0) if max_tokens else 0.0,
    }


def _context_cells(breakdown: Dict[str, Any], total_cells: int = 100) -> List[str]:
    max_tokens = max(1, int(breakdown["max_tokens"]))
    counts = {
        "system": max(0, round(breakdown["system"] / max_tokens * total_cells)),
        "messages": max(0, round(breakdown["messages"] / max_tokens * total_cells)),
        "tools": max(0, round(breakdown["tools"] / max_tokens * total_cells)),
    }
    overflow = counts["system"] + counts["messages"] + counts["tools"] - total_cells
    if overflow > 0:
        for key in ("tools", "messages", "system"):
            take = min(counts[key], overflow)
            counts[key] -= take
            overflow -= take
            if overflow <= 0:
                break
    free = max(0, total_cells - counts["system"] - counts["messages"] - counts["tools"])
    cells = (
        ["system"] * counts["system"]
        + ["messages"] * counts["messages"]
        + ["tools"] * counts["tools"]
        + ["free"] * free
    )
    return cells[:total_cells] + ["free"] * max(0, total_cells - len(cells))


_CONTEXT_GLYPHS = {"system": "▪", "messages": "▪", "tools": "▪", "free": "▫"}
_CONTEXT_STYLES = {
    "system": "class:ctx.system",
    "messages": "class:ctx.messages",
    "tools": "class:ctx.tools",
    "free": "class:ctx.free",
}


def _format_overlay(
    title: str,
    content: List[List[Tuple[str, str]]],
) -> List[Tuple[str, str]]:
    """Wrap inner content lines in a uniform-width bordered overlay card."""
    width = OVERLAY_WIDTH
    inner_width = width - 2
    top_prefix = f"╭─ {title} "
    top = top_prefix + "─" * max(0, width - _cw(top_prefix) - 1) + "╮"
    out: List[Tuple[str, str]] = [("class:ctx.border", top + "\n")]
    for frags in content:
        frags = list(frags)
        used = sum(_cw(text) for _style, text in frags)
        if used < inner_width:
            frags.append(("", " " * (inner_width - used)))
        elif used > inner_width:
            trimmed: List[Tuple[str, str]] = []
            remaining = inner_width
            for style, text in frags:
                if remaining <= 0:
                    break
                piece = _truncate_cells(text, remaining)
                trimmed.append((style, piece))
                remaining -= _cw(piece)
            frags = trimmed
        out.append(("class:ctx.border", "│"))
        out.extend(frags)
        out.append(("class:ctx.border", "│\n"))
    out.append(("class:ctx.border", "╰" + "─" * (width - 2) + "╯"))
    return out


def render_context_usage_card(snapshot: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Render the two-column Context Usage overlay (10x10 token grid + breakdown)."""
    b = _context_breakdown(snapshot)
    cells = _context_cells(b)
    model = str(snapshot.get("model") or "unknown")
    kv = snapshot.get("kv_cache") or {}
    cache_state = "warm" if kv.get("cache_warm") else "cold"

    right_rows: List[Tuple[str, str]] = [
        ("class:ctx.title", f"{model} · {b['used']:,}/{b['max_tokens']:,} tokens ({b['pct']:.0f}%)"),
        ("class:ctx.muted", f"cache={cache_state}"),
        ("", ""),
        ("class:ctx.system", f"● System & Memory  {b['system']:,} tokens"),
        ("class:ctx.messages", f"● Messages         {b['messages']:,} tokens"),
        ("class:ctx.tools", f"● Tool calls       {b['tools']:,} tokens"),
        ("class:ctx.free", f"□ Free space       {b['free']:,} tokens"),
        ("", ""),
        ("class:ctx.muted", "Related: /usage · /memory · /skill"),
        ("class:ctx.muted", "esc Close"),
    ]

    grid_width = 20
    gap = 3
    right_width = OVERLAY_INNER_WIDTH - grid_width - gap
    content: List[List[Tuple[str, str]]] = []
    for row in range(10):
        frags: List[Tuple[str, str]] = []
        for ch in cells[row * 10 : row * 10 + 10]:
            frags.append((_CONTEXT_STYLES[ch], _CONTEXT_GLYPHS[ch] + " "))
        frags.append(("", " " * gap))
        right_style, right_text = right_rows[row]
        frags.append((right_style, _truncate_cells(right_text, right_width)))
        content.append(frags)
    return _format_overlay("Context Usage", content)


def render_usage_overlay(report: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Render the Token & Cost Usage overlay card (local free vs cloud USD)."""
    usage = report.get("usage") or {}
    lines: List[List[Tuple[str, str]]] = [
        [
            ("class:ctx.title", f"{report.get('provider')} / {report.get('model')}"),
            ("class:ctx.muted", f"   turns={usage.get('turns', 0)}"),
        ],
        [
            (
                "class:ctx.muted",
                f"Prompt {int(usage.get('prompt_tokens', 0)):,}   "
                f"Completion {int(usage.get('completion_tokens', 0)):,}   "
                f"Cached {int(usage.get('cached_tokens', 0)):,}",
            )
        ],
        [
            (
                "class:ctx.title",
                f"Total: {int(usage.get('total_tokens', 0)):,} tokens",
            )
        ],
        [("", "")],
    ]
    if report.get("mode") == "local":
        lines.append([("class:ctx.system", str(report.get("message") or ""))])
    else:
        cost = report.get("cost") or {}
        lines.extend(
            [
                [("class:ctx.messages", f"Prompt cost:     ${cost.get('prompt_cost', 0.0):.4f}")],
                [
                    (
                        "class:ctx.messages",
                        f"Completion cost: ${cost.get('completion_cost', 0.0):.4f}",
                    )
                ],
                [
                    (
                        "class:ctx.tools",
                        f"Cached savings:  ${cost.get('cached_savings', 0.0):.4f}",
                    )
                ],
                [
                    (
                        "class:ctx.title",
                        f"Estimated session total (${cost.get('total', 0.0):.4f})",
                    )
                ],
            ]
        )
        if report.get("fallback_note"):
            lines.append([("class:ctx.muted", str(report["fallback_note"]))])
    lines.append([("", "")])
    lines.append([("class:ctx.muted", "Related: /context · /memory · /skill")])
    lines.append([("class:ctx.muted", "esc Close")])
    return _format_overlay("Token & Cost Usage", lines)


def render_context_usage_card_text(snapshot: Dict[str, Any]) -> str:
    """Plain-text variant of the Context Usage card for the inline REPL."""
    return "".join(text for _style, text in render_context_usage_card(snapshot))


def context_card_plain(snapshot: Dict[str, Any]) -> str:
    return render_context_usage_card_text(snapshot)


def show_overlay(title: str, content: List[Tuple[str, str]]) -> None:
    """Show a single mutually-exclusive overlay card (replaces any open card)."""
    global active_overlay_title, active_overlay_content, CONTEXT_CARD_LINES
    active_overlay_title = title
    active_overlay_content = content
    CONTEXT_CARD_LINES = content


def close_overlay() -> bool:
    """Dismiss the active overlay card; returns True when one was open."""
    global active_overlay_title, active_overlay_content, CONTEXT_CARD_LINES
    was_open = active_overlay_content is not None or CONTEXT_CARD_LINES is not None
    active_overlay_title = None
    active_overlay_content = None
    CONTEXT_CARD_LINES = None
    return was_open


def close_context_card() -> bool:
    """Backwards-compatible alias for :func:`close_overlay`."""
    return close_overlay()


def open_context_card(snapshot: Dict[str, Any]) -> None:
    show_overlay("Context Usage", render_context_usage_card(snapshot))


def open_usage_overlay(report: Dict[str, Any]) -> None:
    show_overlay("Token & Cost Usage", render_usage_overlay(report))


def record_session_usage(usage: Optional[Dict[str, Any]], *, estimated: bool = False) -> None:
    """Accumulate one completed turn's token usage into the session totals."""
    data = usage or {}
    try:
        SESSION_USAGE["prompt_tokens"] += max(0, int(data.get("prompt_tokens") or 0))
        SESSION_USAGE["completion_tokens"] += max(0, int(data.get("completion_tokens") or 0))
        SESSION_USAGE["cached_tokens"] += max(0, int(data.get("cached_tokens") or 0))
    except (TypeError, ValueError):
        pass
    SESSION_USAGE["turns"] += 1
    SESSION_USAGE["estimated"] = bool(SESSION_USAGE.get("estimated")) or bool(estimated)


def reset_session_usage() -> None:
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "turns"):
        SESSION_USAGE[key] = 0
    SESSION_USAGE["estimated"] = False


def _resolve_active_spotless_badge(cfg: Any = None) -> str:
    """Return active Spotless badge (e.g. ``spotless:4b``) or empty string."""
    if ACTIVE_SPOTLESS_TIER:
        return f"spotless:{ACTIVE_SPOTLESS_TIER}"
    try:
        from zelyr.tools.mcp_client import get_mcp_servers

        servers = get_mcp_servers(cfg if cfg is not None else get_config())
        spec = servers.get("spotless")
        if isinstance(spec, dict) and not spec.get("disabled"):
            tier = str((spec.get("env") or {}).get("SPOTLESS_TIER") or "4b").strip().lower()
            return f"spotless:{tier}"
    except Exception:
        pass
    return ""


def _format_model_status(model: str, spotless_badge: str = "") -> str:
    """Format footer model readout including active Spotless companion badge."""
    base = str(model or "unknown")
    return f"{base} + {spotless_badge}" if spotless_badge else base


def _build_mcp_menu_items(cfg: Any = None) -> list[dict[str, Any]]:
    """Build interactive /mcp modal rows (configured servers, built-in presets, custom)."""
    from zelyr.tools.mcp_client import get_mcp_servers, list_mcp_presets

    eff_cfg = cfg if cfg is not None else get_config()
    servers = get_mcp_servers(eff_cfg)
    items: list[dict[str, Any]] = []
    for name, spec in servers.items():
        disabled = bool(spec.get("disabled")) if isinstance(spec, dict) else False
        state_lbl = "off" if disabled else "on"
        items.append({"kind": "server", "name": str(name), "label": f"[server:{state_lbl}] {name}", "action": "probe"})
        items.append({"kind": "remove", "name": str(name), "label": f"  └ Remove {name}", "action": "remove"})
    for preset in list_mcp_presets():
        if preset in servers:
            continue
        items.append({"kind": "preset", "name": str(preset), "label": f"[preset] + Add {preset}", "action": "add_preset"})
    items.append({"kind": "custom", "name": "", "label": "+ Add custom server…", "action": "custom"})
    return items


def render_mcp_modal_content(modal_width: Optional[int] = None) -> FormattedText:
    """Render width-safe interactive /mcp picker modal."""
    if modal_width is None:
        try:
            cols = get_app().output.get_size().columns
            modal_width = max(30, min(80, cols - 4))
        except Exception:
            modal_width = 76
    inner_width = max(24, int(modal_width) - 2)
    narrow = inner_width < 64
    items = MCP_MENU_ITEMS or _build_mcp_menu_items()
    total = len(items)
    cur = max(0, min(MCP_MENU_INDEX, max(0, total - 1)))

    lines: list[tuple[str, str]] = [
        ("class:modal-text", _fit_modal_line("  MCP Servers & Built-in Presets:", inner_width)),
        ("class:modal-text", _fit_modal_line("", inner_width)),
    ]
    max_vis = 8
    start = max(0, min(cur - max_vis + 1, max(0, total - max_vis)))
    end = min(total, start + max_vis)
    if start > 0:
        lines.append(("class:reasoning", _fit_modal_line(f"  ↑ {start} more above", inner_width)))
    for i in range(start, end):
        item = items[i]
        selected = i == cur
        prefix = "  ▶ " if selected else "    "
        style = "class:input-field" if selected else "class:modal-text"
        lines.append((style, _fit_modal_line(f"{prefix}{item['label']}", inner_width)))
    if end < total:
        lines.append(("class:reasoning", _fit_modal_line(f"  ↓ {total - end} more below", inner_width)))
    lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
    if narrow:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ or j/k Select · Enter Run", inner_width)))
        lines.append(("class:reasoning", _fit_modal_line("  Esc Close", inner_width)))
    else:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ or j/k Select · Enter Run · Esc Close", inner_width)))
    return FormattedText(lines)


def _gateway_menu_actions(running: bool, has_qr: bool) -> list[dict[str, str]]:
    toggle_label = "Turn Gateway Off" if running else "Turn Gateway On (LAN/Tailscale)"
    qr_label = "Regenerate Pairing QR" if has_qr else "Show Pairing QR"
    return [
        {"action": "toggle", "label": toggle_label},
        {"action": "qr", "label": qr_label},
        {"action": "refresh", "label": "Refresh Status"},
    ]


def render_gateway_modal_content(
    modal_width: Optional[int] = None,
    modal_height: Optional[int] = None,
    *,
    status_snapshot: Optional[dict[str, Any]] = None,
    host_info: Optional[dict[str, str]] = None,
    qr_session: Optional[dict[str, Any]] = None,
    qr_status: Optional[str] = None,
) -> FormattedText:
    """Render width-safe interactive /gateway modal with live QR + 3-number match."""
    import sys as _sys
    from zelyr.engine.gateway import render_qr_terminal, resolve_reachable_gateway_host
    from zelyr.engine.gateway_daemon import get_gateway_daemon_status

    if modal_width is None or modal_height is None:
        try:
            sz = get_app().output.get_size()
            cols, rows = sz.columns, sz.rows
        except Exception:
            cols, rows = 80, 30
        if modal_width is None:
            modal_width = max(30, min(80, cols - 4))
        if modal_height is None:
            modal_height = max(12, min(32, rows - 4))

    inner_width = max(24, int(modal_width) - 2)
    narrow = inner_width < 64
    snap = status_snapshot if status_snapshot is not None else get_gateway_daemon_status()
    running = bool(snap.get("running"))
    port = int(snap.get("port") or 41146)
    hinfo = host_info if host_info is not None else resolve_reachable_gateway_host(port)
    bind_host = str(snap.get("host") or "127.0.0.1")
    scope = hinfo.get("scope", "Local only") if bind_host != "127.0.0.1" else "Local only"
    adv_url = str(hinfo.get("url") or f"http://127.0.0.1:{port}")
    eff_qr = qr_session if qr_session is not None else GATEWAY_QR_SESSION
    eff_qr_status = qr_status if qr_status is not None else (GATEWAY_QR_STATUS or "pending")

    state_txt = f"ON (pid={snap.get('pid')})" if running else "OFF"
    state_style = "class:status_ok" if running else "class:muted"
    lines: list[tuple[str, str]] = [
        (state_style, _fit_modal_line(f"  Gateway: {state_txt}  ·  Scope: {scope}", inner_width)),
        ("class:modal-text", _fit_modal_line(f"  URL: {adv_url}", inner_width)),
        ("class:modal-text", _fit_modal_line("", inner_width)),
    ]

    actions = _gateway_menu_actions(running, eff_qr is not None)
    cur = max(0, min(GATEWAY_MENU_INDEX, len(actions) - 1))
    for i, item in enumerate(actions):
        selected = i == cur
        prefix = "  ▶ " if selected else "    "
        style = "class:input-field" if selected else "class:modal-text"
        lines.append((style, _fit_modal_line(f"{prefix}{item['label']}", inner_width)))

    if running and bind_host != "127.0.0.1" and _sys.platform.startswith("linux"):
        fw_hint = f"  Tip: if blocked, allow TCP {port} on tailscale0/LAN."
        lines.append(("class:reasoning", _fit_modal_line(fw_hint, inner_width)))

    if GATEWAY_MENU_MESSAGE:
        lines.append(("class:system-alert", _fit_modal_line(f"  {GATEWAY_MENU_MESSAGE}", inner_width)))

    if eff_qr and eff_qr.get("qr_uri"):
        target = str(eff_qr.get("target_number") or eff_qr.get("code") or "")
        rem = max(0, int(eff_qr.get("expires_at", 0)) - int(time.time())) if eff_qr.get("expires_at") else int(eff_qr.get("expires_in") or 180)
        lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
        lines.append(("class:system-alert", _fit_modal_line(f"  Target Number: {target}  ·  {eff_qr_status}  ·  {rem}s", inner_width)))
        qr_ascii = render_qr_terminal(str(eff_qr["qr_uri"]))
        qr_lines = qr_ascii.splitlines() if qr_ascii else []
        qr_w = max((len(ql) for ql in qr_lines), default=0)
        if qr_lines and qr_w + 2 <= inner_width and int(modal_height) >= len(qr_lines) + 12:
            for ql in qr_lines:
                lines.append(("class:modal-text", _fit_modal_line("  " + ql, inner_width)))
        else:
            lines.append(("class:reasoning", _fit_modal_line("  (Widen terminal to render QR matrix)", inner_width)))
            lines.append(("class:modal-text", _fit_modal_line(f"  URI: {eff_qr['qr_uri']}", inner_width)))

    lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
    if narrow:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ or j/k Select · Enter Run", inner_width)))
        lines.append(("class:reasoning", _fit_modal_line("  Esc Close", inner_width)))
    else:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ or j/k Select · Enter Run · Esc Close", inner_width)))
    return FormattedText(lines)


def _fit_modal_line(text: str, inner_width: int) -> str:
    """Truncate/pad one modal line so it never overflows borders or bleeds background text."""
    w = max(16, int(inner_width))
    clean = text.replace("\n", "")
    if len(clean) > w:
        clean = clean[: w - 1] + "…"
    return clean.ljust(w) + "\n"


def render_model_modal_content(modal_width: Optional[int] = None) -> FormattedText:
    if modal_width is None:
        try:
            cols = get_app().output.get_size().columns
            modal_width = max(30, min(100, cols - 4))
        except Exception:
            modal_width = 76
    inner_width = max(24, int(modal_width) - 2)
    narrow = inner_width < 68

    lines: list[tuple[str, str]] = []
    lines.append(("class:modal-text", _fit_modal_line("  Available Models:", inner_width)))

    visible_count = 7
    if not filtered_model_list:
        lines.append(("class:reasoning", _fit_modal_line("    No models found.", inner_width)))
        for _ in range(visible_count - 1):
            lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
    else:
        start_idx = max(0, min(model_index - visible_count // 2, len(filtered_model_list) - visible_count))
        end_idx = min(len(filtered_model_list), start_idx + visible_count)

        for i in range(start_idx, end_idx):
            name = filtered_model_list[i]
            prefix = "  ▶ " if i == model_index else "    "
            active_spot = _resolve_active_spotless_badge()
            if str(name).startswith("spotless:"):
                tag = " [● Active]" if name == active_spot else " [vision-action]"
            else:
                tag = ""
            style = "class:input-field" if i == model_index else "class:modal-text"
            lines.append((style, _fit_modal_line(f"{prefix}{name}{tag}", inner_width)))

        for _ in range(visible_count - (end_idx - start_idx)):
            lines.append(("class:modal-text", _fit_modal_line("", inner_width)))

    lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
    lines.append(("class:modal-text", _fit_modal_line("  Effort Tier:", inner_width)))

    short_labels = {"low": "low", "medium": "med", "balanced": "bal", "high": "hi", "max": "max", "ultra": "MAX"}
    sep = "-" if narrow else "---"
    parts: list[str] = []
    for i, t in enumerate(EFFORT_TIERS):
        lbl = short_labels.get(str(t["id"]).lower(), str(t["label"])) if narrow else str(t["label"])
        parts.append(f"[{lbl}]" if i == effort_index else f" {lbl} ")
    slider_str = "  " + sep.join(parts)
    lines.append(("class:system-alert", _fit_modal_line(slider_str, inner_width)))
    lines.append(("class:modal-text", _fit_modal_line("", inner_width)))

    if narrow:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ Model · ←/→ Effort", inner_width)))
        lines.append(("class:reasoning", _fit_modal_line("  Enter Confirm · Esc Cancel", inner_width)))
    else:
        lines.append(
            ("class:reasoning", _fit_modal_line("  ↑/↓: Model · ←/→: Effort Tier · Enter: Confirm · Esc: Cancel", inner_width))
        )

    return FormattedText(lines)

def _relative_timestamp(value: Any) -> str:
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = max(0, int(time.time() - dt.timestamp()))
    except Exception:
        return "recently"
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _build_tui_style(transparent: bool = True) -> Style:
    """Build prompt_toolkit Style with optional true terminal transparency (``bg:default``)."""
    base_bg = "bg:default" if transparent else "bg:#11121a"
    surface_bg = "bg:default" if transparent else "bg:#191a26"
    return Style.from_dict({
        "": f"{base_bg} #e6e6f0",
        "canvas": f"{base_bg} #e6e6f0",
        "header": f"{base_bg} #e6e6f0",
        "brand": "#e6e6f0 bold",
        "brand_dot": "#a78bfa bold",
        "accent": "#a78bfa bold",
        "text": "#e6e6f0",
        "body": "#d4d4dc",
        "muted": "#9a9ab2",
        "border": "#33364d",
        "border_focused": "#a78bfa",
        "composer.focused": f"{surface_bg} #a78bfa",
        "surface": f"{surface_bg} #e6e6f0",
        "pill": f"{surface_bg} #e6e6f0",
        "pill_border": "#33364d",
        "status_ok": "#34d399",
        "warning": "#fbbf24",
        "error": "#f87171",
        "hero_text": "#e6e6f0 bold",
        "hero_dot": "#a78bfa bold",
        "user_accent": "#a78bfa bold",
        "assistant_name": "#e6e6f0 bold",
        "assistant_dot": "#a78bfa bold",
        "tree": "#9a9ab2",
        "thinking": "#6c7089 italic",
        "chat-history": f"{base_bg} #d4d4dc",
        "input-field": f"{surface_bg} #e6e6f0 bold",
        "footer": f"{base_bg} #9a9ab2",
        "composer": f"{surface_bg} #a78bfa",
        "modal": f"{surface_bg} #d4d4dc",
        "modal-frame": "#33364d",
        "modal-text": "#d4d4dc",
        "reasoning": "#9a9ab2 italic",
        "system-alert": "#a78bfa bold",
        "pipeline-step": "#a78bfa",
        "cron-alert": "#fbbf24 bold",
        "critical-alert": "#f87171 bold",
        "content": "#d4d4dc",
        # Command palette.
        "completion-menu": f"{surface_bg} #e6e6f0",
        "completion-menu.completion": f"{surface_bg} #9a9ab2",
        "completion-menu.completion.current": "bg:#26233a #a78bfa bold",
        "completion-menu.meta.completion": f"{surface_bg} #71718a",
        "completion-menu.meta.completion.current": "bg:#26233a #c4b5fd",
        # Bordered slash-command overlay.
        "slash-menu": base_bg,
        "slash-menu.border": f"{base_bg} #565f89",
        "slash-menu.row": f"{base_bg} #9a9ab2",
        "slash-menu.active": "bg:#1f2335 #7dcfff bold",
        "slash-menu.cmd": f"{base_bg} #e6e6f0",
        "slash-menu.active.cmd": "bg:#1f2335 #7dcfff bold",
        "slash-menu.desc": f"{base_bg} #71718a",
        "slash-menu.active.desc": "bg:#1f2335 #c4b5fd",
        "slash-menu.more": f"{base_bg} #7aa2f7",
        "slash-menu.hint": f"{base_bg} #565f89 italic",
        # Visual context-usage card.
        "ctx.card": base_bg,
        "ctx.border": f"{base_bg} #565f89",
        "ctx.title": f"{base_bg} #7dcfff bold",
        "ctx.muted": f"{base_bg} #71718a",
        "ctx.system": f"{base_bg} #7aa2f7",
        "ctx.messages": f"{base_bg} #9ece6a",
        "ctx.tools": f"{base_bg} #e0af68",
        "ctx.free": f"{base_bg} #414868",
        "scrollbar.background": surface_bg,
        "scrollbar.button": "bg:#33364d",
    })


def _settings_rows() -> list[tuple[str, str]]:
    cfg = get_config()
    host = cfg.get_effective_ollama_base_url()
    host_label = "local" if "127.0.0.1:11434" in host else host.replace("http://", "").replace("https://", "")
    presets = getattr(cfg, "model_presets", {}) or {}
    active_preset = str(getattr(cfg, "active_preset", "") or "")
    preset_label = active_preset or ("custom" if presets else "none")
    if presets:
        preset_label = f"{preset_label} ({len(presets)} saved)"
    gw_auto_label = "off"
    try:
        from zelyr.engine.gateway_daemon import get_gateway_autostart_status

        gw_auto = get_gateway_autostart_status()
        gw_auto_label = "on" if gw_auto.get("enabled") else "off"
    except Exception:
        pass
    return [
        ("Keybindings", "Alt+HJKL" if getattr(cfg, "vim_mode", False) else "Standard"),
        ("Policy Mode", str(getattr(cfg, "execution_policy_mode", "conservative") or "conservative")),
        ("Thinking Mode", "on" if THINKING_ENABLED else "off"),
        ("Thought Blocks", "expanded" if THINKING_EXPANDED else "collapsed"),
        ("Context Window", format_num_ctx_short(cfg.get_effective_num_ctx())),
        ("Provider", str(getattr(cfg, "provider", "ollama") or "ollama")),
        ("Model", str(getattr(cfg, "ollama_model", "unknown"))),
        ("Ollama Host", host_label),
        ("Mouse Capture", "on" if MOUSE_CAPTURE else "off"),
        ("Copy Mode", copy_mode_label(getattr(cfg, "copy_mode", COPY_MODE_RESPONSE))),
        ("Active Preset", preset_label),
        ("Spinner Preset", str(getattr(getattr(cfg, "tui", None), "spinner", "braille") or "braille")),
        ("Accent", str(getattr(getattr(cfg, "tui", None), "accent", "#a78bfa") or "#a78bfa")),
        ("Gateway Auto-Start", gw_auto_label),
        ("Transparent TUI", "on" if bool(getattr(getattr(cfg, "tui", None), "transparent", True)) else "off"),
    ]


def _apply_settings_toggle(direction: int = 1, orchestrator: Any = None) -> None:
    global THINKING_ENABLED, THINKING_EXPANDED, CURRENT_NUM_CTX, MOUSE_CAPTURE, SETTINGS_INDEX, SETTINGS_EDITING
    cfg = get_config()
    row = SETTINGS_INDEX % len(_settings_rows())
    if row == 0:
        cfg.vim_mode = not bool(getattr(cfg, "vim_mode", False))
    elif row == 1:
        modes = ["conservative", "balanced", "autopilot"]
        cur = str(getattr(cfg, "execution_policy_mode", "conservative") or "conservative").lower()
        idx = modes.index(cur) if cur in modes else 0
        cfg.execution_policy_mode = modes[(idx + direction) % len(modes)]
    elif row == 2:
        THINKING_ENABLED = not THINKING_ENABLED
        cfg.show_thinking = THINKING_ENABLED
    elif row == 3:
        THINKING_EXPANDED = not THINKING_EXPANDED
    elif row == 4:
        sizes = [16384, 32768, 65536, 131072]
        current = int(cfg.get_effective_num_ctx())
        idx = min(range(len(sizes)), key=lambda i: abs(sizes[i] - current))
        current = sizes[(idx + direction) % len(sizes)]
        cfg.ollama_num_ctx = current
        CURRENT_NUM_CTX = current
    elif row == 5:
        providers = ["ollama", "openrouter", "openai", "anthropic", "custom"]
        cur = str(getattr(cfg, "provider", "ollama") or "ollama").lower()
        idx = providers.index(cur) if cur in providers else 0
        cfg.provider = providers[(idx + direction) % len(providers)]
    elif row == 6:
        models = list(dict.fromkeys(
            [str(getattr(cfg, "ollama_model", ""))]
            + list(getattr(cfg, "model_usage_counts", {}) or {})
        ))
        models = [m for m in models if m]
        if models:
            idx = models.index(cfg.ollama_model) if cfg.ollama_model in models else 0
            cfg.ollama_model = models[(idx + direction) % len(models)]
    elif row == 7:
        SETTINGS_EDITING = True
    elif row == 8:
        MOUSE_CAPTURE = not MOUSE_CAPTURE
        try:
            get_app().mouse_support = MOUSE_CAPTURE
        except Exception:
            pass
    elif row == 9:
        current = normalize_copy_mode(getattr(cfg, "copy_mode", COPY_MODE_RESPONSE))
        cfg.copy_mode = COPY_MODE_ALL if current == COPY_MODE_RESPONSE else COPY_MODE_RESPONSE
    elif row == 10:
        # Cycle through saved presets and apply provider/model/context/URL atomically.
        presets = getattr(cfg, "model_presets", {}) or {}
        names = sorted(presets)
        if names:
            current = str(getattr(cfg, "active_preset", "") or "")
            idx = names.index(current) if current in names else -1
            target = names[(idx + direction) % len(names)]
            applied = cfg.apply_model_preset(target, persist=False)
            CURRENT_NUM_CTX = int(applied["ollama_num_ctx"])
            sync_orchestrator_to_config(orchestrator, cfg)
    elif row == 11:
        from zelyr.config import TUI_SPINNER_PRESETS

        presets_list = list(TUI_SPINNER_PRESETS.keys())
        cur = str(getattr(cfg.tui, "spinner", "braille") or "braille")
        idx = presets_list.index(cur) if cur in presets_list else 0
        cfg.tui.spinner = presets_list[(idx + direction) % len(presets_list)]
    elif row == 12:
        accents = ["#a78bfa", "#7aa2f7", "#34d399", "#fbbf24", "#f43f5e"]
        cur = str(getattr(cfg.tui, "accent", "#a78bfa") or "#a78bfa").lower()
        idx = accents.index(cur) if cur in accents else 0
        cfg.tui.accent = accents[(idx + direction) % len(accents)]
    elif row == 13:
        try:
            from zelyr.engine.gateway_daemon import get_gateway_autostart_status, set_gateway_autostart

            cur_enabled = bool(get_gateway_autostart_status().get("enabled"))
            set_gateway_autostart(not cur_enabled)
        except Exception:
            pass
    elif row == 14:
        cur_trans = bool(getattr(getattr(cfg, "tui", None), "transparent", True))
        cfg.tui.transparent = not cur_trans
    try:
        cfg.save()
    except Exception:
        pass


def _render_settings_modal_content(
    visible_rows: Optional[int] = None,
    modal_width: Optional[int] = None,
) -> FormattedText:
    if modal_width is None:
        try:
            cols = get_app().output.get_size().columns
            modal_width = max(30, min(80, cols - 4))
        except Exception:
            modal_width = 76
    inner_width = max(24, int(modal_width) - 2)
    narrow = inner_width < 68

    rows = _settings_rows()
    total = len(rows)
    cur_idx = SETTINGS_INDEX % total if total else 0
    lines: list[tuple[str, str]] = [
        ("class:modal-text", _fit_modal_line("  Use ↑/↓ or j/k to select, ←/→ or h/l to toggle", inner_width)),
        ("class:modal-text", _fit_modal_line("", inner_width)),
    ]

    if visible_rows is not None and visible_rows > 0 and total > visible_rows:
        win = max(1, int(visible_rows))
        start = max(0, min(cur_idx - win + 1, total - win))
        end = min(total, start + win)
    else:
        start, end = 0, total

    if start > 0:
        lines.append(("class:reasoning", _fit_modal_line(f"  ↑ {start} more above", inner_width)))
    for i in range(start, end):
        label, value = rows[i]
        selected = i == cur_idx
        prefix = "  ▶ " if selected else "    "
        style = "class:input-field" if selected else "class:modal-text"
        lines.append((style, _fit_modal_line(f"{prefix}{label:<18} {value}", inner_width)))
    if end < total:
        lines.append(("class:reasoning", _fit_modal_line(f"  ↓ {total - end} more below", inner_width)))

    lines.append(("class:modal-text", _fit_modal_line("", inner_width)))
    if narrow:
        lines.append(("class:reasoning", _fit_modal_line("  ↑/↓ or j/k nav · ←/→ or h/l toggle", inner_width)))
        lines.append(("class:reasoning", _fit_modal_line("  Alt+HJKL supported · Esc Close", inner_width)))
    else:
        lines.append(
            ("class:reasoning", _fit_modal_line("  ↑/↓ or Alt+J/K nav · ←/→ or Alt+H/L toggle · Esc Close", inner_width))
        )
    if SETTINGS_EDITING:
        lines.append(
            ("class:system-alert", _fit_modal_line("  Editing Ollama Host above — Enter applies.", inner_width))
        )
    return FormattedText(lines)


def get_modal_title() -> str:
    """Return the title for the active modal."""
    if active_modal == "model":
        return "Model & Effort Selection"
    if active_modal == "settings":
        return "Settings"
    if active_modal == "mcp":
        return "MCP Servers & Presets"
    if active_modal == "gateway":
        return "Mobile Gateway & QR Pairing"
    if active_modal == "effort":
        return "Effort & Cognitive Mode"
    if active_modal == "agents":
        return "Agents"
    if active_modal == "commands":
        return "Commands & Keyboard Shortcuts"
    if active_modal == "conversations":
        return "Conversations"
    if active_modal == "trace":
        return "Zelyr Debug Trace"
    return "Dialog"


def get_modal_content() -> Any:
    """Return the content for the active modal."""
    if active_modal == "model":
        return render_model_modal_content()
    elif active_modal == "settings":
        try:
            term_rows = get_app().output.get_size().rows
            modal_h = max(8, min(len(_settings_rows()) + 8, term_rows - 4))
            # Reserve: 2 frame borders + 1 search bar + 2 header lines + 2 footer lines + 1 scroll buffer
            avail = max(3, modal_h - 8)
        except Exception:
            avail = None
        return _render_settings_modal_content(visible_rows=avail)
    elif active_modal == "effort":
        return render_effort_modal_content()
    elif active_modal == "mcp":
        return render_mcp_modal_content()
    elif active_modal == "gateway":
        return render_gateway_modal_content()
    elif active_modal == "agents":
        lines = ["\n ⬡ Available Agents:\n\n"]
        for agent, desc in AGENT_REGISTRY.items():
            lines.append(f"  • {agent:<14} - {desc}\n")
        lines.append("\n  [Press Esc or Tab to close]")
        return FormattedText([("class:modal-text", "".join(lines))])
    elif active_modal == "commands":
        query = COMMAND_FILTER.strip().lower()
        lines = ["\n ⬡ Commands & Keyboard Shortcuts\n\n"]
        for cmd, desc in COMMAND_REGISTRY.items():
            if query and query not in cmd.lower() and query not in desc.lower():
                continue
            lines.append(f"  {cmd:<16} {desc}\n")
        lines.append("\n  ⌨ Keyboard Shortcuts\n")
        for keys, desc in SHORTCUT_REGISTRY:
            if query and query not in keys.lower() and query not in desc.lower():
                continue
            lines.append(f"  {keys:<22} {desc}\n")
        lines.append("\n  [Type to search · Esc or Ctrl+P to close]")
        return FormattedText([("class:modal-text", "".join(lines))])
    elif active_modal == "conversations":
        query = CONVERSATION_FILTER.strip().lower()
        filtered = [
            item for item in CONVERSATIONS
            if not query
            or query in str(item.get("title") or "").lower()
            or query in str(item.get("id") or "").lower()
        ]
        lines = ["\n ⬡ Saved Conversations\n\n"]
        if not filtered:
            lines.append("  No saved conversations match this search.\n")
        for i, item in enumerate(filtered[:14]):
            sid = str(item.get("id") or "")
            title = str(item.get("title") or "New Conversation")
            count = int(item.get("message_count") or 0)
            stamp = _relative_timestamp(item.get("updated_at") or item.get("created_at"))
            project = ""
            try:
                raw = item.get("project_state")
                if raw:
                    from zelyr.engine.task_progress import TaskProgressTracker

                    tracker = TaskProgressTracker.from_dict(json.loads(raw) if isinstance(raw, str) else raw)
                    if tracker.get_milestones():
                        project = f" · {tracker.progress_line()}"
            except Exception:
                project = ""
            active = "▶" if sid == CURRENT_SESSION_ID else " "
            prefix = "  ▶ " if i == CONVERSATION_INDEX else f"  {active}  "
            style = "class:input-field" if i == CONVERSATION_INDEX else "class:modal-text"
            lines.append((style, f"{prefix}{title[:42]}  ({sid[:16]})  {count} msgs · {stamp}{project}\n"))
        lines.append(("class:reasoning", "\n  ↑/↓ select · Enter load · n new · r rename · d delete · Esc close\n"))
        return FormattedText(lines)
    elif active_modal == "trace":
        pass # Now handled by trace_field
    return FormattedText([("", "")])


# ---------------------------------------------------------------------------
# UI Construction & Application Engine
# ---------------------------------------------------------------------------

def create_tui_app() -> Application[None]:
    """Construct and return the full-screen prompt_toolkit Application."""
    global effort_index, THINKING_BLOCKS
    THINKING_BLOCKS.clear()

    # Initialize effort_index from CURRENT_EFFORT / CURRENT_COGNITIVE_MODE
    for i, t in enumerate(EFFORT_TIERS):
        if t["category"] == "compute" and t["label"].lower() == CURRENT_EFFORT.lower():
            effort_index = i
            break
        elif t["category"] == "cognitive" and t["label"].lower() == CURRENT_COGNITIVE_MODE.split()[0].lower():
            effort_index = i
            break

    COMPUTE_NODE_STATUS = "[🔴 Offline]"
    try:
        _branch_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(Path.cwd()),
            capture_output=True,
            text=True,
            timeout=1.0,
        )
        BRANCH_NAME = _branch_proc.stdout.strip() if _branch_proc.returncode == 0 else ""
    except Exception:
        BRANCH_NAME = ""

    async def poll_compute_node(app: Application[None]) -> None:
        nonlocal COMPUTE_NODE_STATUS
        from zelyr.services.ollama_monitor import OllamaHealthMonitor
        await asyncio.to_thread(OllamaHealthMonitor.spawn_ollama_service)
        
        while True:
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get("http://127.0.0.1:11434/api/version")
                    if resp.status_code == 200:
                        COMPUTE_NODE_STATUS = "[🟢 Local AI Engine Active]"
                        app.invalidate()
                        break
            except Exception:
                pass
            await asyncio.sleep(1.0)

    # 1. Window (single-line zelyr.org top bar)
    def get_header_text() -> FormattedText:
        cfg = get_config()
        try:
            cols = max(40, int(get_app().output.get_size().columns))
        except Exception:
            cols = 80
        available = max(0, cols - 1)
        session_short = CURRENT_SESSION_ID or "session"
        session_display = f"({session_short})"
        title = (CURRENT_SESSION_TITLE or "New Conversation").strip()
        model = str(getattr(cfg, "ollama_model", "unknown"))
        ctx_k = format_num_ctx_short(get_display_num_ctx())
        thinking_on = bool(THINKING_EXPANDED or bool(getattr(cfg, "show_thinking", True)))

        progress = ""
        tracker = ACTIVE_PROGRESS
        if tracker is not None:
            try:
                counts = tracker.summary()
                if counts.get("total", 0):
                    progress = f"{counts.get('completed', 0)}/{counts.get('total')}"
            except Exception:
                pass

        def _width(frags: list[tuple[str, str]]) -> int:
            return sum(len(text) for _, text in frags)

        def _left_for(title_text: str, sid: str) -> list[tuple[str, str]]:
            return [
                ("class:brand", "  Z"),
                ("class:brand_dot", "."),
                ("class:brand", " Zelyr"),
                ("class:muted", " · "),
                ("class:text", title_text),
                ("class:muted", " "),
                ("class:text", f"({sid})"),
            ]

        left = _left_for(title, session_short)
        milestone = [("class:muted", "  ·  "), ("class:accent", progress)] if progress else []
        right: list[tuple[str, str]] = [
            ("class:text", model),
            ("class:muted", " · "),
            ("class:text", ctx_k),
        ]
        thinking = [("class:muted", " · "), ("class:accent", "thinking")] if thinking_on else []

        # Gracefully truncate title first, then session, then right-hand metadata.
        while _width(left) + _width(milestone) + 1 + _width(right) + _width(thinking) > available and len(title) > 12:
            title = title[:-2].rstrip() + "…"
            left = _left_for(title, session_short)
        if _width(left) + _width(milestone) + 1 + _width(right) + _width(thinking) > available:
            milestone = []
        if _width(left) + _width(milestone) + 1 + _width(right) + _width(thinking) > available:
            thinking = []
        if _width(left) + _width(milestone) + 1 + _width(right) > available:
            session_short = session_short[:18]
            left = _left_for(title, session_short)
        if _width(left) + _width(milestone) + 1 + _width(right) > available:
            right = [("class:text", ctx_k)]

        left = left + milestone
        right = right + thinking
        gap = available - _width(left) - _width(right)
        if gap < 1:
            plain = "".join(text for _, text in left + right)
            return FormattedText([("class:text", plain[:available])])
        return FormattedText(left + [("", " " * gap)] + right)

    header_window = Window(
        content=FormattedTextControl(get_header_text),
        height=1,
        dont_extend_height=True,
        wrap_lines=False,
        style="class:header",
    )

    global CURRENT_SESSION_ID, CURRENT_SESSION_TITLE, ACTIVE_PROGRESS
    from zelyr.db.memory import (
        conversation_title_from_prompt,
        create_session,
        delete_session,
        get_all_sessions,
        get_latest_session_id,
        get_session,
        get_session_messages,
        set_session_project_state,
        update_session_title,
    )

    if not CURRENT_SESSION_ID:
        # Cold launch always starts a clean conversation. Prior sessions stay
        # saved in the SessionManager and remain reachable via /conversations
        # (or by explicitly launching with --continue / --resume <id>).
        CURRENT_SESSION_ID = f"session_{uuid.uuid4().hex[:12]}"
        create_session(CURRENT_SESSION_ID, title="New Conversation")
    session_record = get_session(CURRENT_SESSION_ID)
    CURRENT_SESSION_TITLE = (
        str(session_record.get("title") or "New Conversation")
        if session_record
        else "New Conversation"
    )

    historical = get_session_messages(CURRENT_SESSION_ID)
    EMPTY_STATE_TEXT = ""
    if historical:
        from zelyr.llm.protocol_tags import strip_control_tokens
        from zelyr.llm.thinking_parser import split_thinking_text

        chat_lines = [f"[Resumed session {CURRENT_SESSION_ID[:20]} with {len(historical)} messages]\n"]
        for msg in historical:
            role = msg["role"]
            content = msg["content"]
            if role == "user":
                chat_lines.append(format_you_turn(content))
            elif role == "assistant":
                thought_txt, visible_txt = split_thinking_text(str(content or ""))
                visible_txt = strip_control_tokens(visible_txt).strip()
                if thought_txt.strip():
                    t_tokens = estimate_thinking_tokens(thought_txt)
                    chat_lines.append(f"\n  ▸ Thought ({t_tokens} tokens)\n")
                chat_lines.append(format_zelyr_turn(visible_txt))
            elif role == "system":
                chat_lines.append(f"\n  │ system  {content}\n")
        initial_chat_text = "".join(chat_lines) + "\n"
    else:
        term = shutil.get_terminal_size((80, 24))
        width = max(40, term.columns)
        height = max(16, term.lines)

        def _center(text: str) -> str:
            return " " * max(0, (width - len(text)) // 2) + text

        empty_lines = [""] * max(1, (height - 8) // 2)
        empty_lines.extend([
            _center("Zelyr."),
            _center("Your AI. Your machine. Your rules."),
            "",
            _center("/model · /context · /help · ctrl+o thinking"),
        ])
        initial_chat_text = "\n".join(empty_lines) + "\n"
        EMPTY_STATE_TEXT = initial_chat_text

    # 2. TextArea (Scrollable chat history block)
    chat_history = TextArea(
        text=initial_chat_text,
        read_only=True,
        scrollbar=True,
        wrap_lines=True,
        style="class:chat-history",
        lexer=CognitiveLexer(),
    )
    chat_history.window.right_margins = [OverflowOnlyScrollbarMargin(display_arrows=True)]
    chat_history.window.left_margins = [PaddingMargin(1)]
    chat_history.buffer.cursor_position = len(initial_chat_text)

    def _parse_project_state(raw: Any) -> Any:
        if not raw:
            return None
        try:
            from zelyr.engine.task_progress import TaskProgressTracker

            payload = json.loads(raw) if isinstance(raw, str) else raw
            return TaskProgressTracker.from_dict(payload)
        except Exception:
            return None

    def _render_history_for(session_id: str) -> str:
        messages = get_session_messages(session_id)
        record = get_session(session_id)
        title = (record or {}).get("title") or "New Conversation"
        lines = [f"[Conversation: {title} · {session_id} · {len(messages)} messages]\n"]
        for msg in messages:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "user":
                lines.append(format_you_turn(content))
            elif role == "assistant":
                lines.append(format_zelyr_turn(content))
                for tc in msg.get("tool_calls") or []:
                    try:
                        fname = tc.get("function", {}).get("name") or tc.get("name") or ""
                        if fname:
                            lines.append(format_tool_strip(str(fname), {}, status="success") + "\n")
                    except Exception:
                        continue
            elif role == "system":
                lines.append(f"\n  │ system  {content}\n")
        tracker = _parse_project_state((record or {}).get("project_state"))
        if tracker is not None and tracker.get_milestones():
            lines.append(f"\n  │ project  {tracker.progress_line()}\n")
        return "".join(lines) + "\n"

    def _save_project_state() -> None:
        tracker = ACTIVE_PROGRESS
        if tracker is None:
            orch_obj = state.get("orchestrator")
            ledger_obj = getattr(orch_obj, "current_ledger", None) if orch_obj is not None else None
            if ledger_obj is not None and hasattr(ledger_obj, "get_task_progress"):
                try:
                    tracker = ledger_obj.get_task_progress()
                except Exception:
                    tracker = None
        if tracker is not None and hasattr(tracker, "to_dict"):
            try:
                set_session_project_state(CURRENT_SESSION_ID, tracker.to_dict())
            except Exception:
                pass

    def _refresh_conversations() -> None:
        global CONVERSATIONS
        try:
            CONVERSATIONS = get_all_sessions()
        except Exception:
            CONVERSATIONS = []

    def _resolve_conversation(query: str) -> Optional[dict[str, Any]]:
        needle = str(query or "").strip().lower()
        if not needle:
            return None
        _refresh_conversations()
        for item in CONVERSATIONS:
            sid = str(item.get("id") or "")
            if sid.lower() == needle or sid.lower().startswith(needle):
                return item
        for item in CONVERSATIONS:
            if str(item.get("title") or "").lower() == needle:
                return item
        for item in CONVERSATIONS:
            if needle in str(item.get("title") or "").lower():
                return item
        return None

    def _load_conversation(session_id: str) -> bool:
        global CURRENT_SESSION_ID, CURRENT_SESSION_TITLE, ACTIVE_PROGRESS
        record = get_session(session_id)
        if record is None:
            return False
        CURRENT_SESSION_ID = session_id
        CURRENT_SESSION_TITLE = str(record.get("title") or "New Conversation")
        ACTIVE_PROGRESS = _parse_project_state(record.get("project_state"))
        chat_history.text = _render_history_for(session_id)
        chat_history.buffer.cursor_position = len(chat_history.text)
        try:
            for msg in get_session_messages(session_id):
                if msg.get("role") == "user" and msg.get("content"):
                    prompt_history.append_string(str(msg["content"]))
                    PROMPT_HISTORY_STRINGS.append(str(msg["content"]))
        except Exception:
            pass
        return True

    def _start_new_conversation(title: Optional[str] = None) -> None:
        global CURRENT_SESSION_ID, CURRENT_SESSION_TITLE, ACTIVE_PROGRESS, LAST_SUGGESTED_LEARN_SLUG
        _save_project_state()
        LAST_SUGGESTED_LEARN_SLUG = None
        CURRENT_SESSION_ID = f"session_{uuid.uuid4().hex[:12]}"
        CURRENT_SESSION_TITLE = (title or "New Conversation").strip() or "New Conversation"
        create_session(CURRENT_SESSION_ID, title=CURRENT_SESSION_TITLE)
        ACTIVE_PROGRESS = None
        chat_history.text = (
            f"[Started new conversation: {CURRENT_SESSION_TITLE} · {CURRENT_SESSION_ID}]\n"
        )
        chat_history.buffer.cursor_position = len(chat_history.text)

    def _ensure_autotitle(prompt: str) -> None:
        global CURRENT_SESSION_TITLE
        record = get_session(CURRENT_SESSION_ID)
        current_title = str((record or {}).get("title") or "").strip()
        if current_title and current_title not in {"New Session", "New Conversation", "Default Session"}:
            CURRENT_SESSION_TITLE = current_title
            return
        CURRENT_SESSION_TITLE = conversation_title_from_prompt(prompt)
        update_session_title(CURRENT_SESSION_ID, CURRENT_SESSION_TITLE)

    # Forward declaration for background sender
    state: dict[str, Any] = {
        "orchestrator": None,
        "session_allowed": set(),
        "generating": False,
        "task": None,
    }

    def _tui_confirm_policy(pol_d: Any) -> bool:
        """Inline confirmation prompt for ExecutionPolicyEngine REQUIRE_CONFIRMATION."""
        return confirm_policy_decision_ui(
            pol_d,
            session_allowlist=state["session_allowed"],
        )

    async def send_to_backend(content_payload: str, app: Application[None]) -> None:
        global CURRENT_SESSION_ID, last_ai_response, current_tool_status, LAST_SUGGESTED_LEARN_SLUG
        system_messages = []
        if CURRENT_COGNITIVE_MODE != "Standard":
            mode_key = CURRENT_COGNITIVE_MODE.replace(" [BETA]", "").lower()
            cog_modes = get_cognitive_modes()
            if mode_key in cog_modes:
                system_messages.append({
                    "role": "system",
                    "content": cog_modes[mode_key].get("system_prompt", "COGNITIVE OVERRIDE ACTIVE.")
                })

        payload = {
            "messages": system_messages + [{"role": "user", "content": content_payload}],
            "model": getattr(get_config(), "ollama_model", "qwen3.5:4b"),
            "stream": True,
            "session_id": CURRENT_SESSION_ID,
        }

        execution_trace.clear()
        full_response = ""
        current_tool_status = ""
        active_thinking_index: Optional[int] = None
        reported_reasoning_tokens = 0
        turn_usage: Dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
        }
        turn_usage_reported = False
        turn_tool_events: list[dict[str, Any]] = []
        turn_thinking_parts: list[str] = []
        turn_response_parts: list[str] = []
        turn_transcript_recorded = False
        state["generating"] = True
        app.invalidate()
        
        is_loading = True
        def clean_spinner():
            import re
            from zelyr.config import resolve_tui_spinner

            sp_icon, _, sp_text = resolve_tui_spinner(get_config())
            pat = rf"\n\[{re.escape(sp_icon)}\ufe0f?.*?{re.escape(sp_text)}\]"
            new_text = re.sub(pat, "", chat_history.text)
            chat_history.text = new_text
            chat_history.buffer.cursor_position = len(chat_history.text)
            
        async def spinner_loop():
            from zelyr.config import resolve_tui_spinner

            i = 0
            while is_loading:
                sp_icon, frames, sp_text = resolve_tui_spinner(get_config())
                frame = frames[i % len(frames)]
                msg = f"\n[{sp_icon} {frame} {sp_text}]"
                
                clean_spinner()
                chat_history.text += msg
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()
                
                await asyncio.sleep(0.1)
                i += 1
                
        spinner_task = asyncio.create_task(spinner_loop())

        native_module: Any = None
        original_native_execute: Any = None
        registry_module: Any = None
        original_registry_execute: Any = None

        def _record_tool_event(tool_name: str, tool_args: dict[str, Any], result: Any, error: Any = None) -> None:
            visible_args = {
                key: value
                for key, value in tool_args.items()
                if key not in ("caller_ring", "allowed_tools")
            }
            turn_tool_events.append({
                "tool_name": tool_name,
                "summary": _tool_event_summary(tool_name, visible_args),
                "arguments": visible_args,
                "output": f"ERROR: {error}" if error is not None else str(result),
            })

        try:
            import zelyr.agents.native_orchestrator as native_module_import
            from zelyr.agents.native_orchestrator import NativeOrchestrator
            from zelyr.core.plugins import get_tool_schemas

            native_module = native_module_import
            payload["tools"] = get_tool_schemas(0)
            orchestrator = NativeOrchestrator()
            orchestrator.confirm_callback = _tui_confirm_policy
            original_native_execute = native_module.execute_tool

            async def _capture_native_execute(tool_name: str, **tool_args: Any) -> Any:
                try:
                    call = original_native_execute(tool_name, **tool_args)
                    if hasattr(call, "__await__"):
                        call = await call
                    result = call
                except Exception as exc:
                    _record_tool_event(tool_name, tool_args, None, exc)
                    raise
                _record_tool_event(tool_name, tool_args, result)
                return result

            # Replacing the module-level function (rather than the instance
            # attribute) preserves NativeOrchestrator's identity checks that
            # route external plugin tools through the registry.
            native_module.execute_tool = _capture_native_execute

            registry_module = getattr(orchestrator, "tool_registry", None)
            if registry_module is not None and callable(getattr(registry_module, "execute_async", None)):
                original_registry_execute = registry_module.execute_async

                async def _capture_registry_execute(tool_name: str, **tool_args: Any) -> Any:
                    try:
                        result = await original_registry_execute(tool_name, **tool_args)
                    except Exception as exc:
                        _record_tool_event(tool_name, tool_args, None, exc)
                        raise
                    _record_tool_event(tool_name, tool_args, result)
                    return result

                registry_module.execute_async = _capture_registry_execute

            state["orchestrator"] = orchestrator
            if state["session_allowed"]:
                try:
                    orchestrator.allowed_tools = list(
                        dict.fromkeys(list(orchestrator.allowed_tools or []) + sorted(state["session_allowed"]))
                    )
                except Exception:
                    pass
            
            tool_chunk_counter = 0
            tag_filter = StreamingTagFilter()
            token_counter = 0
            pending_text = ""
            last_invalidate_time = 0.0

            async def flush_ui(force: bool = False) -> None:
                nonlocal pending_text, token_counter, last_invalidate_time
                if not pending_text and not force:
                    return
                now = asyncio.get_event_loop().time()
                if force or (token_counter % 5 == 0) or (now - last_invalidate_time >= 0.05):
                    if pending_text:
                        chat_history.text += pending_text
                        pending_text = ""
                    if AUTO_SCROLL:
                        chat_history.buffer.cursor_position = len(chat_history.text)
                    app.invalidate()
                    last_invalidate_time = now
                    await asyncio.sleep(0.01)

            def _rendered_thinking(block: dict[str, Any], streaming: bool) -> str:
                elapsed = (
                    time.monotonic() - float(block.get("started_at") or time.monotonic())
                    if streaming
                    else float(block.get("duration") or 0.0)
                )
                return render_thinking_block(
                    block.get("text", ""),
                    elapsed,
                    block.get("tokens") or estimate_thinking_tokens(block.get("text", "")),
                    expanded=bool(THINKING_EXPANDED),
                    streaming=streaming,
                )

            def _update_thinking_block(block: dict[str, Any], *, streaming: bool) -> None:
                rendered = _rendered_thinking(block, streaming)
                start = int(block["start"])
                end = int(block["end"])
                current = chat_history.text
                if end > len(current):
                    end = len(current)
                chat_history.text = current[:start] + rendered + current[end:]
                block["end"] = start + len(rendered)
                chat_history.buffer.cursor_position = len(chat_history.text)

            def _start_thinking_block(source: str = "reasoning") -> int:
                nonlocal active_thinking_index, reported_reasoning_tokens
                block = {
                    "start": len(chat_history.text),
                    "end": len(chat_history.text),
                    "text": "",
                    "started_at": time.monotonic(),
                    "duration": 0.0,
                    "tokens": 0,
                    "expanded": bool(THINKING_EXPANDED),
                    "streaming": True,
                    "source": source,
                }
                THINKING_BLOCKS.append(block)
                active_thinking_index = len(THINKING_BLOCKS) - 1
                reported_reasoning_tokens = 0
                _update_thinking_block(block, streaming=True)
                return active_thinking_index

            def _append_thinking(text: str) -> None:
                nonlocal active_thinking_index
                if not text:
                    return
                turn_thinking_parts.append(str(text))
                if active_thinking_index is None:
                    _start_thinking_block("stream")
                block = THINKING_BLOCKS[active_thinking_index]
                block["text"] = str(block.get("text") or "") + text
                block["tokens"] = reported_reasoning_tokens or estimate_thinking_tokens(block["text"])
                _update_thinking_block(block, streaming=True)

            def _finish_thinking() -> None:
                nonlocal active_thinking_index
                if active_thinking_index is None:
                    return
                block = THINKING_BLOCKS[active_thinking_index]
                block["duration"] = max(0.0, time.monotonic() - float(block.get("started_at") or time.monotonic()))
                block["tokens"] = reported_reasoning_tokens or estimate_thinking_tokens(block.get("text", ""))
                block["expanded"] = bool(THINKING_EXPANDED)
                block["streaming"] = False
                _update_thinking_block(block, streaming=False)
                active_thinking_index = None
                app.invalidate()

            from zelyr.llm.protocol_tags import ProtocolStreamFilter

            cfg_now = get_config()
            think_parser = ProtocolStreamFilter(
                custom_thinking_tags=getattr(cfg_now, "custom_thinking_tags", None),
                custom_tool_tags=getattr(cfg_now, "custom_tool_tags", None),
            )

            async for chunk in orchestrator.generate_stream(payload):
                delta = chunk.get("choices", [{}])[0].get("delta", {}) if isinstance(chunk, dict) and "choices" in chunk else chunk
                if not isinstance(delta, dict):
                    continue

                if delta.get("tool_calls"):
                    _finish_thinking()
                    await flush_ui(force=True)
                    if is_loading:
                        is_loading = False
                        spinner_task.cancel()
                        clean_spinner()
                        chat_history.text += "\n  │ planning tool calls"
                        chat_history.buffer.cursor_position = len(chat_history.text)
                        app.invalidate()
                        
                    tool_chunk_counter += 1
                    if tool_chunk_counter % 10 == 0:
                        chat_history.text += "."
                        chat_history.buffer.cursor_position = len(chat_history.text)
                        app.invalidate()
                        
                    for tc in delta["tool_calls"]:
                        idx = tc.get("index", 0)
                        while len(execution_trace) <= idx:
                            execution_trace.append({"name": "", "arguments": ""})
                        if "function" in tc:
                            if tc["function"].get("name"):
                                func_name = tc["function"]["name"]
                                execution_trace[idx]["name"] = func_name
                                raw_init_args = tc["function"].get("arguments")
                                init_args_dict: dict[str, Any] = {}
                                if isinstance(raw_init_args, dict):
                                    init_args_dict = raw_init_args
                                elif isinstance(raw_init_args, str) and raw_init_args.strip():
                                    try:
                                        parsed_init = json.loads(raw_init_args)
                                        if isinstance(parsed_init, dict):
                                            init_args_dict = parsed_init
                                    except Exception:
                                        pass
                                if chat_history.text and not chat_history.text.endswith("\n"):
                                    chat_history.text += "\n"
                                chat_history.text += format_tool_strip(func_name, init_args_dict, status="running") + "\n"
                                chat_history.buffer.cursor_position = len(chat_history.text)
                                app.invalidate()
                            if tc["function"].get("arguments"):
                                raw_tc_args = tc["function"]["arguments"]
                                arg_piece = (
                                    json.dumps(raw_tc_args)
                                    if isinstance(raw_tc_args, dict)
                                    else str(raw_tc_args)
                                )
                                execution_trace[idx]["arguments"] += arg_piece
                            
                usage = chunk.get("usage") if isinstance(chunk, dict) else None
                if isinstance(usage, dict):
                    details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
                    reported = (
                        details.get("reasoning_tokens")
                        if isinstance(details, dict)
                        else None
                    ) or usage.get("reasoning_tokens")
                    if reported:
                        try:
                            reported_reasoning_tokens = max(reported_reasoning_tokens, int(reported))
                        except Exception:
                            pass
                    for usage_key in ("prompt_tokens", "completion_tokens"):
                        try:
                            usage_val = int(usage.get(usage_key) or 0)
                        except (TypeError, ValueError):
                            usage_val = 0
                        if usage_val:
                            turn_usage[usage_key] += usage_val
                            turn_usage_reported = True
                    prompt_details = usage.get("prompt_tokens_details") or {}
                    cached_val = usage.get("cached_tokens")
                    if cached_val is None and isinstance(prompt_details, dict):
                        cached_val = prompt_details.get("cached_tokens") or prompt_details.get("cache_read_input_tokens")
                    try:
                        cached_int = int(cached_val or 0)
                    except (TypeError, ValueError):
                        cached_int = 0
                    if cached_int:
                        turn_usage["cached_tokens"] += cached_int
                        turn_usage_reported = True

                reasoning_text = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning_text:
                    if is_loading:
                        is_loading = False
                        spinner_task.cancel()
                        clean_spinner()
                    full_response += str(reasoning_text)
                    _append_thinking(str(reasoning_text))
                    token_counter += 1
                    await flush_ui(force=False)

                if "content" in delta and delta["content"]:
                    if is_loading:
                        is_loading = False
                        spinner_task.cancel()
                        clean_spinner()
                    current_tool_status = ""
                    raw_chunk = delta["content"]
                    text_chunk = tag_filter.filter(raw_chunk)
                    if not text_chunk:
                        continue

                    full_response += text_chunk

                    # Route inline reasoning tags (XML, [THINK], Gemma 4, Harmony,
                    # custom) into the collapsible thinking block.
                    saw_think_segment = False
                    for seg_kind, seg_text in think_parser.feed(text_chunk):
                        if seg_kind == "thinking":
                            saw_think_segment = True
                            if (
                                active_thinking_index is None
                                or THINKING_BLOCKS[active_thinking_index].get("source") != "tag"
                            ):
                                _start_thinking_block("tag")
                            _append_thinking(seg_text)
                        else:
                            if (
                                active_thinking_index is not None
                                and THINKING_BLOCKS[active_thinking_index].get("source") == "tag"
                            ):
                                _finish_thinking()
                            if seg_text:
                                pending_text += seg_text
                                turn_response_parts.append(seg_text)

                    if saw_think_segment or (
                        active_thinking_index is not None
                        and THINKING_BLOCKS[active_thinking_index].get("source") == "tag"
                    ):
                        token_counter += 1
                        await flush_ui(force=False)
                        continue

                    if active_thinking_index is not None and not (
                        THINKING_BLOCKS[active_thinking_index].get("source") == "tag"
                    ):
                        _finish_thinking()

                    token_counter += 1
                    await flush_ui(force=False)

            remaining_text = tag_filter.flush()
            if remaining_text:
                full_response += remaining_text
                for seg_kind, seg_text in think_parser.feed(remaining_text):
                    if seg_kind == "thinking":
                        if (
                            active_thinking_index is None
                            or THINKING_BLOCKS[active_thinking_index].get("source") != "tag"
                        ):
                            _start_thinking_block("tag")
                        _append_thinking(seg_text)
                    else:
                        if (
                            active_thinking_index is not None
                            and THINKING_BLOCKS[active_thinking_index].get("source") == "tag"
                        ):
                            _finish_thinking()
                        if seg_text:
                            pending_text += seg_text
                            turn_response_parts.append(seg_text)
            for seg_kind, seg_text in think_parser.flush():
                if seg_kind == "thinking":
                    if (
                        active_thinking_index is None
                        or THINKING_BLOCKS[active_thinking_index].get("source") != "tag"
                    ):
                        _start_thinking_block("tag")
                    _append_thinking(seg_text)
                else:
                    if (
                        active_thinking_index is not None
                        and THINKING_BLOCKS[active_thinking_index].get("source") == "tag"
                    ):
                        _finish_thinking()
                    if seg_text:
                        pending_text += seg_text
                        turn_response_parts.append(seg_text)

            _finish_thinking()
            await flush_ui(force=True)

            if not turn_usage_reported:
                est_prompt = 0
                for _msg in payload.get("messages", []):
                    _content = _msg.get("content", "")
                    if isinstance(_content, str):
                        est_prompt += max(1, len(_content) // 4)
                turn_usage = {
                    "prompt_tokens": est_prompt,
                    "completion_tokens": max(0, len(full_response) // 4),
                    "cached_tokens": 0,
                }
            record_session_usage(turn_usage, estimated=not turn_usage_reported)

            if execution_trace:
                chat_history.text += format_tool_done(len(execution_trace)) + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()

            last_ai_response = strip_xml_tags(full_response)
            if last_ai_response:
                RESPONSE_HISTORY.append(last_ai_response)
            
            tool_calls_for_db = []
            for t in execution_trace:
                if t.get("name"):
                    tool_calls_for_db.append({
                        "id": f"call_{t['name']}",
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "arguments": t["arguments"]
                        }
                    })
            from zelyr.db.memory import add_message
            add_message(CURRENT_SESSION_ID, "assistant", full_response, tool_calls_for_db if tool_calls_for_db else None)

            try:
                current = getattr(orchestrator, "current_ledger", None)
                if current is not None and hasattr(current, "get_task_progress"):
                    global ACTIVE_PROGRESS
                    ACTIVE_PROGRESS = current.get_task_progress()
                if ACTIVE_PROGRESS is not None and hasattr(ACTIVE_PROGRESS, "to_dict"):
                    set_session_project_state(CURRENT_SESSION_ID, ACTIVE_PROGRESS.to_dict())
            except Exception:
                pass

            clean_completed_response = "".join(turn_response_parts).strip()
            if not clean_completed_response:
                clean_completed_response = strip_xml_tags(full_response).strip()
            if content_payload.strip() or turn_tool_events or clean_completed_response:
                completed_turn_record = {
                    "user": content_payload.strip(),
                    "thinking": "".join(turn_thinking_parts).strip(),
                    "tools": list(turn_tool_events),
                    "response": clean_completed_response,
                }
                TURN_TRANSCRIPTS.append(completed_turn_record)
                turn_transcript_recorded = True
                try:
                    from zelyr.engine.skills_and_memory import format_learn_hint, should_suggest_learn

                    suggested_slug = should_suggest_learn(completed_turn_record)
                    if suggested_slug:
                        LAST_SUGGESTED_LEARN_SLUG = suggested_slug
                        chat_history.text += f"\n  {format_learn_hint(suggested_slug)}"
                except Exception:
                    pass

            chat_history.text += "\n"
            chat_history.buffer.cursor_position = len(chat_history.text)
            app.invalidate()
        except httpx.RequestError as exc:
            await flush_ui(force=True)
            chat_history.text += f"\n⚠️ [FastAPI Error] Could not reach local compute node: {exc}\n"
            chat_history.buffer.cursor_position = len(chat_history.text)
            app.invalidate()
        except Exception as exc:
            logging.getLogger(__name__).exception("Unexpected error in TUI turn")
            await flush_ui(force=True)
            chat_history.text += f"\n⚠️ [Error] Unexpected error: {exc}\n"
            chat_history.buffer.cursor_position = len(chat_history.text)
            app.invalidate()
        finally:
            is_loading = False
            if 'spinner_task' in locals():
                spinner_task.cancel()
            if native_module is not None and original_native_execute is not None:
                try:
                    native_module.execute_tool = original_native_execute
                except Exception:
                    pass
            if registry_module is not None and original_registry_execute is not None:
                try:
                    registry_module.execute_async = original_registry_execute
                except Exception:
                    pass
            clean_spinner()
            if not turn_transcript_recorded:
                clean_response = "".join(turn_response_parts).strip()
                if not clean_response:
                    clean_response = strip_xml_tags(full_response).strip()
                if content_payload.strip() or turn_tool_events or clean_response:
                    TURN_TRANSCRIPTS.append({
                        "user": content_payload.strip(),
                        "thinking": "".join(turn_thinking_parts).strip(),
                        "tools": list(turn_tool_events),
                        "response": clean_response,
                    })
                turn_transcript_recorded = True
            current_tool_status = ""
            state["generating"] = False
            state["task"] = None
            app.invalidate()

    # 3. TextArea (Input field for user prompt)
    def handle_accept(buff: Any) -> bool:
        global CURRENT_SESSION_ID, CURRENT_SESSION_TITLE, CURRENT_NUM_CTX, last_ai_response, CURRENT_EFFORT, CURRENT_COGNITIVE_MODE, active_modal, effort_index, MODAL_VISIBLE, CONVERSATION_INDEX, CONVERSATION_FILTER, SETTINGS_INDEX, SETTINGS_EDITING, PROMPT_HISTORY_STRINGS, PROMPT_HISTORY_INDEX, PROMPT_HISTORY_DRAFT, LAST_SUGGESTED_LEARN_SLUG, MCP_MENU_ITEMS, MCP_MENU_INDEX, ACTIVE_SPOTLESS_TIER, GATEWAY_MENU_INDEX, GATEWAY_MENU_MESSAGE
        text = buff.text.strip()
        if not text:
            return False
        try:
            buff.append_to_history()
            PROMPT_HISTORY_STRINGS.append(text)
            PROMPT_HISTORY_INDEX = len(PROMPT_HISTORY_STRINGS)
            PROMPT_HISTORY_DRAFT = ""
        except Exception:
            pass
        buff.text = ""
        # Executing any command dismisses the slash menu immediately.
        try:
            buff.complete_state = None
        except Exception:
            pass
        if active_overlay_content is not None:
            _cmd_head = text.split()[0].lower() if text.split() else ""
            if _cmd_head not in ("/context", "/usage"):
                close_overlay()

        if text.startswith("/"):
            parts = text.split()
            cmd = parts[0].lower()
            if cmd in ("/quit", "/exit"):
                get_app().exit()
                return False
            if cmd == "/clear":
                chat_history.text = ""
                return False
            if cmd == "/stop":
                if not _cancel_active_generation():
                    chat_history.text += "\n  │ no active generation\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd in ("/conversations", "/sessions"):
                _refresh_conversations()
                CONVERSATION_INDEX = 0
                active_modal = "conversations"
                MODAL_VISIBLE = True
                input_field.read_only = True
                modal_search_field.text = ""
                get_app().layout.focus(modal_search_field)
                get_app().invalidate()
                return False
            if cmd == "/new":
                _start_new_conversation(" ".join(parts[1:]).strip() or None)
                get_app().invalidate()
                return False
            if cmd in ("/save", "/rename"):
                title = " ".join(parts[1:]).strip()
                _save_project_state()
                if title:
                    update_session_title(CURRENT_SESSION_ID, title)
                    CURRENT_SESSION_TITLE = title
                    chat_history.text += f"\n[Conversation] Saved and titled '{title}'.\n"
                else:
                    chat_history.text += f"\n[Conversation] Saved '{CURRENT_SESSION_TITLE}'.\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd in ("/switch", "/resume") and len(parts) > 1:
                target = _resolve_conversation(" ".join(parts[1:]).strip())
                if target is None:
                    chat_history.text += "\n[Conversation] No matching conversation found.\n"
                elif _load_conversation(str(target.get("id"))):
                    chat_history.text = f"[Conversation] Loaded '{CURRENT_SESSION_TITLE}'.\n" + chat_history.text
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/delete":
                if len(parts) < 2:
                    chat_history.text += "\n[Conversation] Usage: /delete <id_or_title>\n"
                else:
                    target = _resolve_conversation(" ".join(parts[1:]).strip())
                    if target is None:
                        chat_history.text += "\n[Conversation] No matching conversation found.\n"
                    else:
                        target_id = str(target.get("id"))
                        delete_session(target_id)
                        if target_id == CURRENT_SESSION_ID:
                            _start_new_conversation()
                        else:
                            chat_history.text += f"\n[Conversation] Deleted '{target.get('title')}'.\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/session":
                if len(parts) > 1:
                    session_name = " ".join(parts[1:])
                    CURRENT_SESSION_ID = session_name
                    create_session(CURRENT_SESSION_ID, title=session_name)
                    chat_history.text += f"\n[Session] Switched to session '{session_name}'. Use /resume to load history.\n"
                else:
                    _refresh_conversations()
                    CONVERSATION_FILTER = ""
                    CONVERSATION_INDEX = 0
                    active_modal = "conversations"
                    MODAL_VISIBLE = True
                    modal_search_field.text = ""
                    modal_search_field.prompt = "  Search: "
                    get_app().layout.focus(modal_search_field)
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/context":
                cfg = get_config()
                if len(parts) > 1:
                    parsed = parse_num_ctx_value(parts[1])
                    if parsed is None:
                        chat_history.text += (
                            "\n[Context] Usage: /context <tokens|16k|32k|64k|128k> "
                            f"(range 1024..{2_097_152:,})\n"
                        )
                    else:
                        CURRENT_NUM_CTX = parsed
                        cfg.ollama_num_ctx = parsed
                        cfg.save()
                        orchestrator = state.get("orchestrator")
                        if orchestrator is not None:
                            try:
                                orchestrator.max_context_tokens = parsed
                            except Exception:
                                pass
                        chat_history.text += f"\n[Context] {format_num_ctx(parsed)}\n"
                else:
                    from zelyr.engine.skills_and_memory import build_context_snapshot

                    orchestrator = state.get("orchestrator")
                    messages = []
                    if CURRENT_SESSION_ID:
                        try:
                            from zelyr.db.memory import get_session_messages

                            messages = get_session_messages(CURRENT_SESSION_ID)
                        except Exception:
                            messages = []
                    try:
                        snapshot = build_context_snapshot(
                            config=cfg,
                            orchestrator=orchestrator,
                            session_messages=messages,
                        )
                        display_ctx = get_display_num_ctx()
                        if orchestrator is not None and hasattr(orchestrator, "max_context_tokens"):
                            try:
                                display_ctx = int(orchestrator.max_context_tokens)
                            except Exception:
                                pass
                        snapshot["num_ctx"] = display_ctx
                        open_context_card(snapshot)
                    except Exception as exc:
                        chat_history.text += (
                            f"\n[Context] {format_num_ctx(get_display_num_ctx())} "
                            f"(snapshot unavailable: {exc})\n"
                        )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/usage":
                from zelyr.engine.skills_and_memory import (
                    build_context_snapshot,
                    build_usage_report,
                )

                subcmd = parts[1].lower().strip() if len(parts) > 1 else "show"
                if subcmd == "reset":
                    reset_session_usage()
                    close_overlay()
                    chat_history.text += "\n[Usage] Session token counters reset.\n"
                else:
                    try:
                        cfg = get_config()
                        snap = build_context_snapshot(config=cfg)
                        report = build_usage_report(
                            SESSION_USAGE,
                            snap.get("provider"),
                            snap.get("model"),
                            snap.get("ollama_base_url"),
                        )
                        open_usage_overlay(report)
                    except Exception as exc:
                        chat_history.text += f"\n[Usage] Unavailable ({exc}).\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/skills":
                from zelyr.engine.skills_and_memory import SkillEngine

                engine = SkillEngine()
                skills = engine.list_skills()
                if not skills:
                    chat_history.text += "\n[Skills] No skill playbooks installed.\n"
                elif len(parts) > 1:
                    chat_history.text += "\n" + engine.load_skill(parts[1]) + "\n"
                else:
                    lines = ["\n[Skills]"]
                    for skill in skills:
                        lines.append(f"  {skill.name:<22} {skill.description}")
                    lines.append("  Use /skills <name> or load_skill(name) for the full recipe.")
                    chat_history.text += "\n".join(lines) + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/skill":
                from zelyr.engine.skills_and_memory import (
                    SkillEngine,
                    create_skill_template,
                    export_skill_bundle,
                    import_skill_bundle,
                    match_local_skills,
                    remove_skill,
                    replay_cached_trajectory,
                )

                engine = SkillEngine()
                sub = parts[1].lower() if len(parts) > 1 else "list"
                if sub in ("list", "ls"):
                    skills = engine.list_skills()
                    if not skills:
                        chat_history.text += "\n[Skill] No SKILL.md playbooks installed.\n"
                    else:
                        lines = ["\n[Skill]"]
                        for skill in skills:
                            lines.append(f"  {skill.name:<22} {skill.description} ({skill.path})")
                        chat_history.text += "\n".join(lines) + "\n"
                elif sub == "show":
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill show <name>\n"
                    else:
                        skill = engine.get_skill(parts[2])
                        if skill is None:
                            chat_history.text += f"\n[Skill] Unknown skill '{parts[2]}'.\n"
                        else:
                            raw_md = (
                                skill.path.read_text(encoding="utf-8")
                                if skill.path.is_file()
                                else skill.prompt_block()
                            )
                            chat_history.text += f"\n[Skill: {skill.name} ({skill.path})]\n{raw_md.rstrip()}\n"
                elif sub == "match":
                    query_txt = " ".join(parts[2:]).strip()
                    if not query_txt:
                        chat_history.text += "\n[Skill] Usage: /skill match <query>\n"
                    else:
                        matches = match_local_skills(query_txt)
                        if not matches:
                            chat_history.text += f"\n[Skill] No SKILL.md playbooks matched '{query_txt}'.\n"
                        else:
                            lines = [f"\n[Skill] Matched playbooks for '{query_txt}':"]
                            for idx, m in enumerate(matches, start=1):
                                traj = " [cached-trajectory]" if m.get("has_cached_trajectory") else ""
                                lines.append(
                                    f"  {idx}. {m['name']} (score={m['score']}{traj}) — {m['description']}"
                                )
                            chat_history.text += "\n".join(lines) + "\n"
                elif sub == "replay":
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill replay <name> [--dry-run]\n"
                    else:
                        replay_tokens = parts[2:]
                        dry_run_flag = any(tok == "--dry-run" for tok in replay_tokens)
                        target_tokens = [tok for tok in replay_tokens if tok != "--dry-run"]
                        if not target_tokens:
                            chat_history.text += "\n[Skill] Usage: /skill replay <name> [--dry-run]\n"
                        else:
                            try:
                                res = replay_cached_trajectory(target_tokens[0], dry_run=dry_run_flag)
                            except ValueError as exc:
                                chat_history.text += f"\n[Skill] {exc}\n"
                            else:
                                status_val = str(res.get("status") or "error")
                                if status_val == "ok":
                                    verb = "Dry-run OK" if dry_run_flag else "Replayed"
                                    chat_history.text += (
                                        f"\n[Skill] ✓ {verb} '{res.get('skill_name')}' "
                                        f"({len(res.get('steps') or [])} step(s)): {res.get('output', '')}\n"
                                    )
                                else:
                                    chat_history.text += f"\n[Skill] ✗ Replay {status_val}: {res.get('output', '')}\n"
                elif sub == "export":
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill export <name> [output_path]\n"
                    else:
                        out_arg = parts[3] if len(parts) >= 4 else None
                        try:
                            saved = export_skill_bundle(parts[2], output_path=out_arg)
                            chat_history.text += f"\n[Skill] ✓ Exported '{parts[2]}' -> {saved}\n"
                        except (ValueError, OSError) as exc:
                            chat_history.text += f"\n[Skill] {exc}\n"
                elif sub == "import":
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill import <path> [--overwrite]\n"
                    else:
                        imp_tokens = parts[2:]
                        overwrite_flag = any(tok == "--overwrite" for tok in imp_tokens)
                        path_tokens = [tok for tok in imp_tokens if tok != "--overwrite"]
                        if not path_tokens:
                            chat_history.text += "\n[Skill] Usage: /skill import <path> [--overwrite]\n"
                        else:
                            try:
                                res = import_skill_bundle(path_tokens[0], overwrite=overwrite_flag)
                                chat_history.text += (
                                    f"\n[Skill] ✓ Imported '{res['name']}' "
                                    f"(steps={res['trajectory_steps']}, policy={res['policy_status']}) -> {res['path']}\n"
                                )
                            except (ValueError, OSError) as exc:
                                chat_history.text += f"\n[Skill] {exc}\n"
                elif sub in ("new", "create"):
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill new <name> [description]\n"
                    else:
                        desc = " ".join(parts[3:]).strip()
                        try:
                            path = create_skill_template(parts[2], description=desc)
                            chat_history.text += f"\n[Skill] ✓ Created '{path.parent.name}' -> {path}\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Skill] {exc}\n"
                elif sub in ("remove", "delete", "rm"):
                    if len(parts) < 3:
                        chat_history.text += "\n[Skill] Usage: /skill remove <name>\n"
                    elif remove_skill(parts[2]):
                        chat_history.text += f"\n[Skill] ✓ Removed skill '{parts[2]}'.\n"
                    else:
                        chat_history.text += f"\n[Skill] No user skill matching '{parts[2]}'.\n"
                else:
                    chat_history.text += "\n[Skill] Usage: /skill [list|show <name>|match <query>|replay <name> [--dry-run]|export <name> [path]|import <path> [--overwrite]|new <name> [description]|remove <name>]\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/learn":
                from zelyr.engine.skills_and_memory import distill_session_to_skill, should_suggest_learn

                turns = list(TURN_TRANSCRIPTS[-8:])
                if not turns:
                    try:
                        from zelyr.db.memory import get_session_messages

                        for msg in get_session_messages(CURRENT_SESSION_ID):
                            if msg.get("role") == "user":
                                turns.append({"user": msg.get("content", ""), "tools": [], "response": ""})
                            elif msg.get("role") == "assistant":
                                tools = []
                                raw_calls = msg.get("tool_calls") or []
                                if isinstance(raw_calls, str):
                                    try:
                                        raw_calls = json.loads(raw_calls)
                                    except Exception:
                                        raw_calls = []
                                for tc in raw_calls:
                                    fn = (tc or {}).get("function", {}) if isinstance(tc, dict) else {}
                                    if fn.get("name"):
                                        tools.append({"tool_name": fn.get("name"), "arguments": fn.get("arguments")})
                                if turns:
                                    turns[-1]["tools"] = tools
                                    turns[-1]["response"] = msg.get("content", "")
                                else:
                                    turns.append({"user": "", "tools": tools, "response": msg.get("content", "")})
                    except Exception:
                        turns = []
                skill_arg = " ".join(parts[1:]).strip() if len(parts) > 1 else None
                if not skill_arg:
                    skill_arg = LAST_SUGGESTED_LEARN_SLUG or (
                        should_suggest_learn(turns[-1]) if turns else None
                    )
                try:
                    result = distill_session_to_skill(
                        turns,
                        skill_name=skill_arg,
                        orchestrator=state.get("orchestrator"),
                    )
                    LAST_SUGGESTED_LEARN_SLUG = None
                    chat_history.text += (
                        f"\n[Learn] Saved skill '{result['name']}' ({result['steps']} steps, "
                        f"{result['source']}) -> {result['path']}\n"
                        "  The skill index was refreshed; it is available on the next turn.\n"
                    )
                except Exception as exc:
                    chat_history.text += f"\n[Learn] Could not distill the session: {exc}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/routine":
                from zelyr.engine.skills_and_memory import (
                    SkillRoutineRunner,
                    SkillRoutineStore,
                    clear_routine_history,
                    parse_routine_history_args,
                    read_routine_history,
                )

                store = SkillRoutineStore()
                sub = parts[1].lower() if len(parts) > 1 else "list"
                if sub in ("list", "ls"):
                    routines = store.list_routines(include_disabled=True)
                    if not routines:
                        chat_history.text += (
                            "\n[Routines] No scheduled routines configured. "
                            "Usage: /routine add <skill_name> <schedule>\n"
                        )
                    else:
                        lines = ["\n[Routines]"]
                        for r in routines:
                            state_lbl = "active" if r.enabled else "paused"
                            status_lbl = r.last_status or "never"
                            ran_lbl = (
                                datetime.fromtimestamp(r.last_run_at).strftime("%Y-%m-%d %H:%M:%S")
                                if r.last_run_at is not None
                                else "never"
                            )
                            summary_sfx = f" — {r.last_summary}" if r.last_summary else ""
                            lines.append(
                                f"  {r.id}  [{state_lbl}]  skill={r.skill_name}  "
                                f"schedule={r.schedule}  last={status_lbl} ({ran_lbl}){summary_sfx}"
                            )
                        chat_history.text += "\n".join(lines) + "\n"
                elif sub == "add":
                    if len(parts) < 4:
                        chat_history.text += (
                            "\n[Routines] Usage: /routine add <skill_name> <schedule>\n"
                        )
                    else:
                        skill_name = parts[2].strip()
                        schedule_str = " ".join(parts[3:]).strip()
                        try:
                            created = store.add_routine(skill_name, schedule_str)
                            chat_history.text += (
                                f"\n[Routines] ✓ Scheduled '{created.skill_name}' "
                                f"({created.id}) on '{created.schedule}'.\n"
                            )
                        except Exception as exc:
                            chat_history.text += f"\n[Routines] {exc}\n"
                elif sub in ("remove", "delete", "rm"):
                    if len(parts) < 3:
                        chat_history.text += "\n[Routines] Usage: /routine remove <id_or_skill>\n"
                    else:
                        target_id = " ".join(parts[2:]).strip()
                        if store.remove_routine(target_id):
                            chat_history.text += f"\n[Routines] ✓ Removed routine '{target_id}'.\n"
                        else:
                            chat_history.text += f"\n[Routines] No routine matching '{target_id}'.\n"
                elif sub in ("pause", "resume"):
                    if len(parts) < 3:
                        chat_history.text += f"\n[Routines] Usage: /routine {sub} <id_or_skill>\n"
                    else:
                        target_id = " ".join(parts[2:]).strip()
                        updated = store.set_enabled(target_id, enabled=(sub == "resume"))
                        if updated is None:
                            chat_history.text += f"\n[Routines] No routine matching '{target_id}'.\n"
                        else:
                            state_lbl = "active" if updated.enabled else "paused"
                            chat_history.text += (
                                f"\n[Routines] ✓ Routine '{updated.skill_name}' ({updated.id}) is now {state_lbl}.\n"
                            )
                elif sub in ("run", "dry-run"):
                    dry_flag = (sub == "dry-run") or any(
                        tok.lower() in ("--dry-run", "--dry") for tok in parts[2:]
                    )
                    target_tokens = [
                        tok for tok in parts[2:] if tok.lower() not in ("--dry-run", "--dry")
                    ]
                    target_id = " ".join(target_tokens).strip()
                    if not target_id:
                        chat_history.text += "\n[Routines] Usage: /routine run <id_or_skill> [--dry-run]\n"
                    else:
                        runner = SkillRoutineRunner(orchestrator=state.get("orchestrator"))

                        async def _exec_tui_routine() -> None:
                            try:
                                res = await runner.run_routine(target_id, dry_run=dry_flag)
                                rtn = res["routine"]
                                chat_history.text += (
                                    f"\n[Routines] Run '{rtn['skill_name']}' ({rtn['id']}) -> "
                                    f"{res['status']}: {res['summary']}\n"
                                )
                            except Exception as exc:
                                chat_history.text += f"\n[Routines] {exc}\n"
                            chat_history.buffer.cursor_position = len(chat_history.text)
                            get_app().invalidate()

                        try:
                            running_loop = asyncio.get_running_loop()
                        except RuntimeError:
                            running_loop = None

                        if running_loop is not None and running_loop.is_running():
                            get_app().create_background_task(_exec_tui_routine())
                            return False
                        asyncio.run(_exec_tui_routine())
                        return False
                elif sub == "history":
                    if len(parts) >= 3 and parts[2].lower() == "clear":
                        cleared = clear_routine_history()
                        chat_history.text += f"\n[Routines] ✓ Cleared {cleared} routine history entry(ies).\n"
                    else:
                        routine_filter, limit_n = parse_routine_history_args(parts[2:])
                        entries = read_routine_history(routine_filter=routine_filter, limit=limit_n)
                        if not entries:
                            chat_history.text += "\n[Routines] No routine execution history recorded.\n"
                        else:
                            lines = ["\n[Routine History]"]
                            for entry in entries:
                                ts_val = entry.get("timestamp")
                                ts_str = (
                                    datetime.fromtimestamp(float(ts_val)).strftime("%Y-%m-%d %H:%M:%S")
                                    if isinstance(ts_val, (int, float))
                                    else "-"
                                )
                                st_lbl = str(entry.get("status") or "unknown")
                                mode_tag = "[cached]" if str(entry.get("execution_mode") or "").lower() == "cached_trajectory" else "[llm]"
                                if entry.get("dry_run"):
                                    st_lbl += " (dry-run)"
                                lines.append(
                                    f"  {ts_str}  {entry.get('skill_name')} ({entry.get('routine_id')})  "
                                    f"[{st_lbl}] {mode_tag} — {entry.get('summary', '')}"
                                )
                            chat_history.text += "\n".join(lines) + "\n"
                else:
                    chat_history.text += (
                        "\n[Routines] Usage: /routine [list|add <skill> <schedule>|run <id_or_skill> [--dry-run]|"
                        "pause <id_or_skill>|resume <id_or_skill>|history [id_or_skill|clear] [limit]|remove <id_or_skill>]\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/mcp":
                import shlex
                from zelyr.tools.mcp_client import (
                    add_mcp_preset,
                    get_mcp_servers,
                    list_mcp_presets,
                    probe_mcp_servers,
                    remove_mcp_server,
                    set_mcp_servers,
                    upsert_mcp_server,
                )

                try:
                    mcp_parts = shlex.split(text)
                except ValueError as exc:
                    chat_history.text += f"\n[MCP] Invalid quoting: {exc}\n"
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    get_app().invalidate()
                    return False

                cfg = get_config()
                if len(mcp_parts) == 1:
                    MCP_MENU_ITEMS = _build_mcp_menu_items(cfg)
                    MCP_MENU_INDEX = 0
                    active_modal = "mcp"
                    MODAL_VISIBLE = True
                    modal_search_field.read_only = True
                    modal_search_field.text = ""
                    modal_search_field.prompt = "  Navigate: "
                    get_app().layout.focus(modal_search_field)
                    get_app().invalidate()
                    return False
                sub = mcp_parts[1].lower() if len(mcp_parts) > 1 else "list"
                if sub == "list":
                    servers = get_mcp_servers(cfg)
                    lines = ["\n[MCP] Configured servers:"]
                    if not servers:
                        lines.append("  (none)")
                    for name, spec in servers.items():
                        if isinstance(spec, dict):
                            command = " ".join([str(spec.get("command", "")), *[str(a) for a in spec.get("args", [])]])
                        else:
                            command = str(spec)
                        lines.append(f"  {name:<14} {command}")
                    lines.append(f"  Presets: {', '.join(list_mcp_presets())}")
                    lines.append(
                        "  Usage: /mcp add <name> <command> [args...] | "
                        "/mcp add <preset> | /mcp remove <name> | /mcp probe [name]"
                    )
                    chat_history.text += "\n".join(lines) + "\n"
                elif sub == "probe":
                    target = mcp_parts[2] if len(mcp_parts) > 2 else None
                    try:
                        results = probe_mcp_servers(cfg, target)
                    except Exception as exc:
                        results = [{"name": target or "all", "ok": False, "error": str(exc)}]
                    lines = ["\n[MCP] Live probe:"]
                    for result in results:
                        if result.get("ok"):
                            tools = ", ".join(result.get("tools") or []) or "(no tools)"
                            lines.append(
                                f"  ✓ {result.get('name', '?'):<12} "
                                f"proto={result.get('protocol_version')} "
                                f"stateless={'yes' if result.get('stateless') else 'no'} "
                                f"tools={tools}"
                            )
                        else:
                            lines.append(
                                f"  ✗ {result.get('name', '?'):<12} "
                                f"{result.get('error') or 'probe failed'}"
                            )
                    chat_history.text += "\n".join(lines) + "\n"
                elif sub == "add":
                    if len(mcp_parts) < 3:
                        chat_history.text += (
                            "\n[MCP] Usage: /mcp add <name> <command> [args...] | "
                            "/mcp add <git|fetch|filesystem>\n"
                        )
                    elif len(mcp_parts) == 3:
                        try:
                            name = add_mcp_preset(cfg, mcp_parts[2], workspace=Path.cwd())
                            chat_history.text += f"\n[MCP] Added preset '{name}'. It starts on next launch.\n"
                        except Exception as exc:
                            chat_history.text += f"\n[MCP] {exc}\n"
                    else:
                        server_name = mcp_parts[2]
                        command = mcp_parts[3]
                        extra_args = mcp_parts[4:]
                        try:
                            cfg_path = upsert_mcp_server(server_name, command, args=extra_args)
                            servers = get_mcp_servers(cfg)
                            servers[server_name] = {"command": command, "args": extra_args}
                            set_mcp_servers(cfg, servers)
                            chat_history.text += (
                                f"\n[MCP] Saved server '{server_name}' -> {cfg_path}\n"
                            )
                        except Exception as exc:
                            chat_history.text += f"\n[MCP] {exc}\n"
                elif sub in ("remove", "rm", "delete"):
                    if len(mcp_parts) < 3:
                        chat_history.text += "\n[MCP] Usage: /mcp remove <name>\n"
                    else:
                        target = mcp_parts[2]
                        try:
                            removed_mem = remove_mcp_server(cfg, target, persist=False)
                            removed_disk = remove_mcp_server(target)
                        except Exception as exc:
                            chat_history.text += f"\n[MCP] {exc}\n"
                            removed_mem = removed_disk = False
                        else:
                            if removed_mem or removed_disk:
                                chat_history.text += f"\n[MCP] Removed server '{target}'.\n"
                            else:
                                chat_history.text += f"\n[MCP] No configured server named '{target}'.\n"
                else:
                    chat_history.text += (
                        "\n[MCP] Usage: /mcp [list|add <name> <command> [args...]|"
                        "add <preset>|remove <name>|probe [name]]\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/pty":
                from zelyr.engine.pty_sessions import (
                    PTYSessionError,
                    extract_pty_subcommand_rest,
                    get_default_pty_manager,
                    parse_pty_open_command,
                    parse_pty_send_command,
                )

                mgr = get_default_pty_manager()
                sub = parts[1].lower() if len(parts) > 1 else "list"
                if sub == "list":
                    sessions = mgr.list_sessions()
                    lines = ["\n[PTY] Active sessions:"]
                    if not sessions:
                        lines.append("  (no active PTY sessions)")
                    else:
                        for sess in sessions:
                            status_lbl = "alive" if sess.get("alive") else f"exited({sess.get('exit_code')})"
                            alias = str(sess.get("name") or "").strip()
                            sid_lbl = f"{sess.get('session_id', '?')} [{alias}]" if alias else str(sess.get("session_id", "?"))
                            lines.append(
                                f"  {sid_lbl:<18} "
                                f"{status_lbl:<10} "
                                f"{sess.get('cols')}x{sess.get('rows')} "
                                f"idle={sess.get('idle_seconds', 0):.1f}s "
                                f"{sess.get('command', '')}"
                            )
                    lines.append("  Usage: /pty [list|open [--name <alias>] <command...>|send <session_id> <text|--key K|--keys K1,K2,...>|read <session_id>|resize <session_id> <cols> <rows>|log <session_id> [limit]|save <session_id> [path]|learn <session_id> [skill_name]|close <session_id|all>]")
                    chat_history.text += "\n".join(lines) + "\n"
                elif sub == "log":
                    if len(parts) < 3:
                        chat_history.text += "\n[PTY] Usage: /pty log <session_id> [limit]\n"
                    else:
                        limit = 50
                        if len(parts) >= 4:
                            try:
                                limit = max(1, int(parts[3]))
                            except ValueError:
                                chat_history.text += f"\n[PTY] Invalid limit {parts[3]!r}; expected an integer.\n"
                                chat_history.buffer.cursor_position = len(chat_history.text)
                                get_app().invalidate()
                                return False
                        try:
                            entries = mgr.get_transcript(parts[2], limit=limit)
                            lines = [f"\n[PTY {parts[2]} log] ({len(entries)} event(s)):"]
                            if not entries:
                                lines.append("  (no recorded events)")
                            else:
                                for ev in entries:
                                    summary = ev.get("summary") or ""
                                    summary_part = f" -> {summary}" if summary else ""
                                    lines.append(
                                        f"  [{ev.get('timestamp', '')}] {ev.get('event', '?'):<6} "
                                        f"{ev.get('detail', '')}{summary_part}"
                                    )
                            chat_history.text += "\n".join(lines) + "\n"
                        except PTYSessionError as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "learn":
                    if len(parts) < 3:
                        chat_history.text += "\n[PTY] Usage: /pty learn <session_id> [skill_name]\n"
                    else:
                        skill_arg = parts[3] if len(parts) >= 4 else None
                        try:
                            skill_path = mgr.distill_to_skill(parts[2], skill_name=skill_arg)
                            slug = skill_path.parent.name
                            chat_history.text += (
                                f"\n[PTY] Distilled skill '{slug}' -> {skill_path}\n"
                                f"  Tip: schedule with /routine add {slug} \"<schedule>\"\n"
                            )
                        except (PTYSessionError, ValueError, OSError) as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "save":
                    if len(parts) < 3:
                        chat_history.text += "\n[PTY] Usage: /pty save <session_id> [path]\n"
                    else:
                        out_arg = parts[3] if len(parts) >= 4 else None
                        try:
                            saved_path = mgr.export_transcript(parts[2], output_path=out_arg)
                            chat_history.text += f"\n[PTY] Exported transcript to: {saved_path}\n"
                        except (PTYSessionError, OSError) as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "read":
                    if len(parts) < 3:
                        chat_history.text += "\n[PTY] Usage: /pty read <session_id>\n"
                    else:
                        try:
                            snap = mgr.read_sync(parts[2])
                            cur = snap.get("cursor") or {}
                            status_lbl = (
                                "alive"
                                if snap.get("alive")
                                else f"exited({snap.get('exit_code')})"
                            )
                            screen_txt = snap.get("screen_text") or "(empty screen)"
                            chat_history.text += (
                                f"\n[PTY {snap.get('session_id')}] "
                                f"status={status_lbl} "
                                f"size={snap.get('cols')}x{snap.get('rows')} "
                                f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})\n"
                                f"{screen_txt}\n"
                            )
                        except PTYSessionError as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "open":
                    raw_cmd = extract_pty_subcommand_rest(text, "open")
                    if not raw_cmd:
                        chat_history.text += "\n[PTY] Usage: /pty open [--name <alias>] <command...>\n"
                    else:
                        try:
                            command_bin, command_args, session_name = parse_pty_open_command(raw_cmd)
                            snap = mgr.open_session_sync(command_bin, args=command_args, name=session_name)
                            cur = snap.get("cursor") or {}
                            status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
                            alias_sfx = f" [{snap['name']}]" if snap.get("name") else ""
                            screen_txt = snap.get("screen_text") or "(empty screen)"
                            chat_history.text += (
                                f"\n[PTY] Opened session '{snap.get('session_id')}'{alias_sfx} "
                                f"status={status_lbl} "
                                f"size={snap.get('cols')}x{snap.get('rows')} "
                                f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})\n"
                                f"{screen_txt}\n"
                            )
                        except (PTYSessionError, ValueError, OSError) as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "send":
                    raw_send = extract_pty_subcommand_rest(text, "send")
                    try:
                        session_id, send_text, send_keys = parse_pty_send_command(raw_send)
                        snap = mgr.send_sync(session_id, text=send_text, keys=send_keys)
                        cur = snap.get("cursor") or {}
                        status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
                        screen_txt = snap.get("screen_text") or "(empty screen)"
                        chat_history.text += (
                            f"\n[PTY {snap.get('session_id')}] "
                            f"status={status_lbl} "
                            f"size={snap.get('cols')}x{snap.get('rows')} "
                            f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})\n"
                            f"{screen_txt}\n"
                        )
                    except (PTYSessionError, ValueError, OSError) as exc:
                        chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "resize":
                    if len(parts) < 5:
                        chat_history.text += "\n[PTY] Usage: /pty resize <session_id> <cols> <rows>\n"
                    else:
                        try:
                            cols_val = int(parts[3])
                            rows_val = int(parts[4])
                        except ValueError:
                            chat_history.text += "\n[PTY] Invalid dimensions: cols and rows must be positive integers.\n"
                        else:
                            if cols_val <= 0 or rows_val <= 0:
                                chat_history.text += "\n[PTY] Invalid dimensions: cols and rows must be positive integers.\n"
                            else:
                                try:
                                    snap = mgr.resize_sync(parts[2], cols=cols_val, rows=rows_val)
                                    chat_history.text += (
                                        f"\n[PTY] Resized session '{snap.get('session_id')}' "
                                        f"to {snap.get('cols')}x{snap.get('rows')}.\n"
                                    )
                                except PTYSessionError as exc:
                                    chat_history.text += f"\n[PTY] {exc}\n"
                elif sub == "close":
                    if len(parts) < 3:
                        chat_history.text += "\n[PTY] Usage: /pty close <session_id|all>\n"
                    elif parts[2].lower() == "all":
                        closed_count = mgr.close_all()
                        chat_history.text += f"\n[PTY] Closed {closed_count} PTY session(s).\n"
                    else:
                        try:
                            res = mgr.close(parts[2])
                            chat_history.text += f"\n[PTY] Closed session '{res.get('session_id')}'.\n"
                        except PTYSessionError as exc:
                            chat_history.text += f"\n[PTY] {exc}\n"
                else:
                    chat_history.text += "\n[PTY] Usage: /pty [list|open [--name <alias>] <command...>|send <session_id> <text|--key K|--keys K1,K2,...>|read <session_id>|resize <session_id> <cols> <rows>|log <session_id> [limit]|save <session_id> [path]|learn <session_id> [skill_name]|close <session_id|all>]\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/resume":
                if len(parts) == 1:
                    _refresh_conversations()
                    CONVERSATION_INDEX = 0
                    active_modal = "conversations"
                    MODAL_VISIBLE = True
                    input_field.read_only = True
                    modal_search_field.text = ""
                    get_app().layout.focus(modal_search_field)
                    get_app().invalidate()
                    return False
                from zelyr.db.memory import get_session_messages
                from zelyr.llm.protocol_tags import strip_control_tokens
                from zelyr.llm.thinking_parser import split_thinking_text

                historical = get_session_messages(CURRENT_SESSION_ID)
                if historical:
                    short_sid = CURRENT_SESSION_ID[:20]
                    chat_lines = [f"[Resumed session {short_sid} with {len(historical)} messages]\n"]
                    for msg in historical:
                        role = msg["role"]
                        content = msg.get("content", "")
                        if role == "user":
                            chat_lines.append(format_you_turn(content))
                        elif role == "assistant":
                            thought_txt, visible_txt = split_thinking_text(str(content or ""))
                            visible_txt = strip_control_tokens(visible_txt).strip()
                            if thought_txt.strip():
                                t_tokens = estimate_thinking_tokens(thought_txt)
                                chat_lines.append(f"\n  ▸ Thought ({t_tokens} tokens)\n")
                            chat_lines.append(format_zelyr_turn(visible_txt))
                            if msg.get("tool_calls"):
                                try:
                                    tc_list = json.loads(msg["tool_calls"]) if isinstance(msg["tool_calls"], str) else msg["tool_calls"]
                                    for tc in tc_list:
                                        fname = tc.get("function", {}).get("name", "")
                                        chat_lines.append(format_tool_strip(str(fname), {}, status="success") + "\n")
                                except:
                                    pass
                        elif role == "system":
                            chat_lines.append(f"\n  │ system  {content}\n")
                    chat_history.text = "".join(chat_lines) + "\n"
                else:
                    _refresh_conversations()
                    CONVERSATION_INDEX = 0
                    active_modal = "conversations"
                    MODAL_VISIBLE = True
                    input_field.read_only = True
                    modal_search_field.text = ""
                    get_app().layout.focus(modal_search_field)
                    get_app().invalidate()
                    return False
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/cwd":
                chat_history.text += f"\n[CWD] {Path.cwd()}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/soul":
                from zelyr.config import get_config_dir
                from zelyr.engine.skills_and_memory import (
                    SOUL_FILENAME,
                    init_soul_file,
                    load_agent_soul,
                )

                sub = parts[1].lower() if len(parts) > 1 else "show"
                soul_file = Path(get_config_dir()).expanduser() / SOUL_FILENAME
                try:
                    if sub == "init":
                        init_soul_file()
                        chat_history.text += f"\n[Soul] ✓ Initialized {soul_file} (0o600)\n"
                    elif sub in ("edit-path", "path"):
                        chat_history.text += f"\n[Soul] {soul_file}\n"
                    else:
                        content = load_agent_soul()
                        chat_history.text += (
                            f"\n[Soul] {soul_file}\n  ---\n"
                            + ("".join(f"  {line}\n" for line in content.splitlines()) or "  (empty)\n")
                            + ("  Run /soul init to create a starter SOUL.md.\n" if not content else "")
                        )
                except Exception as exc:
                    chat_history.text += f"\n[Soul] Failed ({exc}).\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/heartbeat":
                from zelyr.config import get_config_dir
                from zelyr.engine.skills_and_memory import (
                    HEARTBEAT_FILENAME,
                    init_heartbeat_file,
                    parse_heartbeat_checks,
                    run_heartbeat_check,
                )

                sub = parts[1].lower() if len(parts) > 1 else "status"
                hb_file = Path(get_config_dir()).expanduser() / HEARTBEAT_FILENAME
                try:
                    if sub == "init":
                        init_heartbeat_file()
                        chat_history.text += f"\n[Heartbeat] ✓ Initialized {hb_file} (0o600)\n"
                    elif sub == "run":
                        result = run_heartbeat_check()
                        if not result.get("available"):
                            chat_history.text += "\n[Heartbeat] No HEARTBEAT.md configured; run /heartbeat init.\n"
                        elif result.get("ok"):
                            chat_history.text += "\n[Heartbeat] HEARTBEAT_OK (silent)\n"
                        else:
                            chat_history.text += (
                                f"\n[Heartbeat] ALERT: {result.get('alerts', 0)} anomaly(ies)\n"
                                + "".join(
                                    f"  ⚠ {c.get('check')}: {c.get('detail')}\n"
                                    for c in result.get("checks", [])
                                    if not c.get("ok")
                                )
                            )
                    else:
                        checks = parse_heartbeat_checks(hb_file.read_text(encoding="utf-8")) if hb_file.is_file() else []
                        chat_history.text += (
                            f"\n[Heartbeat] {hb_file} · {len(checks)} check(s)\n"
                            + "".join(f"  - {c}\n" for c in checks)
                        )
                except Exception as exc:
                    chat_history.text += f"\n[Heartbeat] Failed ({exc}).\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/fix":
                issue = " ".join(parts[1:]).strip()
                if not issue:
                    chat_history.text += "\n[Fix] Usage: /fix <issue>\n"
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    get_app().invalidate()
                else:
                    async def _run_fix_task(issue_text: str = issue) -> None:
                        from zelyr.tools.run_tests import run_self_repair_loop

                        try:
                            result = await asyncio.to_thread(run_self_repair_loop, issue_text)
                            if result.get("ok"):
                                chat_history.text += (
                                    f"\n[Fix] ✓ Repaired after {len(result.get('attempts') or [])} attempt(s).\n"
                                )
                            else:
                                chat_history.text += f"\n[Fix] ✗ {result.get('error')}\n"
                                for failed in (result.get("test") or {}).get("failed_tests", [])[:5]:
                                    chat_history.text += f"  {failed}\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Fix] Failed: {exc}\n"
                        chat_history.buffer.cursor_position = len(chat_history.text)
                        get_app().invalidate()

                    get_app().create_background_task(_run_fix_task())
                return False
            if cmd == "/init":
                from zelyr.engine.briefing import bootstrap_workstation

                try:
                    report = bootstrap_workstation(force=(len(parts) > 1 and parts[1].lower() == "force"))
                    chat_history.text += (
                        f"\n[Init] Zelyr initialized -> {report['config_dir']} "
                        f"({len(report['created'])} created, {len(report['existing'])} existing)\n"
                    )
                except Exception as exc:
                    chat_history.text += f"\n[Init] Failed: {exc}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/briefing":
                from zelyr.engine.briefing import build_workstation_briefing, render_briefing_text

                report = build_workstation_briefing()
                text = render_briefing_text(report)
                if len(parts) > 1 and parts[1].lower() == "notify":
                    try:
                        from zelyr.engine.remote_router import send_remote_notification

                        send_remote_notification(text)
                        text += "\n[briefing] pushed to configured remote channels"
                    except Exception as exc:
                        text += f"\n[briefing] notify failed: {exc}"
                chat_history.text += "\n" + text + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/goal":
                from zelyr.engine import goals

                sub = parts[1].lower() if len(parts) > 1 else "list"
                if sub in ("list", "ls"):
                    items = goals.list_goals()
                    if not items:
                        chat_history.text += "\n[Goal] No goals configured. Use /goal add <title>.\n"
                    else:
                        chat_history.text += "\n[Goal] Goals:\n" + "".join(
                            f"  {g.get('id')} [{g.get('status')}] {g.get('title')}\n"
                            for g in items
                        )
                elif sub == "add":
                    title = " ".join(parts[2:]).strip()
                    if not title:
                        chat_history.text += "\n[Goal] Usage: /goal add <title>\n"
                    else:
                        created = goals.create_goal(title)
                        chat_history.text += f"\n[Goal] ✓ Created {created['goal']['id']}: {title}\n"
                elif sub == "step":
                    goal_id = parts[2] if len(parts) > 2 else ""
                    if not goal_id:
                        chat_history.text += "\n[Goal] Usage: /goal step <goal_id>\n"
                    else:
                        result = goals.advance_goal(goal_id)
                        if result.get("ok"):
                            g = result.get("goal") or {}
                            chat_history.text += (
                                f"\n[Goal] {goal_id} -> {g.get('status')}"
                                f" ({result.get('step', {}).get('status') if result.get('step') else 'no step'})\n"
                            )
                        else:
                            chat_history.text += f"\n[Goal] {result.get('error')}\n"
                else:
                    chat_history.text += "\n[Goal] Usage: /goal [list|add <title>|step <id>]\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/distill":
                from zelyr.engine.skills_and_memory import distill_memory_from_messages

                messages = []
                if CURRENT_SESSION_ID:
                    try:
                        from zelyr.db.memory import get_session_messages

                        messages = get_session_messages(CURRENT_SESSION_ID)
                    except Exception:
                        messages = []
                result = distill_memory_from_messages(messages)
                chat_history.text += (
                    f"\n[Distill] {result.get('added_count', 0)} added, "
                    f"{result.get('duplicate_count', 0)} duplicate(s), "
                    f"{len(result.get('skipped') or [])} skipped\n"
                    + "".join(f"  + {fact}\n" for fact in result.get("added") or [])
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd in ("/approvals", "/approve", "/deny"):
                from zelyr.engine.approvals import list_pending_approvals, resolve_approval

                if cmd == "/approvals":
                    tickets = list_pending_approvals()
                    if not tickets:
                        chat_history.text += "\n[Approvals] No pending approvals.\n"
                    else:
                        chat_history.text += "\n[Approvals] Pending:\n" + "".join(
                            f"  {t.get('id')}  {t.get('tool')}  {t.get('reason')}\n"
                            for t in tickets
                        )
                else:
                    approval_id = parts[1] if len(parts) > 1 else ""
                    if not approval_id:
                        chat_history.text += f"\n[Approvals] Usage: {cmd} <apr_id>\n"
                    else:
                        result = resolve_approval(approval_id, approved=(cmd == "/approve"))
                        if result.get("ok"):
                            chat_history.text += (
                                f"\n[Approvals] {approval_id} -> {result.get('status')}\n"
                            )
                        else:
                            chat_history.text += (
                                f"\n[Approvals] {result.get('error')}\n"
                            )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/flow":
                from zelyr.engine.workflows import WorkflowStore, run_workflow

                sub = parts[1].lower() if len(parts) > 1 else "list"
                store = WorkflowStore()
                if sub == "graph":
                    from zelyr.engine.workflows import render_workflow_graph

                    graph_name = parts[2] if len(parts) > 2 else ""
                    if not graph_name:
                        chat_history.text += "\n[Flow] Usage: /flow graph <name> [--mermaid]\n"
                    else:
                        try:
                            graph = render_workflow_graph(
                                store.load(graph_name),
                                mermaid="--mermaid" in parts[3:],
                            )
                            chat_history.text += "\n" + graph + "\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Flow] Graph failed: {exc}\n"
                elif sub == "templates":
                    from zelyr.engine.workflows import list_workflow_templates

                    templates = list_workflow_templates()
                    chat_history.text += "\n[Flow] Templates:\n" + "".join(
                        f"  {t.get('name')} [{t.get('trigger')}] {t.get('description')}\n"
                        for t in templates
                    )
                elif sub == "install":
                    from zelyr.engine.workflows import install_workflow_template

                    template_name = parts[2] if len(parts) > 2 else ""
                    custom_name = parts[4] if len(parts) > 4 and parts[3] == "--as" else None
                    if not template_name:
                        chat_history.text += "\n[Flow] Usage: /flow install <template> [--as NEW_NAME]\n"
                    else:
                        try:
                            installed = install_workflow_template(
                                template_name, custom_name=custom_name
                            )
                            chat_history.text += (
                                f"\n[Flow] ✓ {installed.get('name')} -> {installed.get('path')}\n"
                            )
                        except Exception as exc:
                            chat_history.text += f"\n[Flow] Install failed: {exc}\n"
                elif sub == "generate":
                    from zelyr.engine.workflows import generate_workflow_from_prompt

                    prompt = " ".join(parts[2:]).strip()
                    if not prompt:
                        chat_history.text += "\n[Flow] Usage: /flow generate <plain-English prompt>\n"
                    else:
                        try:
                            generated = generate_workflow_from_prompt(prompt)
                            chat_history.text += (
                                f"\n[Flow] ✓ Generated {generated['workflow']['name']} "
                                f"-> {generated['path']} (0o600)\n"
                            )
                        except Exception as exc:
                            chat_history.text += f"\n[Flow] Generate failed: {exc}\n"
                elif sub == "new":
                    name = parts[2] if len(parts) > 2 else ""
                    if not name:
                        chat_history.text += "\n[Flow] Usage: /flow new <name>\n"
                    else:
                        try:
                            path = store.create(name)
                            chat_history.text += f"\n[Flow] ✓ Created {path} (0o600)\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Flow] Create failed: {exc}\n"
                elif sub == "run":
                    name = parts[2] if len(parts) > 2 else ""
                    dry_run = "--dry-run" in parts[3:]
                    if not name:
                        chat_history.text += "\n[Flow] Usage: /flow run <name> [--dry-run]\n"
                    else:
                        async def _run_flow_task(wf_name: str = name, wf_dry: bool = dry_run) -> None:
                            try:
                                result = await run_workflow(wf_name, dry_run=wf_dry)
                                chat_history.text += (
                                    f"\n[Flow] {wf_name} -> {result.get('status')} "
                                    f"({len(result.get('steps') or [])} step(s))\n"
                                )
                                for step in result.get("steps") or []:
                                    if step.get("error"):
                                        chat_history.text += f"  ⚠ {step.get('id')}: {step.get('error')}\n"
                            except Exception as exc:
                                chat_history.text += f"\n[Flow] Run failed: {exc}\n"
                            chat_history.buffer.cursor_position = len(chat_history.text)
                            get_app().invalidate()

                        asyncio.ensure_future(_run_flow_task())
                elif sub == "history":
                    records = store.history(limit=10)
                    if not records:
                        chat_history.text += "\n[Flow] No workflow runs recorded yet.\n"
                    else:
                        chat_history.text += "\n[Flow] Recent runs:\n" + "".join(
                            f"  {rec.get('run_id')} {rec.get('workflow')} -> {rec.get('status')}\n"
                            for rec in records
                        )
                else:
                    names = store.names()
                    chat_history.text += (
                        "\n[Flow] "
                        + (", ".join(names) if names else "No workflows configured. Run /flow new <name>.")
                        + "\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/memory":
                from zelyr.engine.skills_and_memory import (
                    UserMemory,
                    append_memory_fact,
                    compact_memory_file,
                    format_memory_budget,
                    get_memory_budget_stats,
                    remove_memory_entries,
                )
                sub = parts[1].lower() if len(parts) > 1 else "show"
                if sub in ("show", "list"):
                    try:
                        stats = get_memory_budget_stats()
                        memory_line = format_memory_budget(stats)
                        contents = UserMemory().read()
                        chat_history.text += (
                            f"\n[Memory] {memory_line}\n"
                            f"  path={stats['path']}\n"
                            f"  remaining={stats['remaining_chars']:,} chars"
                            f"  near_limit={'yes' if stats['near_limit'] else 'no'}\n"
                            "  ---\n"
                            + "".join(f"  {line}\n" for line in contents.splitlines())
                        )
                    except Exception as exc:
                        chat_history.text += f"\n[Memory] Budget unavailable ({exc}).\n"
                elif sub == "add":
                    fact = " ".join(parts[2:]).strip()
                    if not fact:
                        chat_history.text += "\n[Memory] Usage: /memory add <fact>\n"
                    else:
                        try:
                            result = append_memory_fact(fact)
                            if result.get("added"):
                                chat_history.text += f"\n[Memory] ✓ Added: - {result['fact']}\n"
                            elif result.get("duplicate"):
                                chat_history.text += (
                                    f"\n[Memory] Already present: {result['fact']}\n"
                                )
                            else:
                                chat_history.text += f"\n[Memory] ⚠ {result.get('warning', 'Not added.')}\n"
                            chat_history.text += f"  {format_memory_budget(result)}\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Memory] Add failed ({exc}).\n"
                elif sub == "remove":
                    query = " ".join(parts[2:]).strip()
                    if not query:
                        chat_history.text += "\n[Memory] Usage: /memory remove <query|line>\n"
                    else:
                        try:
                            result = remove_memory_entries(query)
                            if result.get("removed"):
                                removed = "; ".join(
                                    line.strip() for line in result.get("removed_lines", [])
                                )
                                chat_history.text += (
                                    f"\n[Memory] ✓ Removed {result['removed']} line(s): {removed}\n"
                                )
                            else:
                                chat_history.text += f"\n[Memory] {result.get('warning', 'Nothing removed.')}\n"
                            chat_history.text += f"  {format_memory_budget(result)}\n"
                        except Exception as exc:
                            chat_history.text += f"\n[Memory] Remove failed ({exc}).\n"
                elif sub == "compact":
                    try:
                        result = compact_memory_file()
                        saved = int(result["before_chars"]) - int(result["after_chars"])
                        chat_history.text += (
                            f"\n[Memory] ✓ Compacted {result['before_chars']:,} -> "
                            f"{result['after_chars']:,} chars (saved {saved:,}; "
                            f"{result['removed_lines']} line(s) removed)\n"
                            f"  {format_memory_budget(result)}\n"
                        )
                    except Exception as exc:
                        chat_history.text += f"\n[Memory] Compaction failed ({exc}).\n"
                else:
                    chat_history.text += (
                        "\n[Memory] Usage: /memory [show|add <fact>|remove <query|line>|compact]\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/recall":
                from zelyr.engine.skills_and_memory import search_local_knowledge

                query = " ".join(parts[1:]).strip()
                if not query:
                    chat_history.text += (
                        "\n[Recall] Usage: /recall <query> "
                        "(searches MEMORY.md, SKILL.md, and past sessions)\n"
                    )
                else:
                    try:
                        hits = search_local_knowledge(query, limit=10)
                    except Exception as exc:
                        hits = []
                        chat_history.text += f"\n[Recall] Search failed ({exc}).\n"
                    if hits:
                        badges = {
                            "memory": "[MEMORY]",
                            "skill": "[SKILL]",
                            "session": "[SESSION]",
                        }
                        chat_history.text += f"\n[Recall] \"{query}\" — {len(hits)} hit(s)\n"
                        for hit in hits:
                            badge = badges.get(str(hit.get("source")), "[KNOWLEDGE]")
                            chat_history.text += (
                                f"  {badge} {hit.get('title', '')} · {hit.get('location', '')}\n"
                                f"      {hit.get('snippet', '')}\n"
                            )
                    elif query:
                        chat_history.text += f"\n[Recall] No local matches for \"{query}\".\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/gateway":
                from zelyr.engine.gateway_daemon import format_gateway_slash_command

                raw_gw_args = text[len("/gateway") :].strip()
                if not raw_gw_args:
                    GATEWAY_MENU_INDEX = 0
                    GATEWAY_MENU_MESSAGE = ""
                    active_modal = "gateway"
                    MODAL_VISIBLE = True
                    modal_search_field.read_only = True
                    modal_search_field.text = ""
                    modal_search_field.prompt = "  Navigate: "
                    get_app().layout.focus(modal_search_field)
                    get_app().invalidate()
                    return False
                msg = format_gateway_slash_command(raw_gw_args)
                chat_history.text += f"\n{msg}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/status":
                from zelyr.core.ipc import ACTIVE_DAEMONS
                from zelyr.engine.skills_and_memory import (
                    format_memory_budget,
                    get_memory_budget_stats,
                )

                cfg = get_config()
                budget = getattr(state.get("orchestrator"), "last_budget", None)
                budget_line = budget.to_dict() if hasattr(budget, "to_dict") else "not started"
                tracker = ACTIVE_PROGRESS
                progress_line = tracker.progress_line() if tracker is not None else "no active plan"
                num_daemons = len(ACTIVE_DAEMONS)
                cron_count, cron_ok = get_scheduler_job_count()
                try:
                    memory_line = format_memory_budget(get_memory_budget_stats())
                except Exception:
                    memory_line = "Memory: unavailable"
                chat_history.text += (
                    "\n[Status]\n"
                    f"  model={getattr(cfg, 'ollama_model', 'unknown')}  "
                    f"policy={getattr(cfg, 'execution_policy_mode', None) or 'conservative'}  "
                    f"thinking={'On' if THINKING_EXPANDED else 'Off'}\n"
                    f"  ollama={cfg.get_effective_ollama_base_url()}  provider={getattr(cfg, 'provider', 'ollama')}\n"
                    f"  session={CURRENT_SESSION_ID[:10]}  cwd={Path.cwd()}\n"
                    f"  daemons={num_daemons}  cron={cron_count if cron_ok else 'unavailable'}\n"
                    f"  {progress_line}\n"
                    f"  budget={budget_line}\n"
                    f"  {memory_line}\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/progress":
                tracker = ACTIVE_PROGRESS
                if tracker is None or not tracker.get_milestones():
                    chat_history.text += "\n[Progress] No active milestones recorded.\n"
                else:
                    chat_history.text += "\n[Progress]\n" + tracker.format_prompt_block() + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/policy":
                from zelyr.engine.execution_policy import ExecutionPolicyEngine, ExecutionPolicyConfig

                cfg = get_config()
                policy_mode = getattr(cfg, "execution_policy_mode", None) or "conservative"
                pol_engine = ExecutionPolicyEngine(
                    config=ExecutionPolicyConfig(
                        policy_mode=policy_mode,
                        risk_defaults=dict(getattr(cfg, "execution_policy_risk_defaults", {}) or {}),
                        tool_overrides=dict(getattr(cfg, "execution_policy_tool_overrides", {}) or {}),
                    )
                )
                chat_history.text += (
                    f"\n[Policy] mode={policy_mode}  caller_ring={getattr(state.get('orchestrator'), 'caller_ring', 'n/a')}\n"
                    f"  allowed_tools={getattr(state.get('orchestrator'), 'allowed_tools', None)}\n"
                    f"  risk_defaults={pol_engine.config.risk_defaults or 'default'}\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/undo":
                from zelyr.engine.checkpoints import list_checkpoints, undo_last_checkpoint

                sub = parts[1].lower() if len(parts) > 1 else "restore"
                if sub == "diff":
                    from zelyr.engine.checkpoints import diff_checkpoint

                    cp_id = parts[2] if len(parts) > 2 and parts[2].startswith("cp_") else None
                    diff = diff_checkpoint(cp_id)
                    if not diff.get("ok"):
                        chat_history.text += f"\n[Undo] Diff failed: {diff.get('error')}\n"
                    elif not diff.get("changed"):
                        chat_history.text += f"\n[Undo] No changes since checkpoint {diff.get('checkpoint')}.\n"
                    else:
                        chat_history.text += "\n" + str(diff.get("diff") or "") + "\n"
                elif sub in ("list", "ls"):
                    records = list_checkpoints(limit=10)
                    if not records:
                        chat_history.text += "\n[Undo] No file checkpoints recorded yet.\n"
                    else:
                        chat_history.text += "\n[Undo] Recent file checkpoints:\n" + "".join(
                            f"  {rec.get('id')}  {rec.get('path')}\n" for rec in records
                        )
                else:
                    checkpoint_id = None
                    if len(parts) > 1 and sub not in ("restore", "last"):
                        checkpoint_id = parts[1]
                    result = undo_last_checkpoint(checkpoint_id)
                    if result.get("ok"):
                        chat_history.text += (
                            f"\n[Undo] ✓ Restored {result.get('path')} "
                            f"from checkpoint {result.get('checkpoint')}\n"
                        )
                    else:
                        chat_history.text += f"\n[Undo] {result.get('error')}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/doctor":
                from zelyr.core.ipc import ACTIVE_DAEMONS
                from zelyr.tools.browser_extension import get_bridge

                fix_text = ""
                if len(parts) > 1 and parts[1].lower() == "fix":
                    from zelyr.engine.skills_and_memory import run_doctor_auto_fixes

                    fixes_applied = run_doctor_auto_fixes()
                    if fixes_applied:
                        fix_text = "  auto_fixes:\n" + "".join(
                            f"    - {item}\n" for item in fixes_applied
                        )
                    else:
                        fix_text = "  auto_fixes: none (already healthy)\n"

                cfg = get_config()
                bridge = get_bridge()
                cron_count, cron_ok = get_scheduler_job_count()
                ollama_ok = False
                try:
                    import urllib.request

                    base = getattr(cfg, "ollama_base_url", "http://127.0.0.1:11434").rstrip("/")
                    with urllib.request.urlopen(f"{base}/api/tags", timeout=1.5) as resp:
                        ollama_ok = int(getattr(resp, "status", 200)) == 200
                except Exception:
                    pass
                try:
                    from zelyr.engine.config_diagnostics import (
                        collect_ollama_cache_diagnostics,
                        format_ollama_cache_diagnostics,
                    )

                    cache_report = collect_ollama_cache_diagnostics(config=cfg)
                    cache_text = format_ollama_cache_diagnostics(cache_report)
                except Exception as exc:
                    cache_text = f"Ollama KV-Cache Diagnostics:\n  unavailable ({exc})"
                try:
                    from zelyr.engine.skills_and_memory import (
                        build_context_snapshot,
                        collect_subsystem_telemetry,
                    )

                    snapshot = build_context_snapshot(
                        config=cfg,
                        orchestrator=state.get("orchestrator"),
                    )
                    cctx = snapshot["context"]
                    cmem = snapshot["memory"]
                    ckv = snapshot["kv_cache"]
                    context_line = (
                        f"  context: preset={snapshot['active_preset'] or 'custom'} "
                        f"model={snapshot['model']} ctx={snapshot['num_ctx']:,} "
                        f"used~{cctx['total_estimated_tokens']:,} "
                        f"({cctx['pct_context_used']:.0f}%) "
                        f"kv={'warm' if ckv['cache_warm'] else 'cold'} "
                        f"memory={cmem['used_chars']}/{cmem['max_chars']} "
                        f"skills={snapshot['skills']['count']} "
                        f"mcp={snapshot['mcp_servers']['count']}\n"
                    )
                    sub_t = collect_subsystem_telemetry(config=cfg)
                    sm = sub_t["memory"]
                    sr = sub_t["routines"]
                    smcp = sub_t["mcp_servers"]
                    srust = sub_t.get("rust_accel") or {}
                    py_state = "on" if srust.get("py_extension") else "off"
                    cli_state = "on" if srust.get("fast_cli") else "off"
                    mcp_names = ", ".join(smcp["names"][:6]) or "none"
                    telemetry_block = (
                        f"  Memory:       {sm['used_chars']:,}/{sm['budget_chars']:,} chars ({sm['pct_used']:.0f}%)\n"
                        f"  Skills:       {sub_t['skills']['count']}\n"
                        f"  Routines:     {sr['enabled']}/{sr['total']} enabled (failures={sr['recent_failures']})\n"
                        f"  MCP Servers:  {smcp['configured']} ({mcp_names})\n"
                        f"  PTY Sessions: {sub_t['pty_sessions']['active']} active\n"
                        f"  Rust Accel:   py_extension={py_state}, fast_cli={cli_state}\n"
                    )
                except Exception as exc:
                    context_line = f"  context: unavailable ({exc})\n"
                    telemetry_block = ""
                chat_history.text += (
                    "\n[Doctor]\n"
                    f"  python=PASS  ollama={'PASS' if ollama_ok else 'FAIL'}  "
                    f"browser_bridge={'PASS' if bridge.is_connected() or bridge.server is not None else 'FAIL'}\n"
                    f"  chromium={'PASS' if shutil.which('chromium') else 'FAIL'}  "
                    f"daemons={len(ACTIVE_DAEMONS)}  cron={cron_count if cron_ok else 'unavailable'}\n"
                    f"  ledger={getattr(cfg, 'db_path', 'zelyr.db')}\n"
                    f"{fix_text}"
                    f"{context_line}"
                    f"{telemetry_block}"
                    f"{cache_text}\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/ver":
                chat_history.text += f"\n[Version] Zelyr TUI {VERSION}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/help":
                lines = [f"  {k:<10} - {v}" for k, v in COMMAND_REGISTRY.items()]
                chat_history.text += "\n[Commands]\n" + "\n".join(lines) + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/copy":
                target, mode, error = resolve_copy_payload(
                    parts[1:],
                    get_config(),
                    last_response=last_ai_response,
                )
                if error or not target:
                    chat_history.text += f"\n[Copy] {error or 'No response to copy.'}\n"
                else:
                    method = copy_text_to_clipboard(target)
                    label = "full turn (incl. tools)" if mode == COPY_MODE_ALL else "response"
                    chat_history.text += (
                        f"\n[Copy] ✓ Copied {label} to clipboard (via {method}).\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/copymode":
                cfg = get_config()
                if len(parts) > 1:
                    cfg.copy_mode = normalize_copy_mode(parts[1])
                cfg.save()
                chat_history.text += (
                    f"\n[Copy Mode] {copy_mode_label(cfg.copy_mode)}"
                    " (use /copymode response|all).\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd in ("/ollama", "/host"):
                cfg = get_config()
                if len(parts) > 1:
                    target_url = normalize_ollama_url(" ".join(parts[1:]))
                    reachable, models = probe_ollama_server(target_url)
                    if not reachable:
                        chat_history.text += f"\n[Ollama] ✗ Could not reach {target_url} within 3s.\n"
                    else:
                        cfg.ollama_base_url = target_url
                        cfg.save()
                        orchestrator = state.get("orchestrator")
                        if orchestrator is not None:
                            try:
                                orchestrator.ollama_base_url = target_url
                            except Exception:
                                pass
                        chat_history.text += (
                            f"\n[Ollama] ✓ Active host: {target_url}\n"
                            f"  Models discovered: {len(models)}"
                            + (f" ({', '.join(models[:6])})" if models else "")
                            + "\n"
                        )
                else:
                    current = cfg.get_effective_ollama_base_url()
                    reachable, models = probe_ollama_server(current)
                    chat_history.text += (
                        f"\n[Ollama] host={current} status={'ready' if reachable else 'unreachable'}\n"
                        f"  models={len(models)} provider={getattr(cfg, 'provider', 'ollama')}\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/preset":
                cfg = get_config()
                args = parts[1:]
                action = args[0].lower() if args else "list"

                def _preset_line(name: str, entry: dict[str, Any], active: str) -> str:
                    marker = "*" if name == active else " "
                    return (
                        f"  {marker} {name:<16} {str(entry.get('provider', 'ollama')):<10} "
                        f"{str(entry.get('model', '')):<22} "
                        f"{format_num_ctx_short(entry.get('ollama_num_ctx')):<7} "
                        f"{entry.get('ollama_base_url', '')}\n"
                    )

                def _describe_preset(name: str, entry: dict[str, Any]) -> str:
                    return (
                        f"{entry.get('provider', 'ollama')} / {entry.get('model', '')} · "
                        f"{format_num_ctx_short(entry.get('ollama_num_ctx'))} @ "
                        f"{entry.get('ollama_base_url', '')}"
                    )

                if not args or action in ("list", "ls"):
                    presets = cfg.model_presets or {}
                    active = getattr(cfg, "active_preset", "") or ""
                    header = f"\n[Presets] {len(presets)} saved"
                    if active:
                        header += f" · active: {active}"
                    chat_history.text += header + "\n"
                    for name in sorted(presets):
                        chat_history.text += _preset_line(name, presets[name] or {}, active)
                    chat_history.text += (
                        "  /preset save <name> · /preset use <name> · /preset remove <name>\n"
                    )
                elif action == "save":
                    if len(args) < 2:
                        chat_history.text += "\n[Preset] Usage: /preset save <name>\n"
                    else:
                        try:
                            saved = cfg.save_model_preset(args[1])
                            chat_history.text += (
                                f"\n[Preset] ✓ Saved '{normalize_model_preset_name(args[1])}' "
                                f"({_describe_preset(args[1], saved)})\n"
                            )
                        except ValueError as exc:
                            chat_history.text += f"\n[Preset] {exc}\n"
                elif action in ("use", "switch"):
                    if len(args) < 2:
                        chat_history.text += "\n[Preset] Usage: /preset use <name>\n"
                    else:
                        try:
                            applied = cfg.apply_model_preset(args[1])
                            CURRENT_NUM_CTX = int(applied["ollama_num_ctx"])
                            sync_orchestrator_to_config(state.get("orchestrator"), cfg)
                            chat_history.text += (
                                f"\n[Preset] ✓ Active '{normalize_model_preset_name(args[1])}' → "
                                f"{_describe_preset(args[1], applied)}\n"
                            )
                        except (KeyError, ValueError) as exc:
                            detail = exc.args[0] if exc.args else str(exc)
                            chat_history.text += f"\n[Preset] {detail}\n"
                elif action in ("remove", "delete", "rm"):
                    if len(args) < 2:
                        chat_history.text += "\n[Preset] Usage: /preset remove <name>\n"
                    else:
                        try:
                            cfg.delete_model_preset(args[1])
                            chat_history.text += (
                                f"\n[Preset] ✓ Removed '{normalize_model_preset_name(args[1])}'.\n"
                            )
                        except (KeyError, ValueError) as exc:
                            detail = exc.args[0] if exc.args else str(exc)
                            chat_history.text += f"\n[Preset] {detail}\n"
                else:
                    # Bare /preset <name> is shorthand for /preset use <name>.
                    try:
                        applied = cfg.apply_model_preset(args[0])
                        CURRENT_NUM_CTX = int(applied["ollama_num_ctx"])
                        sync_orchestrator_to_config(state.get("orchestrator"), cfg)
                        chat_history.text += (
                            f"\n[Preset] ✓ Active '{normalize_model_preset_name(args[0])}' → "
                            f"{_describe_preset(args[0], applied)}\n"
                        )
                    except (KeyError, ValueError) as exc:
                        detail = exc.args[0] if exc.args else str(exc)
                        chat_history.text += f"\n[Preset] {detail}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/provider":
                cfg = get_config()
                if len(parts) > 1:
                    provider = parts[1].lower()
                    if provider not in {"ollama", "openrouter", "openai", "anthropic", "custom"}:
                        chat_history.text += "\n[Provider] Use ollama|openrouter|openai|anthropic|custom.\n"
                    else:
                        cfg.provider = provider
                        if len(parts) > 2:
                            cfg.provider_base_url = " ".join(parts[2:]).strip()
                        cfg.save()
                        chat_history.text += (
                            f"\n[Provider] ✓ {provider}"
                            + (f" @ {cfg.provider_base_url}" if cfg.provider_base_url else "")
                            + "\n"
                        )
                else:
                    cfg = get_config()
                    key = (cfg.api_keys or {}).get(getattr(cfg, "provider", "ollama"), "")
                    chat_history.text += (
                        f"\n[Provider] {getattr(cfg, 'provider', 'ollama')}"
                        + (f" @ {cfg.provider_base_url}" if cfg.provider_base_url else "")
                        + f"  key={mask_secret(key)}\n"
                    )
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/key":
                if len(parts) < 3:
                    chat_history.text += "\n[Key] Usage: /key <provider> <api_key>\n"
                else:
                    provider = parts[1].lower()
                    key = " ".join(parts[2:]).strip()
                    cfg = get_config()
                    cfg.api_keys[provider] = key
                    env_map = {
                        "openrouter": "OPENROUTER_API_KEY",
                        "openai": "OPENAI_API_KEY",
                        "anthropic": "ANTHROPIC_API_KEY",
                        "custom": "ZELYR_CUSTOM_API_KEY",
                    }
                    if provider in env_map:
                        os.environ[env_map[provider]] = key
                    cfg.save()
                    chat_history.text += f"\n[Key] ✓ {provider} key saved: {mask_secret(key)}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/mouse":
                global MOUSE_CAPTURE
                MOUSE_CAPTURE = not MOUSE_CAPTURE
                app = get_app()
                try:
                    app.mouse_support = MOUSE_CAPTURE
                except Exception:
                    pass
                chat_history.text += (
                    f"\n[Mouse] Terminal mouse capture {'on' if MOUSE_CAPTURE else 'off (native selection)'}.\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()
                return False
            if cmd == "/settings":
                SETTINGS_INDEX = 0
                SETTINGS_EDITING = False
                active_modal = "settings"
                MODAL_VISIBLE = True
                input_field.read_only = True
                modal_search_field.text = ""
                modal_search_field.read_only = True
                modal_search_field.prompt = "  Navigate: "
                app = get_app()
                try:
                    app.layout.focus(modal_search_field)
                except Exception:
                    pass
                app.invalidate()
                return False
            if cmd == "/vim":
                cfg = get_config()
                if len(parts) > 1:
                    cfg.vim_mode = parts[1].lower() in {"on", "true", "1", "enable", "enabled"}
                else:
                    cfg.vim_mode = not bool(getattr(cfg, "vim_mode", False))
                cfg.save()
                app = get_app()
                chat_history.text += (
                    f"\n[Keybindings] Alt+HJKL navigation {'on' if cfg.vim_mode else 'off'}.\n"
                )
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()
                return False
            if cmd == "/model":
                if len(parts) > 1:
                    cfg = get_config()
                    model_id = " ".join(parts[1:]).strip()
                    cfg.ollama_model = model_id
                    if model_id.lower().startswith(("openrouter/", "openai/", "anthropic/", "custom/")):
                        cfg.provider = model_id.split("/", 1)[0].lower()
                    cfg.save()
                    orchestrator = state.get("orchestrator")
                    if orchestrator is not None:
                        try:
                            orchestrator.model = model_id
                        except Exception:
                            pass
                    chat_history.text += f"\n[Model] ✓ {model_id}\n"
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    get_app().invalidate()
                    return False
                MODAL_VISIBLE = True
                active_modal = "model"
                input_field.text = ""
                input_field.read_only = True
                app = get_app()
                try:
                    app.layout.focus(modal_search_field)
                except Exception:
                    pass
                app.create_background_task(fetch_local_models())
                app.invalidate()
                return False
            if cmd == "/effort":
                if len(parts) > 1:
                    arg = parts[1].lower()
                    for i, t in enumerate(EFFORT_TIERS):
                        if t["label"].lower() == arg:
                            effort_index = i
                            if t["category"] == "compute":
                                CURRENT_EFFORT = t["label"] if t["id"] == "ultra" else t["label"].capitalize()
                                CURRENT_COGNITIVE_MODE = "Standard"
                            else:
                                CURRENT_COGNITIVE_MODE = t["label"].capitalize() + " [BETA]"
                                if t["id"] == "adhd":
                                    CURRENT_COGNITIVE_MODE = "ADHD [BETA]"
                                elif t["id"] == "overthinking":
                                    CURRENT_COGNITIVE_MODE = "Overthinking [BETA]"
                            chat_history.text += f"\n[Effort] Set to {t['label']}\n"
                            chat_history.buffer.cursor_position = len(chat_history.text)
                            get_app().invalidate()
                            return False
                MODAL_VISIBLE = True
                active_modal = "effort"
                get_app().invalidate()
                return False
            if cmd == "/mode":
                modes = ["Standard", "Overthinking [BETA]", "ADHD [BETA]"]
                idx = modes.index(CURRENT_COGNITIVE_MODE) if CURRENT_COGNITIVE_MODE in modes else 0
                CURRENT_COGNITIVE_MODE = modes[(idx + 1) % len(modes)]
                chat_history.text += f"\n[Mode] Switched to {CURRENT_COGNITIVE_MODE}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False

            chat_history.text += f"\n[Unknown Command] {text}\n"
            chat_history.buffer.cursor_position = len(chat_history.text)
            return False

        global AUTO_SCROLL
        AUTO_SCROLL = True
        if chat_history.text == EMPTY_STATE_TEXT:
            chat_history.text = ""
        _ensure_autotitle(text)
        chat_history.text += format_you_turn(text) + "\n  Zelyr. ›  "
        chat_history.buffer.cursor_position = len(chat_history.text)
        from zelyr.db.memory import add_message
        add_message(CURRENT_SESSION_ID, "user", text)
        app = get_app()
        state["generating"] = True
        state["task"] = app.create_background_task(send_to_backend(text, app))
        return False

    history_path = config_dir() / "prompt_history.txt"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_history = FileHistory(str(history_path))
    try:
        prompt_history.load()
    except Exception:
        pass
    global PROMPT_HISTORY_STRINGS, PROMPT_HISTORY_INDEX
    try:
        PROMPT_HISTORY_STRINGS = list(prompt_history.get_strings())
    except Exception:
        PROMPT_HISTORY_STRINGS = []
    PROMPT_HISTORY_INDEX = len(PROMPT_HISTORY_STRINGS)

    from prompt_toolkit.layout.dimension import Dimension

    def _composer_max_h() -> int:
        tui_cfg = getattr(get_config(), "tui", None)
        try:
            return max(2, min(12, int(getattr(tui_cfg, "composer_max_height", 6))))
        except (TypeError, ValueError):
            return 6

    def _composer_height() -> int:
        try:
            cols = max(20, int(get_app().output.get_size().columns) - 8)
        except Exception:
            cols = 72
        text_val = input_field.buffer.text or ""
        total_lines = 0
        for line in text_val.split("\n"):
            total_lines += max(1, (len(line) + cols - 1) // cols) if line else 1
        return max(1, min(_composer_max_h(), total_lines))

    def _composer_dim(extra: int = 0) -> Dimension:
        h = _composer_height() + extra
        return Dimension(min=h, max=h, preferred=h, weight=0)

    def _composer_line_prefix(lineno: int, wrap_count: int) -> list[tuple[str, str]]:
        tui_cfg = getattr(get_config(), "tui", None)
        p_glyph = str(getattr(tui_cfg, "prompt", "❯") or "❯")
        if lineno == 0 and wrap_count == 0:
            return [("class:input-prompt", f"  {p_glyph} ")]
        return [("class:input-prompt", " " * (len(p_glyph) + 3))]

    input_field = TextArea(
        height=lambda: _composer_dim(),
        multiline=True,
        wrap_lines=True,
        get_line_prefix=_composer_line_prefix,
        accept_handler=handle_accept,
        completer=SlashCommandCompleter(),
        complete_while_typing=True,
        style="class:input-field",
    )
    input_field.buffer.history = prompt_history

    # 4. Window (Footer/Status bar)
    def get_footer_text() -> FormattedText:
        try:
            cols = max(40, int(get_app().output.get_size().columns))
        except Exception:
            cols = 80
        orch_obj = state.get("orchestrator")
        ledger = getattr(orch_obj, "current_ledger", None) if orch_obj is not None else None
        report = ledger.get_budget_report() if ledger is not None and hasattr(ledger, "get_budget_report") else {}
        usage = report.get("usage", {}) or {}
        limits = report.get("configured_limits", {}) or {}
        turns = usage.get("orchestration_turns", 0)
        max_turns = limits.get("max_orchestration_turns", 15)
        tools = usage.get("tool_calls", 0)
        max_tools = limits.get("max_tool_calls", 25)
        left = f" ChienGPT:{BRANCH_NAME or 'main'}"
        right = f"t:{turns}/{max_turns} · tool:{tools}/{max_tools}"
        available = max(0, cols - 1)
        gap = available - len(left) - len(right)
        if gap >= 1:
            line = left + " " * gap + right
        elif len(left) <= available:
            line = left
        else:
            line = left[:available]
        return FormattedText([("class:muted", line)])

    footer_window = Window(
        content=FormattedTextControl(get_footer_text),
        height=1,
        dont_extend_height=True,
        style="class:footer",
    )

    # -----------------------------------------------------------------------
    # Modal Float Layout
    # -----------------------------------------------------------------------
    @Condition
    def is_modal_open() -> bool:
        return MODAL_VISIBLE or active_modal is not None

    @Condition
    def is_effort_modal_open() -> bool:
        return MODAL_VISIBLE or active_modal == "effort"

    @Condition
    def is_model_modal_open() -> bool:
        return MODAL_VISIBLE and active_modal == "model"


    def handle_modal_search_change(buff):
        global filtered_model_list, model_index, COMMAND_FILTER, CONVERSATION_FILTER, CONVERSATION_INDEX
        query = buff.text.lower()
        if active_modal == "model":
            filtered_model_list = [m for m in model_list if query in m.lower()]
            model_index = max(0, min(model_index, len(filtered_model_list) - 1))
        elif active_modal == "commands":
            COMMAND_FILTER = query
        elif active_modal == "conversations":
            CONVERSATION_FILTER = query
            CONVERSATION_INDEX = 0
        elif active_modal == "settings" and SETTINGS_EDITING:
            pass
        get_app().invalidate()

    modal_search_field = TextArea(
        height=1,
        prompt="  Search: ",
        multiline=False,
        style="class:system-alert",
    )

    trace_field = TextArea(text="", read_only=True, scrollbar=True, wrap_lines=True)
    modal_search_field.buffer.on_text_changed += handle_modal_search_change

    modal_kb = KeyBindings()
    @modal_kb.add("up")
    def _model_up(event: Any) -> None:
        global model_index, CONVERSATION_INDEX, MCP_MENU_INDEX, GATEWAY_MENU_INDEX
        if active_modal == "conversations":
            CONVERSATION_INDEX = max(0, CONVERSATION_INDEX - 1)
        elif active_modal == "settings":
            global SETTINGS_INDEX
            SETTINGS_INDEX = max(0, SETTINGS_INDEX - 1)
        elif active_modal == "mcp":
            MCP_MENU_INDEX = max(0, MCP_MENU_INDEX - 1)
        elif active_modal == "gateway":
            GATEWAY_MENU_INDEX = max(0, GATEWAY_MENU_INDEX - 1)
        else:
            model_index = max(0, model_index - 1)
        event.app.invalidate()
        
    @modal_kb.add("down")
    def _model_down(event: Any) -> None:
        global model_index, CONVERSATION_INDEX, MCP_MENU_INDEX, GATEWAY_MENU_INDEX
        if active_modal == "conversations":
            query = CONVERSATION_FILTER.strip().lower()
            visible = [
                item for item in CONVERSATIONS
                if not query
                or query in str(item.get("title") or "").lower()
                or query in str(item.get("id") or "").lower()
            ]
            CONVERSATION_INDEX = min(max(0, len(visible) - 1), CONVERSATION_INDEX + 1)
        elif active_modal == "settings":
            global SETTINGS_INDEX
            SETTINGS_INDEX = min(len(_settings_rows()) - 1, SETTINGS_INDEX + 1)
        elif active_modal == "mcp":
            MCP_MENU_INDEX = min(max(0, len(MCP_MENU_ITEMS) - 1), MCP_MENU_INDEX + 1)
        elif active_modal == "gateway":
            GATEWAY_MENU_INDEX = min(2, GATEWAY_MENU_INDEX + 1)
        else:
            model_index = min(len(filtered_model_list) - 1, model_index + 1)
        event.app.invalidate()
        
    @modal_kb.add("escape", "j")
    @modal_kb.add("escape", "J")
    def _modal_alt_j(event: Any) -> None:
        _modal_nav_down()
        event.app.invalidate()

    @modal_kb.add("escape", "k")
    @modal_kb.add("escape", "K")
    def _modal_alt_k(event: Any) -> None:
        _modal_nav_up()
        event.app.invalidate()

    @modal_kb.add("escape", "h")
    @modal_kb.add("escape", "H")
    def _modal_alt_h(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(-1, state.get("orchestrator"))
        elif active_modal in ("model", "effort"):
            effort_index = max(0, effort_index - 1)
        event.app.invalidate()

    @modal_kb.add("escape", "l")
    @modal_kb.add("escape", "L")
    def _modal_alt_l(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(1, state.get("orchestrator"))
        elif active_modal in ("model", "effort"):
            effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)
        event.app.invalidate()

    _hjkl_direct_filter = Condition(
        lambda: active_modal in ("mcp", "gateway") or (active_modal == "settings" and not SETTINGS_EDITING)
    )

    @modal_kb.add("j", filter=_hjkl_direct_filter)
    @modal_kb.add("J", filter=_hjkl_direct_filter)
    def _modal_plain_j(event: Any) -> None:
        _modal_nav_down()
        event.app.invalidate()

    @modal_kb.add("k", filter=_hjkl_direct_filter)
    @modal_kb.add("K", filter=_hjkl_direct_filter)
    def _modal_plain_k(event: Any) -> None:
        _modal_nav_up()
        event.app.invalidate()

    @modal_kb.add("h", filter=_hjkl_direct_filter)
    @modal_kb.add("H", filter=_hjkl_direct_filter)
    def _modal_plain_h(event: Any) -> None:
        if active_modal == "settings":
            _apply_settings_toggle(-1, state.get("orchestrator"))
        event.app.invalidate()

    @modal_kb.add("l", filter=_hjkl_direct_filter)
    @modal_kb.add("L", filter=_hjkl_direct_filter)
    def _modal_plain_l(event: Any) -> None:
        if active_modal == "settings":
            _apply_settings_toggle(1, state.get("orchestrator"))
        event.app.invalidate()

    @modal_kb.add("left")
    def _model_effort_left(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(-1, state.get("orchestrator"))
            event.app.invalidate()
            return
        effort_index = max(0, effort_index - 1)
        event.app.invalidate()

    @modal_kb.add("right")
    def _model_effort_right(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(1, state.get("orchestrator"))
            event.app.invalidate()
            return
        effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)
        event.app.invalidate()
        
    @modal_kb.add("enter")
    def _model_confirm(event: Any) -> None:
        global CURRENT_EFFORT, CURRENT_COGNITIVE_MODE, MODAL_VISIBLE, active_modal, CONVERSATION_INDEX, CONVERSATION_RENAMING, CURRENT_SESSION_TITLE, SETTINGS_EDITING
        if active_modal == "gateway":
            global GATEWAY_MENU_INDEX, GATEWAY_QR_SESSION, GATEWAY_QR_STATUS, GATEWAY_MENU_MESSAGE
            from zelyr.engine.gateway import poll_qr_pairing_status, resolve_reachable_gateway_host, start_qr_pairing_over_http
            from zelyr.engine.gateway_daemon import get_gateway_daemon_status, start_gateway_daemon, stop_gateway_daemon

            snap = get_gateway_daemon_status()
            running = bool(snap.get("running"))
            port = int(snap.get("port") or 41146)
            actions = _gateway_menu_actions(running, GATEWAY_QR_SESSION is not None)
            if 0 <= GATEWAY_MENU_INDEX < len(actions):
                chosen = actions[GATEWAY_MENU_INDEX]["action"]
                if chosen == "toggle":
                    if running:
                        stop_gateway_daemon()
                        GATEWAY_QR_SESSION = None
                        GATEWAY_QR_STATUS = ""
                        GATEWAY_MENU_MESSAGE = "Gateway stopped."
                    else:
                        # Always bind non-loopback with bearer auth strictly enabled (never --no-token).
                        res = start_gateway_daemon(host="0.0.0.0", port=port)
                        GATEWAY_MENU_MESSAGE = (
                            f"Gateway started (pid={res.get('pid')}, auth enabled)."
                            if res.get("ok")
                            else f"Start failed: {res.get('error')}"
                        )
                elif chosen == "qr":
                    if not running:
                        start_res = start_gateway_daemon(host="0.0.0.0", port=port)
                        if not start_res.get("ok"):
                            GATEWAY_MENU_MESSAGE = f"Start failed: {start_res.get('error')}"
                            event.app.invalidate()
                            return
                    hinfo = resolve_reachable_gateway_host(port)
                    sess = start_qr_pairing_over_http(port=port, host_url=hinfo["url"])
                    if sess.get("ok"):
                        GATEWAY_QR_SESSION = sess
                        GATEWAY_QR_STATUS = "pending"
                        GATEWAY_MENU_MESSAGE = "Scan QR and tap matching number on phone."
                    else:
                        GATEWAY_MENU_MESSAGE = f"QR failed: {sess.get('error')}"
                elif chosen == "refresh":
                    if GATEWAY_QR_SESSION and GATEWAY_QR_SESSION.get("pairing_id"):
                        poll = poll_qr_pairing_status(port, str(GATEWAY_QR_SESSION["pairing_id"]))
                        GATEWAY_QR_STATUS = str(poll.get("status") or "pending")
                        if GATEWAY_QR_STATUS == "confirmed":
                            GATEWAY_MENU_MESSAGE = "Mobile device paired!"
                        else:
                            GATEWAY_MENU_MESSAGE = f"Status: {GATEWAY_QR_STATUS}"
                    else:
                        GATEWAY_MENU_MESSAGE = "Status refreshed."
            event.app.invalidate()
            return
        if active_modal == "mcp":
            global MCP_MENU_ITEMS, MCP_MENU_INDEX, ACTIVE_SPOTLESS_TIER
            if MCP_MENU_ITEMS and 0 <= MCP_MENU_INDEX < len(MCP_MENU_ITEMS):
                sel = MCP_MENU_ITEMS[MCP_MENU_INDEX]
                act = sel.get("action")
                name = str(sel.get("name") or "")
                cfg = get_config()
                if act == "add_preset":
                    from zelyr.tools.mcp_client import add_mcp_preset

                    try:
                        added = add_mcp_preset(cfg, name, workspace=Path.cwd())
                        if added == "spotless":
                            ACTIVE_SPOTLESS_TIER = "4b"
                        chat_history.text += f"\n[MCP] Added preset '{added}'.\n"
                    except Exception as exc:
                        chat_history.text += f"\n[MCP] {exc}\n"
                    MCP_MENU_ITEMS = _build_mcp_menu_items(cfg)
                    MCP_MENU_INDEX = min(MCP_MENU_INDEX, max(0, len(MCP_MENU_ITEMS) - 1))
                elif act == "remove":
                    from zelyr.tools.mcp_client import remove_mcp_server

                    try:
                        remove_mcp_server(cfg, name, persist=False)
                        remove_mcp_server(name)
                        if name == "spotless":
                            ACTIVE_SPOTLESS_TIER = None
                        chat_history.text += f"\n[MCP] Removed server '{name}'.\n"
                    except Exception as exc:
                        chat_history.text += f"\n[MCP] {exc}\n"
                    MCP_MENU_ITEMS = _build_mcp_menu_items(cfg)
                    MCP_MENU_INDEX = min(MCP_MENU_INDEX, max(0, len(MCP_MENU_ITEMS) - 1))
                elif act == "probe":
                    from zelyr.tools.mcp_client import probe_mcp_servers

                    try:
                        results = probe_mcp_servers(cfg, name)
                        r0 = results[0] if results else {"ok": False, "error": "no response"}
                        if r0.get("ok"):
                            chat_history.text += f"\n[MCP] ✓ {name} ready ({', '.join(r0.get('tools') or []) or 'no tools'})\n"
                        else:
                            chat_history.text += f"\n[MCP] ✗ {name}: {r0.get('error')}\n"
                    except Exception as exc:
                        chat_history.text += f"\n[MCP] ✗ {name}: {exc}\n"
                elif act == "custom":
                    MODAL_VISIBLE = False
                    active_modal = None
                    modal_search_field.read_only = False
                    modal_search_field.prompt = "  Search: "
                    input_field.read_only = False
                    input_field.text = "/mcp add "
                    input_field.buffer.cursor_position = len(input_field.text)
                    event.app.layout.focus(input_field)
            chat_history.buffer.cursor_position = len(chat_history.text)
            event.app.invalidate()
            return
        if active_modal == "settings":
            if SETTINGS_EDITING:
                cfg = get_config()
                cfg.ollama_base_url = normalize_ollama_url(modal_search_field.text)
                cfg.save()
                SETTINGS_EDITING = False
                modal_search_field.text = ""
                modal_search_field.read_only = True
                modal_search_field.prompt = "  Navigate: "
                return
            if SETTINGS_INDEX == 7:
                SETTINGS_EDITING = True
                modal_search_field.read_only = False
                modal_search_field.text = get_config().get_effective_ollama_base_url()
                modal_search_field.prompt = "  Host: "
                event.app.layout.focus(modal_search_field)
                event.app.invalidate()
                return
            _apply_settings_toggle(1, state.get("orchestrator"))
            event.app.invalidate()
            return
        if active_modal == "conversations":
            query = CONVERSATION_FILTER.strip().lower()
            visible = [
                item for item in CONVERSATIONS
                if not query
                or query in str(item.get("title") or "").lower()
                or query in str(item.get("id") or "").lower()
            ]
            if visible:
                target = visible[min(CONVERSATION_INDEX, len(visible) - 1)]
                if CONVERSATION_RENAMING:
                    new_title = modal_search_field.text.strip()
                    if new_title:
                        update_session_title(str(target.get("id")), new_title)
                        if str(target.get("id")) == CURRENT_SESSION_ID:
                            CURRENT_SESSION_TITLE = new_title
                        _refresh_conversations()
                    CONVERSATION_RENAMING = False
                    modal_search_field.text = ""
                    event.app.invalidate()
                    return
                _load_conversation(str(target.get("id")))
            MODAL_VISIBLE = False
            active_modal = None
            modal_search_field.text = ""
            input_field.read_only = False
            event.app.layout.focus(input_field)
            event.app.invalidate()
            return
        if active_modal == "commands":
            candidate = modal_search_field.text.strip()
            MODAL_VISIBLE = False
            active_modal = None
            modal_search_field.text = ""
            input_field.read_only = False
            event.app.layout.focus(input_field)
            event.app.invalidate()
            if candidate in COMMAND_REGISTRY:
                fake = SimpleNamespace(text=candidate, append_to_history=lambda: None)
                handle_accept(fake)
            return
        if filtered_model_list and model_index < len(filtered_model_list):
            selected_model = filtered_model_list[model_index]
            config = get_config()
            if str(selected_model).startswith("spotless:"):
                from zelyr.tools.spotless_plugin import activate_spotless_model

                act_res = activate_spotless_model(
                    selected_model,
                    active_local_model=getattr(config, "ollama_model", None),
                    config=config,
                )
                if act_res.get("ok"):
                    ACTIVE_SPOTLESS_TIER = str(act_res.get("tier") or "4b")
                    role_note = f"\n  Spotless handles vision/actions; {getattr(config, 'ollama_model', 'LLM')} handles reasoning/text."
                else:
                    role_note = ""
                chat_history.text += "\n" + str(act_res.get("message") or act_res.get("error") or "") + role_note + "\n"
            else:
                config.ollama_model = selected_model
                config.model_usage_counts[selected_model] = config.model_usage_counts.get(selected_model, 0) + 1
                tier = EFFORT_TIERS[effort_index]
                setattr(config, "effort_tier", tier["id"])
                config.save()
        tier = EFFORT_TIERS[effort_index]
        if tier["category"] == "compute":
            CURRENT_EFFORT = tier["label"] if tier["id"] == "ultra" else tier["label"].capitalize()
            CURRENT_COGNITIVE_MODE = "Standard"
        else:
            CURRENT_COGNITIVE_MODE = tier["label"].capitalize() + " [BETA]"
            if tier["id"] == "adhd":
                CURRENT_COGNITIVE_MODE = "ADHD [BETA]"
            elif tier["id"] == "overthinking":
                CURRENT_COGNITIVE_MODE = "Overthinking [BETA]"
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        input_field.read_only = False
        input_field.text = ""
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @modal_kb.add("n", filter=Condition(lambda: not modal_search_field.text and not CONVERSATION_RENAMING))
    def _conversation_new(event: Any) -> None:
        global MODAL_VISIBLE, active_modal, CONVERSATION_RENAMING
        if active_modal != "conversations":
            return
        _start_new_conversation()
        CONVERSATION_RENAMING = False
        _refresh_conversations()
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        input_field.read_only = False
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @modal_kb.add("r", filter=Condition(lambda: not modal_search_field.text and not CONVERSATION_RENAMING))
    def _conversation_rename(event: Any) -> None:
        global CONVERSATION_RENAMING
        if active_modal != "conversations":
            return
        CONVERSATION_RENAMING = True
        modal_search_field.prompt = "  Rename: "
        modal_search_field.text = ""
        event.app.layout.focus(modal_search_field)
        event.app.invalidate()

    @modal_kb.add("d", filter=Condition(lambda: not modal_search_field.text and not CONVERSATION_RENAMING))
    def _conversation_delete(event: Any) -> None:
        global CONVERSATION_INDEX
        if active_modal != "conversations":
            return
        query = CONVERSATION_FILTER.strip().lower()
        visible = [
            item for item in CONVERSATIONS
            if not query
            or query in str(item.get("title") or "").lower()
            or query in str(item.get("id") or "").lower()
        ]
        if visible:
            target = visible[min(CONVERSATION_INDEX, len(visible) - 1)]
            delete_session(str(target.get("id")))
            if str(target.get("id")) == CURRENT_SESSION_ID:
                _start_new_conversation()
            CONVERSATION_INDEX = max(0, CONVERSATION_INDEX - 1)
            _refresh_conversations()
        event.app.invalidate()

    @modal_kb.add("escape")
    def _model_escape(event: Any) -> None:
        global MODAL_VISIBLE, active_modal, SETTINGS_EDITING
        if active_modal == "settings":
            try:
                get_config().save()
            except Exception:
                pass
        SETTINGS_EDITING = False
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        modal_search_field.read_only = False
        modal_search_field.prompt = "  Search: "
        input_field.read_only = False
        event.app.layout.focus(input_field)
        event.app.invalidate()

    modal_search_field.control.key_bindings = modal_kb

    def get_modal_width() -> int:
        try:
            cols = get_app().output.get_size().columns
            preferred = 100 if active_modal in ["trace", "model"] else 80
            return max(30, min(preferred, cols - 4))
        except Exception:
            return 80

    def get_modal_height() -> int:
        try:
            rows = get_app().output.get_size().rows
            if active_modal == "settings":
                preferred = len(_settings_rows()) + 8
            elif active_modal == "gateway":
                preferred = 32 if GATEWAY_QR_SESSION else 14
            elif active_modal in ["model", "trace"]:
                preferred = 22
            else:
                preferred = 14
            return max(8, min(preferred, rows - 4))
        except Exception:
            return 22 if active_modal == "settings" else 14

    modal_frame = Frame(
        body=HSplit([
            ConditionalContainer(
                modal_search_field,
                filter=Condition(lambda: active_modal in ("model", "commands", "conversations", "settings")),
            ),
            ConditionalContainer(Window(content=FormattedTextControl(get_modal_content)), filter=Condition(lambda: active_modal != "trace")),
            ConditionalContainer(trace_field, filter=Condition(lambda: active_modal == "trace"))
        ]),
        title=get_modal_title, 
        style="class:modal-frame",
        height=get_modal_height,
        width=get_modal_width
    )

    modal_float = Float(
        content=ConditionalContainer(modal_frame, filter=is_modal_open)
    )



    ask_human_visible = False
    ask_human_prompt_id = ""
    ask_human_question = ""
    
    INTERRUPT_QUEUE = asyncio.Queue()
    ask_human_done_event = asyncio.Event()

    def handle_ask_human_accept(buff):
        nonlocal ask_human_visible, ask_human_prompt_id
        from zelyr.core.ipc import PENDING_PROMPTS
        text = buff.text
        buff.text = ""
        ask_human_visible = False
        
        if ask_human_prompt_id in PENDING_PROMPTS:
            f = PENDING_PROMPTS[ask_human_prompt_id]
            if not f.done():
                f.set_result(text)
                
        ask_human_done_event.set()
        
        get_app().layout.focus(input_field)
        get_app().invalidate()
        return False

    ask_human_input = TextArea(
        height=1,
        prompt="  ❯ ",
        multiline=False,
        wrap_lines=False,
        accept_handler=handle_ask_human_accept,
        style="class:input-field",
    )

    def get_ask_human_text():
        return FormattedText([("class:system-alert", f"\n ✋ Agent Requires Input:\n\n  {ask_human_question}\n\n")])

    ask_human_window = HSplit([
        Window(content=FormattedTextControl(get_ask_human_text), height=5),
        ask_human_input
    ])

    ask_human_frame = Frame(ask_human_window, title="Human Interrupt", style="class:modal-frame")

    @Condition
    def is_ask_human_open():
        return ask_human_visible

    ask_human_float = Float(
        content=ConditionalContainer(ask_human_frame, filter=is_ask_human_open),
    )

    def _composer_cols() -> int:
        try:
            return max(40, int(get_app().output.get_size().columns))
        except Exception:
            return 80

    def _composer_top_text() -> FormattedText:
        cols = _composer_cols()
        return FormattedText([("class:border", "╭" + "─" * max(0, cols - 2) + "╮")])

    def _composer_bottom_text() -> FormattedText:
        cols = _composer_cols()
        return FormattedText([("class:border", "╰" + "─" * max(0, cols - 2) + "╯")])

    def _composer_subbar_text() -> FormattedText:
        cols = _composer_cols()
        cfg = get_config()
        model = str(getattr(cfg, "ollama_model", "unknown"))
        model_display = _format_model_status(model, _resolve_active_spotless_badge(cfg))
        thinking = "on" if (THINKING_EXPANDED or bool(getattr(cfg, "show_thinking", True))) else "off"
        ctx_k = format_num_ctx_short(get_display_num_ctx())
        badge = endpoint_badge(cfg.get_effective_ollama_base_url(), model)
        left = f"{badge + ' · ' if badge else ''}{model_display} · {ctx_k} · thinking: {thinking}"
        if state.get("generating"):
            right = "esc / ctrl+c stop"
        elif cols >= 110:
            right = "ctrl+p shortcuts · ctrl+g conversations · ctrl+o thinking"
        elif cols >= 78:
            right = "ctrl+p · ctrl+g · ctrl+o"
        elif cols >= 58:
            right = "ctrl+p shortcuts"
        elif cols >= 44:
            right = "enter send · ctrl+p"
        else:
            right = "ctrl+p"
        line = f" {left}"
        if cols >= 64:
            line += " " * max(1, cols - len(line) - len(right) - 2) + right
        if len(line) > cols - 1:
            line = line[: max(0, cols - 2)].rstrip() + "…"
        return FormattedText([("class:muted", line)])

    def _composer_border_style() -> str:
        try:
            focused = get_app().current_buffer is input_field.buffer
        except Exception:
            focused = False
        return "class:border_focused" if focused else "class:border"

    composer_top = Window(
        content=FormattedTextControl(_composer_top_text),
        height=1,
        dont_extend_height=True,
        wrap_lines=False,
        style=_composer_border_style,
    )
    composer_row = VSplit(
        [
            Window(width=1, char="│", style=_composer_border_style),
            Window(width=1),
            input_field,
            Window(width=1, char="│", style=_composer_border_style),
        ],
        height=lambda: _composer_dim(),
        align="LEFT",
        style="class:composer",
    )
    composer_bottom = Window(
        content=FormattedTextControl(_composer_bottom_text),
        height=1,
        dont_extend_height=True,
        wrap_lines=False,
        style=_composer_border_style,
    )
    composer_subbar = Window(
        content=FormattedTextControl(_composer_subbar_text),
        height=1,
        dont_extend_height=True,
        wrap_lines=False,
        style="class:muted",
    )
    composer_frame = HSplit(
        [composer_top, composer_row, composer_bottom, composer_subbar],
        height=lambda: _composer_dim(3),
        style="class:composer",
    )

    # -----------------------------------------------------------------------
    # Root FloatContainer & Main Body HSplit
    # -----------------------------------------------------------------------
    main_body = HSplit([
        header_window,
        chat_history,
        composer_frame,
        footer_window,
    ], style="class:canvas")

    def _slash_menu_visible() -> bool:
        try:
            state_cs = input_field.buffer.complete_state
            return bool(
                state_cs is not None
                and state_cs.completions
                and input_field.buffer.document.text_before_cursor.lstrip().startswith("/")
            )
        except Exception:
            return False

    def _slash_menu_items() -> List[Tuple[str, str]]:
        try:
            cs = input_field.buffer.complete_state
            if cs is None:
                return []
            return [(c.text, _plain_meta(c.display_meta)) for c in cs.completions]
        except Exception:
            return []

    def _slash_menu_index() -> int:
        try:
            cs = input_field.buffer.complete_state
            return int(cs.complete_index or 0) if cs is not None else 0
        except Exception:
            return 0

    overlay_float = Float(
        top=3,
        left=4,
        content=ConditionalContainer(
            content=Window(
                content=FormattedTextControl(
                    lambda: FormattedText(active_overlay_content or [])
                ),
                style="class:ctx.card",
                dont_extend_height=True,
                dont_extend_width=True,
                height=14,
                width=OVERLAY_WIDTH,
                wrap_lines=False,
            ),
            filter=Condition(lambda: active_overlay_content is not None),
        ),
    )

    # The slash menu MUST stay last so it renders above any open overlay card.
    def _slash_menu_height() -> int:
        """Exact popup height: matched rows (capped) + overflow + 4 frame lines."""
        total = len(_slash_menu_items())
        if total <= 0:
            return 1
        rows = min(total, SLASH_MENU_MAX_ROWS)
        overflow = 1 if total > rows else 0
        return rows + overflow + 4

    slash_menu_float = Float(
        # bottom=5 places the popup flush on top of the 4-row composer + footer.
        bottom=5,
        left=3,
        content=ConditionalContainer(
            content=Window(
                content=FormattedTextControl(
                    lambda: render_slash_menu(
                        _slash_menu_items(),
                        _slash_menu_index(),
                    ),
                    show_cursor=False,
                ),
                style="class:slash-menu",
                dont_extend_height=True,
                dont_extend_width=True,
                height=_slash_menu_height,
                width=SLASH_MENU_WIDTH,
                wrap_lines=False,
            ),
            filter=Condition(_slash_menu_visible),
        ),
    )

    root_container = FloatContainer(
        content=main_body,
        floats=[
            modal_float,
            ask_human_float,
            overlay_float,
            slash_menu_float,
        ],
    )

    def _history_up_allowed() -> bool:
        try:
            return (
                input_field.buffer.complete_state is None
                and input_field.buffer.document.cursor_position_row == 0
            )
        except Exception:
            return False

    def _history_down_allowed() -> bool:
        try:
            doc = input_field.buffer.document
            return (
                input_field.buffer.complete_state is None
                and doc.cursor_position_row >= doc.line_count - 1
            )
        except Exception:
            return False

    def _scroll_chat(delta: int) -> None:
        global AUTO_SCROLL
        info = chat_history.window.render_info
        if not info:
            return
        current = chat_history.window.vertical_scroll or 0
        max_scroll = max(0, info.content_height - info.window_height)
        target = max(0, min(max_scroll, current + delta))
        chat_history.window.vertical_scroll = target
        update_auto_scroll(target, max_scroll)
        if AUTO_SCROLL:
            chat_history.buffer.cursor_position = len(chat_history.text)

    def _modal_nav_up() -> None:
        global SETTINGS_INDEX, CONVERSATION_INDEX, model_index, effort_index, MCP_MENU_INDEX, GATEWAY_MENU_INDEX
        if active_modal == "settings":
            SETTINGS_INDEX = max(0, SETTINGS_INDEX - 1)
        elif active_modal == "conversations":
            CONVERSATION_INDEX = max(0, CONVERSATION_INDEX - 1)
        elif active_modal == "mcp":
            MCP_MENU_INDEX = max(0, MCP_MENU_INDEX - 1)
        elif active_modal == "gateway":
            GATEWAY_MENU_INDEX = max(0, GATEWAY_MENU_INDEX - 1)
        elif active_modal == "model":
            model_index = max(0, model_index - 1)
        elif active_modal == "effort":
            effort_index = max(0, effort_index - 1)

    def _modal_nav_down() -> None:
        global SETTINGS_INDEX, CONVERSATION_INDEX, model_index, effort_index, MCP_MENU_INDEX, GATEWAY_MENU_INDEX
        if active_modal == "settings":
            SETTINGS_INDEX = min(len(_settings_rows()) - 1, SETTINGS_INDEX + 1)
        elif active_modal == "conversations":
            query = CONVERSATION_FILTER.strip().lower()
            visible = [
                item for item in CONVERSATIONS
                if not query
                or query in str(item.get("title") or "").lower()
                or query in str(item.get("id") or "").lower()
            ]
            CONVERSATION_INDEX = min(max(0, len(visible) - 1), CONVERSATION_INDEX + 1)
        elif active_modal == "mcp":
            MCP_MENU_INDEX = min(max(0, len(MCP_MENU_ITEMS) - 1), MCP_MENU_INDEX + 1)
        elif active_modal == "gateway":
            GATEWAY_MENU_INDEX = min(2, GATEWAY_MENU_INDEX + 1)
        elif active_modal == "model":
            model_index = min(max(0, len(filtered_model_list) - 1), model_index + 1)
        elif active_modal == "effort":
            effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)

    def _history_previous() -> None:
        global PROMPT_HISTORY_INDEX, PROMPT_HISTORY_DRAFT
        if not PROMPT_HISTORY_STRINGS:
            return
        if PROMPT_HISTORY_INDEX >= len(PROMPT_HISTORY_STRINGS):
            PROMPT_HISTORY_DRAFT = input_field.text
        PROMPT_HISTORY_INDEX = max(
            0, min(PROMPT_HISTORY_INDEX, len(PROMPT_HISTORY_STRINGS)) - 1
        )
        input_field.text = PROMPT_HISTORY_STRINGS[PROMPT_HISTORY_INDEX]
        input_field.buffer.cursor_position = len(input_field.text)

    def _history_next() -> None:
        global PROMPT_HISTORY_INDEX
        if not PROMPT_HISTORY_STRINGS:
            return
        if PROMPT_HISTORY_INDEX < len(PROMPT_HISTORY_STRINGS) - 1:
            PROMPT_HISTORY_INDEX += 1
            input_field.text = PROMPT_HISTORY_STRINGS[PROMPT_HISTORY_INDEX]
        else:
            PROMPT_HISTORY_INDEX = len(PROMPT_HISTORY_STRINGS)
            input_field.text = PROMPT_HISTORY_DRAFT
        input_field.buffer.cursor_position = len(input_field.text)

    def _nav_up(event: Any) -> None:
        if active_modal is not None:
            _modal_nav_up()
            event.app.invalidate()
            return
        if input_field.buffer.complete_state is not None:
            input_field.buffer.complete_previous()
            event.app.invalidate()
            return
        doc = input_field.buffer.document
        if doc.line_count > 1 and doc.cursor_position_row > 0:
            input_field.buffer.cursor_up()
        else:
            _history_previous()
        event.app.invalidate()

    def _nav_down(event: Any) -> None:
        if active_modal is not None:
            _modal_nav_down()
            event.app.invalidate()
            return
        if input_field.buffer.complete_state is not None:
            input_field.buffer.complete_next()
            event.app.invalidate()
            return
        doc = input_field.buffer.document
        if doc.line_count > 1 and doc.cursor_position_row < doc.line_count - 1:
            input_field.buffer.cursor_down()
        else:
            _history_next()
        event.app.invalidate()

    def _nav_left(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(-1, state.get("orchestrator"))
        elif active_modal == "effort":
            effort_index = max(0, effort_index - 1)
        else:
            input_field.buffer.cursor_left()
        event.app.invalidate()

    def _nav_right(event: Any) -> None:
        global effort_index
        if active_modal == "settings":
            _apply_settings_toggle(1, state.get("orchestrator"))
        elif active_modal == "effort":
            effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)
        else:
            input_field.buffer.cursor_right()
        event.app.invalidate()

    # -----------------------------------------------------------------------
    # Keybindings
    # -----------------------------------------------------------------------
    kb = KeyBindings()

    @kb.add("up")
    def _history_up_key(event: Any) -> None:
        _nav_up(event)

    @kb.add("down")
    def _history_down_key(event: Any) -> None:
        _nav_down(event)

    @kb.add("escape", "h", eager=True)
    @kb.add("escape", "H", eager=True)
    def _alt_h_nav(event: Any) -> None:
        _nav_left(event)

    @kb.add("escape", "l", eager=True)
    @kb.add("escape", "L", eager=True)
    def _alt_l_nav(event: Any) -> None:
        _nav_right(event)

    @kb.add("escape", "j", eager=True)
    @kb.add("escape", "J", eager=True)
    def _alt_j_nav(event: Any) -> None:
        _nav_down(event)

    @kb.add("escape", "k", eager=True)
    @kb.add("escape", "K", eager=True)
    def _alt_k_nav(event: Any) -> None:
        _nav_up(event)

    @kb.add("left")
    def _left_nav(event: Any) -> None:
        _nav_left(event)

    @kb.add("right")
    def _right_nav(event: Any) -> None:
        _nav_right(event)

    @kb.add("c-y")
    def _copy_last_response_key(event: Any) -> None:
        target, mode, error = resolve_copy_payload(
            [],
            get_config(),
            last_response=last_ai_response,
        )
        if error or not target:
            chat_history.text += f"\n[Copy] {error or 'No response to copy.'}\n"
        else:
            method = copy_text_to_clipboard(target)
            label = "full turn (incl. tools)" if mode == COPY_MODE_ALL else "response"
            chat_history.text += (
                f"\n[Copy] ✓ Copied {label} to clipboard (via {method}).\n"
            )
        if AUTO_SCROLL:
            chat_history.buffer.cursor_position = len(chat_history.text)
        event.app.invalidate()

    @kb.add("f2")
    def _toggle_mouse_key(event: Any) -> None:
        global MOUSE_CAPTURE
        MOUSE_CAPTURE = not MOUSE_CAPTURE
        try:
            event.app.mouse_support = MOUSE_CAPTURE
        except Exception:
            pass
        chat_history.text += (
            f"\n[Mouse] Terminal mouse capture {'on' if MOUSE_CAPTURE else 'off (native selection)'}.\n"
        )
        event.app.invalidate()

    @kb.add(Keys.ScrollUp)
    def _scroll_up_mouse_key(event: Any) -> None:
        _scroll_chat(-4)
        event.app.invalidate()

    @kb.add(Keys.ScrollDown)
    def _scroll_down_mouse_key(event: Any) -> None:
        _scroll_chat(4)
        event.app.invalidate()

    @kb.add("escape", "up")
    def _scroll_up_alt_key(event: Any) -> None:
        _scroll_chat(-10)
        event.app.invalidate()

    @kb.add("escape", "down")
    def _scroll_down_alt_key(event: Any) -> None:
        _scroll_chat(10)
        event.app.invalidate()

    def _cancel_active_generation(reason: str = "│ generation stopped") -> bool:
        if not state.get("generating"):
            return False
        task = state.get("task")
        if task is not None:
            try:
                task.cancel()
            except Exception:
                pass
        state["generating"] = False
        state["task"] = None
        for block in reversed(THINKING_BLOCKS):
            if not block.get("streaming"):
                continue
            block["duration"] = max(
                0.0,
                time.monotonic() - float(block.get("started_at") or time.monotonic()),
            )
            block["streaming"] = False
            rendered = render_thinking_block(
                block.get("text", ""),
                block["duration"],
                block.get("tokens") or estimate_thinking_tokens(block.get("text", "")),
                expanded=bool(THINKING_EXPANDED),
                streaming=False,
            )
            start = int(block.get("start") or 0)
            end = int(block.get("end") or 0)
            current = chat_history.text
            if end > len(current):
                end = len(current)
            chat_history.text = current[:start] + rendered + current[end:]
            block["end"] = start + len(rendered)
        chat_history.text = chat_history.text.rstrip() + f"\n  {reason}\n"
        chat_history.buffer.cursor_position = len(chat_history.text)
        input_field.read_only = False
        try:
            get_app().layout.focus(input_field)
        except Exception:
            pass
        return True

    @kb.add("c-c")
    def _interrupt_key(event: Any) -> None:
        if _cancel_active_generation():
            event.app.invalidate()
            return
        event.app.exit()

    @kb.add("c-d")
    def _eof_exit_key(event: Any) -> None:
        if not _cancel_active_generation():
            event.app.exit()

    @kb.add("tab")
    def _agents_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE
        if _slash_menu_visible():
            input_field.buffer.complete_next()
            event.app.invalidate()
            return
        active_modal = None if active_modal == "agents" else "agents"
        MODAL_VISIBLE = active_modal is not None
        if not MODAL_VISIBLE:
            event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("enter", filter=Condition(lambda: _slash_menu_visible()))
    def _slash_menu_select(event: Any) -> None:
        cs = input_field.buffer.complete_state
        if cs is not None and cs.current_completion is not None:
            input_field.buffer.apply_completion(cs.current_completion)
        input_field.buffer.complete_state = None
        event.app.invalidate()

    @kb.add(
        "escape",
        filter=Condition(
            lambda: _slash_menu_visible() or active_overlay_content is not None
        ),
        eager=True,
    )
    def _escape_dismiss_overlays(event: Any) -> None:
        """Single Esc closes the slash menu first, then the active overlay card."""
        if _slash_menu_visible():
            input_field.buffer.complete_state = None
        else:
            close_overlay()
        event.app.invalidate()

    @kb.add("q", filter=Condition(lambda: active_overlay_content is not None))
    def _close_overlay_q(event: Any) -> None:
        if close_overlay():
            event.app.invalidate()

    @kb.add("c-p")
    def _commands_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE, COMMAND_FILTER
        if active_modal == "commands":
            active_modal = None
            MODAL_VISIBLE = False
            modal_search_field.text = ""
            modal_search_field.prompt = "  Search: "
            event.app.layout.focus(input_field)
        else:
            COMMAND_FILTER = ""
            active_modal = "commands"
            MODAL_VISIBLE = True
            input_field.read_only = True
            modal_search_field.text = ""
            modal_search_field.prompt = "  Search: "
            event.app.layout.focus(modal_search_field)
        event.app.invalidate()

    @kb.add("?")
    def _shortcut_palette_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE, COMMAND_FILTER
        if input_field.text:
            input_field.buffer.insert_text("?")
            return
        COMMAND_FILTER = ""
        active_modal = "commands"
        MODAL_VISIBLE = True
        input_field.read_only = True
        modal_search_field.text = ""
        modal_search_field.prompt = "  Search: "
        event.app.layout.focus(modal_search_field)
        event.app.invalidate()

    @kb.add("c-o")
    def _trace_key(event: Any) -> None:
        toggle_thinking_display()
        for block in reversed(THINKING_BLOCKS):
            rendered = render_thinking_block(
                block.get("text", ""),
                (
                    time.monotonic() - float(block.get("started_at") or time.monotonic())
                    if block.get("streaming")
                    else float(block.get("duration") or 0.0)
                ),
                block.get("tokens") or estimate_thinking_tokens(block.get("text", "")),
                expanded=bool(THINKING_EXPANDED),
                streaming=bool(block.get("streaming")),
            )
            start = int(block.get("start") or 0)
            end = int(block.get("end") or 0)
            current = chat_history.text
            if end > len(current):
                end = len(current)
            chat_history.text = current[:start] + rendered + current[end:]
            block["end"] = start + len(rendered)
        chat_history.buffer.cursor_position = len(chat_history.text)
        event.app.invalidate()

    @kb.add("q", filter=Condition(lambda: active_modal == "trace"), eager=True)
    def _trace_q_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE
        active_modal = None
        MODAL_VISIBLE = False
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("c-t")
    def _thinking_mode_key(event: Any) -> None:
        global THINKING_ENABLED
        THINKING_ENABLED = not THINKING_ENABLED
        event.app.invalidate()

    @kb.add("c-n")
    def _new_conversation_key(event: Any) -> None:
        _start_new_conversation()
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("c-g")
    def _conversations_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE, CONVERSATION_INDEX, CONVERSATION_RENAMING
        _refresh_conversations()
        CONVERSATION_INDEX = 0
        CONVERSATION_RENAMING = False
        active_modal = "conversations"
        MODAL_VISIBLE = True
        input_field.read_only = True
        modal_search_field.text = ""
        modal_search_field.prompt = "  Search: "
        event.app.layout.focus(modal_search_field)
        event.app.invalidate()

    @kb.add("c-l")
    def _clear_view_key(event: Any) -> None:
        chat_history.text = ""
        chat_history.buffer.cursor_position = 0
        event.app.invalidate()

    # Enter and Ctrl+M are the same terminal key. Route text submission
    # explicitly; only an empty composer opens the model picker.
    @kb.add("c-m")
    def _enter_or_model_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE
        if os.environ.get("ZELYR_DEBUG_KEYS") == "1":
            with open("/tmp/zelyr_keys.log", "a", encoding="utf-8") as _kf:
                _kf.write(f"key=c-m modal={MODAL_VISIBLE} text={input_field.text!r}\n")
        if input_field.text.strip():
            handle_accept(input_field.buffer)
            event.app.invalidate()
            return
        active_modal = "model"
        MODAL_VISIBLE = True
        input_field.read_only = True
        modal_search_field.text = ""
        modal_search_field.prompt = "  Search: "
        event.app.layout.focus(modal_search_field)
        event.app.create_background_task(fetch_local_models())
        event.app.invalidate()

    @kb.add("c-j", eager=True)
    def _newline_key(event: Any) -> None:
        if os.environ.get("ZELYR_DEBUG_KEYS") == "1":
            with open("/tmp/zelyr_keys.log", "a", encoding="utf-8") as _kf:
                _kf.write(f"key=c-j modal={MODAL_VISIBLE} text={input_field.text!r}\n")
        if not MODAL_VISIBLE:
            input_field.buffer.insert_text("\n")
            event.app.invalidate()

    @kb.add("escape", "enter", eager=True)
    def _alt_enter_key(event: Any) -> None:
        if not MODAL_VISIBLE:
            input_field.buffer.insert_text("\n")
            event.app.invalidate()

    @kb.add("escape", filter=~is_modal_open)
    def _cancel_generation_key(event: Any) -> None:
        if _cancel_active_generation():
            event.app.invalidate()

    @kb.add("c-e")
    def _effort_key(event: Any) -> None:
        global MODAL_VISIBLE, active_modal
        MODAL_VISIBLE = not MODAL_VISIBLE
        active_modal = "effort" if MODAL_VISIBLE else None
        if not MODAL_VISIBLE:
            event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("escape", filter=is_modal_open)
    def _close_modal_key(event: Any) -> None:
        global MODAL_VISIBLE, active_modal
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        modal_search_field.prompt = "  Search: "
        input_field.read_only = False
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("left", filter=is_effort_modal_open)
    def _effort_left_key(event: Any) -> None:
        global effort_index
        effort_index = max(0, effort_index - 1)
        event.app.invalidate()

    @kb.add("right", filter=is_effort_modal_open)
    def _effort_right_key(event: Any) -> None:
        global effort_index
        effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)
        event.app.invalidate()

    @kb.add("enter", filter=is_effort_modal_open)
    def _effort_confirm_key(event: Any) -> None:
        global CURRENT_EFFORT, CURRENT_COGNITIVE_MODE, MODAL_VISIBLE, active_modal
        tier = EFFORT_TIERS[effort_index]
        config = get_config()
        setattr(config, "effort_tier", tier["id"])
        config.save()
        if tier["category"] == "compute":
            CURRENT_EFFORT = tier["label"] if tier["id"] == "ultra" else tier["label"].capitalize()
            CURRENT_COGNITIVE_MODE = "Standard"
        else:
            CURRENT_COGNITIVE_MODE = tier["label"].capitalize() + " [BETA]"
            if tier["id"] == "adhd":
                CURRENT_COGNITIVE_MODE = "ADHD [BETA]"
            elif tier["id"] == "overthinking":
                CURRENT_COGNITIVE_MODE = "Overthinking [BETA]"
        MODAL_VISIBLE = False
        active_modal = None
        event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("pageup")
    def _page_up_key(event: Any) -> None:
        if active_modal == "trace":
            trace_field.buffer.cursor_up(count=10)
        else:
            _scroll_chat(-10)
        event.app.invalidate()

    @kb.add("pagedown")
    def _page_down_key(event: Any) -> None:
        if active_modal == "trace":
            trace_field.buffer.cursor_down(count=10)
        else:
            _scroll_chat(10)
        event.app.invalidate()

    # -----------------------------------------------------------------------
    # Styling
    # -----------------------------------------------------------------------
    _transparent = bool(getattr(getattr(get_config(), "tui", None), "transparent", True))
    style = _build_tui_style(transparent=_transparent)

    layout = Layout(root_container, focused_element=input_field)

    app: Application[None] = Application(
        layout=layout,
        key_bindings=kb,
        style=style,
        full_screen=True,
        mouse_support=True,
    )
    
    try:
        app.ttimeoutlen = 0.05
    except Exception:
        pass

    async def listen_to_bus():
        from zelyr.core.ipc import SYSTEM_BUS
        while True:
            try:
                message = await SYSTEM_BUS.get()
            except RuntimeError:
                return
            if isinstance(message, dict) and message.get("type") == "human_interrupt":
                await INTERRUPT_QUEUE.put(message)
            else:
                chat_history.text += f"\n{message}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()
                
    async def process_interrupts():
        nonlocal ask_human_visible, ask_human_prompt_id, ask_human_question
        while True:
            message = await INTERRUPT_QUEUE.get()
            ask_human_prompt_id = message["prompt_id"]
            ask_human_question = message["question"]
            ask_human_visible = True
            ask_human_done_event.clear()
            app.layout.focus(ask_human_input)
            app.invalidate()
            
            await ask_human_done_event.wait()
            
    def _start_background(coro: Any) -> None:
        try:
            app.create_background_task(coro)
        except RuntimeError:
            # Synchronous test/tooling construction has no running event loop.
            try:
                coro.close()
            except Exception:
                pass

    _start_background(listen_to_bus())
    _start_background(process_interrupts())
    _start_background(poll_compute_node(app))

    return app



async def fetch_local_models():
    global model_list, filtered_model_list, model_index
    try:
        config = get_config()
        url = f"{config.ollama_base_url}/api/tags"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                raw_models = [m["name"] for m in data.get("models", [])]
                
                # Smart Sorting
                active_model = config.ollama_model
                usage_counts = getattr(config, 'model_usage_counts', {})
                
                def sort_key(model_name: str):
                    is_active = (model_name == active_model)
                    count = usage_counts.get(model_name, 0)
                    return (not is_active, -count, model_name.lower())
                
                model_list = sorted(raw_models, key=sort_key)
            else:
                model_list = ["Error: Could not fetch models"]
    except Exception:
        model_list = ["No Ollama instance found"]
    
    from zelyr.tools.spotless_plugin import SPOTLESS_MODEL_ENTRIES

    spotless_ids = [str(e["id"]) for e in SPOTLESS_MODEL_ENTRIES]
    for sid in spotless_ids:
        if sid not in model_list:
            model_list.append(sid)
    filtered_model_list = model_list.copy()
    model_index = 0
    try:
        from prompt_toolkit.application.current import get_app
        get_app().invalidate()
    except Exception:
        pass


async def background_animation_loop(app: Application[None]) -> None:
    """Procedural animation loop for ULTRA mode."""
    while True:
        if (MODAL_VISIBLE or active_modal == "effort") and EFFORT_TIERS[effort_index]["id"] == "ultra":
            app.invalidate()
        await asyncio.sleep(0.05)


async def async_run_tui() -> None:
    """Run the TUI application asynchronously."""
    app = create_tui_app()

    async def _deferred_startup_hydration() -> None:
        """Warm session index and subsystem counters without blocking first paint."""
        try:
            def _hydrate() -> None:
                from zelyr.db.memory import get_all_sessions

                get_all_sessions(limit=50)

            await asyncio.to_thread(_hydrate)
        except Exception:
            pass
        try:
            def _hydrate_counts() -> None:
                from zelyr.engine.skills_and_memory import SkillEngine

                SkillEngine().list_skills()

            await asyncio.to_thread(_hydrate_counts)
        except Exception:
            pass

    app.create_background_task(_deferred_startup_hydration())
    app.create_background_task(background_animation_loop(app))
    use_kitty_keys = (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("TERM", "").lower() != "dumb"
        and os.environ.get("ZELYR_NO_KITTY_KEYS") != "1"
    )
    kitty_pushed = False
    out = getattr(app, "output", None)
    if (
        use_kitty_keys
        and out is not None
        and callable(getattr(out, "enter_alternate_screen", None))
        and callable(getattr(out, "quit_alternate_screen", None))
    ):
        orig_enter_alt = out.enter_alternate_screen
        orig_quit_alt = out.quit_alternate_screen

        def _kitty_enter_alt() -> None:
            nonlocal kitty_pushed
            orig_enter_alt()
            try:
                out.flush()
                out.write_raw("\x1b[>1u")
                out.flush()
                kitty_pushed = True
            except Exception:
                pass

        def _kitty_quit_alt() -> None:
            nonlocal kitty_pushed
            if kitty_pushed:
                try:
                    out.write_raw("\x1b[<u")
                    out.flush()
                except Exception:
                    pass
                kitty_pushed = False
            orig_quit_alt()

        out.enter_alternate_screen = _kitty_enter_alt
        out.quit_alternate_screen = _kitty_quit_alt

    try:
        await app.run_async()
    finally:
        if kitty_pushed and out is not None:
            try:
                out.write_raw("\x1b[<u")
                out.flush()
            except Exception:
                pass
            kitty_pushed = False


def run_tui(session_id: Optional[str] = None) -> None:
    """Entry point — block on the asynchronous full-screen TUI application."""
    global CURRENT_SESSION_ID
    if session_id:
        CURRENT_SESSION_ID = session_id
    asyncio.run(async_run_tui())


if __name__ == "__main__":
    run_tui()
