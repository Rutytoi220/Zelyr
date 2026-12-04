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
from pathlib import Path
from typing import Any, Optional

import httpx
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame, TextArea
import re
from prompt_toolkit.layout.margins import Margin, ScrollbarMargin
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.completion import Completer, Completion
from zelyr.config import (
    DEFAULT_NUM_CTX,
    format_num_ctx,
    format_num_ctx_short,
    get_config,
    parse_num_ctx_value,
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


def format_you_turn(text: str) -> str:
    """Render a website-style user turn: ``you ›``."""
    return f"\n  you ›  {str(text or '').strip()}\n"


def format_zelyr_turn(text: str) -> str:
    """Render a website-style assistant turn: ``zelyr. ›``."""
    return f"\n  zelyr. ›  {str(text or '').strip()}\n"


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


def confirm_policy_decision_ui(
    policy_decision: Any,
    *,
    session_allowlist: set[str] | None = None,
    input_fn: Any = None,
    isatty_fn: Any = None,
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

    print(f"\n[Policy confirmation] {format_policy_confirmation(policy_decision)}")
    print("  [y]es approve once · [a]lways allow this tool for this session · [n]o deny")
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
            if stripped.startswith("zelyr. ›"):
                fragments.append(("", leading))
                fragments.append(("class:assistant_name", "zelyr"))
                fragments.append(("class:assistant_dot", "."))
                fragments.append(("class:assistant_name", " ›"))
                fragments.append(("class:content", stripped[len("zelyr. ›"):]))
                line_styles.append(fragments)
                continue
            if stripped.startswith("Zelyr."):
                fragments.append(("", leading))
                fragments.append(("class:hero_text", "Zelyr"))
                fragments.append(("class:hero_dot", "."))
                fragments.append(("class:text", stripped[len("Zelyr."):]))
                line_styles.append(fragments)
                continue
            if stripped.startswith("Your AI."):
                fragments.append(("", leading))
                fragments.append(("class:hero_text", "Your AI."))
                fragments.append(("class:text", " Your machine. "))
                fragments.append(("class:hero_dot", "Your rules."))
                line_styles.append(fragments)
                continue
            if stripped.startswith("/model · /context"):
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
                if "[⚙️" in rest:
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
THINKING_EXPANDED: bool = False
THOUGHT_START: float = 0.0
ACTIVE_PROGRESS: Any = None
CURRENT_NUM_CTX: Optional[int] = None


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
    "/model": "Switch model",
    "/context": "Show or set context size",
    "/skills": "List installed PC skill playbooks",
    "/status": "Live runtime status",
    "/progress": "Multi-step plan progress",
    "/policy": "Execution policy status",
    "/undo": "Rollback last file edit",
    "/doctor": "Run readiness diagnostics",
    "/clear": "Clear the screen",
    "/resume": "Reload session history",
    "/help": "List commands",
    "/exit": "Quit Zelyr",
    "/new": "Start a new conversation session",
    "/session": "Switch or create a session (Usage: /session <name>)",
    "/quit": "Exit Zelyr TUI",
    "/cwd": "Print the current working directory",
    "/ver": "Print the Zelyr version",
    "/copy": "Copy the last AI response to the clipboard",
    "/effort": "Adjust reasoning effort tier",
    "/mode": "Cycle cognitive mode",
}

# Curated order for the slash palette. Internal/debug commands remain
# executable but stay out of the top-level autocomplete surface.
SLASH_PALETTE: tuple[tuple[str, str], ...] = tuple(
    (cmd, COMMAND_REGISTRY[cmd])
    for cmd in (
        "/model",
        "/context",
        "/skills",
        "/status",
        "/progress",
        "/policy",
        "/undo",
        "/doctor",
        "/clear",
        "/resume",
        "/help",
        "/exit",
    )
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


def render_model_modal_content() -> FormattedText:
    lines = []
    lines.append(("class:modal-text", "  Available Models:\n"))
    
    visible_count = 7
    if not filtered_model_list:
        lines.append(("class:reasoning", "    No models found.\n"))
        for _ in range(visible_count - 1): lines.append(("", "\n"))
    else:
        start_idx = max(0, min(model_index - visible_count // 2, len(filtered_model_list) - visible_count))
        end_idx = min(len(filtered_model_list), start_idx + visible_count)
        
        for i in range(start_idx, end_idx):
            prefix = "  ▶ " if i == model_index else "    "
            style = "class:input-field" if i == model_index else "class:modal-text"
            lines.append((style, f"{prefix}{filtered_model_list[i]}\n"))
            
        for _ in range(visible_count - (end_idx - start_idx)):
            lines.append(("", "\n"))
            
    lines.append(("class:modal-text", "\n  Effort Tier:\n  "))
    
    slider_str = ""
    for i, t in enumerate(EFFORT_TIERS):
        if i == effort_index:
            slider_str += f"[{t['label']}]"
        else:
            slider_str += f" {t['label']} "
        if i < len(EFFORT_TIERS) - 1:
            slider_str += "---"
            
    lines.append(("class:system-alert", slider_str + "\n\n"))
    lines.append(("class:reasoning", "  ↑/↓: Model · ←/→: Effort Tier · Enter: Confirm · Esc: Cancel\n"))
    
    return FormattedText(lines)

def get_modal_title() -> str:
    """Return the title for the active modal."""
    if active_modal == "model":
        return "Model & Effort Selection"
    if active_modal == "effort":
        return "Effort & Cognitive Mode"
    if active_modal == "agents":
        return "Agents"
    if active_modal == "commands":
        return "Commands"
    if active_modal == "trace":
        return "Zelyr Debug Trace"
    return "Dialog"


def get_modal_content() -> Any:
    """Return the content for the active modal."""
    if active_modal == "model":
        return render_model_modal_content()
    elif active_modal == "effort":
        return render_effort_modal_content()
    elif active_modal == "agents":
        lines = ["\n ⬡ Available Agents:\n\n"]
        for agent, desc in AGENT_REGISTRY.items():
            lines.append(f"  • {agent:<14} - {desc}\n")
        lines.append("\n  [Press Esc or Tab to close]")
        return FormattedText([("class:modal-text", "".join(lines))])
    elif active_modal == "commands":
        lines = ["\n ⬡ Available Commands:\n\n"]
        for cmd, desc in COMMAND_REGISTRY.items():
            lines.append(f"  {cmd:<10} - {desc}\n")
        lines.append("\n  [Press Esc or Ctrl+P to close]")
        return FormattedText([("class:modal-text", "".join(lines))])
    elif active_modal == "trace":
        pass # Now handled by trace_field
    return FormattedText([("", "")])


# ---------------------------------------------------------------------------
# UI Construction & Application Engine
# ---------------------------------------------------------------------------

def create_tui_app() -> Application[None]:
    """Construct and return the full-screen prompt_toolkit Application."""
    global effort_index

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
        session_short = (CURRENT_SESSION_ID or "session")[:20]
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

        left: list[tuple[str, str]] = [
            ("class:brand", "  Z"),
            ("class:brand_dot", "."),
            ("class:brand", " zelyr"),
            ("class:muted", "  "),
            ("class:text", session_short),
        ]
        milestone = [("class:muted", "  ·  "), ("class:accent", progress)] if progress else []
        right: list[tuple[str, str]] = [
            ("class:text", model),
            ("class:muted", " · "),
            ("class:text", ctx_k),
        ]
        thinking = [("class:muted", " · "), ("class:accent", "thinking")] if thinking_on else []

        if _width(left) + _width(milestone) + 1 + _width(right) + _width(thinking) > available:
            milestone = []
        if _width(left) + _width(milestone) + 1 + _width(right) + _width(thinking) > available:
            thinking = []
        if _width(left) + _width(milestone) + 1 + _width(right) > available and len(session_short) > 16:
            left[-1] = ("class:text", session_short[:16])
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

    global CURRENT_SESSION_ID
    from zelyr.db.memory import (
        get_latest_session_id,
        get_session_messages,
        create_session,
    )
    import uuid

    if not CURRENT_SESSION_ID:
        latest = get_latest_session_id()
        if latest:
            CURRENT_SESSION_ID = latest
        else:
            CURRENT_SESSION_ID = f"session_{uuid.uuid4().hex[:12]}"
            create_session(CURRENT_SESSION_ID, title="Default Session")

    historical = get_session_messages(CURRENT_SESSION_ID)
    EMPTY_STATE_TEXT = ""
    if historical:
        chat_lines = [f"[Resumed session {CURRENT_SESSION_ID[:8]} with {len(historical)} messages]\n"]
        for msg in historical:
            role = msg["role"]
            content = msg["content"]
            if role == "user":
                chat_lines.append(format_you_turn(content))
            elif role == "assistant":
                chat_lines.append(format_zelyr_turn(content))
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

    # Forward declaration for background sender
    state: dict[str, Any] = {"orchestrator": None, "session_allowed": set()}

    def _tui_confirm_policy(pol_d: Any) -> bool:
        """Inline confirmation prompt for ExecutionPolicyEngine REQUIRE_CONFIRMATION."""
        return confirm_policy_decision_ui(
            pol_d,
            session_allowlist=state["session_allowed"],
        )

    async def send_to_backend(content_payload: str, app: Application[None]) -> None:
        global CURRENT_SESSION_ID, last_ai_response, current_tool_status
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
        IN_THOUGHT = False
        app.invalidate()
        
        is_loading = True
        def clean_spinner():
            import re
            new_text = re.sub(r'\n\[⚙️.*?Zelyr is spinning up compute node\.\.\.\]', '', chat_history.text)
            chat_history.text = new_text
            chat_history.buffer.cursor_position = len(chat_history.text)
            
        async def spinner_loop():
            i = 0
            frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
            while is_loading:
                frame = frames[i % len(frames)]
                msg = f"\n[⚙️ {frame} Zelyr is spinning up compute node...]"
                
                clean_spinner()
                chat_history.text += msg
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()
                
                await asyncio.sleep(0.1)
                i += 1
                
        spinner_task = asyncio.create_task(spinner_loop())

        try:
            from zelyr.agents.native_orchestrator import NativeOrchestrator
            from zelyr.core.plugins import get_tool_schemas
            
            payload["tools"] = get_tool_schemas(0)
            orchestrator = NativeOrchestrator()
            orchestrator.confirm_callback = _tui_confirm_policy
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
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    app.invalidate()
                    last_invalidate_time = now
                    await asyncio.sleep(0.01)

            async for chunk in orchestrator.generate_stream(payload):
                delta = chunk.get("choices", [{}])[0].get("delta", {}) if isinstance(chunk, dict) and "choices" in chunk else chunk
                if not isinstance(delta, dict):
                    continue

                if delta.get("tool_calls"):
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
                                chat_history.text += format_tool_strip(func_name, {}, status="running")
                                chat_history.buffer.cursor_position = len(chat_history.text)
                                app.invalidate()
                            if tc["function"].get("arguments"):
                                execution_trace[idx]["arguments"] += tc["function"]["arguments"]
                            
                if "reasoning" in delta and delta["reasoning"]:
                    if is_loading:
                        is_loading = False
                        spinner_task.cancel()
                        clean_spinner()
                    if not IN_THOUGHT:
                        IN_THOUGHT = True
                        global THOUGHT_START
                        THOUGHT_START = time.monotonic()
                        pending_text += "\u200b  │ think  "
                    
                    r_text = delta["reasoning"]
                    full_response += r_text
                    if THINKING_EXPANDED:
                        pending_text += r_text
                    token_counter += 1
                    await flush_ui(force=False)

                if "content" in delta and delta["content"]:
                    if is_loading:
                        is_loading = False
                        spinner_task.cancel()
                        clean_spinner()
                    
                    if IN_THOUGHT and "reasoning" not in delta and "<think>" not in delta["content"]:
                        IN_THOUGHT = False
                        elapsed = time.monotonic() - THOUGHT_START if THOUGHT_START else 0.0
                        pending_text += f" ({elapsed:.2f}s)\u200c\n\n───\n\n"
                        await flush_ui(force=True)
                        
                    current_tool_status = ""
                    raw_chunk = delta["content"]
                    text_chunk = tag_filter.filter(raw_chunk)
                    if not text_chunk:
                        continue

                    full_response += text_chunk
                    
                    if "<think>" in text_chunk:
                        IN_THOUGHT = True
                        text_chunk = text_chunk.replace("<think>", "\u200b")
                    if "</think>" in text_chunk:
                        IN_THOUGHT = False
                        text_chunk = text_chunk.replace("</think>", "\u200c\n\n───\n\n")
                        
                    pending_text += text_chunk
                    token_counter += 1
                    await flush_ui(force=False)

            remaining_text = tag_filter.flush()
            if remaining_text:
                full_response += remaining_text
                if "<think>" in remaining_text:
                    IN_THOUGHT = True
                    remaining_text = remaining_text.replace("<think>", "\u200b")
                if "</think>" in remaining_text:
                    IN_THOUGHT = False
                    remaining_text = remaining_text.replace("</think>", "\u200c\n\n───\n\n")
                pending_text += remaining_text

            await flush_ui(force=True)

            if execution_trace:
                chat_history.text += format_tool_done(len(execution_trace)) + "\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                app.invalidate()

            last_ai_response = strip_xml_tags(full_response)
            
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
            await flush_ui(force=True)
            chat_history.text += f"\n⚠️ [Error] Unexpected error: {exc}\n"
            chat_history.buffer.cursor_position = len(chat_history.text)
            app.invalidate()
        finally:
            is_loading = False
            if 'spinner_task' in locals():
                spinner_task.cancel()
            clean_spinner()
            current_tool_status = ""
            app.invalidate()

    # 3. TextArea (Input field for user prompt)
    def handle_accept(buff: Any) -> bool:
        global CURRENT_SESSION_ID, CURRENT_NUM_CTX, last_ai_response, CURRENT_EFFORT, CURRENT_COGNITIVE_MODE, active_modal, effort_index, MODAL_VISIBLE
        text = buff.text.strip()
        buff.text = ""
        if not text:
            return False

        if text.startswith("/"):
            parts = text.split()
            cmd = parts[0].lower()
            if cmd in ("/quit", "/exit"):
                get_app().exit()
                return False
            if cmd == "/clear":
                chat_history.text = ""
                return False
            if cmd == "/new":
                CURRENT_SESSION_ID = f"session_{uuid.uuid4().hex[:12]}"
                create_session(CURRENT_SESSION_ID, title="New Session")
                chat_history.text = f"[Started new session {CURRENT_SESSION_ID[:8]}]\n"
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
                    chat_history.text += f"\n[Session] Current session is '{CURRENT_SESSION_ID}'. Usage: /session <name>\n"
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
                    orchestrator = state.get("orchestrator")
                    current = get_display_num_ctx()
                    if orchestrator is not None and hasattr(orchestrator, "max_context_tokens"):
                        try:
                            current = int(orchestrator.max_context_tokens)
                        except Exception:
                            pass
                    chat_history.text += f"\n[Context] {format_num_ctx(current)}\n"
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
            if cmd == "/resume":
                from zelyr.db.memory import get_session_messages
                historical = get_session_messages(CURRENT_SESSION_ID)
                if historical:
                    chat_lines = [f"[Resumed session {CURRENT_SESSION_ID[:8]} with {len(historical)} messages]\n"]
                    for msg in historical:
                        role = msg["role"]
                        content = msg.get("content", "")
                        if role == "user":
                            chat_lines.append(format_you_turn(content))
                        elif role == "assistant":
                            chat_lines.append(format_zelyr_turn(content))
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
                    chat_history.text += f"\n[Resume] No history found for session '{CURRENT_SESSION_ID}'.\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                get_app().invalidate()
                return False
            if cmd == "/cwd":
                chat_history.text += f"\n[CWD] {Path.cwd()}\n"
                chat_history.buffer.cursor_position = len(chat_history.text)
                return False
            if cmd == "/status":
                from zelyr.core.ipc import ACTIVE_DAEMONS

                cfg = get_config()
                budget = getattr(state.get("orchestrator"), "last_budget", None)
                budget_line = budget.to_dict() if hasattr(budget, "to_dict") else "not started"
                tracker = ACTIVE_PROGRESS
                progress_line = tracker.progress_line() if tracker is not None else "no active plan"
                num_daemons = len(ACTIVE_DAEMONS)
                cron_count, cron_ok = get_scheduler_job_count()
                chat_history.text += (
                    "\n[Status]\n"
                    f"  model={getattr(cfg, 'ollama_model', 'unknown')}  "
                    f"policy={getattr(cfg, 'execution_policy_mode', None) or 'conservative'}  "
                    f"thinking={'On' if THINKING_EXPANDED else 'Off'}\n"
                    f"  session={CURRENT_SESSION_ID[:10]}  cwd={Path.cwd()}\n"
                    f"  daemons={num_daemons}  cron={cron_count if cron_ok else 'unavailable'}\n"
                    f"  {progress_line}\n"
                    f"  budget={budget_line}\n"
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
                from zelyr.tools.workspace_file import ManageWorkspaceFileTool, get_last_modified_file

                target = get_last_modified_file()
                if target is None:
                    chat_history.text += "\n[Undo] No recently modified workspace file to roll back.\n"
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    return False

                async def _undo_file() -> None:
                    tool = ManageWorkspaceFileTool()
                    res = await tool.execute({"action": "rollback", "path": str(target)})
                    chat_history.text += (
                        f"\n[Undo] {'✓' if res.success else '✗'} {target}"
                        + (f" — {res.error}" if not res.success and res.error else "") + "\n"
                    )
                    chat_history.buffer.cursor_position = len(chat_history.text)
                    get_app().invalidate()

                get_app().create_background_task(_undo_file())
                return False
            if cmd == "/doctor":
                from zelyr.core.ipc import ACTIVE_DAEMONS
                from zelyr.tools.browser_extension import get_bridge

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
                chat_history.text += (
                    "\n[Doctor]\n"
                    f"  python=PASS  ollama={'PASS' if ollama_ok else 'FAIL'}  "
                    f"browser_bridge={'PASS' if bridge.is_connected() or bridge.server is not None else 'FAIL'}\n"
                    f"  chromium={'PASS' if shutil.which('chromium') else 'FAIL'}  "
                    f"daemons={len(ACTIVE_DAEMONS)}  cron={cron_count if cron_ok else 'unavailable'}\n"
                    f"  ledger={getattr(cfg, 'db_path', 'zelyr.db')}\n"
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
                if not last_ai_response:
                    chat_history.text += "\n[Copy] No response to copy.\n"
                    chat_history.buffer.cursor_position = len(chat_history.text)
                else:
                    async def _async_copy():
                        try:
                            proc = await asyncio.create_subprocess_exec(
                                "wl-copy",
                                stdin=asyncio.subprocess.PIPE,
                                stdout=asyncio.subprocess.DEVNULL,
                                stderr=asyncio.subprocess.DEVNULL,
                            )
                            await asyncio.wait_for(proc.communicate(last_ai_response.encode("utf-8")), timeout=3.0)
                            chat_history.text += "\n[Copy] ✓ Copied last response to clipboard.\n"
                        except Exception as e:
                            chat_history.text += f"\n[Copy] Failed: {e}\n"
                        chat_history.buffer.cursor_position = len(chat_history.text)
                        get_app().invalidate()
                    get_app().create_background_task(_async_copy())
                return False
            
            if text == "/model" or cmd == "/model":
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

        if chat_history.text == EMPTY_STATE_TEXT:
            chat_history.text = ""
        chat_history.text += format_you_turn(text) + "\n  zelyr. ›  "
        chat_history.buffer.cursor_position = len(chat_history.text)
        from zelyr.db.memory import add_message
        add_message(CURRENT_SESSION_ID, "user", text)
        app = get_app()
        app.create_background_task(send_to_backend(text, app))
        return False

    input_field = TextArea(
        height=1,
        prompt="  ❯ ",
        multiline=False,
        wrap_lines=False,
        accept_handler=handle_accept,
        completer=SlashCommandCompleter(),
        complete_while_typing=True,
        style="class:input-field",
    )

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
        global filtered_model_list, model_index
        query = buff.text.lower()
        filtered_model_list = [m for m in model_list if query in m.lower()]
        model_index = max(0, min(model_index, len(filtered_model_list) - 1))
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
        global model_index
        model_index = max(0, model_index - 1)
        event.app.invalidate()
        
    @modal_kb.add("down")
    def _model_down(event: Any) -> None:
        global model_index
        model_index = min(len(filtered_model_list) - 1, model_index + 1)
        event.app.invalidate()
        
    @modal_kb.add("left")
    def _model_effort_left(event: Any) -> None:
        global effort_index
        effort_index = max(0, effort_index - 1)
        event.app.invalidate()

    @modal_kb.add("right")
    def _model_effort_right(event: Any) -> None:
        global effort_index
        effort_index = min(len(EFFORT_TIERS) - 1, effort_index + 1)
        event.app.invalidate()
        
    @modal_kb.add("enter")
    def _model_confirm(event: Any) -> None:
        global CURRENT_EFFORT, CURRENT_COGNITIVE_MODE, MODAL_VISIBLE, active_modal
        if filtered_model_list and model_index < len(filtered_model_list):
            selected_model = filtered_model_list[model_index]
            config = get_config()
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

    @modal_kb.add("escape", eager=True)
    def _model_escape(event: Any) -> None:
        global MODAL_VISIBLE, active_modal
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        input_field.read_only = False
        input_field.text = ""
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
            preferred = 22 if active_modal in ["model", "trace"] else 14
            return max(8, min(preferred, rows - 4))
        except Exception:
            return 14

    modal_frame = Frame(
        body=HSplit([
            ConditionalContainer(modal_search_field, filter=Condition(lambda: active_modal == "model")),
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
        thinking = "on" if (THINKING_EXPANDED or bool(getattr(cfg, "show_thinking", True))) else "off"
        ctx_k = format_num_ctx_short(get_display_num_ctx())
        left = f"{model} · {ctx_k} · thinking: {thinking}"
        right = "enter send"
        line = f" {left}"
        if cols >= 72:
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
        height=1,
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
        height=4,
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

    root_container = FloatContainer(
        content=main_body,
        floats=[
            modal_float, 
            ask_human_float,
            Float(
                xcursor=True,
                ycursor=True,
                content=CompletionsMenu(
                    max_height=6,
                    scroll_offset=1,
                    display_arrows=False,
                ),
            )
        ],
    )

    # -----------------------------------------------------------------------
    # Keybindings
    # -----------------------------------------------------------------------
    kb = KeyBindings()

    @kb.add("c-c")
    def _exit_key(event: Any) -> None:
        event.app.exit()

    @kb.add("tab")
    def _agents_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE
        active_modal = None if active_modal == "agents" else "agents"
        MODAL_VISIBLE = active_modal is not None
        if not MODAL_VISIBLE:
            event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("c-p")
    def _commands_key(event: Any) -> None:
        global active_modal, MODAL_VISIBLE
        active_modal = None if active_modal == "commands" else "commands"
        MODAL_VISIBLE = active_modal is not None
        if not MODAL_VISIBLE:
            event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("c-o")
    def _trace_key(event: Any) -> None:
        expanded = toggle_thinking_display()
        chat_history.text += (
            f"\n[Thinking] Display {'expanded' if expanded else 'collapsed'}.\n"
        )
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
    def _mode_key(event: Any) -> None:
        global CURRENT_COGNITIVE_MODE
        modes = ["Standard", "Overthinking [BETA]", "ADHD [BETA]"]
        idx = modes.index(CURRENT_COGNITIVE_MODE) if CURRENT_COGNITIVE_MODE in modes else 0
        CURRENT_COGNITIVE_MODE = modes[(idx + 1) % len(modes)]
        event.app.invalidate()
    @kb.add("c-e")
    def _effort_key(event: Any) -> None:
        global MODAL_VISIBLE, active_modal
        MODAL_VISIBLE = not MODAL_VISIBLE
        active_modal = "effort" if MODAL_VISIBLE else None
        if not MODAL_VISIBLE:
            event.app.layout.focus(input_field)
        event.app.invalidate()

    @kb.add("escape", filter=is_modal_open, eager=True)
    def _close_modal_key(event: Any) -> None:
        global MODAL_VISIBLE, active_modal
        MODAL_VISIBLE = False
        active_modal = None
        modal_search_field.text = ""
        input_field.read_only = False
        input_field.text = ""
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
            event.app.invalidate()
            return
        info = chat_history.window.render_info
        if info:
            current_scroll = chat_history.window.vertical_scroll or 0
            target_scroll = max(0, current_scroll - 10)
            chat_history.window.vertical_scroll = target_scroll
            target_row = max(0, min(chat_history.buffer.document.cursor_position_row - 10, target_scroll))
            chat_history.buffer.cursor_position = chat_history.buffer.document.translate_row_col_to_index(target_row, 0)
        else:
            chat_history.buffer.cursor_up(count=10)
        event.app.invalidate()

    @kb.add("pagedown")
    def _page_down_key(event: Any) -> None:
        if active_modal == "trace":
            trace_field.buffer.cursor_down(count=10)
            event.app.invalidate()
            return
        info = chat_history.window.render_info
        if info:
            current_scroll = chat_history.window.vertical_scroll or 0
            max_scroll = max(0, info.content_height - info.window_height)
            target_scroll = min(max_scroll, current_scroll + 10)
            chat_history.window.vertical_scroll = target_scroll
            target_row = min(chat_history.buffer.document.line_count - 1, target_scroll + info.window_height - 1)
            chat_history.buffer.cursor_position = chat_history.buffer.document.translate_row_col_to_index(target_row, 0)
        else:
            chat_history.buffer.cursor_down(count=10)
        event.app.invalidate()

    # -----------------------------------------------------------------------
    # Styling
    # -----------------------------------------------------------------------
    style = Style.from_dict({
        "": "bg:#11121a #e6e6f0",
        "canvas": "bg:#11121a #e6e6f0",
        "header": "bg:#11121a #e6e6f0",
        "brand": "#e6e6f0 bold",
        "brand_dot": "#a78bfa bold",
        "accent": "#a78bfa bold",
        "text": "#e6e6f0",
        "body": "#d4d4dc",
        "muted": "#9a9ab2",
        "border": "#33364d",
        "border_focused": "#a78bfa",
        "composer.focused": "bg:#191a26 #a78bfa",
        "surface": "bg:#191a26 #e6e6f0",
        "pill": "bg:#191a26 #e6e6f0",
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
        "chat-history": "bg:#11121a #d4d4dc",
        "input-field": "bg:#191a26 #e6e6f0 bold",
        "footer": "bg:#11121a #9a9ab2",
        "composer": "bg:#191a26 #a78bfa",
        "modal": "bg:#191a26 #d4d4dc",
        "modal-frame": "#33364d",
        "modal-text": "#d4d4dc",
        "reasoning": "#9a9ab2 italic",
        "system-alert": "#a78bfa bold",
        "pipeline-step": "#a78bfa",
        "cron-alert": "#fbbf24 bold",
        "critical-alert": "#f87171 bold",
        "content": "#d4d4dc",
        # Sleek obsidian command palette.
        "completion-menu": "bg:#191a26 #e6e6f0",
        "completion-menu.completion": "bg:#191a26 #9a9ab2",
        "completion-menu.completion.current": "bg:#26233a #a78bfa bold",
        "completion-menu.meta.completion": "bg:#191a26 #71718a",
        "completion-menu.meta.completion.current": "bg:#26233a #c4b5fd",
        "scrollbar.background": "bg:#191a26",
        "scrollbar.button": "bg:#33364d",
    })

    layout = Layout(root_container, focused_element=input_field)

    app: Application[None] = Application(
        layout=layout,
        key_bindings=kb,
        style=style,
        full_screen=True,
        mouse_support=True,
    )
    
    async def listen_to_bus():
        from zelyr.core.ipc import SYSTEM_BUS
        while True:
            message = await SYSTEM_BUS.get()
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
            
    app.create_background_task(listen_to_bus())
    app.create_background_task(process_interrupts())
    app.create_background_task(poll_compute_node(app))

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
    app.create_background_task(background_animation_loop(app))
    await app.run_async()


def run_tui(session_id: Optional[str] = None) -> None:
    """Entry point — block on the asynchronous full-screen TUI application."""
    global CURRENT_SESSION_ID
    if session_id:
        CURRENT_SESSION_ID = session_id
    asyncio.run(async_run_tui())


if __name__ == "__main__":
    run_tui()
