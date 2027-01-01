"""Zelyr Modern Inline Streaming CLI (REPL).

A lightweight, non-fullscreen, reactive AI streaming CLI with native terminal scrolling,
Tokyo Night / Slate aesthetics, and sub-10ms Three-Tier automation.
"""

from __future__ import annotations
from zelyr.compat import config_dir

import asyncio
import json
import os
import re
import sys
import uuid
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.status import Status
from rich.table import Table
from rich.text import Text
from rich.theme import Theme
import rich.box

from zelyr.cli import terminal_keys  # noqa: F401  (installs Kitty CSI-u Alt+HJKL)
from zelyr.cli.copy_mode import (
    COPY_MODE_ALL,
    COPY_MODE_RESPONSE,
    copy_mode_label,
    format_turn_transcript,
    normalize_copy_mode,
)
from zelyr.config import (
    format_num_ctx,
    format_num_ctx_short,
    get_config,
    mask_secret,
    normalize_model_preset_name,
    normalize_ollama_url,
    parse_num_ctx_value,
    sync_orchestrator_to_config,
)
from zelyr.cli.tui import copy_text_to_clipboard
from zelyr.core.plugins import get_tool_schemas, load_plugins
from zelyr.db.memory import (
    add_message,
    conversation_title_from_prompt,
    create_session,
    delete_session,
    get_all_sessions,
    get_session,
    get_session_messages,
    set_session_project_state,
    update_session_title,
)

# ---------------------------------------------------------------------------
# Slash Command Registry & Autocompletion
# ---------------------------------------------------------------------------

COMMANDS = {
    "/help": "Show this command reference and usage guide",
    "/model": "Switch the active language or vision model",
    "/context": "Inspect context window & KV-cache, or set size (/context [<size>|--json])",
    "/settings": "Open the interactive settings summary",
    "/vim": "Toggle Vim keybindings on/off",
    "/ollama": "Show or set the Ollama server (local or remote PC)",
    "/host": "Alias for /ollama",
    "/preset": "Save, list, or switch model and context presets (/preset [list|save|use|remove])",
    "/provider": "Set cloud provider and optional base URL",
    "/key": "Store an API key for a cloud provider",
    "/skills": "List installed PC skill playbooks or show one (/skills <name>)",
    "/skill": "Manage SKILL.md playbooks (/skill [list|show <name>|match <query>|replay <name> [--dry-run]|export <name> [path]|import <path> [--overwrite]|new <name> [desc]|remove <name>])",
    "/learn": "Distill the current session into a reusable SKILL.md playbook (/learn [name])",
    "/mcp": "Manage stdio MCP servers and curated presets (/mcp list|add <name> <command> [args...]|add <preset>|remove <name>|probe [name])",
    "/session": "Display session stats or switch/create conversation sessions",
    "/conversations": "List, switch, rename, or delete saved conversations",
    "/sessions": "Alias for /conversations",
    "/new": "Save the current conversation and start a new one",
    "/save": "Save current conversation and optionally set its title",
    "/rename": "Rename the active conversation",
    "/switch": "Load a conversation by ID prefix or title",
    "/delete": "Delete a saved conversation",
    "/resume": "Reload or switch a saved conversation history",
    "/progress": "Show current multi-step milestone progress and resume cursor",
    "/clear": "Clear the screen and reset the conversation context window",
    "/effort": "Adjust reasoning effort tier (low -> adhd)",
    "/thought": "Display the last reasoning trace (or toggle with Ctrl+O)",
    "/tools": "List active Three-Tier and built-in tools in registry",
    "/routine": "Schedule and run SKILL.md playbooks (/routine [list|add|run|pause|resume|history|remove])",
    "/pty": "Inspect and control active PTY terminal sessions (/pty [list|open [--name <alias>] <cmd...>|send <id> <text>|read <id>|resize <id> <cols> <rows>|log <id> [limit]|save <id> [path]|learn <id> [skill]|close <id|all>])",
    "/memory": "Manage MEMORY.md and semantic memories (/memory show|add|remove|compact|list)",
    "/usage": "Show session token counts and local/cloud cost estimate (/usage [reset])",
    "/flow": "Run declarative event-driven workflows (/flow list|new <name>|generate <prompt>|run <name>|history)",
    "/briefing": "Executive workstation briefing (goals, approvals, heartbeat, git)",
    "/fix": "Run a bounded self-repair loop (/fix <issue>)",
    "/init": "Bootstrap SOUL.md, HEARTBEAT.md, and starter workflows",
    "/goal": "Manage durable multi-step goals (/goal list|add <title>|step <id>)",
    "/distill": "Distill durable user facts from this session into MEMORY.md",
    "/approvals": "List pending remote policy approval tickets",
    "/approve": "Approve and execute a pending tool call (/approve <apr_id>)",
    "/deny": "Deny a pending tool call (/deny <apr_id>)",
    "/soul": "Inspect or initialize SOUL.md persona and boundaries (/soul show|init|edit-path)",
    "/heartbeat": "Inspect, initialize, or run HEARTBEAT.md checks (/heartbeat status|init|run)",
    "/recall": "Search MEMORY.md, SKILL.md, and past sessions (/recall <query>)",
    "/rules": "Display active global and local project instructions",
    "/env": "Inspect the structured runtime environment and capability manifest",
    "/policy": "Inspect policy config, explain a tool decision, or view policy history (/policy show|explain <tool>|history)",
    "/diagnose": "Run read-only lifecycle diagnostics for an execution ID (/diagnose <execution_id> [--json])",
    "/status": "Display live system, bridge, desktop, tool, and execution-budget telemetry (/status [--json])",
    "/doctor": "Run diagnostic health checks across all 6 subsystems",
    "/undo": "Rollback the last modified file to its previous state",
    "/copy": "Copy the last turn to the clipboard (/copy [index] [--all|--response])",
    "/copymode": "Set copy scope: response only or everything incl. tools (/copymode response|all)",
    "/exit": "Quit the Zelyr REPL cleanly",
}

slash_completer = WordCompleter(
    list(COMMANDS.keys())
    + [
        "/memory list",
        "/memory add",
        "/memory show",
        "/memory remove",
        "/memory compact",
        "/usage",
        "/usage reset",
        "/flow",
        "/flow list",
        "/flow run",
        "/flow history",
        "/goal",
        "/distill",
        "/approvals",
        "/approve",
        "/deny",
        "/undo diff",
        "/soul",
        "/soul show",
        "/soul init",
        "/heartbeat",
        "/heartbeat status",
        "/heartbeat init",
        "/heartbeat run",
        "/thought toggle",
        "/session new",
        "/conversations",
        "/settings",
        "/vim",
        "/copy",
        "/copymode",
        "/ollama",
        "/context --json",
        "/preset",
        "/preset list",
        "/preset save",
        "/preset use",
        "/preset remove",
        "/provider",
        "/key",
        "/new",
        "/save",
        "/rename",
        "/switch",
        "/delete",
        "/policy show",
        "/policy explain",
        "/policy history",
        "/skill",
        "/skill list",
        "/skill show",
        "/skill match",
        "/skill replay",
        "/skill export",
        "/skill import",
        "/skill new",
        "/skill remove",
        "/learn",
        "/routine list",
        "/routine add",
        "/routine run",
        "/routine pause",
        "/routine resume",
        "/routine history",
        "/routine remove",
        "/mcp list",
        "/mcp add",
        "/mcp remove",
        "/mcp probe",
        "/pty",
        "/pty list",
        "/pty open",
        "/pty send",
        "/pty read",
        "/pty resize",
        "/pty log",
        "/pty save",
        "/pty learn",
        "/pty close",
    ],
    meta_dict={
        **COMMANDS,
        "/thought toggle": "Toggle reasoning visibility (Expanded <-> Collapsed)",
        "/memory list": "Display all stored semantic memories",
        "/memory add": "Append a deduplicated fact to MEMORY.md",
        "/memory show": "Show MEMORY.md contents and capacity",
        "/memory remove": "Remove MEMORY.md entries by query or line number",
        "/memory compact": "Deterministically compact MEMORY.md to 2,000 chars",
        "/recall": "Search MEMORY.md, skills, and past conversation transcripts",
        "/session new": "Start a fresh conversation session",
        "/conversations": "List and switch saved conversations",
        "/settings": "Show/persist core settings",
        "/vim": "Toggle Vim keybindings",
        "/copy": "Copy the last turn (scope follows /copymode)",
        "/copymode": "Set copy scope: response only or everything incl. tools",
        "/ollama": "Show or set the Ollama server host",
        "/context --json": "Emit the full context & KV-cache snapshot as JSON",
        "/preset": "List, save, apply, or remove inference presets",
        "/preset list": "Display saved model/context presets",
        "/preset save": "Snapshot the active provider/model/context as a preset",
        "/preset use": "Switch to a saved preset instantly",
        "/preset remove": "Delete a custom preset",
        "/provider": "Set cloud provider and optional endpoint",
        "/key": "Store a masked API key",
        "/new": "Save current work and start a new conversation",
        "/save": "Save current conversation and optionally set a title",
        "/rename": "Rename the active conversation",
        "/switch": "Load a conversation by ID prefix or title",
        "/delete": "Delete a saved conversation",
        "/policy show": "Show effective policy settings",
        "/policy explain": "Preview policy decision for a tool without executing",
        "/policy history": "List recent redacted authorization decisions from ledger",
        "/skill list": "List installed SKILL.md playbooks with descriptions and paths",
        "/skill show": "Display full SKILL.md contents (/skill show <name>)",
        "/skill match": "Rank installed SKILL.md playbooks against a task query (/skill match <query>)",
        "/skill replay": "Deterministically replay a SKILL.md Cached Trajectory (/skill replay <name> [--dry-run])",
        "/skill export": "Export an installed SKILL.md playbook (/skill export <name> [output_path])",
        "/skill import": "Policy-audit and import a SKILL.md bundle (/skill import <path> [--overwrite])",
        "/skill new": "Scaffold a new SKILL.md template (/skill new <name> [description])",
        "/skill remove": "Delete a user SKILL.md playbook (/skill remove <name>)",
        "/routine list": "Display active/paused SKILL.md routines and last run status",
        "/routine add": "Schedule a SKILL.md playbook (/routine add <skill_name> <schedule>)",
        "/routine run": "Trigger an immediate routine execution (/routine run <id_or_skill>)",
        "/routine pause": "Pause a scheduled SKILL.md routine (/routine pause <id_or_skill>)",
        "/routine resume": "Resume a paused SKILL.md routine (/routine resume <id_or_skill>)",
        "/routine history": "Show bounded routine execution audit history (/routine history [id_or_skill] [limit])",
        "/routine remove": "Delete a scheduled routine (/routine remove <id_or_skill>)",
        "/mcp list": "List configured MCP servers and curated presets",
        "/mcp add": "Add or update an MCP server (/mcp add <name> <command> [args...] | <preset>)",
        "/mcp remove": "Remove a configured MCP server (/mcp remove <name>)",
        "/mcp probe": "Run live MCP handshake and tool discovery (/mcp probe [name])",
        "/doctor": "Run diagnostic health checks across all 6 subsystems",
        "/pty": "Inspect and control active PTY terminal sessions",
        "/pty list": "List active PTY sessions with dimensions and idle time",
        "/pty open": "Open a new interactive PTY session (/pty open [--name <alias>] <command...>)",
        "/pty send": "Send text (+Enter), --key <KeyName>, or --keys <Key1,Key2,...> to a PTY session",
        "/pty read": "Render the clean virtual screen buffer for a PTY session",
        "/pty resize": "Resize a PTY session terminal (/pty resize <id_or_name> <cols> <rows>)",
        "/pty log": "Show recent recorded events and screen summaries for a PTY session",
        "/pty save": "Export recorded PTY transcript and screen snapshot to Markdown",
        "/pty learn": "Distill a recorded PTY session into a reusable SKILL.md playbook",
        "/pty close": "Terminate a specific PTY session or all active sessions",
        "/undo": "Rollback the last modified file to its previous state",
    },
    sentence=True,
    ignore_case=True,
)

# ---------------------------------------------------------------------------
# Policy Confirmation UX
# ---------------------------------------------------------------------------


def _repl_tool_summary(arguments: Any) -> str:
    """Return exact command/path/args for the clipboard transcript."""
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


def format_policy_confirmation(policy_decision: Any) -> str:
    """Render a compact, redacted summary for a REQUIRE_CONFIRMATION decision."""
    from zelyr.engine.execution_ledger import _redact_sensitive_text

    tool_id = str(getattr(policy_decision, "tool_id", "") or "unknown")
    risk = getattr(policy_decision, "risk_level", None)
    risk_val = getattr(risk, "value", risk) or "unknown"
    args = getattr(policy_decision, "normalized_arguments", None)
    args = dict(args) if isinstance(args, dict) else {}
    parts = [f"tool={tool_id}", f"risk={risk_val}"]
    for key in ("action", "target", "path", "url", "command", "query"):
        raw = args.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        safe = _redact_sensitive_text(str(raw)).replace("\n", " ")[:240]
        parts.append(f"{key}={safe}")
    rule_ids = list(getattr(policy_decision, "rule_ids", None) or [])
    if rule_ids:
        parts.append("rules=" + ",".join(str(r) for r in rule_ids[:4]))
    digest = str(getattr(policy_decision, "arg_digest", "") or "")
    if digest:
        parts.append(f"digest={digest[:12]}")
    return " ".join(parts)


def interactive_policy_confirm(
    policy_decision: Any,
    *,
    session_allowlist: Optional[set[str]] = None,
    input_fn: Any = None,
    isatty_fn: Any = None,
    console_obj: Optional[Console] = None,
) -> bool:
    """Interactive approval for REQUIRE_CONFIRMATION with [y]es/[a]lways/[n]o.

    Non-TTY/headless sessions fail closed without calling ``input()``.
    Returning False lets the model receive a structured policy denial.
    """
    tool_id = str(getattr(policy_decision, "tool_id", "") or "").strip()
    if session_allowlist is not None and tool_id and tool_id in session_allowlist:
        return True

    tty_check = isatty_fn if isatty_fn is not None else (lambda: sys.stdin.isatty())
    try:
        if not tty_check():
            return False
    except Exception:
        return False

    ask = input_fn if input_fn is not None else input
    out = console_obj or console
    summary = format_policy_confirmation(policy_decision)
    out.print(
        f"\n  [bold yellow]⚠ Policy confirmation required[/bold yellow]\n"
        f"  [tool.name]{summary}[/tool.name]\n"
        "  [dim][y]es approve once  •  [a]lways allow this tool for this session  •  [n]o deny[/dim]"
    )
    try:
        ans = str(ask("  Approve exact action? [y/a/N]: ") or "").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if ans in ("y", "yes", "approve"):
        return True
    if ans in ("a", "always", "session", "allow"):
        if session_allowlist is not None and tool_id:
            session_allowlist.add(tool_id)
            out.print(f"  [success]✓ Session allowlist updated for '{tool_id}'.[/success]\n")
        return True
    return False

# ---------------------------------------------------------------------------
# Tokyo Night / Slate Theme Palette (High Contrast)
# ---------------------------------------------------------------------------
# Prompt glyph:         #7aa2f7 (Soft Blue)
# Labels / Subtitles:   #a9b1d6 (Crisp Readable Slate)
# Values / Active:      #7dcfff (Vibrant Cyan)
# Session:              #bb9af7 (Soft Lavender)
# Tool execution badge: #e0af68 (Warm Amber)
# Tool outputs/Success: #9ece6a (Subtle Emerald)
# User input:           #c0caf5 (Crisp Foreground)
# Error:                #f7768e (Soft Red)

TOKYO_NIGHT_THEME = Theme({
    "prompt.glyph": "#7aa2f7 bold",
    "prompt.prefix": "#a9b1d6",
    "user.input": "#c0caf5",
    "reasoning": "#a9b1d6 italic",
    "tool.badge": "#e0af68 bold",
    "tool.name": "#e0af68",
    "tool.output": "#9ece6a",
    "success": "#9ece6a bold",
    "error": "#f7768e bold",
    "dim": "#a9b1d6",
    "label": "#a9b1d6",
    "value": "#7dcfff bold",
    "session": "#bb9af7",
    "title": "#7aa2f7 bold",
    "accent": "#bb9af7",
})

console = Console(theme=TOKYO_NIGHT_THEME, highlight=False)

PROMPT_STYLE = Style.from_dict({
    "prompt-glyph": "#7aa2f7 bold",
    "prompt-prefix": "#a9b1d6",
    "": "#c0caf5",
    "completion-menu": "bg:#1a1b26 #c0caf5",
    "completion-menu.completion": "bg:#1a1b26 #a9b1d6",
    "completion-menu.completion.current": "bg:#283457 #7aa2f7 bold",
    "completion-menu.meta": "bg:#16161e #565f89 italic",
    "completion-menu.meta.current": "bg:#283457 #7dcfff italic",
})

BANNER = (
    r"[#7aa2f7 bold]"
    r"""
 _____  _____  _     __   __ ____
|__  / | ____|| |    \ \ / /|  _ \
  / /  |  _|  | |     \ V / | |_) |
 / /_  | |___ | |___   | |  |  _ <
/____| |_____||_____|  |_|  |_| \_\
"""
    r"[/#7aa2f7 bold]"
    "\n[#a9b1d6]Zelyr Autonomous Agent Orchestrator[/#a9b1d6]\n"
)


def clear_screen() -> None:
    """Clear terminal viewport using standard ANSI escape codes."""
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def ensure_ollama_running(base_url: str = "http://127.0.0.1:11434") -> bool:
    """Checks if Ollama daemon is responsive; if not, attempts to spawn it."""
    import urllib.request
    clean_url = (base_url or "http://127.0.0.1:11434").rstrip("/")
    try:
        req = urllib.request.Request(f"{clean_url}/api/version", method="GET")
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass

    try:
        from zelyr.services.ollama_monitor import OllamaHealthMonitor
        OllamaHealthMonitor.spawn_ollama_service()
        import time
        for _ in range(6):
            time.sleep(0.5)
            try:
                req = urllib.request.Request(f"{clean_url}/api/version", method="GET")
                with urllib.request.urlopen(req, timeout=1.0) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def select_model_interactive(models: List[str], active_model: str) -> Optional[str]:
    """Select a model using terminal arrow keys or a numbered text prompt."""
    import os
    import select
    import termios
    import tty

    if not models:
        return None
    if not sys.stdin.isatty():
        console.print("[title]Select Model[/title]")
        for i, model in enumerate(models, 1):
            marker = " (active)" if model == active_model else ""
            console.print(f"  {i}. {model}{marker}")
        try:
            choice = input("Model number or name (Enter to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not choice:
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(models):
            return models[int(choice) - 1]
        return choice

    idx = models.index(active_model) if active_model in models else 0
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    num_lines = len(models)

    def render_list(current_idx: int) -> None:
        for i, model in enumerate(models):
            is_active = model == active_model
            if i == current_idx:
                tag = " \033[38;2;187;154;247m(active)\033[0m" if is_active else ""
                sys.stdout.write(f"  \033[38;2;122;162;247m\033[1m▶ \033[0m\033[38;2;125;207;255m\033[1m{model}\033[0m{tag}\r\n")
            else:
                tag = " \033[38;2;169;177;214m\033[2m(active)\033[0m" if is_active else ""
                sys.stdout.write(f"    \033[38;2;169;177;214m{model}\033[0m{tag}\r\n")
        sys.stdout.flush()

    try:
        tty.setraw(fd, termios.TCSANOW)
        sys.stdout.write("\033[?25l")
        sys.stdout.write("\r\n\033[38;2;122;162;247m\033[1mSelect Model\033[0m \033[38;2;169;177;214m(↑/↓: navigate, Enter: confirm, Esc: cancel)\033[0m\r\n")
        render_list(idx)

        while True:
            select.select([fd], [], [], None)
            ch = os.read(fd, 1).decode("utf-8", errors="ignore")
            if ch == "\x1b":
                # ESC begins a multibyte key sequence. Buffer its tail, with a
                # short timeout reserved for a standalone Escape cancellation.
                seq = ""
                while len(seq) < 16:
                    ready, _, _ = select.select([fd], [], [], 0.04)
                    if not ready:
                        break
                    byte = os.read(fd, 1).decode("ascii", errors="ignore")
                    if not byte:
                        break
                    seq += byte
                    if len(seq) >= 2 and seq[0] in ("[", "O") and (byte.isalpha() or byte == "~"):
                        break
                if not seq:
                    return None
                if seq.endswith("A"):
                    idx = (idx - 1) % num_lines
                elif seq.endswith("B"):
                    idx = (idx + 1) % num_lines
                sys.stdout.write(f"\033[{num_lines}A\r")
                render_list(idx)
            elif ch in ("\r", "\n"):
                return models[idx]
            elif ch in ("\x03",):
                return None
            elif ch in ("k", "K"):
                idx = (idx - 1) % num_lines
                sys.stdout.write(f"\033[{num_lines}A\r")
                render_list(idx)
            elif ch in ("j", "J"):
                idx = (idx + 1) % num_lines
                sys.stdout.write(f"\033[{num_lines}A\r")
                render_list(idx)
    finally:
        sys.stdout.write(f"\033[{num_lines + 2}A\r\033[J")
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


class InlineRepl:
    """Manages the interactive inline terminal REPL session."""

    def __init__(self, session_id: Optional[str] = None):
        self.config = get_config()
        from zelyr.memory.sessions import SessionManager

        self.session_mgr = SessionManager()
        self.session_id = session_id or self.session_mgr.create_session(
            title="CLI Session",
            model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
        )
        if not self.session_mgr.get_session(self.session_id):
            self.session_mgr.create_session(
                self.session_id,
                title="CLI Session",
                model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
            )
        create_session(self.session_id, title="CLI Session")

        self.history_dir = config_dir()
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.history_dir / "repl_history"

        self._orchestrator: Any = None
        load_plugins()

        self.last_thought: str = ""
        self.turn_transcripts: List[Dict[str, Any]] = []
        self.session_usage: Dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "turns": 0,
            "estimated": False,
        }
        self._turn_usage: Dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "_reported": False,
        }
        self.last_suggested_learn_slug: Optional[str] = None
        self._current_task: Optional[asyncio.Task] = None
        self._session_approved_tools: set[str] = set()
        kb = KeyBindings()

        @kb.add("escape", "h", eager=True)
        @kb.add("escape", "H", eager=True)
        def _alt_h(event):
            event.current_buffer.cursor_left()

        @kb.add("escape", "l", eager=True)
        @kb.add("escape", "L", eager=True)
        def _alt_l(event):
            event.current_buffer.cursor_right()

        @kb.add("escape", "j", eager=True)
        @kb.add("escape", "J", eager=True)
        def _alt_j(event):
            event.current_buffer.history_forward()

        @kb.add("escape", "k", eager=True)
        @kb.add("escape", "K", eager=True)
        def _alt_k(event):
            event.current_buffer.history_backward()

        @kb.add("c-o")
        def _toggle_thinking(event):
            run_in_terminal(self.toggle_thinking)

        @kb.add("c-y", eager=True)
        def _copy_last_turn(event):
            turn = self.turn_transcripts[-1] if self.turn_transcripts else None
            mode = normalize_copy_mode(getattr(self.config, "copy_mode", COPY_MODE_RESPONSE))
            payload = format_turn_transcript(turn, mode) if turn else ""
            if not payload.strip():
                console.print("[dim]No response to copy.[/dim]")
                return
            method = copy_text_to_clipboard(payload)
            label = "full turn (incl. tools)" if mode == COPY_MODE_ALL else "response"
            console.print(f"[success]✓ Copied {label} to clipboard (via {method}).[/success]")

        self.prompt_session: PromptSession = PromptSession(
            history=FileHistory(str(self.history_file)),
            style=PROMPT_STYLE,
            completer=slash_completer,
            complete_while_typing=True,
            auto_suggest=AutoSuggestFromHistory(),
            key_bindings=kb,
        )
        self.is_running = True
        self.bridge = None
        self._bridge_server = None
        ensure_ollama_running(self.config.ollama_base_url)

    def get_budget_status(self) -> Dict[str, Any]:
        """Return effective adaptive execution budget and last-turn usage without duplicating budget state."""
        orch = getattr(self, "_orchestrator", None)
        ledger = getattr(orch, "current_ledger", None) if orch is not None else None
        if ledger is not None and hasattr(ledger, "get_budget_report"):
            report = ledger.get_budget_report()
            if report.get("configured_limits"):
                return report
        resolved = (
            orch.resolve_budget()
            if (orch is not None and hasattr(orch, "resolve_budget"))
            else self.config.get_effective_execution_budget()
        )
        limits = resolved.to_dict() if hasattr(resolved, "to_dict") else {}
        return {
            "configured_limits": limits,
            "usage": {
                "orchestration_turns": 0,
                "model_requests": 0,
                "tool_calls": 0,
                "rejected_tool_calls": 0,
                "failed_tool_calls": 0,
                "recovery_attempts": 0,
                "wall_clock_seconds": 0.0,
            },
            "remaining_budget": {
                "orchestration_turns": limits.get("max_orchestration_turns", 15),
                "tool_calls": limits.get("max_tool_calls", 25),
                "recovery_attempts": limits.get("max_recovery_attempts", 6),
                "task_timeout_seconds": limits.get("task_timeout_seconds", 300.0),
            },
            "stop_reason": "idle",
            "verified": False,
            "verification_status": "not_verified",
        }

    def toggle_thinking(self) -> bool:
        """Toggles thinking visibility between expanded and collapsed, and saves to config."""
        self.config.show_thinking = not getattr(self.config, "show_thinking", True)
        self.config.save()
        state_label = "EXPANDED" if self.config.show_thinking else "COLLAPSED"
        console.print(f"\n[#7aa2f7]🧠 Thinking visibility set to:[/] [#7dcfff]{state_label}[/] [dim](saved to config)[/dim]")
        if self.config.show_thinking and self.last_thought:
            console.print(f"[dim italic #7982a9]▾ Last Thought Trace:\n{self.last_thought}[/]\n[dim #3b4261]───[/]\n")
        return self.config.show_thinking

    def print_banner(self) -> None:
        console.print(BANNER)
        think_mode = "Expanded" if getattr(self.config, "show_thinking", True) else "Collapsed"
        console.print(
            f"[label]Model:[/label] [value]{self.config.ollama_model}[/value]  ·  "
            f"[label]Session:[/label] [session]{self.session_id[:8]}[/session]  ·  "
            f"[label]Thinking:[/label] [value]{think_mode}[/value] [dim](Ctrl+O)[/dim]  ·  "
            f"[label]Type[/label] [#e0af68]/help[/#e0af68] [label]for commands or[/label] [#e0af68]/exit[/#e0af68] [label]to quit.[/label]\n"
        )

    def print_help(self) -> None:
        console.print("\n[title]Available Commands:[/title]")
        for cmd, desc in COMMANDS.items():
            console.print(f"  [#e0af68]{cmd:<16}[/#e0af68] [label]{desc}[/label]")
        console.print()

    def _ensure_conversation_title(self, prompt: str) -> str:
        record = get_session(self.session_id)
        current = str((record or {}).get("title") or "").strip()
        if current and current not in {"New Session", "New Conversation", "Default Session", "CLI Session"}:
            return current
        title = conversation_title_from_prompt(prompt)
        update_session_title(self.session_id, title)
        return title

    @staticmethod
    def _resolve_conversation(query: str) -> Optional[dict[str, Any]]:
        needle = str(query or "").strip().lower()
        if not needle:
            return None
        conversations = get_all_sessions()
        for item in conversations:
            sid = str(item.get("id") or "")
            if sid.lower() == needle or sid.lower().startswith(needle):
                return item
        for item in conversations:
            if str(item.get("title") or "").lower() == needle:
                return item
        for item in conversations:
            if needle in str(item.get("title") or "").lower():
                return item
        return None

    def _save_project_state(self) -> None:
        ledger_obj = getattr(getattr(self, "_orchestrator", None), "current_ledger", None)
        tracker = (
            ledger_obj.get_task_progress()
            if ledger_obj is not None and hasattr(ledger_obj, "get_task_progress")
            else getattr(self, "_last_project_progress", None)
        )
        if tracker is not None and hasattr(tracker, "to_dict"):
            try:
                set_session_project_state(self.session_id, tracker.to_dict())
            except Exception:
                pass

    def _switch_conversation(self, session_id: str) -> bool:
        record = get_session(session_id)
        if record is None:
            return False
        self._save_project_state()
        self.session_id = session_id
        if not self.session_mgr.get_session(session_id):
            self.session_mgr.create_session(
                session_id,
                title=str(record.get("title") or "Conversation"),
                model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
            )
        return True

    def handle_command(self, cmd_text: str) -> bool:
        """Handles slash commands. Returns True if handled, False otherwise."""
        parts = cmd_text.strip().split()
        if not parts:
            return False

        cmd = parts[0].lower()
        if cmd in ("/exit", "/quit"):
            self.is_running = False
            console.print("[dim]Goodbye.[/dim]")
            return True

        elif cmd == "/clear":
            clear_screen()
            self.last_suggested_learn_slug = None
            self.session_id = self.session_mgr.create_session(
                title="CLI Session",
                model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
            )
            create_session(self.session_id, title="CLI Session")
            self.print_banner()
            console.print(f"[dim]Context window cleared. Active session: {self.session_id[:8]}[/dim]\n")
            return True

        elif cmd == "/help":
            self.print_help()
            return True

        elif cmd == "/effort":
            if len(parts) > 1:
                tier = parts[1].lower()
                setattr(self.config, "effort_tier", tier)
                self.config.save()
                console.print(f"[success]✓ Reasoning effort tier set to '{tier}'.[/success]\n")
            else:
                current = getattr(self.config, "effort_tier", "medium")
                console.print(f"[label]Current effort tier:[/label] [value]{current}[/value]. [label]Usage: /effort <low|medium|high|ultra|adhd>[/label]\n")
            return True

        elif cmd == "/context":
            want_json = "--json" in {part.lower() for part in parts[1:]}
            if len(parts) == 1 or want_json:
                from zelyr.engine.skills_and_memory import build_context_snapshot

                messages = []
                try:
                    from zelyr.db.memory import get_session_messages

                    messages = get_session_messages(self.session_id)
                except Exception:
                    messages = []
                try:
                    snapshot = build_context_snapshot(
                        config=self.config,
                        orchestrator=getattr(self, "_orchestrator", None),
                        session_messages=messages,
                    )
                except Exception as exc:
                    console.print(f"[error]Context snapshot failed: {exc}[/error]\n")
                    return True
                if want_json:
                    console.print(json.dumps(snapshot, indent=2))
                    return True
                from zelyr.cli.tui import render_context_usage_card_text

                console.print(render_context_usage_card_text(snapshot))
                console.print()
                return True
            parsed = parse_num_ctx_value(parts[1])
            if parsed is None:
                console.print(
                    "[label]Usage:[/label] /context [<tokens|16k|32k|64k|128k>|--json] "
                    f"[dim](range 1024..{2_097_152:,})[/dim]\n"
                )
                return True
            self.config.ollama_num_ctx = parsed
            self.config.save()
            try:
                self.orchestrator.max_context_tokens = parsed
            except Exception:
                pass
            console.print(f"[success]✓ Context set to {format_num_ctx(parsed)}.[/success]\n")
            return True

        elif cmd == "/skills":
            from zelyr.engine.skills_and_memory import SkillEngine

            engine = SkillEngine()
            skills = engine.list_skills()
            if not skills:
                console.print("[dim]No skill playbooks installed.[/dim]\n")
            elif len(parts) > 1:
                console.print(engine.load_skill(parts[1]))
                console.print()
            else:
                table = Table(title="Installed Skills", box=rich.box.SIMPLE)
                table.add_column("Skill", style="#a78bfa")
                table.add_column("Description", style="#d4d4dc")
                for skill in skills:
                    table.add_row(skill.name, skill.description)
                console.print(table)
                console.print("[dim]Use /skills <name> or load_skill(name) for the full recipe.[/dim]\n")
            return True

        elif cmd == "/skill":
            from rich.markup import escape as _rich_escape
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
                    console.print("[dim]No SKILL.md playbooks installed.[/dim]\n")
                else:
                    table = Table(title="SKILL.md Playbooks", box=rich.box.SIMPLE)
                    table.add_column("Skill", style="#a78bfa")
                    table.add_column("Description", style="#d4d4dc")
                    table.add_column("Path", style="dim")
                    for skill in skills:
                        table.add_row(skill.name, _rich_escape(skill.description), str(skill.path))
                    console.print(table)
                return True
            if sub == "show":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill show <name>\n")
                    return True
                skill = engine.get_skill(parts[2])
                if skill is None:
                    console.print(f"[warning]Unknown skill '{parts[2]}'.[/warning]\n")
                    return True
                raw_md = (
                    skill.path.read_text(encoding="utf-8")
                    if skill.path.is_file()
                    else skill.prompt_block()
                )
                console.print(f"[title]Skill: {skill.name}[/title] [dim]({skill.path})[/dim]")
                console.print(_rich_escape(raw_md.rstrip()))
                console.print()
                return True
            if sub == "match":
                query_txt = " ".join(parts[2:]).strip()
                if not query_txt:
                    console.print("[label]Usage:[/label] /skill match <query>\n")
                    return True
                matches = match_local_skills(query_txt)
                if not matches:
                    console.print(f"[dim]No SKILL.md playbooks matched '{_rich_escape(query_txt)}'.[/dim]\n")
                else:
                    table = Table(title=f"Matched SKILL.md Playbooks ({len(matches)})", box=rich.box.SIMPLE)
                    table.add_column("Rank", style="dim", justify="right")
                    table.add_column("Skill", style="#a78bfa")
                    table.add_column("Score", style="#9ece6a", justify="right")
                    table.add_column("Trajectory", style="#bb9af7", justify="center")
                    table.add_column("Description", style="#d4d4dc")
                    for idx, m in enumerate(matches, start=1):
                        traj_badge = "cached" if m.get("has_cached_trajectory") else "-"
                        table.add_row(
                            str(idx),
                            str(m["name"]),
                            str(m["score"]),
                            traj_badge,
                            _rich_escape(str(m.get("description") or "")),
                        )
                    console.print(table)
                return True
            if sub == "replay":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill replay <name> [--dry-run]\n")
                    return True
                replay_tokens = parts[2:]
                dry_run_flag = any(tok == "--dry-run" for tok in replay_tokens)
                target_tokens = [tok for tok in replay_tokens if tok != "--dry-run"]
                if not target_tokens:
                    console.print("[label]Usage:[/label] /skill replay <name> [--dry-run]\n")
                    return True
                try:
                    res = replay_cached_trajectory(target_tokens[0], dry_run=dry_run_flag)
                except ValueError as exc:
                    console.print(f"[warning]{_rich_escape(str(exc))}[/warning]\n")
                    return True
                status_val = str(res.get("status") or "error")
                if status_val == "ok":
                    verb = "Dry-run OK" if dry_run_flag else "Replayed"
                    console.print(
                        f"[success]✓ {verb} '{_rich_escape(str(res.get('skill_name')))}' "
                        f"({len(res.get('steps') or [])} step(s)):[/success] "
                        f"{_rich_escape(str(res.get('output') or ''))}\n"
                    )
                else:
                    console.print(
                        f"[error]Replay {status_val}: {_rich_escape(str(res.get('output') or ''))}[/error]\n"
                    )
                return True
            if sub == "export":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill export <name> [output_path]\n")
                    return True
                out_arg = parts[3] if len(parts) >= 4 else None
                try:
                    saved = export_skill_bundle(parts[2], output_path=out_arg)
                    console.print(f"[success]✓ Exported '{_rich_escape(parts[2])}'[/success] -> [dim]{saved}[/dim]\n")
                except (ValueError, OSError) as exc:
                    console.print(f"[error]{_rich_escape(str(exc))}[/error]\n")
                return True
            if sub == "import":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill import <path> [--overwrite]\n")
                    return True
                imp_tokens = parts[2:]
                overwrite_flag = any(tok == "--overwrite" for tok in imp_tokens)
                path_tokens = [tok for tok in imp_tokens if tok != "--overwrite"]
                if not path_tokens:
                    console.print("[label]Usage:[/label] /skill import <path> [--overwrite]\n")
                    return True
                try:
                    res = import_skill_bundle(path_tokens[0], overwrite=overwrite_flag)
                    console.print(
                        f"[success]✓ Imported '{_rich_escape(res['name'])}'[/success] "
                        f"[dim](steps={res['trajectory_steps']}, policy={res['policy_status']}) -> {res['path']}[/dim]\n"
                    )
                except (ValueError, OSError) as exc:
                    console.print(f"[error]{_rich_escape(str(exc))}[/error]\n")
                return True
            if sub in ("new", "create"):
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill new <name> [description]\n")
                    return True
                desc = " ".join(parts[3:]).strip()
                try:
                    path = create_skill_template(parts[2], description=desc)
                    console.print(f"[success]✓ Created skill '{path.parent.name}'[/success] -> [dim]{path}[/dim]\n")
                except (ValueError, OSError) as exc:
                    console.print(f"[error]{exc}[/error]\n")
                return True
            if sub in ("remove", "delete", "rm"):
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /skill remove <name>\n")
                    return True
                if remove_skill(parts[2]):
                    console.print(f"[success]✓ Removed skill '{parts[2]}'.[/success]\n")
                else:
                    console.print(f"[warning]No user skill matching '{parts[2]}'.[/warning]\n")
                return True
            console.print("[dim]Usage: /skill [list|show <name>|match <query>|replay <name> [--dry-run]|export <name> [path]|import <path> [--overwrite]|new <name> [description]|remove <name>][/dim]\n")
            return True

        elif cmd == "/learn":
            from zelyr.engine.skills_and_memory import distill_session_to_skill, should_suggest_learn

            turns = list(self.turn_transcripts[-8:])
            skill_arg = " ".join(parts[1:]).strip() if len(parts) > 1 else None
            if not skill_arg:
                skill_arg = getattr(self, "last_suggested_learn_slug", None) or (
                    should_suggest_learn(turns[-1]) if turns else None
                )
            try:
                result = distill_session_to_skill(
                    turns,
                    skill_name=skill_arg,
                    orchestrator=getattr(self, "_orchestrator", None),
                )
                self.last_suggested_learn_slug = None
                console.print(
                    f"[success]✓ Skill '{result['name']}' saved[/success] "
                    f"({result['steps']} steps, {result['source']}) -> [dim]{result['path']}[/dim]\n"
                    "[dim]The skill index was refreshed and is available on the next turn.[/dim]\n"
                )
            except Exception as exc:
                console.print(f"[warning]Could not distill the session:[/warning] {exc}\n")
            return True

        elif cmd == "/mcp":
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
                mcp_parts = shlex.split(cmd_text)
            except ValueError as exc:
                console.print(f"[warning]Invalid quoting in /mcp command: {exc}[/warning]\n")
                return True

            sub = mcp_parts[1].lower() if len(mcp_parts) > 1 else "list"
            if sub == "probe":
                target = mcp_parts[2] if len(mcp_parts) > 2 else None
                try:
                    results = probe_mcp_servers(self.config, target)
                except Exception as exc:
                    console.print(f"[error]MCP probe failed: {exc}[/error]\n")
                    return True
                console.print("\n[title]MCP Live Probe:[/title]")
                for result in results:
                    if result.get("ok"):
                        tools = ", ".join(result.get("tools") or []) or "(no tools)"
                        console.print(
                            f"  [success]✓[/success] [value]{result.get('name', '?')}[/value] "
                            f"[dim]proto={result.get('protocol_version')} "
                            f"stateless={'yes' if result.get('stateless') else 'no'}[/dim] "
                            f"tools={tools}"
                        )
                    else:
                        console.print(
                            f"  [error]✗[/error] [value]{result.get('name', '?')}[/value] "
                            f"[dim]{result.get('error') or 'probe failed'}[/dim]"
                        )
                console.print("[dim]Usage: /mcp probe \\[name][/dim]\n")
                return True
            if sub == "add":
                if len(mcp_parts) < 3:
                    console.print(
                        "[label]Usage:[/label] /mcp add <name> <command> \\[args...] "
                        "[dim]| /mcp add <git|fetch|filesystem>[/dim]\n"
                    )
                elif len(mcp_parts) == 3:
                    try:
                        name = add_mcp_preset(self.config, mcp_parts[2], workspace=Path.cwd())
                        console.print(
                            f"[success]✓ Added MCP preset '{name}'.[/success] "
                            "[dim]It starts on next launch.[/dim]\n"
                        )
                    except Exception as exc:
                        console.print(f"[warning]{exc}[/warning]\n")
                else:
                    server_name = mcp_parts[2]
                    command = mcp_parts[3]
                    extra_args = mcp_parts[4:]
                    try:
                        cfg_path = upsert_mcp_server(server_name, command, args=extra_args)
                        servers = get_mcp_servers(self.config)
                        servers[server_name] = {"command": command, "args": extra_args}
                        set_mcp_servers(self.config, servers)
                        console.print(
                            f"[success]✓ Saved MCP server '{server_name}'.[/success] "
                            f"[dim]-> {cfg_path}[/dim]\n"
                        )
                    except Exception as exc:
                        console.print(f"[warning]{exc}[/warning]\n")
            elif sub in ("remove", "rm", "delete"):
                if len(mcp_parts) < 3:
                    console.print("[label]Usage:[/label] /mcp remove <name>\n")
                else:
                    target = mcp_parts[2]
                    try:
                        removed_mem = remove_mcp_server(self.config, target, persist=False)
                        removed_disk = remove_mcp_server(target)
                    except Exception as exc:
                        console.print(f"[warning]{exc}[/warning]\n")
                    else:
                        if removed_mem or removed_disk:
                            console.print(f"[success]✓ Removed MCP server '{target}'.[/success]\n")
                        else:
                            console.print(f"[warning]No configured MCP server named '{target}'.[/warning]\n")
            else:
                servers = get_mcp_servers(self.config)
                table = Table(title="MCP Servers", box=rich.box.SIMPLE)
                table.add_column("Server", style="#a78bfa")
                table.add_column("Command", style="#d4d4dc")
                if not servers:
                    table.add_row("(none)", "")
                for name, spec in servers.items():
                    if isinstance(spec, dict):
                        command = " ".join([str(spec.get("command", "")), *[str(a) for a in spec.get("args", [])]])
                    else:
                        command = str(spec)
                    table.add_row(str(name), command)
                console.print(table)
                console.print(f"[dim]Presets: {', '.join(list_mcp_presets())}[/dim]")
                console.print(
                    "[dim]Usage: /mcp add <name> <command> \\[args...] | /mcp add <preset> | "
                    "/mcp remove <name> | /mcp probe \\[name][/dim]\n"
                )
            return True

        elif cmd == "/pty":
            from rich.markup import escape as _rich_escape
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
                if not sessions:
                    console.print("[dim]No active PTY sessions.[/dim]\n")
                else:
                    table = Table(title="Active PTY Sessions", box=rich.box.SIMPLE)
                    table.add_column("Session ID", style="#a78bfa")
                    table.add_column("Status", style="#9ece6a")
                    table.add_column("Size", style="#7dcfff")
                    table.add_column("Idle", style="#7982a9")
                    table.add_column("Command", style="#d4d4dc")
                    for sess in sessions:
                        status_lbl = "alive" if sess.get("alive") else f"exited({sess.get('exit_code')})"
                        alias = str(sess.get("name") or "").strip()
                        sid_col = (
                            f"{sess.get('session_id', '?')} {_rich_escape(f'[{alias}]')}"
                            if alias
                            else str(sess.get("session_id", "?"))
                        )
                        table.add_row(
                            sid_col,
                            status_lbl,
                            f"{sess.get('cols')}x{sess.get('rows')}",
                            f"{sess.get('idle_seconds', 0):.1f}s",
                            str(sess.get("command", "")),
                        )
                    console.print(table)
                console.print("[dim]Usage: /pty [list|open [--name <alias>] <command...>|send <session_id> <text|--key K|--keys K1,K2,...>|read <session_id>|resize <session_id> <cols> <rows>|log <session_id> [limit]|save <session_id> [path]|learn <session_id> [skill_name]|close <session_id|all>][/dim]\n")
                return True
            if sub == "learn":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /pty learn <session_id> [skill_name]\n")
                    return True
                skill_arg = parts[3] if len(parts) >= 4 else None
                try:
                    skill_path = mgr.distill_to_skill(parts[2], skill_name=skill_arg)
                except (PTYSessionError, ValueError, OSError) as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                slug = skill_path.parent.name
                console.print(
                    f"[success]✓ Distilled PTY session into skill '{slug}':[/success] {skill_path}\n"
                    f"[dim]Tip: schedule it anytime with /routine add {slug} \"<schedule>\"[/dim]\n"
                )
                return True
            if sub == "save":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /pty save <session_id> [path]\n")
                    return True
                out_arg = parts[3] if len(parts) >= 4 else None
                try:
                    saved_path = mgr.export_transcript(parts[2], output_path=out_arg)
                except (PTYSessionError, OSError) as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                console.print(f"[success]✓ Exported PTY transcript to:[/success] {saved_path}\n")
                return True
            if sub == "log":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /pty log <session_id> [limit]\n")
                    return True
                limit = 50
                if len(parts) >= 4:
                    try:
                        limit = max(1, int(parts[3]))
                    except ValueError:
                        console.print(f"[warning]Invalid limit {parts[3]!r}; expected an integer.[/warning]\n")
                        return True
                try:
                    entries = mgr.get_transcript(parts[2], limit=limit)
                except PTYSessionError as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                console.print(f"\n[title]PTY {parts[2]} Transcript[/title] [dim]({len(entries)} event(s))[/dim]")
                if not entries:
                    console.print("  [dim](no recorded events)[/dim]")
                else:
                    for ev in entries:
                        summary = ev.get("summary") or ""
                        summary_part = f" [dim]-> {summary}[/dim]" if summary else ""
                        console.print(
                            f"  [dim]{ev.get('timestamp', '')}[/dim] "
                            f"[value]{ev.get('event', '?'):<6}[/value] "
                            f"{ev.get('detail', '')}{summary_part}"
                        )
                console.print()
                return True
            if sub == "read":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /pty read <session_id>\n")
                    return True
                try:
                    snap = mgr.read_sync(parts[2])
                except PTYSessionError as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                cur = snap.get("cursor") or {}
                status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
                console.print(
                    f"\n[title]PTY {snap.get('session_id')}[/title] "
                    f"[dim]status={status_lbl} size={snap.get('cols')}x{snap.get('rows')} "
                    f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})[/dim]"
                )
                console.print(snap.get("screen_text") or "(empty screen)")
                console.print()
                return True
            if sub == "open":
                raw_cmd = extract_pty_subcommand_rest(cmd_text, "open")
                if not raw_cmd:
                    console.print("[label]Usage:[/label] /pty open [--name <alias>] <command...>\n")
                    return True
                try:
                    command_bin, command_args, session_name = parse_pty_open_command(raw_cmd)
                    snap = mgr.open_session_sync(command_bin, args=command_args, name=session_name)
                except (PTYSessionError, ValueError, OSError) as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                cur = snap.get("cursor") or {}
                status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
                raw_name = str(snap.get("name") or "").strip()
                alias_sfx = f" {_rich_escape(f'[{raw_name}]')}" if raw_name else ""
                console.print(
                    f"\n[success]✓ Opened PTY session '{snap.get('session_id')}'{alias_sfx}[/success] "
                    f"[dim]status={status_lbl} size={snap.get('cols')}x{snap.get('rows')} "
                    f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})[/dim]"
                )
                console.print(snap.get("screen_text") or "(empty screen)")
                console.print()
                return True
            if sub == "send":
                raw_send = extract_pty_subcommand_rest(cmd_text, "send")
                try:
                    session_id, send_text, send_keys = parse_pty_send_command(raw_send)
                    snap = mgr.send_sync(session_id, text=send_text, keys=send_keys)
                except (PTYSessionError, ValueError, OSError) as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                cur = snap.get("cursor") or {}
                status_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
                console.print(
                    f"\n[title]PTY {snap.get('session_id')}[/title] "
                    f"[dim]status={status_lbl} size={snap.get('cols')}x{snap.get('rows')} "
                    f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})[/dim]"
                )
                console.print(snap.get("screen_text") or "(empty screen)")
                console.print()
                return True
            if sub == "resize":
                if len(parts) < 5:
                    console.print("[label]Usage:[/label] /pty resize <session_id> <cols> <rows>\n")
                    return True
                try:
                    cols_val = int(parts[3])
                    rows_val = int(parts[4])
                except ValueError:
                    console.print("[warning]Invalid dimensions: cols and rows must be positive integers.[/warning]\n")
                    return True
                if cols_val <= 0 or rows_val <= 0:
                    console.print("[warning]Invalid dimensions: cols and rows must be positive integers.[/warning]\n")
                    return True
                try:
                    snap = mgr.resize_sync(parts[2], cols=cols_val, rows=rows_val)
                except PTYSessionError as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                    return True
                console.print(
                    f"[success]✓ Resized PTY session '{snap.get('session_id')}' "
                    f"to {snap.get('cols')}x{snap.get('rows')}.[/success]\n"
                )
                return True
            if sub == "close":
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /pty close <session_id|all>\n")
                    return True
                if parts[2].lower() == "all":
                    closed_count = mgr.close_all()
                    console.print(f"[success]✓ Closed {closed_count} PTY session(s).[/success]\n")
                    return True
                try:
                    res = mgr.close(parts[2])
                    console.print(f"[success]✓ Closed PTY session '{res.get('session_id')}'.[/success]\n")
                except PTYSessionError as exc:
                    console.print(f"[warning]{exc}[/warning]\n")
                return True
            console.print("[dim]Usage: /pty [list|open [--name <alias>] <command...>|send <session_id> <text|--key K|--keys K1,K2,...>|read <session_id>|resize <session_id> <cols> <rows>|log <session_id> [limit]|save <session_id> [path]|learn <session_id> [skill_name]|close <session_id|all>][/dim]\n")
            return True

        elif cmd in ("/conversations", "/sessions"):
            conversations = get_all_sessions()
            if not conversations:
                console.print("[dim]No saved conversations yet.[/dim]\n")
                return True
            table = Table(title="Saved Conversations", box=rich.box.SIMPLE)
            table.add_column("  ", style="#a78bfa")
            table.add_column("Title", style="#e6e6f0")
            table.add_column("Session", style="#7dcfff")
            table.add_column("Msgs", justify="right")
            table.add_column("Updated", style="dim")
            table.add_column("Project", style="#9a9ab2")
            for item in conversations:
                sid = str(item.get("id") or "")
                project = ""
                if item.get("project_state"):
                    try:
                        from zelyr.engine.task_progress import TaskProgressTracker

                        tracker = TaskProgressTracker.from_dict(json.loads(item["project_state"]))
                        project = tracker.progress_line() if tracker.get_milestones() else ""
                    except Exception:
                        project = ""
                marker = "▶" if sid == self.session_id else " "
                table.add_row(
                    marker,
                    str(item.get("title") or "New Conversation")[:42],
                    sid[:16],
                    str(item.get("message_count") or 0),
                    str(item.get("updated_at") or item.get("created_at") or "")[:19],
                    project[:32],
                )
            console.print(table)
            console.print("[dim]Use /switch <id_or_title>, /rename <title>, /new, or /delete <id_or_title>.[/dim]\n")
            return True

        elif cmd == "/new":
            self._save_project_state()
            title = " ".join(parts[1:]).strip() or "New Conversation"
            self.session_id = self.session_mgr.create_session(
                title=title,
                model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
            )
            create_session(self.session_id, title=title)
            console.print(f"[success]✓ Started new conversation '{title}' ({self.session_id[:8]}).[/success]\n")
            return True

        elif cmd in ("/save", "/rename"):
            title = " ".join(parts[1:]).strip()
            self._save_project_state()
            if title:
                update_session_title(self.session_id, title)
                try:
                    self.session_mgr.rename_session(self.session_id, title)
                except Exception:
                    pass
                console.print(f"[success]✓ Saved conversation as '{title}'.[/success]\n")
            else:
                console.print(f"[success]✓ Saved conversation '{self.session_id[:8]}'.[/success]\n")
            return True

        elif cmd in ("/switch", "/resume") and len(parts) > 1:
            target = self._resolve_conversation(" ".join(parts[1:]).strip())
            if target is None:
                console.print("[dim]No matching conversation found.[/dim]\n")
                return True
            if not self._switch_conversation(str(target.get("id"))):
                console.print("[dim]Could not load that conversation.[/dim]\n")
                return True
            console.print(
                f"[success]✓ Switched to '{target.get('title')}' ({self.session_id[:8]}).[/success]\n"
            )
            return self.handle_command("/resume")

        elif cmd == "/delete":
            if len(parts) < 2:
                console.print("[label]Usage:[/label] /delete <id_or_title>\n")
                return True
            target = self._resolve_conversation(" ".join(parts[1:]).strip())
            if target is None:
                console.print("[dim]No matching conversation found.[/dim]\n")
                return True
            target_id = str(target.get("id"))
            delete_session(target_id)
            try:
                self.session_mgr.delete_session(target_id)
            except Exception:
                pass
            if target_id == self.session_id:
                self.session_id = self.session_mgr.create_session(
                    title="New Conversation",
                    model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
                )
                create_session(self.session_id, title="New Conversation")
            console.print(f"[success]✓ Deleted '{target.get('title')}'.[/success]\n")
            return True

        elif cmd == "/session":
            if len(parts) > 1 and parts[1].lower() in ("new", "--new"):
                self.session_id = self.session_mgr.create_session(
                    title="CLI Session",
                    model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
                )
                create_session(self.session_id, title=self.session_id)
                console.print(f"[success]✓ Started new session '{self.session_id}'.[/success]\n")
                return True
            elif len(parts) > 1:
                target_id = " ".join(parts[1:]).strip()
                if not self.session_mgr.get_session(target_id):
                    self.session_mgr.create_session(
                        target_id,
                        title=target_id,
                        model_name=getattr(self.config, "ollama_model", "qwen2.5-coder:7b"),
                    )
                self.session_id = target_id
                create_session(self.session_id, title=self.session_id)
                console.print(f"[success]✓ Switched to session '{self.session_id}'.[/success]\n")
                return True
            else:
                sess = self.session_mgr.get_session(self.session_id)
                messages = self.session_mgr.get_messages(self.session_id)
                tokens = self.session_mgr.count_tokens(messages)
                created_at = sess.get("created_at") if sess else time.time()
                import datetime

                created_str = (
                    datetime.datetime.fromtimestamp(created_at).strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(created_at, (int, float))
                    else str(created_at)
                )

                panel_text = (
                    f"[label]Session ID:[/label] [session]{self.session_id}[/session]\n"
                    f"[label]Title:[/label] [value]{sess.get('title', 'CLI Session') if sess else 'CLI Session'}[/value]\n"
                    f"[label]Active Model:[/label] [value]{getattr(self.config, 'ollama_model', 'qwen2.5-coder:7b')}[/value]\n"
                    f"[label]Message Count:[/label] [value]{len(messages)}[/value] turns\n"
                    f"[label]Estimated Tokens:[/label] [value]{tokens}[/value]\n"
                    f"[label]Created At:[/label] [dim]{created_str}[/dim]"
                )
                console.print()
                console.print(Panel(
                    panel_text,
                    title="[title]Active Session Information[/title]",
                    border_style="#bb9af7",
                    padding=(1, 2),
                ))
                console.print()
                return True

        elif cmd == "/progress":
            ledger_obj = getattr(getattr(self, "_orchestrator", None), "current_ledger", None)
            tracker_obj = (
                ledger_obj.get_task_progress()
                if ledger_obj is not None and hasattr(ledger_obj, "get_task_progress")
                else None
            )
            if tracker_obj is None or not tracker_obj.get_milestones():
                console.print("[dim]No multi-step task progress recorded yet.[/dim]\n")
                return True
            console.print(f"\n[title]{tracker_obj.progress_line()}[/title]")
            console.print(tracker_obj.format_prompt_block() + "\n")
            return True

        elif cmd == "/resume":
            messages = self.session_mgr.get_messages(self.session_id)
            if not messages:
                messages = get_session_messages(self.session_id)
            if not messages:
                console.print(f"[dim]No message history found for session '{self.session_id}'.[/dim]\n")
                return True

            console.print(f"\n[title]Resumed session {self.session_id[:8]} ({len(messages)} messages):[/title]")
            for m in messages:
                role = m.get("role")
                content = m.get("content", "")
                if role == "user":
                    console.print(f"\n[prompt.glyph]❯[/] [user.input]{content}[/]")
                elif role == "assistant":
                    console.print(f"\n[#7aa2f7]◈ Zelyr:[/]\n{content}")
            ledger_obj = getattr(getattr(self, "_orchestrator", None), "current_ledger", None)
            if ledger_obj is not None and hasattr(ledger_obj, "get_task_progress"):
                tracker_obj = ledger_obj.get_task_progress()
                if tracker_obj is not None and tracker_obj.get_milestones():
                    console.print(f"\n[title]Task progress:[/title] [value]{tracker_obj.progress_line()}[/value]")
                    console.print(tracker_obj.format_prompt_block() + "\n")
            console.print()
            return True

        elif cmd == "/settings":
            cfg = get_config()

            body = (
                f"[label]Keybindings:[/label] [value]{'Vim' if getattr(cfg, 'vim_mode', False) else 'Standard'}[/value]\n"
                f"[label]Policy:[/label] [value]{getattr(cfg, 'execution_policy_mode', 'conservative') or 'conservative'}[/value]\n"
                f"[label]Thinking:[/label] [value]{'on' if getattr(cfg, 'show_thinking', True) else 'off'}[/value]\n"
                f"[label]Context:[/label] [value]{format_num_ctx(cfg.get_effective_num_ctx())}[/value]\n"
                f"[label]Provider:[/label] [value]{getattr(cfg, 'provider', 'ollama')}[/value]\n"
                f"[label]Model:[/label] [value]{getattr(cfg, 'ollama_model', 'unknown')}[/value]\n"
                f"[label]Ollama:[/label] [value]{cfg.get_effective_ollama_base_url()}[/value]\n"
                f"[label]Copy Mode:[/label] [value]{copy_mode_label(getattr(cfg, 'copy_mode', COPY_MODE_RESPONSE))}[/value]\n"
                "\n[dim]Use /vim, /provider, /key, /ollama, /context, /model, /copymode to change settings live.[/dim]"
            )
            console.print(Panel(body, title="[title]Settings[/title]", border_style="#a78bfa"))
            return True

        elif cmd == "/copymode":
            cfg = get_config()
            if len(parts) > 1:
                cfg.copy_mode = normalize_copy_mode(parts[1])
            cfg.save()
            console.print(
                f"[success]✓ Copy Mode: {copy_mode_label(cfg.copy_mode)}[/success] "
                "[dim](/copymode response|all)[/dim]\n"
            )
            return True

        elif cmd == "/copy":
            tokens = parts[1:]
            override: Optional[str] = None
            index: Optional[int] = None
            for token in tokens:
                low = token.lower()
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
            mode = override or normalize_copy_mode(getattr(self.config, "copy_mode", COPY_MODE_RESPONSE))
            turn = None
            if self.turn_transcripts:
                if index is not None and index <= len(self.turn_transcripts):
                    turn = self.turn_transcripts[-index]
                elif index is None:
                    turn = self.turn_transcripts[-1]
            payload = format_turn_transcript(turn, mode) if turn else ""
            if not payload.strip():
                console.print("[dim]No response to copy.[/dim]\n")
                return True
            method = copy_text_to_clipboard(payload)
            label = "full turn (incl. tools)" if mode == COPY_MODE_ALL else "response"
            console.print(f"[success]✓ Copied {label} to clipboard (via {method}).[/success]\n")
            return True

        elif cmd == "/vim":
            cfg = get_config()
            if len(parts) > 1:
                cfg.vim_mode = parts[1].lower() in {"on", "true", "1", "enable", "enabled"}
            else:
                cfg.vim_mode = not bool(getattr(cfg, "vim_mode", False))
            cfg.save()
            console.print(
                f"[success]✓ Alt+HJKL navigation {'on' if cfg.vim_mode else 'off'}.[/success]\n"
            )
            return True

        elif cmd in ("/ollama", "/host"):
            import httpx

            if len(parts) > 1:
                target = normalize_ollama_url(" ".join(parts[1:]))
                try:
                    with httpx.Client(timeout=3.0) as client:
                        resp = client.get(f"{target}/api/tags")
                    if resp.status_code != 200:
                        console.print(f"[error]✗ {target} returned HTTP {resp.status_code}.[/error]\n")
                        return True
                    models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
                except Exception as exc:
                    console.print(f"[error]✗ Could not reach {target}: {exc}[/error]\n")
                    return True
                self.config.ollama_base_url = target
                self.config.save()
                try:
                    self.orchestrator.ollama_base_url = target
                except Exception:
                    pass
                console.print(
                    f"[success]✓ Ollama host set to {target}[/success] "
                    f"[dim]({len(models)} models)[/dim]\n"
                )
                return True
            current = self.config.get_effective_ollama_base_url()
            try:
                import httpx

                with httpx.Client(timeout=3.0) as client:
                    resp = client.get(f"{current}/api/tags")
                models = [m.get("name") for m in resp.json().get("models", [])] if resp.status_code == 200 else []
                status = "ready" if resp.status_code == 200 else f"HTTP {resp.status_code}"
            except Exception:
                models = []
                status = "unreachable"
            console.print(
                f"[label]Ollama host:[/label] [value]{current}[/value]  "
                f"[label]status:[/label] {status}  [label]models:[/label] {len(models)}\n"
            )
            return True

        elif cmd == "/preset":
            args = parts[1:]
            action = args[0].lower() if args else "list"

            def _describe_preset(entry: Dict[str, Any]) -> str:
                return (
                    f"{entry.get('provider', 'ollama')} / {entry.get('model', '')} · "
                    f"{format_num_ctx_short(entry.get('ollama_num_ctx'))} @ "
                    f"{entry.get('ollama_base_url', '')}"
                )

            if not args or action in ("list", "ls"):
                presets = self.config.model_presets or {}
                active = getattr(self.config, "active_preset", "") or ""
                table = Table(
                    title="Model & Context Presets",
                    box=rich.box.SIMPLE,
                    show_header=True,
                    header_style="bold #7aa2f7",
                )
                table.add_column("", justify="center", width=2)
                table.add_column("Name", style="bold #e0af68")
                table.add_column("Provider", style="#7dcfff")
                table.add_column("Model", style="#c0caf5")
                table.add_column("Context", justify="right", style="#bb9af7")
                table.add_column("Endpoint", style="#9ece6a")
                for name in sorted(presets):
                    entry = presets[name] or {}
                    table.add_row(
                        "*" if name == active else "",
                        name,
                        str(entry.get("provider", "ollama")),
                        str(entry.get("model", "")),
                        format_num_ctx_short(entry.get("ollama_num_ctx")),
                        str(entry.get("ollama_base_url", "")),
                    )
                console.print()
                console.print(table)
                console.print(
                    "[dim]/preset save <name> · /preset use <name> · "
                    "/preset remove <name>[/dim]\n"
                )
                return True

            if action == "save":
                if len(args) < 2:
                    console.print("[label]Usage:[/label] /preset save <name>\n")
                    return True
                try:
                    saved = self.config.save_model_preset(args[1])
                except ValueError as exc:
                    console.print(f"[error]{exc}[/error]\n")
                    return True
                console.print(
                    f"[success]✓ Saved preset '{normalize_model_preset_name(args[1])}'[/success] "
                    f"[dim]({_describe_preset(saved)})[/dim]\n"
                )
                return True

            if action in ("remove", "delete", "rm"):
                if len(args) < 2:
                    console.print("[label]Usage:[/label] /preset remove <name>\n")
                    return True
                try:
                    self.config.delete_model_preset(args[1])
                except (KeyError, ValueError) as exc:
                    detail = exc.args[0] if exc.args else str(exc)
                    console.print(f"[error]{detail}[/error]\n")
                    return True
                console.print(
                    f"[success]✓ Removed preset '{normalize_model_preset_name(args[1])}'.[/success]\n"
                )
                return True

            # ``/preset use <name>`` and bare ``/preset <name>`` both switch.
            if action in ("use", "switch"):
                if len(args) < 2:
                    console.print("[label]Usage:[/label] /preset use <name>\n")
                    return True
                name = args[1]
            else:
                name = args[0]
            try:
                applied = self.config.apply_model_preset(name)
            except (KeyError, ValueError) as exc:
                detail = exc.args[0] if exc.args else str(exc)
                console.print(f"[error]{detail}[/error]\n")
                return True
            sync_orchestrator_to_config(getattr(self, "_orchestrator", None), self.config)
            try:
                self.session_mgr.update_model_name(self.session_id, applied["model"])
            except Exception:
                pass
            console.print(
                f"[success]✓ Active preset '{normalize_model_preset_name(name)}'[/success] "
                f"[dim]({_describe_preset(applied)})[/dim]\n"
            )
            return True

        elif cmd == "/provider":
            if len(parts) > 1:
                provider = parts[1].lower()
                if provider not in {"ollama", "openrouter", "openai", "anthropic", "custom"}:
                    console.print("[error]Use ollama|openrouter|openai|anthropic|custom.[/error]\n")
                    return True
                self.config.provider = provider
                if len(parts) > 2:
                    self.config.provider_base_url = " ".join(parts[2:]).strip()
                self.config.save()
                console.print(f"[success]✓ Provider set to {provider}.[/success]\n")
            else:
                key = (self.config.api_keys or {}).get(getattr(self.config, "provider", "ollama"), "")
                console.print(
                    f"[label]Provider:[/label] [value]{getattr(self.config, 'provider', 'ollama')}[/value]  "
                    f"[label]base:[/label] {self.config.provider_base_url or '(default)'}  "
                    f"[label]key:[/label] {mask_secret(key)}\n"
                )
            return True

        elif cmd == "/key":
            if len(parts) < 3:
                console.print("[label]Usage:[/label] /key <provider> <api_key>\n")
                return True
            provider = parts[1].lower()
            key = " ".join(parts[2:]).strip()
            self.config.api_keys[provider] = key
            env_map = {
                "openrouter": "OPENROUTER_API_KEY",
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
                "custom": "ZELYR_CUSTOM_API_KEY",
            }
            if provider in env_map:
                os.environ[env_map[provider]] = key
            self.config.save()
            console.print(f"[success]✓ {provider} key saved:[/success] [dim]{mask_secret(key)}[/dim]\n")
            return True

        elif cmd == "/model":
            if len(parts) > 1:
                target_model = parts[1].strip()
                self.config.ollama_model = target_model
                self.config.save()
                self.session_mgr.update_model_name(self.session_id, target_model)
                console.print(f"[success]✓ Switched model to: {target_model}[/success]\n")
                return True

            import httpx
            try:
                base_url = getattr(self.config, "ollama_base_url", "http://127.0.0.1:11434").rstrip("/")
                with httpx.Client(timeout=3.0) as client:
                    resp = client.get(f"{base_url}/api/tags")
                    if resp.status_code == 200:
                        models = [m["name"] for m in resp.json().get("models", [])]
                        if not models:
                            console.print("[error]No models found in Ollama.[/error]\n")
                            return True
                        selected = select_model_interactive(models, self.config.ollama_model)
                        if selected:
                            self.config.ollama_model = selected
                            self.config.save()
                            self.session_mgr.update_model_name(self.session_id, selected)
                            console.print(f"[success]✓ Switched model to: {selected}[/success]\n")
                        else:
                            console.print("[dim]Model selection cancelled.[/dim]\n")
                        return True
            except Exception as e:
                console.print(f"[error]Could not connect to Ollama: {e}[/error]\n")
                return True

        elif cmd == "/tools":
            subcmd = parts[1].lower().strip() if len(parts) > 1 else "list"
            if subcmd in ("remove", "delete"):
                if len(parts) < 3:
                    console.print("[error]Usage: /tools remove <tool_name>[/error]\n")
                    return True
                target_name = parts[2].strip()
                from zelyr.tools.tool_manager import ToolManager
                res = ToolManager.delete_tool(target_name)
                if res.success:
                    console.print(f"[success]✓ Successfully removed dynamic tool '{target_name}'.[/success]\n")
                else:
                    console.print(f"[error]Failed to remove tool '{target_name}': {res.error}[/error]\n")
                return True
            else:
                from zelyr.tool_registry import ToolRegistry
                from zelyr.tools.tool_manager import ToolManager

                registry = ToolRegistry()
                builtins = registry.get_builtin_tools()
                dynamic_tools = ToolManager.list_tools()

                table = Table(
                    title="Active Zelyr Tools",
                    box=rich.box.ROUNDED,
                    show_header=True,
                    header_style="bold #7aa2f7",
                )
                table.add_column("Tool Name", style="bold #e0af68")
                table.add_column("Source", justify="center", style="#7dcfff")
                table.add_column("Ring", justify="center", style="#bb9af7")
                table.add_column("Description", style="#c0caf5")

                for bname, defn in sorted(builtins.items()):
                    table.add_row(bname, "Built-in", "0" if bname != "echo" else "1", defn.description[:75])
                for t in dynamic_tools:
                    table.add_row(t["name"], f"Dynamic (Tier {t['tier']})", str(t["ring"]), (t["description"] or "-")[:75])

                console.print()
                console.print(table)
                console.print(f"[dim]Total: {len(builtins) + len(dynamic_tools)} active tools. Use /tools remove <name> to delete dynamic plugins.[/dim]\n")
                return True

        elif cmd == "/routine":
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
                skill_routines = store.list_routines(include_disabled=True)
                legacy_routines: List[Dict[str, Any]] = []
                if not skill_routines:
                    try:
                        from zelyr.core.routine import RoutineDatabase

                        legacy_routines = RoutineDatabase().sync_list_routines(include_disabled=True)
                    except Exception:
                        legacy_routines = []

                if skill_routines:
                    import datetime

                    table = Table(
                        title="Scheduled SKILL.md Routines",
                        box=rich.box.SIMPLE,
                        show_header=True,
                        header_style="bold #7aa2f7",
                    )
                    table.add_column("ID", style="#7dcfff")
                    table.add_column("State", justify="center")
                    table.add_column("Skill", style="bold #e0af68")
                    table.add_column("Schedule", style="#bb9af7")
                    table.add_column("Last Status", style="#9ece6a")
                    table.add_column("Last Run / Summary", style="#c0caf5")
                    for r in skill_routines:
                        state_badge = "[green]active[/green]" if r.enabled else "[dim yellow]paused[/dim yellow]"
                        last_st = r.last_status or "never"
                        ran_str = (
                            datetime.datetime.fromtimestamp(r.last_run_at).strftime("%Y-%m-%d %H:%M:%S")
                            if r.last_run_at is not None
                            else "never"
                        )
                        detail = f"{ran_str} — {r.last_summary}" if r.last_summary else ran_str
                        table.add_row(r.id, state_badge, r.skill_name, r.schedule, last_st, detail)
                    console.print()
                    console.print(table)
                    console.print(
                        "[dim]Usage: /routine add <skill_name> <schedule> · /routine run <id_or_skill> · /routine history [id_or_skill|clear] [limit] · /routine remove <id_or_skill>[/dim]\n"
                    )
                elif legacy_routines:
                    import datetime

                    table = Table(
                        title="Scheduled Autonomous Routines",
                        box=rich.box.ROUNDED,
                        show_header=True,
                        header_style="bold #7aa2f7",
                    )
                    table.add_column("ID", style="#7dcfff")
                    table.add_column("Name", style="bold #e0af68")
                    table.add_column("Schedule", style="#bb9af7")
                    table.add_column("Status", justify="center")
                    table.add_column("Next Run", style="#9ece6a")
                    table.add_column("Action", style="#c0caf5")
                    for lr in legacy_routines:
                        status_str = "[green]ENABLED[/green]" if lr.get("enabled", 1) else "[dim red]DISABLED[/dim red]"
                        next_run = lr.get("next_run_at")
                        next_run_str = (
                            datetime.datetime.fromtimestamp(next_run).strftime("%Y-%m-%d %H:%M:%S")
                            if isinstance(next_run, (int, float))
                            else str(next_run or "Pending")
                        )
                        table.add_row(
                            str(lr.get("id", "")),
                            str(lr.get("name", "")),
                            f"{lr.get('schedule_type')}: {lr.get('schedule_expr')}",
                            status_str,
                            next_run_str,
                            str(lr.get("action_type", "")),
                        )
                    console.print()
                    console.print(table)
                else:
                    console.print(
                        "[dim]No scheduled routines configured. "
                        "Use /routine add <skill_name> <schedule> to schedule a SKILL.md playbook.[/dim]\n"
                    )
            elif sub == "add":
                if len(parts) < 4:
                    console.print("[label]Usage:[/label] /routine add <skill_name> <schedule>\n")
                else:
                    skill_name = parts[2].strip()
                    schedule_str = " ".join(parts[3:]).strip()
                    try:
                        created = store.add_routine(skill_name, schedule_str)
                        console.print(
                            f"[success]✓ Scheduled routine '{created.id}'[/success] -> "
                            f"skill=[value]{created.skill_name}[/value] · schedule=[value]{created.schedule}[/value]\n"
                        )
                    except Exception as exc:
                        console.print(f"[error]{exc}[/error]\n")
            elif sub in ("remove", "delete", "rm"):
                if len(parts) < 3:
                    console.print("[label]Usage:[/label] /routine remove <id_or_skill>\n")
                else:
                    target_id = " ".join(parts[2:]).strip()
                    if store.remove_routine(target_id):
                        console.print(f"[success]✓ Removed routine '{target_id}'.[/success]\n")
                    else:
                        console.print(f"[error]No routine matching '{target_id}'.[/error]\n")
            elif sub in ("pause", "resume"):
                if len(parts) < 3:
                    console.print(f"[label]Usage:[/label] /routine {sub} <id_or_skill>\n")
                else:
                    target_id = " ".join(parts[2:]).strip()
                    updated = store.set_enabled(target_id, enabled=(sub == "resume"))
                    if updated is None:
                        console.print(f"[error]No routine matching '{target_id}'.[/error]\n")
                    else:
                        state_lbl = "active" if updated.enabled else "paused"
                        console.print(
                            f"[success]✓ Routine '{updated.skill_name}' ({updated.id}) is now {state_lbl}.[/success]\n"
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
                    console.print("[label]Usage:[/label] /routine run <id_or_skill> [--dry-run]\n")
                else:
                    runner = SkillRoutineRunner(orchestrator=getattr(self, "_orchestrator", None))

                    def _run_sync(coro: Any) -> Any:
                        import concurrent.futures

                        try:
                            active_loop = asyncio.get_running_loop()
                        except RuntimeError:
                            active_loop = None
                        if active_loop is not None and active_loop.is_running():
                            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                                return pool.submit(asyncio.run, coro).result()
                        return asyncio.run(coro)

                    try:
                        res = _run_sync(runner.run_routine(target_id, dry_run=dry_flag))
                        rtn = res["routine"]
                        badge = "[success]✓[/success]" if res["status"] in ("success", "dry_run") else "[error]✗[/error]"
                        console.print(
                            f"{badge} Routine [value]{rtn['skill_name']}[/value] ({rtn['id']}) "
                            f"\\[{res['status']}]: {res['summary']}\n"
                        )
                    except Exception as exc:
                        console.print(f"[error]{exc}[/error]\n")
            elif sub == "history":
                import datetime

                if len(parts) >= 3 and parts[2].lower() == "clear":
                    cleared = clear_routine_history()
                    console.print(f"[success]✓ Cleared {cleared} routine history entry(ies).[/success]\n")
                    return True
                routine_filter, limit_n = parse_routine_history_args(parts[2:])
                entries = read_routine_history(routine_filter=routine_filter, limit=limit_n)
                if not entries:
                    console.print("[dim]No routine execution history recorded.[/dim]\n")
                else:
                    table = Table(
                        title="Routine Execution History",
                        box=rich.box.SIMPLE,
                        show_header=True,
                        header_style="bold #7aa2f7",
                    )
                    table.add_column("Timestamp", style="#7dcfff")
                    table.add_column("Skill", style="bold #e0af68")
                    table.add_column("Routine ID", style="#bb9af7")
                    table.add_column("Status", style="#9ece6a")
                    table.add_column("Summary", style="#c0caf5")
                    for entry in entries:
                        ts_val = entry.get("timestamp")
                        ts_str = (
                            datetime.datetime.fromtimestamp(float(ts_val)).strftime("%Y-%m-%d %H:%M:%S")
                            if isinstance(ts_val, (int, float))
                            else "-"
                        )
                        st_raw = str(entry.get("status") or "unknown")
                        mode_tag = "\\[cached]" if str(entry.get("execution_mode") or "").lower() == "cached_trajectory" else "\\[llm]"
                        st_lbl = f"{st_raw} (dry-run) {mode_tag}" if entry.get("dry_run") else f"{st_raw} {mode_tag}"
                        table.add_row(
                            ts_str,
                            str(entry.get("skill_name") or "-"),
                            str(entry.get("routine_id") or "-"),
                            st_lbl,
                            str(entry.get("summary") or ""),
                        )
                    console.print()
                    console.print(table)
                    console.print()
            else:
                console.print(
                    "[label]Usage:[/label] /routine [list|add <skill_name> <schedule>|run <id_or_skill> [--dry-run]|pause <id_or_skill>|resume <id_or_skill>|history [id_or_skill] [limit]|remove <id_or_skill>]\n"
                )
            return True

        elif cmd == "/soul":
            from zelyr.config import get_config_dir
            from zelyr.engine.skills_and_memory import (
                SOUL_FILENAME,
                init_soul_file,
                load_agent_soul,
            )

            subcmd = parts[1].lower().strip() if len(parts) > 1 else "show"
            soul_file = Path(get_config_dir()).expanduser() / SOUL_FILENAME
            try:
                if subcmd == "init":
                    init_soul_file()
                    console.print(f"[success]✓[/success] Initialized SOUL.md at {soul_file} (0o600)\n")
                elif subcmd in ("edit-path", "path"):
                    console.print(f"{soul_file}\n")
                else:
                    content = load_agent_soul()
                    if content:
                        console.print(content + "\n")
                    else:
                        console.print("[dim]No SOUL.md configured. Run /soul init to create one.[/dim]\n")
            except Exception as exc:
                console.print(f"[error]Soul command failed: {exc}[/error]\n")
            return True

        elif cmd == "/heartbeat":
            from zelyr.config import get_config_dir
            from zelyr.engine.skills_and_memory import (
                HEARTBEAT_FILENAME,
                init_heartbeat_file,
                parse_heartbeat_checks,
                run_heartbeat_check,
            )

            subcmd = parts[1].lower().strip() if len(parts) > 1 else "status"
            hb_file = Path(get_config_dir()).expanduser() / HEARTBEAT_FILENAME
            try:
                if subcmd == "init":
                    init_heartbeat_file()
                    console.print(f"[success]✓[/success] Initialized HEARTBEAT.md at {hb_file} (0o600)\n")
                elif subcmd == "run":
                    result = run_heartbeat_check()
                    if not result.get("available"):
                        console.print("[dim]No HEARTBEAT.md configured; run /heartbeat init.[/dim]\n")
                    elif result.get("ok"):
                        console.print("HEARTBEAT_OK\n")
                    else:
                        console.print(f"[warning]Heartbeat alert: {result.get('alerts', 0)} anomaly(ies)[/warning]")
                        for check in result.get("checks", []):
                            if not check.get("ok"):
                                console.print(f"  ⚠ {check.get('check')}: {check.get('detail')}")
                        console.print()
                else:
                    checks = parse_heartbeat_checks(hb_file.read_text(encoding="utf-8")) if hb_file.is_file() else []
                    console.print(f"[label]HEARTBEAT.md:[/label] {hb_file} ({len(checks)} check(s))")
                    for check in checks:
                        console.print(f"  - {check}")
                    console.print()
            except Exception as exc:
                console.print(f"[error]Heartbeat command failed: {exc}[/error]\n")
            return True

        elif cmd == "/fix":
            issue = " ".join(parts[1:]).strip()
            if not issue:
                console.print("[label]Usage:[/label] /fix <issue>\n")
                return True
            from zelyr.tools.run_tests import run_self_repair_loop

            try:
                result = asyncio.run(asyncio.to_thread(run_self_repair_loop, issue))
                if result.get("ok"):
                    console.print(
                        f"[success]✓[/success] Repaired after "
                        f"{len(result.get('attempts') or [])} attempt(s).\n"
                    )
                else:
                    console.print(f"[error]Fix:[/error] {result.get('error')}\n")
            except Exception as exc:
                console.print(f"[error]Fix failed:[/error] {exc}\n")
            return True

        elif cmd == "/init":
            from zelyr.engine.briefing import bootstrap_workstation

            try:
                report = bootstrap_workstation(
                    force=(len(parts) > 1 and parts[1].lower() == "force")
                )
                console.print(
                    f"[success]✓[/success] Initialized -> {report['config_dir']} "
                    f"({len(report['created'])} created, {len(report['existing'])} existing)\n"
                )
            except Exception as exc:
                console.print(f"[error]Init failed:[/error] {exc}\n")
            return True

        elif cmd == "/briefing":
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
            console.print(text)
            console.print()
            return True

        elif cmd == "/goal":
            from zelyr.engine import goals

            sub = parts[1].lower().strip() if len(parts) > 1 else "list"
            if sub in ("list", "ls"):
                items = goals.list_goals()
                if not items:
                    console.print("[dim]No goals configured. Use /goal add <title>.[/dim]\n")
                else:
                    for goal in items:
                        console.print(
                            f"  {goal.get('id')} [{goal.get('status')}] {goal.get('title')}"
                        )
                    console.print()
            elif sub == "add":
                title = " ".join(parts[2:]).strip()
                if not title:
                    console.print("[label]Usage:[/label] /goal add <title>\n")
                else:
                    created = goals.create_goal(title)
                    console.print(f"[success]✓[/success] Created {created['goal']['id']}: {title}\n")
            elif sub == "step":
                goal_id = parts[2] if len(parts) > 2 else ""
                if not goal_id:
                    console.print("[label]Usage:[/label] /goal step <goal_id>\n")
                else:
                    result = goals.advance_goal(goal_id)
                    if result.get("ok"):
                        console.print(f"[success]✓[/success] {goal_id} -> {(result.get('goal') or {}).get('status')}\n")
                    else:
                        console.print(f"[error]Goal:[/error] {result.get('error')}\n")
            else:
                console.print("[label]Usage:[/label] /goal [list|add <title>|step <id>]\n")
            return True

        elif cmd == "/distill":
            from zelyr.engine.skills_and_memory import distill_memory_from_messages

            messages = []
            try:
                from zelyr.db.memory import get_session_messages

                messages = get_session_messages(self.session_id)
            except Exception:
                messages = []
            result = distill_memory_from_messages(messages)
            console.print(
                f"[label]Distill:[/label] {result.get('added_count', 0)} added, "
                f"{result.get('duplicate_count', 0)} duplicate(s), "
                f"{len(result.get('skipped') or [])} skipped"
            )
            for fact in result.get("added") or []:
                console.print(f"  [success]+[/success] {fact}")
            console.print()
            return True

        elif cmd in ("/approvals", "/approve", "/deny"):
            from zelyr.engine.approvals import list_pending_approvals, resolve_approval

            if cmd == "/approvals":
                tickets = list_pending_approvals()
                if not tickets:
                    console.print("[dim]No pending approvals.[/dim]\n")
                else:
                    for ticket in tickets:
                        console.print(
                            f"  {ticket.get('id')}  {ticket.get('tool')}  {ticket.get('reason')}"
                        )
                    console.print()
            else:
                approval_id = parts[1] if len(parts) > 1 else ""
                if not approval_id:
                    console.print(f"[label]Usage:[/label] {cmd} <apr_id>\n")
                else:
                    result = resolve_approval(approval_id, approved=(cmd == "/approve"))
                    if result.get("ok"):
                        console.print(f"[success]✓[/success] {approval_id} -> {result.get('status')}\n")
                    else:
                        console.print(f"[error]Approval:[/error] {result.get('error')}\n")
            return True

        elif cmd == "/flow":
            import asyncio as _asyncio

            from zelyr.engine.workflows import WorkflowStore, run_workflow

            sub = parts[1].lower().strip() if len(parts) > 1 else "list"
            store = WorkflowStore()
            if sub == "graph":
                from zelyr.engine.workflows import render_workflow_graph

                graph_name = parts[2] if len(parts) > 2 else ""
                if not graph_name:
                    console.print("[label]Usage:[/label] /flow graph <name> [--mermaid]\n")
                else:
                    try:
                        graph = render_workflow_graph(
                            store.load(graph_name),
                            mermaid="--mermaid" in parts[3:],
                        )
                        console.print(graph)
                        console.print()
                    except Exception as exc:
                        console.print(f"[error]Graph failed:[/error] {exc}\n")
            elif sub == "templates":
                from zelyr.engine.workflows import list_workflow_templates

                templates = list_workflow_templates()
                for template in templates:
                    console.print(
                        f"  {template.get('name')} [{template.get('trigger')}] "
                        f"{template.get('description')}"
                    )
                console.print()
            elif sub == "install":
                from zelyr.engine.workflows import install_workflow_template

                template_name = parts[2] if len(parts) > 2 else ""
                custom_name = parts[4] if len(parts) > 4 and parts[3] == "--as" else None
                if not template_name:
                    console.print("[label]Usage:[/label] /flow install <template> [--as NEW_NAME]\n")
                else:
                    try:
                        installed = install_workflow_template(
                            template_name, custom_name=custom_name
                        )
                        console.print(
                            f"[success]✓[/success] {installed.get('name')} -> "
                            f"{installed.get('path')}\n"
                        )
                    except Exception as exc:
                        console.print(f"[error]Install failed:[/error] {exc}\n")
            elif sub == "generate":
                from zelyr.engine.workflows import generate_workflow_from_prompt

                prompt = " ".join(parts[2:]).strip()
                if not prompt:
                    console.print("[label]Usage:[/label] /flow generate <plain-English prompt>\n")
                else:
                    try:
                        generated = generate_workflow_from_prompt(prompt)
                        console.print(
                            f"[success]✓[/success] Generated {generated['workflow']['name']} "
                            f"-> {generated['path']} (0o600)\n"
                        )
                    except Exception as exc:
                        console.print(f"[error]Flow generate failed:[/error] {exc}\n")
            elif sub == "new":
                name = parts[2] if len(parts) > 2 else ""
                if not name:
                    console.print("[label]Usage:[/label] /flow new <name>\n")
                else:
                    try:
                        path = store.create(name)
                        console.print(f"[success]✓[/success] Created workflow {path} (0o600)\n")
                    except Exception as exc:
                        console.print(f"[error]Flow create failed: {exc}[/error]\n")
            elif sub == "run":
                name = parts[2] if len(parts) > 2 else ""
                dry_run = "--dry-run" in parts[3:]
                if not name:
                    console.print("[label]Usage:[/label] /flow run <name> [--dry-run]\n")
                else:
                    try:
                        result = _asyncio.run(run_workflow(name, dry_run=dry_run))
                        console.print(
                            f"[label]Flow:[/label] {name} -> {result.get('status')} "
                            f"({len(result.get('steps') or [])} step(s))"
                        )
                        for step in result.get("steps") or []:
                            if step.get("error"):
                                console.print(f"  ⚠ {step.get('id')}: {step.get('error')}")
                        console.print()
                    except Exception as exc:
                        console.print(f"[error]Flow run failed: {exc}[/error]\n")
            elif sub == "history":
                records = store.history(limit=10)
                if not records:
                    console.print("[dim]No workflow runs recorded yet.[/dim]\n")
                else:
                    for rec in records:
                        console.print(
                            f"  {rec.get('run_id')} {rec.get('workflow')} -> {rec.get('status')}"
                        )
                    console.print()
            else:
                names = store.names()
                console.print(
                    "[label]Workflows:[/label] "
                    + (", ".join(names) if names else "(none) — run /flow new <name>")
                    + "\n"
                )
            return True

        elif cmd == "/usage":
            from zelyr.engine.skills_and_memory import (
                build_context_snapshot,
                build_usage_report,
                render_usage_text as _render_usage_text_repl,
            )

            subcmd = parts[1].lower().strip() if len(parts) > 1 else "show"
            if subcmd == "reset":
                for _key in ("prompt_tokens", "completion_tokens", "cached_tokens", "turns"):
                    self.session_usage[_key] = 0
                self.session_usage["estimated"] = False
                console.print("[success]✓[/success] Session token counters reset.\n")
                return True
            try:
                snapshot = build_context_snapshot(
                    config=self.config,
                    orchestrator=getattr(self, "_orchestrator", None),
                )
                report = build_usage_report(
                    self.session_usage,
                    snapshot.get("provider"),
                    snapshot.get("model"),
                    snapshot.get("ollama_base_url"),
                )
                console.print(_render_usage_text_repl(report))
                console.print()
            except Exception as exc:
                console.print(f"[error]Usage unavailable: {exc}[/error]\n")
            return True

        elif cmd == "/memory":
            from zelyr.engine.skills_and_memory import (
                UserMemory,
                append_memory_fact,
                compact_memory_file,
                format_memory_budget,
                get_memory_budget_stats,
                remove_memory_entries,
            )

            try:
                console.print(
                    "[label]MEMORY.md Budget:[/label] "
                    f"[value]{format_memory_budget(get_memory_budget_stats())}[/value]\n"
                )
            except Exception:
                pass
            subcmd = parts[1].lower().strip() if len(parts) > 1 else "show"
            if subcmd == "list":
                from zelyr.memory.semantic import get_all_memories

                mems = get_all_memories()
                if not mems:
                    console.print("[dim]No persistent semantic memories stored yet.[/dim]\n")
                else:
                    console.print(f"\n[title]Stored Semantic Memories ({len(mems)}):[/title]")
                    for m in mems:
                        mem_id = m.get("id")
                        created = m.get("created_at", "")
                        content = m.get("content", "")
                        console.print(f"  [value]#{mem_id}[/value] [dim]({created})[/dim]: [#c0caf5]{content}[/]")
                    console.print()
                return True
            if subcmd == "show":
                contents = UserMemory().read()
                console.print("[title]MEMORY.md[/title]")
                console.print(contents if contents.strip() else "[dim](empty)[/dim]")
                console.print()
                return True
            if subcmd == "add":
                fact = " ".join(parts[2:]).strip()
                if not fact:
                    console.print("[error]Usage: /memory add <fact to remember>[/error]\n")
                    return True
                # Preserve semantic-memory recall alongside the curated MEMORY.md profile.
                try:
                    from zelyr.memory.semantic import add_memory

                    add_memory(fact)
                except Exception:
                    pass
                result = append_memory_fact(fact)
                if result.get("added"):
                    console.print(
                        f"[success]✓ Added to MEMORY.md:[/success] [value]- {result['fact']}[/value]\n"
                    )
                elif result.get("duplicate"):
                    console.print(
                        f"[info]Already present in MEMORY.md:[/info] [value]{result['fact']}[/value]\n"
                    )
                else:
                    console.print(f"[error]{result.get('warning', 'Not added.')}[/error]\n")
                console.print(f"[label]Memory:[/label] [value]{format_memory_budget(result)}[/value]\n")
                return True
            if subcmd == "remove":
                query = " ".join(parts[2:]).strip()
                if not query:
                    console.print("[error]Usage: /memory remove <query|line>[/error]\n")
                    return True
                result = remove_memory_entries(query)
                if result.get("removed"):
                    removed = "; ".join(
                        line.strip() for line in result.get("removed_lines", [])
                    )
                    console.print(
                        f"[success]✓ Removed {result['removed']} line(s) from MEMORY.md:[/success] "
                        f"[value]{removed}[/value]\n"
                    )
                else:
                    console.print(f"[error]{result.get('warning', 'Nothing removed.')}[/error]\n")
                console.print(f"[label]Memory:[/label] [value]{format_memory_budget(result)}[/value]\n")
                return True
            if subcmd == "compact":
                result = compact_memory_file()
                saved = int(result["before_chars"]) - int(result["after_chars"])
                console.print(
                    f"[success]✓ Compacted MEMORY.md:[/success] "
                    f"[value]{result['before_chars']:,} -> {result['after_chars']:,} chars[/value] "
                    f"[dim](saved {saved:,}; {result['removed_lines']} line(s) removed)[/dim]\n"
                )
                console.print(f"[label]Memory:[/label] [value]{format_memory_budget(result)}[/value]\n")
                return True
            # Query / search (an unrecognised subcommand is treated as a search).
            search_q = " ".join(parts[1:]).strip()
            if search_q.startswith("search "):
                search_q = search_q[len("search "):].strip()
            try:
                from zelyr.db.memory import MemoryStore

                store = MemoryStore()
                results = store.search(search_q, limit=10)
                if not results:
                    console.print(f"[dim]No memories found matching query '{search_q}'.[/dim]\n")
                else:
                    console.print(f"\n[title]Search Results for '{search_q}' ({len(results)}):[/title]")
                    for r in results:
                        console.print(f"  [value]#{r.get('id')}[/value] [label][{r.get('category')}][/label] [#c0caf5]{r.get('content')}[/]")
                    console.print()
            except Exception as exc:
                console.print(f"[error]Memory search error: {exc}[/error]\n")
            return True

        elif cmd == "/recall":
            from zelyr.engine.skills_and_memory import search_local_knowledge

            query = " ".join(parts[1:]).strip()
            if not query:
                console.print(
                    "[error]Usage: /recall <query>[/error] "
                    "[dim](searches MEMORY.md, SKILL.md playbooks, and past sessions)[/dim]\n"
                )
                return True
            try:
                hits = search_local_knowledge(query, limit=10)
            except Exception as exc:
                console.print(f"[error]Recall failed: {exc}[/error]\n")
                return True
            if not hits:
                console.print(f"[dim]No local matches for '{query}'.[/dim]\n")
                return True
            badges = {
                "memory": ("[MEMORY]", "bold #9ece6a"),
                "skill": ("[SKILL]", "bold #bb9af7"),
                "session": ("[SESSION]", "bold #7dcfff"),
            }
            console.print(f"\n[title]Recall for '{query}' ({len(hits)} hit(s)):[/title]")
            for hit in hits:
                label, color = badges.get(str(hit.get("source")), ("[KNOWLEDGE]", "bold white"))
                console.print(
                    f"  [{color}]{label}[/] [value]{hit.get('title', '')}[/value] "
                    f"[dim]· {hit.get('location', '')}[/dim]"
                )
                console.print(f"      [#c0caf5]{hit.get('snippet', '')}[/]")
            console.print()
            return True

        elif cmd == "/rules":
            from zelyr.core.instructions import InstructionManager
            im = InstructionManager()
            console.print(f"\n[title]Active Zelyr Rules & Instructions:[/title]\n")

            global_text = im.get_global_instructions()
            proj_path = im.get_project_instructions_path()
            proj_text = im.get_project_instructions()

            console.print(f"[label]Global Instructions[/label] [dim]({im.global_path}):[/dim]")
            if global_text:
                console.print(f"[#c0caf5]{global_text}[/]\n")
            else:
                console.print("[dim](None defined)[/dim]\n")

            proj_label = f"({proj_path})" if proj_path else "(None found in workspace)"
            console.print(f"[label]Project Workspace Rules[/label] [dim]{proj_label}:[/dim]")
            if proj_text:
                console.print(f"[#c0caf5]{proj_text}[/]\n")
            else:
                console.print("[dim](None defined: create ZELYR.md or .zelyrrules in workspace)[/dim]\n")
            return True

        elif cmd in ("/thought", "/think"):
            if len(parts) > 1 and parts[1].lower() in ("toggle", "t"):
                self.toggle_thinking()
                return True
            if self.last_thought:
                console.print(f"\n[dim italic #7982a9]▾ Last Thought Trace:\n{self.last_thought}[/]\n[dim #3b4261]───[/]\n")
            else:
                console.print("[dim]No thought trace stored from the last response.[/dim]\n")
            return True

        elif cmd in ("/env", "/manifest"):
            from zelyr.engine.environment import RuntimeEnvironmentManifest
            from zelyr.tool_registry import ToolRegistry

            reg = getattr(getattr(self, "_orchestrator", None), "tool_registry", None) or ToolRegistry()
            if callable(getattr(reg, "get_builtin_tools", None)):
                for b_id in reg.get_builtin_tools():
                    reg.get_tool(b_id)

            flags = {p.lower() for p in parts[1:]}
            if "--compact" in flags:
                block = RuntimeEnvironmentManifest.build_manifest_block(
                    config=self.config,
                    tool_registry=reg,
                )
                console.print(f"\n{block}\n")
                return True

            manifest = RuntimeEnvironmentManifest.collect_manifest(
                config=self.config,
                tool_registry=reg,
                probe_services="--no-probe" not in flags,
                refresh="--refresh" in flags,
            )
            if "--json" in flags:
                console.print(json.dumps(manifest, indent=2))
            else:
                report = RuntimeEnvironmentManifest.format_diagnostic_report(manifest)
                console.print(
                    Panel(
                        report,
                        title="[title]Zelyr Runtime Environment Manifest[/title]",
                        border_style="#7aa2f7",
                        padding=(1, 2),
                    )
                )
            return True

        elif cmd == "/policy":
            import shlex
            from zelyr.engine.execution_ledger import get_default_central_ledger
            from zelyr.engine.execution_policy import (
                ExecutionPolicyConfig,
                format_policy_configuration,
                format_policy_explanation,
                inspect_policy_configuration,
                preview_tool_policy,
                query_policy_history,
            )

            try:
                toks = shlex.split(cmd_text)
            except ValueError:
                toks = list(parts)
            sub_toks = toks[1:]
            subcmd = sub_toks[0].lower() if sub_toks else "show"
            rest_toks = sub_toks[1:]
            want_json = "--json" in {t.lower() for t in rest_toks}

            orch = getattr(self, "_orchestrator", None)
            pol_eng = (
                (getattr(orch, "execution_policy_engine", None) or getattr(orch, "policy_engine", None))
                if orch is not None
                else None
            )
            pol_cfg = getattr(pol_eng, "config", None) if pol_eng is not None else ExecutionPolicyConfig.from_zelyr_config(self.config)

            if subcmd == "show":
                view = inspect_policy_configuration(policy_config=pol_cfg)
                if want_json:
                    console.print(json.dumps(view, indent=2))
                else:
                    console.print(
                        Panel(
                            format_policy_configuration(view),
                            title="[title]Zelyr Execution Policy Configuration[/title]",
                            border_style="#7aa2f7",
                            padding=(1, 2),
                        )
                    )
                return True

            if subcmd == "explain":
                non_flag = [t for t in rest_toks if t != "--json" and not t.startswith("--args=")]
                if not non_flag:
                    console.print("[label]Usage:[/label] /policy explain <tool_id> [json_args] [--json]\n")
                    return True
                tool_target = non_flag[0]
                raw_args_val: Any = {}
                for t in rest_toks:
                    if t.startswith("--args="):
                        raw_args_val = t[len("--args="):]
                        break
                else:
                    if len(non_flag) > 1:
                        raw_args_val = non_flag[1]

                reg = getattr(orch, "tool_registry", None) if orch is not None else None
                preview_res = preview_tool_policy(
                    tool_target,
                    raw_args_val,
                    tool_registry=reg,
                    policy_engine=pol_eng,
                    policy_config=pol_cfg,
                    zelyr_config=self.config,
                    source_surface="repl_policy_explain",
                )
                if want_json:
                    console.print(json.dumps(preview_res.to_safe_dict(), indent=2))
                else:
                    console.print(
                        Panel(
                            format_policy_explanation(preview_res),
                            title="[title]Zelyr Policy Preview (Non-Executing)[/title]",
                            border_style="#e0af68",
                            padding=(1, 2),
                        )
                    )
                return True

            if subcmd == "history":
                limit_val = 20
                outcome_val: Optional[str] = None
                tool_val: Optional[str] = None
                i = 0
                while i < len(rest_toks):
                    tk = rest_toks[i]
                    if tk in ("--limit", "-n") and i + 1 < len(rest_toks):
                        try:
                            limit_val = int(rest_toks[i + 1])
                        except ValueError:
                            pass
                        i += 2
                        continue
                    if tk == "--outcome" and i + 1 < len(rest_toks):
                        outcome_val = rest_toks[i + 1]
                        i += 2
                        continue
                    if tk == "--tool" and i + 1 < len(rest_toks):
                        tool_val = rest_toks[i + 1]
                        i += 2
                        continue
                    i += 1

                ledger = getattr(orch, "central_ledger", None) if orch is not None else None
                if ledger is None:
                    ledger = get_default_central_ledger()
                hist = query_policy_history(
                    ledger,
                    limit=limit_val,
                    outcome=outcome_val,
                    tool_id=tool_val,
                )
                if want_json:
                    console.print(json.dumps(hist, indent=2))
                    return True
                if hist.get("persistence_errors"):
                    console.print(f"[#f7768e]Ledger persistence error: {hist['persistence_errors'][0].get('error')}[/#f7768e]\n")
                entries = hist.get("entries") or []
                if not entries:
                    console.print("[dim]No policy authorization decisions recorded.[/dim]\n")
                    return True
                lines = [
                    f"{e.get('outcome')}  tool={e.get('tool_id')}  risk={e.get('risk_level')}  "
                    f"stage={e.get('precedence_stage')}  reason_code={e.get('reason_code')}  scope={e.get('resource_scope')}"
                    for e in entries
                ]
                console.print(
                    Panel(
                        "\n".join(lines),
                        title=f"[title]Policy Authorization History ({len(entries)})[/title]",
                        border_style="#7aa2f7",
                        padding=(1, 2),
                    )
                )
                return True

            console.print("[label]Usage:[/label] /policy <show|explain <tool_id> [json_args]|history> [--json]\n")
            return True

        elif cmd == "/diagnose":
            from zelyr.engine.diagnostics import (
                diagnose_execution_lifecycle,
                format_execution_lifecycle_report,
            )
            from zelyr.engine.execution_ledger import get_default_central_ledger

            arg_toks = [t for t in parts[1:] if t.lower() not in ("--json", "--verify")]
            want_json = "--json" in {t.lower() for t in parts[1:]}
            verify_live = "--verify" in {t.lower() for t in parts[1:]}
            if not arg_toks:
                console.print("[label]Usage:[/label] /diagnose <execution_id> [--verify] [--json]\n")
                return True

            exec_query = arg_toks[0]
            orch = getattr(self, "_orchestrator", None)
            ledger = getattr(orch, "central_ledger", None) if orch is not None else None
            if ledger is None:
                ledger = get_default_central_ledger()
            record, matches = ledger.find_execution_by_prefix(exec_query)
            if record is None:
                msg = (
                    f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}"
                    if len(matches) > 1
                    else f"Execution '{exec_query}' not found."
                )
                console.print(f"[#f7768e]{msg}[/#f7768e]\n")
                return True

            tool_reg = getattr(orch, "tool_registry", None) if verify_live and orch is not None else None
            report = diagnose_execution_lifecycle(
                ledger,
                record.execution_id,
                verify_outcomes=verify_live,
                tool_registry=tool_reg,
            )
            if want_json:
                console.print(json.dumps(report.to_dict(), indent=2))
            else:
                console.print(
                    Panel(
                        format_execution_lifecycle_report(report),
                        title=f"[title]Execution Lifecycle Diagnostic ({record.execution_id})[/title]",
                        border_style="#7aa2f7",
                        padding=(1, 2),
                    )
                )
            return True

        elif cmd == "/gateway":
            from zelyr.engine.gateway_daemon import format_gateway_slash_command

            raw_gw_args = cmd_text.strip()[len("/gateway") :].strip()
            console.print(format_gateway_slash_command(raw_gw_args))
            return True

        elif cmd == "/status":
            try:
                from zelyr.engine.edge_profile import resolve_edge_profile

                _ep = resolve_edge_profile(self.model, config=get_config())
                if _ep.is_edge:
                    console.print(
                        f"[dim]edge: active (ctx={_ep.num_ctx}, tools={_ep.max_tools}, native_tools={_ep.use_native_tools})[/dim]"
                    )
            except Exception:
                pass
            import shutil
            import subprocess
            from zelyr.tools.browser_extension import get_bridge

            want_json = "--json" in {t.lower() for t in parts[1:]}
            budget_status = self.get_budget_status()
            b_lim = budget_status.get("configured_limits") or {}
            b_use = budget_status.get("usage") or {}
            b_rem = budget_status.get("remaining_budget") or {}
            b_stop = budget_status.get("stop_reason") or "idle"
            b_ver = budget_status.get("verification_status") or "not_verified"

            from zelyr.engine.skills_and_memory import (
                format_memory_budget,
                get_memory_budget_stats,
            )

            try:
                memory_stats = get_memory_budget_stats()
                memory_line = format_memory_budget(memory_stats)
            except Exception:
                memory_stats = {}
                memory_line = "Memory: unavailable"

            # 1. WebSocket Extension Bridge Telemetry
            bridge = get_bridge()
            is_listening = bridge.server is not None
            client_count = bridge.client_count if bridge else 0
            if is_listening:
                bridge_status = f"[#9ece6a]Active (ws://{bridge.host}:{bridge.port})[/#9ece6a] · [value]{client_count}[/value] client{'s' if client_count != 1 else ''} connected"
            else:
                bridge_status = "[#f7768e]Inactive (Not listening)[/#f7768e]"

            # 2. Desktop Environment Telemetry
            hypr_sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
            wayland_disp = os.environ.get("WAYLAND_DISPLAY", "")
            ws_str = "N/A"
            if hypr_sig and shutil.which("hyprctl"):
                try:
                    res = subprocess.run(["hyprctl", "activeworkspace", "-j"], capture_output=True, text=True, timeout=1.0)
                    if res.returncode == 0:
                        ws_data = json.loads(res.stdout)
                        ws_str = f"Workspace {ws_data.get('id', ws_data.get('name', 'Unknown'))}"
                except Exception:
                    pass
            desktop_status = f"Wayland: [value]{wayland_disp or 'None'}[/value] · Hyprland: [value]{'Active' if hypr_sig else 'Inactive'}[/value] ({ws_str})"

            # 3. Audio / Media Control Telemetry (MPRIS)
            media_status = "No active media players detected"
            if shutil.which("playerctl"):
                try:
                    res = subprocess.run(
                        ["playerctl", "metadata", "--format", "{{playerName}}: {{title}} - {{artist}} ({{status}})"],
                        capture_output=True, text=True, timeout=1.0,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        media_status = res.stdout.strip()
                except Exception:
                    pass

            # 4. Registered Tools Telemetry
            schemas = get_tool_schemas(0)
            tool_status = f"[value]{len(schemas)}[/value] dynamic tools active across Tier 1, Tier 2, and Tier 3"

            # 5. VRAM / CUDA Engine Telemetry
            cuda_status = "Torch/CUDA runtime not resident (lazy init)"
            try:
                import torch
                if torch.cuda.is_available():
                    alloc_mb = torch.cuda.memory_allocated() / (1024 ** 2)
                    res_mb = torch.cuda.memory_reserved() / (1024 ** 2)
                    dev_name = torch.cuda.get_device_name(0)
                    cuda_status = f"[#9ece6a]Active[/#9ece6a] ({dev_name}) · VRAM Allocated: [value]{alloc_mb:.1f} MB[/value] · Reserved: [value]{res_mb:.1f} MB[/value]"
                else:
                    cuda_status = "CPU mode (CUDA not available)"
            except ImportError:
                cuda_status = "Torch not installed in active environment"
            except Exception as e:
                cuda_status = f"Unknown ({e})"

            ledger_obj = getattr(getattr(self, "_orchestrator", None), "current_ledger", None)
            tracker_obj = (
                ledger_obj.get_task_progress()
                if ledger_obj is not None and hasattr(ledger_obj, "get_task_progress")
                else None
            )

            if want_json:
                console.print(
                    json.dumps(
                        {
                            "model": getattr(self.config, "ollama_model", None),
                            "session_id": self.session_id,
                            "bridge_listening": is_listening,
                            "bridge_clients": client_count,
                            "registered_tool_count": len(schemas),
                            "task_progress": tracker_obj.to_dict() if tracker_obj is not None else None,
                            "execution_budget": budget_status,
                            "memory_budget": memory_stats,
                        },
                        indent=2,
                    )
                )
                return True

            budget_limits_line = (
                f"tier=[value]{b_lim.get('tier', 'normal')}[/value] · "
                f"max_turns=[value]{b_lim.get('max_orchestration_turns', 15)}[/value] · "
                f"max_tool_calls=[value]{b_lim.get('max_tool_calls', 25)}[/value] · "
                f"max_recoveries=[value]{b_lim.get('max_recovery_attempts', 6)}[/value] · "
                f"timeout=[value]{b_lim.get('task_timeout_seconds', 300.0)}s[/value]"
            )
            budget_usage_line = (
                f"turns=[value]{b_use.get('orchestration_turns', 0)}[/value] (rem={b_rem.get('orchestration_turns', 0)}) · "
                f"model_reqs=[value]{b_use.get('model_requests', 0)}[/value] · "
                f"tool_calls=[value]{b_use.get('tool_calls', 0)}[/value] (failed={b_use.get('failed_tool_calls', 0)}, rejected={b_use.get('rejected_tool_calls', 0)}, rem={b_rem.get('tool_calls', 0)}) · "
                f"recoveries=[value]{b_use.get('recovery_attempts', 0)}[/value] (rem={b_rem.get('recovery_attempts', 0)}) · "
                f"stop=[value]{b_stop}[/value] · verification=[value]{b_ver}[/value]"
            )
            progress_line = (
                tracker_obj.progress_line() if tracker_obj is not None else "No multi-step progress recorded."
            )

            panel_content = (
                f"[label]WebSocket Extension Bridge:[/label] {bridge_status}\n"
                f"[label]Desktop Environment:[/label] {desktop_status}\n"
                f"[label]Audio / Media (MPRIS):[/label] [value]{media_status}[/value]\n"
                f"[label]Registered Tool Count:[/label] {tool_status}\n"
                f"[label]MEMORY.md Budget:[/label] [value]{memory_line}[/value]\n"
                f"[label]Task Progress:[/label] [value]{progress_line}[/value]\n"
                f"[label]Execution Budget Limits:[/label] {budget_limits_line}\n"
                f"[label]Execution Budget Usage:[/label] {budget_usage_line}\n"
                f"[label]VRAM / CUDA Grounding:[/label] {cuda_status}"
            )
            console.print()
            console.print(Panel(
                panel_content,
                title="[title]Zelyr System & Runtime Telemetry[/title]",
                border_style="#7aa2f7",
                padding=(1, 2),
            ))
            console.print()
            return True

        elif cmd == "/undo":
            from zelyr.engine.checkpoints import list_checkpoints, undo_last_checkpoint

            sub = parts[1].lower().strip() if len(parts) > 1 else "restore"
            if sub == "diff":
                from zelyr.engine.checkpoints import diff_checkpoint

                cp_id = parts[2] if len(parts) > 2 and parts[2].startswith("cp_") else None
                diff = diff_checkpoint(cp_id)
                if not diff.get("ok"):
                    console.print(f"[error]Diff failed:[/error] {diff.get('error')}\n")
                elif not diff.get("changed"):
                    console.print(f"[dim]No changes since checkpoint {diff.get('checkpoint')}.[/dim]\n")
                else:
                    console.print(str(diff.get("diff") or ""))
                    console.print()
                return True
            if sub in ("list", "ls"):
                records = list_checkpoints(limit=10)
                if not records:
                    console.print("[dim]No file checkpoints recorded yet.[/dim]\n")
                else:
                    console.print("[label]Recent file checkpoints:[/label]")
                    for rec in records:
                        console.print(f"  {rec.get('id')}  {rec.get('path')}")
                    console.print()
                return True

            explicit = parts[1] if len(parts) > 1 else ""
            explicit_is_checkpoint = explicit.startswith("cp_")

            # Explicit non-checkpoint paths keep the legacy workspace rollback.
            # Bare /undo falls back to the newest checkpoint only when there is
            # no surviving legacy workspace-file edit to roll back.
            from zelyr.tools.workspace_file import get_last_modified_file

            legacy_target = get_last_modified_file()
            legacy_usable = bool(legacy_target and Path(str(legacy_target)).is_file())
            use_legacy = bool(
                explicit and not explicit_is_checkpoint and sub not in ("restore", "last")
            ) or (not explicit and legacy_usable)

            if use_legacy:
                from zelyr.tools.workspace_file import ManageWorkspaceFileTool

                target_path_str = " ".join(parts[1:]).strip() if explicit else ""
                if not target_path_str:
                    target_path_str = str(legacy_target)

                import concurrent.futures

                def _run_coro(coro):
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None
                    if loop and loop.is_running():
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                            return executor.submit(asyncio.run, coro).result()
                    return asyncio.run(coro)

                res = _run_coro(
                    ManageWorkspaceFileTool().execute(
                        {"action": "rollback", "path": target_path_str}
                    )
                )
                if res.success:
                    out = res.output if isinstance(res.output, dict) else {}
                    console.print(
                        f"[success]✓ Rollback Successful[/success] "
                        f"Restored: {out.get('restored_path', target_path_str)}\n"
                    )
                else:
                    console.print(f"[error]✗ Rollback Failed: {res.error}[/error]\n")
                return True

            checkpoint_id = explicit if explicit_is_checkpoint else None
            result = undo_last_checkpoint(checkpoint_id)
            if result.get("ok"):
                console.print(
                    f"[success]✓[/success] Restored {result.get('path')} "
                    f"from checkpoint {result.get('checkpoint')}\n"
                )
            else:
                console.print(f"[error]Undo:[/error] {result.get('error')}\n")
            return True

        elif cmd == "/doctor":
            import shutil
            import subprocess
            import socket

            # 1. Ollama LLM Engine Check
            ollama_status = "FAIL"
            ollama_details = ""
            base_url = getattr(self.config, "ollama_base_url", "http://127.0.0.1:11434").rstrip("/")
            try:
                import urllib.request
                req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        tags_data = json.loads(resp.read().decode("utf-8"))
                        models = [m.get("name", "") for m in tags_data.get("models", [])]
                        target = self.config.ollama_model
                        target_base = target.split(":")[0] if ":" in target else target
                        resident = any(target == m or m.startswith(target_base) for m in models)
                        if resident:
                            ollama_status = "PASS"
                            ollama_details = f"Online · Model '{target}' resident"
                        else:
                            ollama_status = "WARN"
                            ollama_details = f"Online · Model '{target}' not resident in tags"
            except Exception as e:
                ollama_status = "FAIL"
                ollama_details = f"Unreachable at {base_url} ({e})"

            # 2. Desktop Compositor (Hyprland / Wayland)
            hypr_sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
            wayland_disp = os.environ.get("WAYLAND_DISPLAY", "")
            x11_disp = os.environ.get("DISPLAY", "")
            if hypr_sig and shutil.which("hyprctl"):
                try:
                    res = subprocess.run(["hyprctl", "version"], capture_output=True, text=True, timeout=1.0)
                    if res.returncode == 0:
                        desktop_check_status = "PASS"
                        desktop_check_details = f"Hyprland active ({hypr_sig[:8]}...) · Wayland {wayland_disp or 'present'}"
                    else:
                        desktop_check_status = "WARN"
                        desktop_check_details = f"Hyprland signature set but hyprctl exit code {res.returncode}"
                except Exception as e:
                    desktop_check_status = "WARN"
                    desktop_check_details = f"Hyprland signature set but probe error ({e})"
            elif wayland_disp or x11_disp:
                desktop_check_status = "WARN"
                desktop_check_details = f"Non-Hyprland display session ({wayland_disp or x11_disp})"
            else:
                desktop_check_status = "FAIL"
                desktop_check_details = "No Wayland or X11 display server detected in environment"

            # 3. Wayland Clipboard
            has_copy = shutil.which("wl-copy") is not None
            has_paste = shutil.which("wl-paste") is not None
            if has_copy and has_paste:
                try:
                    subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=0.5)
                    clip_status = "PASS"
                    clip_details = "wl-copy & wl-paste operational"
                except Exception:
                    clip_status = "PASS"
                    clip_details = "wl-copy & wl-paste installed"
            else:
                clip_status = "WARN"
                missing_tools = []
                if not has_copy:
                    missing_tools.append("wl-copy")
                if not has_paste:
                    missing_tools.append("wl-paste")
                clip_details = f"Missing clipboard tools: {', '.join(missing_tools)}"

            # 4. Audio / MPRIS Bus
            if shutil.which("playerctl"):
                try:
                    res = subprocess.run(["playerctl", "-l"], capture_output=True, text=True, timeout=1.0)
                    players = [p.strip() for p in res.stdout.strip().splitlines() if p.strip()]
                    if players:
                        media_check_status = "PASS"
                        media_check_details = f"playerctl active · Players: {', '.join(players)}"
                    else:
                        media_check_status = "PASS"
                        media_check_details = "playerctl installed · No active players running"
                except Exception as e:
                    media_check_status = "WARN"
                    media_check_details = f"playerctl probe error ({e})"
            else:
                media_check_status = "WARN"
                media_check_details = "playerctl not installed in PATH"

            # 5. Extension WebSocket Bridge
            from zelyr.tools.browser_extension import get_bridge
            bridge = get_bridge()
            is_listening = bridge.server is not None
            clients = bridge.client_count if bridge else 0
            port = bridge.port if bridge else 41144
            sock_bound = False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    sock_bound = True
            except Exception:
                sock_bound = False

            if is_listening or sock_bound:
                if clients > 0:
                    bridge_check_status = "PASS"
                    bridge_check_details = f"Listening on ws://127.0.0.1:{port} · {clients} client(s) connected"
                else:
                    bridge_check_status = "WARN"
                    bridge_check_details = f"Listening on ws://127.0.0.1:{port} · 0 browser clients connected"
            else:
                bridge_check_status = "FAIL"
                bridge_check_details = f"Bridge server not listening on port {port}"

            # 6. Dynamic Tool Registry
            schemas = get_tool_schemas(0)
            tool_names = set()
            for s in schemas:
                fn = s.get("function", {})
                if fn.get("name"):
                    tool_names.add(fn["name"])
            required_tools = ["send_desktop_notification", "inspect_network", "manage_workspace_file"]
            missing_tools = [t for t in required_tools if t not in tool_names]

            if len(schemas) >= 30 and not missing_tools:
                tool_check_status = "PASS"
                tool_check_details = f"{len(schemas)} dynamic tools active across Tiers 1-3"
            elif missing_tools:
                tool_check_status = "WARN"
                tool_check_details = f"{len(schemas)} tools active · Missing: {', '.join(missing_tools)}"
            else:
                tool_check_status = "WARN"
                tool_check_details = f"Only {len(schemas)} tools active (< 30)"

            subsystems = [
                ("Ollama Engine", ollama_status, ollama_details),
                ("Compositor", desktop_check_status, desktop_check_details),
                ("Clipboard", clip_status, clip_details),
                ("Media (MPRIS)", media_check_status, media_check_details),
                ("Browser Bridge", bridge_check_status, bridge_check_details),
                ("Tool Registry", tool_check_status, tool_check_details),
            ]

            table = Table(
                title="[title]Zelyr Subsystem Health Diagnostics[/title]",
                box=rich.box.ROUNDED,
                border_style="#3b4261",
                header_style="#7dcfff bold",
                title_style="#7aa2f7 bold",
                show_lines=True,
            )
            table.add_column("Subsystem", style="#a9b1d6 bold", width=18)
            table.add_column("Status", justify="center", width=8)
            table.add_column("Diagnostic Details", style="#c0caf5")

            for name, status, details in subsystems:
                badge = (
                    "[#9ece6a bold]PASS[/#9ece6a bold]" if status == "PASS" else
                    "[#e0af68 bold]WARN[/#e0af68 bold]" if status == "WARN" else
                    "[#f7768e bold]FAIL[/#f7768e bold]"
                )
                table.add_row(name, badge, details)

            console.print()
            console.print(table)

            try:
                from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

                sub_t = collect_subsystem_telemetry(config=self.config)
                sm = sub_t["memory"]
                sr = sub_t["routines"]
                smcp = sub_t["mcp_servers"]
                srust = sub_t.get("rust_accel") or {}
                py_state = "on" if srust.get("py_extension") else "off"
                cli_state = "on" if srust.get("fast_cli") else "off"
                mcp_names = ", ".join(smcp["names"][:6]) or "none"
                console.print(
                    "[label]Subsystem Telemetry:[/label]\n"
                    f"  [dim]Memory:[/dim]       {sm['used_chars']:,}/{sm['budget_chars']:,} chars ({sm['pct_used']:.0f}%)\n"
                    f"  [dim]Skills:[/dim]       {sub_t['skills']['count']}\n"
                    f"  [dim]Routines:[/dim]     {sr['enabled']}/{sr['total']} enabled (failures={sr['recent_failures']})\n"
                    f"  [dim]MCP Servers:[/dim]  {smcp['configured']} ({mcp_names})\n"
                    f"  [dim]PTY Sessions:[/dim] {sub_t['pty_sessions']['active']} active\n"
                    f"  [dim]Rust Accel:[/dim]   py_extension={py_state}, fast_cli={cli_state}\n"
                )
            except Exception as exc:
                console.print(f"[dim]Subsystem telemetry unavailable: {exc}[/dim]\n")

            try:
                from zelyr.engine.config_diagnostics import (
                    collect_ollama_cache_diagnostics,
                    format_ollama_cache_diagnostics,
                )

                cache_report = collect_ollama_cache_diagnostics(config=self.config)
                console.print()
                console.print(format_ollama_cache_diagnostics(cache_report))
                console.print()
            except Exception as exc:
                console.print(f"[dim]KV-cache diagnostics unavailable: {exc}[/dim]\n")

            pass_count = sum(1 for _, s, _ in subsystems if s == "PASS")
            total_count = len(subsystems)
            if pass_count == total_count:
                console.print(f"\n[#9ece6a bold]✓ All {total_count}/{total_count} Subsystems Healthy[/#9ece6a bold]\n")
            else:
                console.print(f"\n[#e0af68 bold]⚠️ {total_count - pass_count} Subsystem(s) Require Attention ({pass_count}/{total_count} passing)[/#e0af68 bold]")
                console.print("[dim]Remediation Recommendations:[/dim]")
                if ollama_status != "PASS":
                    console.print(f"  • [label]Ollama Engine:[/label] Run [value]ollama serve[/value] and ensure [value]ollama pull {self.config.ollama_model}[/value] is complete.")
                if desktop_check_status != "PASS":
                    console.print("  • [label]Compositor:[/label] Launch Zelyr within an active Hyprland / Wayland desktop session for window management.")
                if clip_status != "PASS":
                    console.print("  • [label]Clipboard:[/label] Install Wayland clipboard utilities ([value]sudo pacman -S wl-clipboard[/value]).")
                if media_check_status != "PASS":
                    console.print("  • [label]Media:[/label] Install [value]playerctl[/value] to control Spotify, Zen, and MPRIS audio.")
                if bridge_check_status != "PASS":
                    console.print("  • [label]Browser Bridge:[/label] Install extension in Zen/Firefox from [value]/tmp/zelyr-extension.zip[/value] and open a browser window.")
                if tool_check_status != "PASS":
                    console.print("  • [label]Tool Registry:[/label] Inspect plugin manifests in [value]~/.config/zelyr/tools.d/[/value].")
                console.print()
            return True

        return False

    def confirm_policy_decision(self, policy_decision: Any) -> bool:
        """Interactive approval hook used by the REPL tool-dispatch policy gate."""
        return interactive_policy_confirm(
            policy_decision,
            session_allowlist=getattr(self, "_session_approved_tools", None),
            console_obj=console,
        )

    @property
    def orchestrator(self) -> Any:
        if getattr(self, "_orchestrator", None) is None:
            self._orchestrator = self._ensure_orchestrator()
        return self._orchestrator

    @orchestrator.setter
    def orchestrator(self, value: Any) -> None:
        self._orchestrator = value

    def _ensure_orchestrator(self) -> Any:
        """Lazily import and construct NativeOrchestrator on first prompt or access."""
        orch = getattr(self, "_orchestrator", None)
        if orch is None:
            from zelyr.agents.native_orchestrator import NativeOrchestrator

            orch = NativeOrchestrator(config=self.config)
            self._orchestrator = orch
        return orch

    async def stream_response(self, user_prompt: str) -> None:
        """Streams LLM tokens and reasoning blocks directly to stdout."""
        import zelyr.agents.native_orchestrator as nat_orch
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        self._ensure_orchestrator()
        turn_tool_events: List[Dict[str, Any]] = []
        # 0. Ensure local AI engine is responsive
        ensure_ollama_running(self.config.ollama_base_url)

        # 1. Commit user message to SessionManager and DB
        title = self._ensure_conversation_title(user_prompt)
        try:
            self.session_mgr.rename_session(self.session_id, title)
        except Exception:
            pass
        self.session_mgr.append_message(self.session_id, "user", user_prompt)
        add_message(self.session_id, "user", user_prompt)

        # 2. Build payload with dynamic tools and session history (honoring explicit orchestrator schemas/allowlists/registry)
        explicit_schemas = getattr(self.orchestrator, "tool_schemas", None)
        explicit_allowed = getattr(self.orchestrator, "allowed_tools", None)
        if explicit_schemas is not None:
            dynamic_tools = list(explicit_schemas)
        else:
            tier = self.orchestrator.route_tier(user_prompt)
            from zelyr.core.plugins import filter_tool_schemas_by_tier
            dynamic_tools = filter_tool_schemas_by_tier(get_tool_schemas(0), tier)
            orch_reg = getattr(self.orchestrator, "tool_registry", None)
            if orch_reg is not None and callable(getattr(orch_reg, "get_schemas", None)):
                existing_names = {
                    (s.get("function") or {}).get("name") or s.get("name")
                    for s in dynamic_tools
                    if isinstance(s, dict)
                }
                for reg_schema in orch_reg.get_schemas():
                    r_name = (reg_schema.get("function") or {}).get("name") or reg_schema.get("name")
                    if r_name and r_name not in existing_names:
                        dynamic_tools.append(reg_schema)
                        existing_names.add(r_name)
        if explicit_allowed is not None:
            allowed_set = set(explicit_allowed)
            dynamic_tools = [
                s for s in dynamic_tools
                if isinstance(s, dict) and (((s.get("function") or {}).get("name") or s.get("name")) in allowed_set)
            ]
        history = self.session_mgr.get_messages(self.session_id)
        messages: List[Dict[str, Any]] = []
        for h in history:
            role = h.get("role")
            content = h.get("content")
            if role in ("user", "assistant") and content:
                msg_entry: Dict[str, Any] = {"role": role, "content": content}
                if h.get("tool_calls"):
                    msg_entry["tool_calls"] = h["tool_calls"]
                messages.append(msg_entry)
        if not messages or messages[-1].get("content") != user_prompt:
            messages.append({"role": "user", "content": user_prompt})

        payload = {
            "model": (
                self.config.resolve_local_model(self.orchestrator.route_tier(user_prompt))
                if (
                    bool(getattr(self.config, "auto_route_local_models", False))
                    and hasattr(self.config, "resolve_local_model")
                    and self.orchestrator is not None
                    and hasattr(self.orchestrator, "route_tier")
                )
                else getattr(self.config, "ollama_model", "qwen3:8b")
            ),
            "stream": True,
            "tools": dynamic_tools,
            "messages": messages,
            "session_id": self.session_id,
        }
        orch_acc = getattr(self.orchestrator, "acceptance_criteria", None)
        if orch_acc is not None:
            payload["acceptance_criteria"] = orch_acc

        # 3. Intercept execute_tool to render transient spinners during tool dispatch
        original_execute = nat_orch.execute_tool

        async def inline_execute_tool(name: str, **kwargs):
            if in_think:
                end_thought()

            from zelyr.tool_registry import authorize_and_validate_tool_call, canonicalize_tool_invocation

            raw_name = name
            name = NativeOrchestrator.normalize_tool_name(name)
            name, kwargs = canonicalize_tool_invocation(name, kwargs)
            if name == "interact_with_browser" and raw_name == "interact_with_ui":
                console.print(f"\n  [dim yellow]⚡ Tier Route Correction:[/dim yellow] Redirecting 'interact_with_ui' with element_id to Tier 2 'interact_with_browser'")
            kwargs = NativeOrchestrator.normalize_tool_arguments(
                name, kwargs, original_name=raw_name, active_schemas=payload.get("tools")
            )
            orch_obj = getattr(self, "orchestrator", None)
            eff_caller_ring = getattr(orch_obj, "caller_ring", None) if orch_obj is not None else None
            if eff_caller_ring is None:
                eff_caller_ring = getattr(nat_orch, "caller_ring", None)
            eff_allowed_tools = getattr(orch_obj, "allowed_tools", None) if orch_obj is not None else None
            if eff_allowed_tools is None:
                eff_allowed_tools = getattr(nat_orch, "allowed_tools", None)
            if eff_allowed_tools is not None and getattr(self, "_session_approved_tools", None):
                eff_allowed_tools = list(
                    dict.fromkeys(
                        list(eff_allowed_tools) + sorted(self._session_approved_tools)
                    )
                )
            eff_tool_registry = getattr(orch_obj, "tool_registry", None) if orch_obj is not None else None
            if eff_tool_registry is None:
                eff_tool_registry = getattr(nat_orch, "tool_registry", None)
            eff_acceptance = getattr(orch_obj, "acceptance_criteria", None) if orch_obj is not None else None
            if eff_acceptance is None:
                eff_acceptance = getattr(nat_orch, "acceptance_criteria", None)
            eff_confirm_cb = getattr(orch_obj, "confirm_callback", None) if orch_obj is not None else None
            if eff_confirm_cb is None:
                eff_confirm_cb = getattr(nat_orch, "confirm_callback", None)
            eff_pol_engine = getattr(orch_obj, "execution_policy_engine", None) if orch_obj is not None else None
            if eff_pol_engine is None:
                eff_pol_engine = getattr(nat_orch, "execution_policy_engine", None)
            eff_pol_config = getattr(orch_obj, "execution_policy_config", None) if orch_obj is not None else None
            if eff_pol_config is None:
                eff_pol_config = getattr(nat_orch, "execution_policy_config", None)

            decision = authorize_and_validate_tool_call(
                name,
                kwargs,
                caller_ring=eff_caller_ring,
                allowed_tools=eff_allowed_tools,
                active_schemas=payload.get("tools"),
                tool_registry=eff_tool_registry,
                validate_schema=False,
                argument_source="model",
            )
            if not decision.allowed:
                return json.dumps({
                    "success": False,
                    "error": decision.detail,
                    "error_type": decision.error_type or "AUTHORIZATION_DENIED",
                    "reason": decision.reason or "authorization_denied",
                })
            name = decision.tool_name
            kwargs = decision.normalized_arguments

            guard_hit = NativeOrchestrator.check_desktop_intent_guard(
                name,
                kwargs,
                user_prompt=user_prompt,
                acceptance_spec=eff_acceptance,
            )
            if guard_hit is not None:
                guard_reason, guard_detail = guard_hit
                console.print(f"\n  [bold red]✗ Blocked {name}:[/bold red] {guard_detail}\n")
                return json.dumps({
                    "success": False,
                    "error": guard_detail,
                    "error_type": "AUTHORIZATION_DENIED",
                    "reason": guard_reason,
                })

            from zelyr.engine.execution_policy import (
                authorized_policy_context,
                evaluate_direct_tool_policy_async,
            )
            from zelyr.engine.execution_ledger import _redact_sensitive_text
            from zelyr.tool_registry import resolve_tool_ring

            def _repl_confirm(pol_d: Any) -> bool:
                if eff_confirm_cb is not None:
                    return bool(eff_confirm_cb(pol_d))
                return self.confirm_policy_decision(pol_d)

            matched_repl_schema = next(
                (s for s in (payload.get("tools") or []) if isinstance(s, dict) and (s.get("function") or {}).get("name") == name),
                None,
            )
            reg_tool_repl = (
                eff_tool_registry.get_tool(name)
                if eff_tool_registry is not None and callable(getattr(eff_tool_registry, "get_tool", None))
                else None
            )
            pol_dec = await evaluate_direct_tool_policy_async(
                name,
                kwargs,
                tool_obj=reg_tool_repl,
                schema=matched_repl_schema,
                required_ring=resolve_tool_ring(name, tool=reg_tool_repl),
                auth_decision=decision,
                is_registered=bool(decision.allowed),
                is_external=bool(getattr(reg_tool_repl, "is_external", False) or str(name).startswith("ext__")),
                confirm_callback=_repl_confirm if (eff_confirm_cb is not None or sys.stdin.isatty()) else None,
                policy_engine=eff_pol_engine,
                policy_config=eff_pol_config,
                zelyr_config=getattr(self, "config", None),
                source_surface="cli.repl",
            )
            if not pol_dec.allowed:
                err_p = pol_dec.to_tool_error_payload()
                console.print(f"\n  [bold red]✗ Policy blocked {name}:[/bold red] {pol_dec.reason}\n")
                return json.dumps(err_p)

            hint = f"Executing {name}..."
            safe_args_str = _redact_sensitive_text(json.dumps(kwargs)) or "{}"
            console.print(f"\n  [tool.badge]⚡ Tool Dispatch:[/tool.badge] [tool.name]{name}[/tool.name] [dim]{safe_args_str}[/dim]")
            from zelyr.core.plugins import get_tier_timeout
            timeout = get_tier_timeout(name)
            if name in ("execute_command", "interact_with_browser") and "timeout" in kwargs:
                try:
                    timeout = max(timeout, min(float(kwargs["timeout"]), 300.0) + 5.0)
                except (TypeError, ValueError):
                    pass
            timeout_int = int(timeout)
            try:
                from zelyr.core.plugins import _executors as _repl_plugin_executors

                use_registry_exec = bool(
                    reg_tool_repl is not None
                    and eff_tool_registry is not None
                    and callable(getattr(eff_tool_registry, "execute_async", None))
                    and (getattr(reg_tool_repl, "is_external", False) or name not in _repl_plugin_executors)
                )
                with authorized_policy_context(pol_dec), console.status(f"  [#e0af68]{hint}[/#e0af68]", spinner="dots"):
                    if use_registry_exec:
                        exec_coro = eff_tool_registry.execute_async(
                            name,
                            caller_ring=eff_caller_ring,
                            allowed_tools=eff_allowed_tools,
                            **kwargs,
                        )
                    else:
                        exec_coro = original_execute(name, **kwargs)
                    res = await asyncio.wait_for(exec_coro, timeout=timeout)
            except (TimeoutError, asyncio.TimeoutError):
                err_dict = {
                    "success": False,
                    "status": "timed_out",
                    "timed_out": True,
                    "error": f"Tool execution timed out after {timeout_int}s. Try a faster Tier 1 command or verify active window.",
                }
                res = json.dumps(err_dict)
                console.print(f"  [bold red]✗ {name} timed out ({timeout_int}s)[/bold red]\n")
                return res

            # Summarize result cleanly (redacted), distinguishing success vs structured failure
            is_err_res = False
            if hasattr(res, "success") and getattr(res, "success") is False:
                is_err_res = True
            elif isinstance(res, dict) and (res.get("success") is False or res.get("status") in ("error", "failed", "rejected")):
                is_err_res = True
            elif isinstance(res, str):
                s_strip = res.strip()
                if s_strip.startswith("{") and s_strip.endswith("}"):
                    try:
                        p_res = json.loads(s_strip)
                        if isinstance(p_res, dict) and (p_res.get("success") is False or p_res.get("status") in ("error", "failed", "rejected")):
                            is_err_res = True
                    except Exception:
                        pass
            res_str = _redact_sensitive_text(str(res)) or ""
            short_res = res_str[:160] + "..." if len(res_str) > 160 else res_str
            turn_tool_events.append({
                "tool_name": name,
                "summary": _repl_tool_summary(kwargs),
                "arguments": dict(kwargs),
                "output": res_str,
            })
            if is_err_res:
                console.print(f"  [bold yellow]✗ {name} failed:[/bold yellow] [dim]{short_res}[/dim]\n")
            else:
                console.print(f"  [tool.output]✓ {name} completed:[/tool.output] [dim]{short_res}[/dim]\n")
            return res

        nat_orch.execute_tool = inline_execute_tool

        # 4. Stream tokens & manage collapsible reasoning
        show_thinking = getattr(self.config, "show_thinking", True)
        in_think = False
        think_source: Optional[str] = None
        thought_start_time: Optional[float] = None
        thought_token_count = 0
        last_thought_buffer: List[str] = []
        zelyr_header_printed = False
        full_content: List[str] = []
        tool_calls_emitted: List[Dict[str, Any]] = []

        def ensure_zelyr_header(for_thinking: bool = False) -> None:
            nonlocal zelyr_header_printed
            if not zelyr_header_printed:
                if for_thinking:
                    console.print("\n[#7aa2f7]◈ Zelyr:[/#7aa2f7]")
                else:
                    console.print("\n[#7aa2f7]◈ Zelyr:[/#7aa2f7] ", end="")
                    sys.stdout.flush()
                zelyr_header_printed = True

        def start_thought(source: str = "tag") -> None:
            nonlocal in_think, thought_start_time, think_source
            if not in_think:
                in_think = True
                think_source = source
                if thought_start_time is None:
                    thought_start_time = time.time()
                ensure_zelyr_header(for_thinking=True)
                if show_thinking:
                    console.print("[dim italic #7982a9]▾ Thinking:[/]")
                else:
                    sys.stdout.write(f"\r  \033[38;2;121;130;169m\033[3mThinking... ({thought_token_count} tokens)\033[0m")
                    sys.stdout.flush()

        def append_thought(text: str) -> None:
            nonlocal thought_token_count
            if not text:
                return
            last_thought_buffer.append(text)
            words = re.findall(r"\w+|[^\w\s]", text)
            thought_token_count += len(words) if words else (1 if text.strip() else 0)
            if show_thinking:
                sys.stdout.write(f"\033[38;2;121;130;169m\033[3m{text}\033[0m")
                sys.stdout.flush()
            else:
                sys.stdout.write(f"\r\033[K  \033[38;2;121;130;169m\033[3mThinking... ({thought_token_count} tokens)\033[0m")
                sys.stdout.flush()

        def end_thought() -> None:
            nonlocal in_think, think_source
            if in_think:
                in_think = False
                think_source = None
                elapsed = max(0.1, time.time() - (thought_start_time or time.time()))
                if show_thinking:
                    console.print("\n[dim #3b4261]───[/]\n")
                else:
                    sys.stdout.write("\r\033[K")
                    sys.stdout.flush()
                    console.print(f"[dim italic #7982a9]▾ Thought for {elapsed:.1f}s ({thought_token_count} tokens) [Ctrl+O to view][/]\n")

        def append_content(text: str) -> None:
            if not text:
                return
            if in_think:
                end_thought()
            ensure_zelyr_header(for_thinking=False)
            sys.stdout.write(f"\033[38;2;192;202;245m{text}")
            sys.stdout.flush()
            full_content.append(text)

        async def _consume_stream_pass() -> List[Dict[str, Any]]:
            pass_tool_calls: List[Dict[str, Any]] = []
            async for chunk in self.orchestrator.generate_stream(payload):
                usage_chunk = chunk.get("usage") if isinstance(chunk, dict) else None
                if isinstance(usage_chunk, dict):
                    for usage_key in ("prompt_tokens", "completion_tokens"):
                        try:
                            usage_val = int(usage_chunk.get(usage_key) or 0)
                        except (TypeError, ValueError):
                            usage_val = 0
                        if usage_val:
                            self._turn_usage[usage_key] += usage_val
                            self._turn_usage["_reported"] = True
                    prompt_details = usage_chunk.get("prompt_tokens_details") or {}
                    cached_val = usage_chunk.get("cached_tokens")
                    if cached_val is None and isinstance(prompt_details, dict):
                        cached_val = prompt_details.get("cached_tokens") or prompt_details.get("cache_read_input_tokens")
                    try:
                        cached_int = int(cached_val or 0)
                    except (TypeError, ValueError):
                        cached_int = 0
                    if cached_int:
                        self._turn_usage["cached_tokens"] += cached_int
                        self._turn_usage["_reported"] = True

                choices = chunk.get("choices", [])
                if not choices:
                    continue

                delta = choices[0].get("delta", {})

                # Tool calls capture
                if "tool_calls" in delta:
                    if in_think:
                        end_thought()
                    for tc in delta["tool_calls"]:
                        fn = tc.get("function", {})
                        if fn.get("name"):
                            norm_fn = dict(fn)
                            norm_fn["name"] = NativeOrchestrator.normalize_tool_name(fn["name"])
                            pass_tool_calls.append(norm_fn)
                            tool_calls_emitted.append(norm_fn)

                # Reasoning delta capture (field-based)
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    if not in_think:
                        start_thought(source="field")
                    append_thought(reasoning)
                elif in_think and think_source == "field":
                    end_thought()

                raw_content = delta.get("content", "")
                if raw_content:
                    if in_think and think_source == "field":
                        end_thought()

                    cursor = 0
                    while cursor < len(raw_content):
                        if not in_think:
                            if "<think>" in raw_content[cursor:]:
                                idx = raw_content.find("<think>", cursor)
                                before = raw_content[cursor:idx]
                                if before:
                                    append_content(before)
                                start_thought(source="tag")
                                cursor = idx + len("<think>")
                            else:
                                append_content(raw_content[cursor:])
                                break
                        else:
                            if "</think>" in raw_content[cursor:]:
                                idx = raw_content.find("</think>", cursor)
                                thought_chunk = raw_content[cursor:idx]
                                if thought_chunk:
                                    append_thought(thought_chunk)
                                end_thought()
                                cursor = idx + len("</think>")
                            else:
                                append_thought(raw_content[cursor:])
                                break
            return pass_tool_calls

        stream_failed = False
        self._turn_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "_reported": False,
        }
        try:
            active_budget = (
                self.orchestrator.resolve_budget(payload)
                if hasattr(self.orchestrator, "resolve_budget")
                else self.config.get_effective_execution_budget()
            )
            max_fallback_steps = int(getattr(active_budget, "max_orchestration_turns", getattr(self.orchestrator, "max_steps", 15)))
            terminal_stop_reasons = {
                "max_orchestration_turns_reached",
                "tool_call_budget_exceeded",
                "step_limit_reached",
                "task_timeout",
                "cancelled",
                "repeated_failure_loop",
                "no_progress_loop",
                "non_retryable_error",
                "recovery_budget_exceeded",
                "excessive_generation",
            }
            for step_idx in range(max_fallback_steps):
                pass_tcs = await _consume_stream_pass()
                cur_stop = getattr(getattr(self.orchestrator, "current_ledger", None), "stop_reason", None)
                if cur_stop in terminal_stop_reasons:
                    break
                if pass_tcs or not full_content:
                    break
                accumulated_text = "".join(full_content).strip()
                known_tools = self.orchestrator.get_known_tool_names(payload.get("tools"))
                fallback_tc = self.orchestrator.extract_first_tool_call(accumulated_text, known_tools)
                if not fallback_tc:
                    break
                fn_name = NativeOrchestrator.normalize_tool_name(
                    fallback_tc.get("function", {}).get("name") or fallback_tc.get("name")
                )
                fn_args = fallback_tc.get("function", {}).get("arguments") or fallback_tc.get("arguments", {})
                if not isinstance(fn_args, dict):
                    fn_args = {}
                tool_calls_emitted.append({"name": fn_name, "arguments": fn_args})
                full_content.clear()
                obs = await inline_execute_tool(fn_name, **fn_args)
                call_id = f"call_repl_fallback_{step_idx}"
                payload["messages"].append({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {"name": fn_name, "arguments": fn_args},
                    }],
                })
                payload["messages"].append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": fn_name,
                    "content": NativeOrchestrator.format_tool_observation(fn_name, obs),
                })

        except Exception as e:
            stream_failed = True
            err_str = str(e)
            if "ConnectionRefused" in err_str or "11434" in err_str or "ConnectError" in err_str:
                console.print(
                    "\n[error]✗ LLM Connection Failure:[/error] "
                    "Could not reach Ollama backend at "
                    f"{getattr(self.config, 'ollama_base_url', 'http://127.0.0.1:11434')}.\n"
                    "[dim]Remedy: Verify Ollama is running (`systemctl start ollama` or `ollama serve`).[/dim]\n"
                )
            elif "timeout" in err_str.lower():
                console.print(
                    "\n[error]✗ Model Inference Timeout:[/error] "
                    "The model provider did not respond within the allocated timeout window.\n"
                    "[dim]Remedy: Check model load status or try a smaller quantized model via /model.[/dim]\n"
                )
            else:
                console.print(f"\n[error]✗ LLM Execution Error:[/error] {e}\n")
        finally:
            if in_think:
                end_thought()
            # Reset formatting
            sys.stdout.write("\033[0m\n\n")
            sys.stdout.flush()
            nat_orch.execute_tool = original_execute

        # 5. Store accumulated reasoning trace for inspection / Ctrl+O
        if last_thought_buffer:
            self.last_thought = "".join(last_thought_buffer).strip()

        # 5b. Accumulate token usage for /usage (reported counts or deterministic estimate).
        if getattr(self, "session_usage", None) is None:
            self.session_usage = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "turns": 0,
                "estimated": False,
            }
        turn_usage = self._turn_usage or {}
        if not turn_usage.get("_reported"):
            est_prompt = 0
            for _msg in payload.get("messages", []):
                _content = _msg.get("content", "")
                if isinstance(_content, str):
                    est_prompt += max(1, len(_content) // 4)
            turn_usage = {
                "prompt_tokens": est_prompt,
                "completion_tokens": max(0, len("".join(full_content)) // 4),
                "cached_tokens": 0,
            }
        for _key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
            try:
                self.session_usage[_key] += max(0, int(turn_usage.get(_key) or 0))
            except (TypeError, ValueError):
                pass
        self.session_usage["turns"] += 1
        self.session_usage["estimated"] = bool(self.session_usage.get("estimated")) or not bool(
            (self._turn_usage or {}).get("_reported")
        )

        # 6. Persist assistant output to SessionManager and DB
        final_text = "".join(full_content).strip()
        if final_text:
            self.session_mgr.append_message(
                self.session_id,
                "assistant",
                final_text,
                tool_calls=tool_calls_emitted if tool_calls_emitted else None,
            )
            add_message(
                self.session_id,
                "assistant",
                final_text,
                tool_calls_emitted if tool_calls_emitted else None,
            )

        # 6b. Record structured transcript for /copy and Ctrl+Y.
        turn_record: Optional[Dict[str, Any]] = None
        try:
            turn_record = {
                "user": str(user_prompt or "").strip(),
                "thinking": "".join(last_thought_buffer).strip(),
                "tools": list(turn_tool_events),
                "response": final_text,
            }
            self.turn_transcripts.append(turn_record)
        except Exception:
            turn_record = None

        self._save_project_state()

        # 7. Display concise post-turn execution budget & verification telemetry when tools ran or budget stopped turn
        b_rep = self.get_budget_status()
        b_use = b_rep.get("usage") or {}
        b_lim = b_rep.get("configured_limits") or {}
        b_stop = b_rep.get("stop_reason") or "completed"
        if b_use.get("tool_calls", 0) > 0 or b_use.get("rejected_tool_calls", 0) > 0 or b_stop not in ("completed", "idle"):
            console.print(
                f"[dim]  [budget] turns={b_use.get('orchestration_turns', 0)}/{b_lim.get('max_orchestration_turns', 15)} · "
                f"model_reqs={b_use.get('model_requests', 0)} · "
                f"tool_calls={b_use.get('tool_calls', 0)}/{b_lim.get('max_tool_calls', 25)} "
                f"(failed={b_use.get('failed_tool_calls', 0)}, rejected={b_use.get('rejected_tool_calls', 0)}) · "
                f"recoveries={b_use.get('recovery_attempts', 0)}/{b_lim.get('max_recovery_attempts', 6)} · "
                f"stop={b_stop} · verification={b_rep.get('verification_status', 'not_verified')}[/dim]\n"
            )

        if not stream_failed and turn_record is not None:
            try:
                from zelyr.engine.skills_and_memory import format_learn_hint, should_suggest_learn

                suggested_slug = should_suggest_learn(turn_record)
                if suggested_slug:
                    self.last_suggested_learn_slug = suggested_slug
                    console.print(f"[dim]  {format_learn_hint(suggested_slug)}[/dim]\n", soft_wrap=True)
            except Exception:
                pass

    async def start_services(self) -> None:
        """Eagerly starts background services including WebExtension bridge."""
        from zelyr.tools.browser_extension import get_bridge
        self.bridge = get_bridge()
        try:
            await self.bridge.start_server()
            # Keep an active reference to prevent GC
            self._bridge_server = self.bridge.server
        except Exception as exc:
            console.print(f"[dim yellow]⚠️ Warning: Failed to bind WebExtension bridge on 41144: {exc}[/dim yellow]")

    async def do_exit(self) -> None:
        """Performs cleanup and graceful teardown of background services."""
        if hasattr(self, "session_id") and self.session_id:
            try:
                from zelyr.memory.promotion import promote_session_facts
                promote_session_facts(self.session_id)
            except Exception:
                pass

        if hasattr(self, "bridge") and self.bridge:
            await self.bridge.stop_server()
            self._bridge_server = None

    async def run_loop(self) -> None:
        """Main non-blocking interactive loop."""
        clear_screen()
        await self.start_services()
        self.print_banner()

        try:
            while self.is_running:
                try:
                    # Prompt with Soft Blue glyph #7aa2f7
                    prompt_text = FormattedText([
                        ("class:prompt-glyph", "❯ "),
                    ])
                    user_input = await asyncio.to_thread(self.prompt_session.prompt, prompt_text)
                    user_input = user_input.strip()

                    if not user_input:
                        continue

                    if user_input.startswith("/"):
                        if self.handle_command(user_input):
                            continue

                    try:
                        try:
                            from zelyr.engine import wiring

                            wiring.emit("ui.send.clicked", {"source": "repl"})
                        except Exception:
                            pass
                        turn_task = asyncio.create_task(self.stream_response(user_input))
                        self._current_task = turn_task
                        await turn_task
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        if not turn_task.done():
                            turn_task.cancel()
                            try:
                                await turn_task
                            except (asyncio.CancelledError, KeyboardInterrupt):
                                pass
                        console.print("\n[dim yellow]⚡ Turn interrupted by user (Ctrl+C). Prior conversation context preserved.[/dim yellow]\n")
                    finally:
                        self._current_task = None

                except (KeyboardInterrupt, EOFError):
                    console.print("\n[dim]Session closed.[/dim]")
                    break
                except Exception as e:
                    console.print(f"[error]Error: {e}[/error]")
        finally:
            await self.do_exit()


def run_repl(session_id: Optional[str] = None) -> None:
    """Synchronous entry point for the inline REPL."""
    repl = InlineRepl(session_id=session_id)
    asyncio.run(repl.run_loop())


if __name__ == "__main__":
    run_repl()
