"""Focused tests for the modern Zelyr full-screen TUI wiring."""

from __future__ import annotations

import asyncio
import io
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zelyr.cli import tui as tui_mod
from zelyr.cli.repl import COMMANDS
from zelyr.cli.tui import (
    confirm_policy_decision_ui,
    create_tui_app,
    format_thought_duration,
    format_zelyr_turn,
    format_tool_strip,
    format_tool_done,
    format_you_turn,
    render_thinking_block,
    toggle_thinking_display,
)

REPO = Path(__file__).resolve().parents[1]


class _FakeApp:
    def __init__(self) -> None:
        self.invalidated = 0
        self.focused = None
        self.exited = False

        class _Layout:
            def focus(self, widget: Any) -> None:
                self_outer.focused = widget

        outer = self
        self_outer = self
        self.layout = _Layout()

    def invalidate(self) -> None:
        self.invalidated += 1

    def exit(self) -> None:
        self.exited = True

    def create_background_task(self, coro: Any) -> Any:
        try:
            coro.close()
        except Exception:
            pass
        return None


def _confirmation(tool_id: str = "execute_command") -> Any:
    return SimpleNamespace(
        tool_id=tool_id,
        risk_level=SimpleNamespace(value="privileged"),
        normalized_arguments={"action": "run", "command": "echo smoke"},
        rule_ids=["risk:privileged_or_ring0"],
        arg_digest="0123456789abcdef" * 2,
    )


def _find_input_buffer(container: Any, seen: set[int] | None = None) -> Any:
    if seen is None:
        seen = set()
    if id(container) in seen:
        return None
    seen.add(id(container))
    control = getattr(container, "content", None)
    buffer = getattr(control, "buffer", None)
    if buffer is not None and getattr(buffer, "accept_handler", None) is not None:
        return buffer
    if control is not None:
        found = _find_input_buffer(control, seen)
        if found is not None:
            return found
    for child in getattr(container, "children", None) or []:
        found = _find_input_buffer(child, seen)
        if found is not None:
            return found
    return None


def test_tui_layout_compact_header_footer_and_required_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        app = create_tui_app()
        return app

    app = asyncio.run(_build())
    main_body = app.layout.container.content
    assert len(main_body.children) == 4
    header, history, composer, footer = main_body.children
    input_buffer = app.current_buffer
    assert header.height == 1
    input_buffer = app.current_buffer
    assert input_buffer is not None
    assert footer.height == 1
    assert history.content.buffer.read_only() is True
    assert input_buffer.accept_handler is not None

    def _plain(value: Any) -> str:
        raw = getattr(value, "value", value)
        if isinstance(raw, (list, tuple)):
            return "".join(str(part[1]) if isinstance(part, tuple) else str(part) for part in raw)
        return re.sub(r"<[^>]+>", "", str(raw))

    header_text = _plain(header.content.text())
    assert "Z." in header_text
    assert "Zelyr" in header_text
    assert "32k" in header_text
    assert "local-first" not in header_text
    assert "conservative" not in header_text
    assert "[ ●" not in header_text
    assert "██████" not in header_text
    footer_text = _plain(footer.content.text())
    assert "ChienGPT:" in footer_text
    assert "t:0/15" in footer_text
    assert "tool:0/25" in footer_text
    assert "/status" not in footer_text

    required = {"/help", "/status", "/progress", "/model", "/context", "/skills", "/policy", "/undo", "/doctor", "/exit"}
    assert required.issubset(set(COMMANDS))
    assert required.issubset(set(tui_mod.COMMAND_REGISTRY))


def test_tui_slash_command_dispatch_and_thinking_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _build():
        app = create_tui_app()
        return app

    app = asyncio.run(_build())
    main_body = app.layout.container.content
    header, history, composer, footer = main_body.children
    history_buf = history.content.buffer
    input_buffer = app.current_buffer
    accept = input_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    # /help
    accept(SimpleNamespace(text="/help"))
    assert "[Commands]" in history_buf.text

    # /status
    accept(SimpleNamespace(text="/status"))
    assert "[Status]" in history_buf.text
    assert "session=" in history_buf.text

    # /progress
    accept(SimpleNamespace(text="/progress"))
    assert "[Progress]" in history_buf.text

    # /model opens the model modal without touching the network.
    accept(SimpleNamespace(text="/model"))
    assert tui_mod.MODAL_VISIBLE is True
    assert tui_mod.active_modal == "model"

    # Ctrl+O thinking toggle
    before = tui_mod.THINKING_EXPANDED
    after = toggle_thinking_display()
    assert after is (not before)
    toggle_thinking_display()


def test_tui_policy_confirmation_approve_deny_and_session_allow() -> None:
    allowlist: set[str] = set()
    assert confirm_policy_decision_ui(
        _confirmation(),
        session_allowlist=allowlist,
        input_fn=lambda prompt: "y",
        isatty_fn=lambda: True,
    ) is True
    assert allowlist == set()

    assert confirm_policy_decision_ui(
        _confirmation("shell"),
        session_allowlist=allowlist,
        input_fn=lambda prompt: "n",
        isatty_fn=lambda: True,
    ) is False

    assert confirm_policy_decision_ui(
        _confirmation("manage_workspace_file"),
        session_allowlist=allowlist,
        input_fn=lambda prompt: "a",
        isatty_fn=lambda: True,
    ) is True
    assert "manage_workspace_file" in allowlist

    # Session allowlist short-circuits without stdin.
    assert confirm_policy_decision_ui(
        _confirmation("manage_workspace_file"),
        session_allowlist=allowlist,
        input_fn=lambda prompt: (_ for _ in ()).throw(AssertionError("must not prompt")),
        isatty_fn=lambda: True,
    ) is True

    # Non-TTY fails closed without calling input().
    assert confirm_policy_decision_ui(
        _confirmation("shell"),
        session_allowlist=set(),
        input_fn=lambda prompt: (_ for _ in ()).throw(AssertionError("must not prompt")),
        isatty_fn=lambda: False,
    ) is False


@pytest.mark.integration
def test_non_tty_and_plain_repl_fallback_do_not_hang(tmp_path: Path) -> None:
    env = dict(os.environ)
    env.update({
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
        "XDG_DATA_HOME": str(tmp_path / ".local" / "share"),
        "ZELYR_CONFIG_DIR": str(tmp_path / ".config" / "zelyr"),
        "ZELYR_TESTING": "1",
    })
    res = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "repl", "--plain"],
        cwd=str(REPO),
        env=env,
        input="/exit\n",
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert res.returncode == 0, res.stderr
    combined = (res.stdout or "") + (res.stderr or "")
    assert "Traceback" not in combined


def test_tui_header_and_footer_are_width_safe_at_64_80_150(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    header, history, composer, footer = app.layout.container.content.children

    class _Size:
        def __init__(self, cols: int) -> None:
            self.columns = cols
            self.rows = 24

    class _Output:
        def __init__(self, cols: int) -> None:
            self._size = _Size(cols)

        def get_size(self) -> _Size:
            return self._size

    class _SizedApp(_FakeApp):
        def __init__(self, cols: int) -> None:
            super().__init__()
            self.output = _Output(cols)

    def _plain(value: Any) -> str:
        raw = getattr(value, "value", value)
        if isinstance(raw, (list, tuple)):
            return "".join(str(part[1]) if isinstance(part, tuple) else str(part) for part in raw)
        return re.sub(r"<[^>]+>", "", str(raw))

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    for cols in (64, 80, 150):
        sized = _SizedApp(cols)
        monkeypatch.setattr(tui_mod, "get_app", lambda: sized)
        header_lines = _plain(header.content.text()).splitlines()
        footer_line = _plain(footer.content.text())
        assert all(len(line) <= cols - 1 for line in header_lines)
        assert len(footer_line) <= cols - 1
        # The full short session ID lives in the top bar, never truncated to 'session_'.
        assert "session_" in header_lines[0]
        assert len(header_lines[0].split("session_", 1)[1].split()[0]) >= 10

    empty_text = str(history.content.buffer.text)
    assert "Zelyr." in empty_text
    assert "Your AI. Your machine. Your rules." in empty_text
    assert "/model · /context · /help · ctrl+o thinking" in empty_text
    assert "local-first" not in empty_text
    assert "[ ● Models:" not in empty_text


def test_tui_zelyr_org_turn_and_execution_tree_formatting() -> None:
    """User/assistant turns and tool tree rows match the zelyr.org preview."""
    assert "you ›" in format_you_turn("Build the service")
    assert "Zelyr. ›" in format_zelyr_turn("Done.")
    row = format_tool_strip("search_code", {"query": "status"}, status="success", duration_ms=42)
    assert "├ tool" in row
    assert "search_code" in row
    assert "✓" in row
    assert "42ms" in row
    assert "└ done" in format_tool_done(1)


def test_tui_context_command_updates_active_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The /context command reports and mutates the live active context size."""
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    cfg.ollama_num_ctx = 32768
    monkeypatch.setattr(cfg, "save", lambda: None)
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    main_body = app.layout.container.content
    header, history, composer, footer = main_body.children
    history_buf = history.content.buffer
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    def _plain(value: Any) -> str:
        raw = getattr(value, "value", value)
        if isinstance(raw, (list, tuple)):
            return "".join(str(part[1]) if isinstance(part, tuple) else str(part) for part in raw)
        return re.sub(r"<[^>]+>", "", str(raw))

    accept(SimpleNamespace(text="/context"))
    assert tui_mod.CONTEXT_CARD_LINES is not None
    card_text = "".join(text for _style, text in tui_mod.CONTEXT_CARD_LINES)
    assert "Context Usage" in card_text
    assert "32,768" in card_text
    tui_mod.close_context_card()

    accept(SimpleNamespace(text="/context 64k"))
    assert cfg.ollama_num_ctx == 65536
    assert tui_mod.CURRENT_NUM_CTX == 65536
    assert "65,536 tokens (64k)" in history_buf.text
    assert "64k" in _plain(header.content.text())

    accept(SimpleNamespace(text="/context not-a-size"))
    assert "Usage: /context" in history_buf.text


def test_tui_command_palette_order_and_obsidian_style(monkeypatch: pytest.MonkeyPatch) -> None:
    """The slash palette is curated and uses the lifted obsidian/lavender style."""
    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    style = app.style

    expected = (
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
    document = SimpleNamespace(text_before_cursor="/")
    completions = list(tui_mod.SlashCommandCompleter().get_completions(document, None))
    assert tuple(c.text for c in completions) == expected
    assert "/cwd" not in {c.text for c in completions}
    assert "/ver" not in {c.text for c in completions}
    assert "/copy" not in {c.text for c in completions}
    assert "/copymode" in {c.text for c in completions}
    assert "/routine" in {c.text for c in completions}
    assert all(c.display_meta_text for c in completions)

    # Default TUI mode is transparent (bg:default); opaque fallback keeps obsidian fills.
    assert style.get_attrs_for_style_str("class:canvas").bgcolor == "default"
    assert style.get_attrs_for_style_str("class:header").bgcolor == "default"
    assert style.get_attrs_for_style_str("class:composer").bgcolor == "default"
    assert style.get_attrs_for_style_str("class:border").color == "33364d"
    assert style.get_attrs_for_style_str("class:text").color == "e6e6f0"
    assert style.get_attrs_for_style_str("class:muted").color == "9a9ab2"

    opaque_style = tui_mod._build_tui_style(transparent=False)
    assert opaque_style.get_attrs_for_style_str("class:canvas").bgcolor == "11121a"
    assert opaque_style.get_attrs_for_style_str("class:header").bgcolor == "11121a"
    assert opaque_style.get_attrs_for_style_str("class:composer").bgcolor == "191a26"

    menu = opaque_style.get_attrs_for_style_str("class:completion-menu.completion")
    selected = style.get_attrs_for_style_str("class:completion-menu.completion.current")
    meta = opaque_style.get_attrs_for_style_str("class:completion-menu.meta.completion")
    meta_selected = style.get_attrs_for_style_str("class:completion-menu.meta.completion.current")
    assert menu.bgcolor == "191a26"
    assert selected.bgcolor == "26233a"
    assert selected.color == "a78bfa"
    assert selected.bold
    assert meta.bgcolor == "191a26"
    assert meta_selected.bgcolor == "26233a"
    assert selected.bgcolor != menu.bgcolor
    assert style.get_attrs_for_style_str("class:scrollbar.background").bgcolor == "default"
    assert opaque_style.get_attrs_for_style_str("class:scrollbar.background").bgcolor == "191a26"
    assert style.get_attrs_for_style_str("class:scrollbar.button").bgcolor == "33364d"


def test_tui_context_persists_and_upgrades_legacy_8192(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy 8K configs lift to 32K, and /context writes the chosen size back."""
    import json

    import zelyr.config as config_mod
    from zelyr.config import ZelyrConfig

    monkeypatch.delenv("ZELYR_NUM_CTX", raising=False)
    monkeypatch.delenv("AXIOM_NUM_CTX", raising=False)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"num_ctx": 8192}), encoding="utf-8")

    cfg = ZelyrConfig.load(config_path)
    assert cfg.ollama_num_ctx == 32768

    # An explicit env pin remains the authoritative 8K selection.
    monkeypatch.setenv("ZELYR_NUM_CTX", "8192")
    pinned = ZelyrConfig.load(config_path)
    assert pinned.ollama_num_ctx == 8192
    monkeypatch.delenv("ZELYR_NUM_CTX", raising=False)

    monkeypatch.setattr(config_mod, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    main_body = app.layout.container.content
    header, history, composer, footer = main_body.children
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/context 64k"))
    assert cfg.ollama_num_ctx == 65536
    assert tui_mod.CURRENT_NUM_CTX == 65536
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["ollama_num_ctx"] == 65536

    def _plain(value: Any) -> str:
        raw = getattr(value, "value", value)
        if isinstance(raw, (list, tuple)):
            return "".join(str(part[1]) if isinstance(part, tuple) else str(part) for part in raw)
        return re.sub(r"<[^>]+>", "", str(raw))

    assert "64k" in _plain(header.content.text())


def test_thinking_block_streaming_and_completed_states() -> None:
    """Thinking starts as a clean live header, then becomes a compact thought summary."""
    live = render_thinking_block(
        "The user wants a direct answer.",
        1.2,
        0,
        expanded=True,
        streaming=True,
    )
    assert "│ Thinking... 1.2s" in live
    assert "The user wants a direct answer." in live
    assert "│ Thinking... 1.2sThe" not in live
    assert "───" not in live

    completed = render_thinking_block(
        "The user wants a direct answer.",
        1.2,
        7,
        expanded=True,
        streaming=False,
    )
    assert "▾ Thought for 1.2s, 7 tokens" in completed
    assert "│ The user wants a direct answer." in completed
    assert "───" not in completed

    collapsed = render_thinking_block(
        "The user wants a direct answer.",
        12.4,
        7,
        expanded=False,
        streaming=False,
    )
    assert "▸ Thought for 12s, 7 tokens" in collapsed
    assert "The user wants a direct answer." not in collapsed
    assert format_thought_duration(0.84) == "0.8s"


def test_tui_conversation_lifecycle_autosave_title_switch_and_project_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_TITLE", "New Conversation")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])

    from zelyr.config import ZelyrConfig
    from zelyr.db.memory import (
        add_message,
        get_all_sessions,
        get_session,
        get_session_messages,
        set_session_project_state,
    )
    from zelyr.engine.task_progress import TaskProgressTracker

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    first_id = tui_mod.CURRENT_SESSION_ID
    add_message(first_id, "user", "Refactor the auth middleware")
    add_message(first_id, "assistant", "I will break this into safe steps.")
    tracker = TaskProgressTracker()
    tracker.set_objective("Auth refactor")
    tracker.upsert_milestone("m1", "Extract middleware", status="completed")
    tracker.upsert_milestone("m2", "Add tests", status="pending")
    set_session_project_state(first_id, tracker.to_dict())

    accept(SimpleNamespace(text="/save Auth Refactor"))
    record = get_session(first_id)
    assert record and record["title"] == "Auth Refactor"

    accept(SimpleNamespace(text="/new Scratch"))
    second_id = tui_mod.CURRENT_SESSION_ID
    assert second_id != first_id
    add_message(second_id, "user", "Second conversation")

    accept(SimpleNamespace(text="/switch Auth Refactor"))
    assert tui_mod.CURRENT_SESSION_ID == first_id
    assert "Refactor the auth middleware" in history.content.buffer.text
    assert "project" in history.content.buffer.text.lower()

    accept(SimpleNamespace(text="/conversations"))
    assert tui_mod.active_modal == "conversations"
    assert any(item.get("title") == "Auth Refactor" for item in tui_mod.CONVERSATIONS)
    tui_mod.MODAL_VISIBLE = False
    tui_mod.active_modal = None

    accept(SimpleNamespace(text="/delete Auth Refactor"))
    assert all(item["id"] != first_id for item in get_all_sessions())
    assert tui_mod.CURRENT_SESSION_ID != first_id


def test_tui_required_keyboard_shortcuts_are_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
    keys = {str(binding.keys) for binding in app.key_bindings.bindings}
    for expected in ("c-n", "c-g", "c-t", "c-o", "c-p", "c-l", "c-m", "c-d", "c-y", "f2", "pageup", "pagedown"):
        assert any(expected in key for key in keys), (expected, keys)


def test_tui_thinking_stream_transitions_and_ctrl_o_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_TITLE", "New Conversation")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])
    monkeypatch.setattr(tui_mod, "THINKING_EXPANDED", False)

    from zelyr.config import ZelyrConfig
    import zelyr.agents.native_orchestrator as nat_mod

    class _FakeOrchestrator:
        def __init__(self, *args, **kwargs):
            self.allowed_tools = None
            self.current_ledger = None

        async def generate_stream(self, payload):
            yield {"choices": [{"delta": {"reasoning_content": "First"}}]}
            yield {"choices": [{"delta": {"reasoning_content": " second"}}]}
            yield {"choices": [{"delta": {"content": "Answer."}, "finish_reason": "stop"}]}

    monkeypatch.setattr(nat_mod, "NativeOrchestrator", _FakeOrchestrator)
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    loop = asyncio.new_event_loop()
    try:
        class _LoopApp(_FakeApp):
            def create_background_task(self, coro):
                self.task = loop.create_task(coro)
                return self.task

        fake_app = _LoopApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
        accept(SimpleNamespace(text="Explain the mechanism briefly"))
        loop.run_until_complete(fake_app.task)
    finally:
        loop.close()

    text = history.content.buffer.text
    assert "▸ Thought for" in text
    assert "First second" not in text
    assert "│ Thinking... 0.0sFirst" not in text
    assert "Answer." in text
    assert "───" not in text

    binding = next(b for b in app.key_bindings.bindings if "c-o" in str(b.keys))
    binding.handler(SimpleNamespace(app=fake_app))
    text = history.content.buffer.text
    assert "▾ Thought for" in text
    assert "│ First second" in text
    binding.handler(SimpleNamespace(app=fake_app))
    assert "First second" not in history.content.buffer.text


def test_tui_esc_and_ctrl_c_cancel_active_generation_without_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])

    from zelyr.config import ZelyrConfig
    import zelyr.agents.native_orchestrator as nat_mod

    class _SlowOrchestrator:
        def __init__(self, *args, **kwargs):
            self.allowed_tools = None
            self.current_ledger = None

        async def generate_stream(self, payload):
            yield {"choices": [{"delta": {"reasoning_content": "Still thinking"}}]}
            await asyncio.sleep(60)
            yield {"choices": [{"delta": {"content": "never"}}]}

    monkeypatch.setattr(nat_mod, "NativeOrchestrator", _SlowOrchestrator)
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    loop = asyncio.new_event_loop()
    try:
        class _LoopApp(_FakeApp):
            def create_background_task(self, coro):
                self.task = loop.create_task(coro)
                return self.task

        fake_app = _LoopApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
        accept(SimpleNamespace(text="Keep thinking until stopped"))
        loop.run_until_complete(asyncio.sleep(0.05))
        assert not fake_app.task.done()
        c_c = next(b for b in app.key_bindings.bindings if "c-c" in str(b.keys))
        c_c.handler(SimpleNamespace(app=fake_app))
        loop.run_until_complete(asyncio.gather(fake_app.task, return_exceptions=True))
        assert fake_app.exited is False
        assert "│ generation stopped" in history.content.buffer.text
        assert tui_mod.CONVERSATIONS is not None
        # Idle Ctrl+C exits cleanly.
        c_c.handler(SimpleNamespace(app=fake_app))
        assert fake_app.exited is True
    finally:
        loop.close()


def test_tui_auto_scroll_history_copy_and_mouse_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])
    monkeypatch.setattr(tui_mod, "RESPONSE_HISTORY", ["copy target"])

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "copy_text_to_clipboard", lambda text: "test-clipboard")

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    input_buffer = app.current_buffer
    history = app.layout.container.content.children[1]
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    assert tui_mod.update_auto_scroll(0, 100) is False
    assert tui_mod.update_auto_scroll(100, 100) is True

    tui_mod.PROMPT_HISTORY_STRINGS[:] = ["first prompt"]
    tui_mod.PROMPT_HISTORY_INDEX = 1
    input_buffer.text = "draft"
    up_binding = next(
        b for b in app.key_bindings.bindings
        if "Keys.Up" in str(b.keys) and "Keys.Escape" not in str(b.keys)
    )
    up_binding.handler(SimpleNamespace(app=fake_app))
    assert "first prompt" in input_buffer.text

    monkeypatch.setattr(tui_mod, "MOUSE_CAPTURE", True)
    f2_binding = next(b for b in app.key_bindings.bindings if "Keys.F2" in str(b.keys))
    f2_binding.handler(SimpleNamespace(app=fake_app))
    assert tui_mod.MOUSE_CAPTURE is False

    c_y_binding = next(b for b in app.key_bindings.bindings if "c-y" in str(b.keys))
    c_y_binding.handler(SimpleNamespace(app=fake_app))
    assert "Copied response to clipboard" in history.content.buffer.text


def test_tui_backspace_is_not_conversations_hotkey(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    keys = {str(binding.keys) for binding in app.key_bindings.bindings}
    assert not any("ControlH" in key or "c-h" in key for key in keys)
    assert any("c-g" in key for key in keys)

    input_buffer = app.current_buffer
    input_buffer.text = "abc"
    input_buffer.cursor_position = len(input_buffer.text)
    input_buffer.delete_before_cursor()
    assert input_buffer.text == "ab"
    assert tui_mod.active_modal != "conversations"


def test_tui_settings_modal_alt_hjkl_navigation_and_modeless_emacs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "SETTINGS_INDEX", 0)
    from zelyr.config import ZelyrConfig
    from prompt_toolkit.enums import EditingMode
    from prompt_toolkit.keys import Keys

    cfg = ZelyrConfig()
    cfg.vim_mode = False
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    assert app.editing_mode == EditingMode.EMACS
    main_body = app.layout.container.content
    composer = main_body.children[2]
    subbar = composer.children[3]

    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
    accept(SimpleNamespace(text="/settings"))
    assert tui_mod.active_modal == "settings"
    assert "Settings" in str(tui_mod.get_modal_title())
    subbar_text = "".join(text for _, text in subbar.content.text())
    assert "[INSERT]" not in subbar_text
    assert "[NORMAL]" not in subbar_text

    modal_control = next(
        control for control in app.layout.find_all_controls()
        if getattr(control, "key_bindings", None) is not None
        and any("Keys.Escape" in str(b.keys) for b in control.key_bindings.bindings)
    )
    bindings = modal_control.key_bindings.bindings

    def _modal_key(letter: str):
        return next(b for b in bindings if b.keys == (Keys.Escape, letter.lower()))

    tui_mod.SETTINGS_INDEX = 0
    _modal_key("J").handler(SimpleNamespace(app=fake_app))
    assert tui_mod.SETTINGS_INDEX == 1
    _modal_key("K").handler(SimpleNamespace(app=fake_app))
    assert tui_mod.SETTINGS_INDEX == 0

    _modal_key("L").handler(SimpleNamespace(app=fake_app))
    assert cfg.vim_mode is True
    assert app.editing_mode == EditingMode.EMACS
    saved_cfg = (tmp_path / "config" / "zelyr" / "config.json").read_text(encoding="utf-8")
    assert '"vim_mode": true' in saved_cfg
    _modal_key("H").handler(SimpleNamespace(app=fake_app))
    assert cfg.vim_mode is False

    # Esc closes the modal cleanly and never traps the composer in NORMAL mode.
    esc_binding = next(
        b for b in bindings
        if b.handler.__name__ == "_model_escape"
    )
    esc_binding.handler(SimpleNamespace(app=fake_app))
    assert tui_mod.active_modal is None


def test_tui_alt_hjkl_composer_cursor_and_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    from zelyr.config import ZelyrConfig
    from prompt_toolkit.keys import Keys

    cfg = ZelyrConfig()
    cfg.vim_mode = True
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
    buf = app.current_buffer
    bindings = app.key_bindings.bindings

    def _key(letter: str):
        return next(b for b in bindings if b.keys == (Keys.Escape, letter.lower()))

    buf.text = "abc"
    buf.cursor_position = len(buf.text)
    _key("H").handler(SimpleNamespace(app=fake_app))
    assert buf.cursor_position == 2
    _key("L").handler(SimpleNamespace(app=fake_app))
    assert buf.cursor_position == 3

    tui_mod.PROMPT_HISTORY_STRINGS[:] = ["first prompt"]
    tui_mod.PROMPT_HISTORY_INDEX = 1
    buf.text = "draft"
    _key("K").handler(SimpleNamespace(app=fake_app))
    assert buf.text == "first prompt"
    _key("J").handler(SimpleNamespace(app=fake_app))
    assert buf.text == "draft"


def test_tui_alt_hjkl_csiu_sequences_decode_to_escape_pairs() -> None:
    """Kitty/Ghostty/WezTerm/Foot CSI-u Alt sequences map to ESC+key."""
    from prompt_toolkit.input.vt100_parser import Vt100Parser
    from prompt_toolkit.keys import Keys

    import zelyr.cli.terminal_keys  # noqa: F401

    expected = {
        "\x1b[104;3u": (Keys.Escape, "h"),
        "\x1b[72;3u": (Keys.Escape, "H"),
        "\x1b[106;3u": (Keys.Escape, "j"),
        "\x1b[74;3u": (Keys.Escape, "J"),
        "\x1b[107;3u": (Keys.Escape, "k"),
        "\x1b[75;3u": (Keys.Escape, "K"),
        "\x1b[108;3u": (Keys.Escape, "l"),
        "\x1b[76;3u": (Keys.Escape, "L"),
    }
    for sequence, expected_pair in expected.items():
        captured: list[Any] = []
        parser = Vt100Parser(lambda key: captured.append(key.key))
        parser.feed(sequence)
        parser.flush()
        assert tuple(captured) == expected_pair


def test_tui_alt_hjkl_bindings_are_eager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    from prompt_toolkit.keys import Keys

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()

    for letter in ("h", "H", "j", "J", "k", "K", "l", "L"):
        binding = next(
            b for b in app.key_bindings.bindings
            if b.keys == (Keys.Escape, letter)
        )
        assert binding.eager(), f"Alt+{letter} must be eager to beat TextArea"

    # A single eager Escape binding is intentionally gated: it only fires when
    # the slash menu or an overlay card is open, so Alt+key chords still work
    # during normal typing.
    standalone_escape = [
        b for b in app.key_bindings.bindings if b.keys == (Keys.Escape,)
    ]
    assert standalone_escape
    assert any(b.eager() and not b.filter() for b in standalone_escape)


def test_tui_copy_mode_response_and_all_transcripts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])
    monkeypatch.setattr(tui_mod, "RESPONSE_HISTORY", [])
    monkeypatch.setattr(
        tui_mod,
        "TURN_TRANSCRIPTS",
        [{
            "user": "list the repo",
            "thinking": "Need a directory listing",
            "tools": [{
                "tool_name": "execute_command",
                "summary": "ls -la",
                "arguments": {"command": "ls -la"},
                "output": "total 0\ndrwxr-xr-x",
            }],
            "response": "Here are the files.",
        }],
    )

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    cfg.copy_mode = "response"
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    copied: list[str] = []
    monkeypatch.setattr(tui_mod, "copy_text_to_clipboard", lambda text: copied.append(text) or "test-clipboard")

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    c_y_binding = next(b for b in app.key_bindings.bindings if "c-y" in str(b.keys))
    c_y_binding.handler(SimpleNamespace(app=fake_app))
    assert copied[-1] == "Here are the files."
    assert "Copied response to clipboard" in history.content.buffer.text

    accept(SimpleNamespace(text="/copymode all"))
    assert cfg.copy_mode == "all"
    assert "Everything (incl. tools)" in history.content.buffer.text

    accept(SimpleNamespace(text="/copy"))
    assert "You: list the repo" in copied[-1]
    assert "[Tool] execute_command: ls -la" in copied[-1]
    assert "total 0" in copied[-1]
    assert "Zelyr: Here are the files." in copied[-1]
    assert "Copied full turn (incl. tools) to clipboard" in history.content.buffer.text

    # Per-invocation override wins over the persisted setting.
    accept(SimpleNamespace(text="/copy --response"))
    assert copied[-1] == "Here are the files."


def test_tui_settings_copy_mode_row_toggles_and_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "SETTINGS_INDEX", 0)

    from prompt_toolkit.keys import Keys

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    cfg.copy_mode = "response"
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/settings"))
    assert tui_mod.active_modal == "settings"
    assert "Copy Mode" in str(tui_mod.get_modal_content())

    modal_control = next(
        control for control in app.layout.find_all_controls()
        if getattr(control, "key_bindings", None) is not None
        and any("Keys.Escape" in str(b.keys) for b in control.key_bindings.bindings)
    )
    l_binding = next(
        b for b in modal_control.key_bindings.bindings
        if b.keys == (Keys.Escape, "l")
    )
    tui_mod.SETTINGS_INDEX = 9
    l_binding.handler(SimpleNamespace(app=fake_app))
    assert cfg.copy_mode == "all"
    saved_cfg = (tmp_path / "config" / "zelyr" / "config.json").read_text(encoding="utf-8")
    assert '"copy_mode": "all"' in saved_cfg

    h_binding = next(
        b for b in modal_control.key_bindings.bindings
        if b.keys == (Keys.Escape, "h")
    )
    h_binding.handler(SimpleNamespace(app=fake_app))
    assert cfg.copy_mode == "response"


def test_tui_settings_active_preset_row_applies_and_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cycling /settings → Active Preset switches model/context/URL and persists the choice."""
    import json
    import stat

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "SETTINGS_INDEX", 0)
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)

    from prompt_toolkit.keys import Keys

    from zelyr.config import ZelyrConfig

    config_path = tmp_path / "config" / "zelyr" / "config.json"
    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(config_path))
    cfg.ollama_model = "qwen3.5:9b"
    cfg.ollama_base_url = "http://192.168.1.50:11434"
    cfg.ollama_num_ctx = 65536
    cfg.save_model_preset("lan-deep", persist=False)
    cfg.active_preset = "fast-local"
    cfg.ollama_model = "qwen3.5:4b"
    cfg.ollama_base_url = "http://127.0.0.1:11434"
    cfg.ollama_num_ctx = 32768
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/settings"))
    assert tui_mod.active_modal == "settings"
    assert "Active Preset" in str(tui_mod.get_modal_content())

    modal_control = next(
        control for control in app.layout.find_all_controls()
        if getattr(control, "key_bindings", None) is not None
        and any("Keys.Escape" in str(b.keys) for b in control.key_bindings.bindings)
    )
    l_binding = next(
        b for b in modal_control.key_bindings.bindings
        if b.keys == (Keys.Escape, "l")
    )
    h_binding = next(
        b for b in modal_control.key_bindings.bindings
        if b.keys == (Keys.Escape, "h")
    )

    # Cycle fast-local -> lan-deep: provider/model/context/URL all follow the preset.
    tui_mod.SETTINGS_INDEX = 10
    l_binding.handler(SimpleNamespace(app=fake_app))
    assert cfg.active_preset == "lan-deep"
    assert cfg.provider == "ollama"
    assert cfg.ollama_model == "qwen3.5:9b"
    assert cfg.ollama_num_ctx == 65536
    assert cfg.ollama_base_url == "http://192.168.1.50:11434"
    assert tui_mod.CURRENT_NUM_CTX == 65536
    modal_text = str(tui_mod.get_modal_content())
    assert "lan-deep" in modal_text
    assert "qwen3.5:9b" in modal_text
    saved_cfg = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved_cfg["active_preset"] == "lan-deep"
    assert saved_cfg["ollama_model"] == "qwen3.5:9b"
    assert saved_cfg["ollama_num_ctx"] == 65536
    assert saved_cfg["ollama_base_url"] == "http://192.168.1.50:11434"
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

    # Cycle back: lan-deep -> fast-local restores the local 4B profile.
    h_binding.handler(SimpleNamespace(app=fake_app))
    assert cfg.active_preset == "fast-local"
    assert cfg.ollama_model == "qwen3.5:4b"
    assert cfg.ollama_num_ctx == 32768
    assert cfg.ollama_base_url == "http://127.0.0.1:11434"
    assert tui_mod.CURRENT_NUM_CTX == 32768
    assert json.loads(config_path.read_text(encoding="utf-8"))["active_preset"] == "fast-local"


def test_config_normalizes_copy_mode_aliases() -> None:
    from zelyr.config import ZelyrConfig

    assert ZelyrConfig(copy_mode="everything").copy_mode == "all"
    assert ZelyrConfig(copy_mode="response").copy_mode == "response"
    assert ZelyrConfig(copy_mode="bogus").copy_mode == "response"
    assert ZelyrConfig.from_dict({"copy_mode": "everything (incl. tools)"}).copy_mode == "all"
    assert ZelyrConfig.from_dict({"copy_mode": "nonsense"}).copy_mode == "response"
    assert ZelyrConfig().to_dict()["copy_mode"] == "response"


def test_tui_turn_transcript_captures_tool_command_and_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The TUI records exact tool arguments/output and the clean response."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])
    monkeypatch.setattr(tui_mod, "TURN_TRANSCRIPTS", [])

    import zelyr.agents.native_orchestrator as nat_mod
    from zelyr.config import ZelyrConfig

    async def _fake_execute(tool_name: str, **kwargs: Any) -> str:
        assert tool_name == "execute_command"
        assert kwargs.get("command") == "echo smoke"
        return "smoke output"

    class _ToolOrchestrator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.allowed_tools = None
            self.current_ledger = None
            self.tool_registry = None
            self.confirm_callback = None

        async def generate_stream(self, payload: dict[str, Any]):
            await nat_mod.execute_tool("execute_command", command="echo smoke")
            yield {"choices": [{"delta": {"content": "Done."}}]}

    monkeypatch.setattr(nat_mod, "execute_tool", _fake_execute)
    monkeypatch.setattr(nat_mod, "NativeOrchestrator", _ToolOrchestrator)
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    accept = app.current_buffer.accept_handler
    loop = asyncio.new_event_loop()
    try:
        class _LoopApp(_FakeApp):
            def create_background_task(self, coro: Any) -> Any:
                self.task = loop.create_task(coro)
                return self.task

        fake_app = _LoopApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
        accept(SimpleNamespace(text="run the smoke test"))
        loop.run_until_complete(asyncio.sleep(0.2))
    finally:
        loop.close()

    assert len(tui_mod.TURN_TRANSCRIPTS) == 1
    turn = tui_mod.TURN_TRANSCRIPTS[0]
    assert turn["user"] == "run the smoke test"
    assert turn["response"] == "Done."
    assert turn["tools"] == [{
        "tool_name": "execute_command",
        "summary": "echo smoke",
        "arguments": {"command": "echo smoke"},
        "output": "smoke output",
    }]


def test_repl_copy_and_copymode_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    import zelyr.cli.repl as repl_mod
    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    cfg.copy_mode = "response"
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.turn_transcripts = [{
        "user": "check disk",
        "thinking": "",
        "tools": [{
            "tool_name": "execute_command",
            "summary": "df -h",
            "arguments": {"command": "df -h"},
            "output": "/dev/nvme0n1p1  500G  200G  300G",
        }],
        "response": "Plenty of space.",
    }]
    copied: list[str] = []
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(repl_mod, "copy_text_to_clipboard", lambda text: copied.append(text) or "test-clipboard")

    assert repl.handle_command("/copymode all") is True
    assert cfg.copy_mode == "all"
    assert repl.handle_command("/copy") is True
    assert "You: check disk" in copied[-1]
    assert "[Tool] execute_command: df -h" in copied[-1]
    assert "Zelyr: Plenty of space." in copied[-1]

    assert repl.handle_command("/copy --response") is True
    assert copied[-1] == "Plenty of space."


def test_repl_preset_save_list_use_and_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/preset`` in the REPL switches model, context, endpoint, and invalidates the KV prefix."""
    import io

    import zelyr.cli.repl as repl_mod
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(
        cfg, "save", lambda: _orig_save(tmp_path / "config" / "zelyr" / "config.json")
    )

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self.model = "stale"
            self.ollama_base_url = "http://stale:11434"
            self.max_context_tokens = 8192
            self.invalidations = 0

        def invalidate_system_prompt_cache(self) -> None:
            self.invalidations += 1

    orch = _FakeOrchestrator()
    renamed: list[tuple[str, str]] = []
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = orch
    repl.session_id = "session-preset"
    repl.session_mgr = SimpleNamespace(
        update_model_name=lambda sid, name: renamed.append((sid, name))
    )
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )

    cfg.ollama_model = "qwen3.5:9b"
    cfg.ollama_base_url = "http://192.168.1.50:11434"
    cfg.ollama_num_ctx = 65536
    assert repl.handle_command("/preset save lan-deep") is True
    assert cfg.model_presets["lan-deep"]["model"] == "qwen3.5:9b"
    assert cfg.model_presets["lan-deep"]["ollama_base_url"] == "http://192.168.1.50:11434"
    assert cfg.model_presets["lan-deep"]["ollama_num_ctx"] == 65536
    assert cfg.active_preset == "lan-deep"
    assert "lan-deep" in buf.getvalue()

    assert repl.handle_command("/preset list") is True
    listing = buf.getvalue()
    assert "fast-local" in listing
    assert "http://192.168.1.50:11434" in listing

    assert repl.handle_command("/preset use fast-local") is True
    assert cfg.active_preset == "fast-local"
    assert cfg.ollama_model == "qwen3.5:4b"
    assert cfg.ollama_num_ctx == 32768
    assert cfg.ollama_base_url == "http://127.0.0.1:11434"
    assert orch.model == "qwen3.5:4b"
    assert orch.ollama_base_url == "http://127.0.0.1:11434"
    assert orch.max_context_tokens == 32768
    assert orch.invalidations == 1
    assert renamed[-1] == ("session-preset", "qwen3.5:4b")

    assert repl.handle_command("/preset deep-local") is True
    assert cfg.active_preset == "deep-local"
    assert cfg.ollama_model == "qwen3.5:9b"
    assert orch.model == "qwen3.5:9b"
    assert orch.invalidations == 2

    assert repl.handle_command("/preset remove lan-deep") is True
    assert "lan-deep" not in cfg.model_presets
    assert "lan-deep" not in cfg.to_dict()["model_presets"]

    assert repl.handle_command("/preset use no-such-preset") is True
    assert "Unknown preset 'no-such-preset'" in buf.getvalue()


def test_tui_and_repl_proactive_learn_hint_and_no_arg_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Novel >=3-tool turns surface the /learn tip in TUI & REPL and /learn defaults to that slug."""
    config_root = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))

    import zelyr.agents.native_orchestrator as nat_mod
    import zelyr.cli.repl as repl_mod
    import zelyr.config as config_mod
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "THINKING_BLOCKS", [])
    monkeypatch.setattr(tui_mod, "TURN_TRANSCRIPTS", [])
    monkeypatch.setattr(tui_mod, "LAST_SUGGESTED_LEARN_SLUG", None)

    async def _fake_execute(tool_name: str, **kwargs: Any) -> str:
        return f"ok:{tool_name}"

    _RealNativeOrchestrator = nat_mod.NativeOrchestrator

    class _MultiToolOrchestrator:
        normalize_tool_name = staticmethod(_RealNativeOrchestrator.normalize_tool_name)
        normalize_tool_arguments = staticmethod(_RealNativeOrchestrator.normalize_tool_arguments)
        check_desktop_intent_guard = staticmethod(_RealNativeOrchestrator.check_desktop_intent_guard)
        format_tool_observation = staticmethod(_RealNativeOrchestrator.format_tool_observation)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.allowed_tools = None
            self.current_ledger = None
            self.tool_registry = None
            self.confirm_callback = lambda _d: True

        def route_tier(self, prompt: str) -> str:
            return "tier_1"

        def get_known_tool_names(self, tools: Any = None) -> set[str]:
            return set()

        def extract_first_tool_call(self, text: str, known: Any = None) -> None:
            return None

        async def generate_stream(self, payload: dict[str, Any]):
            await nat_mod.execute_tool("manage_workspace_file", action="list", path=".")
            await nat_mod.execute_tool("execute_command", command="mkdir -p reports/q4")
            await nat_mod.execute_tool("manage_workspace_file", action="move", source="q4.csv", destination="reports/q4/q4.csv")
            yield {"choices": [{"delta": {"content": "Archived Q4 reports."}}]}

    monkeypatch.setattr(nat_mod, "execute_tool", _fake_execute)
    monkeypatch.setattr(nat_mod, "NativeOrchestrator", _MultiToolOrchestrator)
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history_buf = app.layout.container.content.children[1].content.buffer
    accept = app.current_buffer.accept_handler
    loop = asyncio.new_event_loop()
    try:
        class _LoopApp(_FakeApp):
            def create_background_task(self, coro: Any) -> Any:
                self.task = loop.create_task(coro)
                return self.task

        fake_app = _LoopApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
        accept(SimpleNamespace(text="Archive quarterly CSV reports into dated folders"))
        loop.run_until_complete(asyncio.sleep(0.2))
    finally:
        loop.close()

    expected_slug = "archive-quarterly-csv-reports-dated"
    expected_tip = (
        f"Tip: reusable workflow detected — run /learn {expected_slug} to save as a SKILL.md playbook"
    )
    assert history_buf.text.count(expected_tip) == 1
    assert tui_mod.LAST_SUGGESTED_LEARN_SLUG == expected_slug

    # Running bare /learn defaults to the suggested slug and persists SKILL.md
    accept(SimpleNamespace(text="/learn"))
    assert f"Saved skill '{expected_slug}'" in history_buf.text
    assert (config_root / "skills" / expected_slug / "SKILL.md").is_file()
    assert tui_mod.LAST_SUGGESTED_LEARN_SLUG is None

    # Repeating the same workflow once saved does not re-emit the proactive tip
    loop2 = asyncio.new_event_loop()
    try:
        class _LoopApp2(_FakeApp):
            def create_background_task(self, coro: Any) -> Any:
                self.task = loop2.create_task(coro)
                return self.task

        monkeypatch.setattr(tui_mod, "get_app", lambda: _LoopApp2())
        accept(SimpleNamespace(text="Archive quarterly CSV reports into dated folders"))
        loop2.run_until_complete(asyncio.sleep(0.2))
    finally:
        loop2.close()
    assert history_buf.text.count(expected_tip) == 1

    # Verify REPL surfaces the same single-line tip and defaults bare /learn for a novel workflow
    buf = io.StringIO()
    test_console = Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=80)
    monkeypatch.setattr(repl_mod, "console", test_console)
    monkeypatch.setattr(repl_mod, "ensure_ollama_running", lambda *_a, **_kw: True)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)

    from zelyr.memory.sessions import SessionManager

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.session_mgr = SessionManager()
    repl.session_id = repl.session_mgr.create_session(title="CLI Session", model_name="qwen3:8b")
    repl_mod.create_session(repl.session_id, title="CLI Session")
    repl.orchestrator = _MultiToolOrchestrator()
    repl.last_thought = ""
    repl.turn_transcripts = []
    repl.last_suggested_learn_slug = None
    repl._current_task = None
    repl._session_approved_tools = {"manage_workspace_file", "execute_command"}

    asyncio.run(repl.stream_response("Rotate local backup tarballs and verify checksums"))
    repl_slug = "rotate-local-backup-tarballs-verify"
    repl_tip = (
        f"Tip: reusable workflow detected — run /learn {repl_slug} to save as a SKILL.md playbook"
    )
    assert repl_tip in buf.getvalue()
    assert repl.last_suggested_learn_slug == repl_slug

    assert repl.handle_command("/learn") is True
    assert (config_root / "skills" / repl_slug / "SKILL.md").is_file()
    assert repl.last_suggested_learn_slug is None


def test_tui_and_repl_routine_slash_commands_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /routine list, add, run, and remove in both TUI and REPL."""
    config_root = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))

    import zelyr.cli.repl as repl_mod
    import zelyr.config as config_mod
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import SkillEngine

    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)
    SkillEngine(config_root).save_skill(
        "daily-digest",
        "Summarize workspace status cleanly",
        "1. Inspect status and summarize.",
        triggers=["digest", "daily"],
    )

    class _SimpleRoutineOrch:
        def __init__(self) -> None:
            self.allowed_tools = None
            self.current_ledger = None
            self.tool_registry = None
            self.confirm_callback = None

        async def generate_stream(self, payload: dict[str, Any]):
            assert "[SKILL PLAYBOOK: daily-digest]" in payload["messages"][0]["content"]
            yield {"choices": [{"delta": {"content": "Digest generated ok."}}]}

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    async def _build():
        return create_tui_app()

    app = asyncio.run(_build())
    history_buf = app.layout.container.content.children[1].content.buffer
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    # TUI /routine empty -> add invalid -> add valid -> list -> run -> list -> remove
    accept(SimpleNamespace(text="/routine"))
    assert "No scheduled routines configured" in history_buf.text

    accept(SimpleNamespace(text="/routine add no-such-skill every 1h"))
    assert "Unknown skill 'no-such-skill'" in history_buf.text

    accept(SimpleNamespace(text="/routine add daily-digest daily 09:00"))
    assert "Scheduled 'daily-digest'" in history_buf.text
    assert ((config_root / "routines.json").stat().st_mode & 0o777) == 0o600

    accept(SimpleNamespace(text="/routine list"))
    assert "skill=daily-digest" in history_buf.text
    assert "schedule=daily 09:00" in history_buf.text
    assert "last=never" in history_buf.text

    # Inject mock orchestrator via NativeOrchestrator fallback for unattended TUI run
    import zelyr.agents.native_orchestrator as nat_mod

    monkeypatch.setattr(nat_mod, "NativeOrchestrator", lambda *_a, **_kw: _SimpleRoutineOrch())
    accept(SimpleNamespace(text="/routine run daily-digest"))
    assert "success: Digest generated ok." in history_buf.text

    accept(SimpleNamespace(text="/routine list"))
    assert "last=success" in history_buf.text

    accept(SimpleNamespace(text="/routine remove daily-digest"))
    assert "Removed routine 'daily-digest'" in history_buf.text

    # REPL /routine add -> list -> run --dry-run -> run -> remove + tab completer
    repl_completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/routine", cursor_position=len("/routine")),
            None,
        )
    }
    assert {"/routine", "/routine list", "/routine add", "/routine run", "/routine remove"}.issubset(
        repl_completions
    )

    buf = io.StringIO()
    test_console = Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120)
    monkeypatch.setattr(repl_mod, "console", test_console)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = _SimpleRoutineOrch()

    assert repl.handle_command("/routine add daily-digest every 2h") is True
    assert "daily-digest" in buf.getvalue()

    assert repl.handle_command("/routine run daily-digest --dry-run") is True
    assert "dry_run" in buf.getvalue()

    assert repl.handle_command("/routine run daily-digest") is True
    assert "Digest generated ok." in buf.getvalue()

    assert repl.handle_command("/routine list") is True
    assert "every 2h" in buf.getvalue()
    assert "success" in buf.getvalue()

    assert repl.handle_command("/routine remove daily-digest") is True
    assert "Removed routine 'daily-digest'" in buf.getvalue()


def test_tui_policy_confirmation_renders_colorized_unified_diff_before_approval(
    tmp_path: Path,
) -> None:
    target = tmp_path / "config.toml"
    target.write_text('host = "127.0.0.1"\nport = 8080\n', encoding="utf-8")

    emitted: list[str] = []
    prompt_saw_diff = False

    def _ask(_prompt: str) -> str:
        nonlocal prompt_saw_diff
        joined = "\n".join(emitted)
        prompt_saw_diff = (
            "--- a/config.toml" in joined
            and "+++ b/config.toml" in joined
            and "\033[36m@@" in joined
            and "\033[31m-port = 8080" in joined
            and "\033[32m+port = 9090" in joined
        )
        return "y"

    decision = SimpleNamespace(
        tool_id="manage_workspace_file",
        risk_level=SimpleNamespace(value="workspace_write"),
        normalized_arguments={
            "action": "patch",
            "path": "config.toml",
            "search_text": "port = 8080",
            "replace_text": "port = 9090",
        },
        rule_ids=["risk:workspace_write"],
        arg_digest="abcdef0123456789" * 2,
    )
    approved = confirm_policy_decision_ui(
        decision,
        session_allowlist=set(),
        input_fn=_ask,
        isatty_fn=lambda: True,
        workspace_root=tmp_path,
        output_fn=emitted.append,
    )
    assert approved is True
    assert prompt_saw_diff is True


def test_tui_status_and_memory_report_memory_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /memory and /status surface MEMORY.md usage and near-limit state."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    (config_root / "MEMORY.md").write_text("x" * 1800, encoding="utf-8")
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/memory"))
    text = history.content.buffer.text
    assert "Memory: 1,800 / 2,000 chars (90%)" in text
    assert "near limit" in text
    assert "near_limit=yes" in text

    (config_root / "MEMORY.md").write_text("y" * 640, encoding="utf-8")
    accept(SimpleNamespace(text="/status"))
    status_text = history.content.buffer.text
    assert "Memory: 640 / 2,000 chars (32%)" in status_text


def test_tui_memory_add_remove_compact_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /memory add/remove/compact curate MEMORY.md and report budget telemetry."""
    import stat

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)
    memory_path = config_root / "MEMORY.md"

    accept(SimpleNamespace(text="/memory add User prefers zsh"))
    text = history.content.buffer.text
    assert "✓ Added" in text
    assert "- User prefers zsh" in memory_path.read_text(encoding="utf-8")
    assert "Memory:" in text
    assert stat.S_IMODE(memory_path.stat().st_mode) == 0o600

    accept(SimpleNamespace(text="/memory add user   prefers   ZSH"))
    assert "Already present" in history.content.buffer.text

    accept(SimpleNamespace(text="/memory remove zsh"))
    assert "Removed 1 line(s)" in history.content.buffer.text
    assert "user prefers zsh" not in memory_path.read_text(encoding="utf-8").casefold()

    memory_path.write_text(
        "# Zelyr Memory\n\n\n"
        + "\n".join(["- duplicate bullet fact"] * 75)
        + "\n- unique tail\n",
        encoding="utf-8",
    )
    accept(SimpleNamespace(text="/memory compact"))
    compacted_text = history.content.buffer.text
    assert "✓ Compacted" in compacted_text
    assert "saved" in compacted_text
    contents = memory_path.read_text(encoding="utf-8")
    assert contents.casefold().count("duplicate bullet fact") == 1
    assert stat.S_IMODE(memory_path.stat().st_mode) == 0o600


def test_repl_memory_add_remove_compact_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /memory add/remove/compact mirror the TUI curation behavior."""
    import io

    import zelyr.cli.repl as repl_mod
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    cfg = ZelyrConfig()
    monkeypatch.setattr(cfg, "save", lambda: None)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-memory"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )
    memory_path = config_root / "MEMORY.md"

    assert repl.handle_command("/memory add User prefers zsh") is True
    assert "✓ Added to MEMORY.md" in buf.getvalue()
    assert "- User prefers zsh" in memory_path.read_text(encoding="utf-8")

    assert repl.handle_command("/memory show") is True
    assert "MEMORY.md" in buf.getvalue()
    assert "User prefers zsh" in buf.getvalue()

    assert repl.handle_command("/memory remove zsh") is True
    assert "✓ Removed 1 line(s)" in buf.getvalue()
    assert "User prefers zsh" not in memory_path.read_text(encoding="utf-8")

    memory_path.write_text(
        "# Zelyr Memory\n\n\n"
        + "\n".join(["- duplicate bullet fact"] * 75)
        + "\n- unique tail\n",
        encoding="utf-8",
    )
    assert repl.handle_command("/memory compact") is True
    assert "✓ Compacted MEMORY.md" in buf.getvalue()
    assert "saved" in buf.getvalue()
    assert memory_path.read_text(encoding="utf-8").casefold().count("duplicate bullet fact") == 1

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/memory ", cursor_position=len("/memory ")),
            None,
        )
    }
    assert {"/memory show", "/memory add", "/memory remove", "/memory compact"}.issubset(completions)


def test_tui_recall_searches_memory_skills_and_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /recall renders source badges across MEMORY.md, SKILL.md, and FTS5 sessions."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    (config_root / "skills" / "arch-tune").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig
    from zelyr.db.memory import add_message, create_session

    (config_root / "MEMORY.md").write_text(
        "# Zelyr Memory\n- User prefers zsh with tmux\n", encoding="utf-8"
    )
    (config_root / "skills" / "arch-tune" / "SKILL.md").write_text(
        "---\nname: arch-tune\ndescription: Diagnose zsh startup slowness on Arch\n"
        "triggers: zsh, startup\n---\n# Steps\n- profile .zshrc\n",
        encoding="utf-8",
    )
    db_file = tmp_path / "memory.db"
    create_session("sess-recall", "zsh startup tuning", db_path=str(db_file))
    add_message("sess-recall", "user", "How do I speed up zsh startup on Arch?", db_path=str(db_file))

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/recall zsh startup"))
    text = history.content.buffer.text
    assert "[MEMORY]" in text
    assert "[SKILL] arch-tune" in text
    assert "[SESSION] zsh startup tuning" in text
    assert "hit(s)" in text

    accept(SimpleNamespace(text="/recall"))
    assert "Usage: /recall <query>" in history.content.buffer.text


def test_repl_recall_searches_memory_skills_and_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /recall mirrors the unified source-tagged search and empty-query help."""
    import io

    import zelyr.cli.repl as repl_mod
    from rich.console import Console
    from zelyr.config import ZelyrConfig
    from zelyr.db.memory import add_message, create_session

    config_root = tmp_path / "config" / "zelyr"
    (config_root / "skills" / "arch-tune").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    db_file = tmp_path / "memory.db"
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(db_file))
    (config_root / "MEMORY.md").write_text(
        "# Zelyr Memory\n- User prefers zsh with tmux\n", encoding="utf-8"
    )
    (config_root / "skills" / "arch-tune" / "SKILL.md").write_text(
        "---\nname: arch-tune\ndescription: Diagnose zsh startup slowness on Arch\n"
        "triggers: zsh, startup\n---\n# Steps\n- profile .zshrc\n",
        encoding="utf-8",
    )
    create_session("sess-recall", "zsh startup tuning", db_path=str(db_file))
    add_message("sess-recall", "user", "How do I speed up zsh startup on Arch?", db_path=str(db_file))

    cfg = ZelyrConfig()
    monkeypatch.setattr(cfg, "save", lambda: None)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-recall"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )

    assert repl.handle_command("/recall zsh startup") is True
    out = buf.getvalue()
    assert "[MEMORY]" in out
    assert "[SKILL] arch-tune" in out
    assert "[SESSION] zsh startup tuning" in out

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/recall") is True
    assert "Usage: /recall <query>" in buf.getvalue()


def test_tui_context_renders_snapshot_breakdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /context renders the context/KV-cache breakdown without an LLM call."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    (config_root / "skills" / "arch-tune").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)

    from zelyr.config import ZelyrConfig

    (config_root / "MEMORY.md").write_text("x" * 640, encoding="utf-8")
    (config_root / "skills" / "arch-tune" / "SKILL.md").write_text(
        "---\nname: arch-tune\ndescription: Diagnose zsh startup slowness\n---\n# Steps\n- profile\n",
        encoding="utf-8",
    )
    cfg = ZelyrConfig()
    cfg.mcp_servers = {"files": {"command": ["x"]}}
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/context"))
    assert tui_mod.CONTEXT_CARD_LINES is not None
    card_text = "".join(text for _style, text in tui_mod.CONTEXT_CARD_LINES)
    assert "Context Usage" in card_text
    assert "cache=cold" in card_text
    assert "System & Memory" in card_text
    assert "Messages" in card_text
    assert "Tool calls" in card_text
    assert "Free space" in card_text
    assert "▪" in card_text and "▫" in card_text
    assert "esc Close" in card_text
    tui_mod.close_context_card()


def test_repl_context_json_emits_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /context --json emits a parseable context snapshot."""
    import io
    import json

    import zelyr.cli.repl as repl_mod
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    cfg = ZelyrConfig()
    monkeypatch.setattr(cfg, "save", lambda: None)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-context"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )

    assert repl.handle_command("/context --json") is True
    payload = json.loads(buf.getvalue().strip())
    assert payload["num_ctx"] >= 1024
    for key in ("memory", "skills", "mcp_servers", "conversation", "context", "kv_cache"):
        assert key in payload
    assert payload["kv_cache"]["cache_warm"] is False

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/context") is True
    rendered = buf.getvalue()
    assert "Context Usage" in rendered
    assert "System & Memory" in rendered
    assert "Free space" in rendered
    assert "cache=cold" in rendered


def test_tui_doctor_reports_context_and_kv_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /doctor includes the context/preset/KV-cache snapshot summary."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    (config_root / "MEMORY.md").write_text("x" * 640, encoding="utf-8")
    cfg = ZelyrConfig()
    cfg.active_preset = "fast-local"
    cfg.mcp_servers = {"files": {"command": ["x"]}}
    cfg.ollama_base_url = "http://127.0.0.1:9"
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/doctor"))
    text = history.content.buffer.text
    assert "[Doctor]" in text
    assert "context: preset=fast-local" in text
    assert "kv=cold" in text
    assert "memory=640/2000" in text
    assert "skills=" in text
    assert "mcp=1" in text


def _write_probe_mcp_server(path: Path) -> None:
    path.write_text(
        "from __future__ import annotations\n"
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip():\n"
        "        continue\n"
        "    request = json.loads(raw)\n"
        "    method = request.get('method')\n"
        "    req_id = request.get('id')\n"
        "    if method == 'server/discover':\n"
        "        result = {'protocolVersion': '2026-07-28', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'modern'}}\n"
        "    elif method == 'tools/list':\n"
        "        result = {'tools': [{'name': 'echo', 'description': 'Echo', 'inputSchema': {'type': 'object', 'properties': {}}}]}\n"
        "    else:\n"
        "        result = {}\n"
        "    if req_id is not None:\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': result}) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )


def test_tui_mcp_list_and_probe_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /mcp list and /mcp probe report configured servers and live tools."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    server = tmp_path / "modern_mcp.py"
    _write_probe_mcp_server(server)
    cfg = ZelyrConfig(
        mcp_servers={
            "modern": {"command": [sys.executable, str(server)], "args": []},
            "broken": {"command": ["/definitely/not/an/mcp-binary"], "args": []},
        }
    )
    monkeypatch.setattr(cfg, "save", lambda: None)
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/mcp list"))
    listing = history.content.buffer.text
    assert "modern" in listing
    assert "Presets:" in listing
    assert "/mcp probe" in listing

    accept(SimpleNamespace(text="/mcp probe"))
    probed = history.content.buffer.text
    assert "✓ modern" in probed
    assert "proto=2026-07-28" in probed
    assert "tools=echo" in probed
    assert "✗ broken" in probed


def test_repl_mcp_probe_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /mcp probe lists tools and the completer advertises probe/list."""
    import io

    import zelyr.cli.repl as repl_mod
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    server = tmp_path / "modern_mcp.py"
    _write_probe_mcp_server(server)
    cfg = ZelyrConfig(
        mcp_servers={"modern": {"command": [sys.executable, str(server)], "args": []}}
    )
    monkeypatch.setattr(cfg, "save", lambda: None)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-mcp"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )

    assert repl.handle_command("/mcp list") is True
    assert "modern" in buf.getvalue()
    assert "/mcp probe" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/mcp probe") is True
    out = buf.getvalue()
    assert "✓" in out and "modern" in out
    assert "proto=2026-07-28" in out
    assert "tools=echo" in out

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/mcp ", cursor_position=len("/mcp ")),
            None,
        )
    }
    assert {"/mcp list", "/mcp probe"}.issubset(completions)


def test_tui_doctor_fix_reports_applied_repairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /doctor fix repairs local permissions/dirs/budget and reports fixes."""
    import os
    import stat

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg_file = config_root / "config.json"
    cfg_file.write_text("{}\n", encoding="utf-8")
    os.chmod(cfg_file, 0o644)

    mem_file = config_root / "MEMORY.md"
    mem_file.write_text("\n".join(f"- Fact {i % 3}" for i in range(130)) + "\n", encoding="utf-8")
    os.chmod(mem_file, 0o644)

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    cfg.ollama_base_url = "http://127.0.0.1:9"
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/doctor fix"))
    text = history.content.buffer.text
    assert "[Doctor]" in text
    assert "auto_fixes:" in text
    assert "skills" in text
    assert "config.json" in text
    assert "MEMORY.md" in text
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    assert (config_root / "skills").is_dir()


def test_tui_pty_list_read_and_close_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /pty list, /pty read <id>, and /pty close <id|all> inspect and tear down PTY sessions."""
    import asyncio
    import errno
    import os
    import sys
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    mgr = get_default_pty_manager()
    mgr.close_all()

    async def _seed_sessions() -> tuple[str, str, int]:
        s1 = await mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=96,
            rows=28,
        )
        await mgr.send(s1["session_id"], text="print('TUI_PTY_VISIBLE')", keys=["Enter"])
        fd1 = mgr.get_session(s1["session_id"]).master_fd
        s2 = await mgr.open_session(sys.executable, args=["-i", "-q"], cols=80, rows=24)
        return s1["session_id"], s2["session_id"], fd1

    sid1, sid2, fd1 = asyncio.run(_seed_sessions())
    try:
        app = create_tui_app()
        history = app.layout.container.content.children[1]
        accept = app.current_buffer.accept_handler
        fake_app = _FakeApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

        accept(SimpleNamespace(text="/pty list"))
        list_out = history.content.buffer.text
        assert sid1 in list_out
        assert "96x28" in list_out
        assert "alive" in list_out

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text=f"/pty read {sid1}"))
        read_out = history.content.buffer.text
        assert f"[PTY {sid1}]" in read_out
        assert "TUI_PTY_VISIBLE" in read_out
        assert "96x28" in read_out

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text=f"/pty log {sid1} 5"))
        log_out = history.content.buffer.text
        assert f"[PTY {sid1} log]" in log_out
        assert "open" in log_out
        assert "send" in log_out
        assert "TUI_PTY_VISIBLE" in log_out

        tui_export_path = tmp_path / "tui_exported_pty.md"
        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text=f"/pty save {sid1} {tui_export_path}"))
        save_out = history.content.buffer.text
        assert str(tui_export_path) in save_out
        assert tui_export_path.is_file()
        assert "TUI_PTY_VISIBLE" in tui_export_path.read_text(encoding="utf-8")

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text=f"/pty learn {sid1} tui-pty-playbook"))
        learn_out = history.content.buffer.text
        assert "tui-pty-playbook" in learn_out
        assert "/routine add tui-pty-playbook" in learn_out
        tui_skill_md = config_root / "skills" / "tui-pty-playbook" / "SKILL.md"
        assert tui_skill_md.is_file()
        assert "TUI_PTY_VISIBLE" in tui_skill_md.read_text(encoding="utf-8")

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text=f"/pty close {sid1}"))
        close_out = history.content.buffer.text
        assert f"Closed session '{sid1}'" in close_out
        with pytest.raises(OSError) as exc_info:
            os.fstat(fd1)
        assert exc_info.value.errno == errno.EBADF

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text="/pty close all"))
        close_all_out = history.content.buffer.text
        assert "Closed 1 PTY session(s)" in close_all_out
        assert mgr.list_sessions() == []

        accept(SimpleNamespace(text="/clear"))
        accept(SimpleNamespace(text="/pty"))
        assert "(no active PTY sessions)" in history.content.buffer.text
    finally:
        mgr.close_all()


def test_repl_pty_list_read_close_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /pty list, /pty read <id>, /pty close <id|all>, and tab completion work cleanly."""
    import asyncio
    import errno
    import io
    import os
    import sys
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config"))

    mgr = get_default_pty_manager()
    mgr.close_all()

    async def _seed() -> tuple[str, str, int]:
        s1 = await mgr.open_session(sys.executable, args=["-i", "-q"], cols=100, rows=30)
        await mgr.send(s1["session_id"], text="print('REPL_PTY_OK')", keys=["Enter"])
        fd1 = mgr.get_session(s1["session_id"]).master_fd
        s2 = await mgr.open_session(sys.executable, args=["-i", "-q"], cols=80, rows=24)
        return s1["session_id"], s2["session_id"], fd1

    sid1, sid2, fd1 = asyncio.run(_seed())
    try:
        cfg = ZelyrConfig()
        repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
        repl.config = cfg
        repl.orchestrator = None
        repl.session_id = "session-pty"
        repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
        monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
        buf = io.StringIO()
        monkeypatch.setattr(
            repl_mod,
            "console",
            Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
        )

        assert repl.handle_command("/pty list") is True
        list_out = buf.getvalue()
        assert sid1 in list_out
        assert "100x30" in list_out

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty read {sid1}") is True
        read_out = buf.getvalue()
        assert sid1 in read_out
        assert "REPL_PTY_OK" in read_out

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty log {sid1} 5") is True
        log_out = buf.getvalue()
        assert f"PTY {sid1} Transcript" in log_out
        assert "open" in log_out
        assert "send" in log_out
        assert "REPL_PTY_OK" in log_out

        repl_export_path = tmp_path / "repl_exported_pty.md"
        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty save {sid1} {repl_export_path}") is True
        save_out = buf.getvalue()
        assert str(repl_export_path) in save_out
        assert repl_export_path.is_file()
        assert "REPL_PTY_OK" in repl_export_path.read_text(encoding="utf-8")

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty learn {sid1} repl-pty-playbook") is True
        learn_out = buf.getvalue()
        assert "repl-pty-playbook" in learn_out
        assert "/routine add repl-pty-playbook" in learn_out
        repl_skill_md = tmp_path / "config" / "skills" / "repl-pty-playbook" / "SKILL.md"
        assert repl_skill_md.is_file()
        assert "REPL_PTY_OK" in repl_skill_md.read_text(encoding="utf-8")

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty close {sid1}") is True
        assert sid1 in buf.getvalue()
        with pytest.raises(OSError) as exc_info:
            os.fstat(fd1)
        assert exc_info.value.errno == errno.EBADF

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty close all") is True
        assert "Closed 1 PTY session(s)" in buf.getvalue()
        assert mgr.list_sessions() == []

        completions = {
            c.text
            for c in repl_mod.slash_completer.get_completions(
                Document("/pty ", cursor_position=len("/pty ")),
                None,
            )
        }
        assert {"/pty list", "/pty read", "/pty log", "/pty save", "/pty learn", "/pty close"}.issubset(completions)
    finally:
        mgr.close_all()


def test_tui_pty_open_and_send_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI /pty open <cmd...> and /pty send <id> <text|--key> launch and drive live PTY sessions."""
    import shlex
    import sys
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    mgr = get_default_pty_manager()
    mgr.close_all()
    try:
        app = create_tui_app()
        history = app.layout.container.content.children[1]
        accept = app.current_buffer.accept_handler
        fake_app = _FakeApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

        accept(SimpleNamespace(text=f"/pty open {shlex.quote(sys.executable)} -i -q"))
        open_out = history.content.buffer.text
        sessions = mgr.list_sessions()
        assert len(sessions) == 1
        sid = sessions[0]["session_id"]
        assert f"Opened session '{sid}'" in open_out

        accept(SimpleNamespace(text=f"/pty send {sid} print('TUI_OPEN_SEND_MARKER')"))
        send_out = history.content.buffer.text
        assert f"[PTY {sid}]" in send_out
        assert "TUI_OPEN_SEND_MARKER" in send_out

        accept(SimpleNamespace(text=f"/pty send {sid} --key Ctrl+c"))
        key_out = history.content.buffer.text
        assert "KeyboardInterrupt" in key_out or f"[PTY {sid}] status=alive" in key_out
    finally:
        mgr.close_all()


def test_repl_pty_open_send_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL /pty open, /pty send (text and --key), and tab completion work end-to-end."""
    import io
    import shlex
    import sys
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    cfg = ZelyrConfig()
    mgr = get_default_pty_manager()
    mgr.close_all()
    try:
        repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
        repl.config = cfg
        repl.orchestrator = None
        repl.session_id = "session-pty-open-send"
        repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
        monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
        buf = io.StringIO()
        monkeypatch.setattr(
            repl_mod,
            "console",
            Console(file=buf, force_terminal=False, color_system=None, width=120),
        )

        assert repl.handle_command(f"/pty open {shlex.quote(sys.executable)} -i -q") is True
        sessions = mgr.list_sessions()
        assert len(sessions) == 1
        sid = sessions[0]["session_id"]
        assert f"Opened PTY session '{sid}'" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty send {sid} print('REPL_OPEN_SEND_MARKER')") is True
        send_out = buf.getvalue()
        assert f"PTY {sid}" in send_out
        assert "REPL_OPEN_SEND_MARKER" in send_out

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command(f"/pty send {sid} --key Ctrl+c") is True
        key_out = buf.getvalue()
        assert f"PTY {sid}" in key_out
        assert "KeyboardInterrupt" in key_out or "status=alive" in key_out

        completions = {
            c.text
            for c in repl_mod.slash_completer.get_completions(
                Document("/pty ", cursor_position=len("/pty ")),
                None,
            )
        }
        assert {"/pty open", "/pty send"}.issubset(completions)
    finally:
        mgr.close_all()


def test_tui_and_repl_routine_history_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI and REPL /routine history [id_or_skill] [limit] inspect recorded audits & completions."""
    import asyncio
    import io
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import (
        SkillRoutineRunner,
        SkillRoutineStore,
        append_routine_history,
    )

    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    (config_root / "skills" / "audit-check").mkdir(parents=True, exist_ok=True)
    (config_root / "skills" / "audit-check" / "SKILL.md").write_text(
        "---\nname: audit-check\ndescription: Audit playbook\n---\n1. Inspect cleanly.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    store = SkillRoutineStore(config_dir=config_root)
    rtn = store.add_routine("audit-check", "daily 09:00", now=1000.0)
    asyncio.run(SkillRoutineRunner(config_dir=config_root).run_routine(rtn.id, dry_run=True, now=1100.0))
    append_routine_history(
        {
            "timestamp": 1200.0,
            "routine_id": "rtn_other99",
            "skill_name": "other-check",
            "schedule": "every 1h",
            "status": "blocked",
            "dry_run": False,
            "blocked_steps": ["execute_shell"],
            "summary": "Blocked other-check",
        },
        config_dir=config_root,
    )

    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/routine history audit-check 1"))
    tui_out = history.content.buffer.text
    assert "audit-check" in tui_out
    assert "(dry-run)" in tui_out
    assert "other-check" not in tui_out

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-routine-hist"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/routine history audit-check 1") is True
    repl_out = buf.getvalue()
    assert "Routine Execution History" in repl_out
    assert "audit-check" in repl_out
    assert "(dry-run)" in repl_out
    assert "other-check" not in repl_out

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/routine ", cursor_position=len("/routine ")),
            None,
        )
    }
    assert {"/routine history", "/routine pause", "/routine resume"}.issubset(completions)


def test_tui_and_repl_pty_named_session_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI and REPL /pty open --name <alias>, /pty list [alias], send, read, and close work end-to-end."""
    import io
    import shlex
    import sys
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    mgr = get_default_pty_manager()
    mgr.close_all()
    try:
        app = create_tui_app()
        history = app.layout.container.content.children[1]
        accept = app.current_buffer.accept_handler
        fake_app = _FakeApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

        accept(SimpleNamespace(text=f"/pty open --name demo {shlex.quote(sys.executable)} -i -q"))
        assert "[demo]" in history.content.buffer.text

        accept(SimpleNamespace(text="/pty list"))
        assert "[demo]" in history.content.buffer.text

        accept(SimpleNamespace(text="/pty send demo print('ALIAS_TUI_OK')"))
        assert "ALIAS_TUI_OK" in history.content.buffer.text

        accept(SimpleNamespace(text="/pty close demo"))
        assert mgr.list_sessions() == []

        repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
        repl.config = cfg
        repl.orchestrator = None
        repl.session_id = "session-pty-alias"
        repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
        monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
        buf = io.StringIO()
        monkeypatch.setattr(
            repl_mod,
            "console",
            Console(file=buf, force_terminal=False, color_system=None, width=140),
        )

        assert repl.handle_command(f"/pty open --name=demo-repl {shlex.quote(sys.executable)} -i -q") is True
        assert "[demo-repl]" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty list") is True
        assert "[demo-repl]" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty send demo-repl print('ALIAS_REPL_OK')") is True
        assert "ALIAS_REPL_OK" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty close demo-repl") is True
        assert mgr.list_sessions() == []
    finally:
        mgr.close_all()


def test_tui_and_repl_skill_crud_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI and REPL /skill new/list/show/remove + completions manage SKILL.md playbooks."""
    import io
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    fake_app = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

    accept(SimpleNamespace(text="/skill new demo-playbook Inspect workspace cleanly"))
    assert "Created 'demo-playbook'" in history.content.buffer.text
    assert (config_root / "skills" / "demo-playbook" / "SKILL.md").is_file()

    accept(SimpleNamespace(text="/skill list"))
    assert "demo-playbook" in history.content.buffer.text

    accept(SimpleNamespace(text="/skill show demo-playbook"))
    assert "## Verification" in history.content.buffer.text

    accept(SimpleNamespace(text="/skill remove demo-playbook"))
    assert "Removed skill 'demo-playbook'" in history.content.buffer.text
    assert not (config_root / "skills" / "demo-playbook").exists()

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-skill-crud"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/skill new repl-playbook Verify services cleanly") is True
    assert "Created skill 'repl-playbook'" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/skill list") is True
    assert "repl-playbook" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/skill show repl-playbook") is True
    assert "## Steps" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/skill remove repl-playbook") is True
    assert "Removed skill 'repl-playbook'" in buf.getvalue()
    assert not (config_root / "skills" / "repl-playbook").exists()

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/skill ", cursor_position=len("/skill ")),
            None,
        )
    }
    assert {"/skill list", "/skill show", "/skill new", "/skill remove"}.issubset(completions)


def test_tui_and_repl_mcp_custom_add_and_remove_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI and REPL support /mcp add <name> <command> [args...] and /mcp remove <name>."""
    import io
    import json
    import stat

    import zelyr.cli.repl as repl_mod
    import zelyr.config as config_mod
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.config import ZelyrConfig

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text='/mcp add tui-srv python3 -m "demo srv" --port 9000'))
    assert "Saved server 'tui-srv'" in history.content.buffer.text

    cfg_path = config_root / "config.json"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    stored = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert stored["mcp_servers"]["tui-srv"] == {
        "command": "python3",
        "args": ["-m", "demo srv", "--port", "9000"],
    }

    accept(SimpleNamespace(text="/mcp list"))
    assert "tui-srv" in history.content.buffer.text
    assert "/mcp add <name> <command>" in history.content.buffer.text

    accept(SimpleNamespace(text="/mcp remove tui-srv"))
    assert "Removed server 'tui-srv'" in history.content.buffer.text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-mcp-crud"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command('/mcp add repl-srv python3 -c "print(\'hi\')"') is True
    assert "Saved MCP server 'repl-srv'" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/mcp list") is True
    assert "repl-srv" in buf.getvalue()

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/mcp remove repl-srv") is True
    assert "Removed MCP server 'repl-srv'" in buf.getvalue()

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/mcp ", cursor_position=len("/mcp ")),
            None,
        )
    }
    assert {"/mcp list", "/mcp add", "/mcp remove", "/mcp probe"}.issubset(completions)


def test_tui_and_repl_doctor_subsystem_telemetry_and_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI and REPL /doctor render unified subsystem telemetry and stay registered."""
    import io

    import zelyr.cli.repl as repl_mod
    import zelyr.config as config_mod
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import (
        SkillRoutineStore,
        append_routine_history,
        collect_subsystem_telemetry,
        create_skill_template,
    )
    from zelyr.tools.mcp_client import upsert_mcp_server

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    (config_root / "MEMORY.md").write_text("- Telemetry unit test\n", encoding="utf-8")
    create_skill_template("health-check", description="Verify health", config_dir=config_root)
    store = SkillRoutineStore(config_dir=config_root)
    r1 = store.add_routine("health-check", "every 1h")
    append_routine_history(
        {
            "timestamp": 1700000000.0,
            "routine_id": r1.id,
            "skill_name": "health-check",
            "schedule": "every 1h",
            "status": "error",
            "dry_run": False,
            "blocked_steps": [],
            "summary": "simulated failure",
        },
        config_dir=config_root,
    )
    upsert_mcp_server("echo-srv", sys.executable, args=["-V"], config_dir=config_root)

    cfg = ZelyrConfig()
    cfg.ollama_base_url = "http://127.0.0.1:9"
    telemetry = collect_subsystem_telemetry(config_dir=config_root, config=cfg)
    assert telemetry["routines"]["enabled"] == 1
    assert telemetry["routines"]["recent_failures"] == 1
    assert telemetry["mcp_servers"]["names"] == ["echo-srv"]

    assert "/doctor" in tui_mod.COMMAND_REGISTRY
    assert any(cmd == "/doctor" for cmd, _desc in tui_mod.SLASH_PALETTE)
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/doctor"))
    tui_out = history.content.buffer.text
    assert "Memory:" in tui_out
    assert "Skills:" in tui_out
    assert "Routines:     1/1 enabled (failures=1)" in tui_out
    assert "MCP Servers:  1 (echo-srv)" in tui_out
    assert "PTY Sessions:" in tui_out

    assert "/doctor" in repl_mod.COMMANDS
    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/doc", cursor_position=len("/doc")),
            None,
        )
    }
    assert "/doctor" in completions

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-doctor-telemetry"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )
    assert repl.handle_command("/doctor") is True
    repl_out = buf.getvalue()
    assert "Subsystem Telemetry:" in repl_out
    assert "1/1 enabled (failures=1)" in repl_out
    assert "1 (echo-srv)" in repl_out
    assert "PTY Sessions:" in repl_out


def test_tui_and_repl_pty_resize_validation_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /pty resize updates dimensions, rejects invalid inputs, and exposes completion."""
    import io
    import shlex
    import sys
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/pty res", cursor_position=len("/pty res")),
            None,
        )
    }
    assert "/pty resize" in completions

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    mgr = get_default_pty_manager()
    mgr.close_all()
    try:
        app = create_tui_app()
        history = app.layout.container.content.children[1]
        accept = app.current_buffer.accept_handler
        fake_app = _FakeApp()
        monkeypatch.setattr(tui_mod, "get_app", lambda: fake_app)

        accept(SimpleNamespace(text=f"/pty open --name rsz {shlex.quote(sys.executable)} -i -q"))
        accept(SimpleNamespace(text="/pty resize rsz 104 38"))
        assert "104x38" in history.content.buffer.text
        assert mgr.read_sync("rsz")["cols"] == 104
        assert mgr.read_sync("rsz")["rows"] == 38

        accept(SimpleNamespace(text="/pty resize rsz 0 30"))
        assert "positive integers" in history.content.buffer.text

        accept(SimpleNamespace(text="/pty resize rsz nope 30"))
        assert "positive integers" in history.content.buffer.text

        accept(SimpleNamespace(text="/pty resize missing-pty 90 25"))
        assert "No active PTY session" in history.content.buffer.text

        repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
        repl.config = cfg
        repl.orchestrator = None
        repl.session_id = "session-pty-resize"
        repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
        monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
        buf = io.StringIO()
        monkeypatch.setattr(
            repl_mod,
            "console",
            Console(file=buf, force_terminal=False, color_system=None, width=140),
        )

        assert repl.handle_command("/pty resize rsz 112 44") is True
        assert "112x44" in buf.getvalue()
        assert mgr.read_sync("rsz")["cols"] == 112
        assert mgr.read_sync("rsz")["rows"] == 44

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty resize rsz -5 20") is True
        assert "positive integers" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/pty resize rsz") is True
        assert "Usage:" in buf.getvalue()
    finally:
        mgr.close_all()


def test_tui_and_repl_skill_match_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /skill match ranks matching playbooks and exposes tab completion."""
    import io
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import SkillEngine

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    engine = SkillEngine(config_dir=config_root)
    engine.save_skill(
        "postgres-backup-check",
        "Verify pg_dump backups and PostgreSQL cluster status",
        "## Goal\nVerify PostgreSQL backups.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "send", "inputs": "pg_isready", "keys": ["Enter"], "expected": "accepting connections"}]\n```\n',
        triggers=["postgres", "backup", "pg_dump"],
    )

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/skill m", cursor_position=len("/skill m")),
            None,
        )
    }
    assert "/skill match" in completions

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/skill match verify postgres backup"))
    tui_out = history.content.buffer.text
    assert "postgres-backup-check" in tui_out
    assert "[cached-trajectory]" in tui_out

    accept(SimpleNamespace(text="/skill match"))
    assert "Usage: /skill match <query>" in history.content.buffer.text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-skill-match"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/skill match postgres backup") is True
    repl_out = buf.getvalue()
    assert "postgres-backup-check" in repl_out
    assert "cached" in repl_out


def test_tui_and_repl_skill_replay_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /skill replay [--dry-run] executes cleanly and exposes tab completion."""
    import io
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.pty_sessions import get_default_pty_manager
    from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/skill r", cursor_position=len("/skill r")),
            None,
        )
    }
    assert "/skill replay" in completions

    engine = SkillEngine(config_dir=config_root)
    engine.save_skill(
        "echo-traj-demo",
        "Replay sh echo check",
        "## Goal\nEcho demo.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh", "args": []}, '
        '{"action": "send", "inputs": "echo TUI_REPLAY_PING", "keys": ["Enter"], "expected": "TUI_REPLAY_PING"}]\n```\n',
    )
    create_skill_template("plain-skill", description="No trajectory", config_dir=config_root)

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    mgr = get_default_pty_manager()
    mgr.close_all()
    try:
        app = create_tui_app()
        history = app.layout.container.content.children[1]
        accept = app.current_buffer.accept_handler
        monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

        accept(SimpleNamespace(text="/skill replay echo-traj-demo --dry-run"))
        assert "Dry-run OK 'echo-traj-demo'" in history.content.buffer.text

        accept(SimpleNamespace(text="/skill replay echo-traj-demo"))
        assert "Replayed 'echo-traj-demo'" in history.content.buffer.text
        assert "TUI_REPLAY_PING" in history.content.buffer.text

        accept(SimpleNamespace(text="/skill replay plain-skill"))
        assert "no cached trajectory" in history.content.buffer.text

        repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
        repl.config = cfg
        repl.orchestrator = None
        repl.session_id = "session-skill-replay"
        repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
        monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
        buf = io.StringIO()
        monkeypatch.setattr(
            repl_mod,
            "console",
            Console(file=buf, force_terminal=False, color_system=None, width=140),
        )

        assert repl.handle_command("/skill replay echo-traj-demo --dry-run") is True
        assert "Dry-run OK 'echo-traj-demo'" in buf.getvalue()

        buf.seek(0)
        buf.truncate(0)
        assert repl.handle_command("/skill replay plain-skill") is True
        assert "no cached trajectory" in buf.getvalue()
    finally:
        mgr.close_all()


def test_tui_and_repl_routine_history_execution_mode_and_pty_keys_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /routine history show [cached]/[llm] and /pty help documents --keys."""
    import io
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import append_routine_history

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    append_routine_history(
        {
            "routine_id": "rtn_cached1",
            "skill_name": "cached-skill",
            "schedule": "every 1h",
            "status": "success",
            "execution_mode": "cached_trajectory",
            "summary": "Replayed ok",
        },
        config_dir=config_root,
    )
    append_routine_history(
        {
            "routine_id": "rtn_llm1",
            "skill_name": "prose-skill",
            "schedule": "every 1h",
            "status": "success",
            "execution_mode": "llm",
            "summary": "Completed via LLM",
        },
        config_dir=config_root,
    )

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/routine history"))
    tui_hist = history.content.buffer.text
    assert "[cached]" in tui_hist
    assert "[llm]" in tui_hist

    accept(SimpleNamespace(text="/pty list"))
    assert "--keys" in history.content.buffer.text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-routine-hist-modes"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/routine history") is True
    repl_hist = buf.getvalue()
    assert "[cached]" in repl_hist
    assert "[llm]" in repl_hist

    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command("/pty help") is True
    assert "--keys" in buf.getvalue()
    assert "--keys" in repl_mod.slash_completer.meta_dict["/pty send"]


def test_tui_and_repl_skill_export_import_and_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /skill export and /skill import round-trip cleanly with tab completion."""
    import io
    from prompt_toolkit.document import Document
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import SkillEngine

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    completions = {
        c.text
        for c in repl_mod.slash_completer.get_completions(
            Document("/skill ", cursor_position=len("/skill ")),
            None,
        )
    }
    assert {"/skill export", "/skill import"}.issubset(completions)

    SkillEngine(config_dir=config_root).save_skill(
        "tui-portable",
        "Portable skill",
        "## Goal\nEcho.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "echo OK", "keys": ["Enter"]}]\n```\n',
    )

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    bundle = tmp_path / "tui-portable.SKILL.md"
    accept(SimpleNamespace(text=f"/skill export tui-portable {bundle}"))
    assert "Exported 'tui-portable'" in history.content.buffer.text
    assert bundle.is_file()

    accept(SimpleNamespace(text=f"/skill import {bundle} --overwrite"))
    assert "Imported 'tui-portable'" in history.content.buffer.text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-skill-export-import"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    bundle2 = tmp_path / "repl-portable.SKILL.md"
    assert repl.handle_command(f"/skill export tui-portable {bundle2}") is True
    assert "Exported 'tui-portable'" in buf.getvalue()
    buf.seek(0)
    buf.truncate(0)
    assert repl.handle_command(f"/skill import {bundle2} --overwrite") is True
    assert "Imported 'tui-portable'" in buf.getvalue()


def test_tui_and_repl_routine_history_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI & REPL /routine history clear resets routine_history.jsonl cleanly."""
    import io
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import append_routine_history, read_routine_history

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    append_routine_history({"routine_id": "r1", "skill_name": "s1", "status": "success"}, config_dir=config_root)
    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/routine history clear"))
    assert "Cleared 1" in history.content.buffer.text
    assert read_routine_history(config_dir=config_root) == []

    append_routine_history({"routine_id": "r2", "skill_name": "s2", "status": "success"}, config_dir=config_root)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-routine-hist-clear"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/routine history clear") is True
    assert "Cleared 1" in buf.getvalue()
    assert read_routine_history(config_dir=config_root) == []


def test_tui_and_repl_doctor_display_rust_accel_telemetry(monkeypatch, tmp_path):
    import io
    from types import SimpleNamespace
    from rich.console import Console
    from zelyr.cli import repl as repl_mod
    from zelyr.cli import tui as tui_mod
    from zelyr.config import ZelyrConfig

    config_root = tmp_path / "zelyr"
    config_root.mkdir(parents=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cfg = ZelyrConfig(ollama_base_url="http://127.0.0.1:9")

    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    app = create_tui_app()
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/doctor"))
    tui_text = history.content.buffer.text
    assert "Rust Accel:" in tui_text
    assert "py_extension=" in tui_text
    assert "fast_cli=" in tui_text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-doctor-rust"
    repl.session_mgr = SimpleNamespace(update_model_name=lambda sid, name: None)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, force_terminal=False, color_system=None, width=140),
    )

    assert repl.handle_command("/doctor") is True
    out = buf.getvalue()
    assert "Rust Accel:" in out
    assert "py_extension=" in out
    assert "fast_cli=" in out


def test_tui_slash_menu_renderer_highlight_overflow_and_footer() -> None:
    """Slash popup renders `>` active row, aligned descriptions, overflow, and hints."""
    items = [(f"/cmd{i}", f"Description number {i}") for i in range(10)]
    first = "".join(text for _style, text in tui_mod.render_slash_menu(items, 0))
    assert "> /cmd0" in first
    assert "Description number 0" in first
    assert "↓ 4 more" in first
    assert "↑/↓ Navigate · enter Select · tab Complete · esc Close" in first
    assert "╭" in first and "╯" in first

    last = "".join(text for _style, text in tui_mod.render_slash_menu(items, 9))
    assert "> /cmd9" in last
    assert "more" not in last

    empty = list(tui_mod.render_slash_menu([], 0))
    assert empty == []


def test_tui_cold_launch_fresh_session_and_continue_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold launch starts a new session; /conversations keeps history; --continue reopens it."""
    from zelyr.db import memory as dbmem
    from zelyr.cli import main as cli_main
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    from zelyr.memory.sessions import SessionManager

    session_mgr = SessionManager()
    session_mgr.create_session("session_prior", title="Prior Conversation")
    session_mgr.append_message("session_prior", "user", "Remember the old thread")
    dbmem.create_session("session_prior", title="Prior Conversation")
    dbmem.add_message("session_prior", "user", "Remember the old thread")

    app = create_tui_app()
    fresh_id = tui_mod.CURRENT_SESSION_ID
    assert fresh_id.startswith("session_")
    assert fresh_id != "session_prior"
    assert dbmem.get_session_messages(fresh_id) == []

    # /conversations still lists the prior saved session.
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())
    accept(SimpleNamespace(text="/conversations"))
    listed_ids = {str(item.get("id") or item.get("session_id")) for item in tui_mod.CONVERSATIONS}
    assert "session_prior" in listed_ids
    assert fresh_id in listed_ids

    # --continue explicitly reopens the most recent saved conversation.
    captured: dict[str, Any] = {}

    def _fake_run_tui(session_id=None) -> None:
        captured["session_id"] = session_id

    monkeypatch.setattr("zelyr.cli.tui.run_tui", _fake_run_tui)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    parser = cli_main._build_parser()
    args = parser.parse_args(["chat", "--tui", "--continue"])
    assert args.continue_session is True
    cli_main.cmd_chat(args)
    assert captured.get("session_id") == "session_prior"

    session_mgr.create_session("session_newer", title="Newer")
    session_mgr.append_message("session_newer", "user", "Newest thread")
    dbmem.create_session("session_newer", title="Newer")
    dbmem.add_message("session_newer", "user", "Newest thread")
    args_resume = parser.parse_args(["tui", "--resume", "session_prior"])
    cli_main.cmd_chat(args_resume)
    assert captured.get("session_id") == "session_prior"

    args_latest = parser.parse_args(["--resume"])
    assert args_latest.resume_session == "__LATEST__"
    cli_main.cmd_chat(args_latest)
    assert captured.get("session_id") == "session_newer"

    # TUI /usage renders the local-model zero-cost card.
    tui_mod.SESSION_USAGE.update(
        {"prompt_tokens": 120, "completion_tokens": 80, "cached_tokens": 0, "turns": 1}
    )
    try:
        accept(SimpleNamespace(text="/usage"))
        assert tui_mod.active_overlay_title == "Token & Cost Usage"
        usage_text = "".join(text for _style, text in (tui_mod.active_overlay_content or []))
        assert "Local model active" in usage_text
        assert "$0.00" in usage_text
        accept(SimpleNamespace(text="/usage reset"))
        assert tui_mod.SESSION_USAGE["turns"] == 0
        assert tui_mod.active_overlay_content is None
    finally:
        tui_mod.reset_session_usage()


def test_context_usage_card_renderer_and_close() -> None:
    """The Context Usage card renders a 100-cell grid, breakdown, and dismisses cleanly."""
    snapshot = {
        "num_ctx": 1000,
        "model": "qwen3.5:4b",
        "kv_cache": {"cache_warm": False},
        "context": {
            "system_prompt_tokens": 200,
            "total_estimated_tokens": 500,
        },
        "conversation": {"estimated_tokens": 100},
    }
    tui_mod.open_context_card(snapshot)
    assert tui_mod.CONTEXT_CARD_LINES is not None
    card = "".join(text for _style, text in tui_mod.CONTEXT_CARD_LINES)
    assert "Context Usage" in card
    assert "qwen3.5:4b · 500/1,000 tokens (50%)" in card
    assert "cache=cold" in card
    assert "● System & Memory" in card
    assert "● Messages" in card
    assert "● Tool calls" in card
    assert "□ Free space" in card
    assert "Related: /usage · /memory · /skill" in card
    assert "esc Close" in card
    assert card.count("▪") == 50
    assert card.count("▫") == 50
    assert tui_mod.close_context_card() is True
    assert tui_mod.CONTEXT_CARD_LINES is None
    assert tui_mod.close_context_card() is False


def test_usage_local_and_cloud_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """/usage reports free local tokens and estimated USD costs for cloud providers."""
    import io

    from rich.console import Console
    import zelyr.cli.repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import build_usage_report, render_usage_text

    usage = {"prompt_tokens": 1000, "completion_tokens": 500, "cached_tokens": 200, "turns": 2}
    local = build_usage_report(usage, "ollama", "qwen3.5:4b")
    assert local["mode"] == "local"
    assert local["cost"]["total"] == 0.0
    assert "$0.00" in local["message"]
    local_text = render_usage_text(local)
    assert "Local model active" in local_text
    assert "Prompt cost" not in local_text

    cloud = build_usage_report(usage, "openai", "gpt-4o-mini")
    assert cloud["mode"] == "cloud"
    assert cloud["pricing_mapped"] is True
    assert cloud["cost"]["prompt_cost"] > 0
    assert cloud["cost"]["completion_cost"] > 0
    assert cloud["cost"]["cached_savings"] > 0
    cloud_text = render_usage_text(cloud)
    assert "Prompt cost:" in cloud_text
    assert "Completion cost:" in cloud_text
    assert "Cached savings:" in cloud_text
    assert "Estimated session total" in cloud_text

    unmapped = build_usage_report(usage, "openrouter", "acme/unknown-model")
    assert unmapped["pricing_mapped"] is False
    assert "fallback estimate rates" in (unmapped["fallback_note"] or "")
    anthropic = build_usage_report(usage, "anthropic", "claude-sonnet-4")
    assert anthropic["mode"] == "cloud" and anthropic["cost"]["total"] > 0

    # REPL /usage uses the same report (cloud provider path).
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    cfg = ZelyrConfig()
    cfg.provider = "openai"
    cfg.ollama_model = "gpt-4o-mini"
    cfg.ollama_base_url = "https://api.openai.com/v1"
    monkeypatch.setattr(cfg, "save", lambda: None)
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.orchestrator = None
    repl.session_id = "session-usage"
    repl.session_usage = dict(usage, estimated=False)
    buf = io.StringIO()
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )
    assert repl.handle_command("/usage") is True
    output = buf.getvalue()
    assert "Token Usage" in output
    assert "Prompt cost" in output
    assert "Estimated session total" in output
    assert repl.handle_command("/usage reset") is True
    assert repl.session_usage["prompt_tokens"] == 0
    assert repl.session_usage["turns"] == 0


def test_render_slash_menu_extracts_formatted_meta_and_uniform_width() -> None:
    """Slash menu never leaks FormattedText repr and pads every row to one width."""
    from prompt_toolkit.completion import Completion
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.utils import get_cwidth

    completions = [
        Completion(
            "/context",
            display_meta=FormattedText([("class:meta", "Show or set context size")]),
        ),
        Completion(
            "/usage",
            display_meta=FormattedText([("class:meta", "Show session token counts and cost")]),
        ),
        Completion(
            "/conversations",
            display_meta=FormattedText([("class:meta", "Browse saved conversations")]),
        ),
    ]
    rendered = tui_mod.render_slash_menu(completions, 1)
    text = "".join(fragment for _style, fragment in rendered)
    assert "FormattedText(" not in text
    assert "Show or set context size" in text
    assert "Show session token counts and cost" in text
    assert "Browse saved conversations" in text
    assert "> /usage" in text
    assert "↑/↓ Navigate · enter Select · tab Complete · esc Close" in text

    line_widths = {get_cwidth(line) for line in text.splitlines() if line}
    assert line_widths == {tui_mod.SLASH_MENU_WIDTH}, line_widths


def test_tui_context_then_usage_replaces_single_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/context and /usage share one mutually-exclusive overlay card."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/context"))
    assert tui_mod.active_overlay_title == "Context Usage"
    context_text = "".join(text for _style, text in (tui_mod.active_overlay_content or []))
    assert "Context Usage" in context_text
    assert "System & Memory" in context_text

    accept(SimpleNamespace(text="/usage"))
    assert tui_mod.active_overlay_title == "Token & Cost Usage"
    usage_text = "".join(text for _style, text in (tui_mod.active_overlay_content or []))
    assert "Token & Cost Usage" in usage_text
    assert "Context Usage" not in usage_text
    assert "System & Memory" not in usage_text
    assert "esc Close" in usage_text

    # Uniform bordered width on every line.
    from prompt_toolkit.utils import get_cwidth

    widths = {get_cwidth(line) for line in usage_text.splitlines() if line}
    assert widths == {tui_mod.OVERLAY_WIDTH}, widths

    # Any non-overlay command auto-clears the card.
    accept(SimpleNamespace(text="/help"))
    assert tui_mod.active_overlay_content is None
    tui_mod.close_overlay()


def test_tui_float_zorder_and_eager_escape_dismissal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slash menu float is topmost and one eager Escape closes menu/overlay."""
    from prompt_toolkit.keys import Keys
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    floats = app.layout.container.floats
    assert len(floats) >= 2
    overlay_window = floats[-2].content.content
    slash_window = floats[-1].content.content
    assert overlay_window.style == "class:ctx.card"
    assert slash_window.style == "class:slash-menu"

    eager_escape = next(
        b
        for b in app.key_bindings.bindings
        if b.keys == (Keys.Escape,) and b.eager()
    )

    # Overlay dismissal via the real keybinding handler.
    snapshot = {
        "num_ctx": 1000,
        "model": "qwen3.5:4b",
        "kv_cache": {"cache_warm": False},
        "context": {"system_prompt_tokens": 100, "total_estimated_tokens": 200},
        "conversation": {"estimated_tokens": 50},
    }
    tui_mod.open_context_card(snapshot)
    assert tui_mod.active_overlay_content is not None
    class _EscapeEvent:
        app = _FakeApp()
    eager_escape.handler(_EscapeEvent())
    assert tui_mod.active_overlay_content is None
    assert tui_mod.CONTEXT_CARD_LINES is None

    # Slash-menu dismissal branches on the menu instead of touching the overlay.
    composer = app.layout.container.content.children[2]
    composer_row = composer.children[1]
    input_container = composer_row.children[2]
    buffer = input_container.content.buffer
    buffer.text = "/"
    buffer.cursor_position = 1
    buffer.complete_state = SimpleNamespace(completions=[object()], complete_index=0)
    eager_escape.handler(_EscapeEvent())
    assert buffer.complete_state is None


def test_tui_live_slash_menu_plain_meta_and_dynamic_height(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live slash menu renders plain descriptions and shrinks flush above the composer."""
    from prompt_toolkit.completion import Completion
    from prompt_toolkit.formatted_text import FormattedText
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    composer = app.layout.container.content.children[2]
    composer_row = composer.children[1]
    input_container = composer_row.children[2]
    buffer = input_container.content.buffer
    slash_float = app.layout.container.floats[-1]
    slash_window = slash_float.content.content

    def _render(prefix: str, items):
        buffer.text = prefix
        buffer.cursor_position = len(prefix)
        buffer.complete_state = SimpleNamespace(
            completions=[
                Completion(cmd, display_meta=FormattedText([("", desc)]))
                for cmd, desc in items
                if cmd.startswith(prefix)
            ],
            complete_index=0,
        )
        return "".join(text for _style, text in slash_window.content.text())

    full_text = _render("/", tui_mod.SLASH_PALETTE)
    assert "FormattedText(" not in full_text
    assert "Open the interactive settings menu" in full_text
    assert "> /settings" in full_text
    full_lines = [line for line in full_text.splitlines() if line]
    assert len(full_lines) == tui_mod.SLASH_MENU_MAX_ROWS + 1 + 4  # rows + overflow + frame

    usage_text = _render("/usa", tui_mod.SLASH_PALETTE)
    assert "FormattedText(" not in usage_text
    assert "Show session token counts" in usage_text
    assert "> /usage" in usage_text
    usage_lines = [line for line in usage_text.splitlines() if line]
    assert len(usage_lines) == 1 + 4, usage_lines
    assert slash_window.height() == 5

    # The popup is bottom-anchored flush above the 4-row composer + footer.
    assert slash_float.bottom == 5
    assert not slash_float.xcursor
    assert slash_window.content.show_cursor is False


def test_tui_and_repl_undo_restore_checkpoint(tmp_path, monkeypatch):
    """TUI/REPL /undo list and restore the latest checkpoint."""
    import io
    from rich.console import Console
    import zelyr.cli.repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.checkpoints import record_file_checkpoint
    from zelyr.tools.edit_file import EditFileTool

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    target = tmp_path / "undo_me.py"
    target.write_text("value = 1\n", encoding="utf-8")
    original = target.read_text(encoding="utf-8")
    result = EditFileTool().execute(
        {"path": str(target), "old_text": "value = 1", "new_text": "value = 2"}
    )
    assert result.success is True
    checkpoint_id = result.metadata["checkpoint_id"]
    assert checkpoint_id

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())
    accept(SimpleNamespace(text="/undo diff"))
    diff_text = app.layout.container.content.children[1].content.buffer.text
    assert "value = 1" in diff_text and "value = 2" in diff_text
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    accept(SimpleNamespace(text="/undo list"))
    history_text = app.layout.container.content.children[1].content.buffer.text
    assert checkpoint_id in history_text
    assert str(target) in history_text

    accept(SimpleNamespace(text="/undo"))
    assert target.read_text(encoding="utf-8") == original
    assert "Restored" in app.layout.container.content.children[1].content.buffer.text

    # REPL /undo uses the same checkpoint store.
    EditFileTool().execute({"path": str(target), "old_text": "value = 1", "new_text": "value = 3"})
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = ZelyrConfig()
    repl.orchestrator = None
    repl.session_id = "session-undo"
    repl.session_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "turns": 0}
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )
    assert repl.handle_command("/undo") is True
    assert target.read_text(encoding="utf-8") == original
    assert "Restored" in buf.getvalue()
    assert record_file_checkpoint(target, "manual") is not None


def test_tui_and_repl_approval_commands(tmp_path, monkeypatch):
    """TUI/REPL /approvals, /approve, and /deny operate on the shared queue."""
    import io
    from rich.console import Console
    import zelyr.cli.repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine import approvals

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    deny_ticket = approvals.create_approval_request(
        "echo", {"text": "deny-me"}, "confirm deny", config_dir=config_dir
    )["approval"]
    approve_ticket = approvals.create_approval_request(
        "echo", {"text": "allow-me"}, "confirm allow", config_dir=config_dir
    )["approval"]

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())
    accept(SimpleNamespace(text="/approvals"))
    listed = app.layout.container.content.children[1].content.buffer.text
    assert deny_ticket["id"] in listed and approve_ticket["id"] in listed

    accept(SimpleNamespace(text=f"/deny {deny_ticket['id']}"))
    assert approvals.list_pending_approvals(config_dir) == [approve_ticket]
    accept(SimpleNamespace(text=f"/approve {approve_ticket['id']}"))
    assert "approved" in app.layout.container.content.children[1].content.buffer.text
    assert approvals.list_pending_approvals(config_dir) == []

    repl_ticket = approvals.create_approval_request(
        "echo", {"text": "repl-deny"}, "confirm repl", config_dir=config_dir
    )["approval"]
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = ZelyrConfig()
    repl.orchestrator = None
    repl.session_id = "session-approve"
    repl.session_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "turns": 0}
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )
    assert repl.handle_command("/approvals") is True
    assert repl_ticket["id"] in buf.getvalue()
    assert repl.handle_command(f"/deny {repl_ticket['id']}") is True
    assert approvals.list_pending_approvals(config_dir) == []


def test_tui_and_repl_distill_goal_commands(tmp_path, monkeypatch):
    """TUI/REPL /goal and /distill persist goals and durable MEMORY facts."""
    import io
    from rich.console import Console
    import zelyr.cli.repl as repl_mod
    from zelyr.config import ZelyrConfig
    from zelyr.engine.skills_and_memory import UserMemory

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/goal add Ship the docs"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "goal_" in history and "Ship the docs" in history

    accept(SimpleNamespace(text="/goal list"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "Ship the docs" in history

    from zelyr.db.memory import add_message

    add_message(tui_mod.CURRENT_SESSION_ID, "user", "I prefer terse answers and my project is at /home/rutytoi/work.")
    accept(SimpleNamespace(text="/distill"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "Distill" in history
    memory = UserMemory(config_dir=config_dir).read()
    assert "Prefer terse answers" in memory
    assert "Path: /home/rutytoi/work" in memory
    accept(SimpleNamespace(text="/distill"))
    assert "duplicate" in app.layout.container.content.children[1].content.buffer.text

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = ZelyrConfig()
    repl.orchestrator = None
    repl.session_id = "session-distill"
    repl.session_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "turns": 0}
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )
    assert repl.handle_command("/goal list") is True
    assert "Ship the docs" in buf.getvalue()
    add_message(repl.session_id, "user", "I use Arch Linux.")
    assert repl.handle_command("/distill") is True
    assert "Distill" in buf.getvalue()


def test_tui_flow_generate_and_briefing_commands(tmp_path, monkeypatch):
    """TUI /flow generate and /briefing render generated workflows and executive summary."""
    import stat
    from zelyr.config import ZelyrConfig

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/flow generate run `echo hi` and if output contains hi notify telegram"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "Generated" in history
    workflow_files = list((config_dir / "workflows").glob("*.json"))
    assert workflow_files
    assert stat.S_IMODE(workflow_files[0].stat().st_mode) == 0o600

    accept(SimpleNamespace(text="/briefing"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "Zelyr workstation briefing" in history
    assert "Goals:" in history
    assert "Approvals:" in history
    assert "Git:" in history

    accept(SimpleNamespace(text="/briefing notify"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "pushed to configured remote channels" in history


def test_tui_init_and_fix_commands(tmp_path, monkeypatch):
    """TUI /init bootstraps files; /fix is registered and dispatches a repair loop."""
    import stat
    from zelyr.config import ZelyrConfig

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    assert "/fix" in tui_mod.COMMAND_REGISTRY
    assert "/init" in tui_mod.COMMAND_REGISTRY

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/init"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "[Init]" in history
    assert (config_dir / "SOUL.md").is_file()
    assert (config_dir / "HEARTBEAT.md").is_file()
    assert (config_dir / "workflows" / "workstation-health-guard.json").is_file()
    assert stat.S_IMODE((config_dir / "SOUL.md").stat().st_mode) == 0o600

    accept(SimpleNamespace(text="/init"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "0 created" in history.split("[Init]")[-1]


def test_tui_flow_templates_and_install(tmp_path, monkeypatch):
    """TUI /flow templates and /flow install surface built-in workflow templates."""
    import json
    import stat
    from zelyr.config import ZelyrConfig

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())

    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/flow templates"))
    history = app.layout.container.content.children[1].content.buffer.text
    for name in (
        "service-auto-heal",
        "repo-test-guard",
        "web-page-watcher",
        "daily-workstation-digest",
    ):
        assert name in history

    accept(SimpleNamespace(text="/flow install repo-test-guard --as guard-demo"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "guard-demo" in history
    installed = config_dir / "workflows" / "guard-demo.json"
    assert installed.is_file()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600
    payload = json.loads(installed.read_text(encoding="utf-8"))
    assert payload["trigger"]["type"] == "file_change"


def test_tui_shift_enter_and_ctrl_enter_insert_newline_without_submitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shift+Enter and Ctrl+Enter sequences insert '\\n' while plain Enter submits."""
    import asyncio

    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "MODAL_VISIBLE", False)
    monkeypatch.setattr(tui_mod, "active_modal", None)
    monkeypatch.setattr(tui_mod, "PROMPT_HISTORY_STRINGS", [])

    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import ZelyrConfig

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

    async def _noop_stream(self: Any, payload: Any) -> Any:
        if False:
            yield {}

    monkeypatch.setattr(NativeOrchestrator, "generate_stream", _noop_stream)

    drive_errors: list[BaseException] = []

    async def _run() -> None:
        with create_pipe_input() as pipe_input:
            with create_app_session(input=pipe_input, output=DummyOutput()):
                app = create_tui_app()
                input_buf = app.current_buffer

                async def _wait_for(predicate: Any, timeout_s: float = 2.0) -> None:
                    deadline = asyncio.get_running_loop().time() + timeout_s
                    while not predicate():
                        if asyncio.get_running_loop().time() >= deadline:
                            break
                        await asyncio.sleep(0.02)

                async def _drive() -> None:
                    try:
                        await asyncio.sleep(0.05)
                        pipe_input.send_text("line1")
                        pipe_input.send_text("\x1b[13;2u")  # Kitty/CSI-u Shift+Enter
                        pipe_input.send_text("line2")
                        pipe_input.send_text("\x1b[13;2:1u")  # CSI-u press event Shift+Enter
                        pipe_input.send_text("line2b")
                        pipe_input.send_text("\x1b[13;2;13u")  # CSI-u shifted-key Shift+Enter
                        pipe_input.send_text("line2c")
                        pipe_input.send_text("\x1b[27;2;13~")  # modifyOtherKeys Shift+Enter
                        pipe_input.send_text("line3")
                        pipe_input.send_text("\x1b[13;5u")  # Kitty/CSI-u Ctrl+Enter
                        pipe_input.send_text("line4")
                        expected_multi = "line1\nline2\nline2b\nline2c\nline3\nline4"
                        await _wait_for(lambda: input_buf.text == expected_multi)
                        assert input_buf.text == expected_multi
                        assert not tui_mod.MODAL_VISIBLE
                        pipe_input.send_text("\r")  # Plain Enter submits
                        await _wait_for(
                            lambda: input_buf.text == "" and bool(tui_mod.PROMPT_HISTORY_STRINGS)
                        )
                        assert input_buf.text == ""
                        # Also verify Shift+Enter with leading '/' (slash menu open) inserts '\n'
                        pipe_input.send_text("/res")
                        pipe_input.send_text("\x1b[13;2u")
                        await _wait_for(lambda: input_buf.text == "/res\n")
                        assert input_buf.text == "/res\n"
                        assert not tui_mod.MODAL_VISIBLE
                    except BaseException as exc:
                        drive_errors.append(exc)
                    finally:
                        app.exit()

                app.create_background_task(_drive())
                await asyncio.wait_for(
                    app.run_async(set_exception_handler=False), timeout=10.0
                )

    asyncio.run(_run())
    if drive_errors:
        raise drive_errors[0]
    assert tui_mod.PROMPT_HISTORY_STRINGS[-1] == "line1\nline2\nline2b\nline2c\nline3\nline4"


def test_tui_resume_empty_session_opens_conversations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bare /resume opens /conversations even when the session has saved messages."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "session_8ab630cc926d")
    monkeypatch.setattr(tui_mod, "MODAL_VISIBLE", False)

    import zelyr.db.memory as mem_mod
    from zelyr.config import ZelyrConfig

    monkeypatch.setattr(
        mem_mod,
        "get_session_messages",
        lambda _sid: [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "<think>plan</think>Hello!"},
        ],
    )

    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())
    app = create_tui_app()
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: SimpleNamespace(layout=app.layout, invalidate=lambda: None))
    accept(SimpleNamespace(text="/resume"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "[Resume] No history found" not in history
    assert tui_mod.MODAL_VISIBLE is True

    # /resume <session_id> prints full short session ID and parses <think>...</think>
    tui_mod.MODAL_VISIBLE = False
    accept(SimpleNamespace(text="/resume session_8ab630cc926d"))
    history = app.layout.container.content.children[1].content.buffer.text
    assert "session_8ab630cc926d" in history
    assert "<think>" not in history
    assert "Hello!" in history


def test_tui_real_pty_kitty_alt_screen_order(tmp_path: Path) -> None:
    """Real PTY run emits \\x1b[>1u after \\x1b[?1049h and handles Shift+Enter."""
    import pty
    import select
    import subprocess
    import time

    env = os.environ.copy()
    env["TERM"] = "xterm-kitty"
    env["ZELYR_CONFIG_DIR"] = str(tmp_path / "config" / "zelyr")
    env["ZELYR_MEMORY_DB"] = str(tmp_path / "memory.db")
    env["ZELYR_DISABLE_NOTIFY"] = "1"
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-m", "zelyr.cli.main"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave)
    buf = b""
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                buf += os.read(master, 4096)
                if b"\x1b[>1u" in buf:
                    break
        time.sleep(0.2)
        os.write(master, b"hello")
        time.sleep(0.15)
        os.write(master, b"\x1b[13;2uworld")
        time.sleep(0.3)
        while select.select([master], [], [], 0.1)[0]:
            buf += os.read(master, 4096)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        os.close(master)

    idx_1049h = buf.find(b"\x1b[?1049h")
    idx_push = buf.find(b"\x1b[>1u")
    assert idx_1049h != -1
    assert idx_push != -1
    assert idx_1049h < idx_push
    assert b"hello" in buf
    assert b"wor" in buf
    assert b"spinning up compute node" not in buf


def test_tui_composer_height_and_gutter_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Composer grows from 1 to 6 lines and keeps gutter alignment on continuation lines."""
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())
    app = create_tui_app()
    buf = app.current_buffer
    win = app.layout.current_window

    assert win.height().preferred == 1
    buf.text = "hello"
    assert win.height().preferred == 1
    buf.text = "hello\nworld"
    assert win.height().preferred == 2
    buf.text = "a\nb\nc"
    assert win.height().preferred == 3
    buf.text = "\n".join(f"line{i}" for i in range(10))
    assert win.height().preferred == 6
    buf.text = "x" * 200
    assert win.height().preferred >= 2

    prefix_fn = win.get_line_prefix
    assert prefix_fn is not None
    assert prefix_fn(0, 0)[0][1] == "  ❯ "
    assert prefix_fn(1, 0)[0][1] == "    "


def test_tui_format_you_turn_hanging_indent_and_ascii_spinner() -> None:
    """Multi-line user turns align continuation lines under line 1; spinner is ASCII."""
    rendered = tui_mod.format_you_turn("hello\nworld")
    lines = rendered.strip("\n").splitlines()
    assert lines[0] == "  you ›  hello"
    assert lines[1] == "         world"
    assert len(lines[0]) - len("hello") == len(lines[1]) - len("world")


def test_tui_composer_renders_two_rows_simultaneously_and_csiu_ctrl_c_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered layout shows both lines of hello\\nworld, and CSI-u Ctrl+C exits PTY."""
    import pty
    import select
    import subprocess
    import time

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.layout.screen import Screen, WritePosition

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())
    import asyncio

    app = create_tui_app()
    app.current_buffer.text = "hello\nworld"
    screen = Screen(default_char=None)

    async def _render() -> None:
        app.layout.container.write_to_screen(
            screen,
            mouse_handlers=app.renderer.mouse_handlers,
            write_position=WritePosition(0, 0, 80, 24),
            parent_style="",
            erase_bg=False,
            z_index=None,
        )

    asyncio.run(_render())
    rendered_rows = [
        "".join(screen.data_buffer[r][c].char for c in range(80))
        for r in range(24)
    ]
    hello_rows = [i for i, row in enumerate(rendered_rows) if "❯ hello" in row]
    world_rows = [i for i, row in enumerate(rendered_rows) if "    world" in row]
    assert len(hello_rows) == 1
    assert len(world_rows) == 1
    assert world_rows[0] == hello_rows[0] + 1
    assert "│" in rendered_rows[hello_rows[0]]
    assert "│" in rendered_rows[world_rows[0]]
    assert Size(24, 80).rows == 24

    # Real PTY: \x1b[99;5u (Ctrl+C under Kitty flag 1) exits cleanly and pops \x1b[<u before \x1b[?1049l
    env = os.environ.copy()
    env["TERM"] = "xterm-kitty"
    env["ZELYR_CONFIG_DIR"] = str(tmp_path / "pty_cfg" / "zelyr")
    env["ZELYR_MEMORY_DB"] = str(tmp_path / "pty_mem.db")
    env["ZELYR_DISABLE_NOTIFY"] = "1"
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-m", "zelyr.cli.main"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave)
    buf = b""
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                buf += os.read(master, 4096)
                if b"\x1b[>1u" in buf:
                    break
        time.sleep(0.2)
        os.write(master, b"\x1b[99;5u")
        rc = proc.wait(timeout=4)
        while select.select([master], [], [], 0.1)[0]:
            try:
                chunk = os.read(master, 4096)
                if not chunk:
                    break
                buf += chunk
            except OSError:
                break
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)

    idx_pop = buf.find(b"\x1b[<u")
    idx_1049l = buf.find(b"\x1b[?1049l")
    assert idx_pop != -1
    assert idx_1049l != -1
    assert idx_pop < idx_1049l


def test_tui_tall_viewport_composer_exact_height_and_pulse_spinner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tall viewport (80x40, 120x40) keeps empty composer at 1 inner row and cleans pulse."""
    import asyncio
    import re

    from prompt_toolkit.layout.screen import Screen, WritePosition

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")

    from zelyr.config import ZelyrConfig

    monkeypatch.setattr(tui_mod, "get_config", lambda: ZelyrConfig())
    app = create_tui_app()

    def _inner_rows(text_val: str, cols: int, rows: int) -> list[str]:
        app.current_buffer.text = text_val
        screen = Screen(default_char=None)

        async def _draw() -> None:
            app.layout.container.write_to_screen(
                screen,
                mouse_handlers=app.renderer.mouse_handlers,
                write_position=WritePosition(0, 0, cols, rows),
                parent_style="",
                erase_bg=False,
                z_index=None,
            )

        asyncio.run(_draw())
        lines = ["".join(screen.data_buffer[r][c].char for c in range(cols)) for r in range(rows)]
        top = next(i for i, ln in enumerate(lines) if "╭" in ln)
        bot = next(i for i, ln in enumerate(lines) if "╰" in ln)
        return lines[top + 1 : bot]

    for cols in (80, 120):
        assert len(_inner_rows("", cols, 40)) == 1
        assert len(_inner_rows("hello", cols, 40)) == 1
        assert len(_inner_rows("hello\n", cols, 40)) == 2
        two = _inner_rows("hello\nworld", cols, 40)
        assert len(two) == 2
        assert "❯ hello" in two[0] and "│" in two[0]
        assert "    world" in two[1] and "│" in two[1]
        assert len(_inner_rows("\n".join(f"l{i}" for i in range(10)), cols, 40)) == 6

    import wcwidth
    from prompt_toolkit.utils import get_cwidth

    assert get_cwidth("⚙") == wcwidth.wcswidth("⚙") == 1
    frames = ("⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷")
    lexer = tui_mod.CognitiveLexer()
    for frame in frames:
        assert get_cwidth(frame) == wcwidth.wcswidth(frame) == 1
        for gear in ("⚙", "⚙️"):
            sample = f"header\n[{gear} {frame} Zelyr is spinning up compute node...]"
            cleaned = re.sub(r"\n\[⚙\ufe0f?.*?Zelyr is spinning up compute node\.\.\.\]", "", sample)
            assert cleaned == "header"
        line = f"[⚙ {frame} Zelyr is spinning up compute node...]"
        doc = SimpleNamespace(lines=[line])
        assert lexer.lex_document(doc)(0) == [("class:pipeline-step", line)]


def test_tui_config_defaults_width_guard_and_settings_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TuiConfig keeps add7db2 defaults, guards VS16 width drift, and cycles in /settings."""
    from zelyr.config import TuiConfig, ZelyrConfig, resolve_tui_spinner

    cfg = ZelyrConfig()
    assert cfg.tui.spinner == "braille"
    assert cfg.tui.prompt == "❯"
    assert cfg.tui.accent == "#a78bfa"
    assert cfg.tui.composer_max_height == 6
    assert cfg.tui.thinking_default == "expanded"

    icon, frames, text = resolve_tui_spinner(cfg)
    assert icon == "⚙"
    assert frames == ["⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷"]
    assert text == "Zelyr is spinning up compute node..."

    # Width-drift VS16 icon "⚙️" is rejected and falls back to preset icon "⚙"
    cfg_drift = ZelyrConfig(tui=TuiConfig(spinner="braille", spinner_icon="⚙️"))
    icon_safe, _, _ = resolve_tui_spinner(cfg_drift)
    assert icon_safe == "⚙"

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(cfg, "save", lambda: None)

    rows = tui_mod._settings_rows()
    labels = [r[0] for r in rows]
    assert "Spinner Preset" in labels
    assert "Accent" in labels

    tui_mod.SETTINGS_INDEX = labels.index("Spinner Preset")
    tui_mod._apply_settings_toggle(1)
    assert cfg.tui.spinner == "bolt"

    tui_mod.SETTINGS_INDEX = labels.index("Accent")
    tui_mod._apply_settings_toggle(1)
    assert cfg.tui.accent == "#7aa2f7"


def test_tui_format_thought_body_word_wraps_with_rail() -> None:
    """_format_thought_body wraps on word boundaries with '  │ ' gutter and fits cols."""
    prose = (
        "This is a long reasoning paragraph that should wrap naturally without "
        "splitting words in half across lines.\n\nSecond paragraph here."
    )
    for cols in (80, 100):
        out = tui_mod._format_thought_body(prose, width=cols)
        lines = out.rstrip("\n").splitlines()
        assert all(ln.startswith("  │") for ln in lines)
        assert all(len(ln) <= cols for ln in lines)
        assert "naturally" in out
        assert "  │" in lines  # blank line preserved


def test_inline_think_parser_handles_split_tags_without_leaking() -> None:
    """AdaptiveThinkingParser routes split <think>, [THINK], and Gemma 4 tags cleanly."""
    from zelyr.llm.thinking_parser import AdaptiveThinkingParser

    parser = AdaptiveThinkingParser()
    chunks = [
        "<thi",
        "nk>hidden ",
        "reasoning</thi",
        "nk><|chan",
        "nel>thought\ngemma ",
        "plan<chan",
        "nel|>[TH",
        "INK]mistral[/TH",
        "INK]visible answer",
    ]
    thinking_parts: list[str] = []
    reply_parts: list[str] = []
    for ch in chunks:
        for kind, text in parser.feed(ch):
            if kind == "thinking":
                thinking_parts.append(text)
            else:
                reply_parts.append(text)
    for kind, text in parser.flush():
        if kind == "thinking":
            thinking_parts.append(text)
        else:
            reply_parts.append(text)

    assert "".join(thinking_parts) == "hidden reasoninggemma planmistral"
    assert "".join(reply_parts) == "visible answer"


def test_tui_tool_strip_formats_dict_args_with_trailing_newline() -> None:
    """format_tool_strip with dict args renders args and never concatenates str+dict."""
    strip = tui_mod.format_tool_strip("inspect_network", {"check_target": "192.168.2.5"}, status="running")
    assert "inspect_network" in strip
    assert "192.168.2.5" in strip
    assert (strip + "\n").endswith("\n")
