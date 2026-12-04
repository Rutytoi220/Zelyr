"""Focused tests for MEMORY.md, progressive SKILL.md, schema narrowing, and stdio MCP."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import textwrap
from types import SimpleNamespace
from typing import Any

import pytest

from zelyr.agents.actuator_arbiter import ActuatorArbiter
from zelyr.config import ZelyrConfig
from zelyr.engine.skills_and_memory import (
    MEMORY_CHAR_LIMIT,
    ManageUserMemoryTool,
    SkillEngine,
    UserMemory,
    build_skills_and_memory_prompt,
)
from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine, PolicyDecisionOutcome, RiskClassifier, RiskLevel
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.mcp_client import MCPStdioBridge


def test_memory_template_cap_and_manage_tool(tmp_path: Path) -> None:
    memory = UserMemory(tmp_path)
    memory.ensure_template()
    assert memory.path.exists()
    assert len(memory.read()) <= MEMORY_CHAR_LIMIT

    memory.write("x" * (MEMORY_CHAR_LIMIT + 500))
    assert len(memory.read()) <= MEMORY_CHAR_LIMIT
    memory.write("# Memory\n")

    tool = ManageUserMemoryTool(config_dir=tmp_path)
    result = asyncio.run(tool.execute({"action": "add", "content": "user.editor = nvim"}))
    assert result.success
    assert "user.editor = nvim" in memory.read()

    result = asyncio.run(tool.execute({"action": "replace", "old_text": "nvim", "new_text": "helix"}))
    assert result.success
    assert "helix" in memory.read()
    assert "nvim" not in memory.read()

    result = asyncio.run(tool.execute({"action": "remove", "old_text": "helix"}))
    assert result.success
    assert "helix" not in memory.read()

    memory.add("distro = Arch Linux")
    memory.add("gpu = RTX 4060 8GB")
    prompt = build_skills_and_memory_prompt(config_dir=tmp_path)
    assert "<user_memory>" in prompt
    assert "distro = Arch Linux" in prompt


def test_progressive_skill_index_and_full_body(tmp_path: Path) -> None:
    engine = SkillEngine(tmp_path)
    skills = engine.list_skills()
    names = [skill.name for skill in skills]
    assert names[:5] == [
        "pc-system-health",
        "pc-file-organizer",
        "pc-window-workspace",
        "pc-browser-research",
        "pc-port-debug",
    ]

    index = engine.format_index()
    assert "<available_skills>" in index
    assert "pc-file-organizer:" in index
    assert "Safely inspect and organize" in index
    assert "find <dir>" not in index  # full recipe is not injected
    assert len(index) <= 1_400  # <= ~300 tokens with the standard budget

    full = engine.load_skill("pc-file-organizer")
    assert "[SKILL PLAYBOOK: pc-file-organizer]" in full
    assert "Inspect first" in full
    assert "one-shot" in full
    assert "Never delete files" in full
    assert "unknown skill" in engine.load_skill("does-not-exist").lower()

    saved = engine.save_skill(
        "pc-custom-check",
        "Check a custom local service",
        "# Custom\n\n1. Run `systemctl status my-service`.",
        triggers=["service", "custom"],
    )
    assert saved.exists()
    assert "pc-custom-check" in engine.names()
    assert "Check a custom local service" in engine.format_index()


def test_tui_skills_slash_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zelyr.cli import tui as tui_mod

    async def _build():
        return tui_mod.create_tui_app()

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)
    app = asyncio.run(_build())
    main_body = app.layout.container.content
    header, history, composer, footer = main_body.children
    history_buf = history.content.buffer
    accept = app.current_buffer.accept_handler

    class _FakeApp:
        def __init__(self):
            self.invalidated = 0
            self.layout = SimpleNamespace(focus=lambda widget: None)

        def invalidate(self):
            self.invalidated += 1

        def create_background_task(self, coro):
            try:
                coro.close()
            except Exception:
                pass

        def exit(self):
            pass

    fake = _FakeApp()
    monkeypatch.setattr(tui_mod, "get_app", lambda: fake)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "session_demo123456")
    import zelyr.engine.skills_and_memory as skills_mod

    monkeypatch.setattr(skills_mod, "SkillEngine", lambda: SkillEngine(tmp_path))

    accept(SimpleNamespace(text="/skills"))
    assert "[Skills]" in history_buf.text
    assert "pc-file-organizer" in history_buf.text

    accept(SimpleNamespace(text="/skills pc-file-organizer"))
    assert "Never delete files" in history_buf.text


def _schema(name: str, description: str = "") -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description or name,
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


def test_small_model_schema_narrowing_caps_and_prioritizes() -> None:
    schemas = [
        _schema("execute_command", "Run Linux shell commands"),
        _schema("manage_workspace_file", "Read, write, move, and organize files"),
        _schema("search_code", "Search source code"),
        _schema("interact_with_browser", "Inspect and click browser tabs"),
        _schema("web_search", "Search the web"),
        _schema("fetch_web_page", "Fetch a webpage"),
        _schema("manage_desktop_window", "Focus Hyprland windows and workspaces"),
        _schema("desktop_control", "Mouse and keyboard desktop control"),
        _schema("capture_screen", "Capture a desktop screenshot"),
        _schema("interact_with_ui", "Native desktop GUI automation"),
        _schema("query_system_journal", "Read system journal logs"),
        _schema("system_info", "CPU, memory, disk, and OS info"),
        _schema("manage_media_playback", "Play or pause music"),
        _schema("manage_system_clipboard", "Read or write the clipboard"),
        _schema("inspect_network", "Inspect network interfaces"),
        _schema("send_desktop_notification", "Send a desktop notification"),
        _schema("manage_dev_server", "Start and stop local dev servers"),
        _schema("load_skill", "Load a full skill recipe"),
        _schema("discover_tools", "Discover tools"),
        _schema("manage_user_memory", "Update MEMORY.md"),
    ]

    narrowed = ActuatorArbiter.narrow_schemas_for_small_model(
        schemas,
        "Organize messy PDF and PNG files into folders",
        {"class": "kitty", "title": "zsh"},
        max_tools=6,
        num_ctx=32768,
        model_name="qwen3.5:4b",
    )
    narrowed_names = {s["function"]["name"] for s in narrowed}
    assert len(narrowed) <= 6
    assert "manage_workspace_file" in narrowed_names
    assert "execute_command" in narrowed_names
    assert "load_skill" in narrowed_names
    assert "discover_tools" in narrowed_names
    assert "manage_media_playback" not in narrowed_names

    browser_narrowed = ActuatorArbiter.narrow_schemas_for_small_model(
        schemas,
        "Extract the current browser tab article",
        {"class": "zen", "title": "Article"},
        max_tools=6,
        num_ctx=32768,
    )
    browser_names = {s["function"]["name"] for s in browser_narrowed}
    assert len(browser_narrowed) <= 6
    assert "interact_with_browser" in browser_names
    assert "extract_page_content" not in browser_names  # not in input list

    assert not ActuatorArbiter.should_narrow_schemas_for_small_model(
        num_ctx=65536,
        model_name="qwen3:70b",
    )
    full = ActuatorArbiter.narrow_schemas_for_small_model(
        schemas,
        "Organize files",
        None,
        max_tools=6,
        num_ctx=65536,
        model_name="qwen3:70b",
    )
    assert len(full) == len(schemas)
    assert len(ActuatorArbiter.narrow_schemas_for_small_model(
        schemas, "files", None, max_tools=4, num_ctx=32768
    )) <= 4


def test_mcp_stdio_bridge_registers_tools_and_policy_requires_confirmation(tmp_path: Path) -> None:
    server = tmp_path / "mock_mcp_server.py"
    server.write_text(
        textwrap.dedent(
            """
            from __future__ import annotations
            import json
            import sys

            for raw in sys.stdin:
                if not raw.strip():
                    continue
                request = json.loads(raw)
                method = request.get("method")
                req_id = request.get("id")
                if method == "initialize":
                    result = {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-pc", "version": "1.0"},
                    }
                elif method == "tools/list":
                    result = {
                        "tools": [
                            {
                                "name": "add",
                                "description": "Add two integers",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "a": {"type": "integer", "description": "First"},
                                        "b": {"type": "integer", "description": "Second"},
                                    },
                                    "required": ["a", "b"],
                                },
                            }
                        ]
                    }
                elif method == "tools/call":
                    args = request.get("params", {}).get("arguments", {})
                    result = {
                        "content": [
                            {"type": "text", "text": str(int(args["a"]) + int(args["b"]))}
                        ],
                        "isError": False,
                    }
                else:
                    result = {}
                if req_id is not None:
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )

    registry = ToolRegistry()
    cfg = ZelyrConfig(
        mcp_servers={
            "mockpc": {
                "command": [sys.executable, str(server)],
                "args": [],
            }
        }
    )
    bridge = MCPStdioBridge(config=cfg, tool_registry=registry)

    async def _exercise() -> None:
        try:
            registered = await bridge.start_all()
            assert "mcp_mockpc_add" in registered
            tool = registry.get_tool("mcp_mockpc_add")
            assert tool is not None
            assert getattr(tool, "is_external", False) is True
            result = await tool.execute({"a": 2, "b": 5})
            assert result.success
            assert result.output == "7"
        finally:
            await bridge.stop_all()

    asyncio.run(_exercise())
    assert registry.get_tool("mcp_mockpc_add") is None

    risk, _rules = RiskClassifier.classify("mcp_mockpc_add", {}, is_external=True)
    assert risk == RiskLevel.EXTERNAL_ACTION
    policy = ExecutionPolicyEngine(
        config=ExecutionPolicyConfig(
            policy_mode="conservative",
            confirmation_ttl_seconds=300.0,
            max_confirmation_lifetime_seconds=900.0,
            config_sources={},
        )
    )
    decision = policy.evaluate(
        "mcp_mockpc_add",
        {},
        normalized_arguments={},
        is_external=True,
        source_id="mcp:mockpc",
        source_type="mcp_stdio",
    )
    assert decision.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION
