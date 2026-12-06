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
    distill_session_to_skill,
    should_suggest_learn,
)
from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine, PolicyDecisionOutcome, RiskClassifier, RiskLevel
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.mcp_client import (
    MCPStdioBridge,
    add_mcp_preset,
    get_mcp_servers,
    remove_mcp_server,
)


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


LEARN_TURNS = [
    {
        "user": "Organize the downloaded PDF invoices into monthly folders",
        "thinking": "",
        "tools": [
            {
                "tool_name": "manage_workspace_file",
                "arguments": {"action": "list", "path": "~/Downloads"},
                "output": ["jan.pdf", "feb.pdf"],
            },
            {
                "tool_name": "execute_command",
                "arguments": {"command": "mkdir -p ~/Downloads/invoices/2026-01"},
                "output": "",
            },
            {
                "tool_name": "manage_workspace_file",
                "arguments": {"action": "move", "source": "jan.pdf", "destination": "invoices/2026-01/"},
                "output": "moved",
            },
        ],
        "response": "Moved Jan and Feb invoices into monthly folders.",
    },
    {
        "user": "Also confirm the invoices are easy to find",
        "tools": [
            {
                "tool_name": "execute_command",
                "arguments": {"command": "find ~/Downloads/invoices -name '*.pdf'"},
                "output": "2 files",
            }
        ],
        "response": "Verified both PDFs are indexed.",
    },
]


def test_learn_distills_session_to_skill_and_refreshes(tmp_path: Path) -> None:
    result = distill_session_to_skill(LEARN_TURNS, "organize-invoices", config_dir=tmp_path)

    assert result["name"] == "organize-invoices"
    assert result["source"] == "trajectory"
    assert result["steps"] >= 4
    skill_path = Path(result["path"])
    assert skill_path == tmp_path / "skills" / "organize-invoices" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: organize-invoices" in text
    assert "description:" in text
    assert "triggers:" in text
    assert "1. Call `manage_workspace_file`" in text
    assert "execute_command" in text

    engine = SkillEngine(tmp_path)
    assert "organize-invoices" in engine.names()
    loaded = engine.load_skill("organize-invoices")
    assert "[SKILL PLAYBOOK: organize-invoices]" in loaded
    assert "manage_workspace_file" in loaded
    assert "organize-invoices" in engine.format_index()


def test_tui_learn_and_skills_commands_discover_new_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zelyr.config as config_mod
    from zelyr.cli import tui as tui_mod

    monkeypatch.setattr(config_mod, "get_config_dir", lambda: tmp_path)

    async def _build():
        return tui_mod.create_tui_app()

    cfg = ZelyrConfig()
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "session_learn0001")
    monkeypatch.setattr(tui_mod, "TURN_TRANSCRIPTS", list(LEARN_TURNS))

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

    monkeypatch.setattr(tui_mod, "get_app", lambda: _FakeApp())

    accept(SimpleNamespace(text="/learn invoice-runbook"))
    assert "[Learn]" in history_buf.text
    assert "invoice-runbook" in history_buf.text
    assert (tmp_path / "skills" / "invoice-runbook" / "SKILL.md").is_file()

    accept(SimpleNamespace(text="/skills"))
    assert "invoice-runbook" in history_buf.text


def _write_modern_mcp_server(path: Path, log_path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            f"""
            from __future__ import annotations
            import json
            import sys

            log_path = {str(log_path)!r}
            for raw in sys.stdin:
                if not raw.strip():
                    continue
                request = json.loads(raw)
                method = request.get("method")
                params = request.get("params") or {{}}
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({{"method": method, "params": params}}) + "\\n")
                req_id = request.get("id")
                if method == "server/discover":
                    result = {{
                        "protocolVersion": "2026-07-28",
                        "protocolVersions": ["2026-07-28"],
                        "capabilities": {{"tools": {{}}}},
                        "serverInfo": {{"name": "modern", "version": "2.0"}},
                    }}
                elif method == "initialize":
                    if req_id is not None:
                        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": "initialize unsupported"}}}}) + "\\n")
                        sys.stdout.flush()
                    continue
                elif method == "tools/list":
                    result = {{
                        "tools": [{{
                            "name": "echo",
                            "description": "Echo text",
                            "inputSchema": {{"type": "object", "properties": {{"text": {{"type": "string"}}}}, "required": ["text"]}},
                        }}]
                    }}
                elif method == "tools/call":
                    result = {{"content": [{{"type": "text", "text": str(params.get("arguments", {{}}).get("text", ""))}}], "isError": False}}
                else:
                    result = {{}}
                if req_id is not None:
                    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": result}}) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )


def test_mcp_bridge_prefers_stateless_server_discover(tmp_path: Path) -> None:
    server = tmp_path / "modern_mcp_server.py"
    log_path = tmp_path / "modern_calls.jsonl"
    _write_modern_mcp_server(server, log_path)

    registry = ToolRegistry()
    cfg = ZelyrConfig(mcp_servers={"modern": {"command": [sys.executable, str(server)], "args": []}})
    bridge = MCPStdioBridge(config=cfg, tool_registry=registry)

    async def _exercise() -> None:
        try:
            registered = await bridge.start_all()
            assert registered == ["mcp_modern_echo"]
            client = bridge.clients["modern"]
            assert client.stateless is True
            assert client.protocol_version == "2026-07-28"
            tool = registry.get_tool("mcp_modern_echo")
            result = await tool.execute({"text": "hello"})
            assert result.success
            assert result.output == "hello"
        finally:
            await bridge.stop_all()

    asyncio.run(_exercise())

    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    methods = [c["method"] for c in calls]
    assert methods[0] == "server/discover"
    assert "initialize" not in methods
    assert "notifications/initialized" not in methods
    for call in calls:
        if call["method"] in ("server/discover", "tools/list", "tools/call"):
            meta = (call["params"] or {}).get("_meta") or {}
            assert meta.get("io.modelcontextprotocol/protocolVersion") == "2026-07-28"


def test_mcp_bridge_falls_back_to_legacy_initialize(tmp_path: Path) -> None:
    server = tmp_path / "legacy_mcp_server.py"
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
                    result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "legacy"}}
                elif method == "tools/list":
                    result = {"tools": [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object", "properties": {}}}]}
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
    cfg = ZelyrConfig(mcp_servers={"legacy": {"command": [sys.executable, str(server)], "args": []}})
    bridge = MCPStdioBridge(config=cfg, tool_registry=registry)

    async def _exercise() -> None:
        try:
            registered = await bridge.start_all()
            assert registered == ["mcp_legacy_ping"]
            client = bridge.clients["legacy"]
            assert client.stateless is False
            assert client.protocol_version == "2024-11-05"
        finally:
            await bridge.stop_all()

    asyncio.run(_exercise())


def test_mcp_preset_add_and_remove_persist_secure_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zelyr.config as config_mod
    import zelyr.cli.repl as repl_mod

    config_root = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)
    monkeypatch.setattr(repl_mod, "get_config", lambda: cfg)

    cfg = ZelyrConfig()
    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = cfg
    repl.turn_transcripts = list(LEARN_TURNS)

    assert repl.handle_command("/mcp add fetch") is True
    assert "fetch" in get_mcp_servers(cfg)
    config_path = config_root / "config.json"
    assert config_path.is_file()
    assert (config_path.stat().st_mode & 0o777) == 0o600
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert stored["mcp_servers"]["fetch"]["command"] == "uvx"
    assert stored["mcp_servers"]["fetch"]["args"] == ["mcp-server-fetch"]

    assert repl.handle_command("/mcp remove fetch") is True
    assert "fetch" not in get_mcp_servers(cfg)
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert "fetch" not in stored["mcp_servers"]

    # Direct helper parity for non-CLI callers.
    name = add_mcp_preset(cfg, "git")
    assert name == "git"
    assert remove_mcp_server(cfg, "git") is True
    assert "git" not in get_mcp_servers(cfg)


def test_should_suggest_learn_thresholds_distinctness_and_deduplication(
    tmp_path: Path,
) -> None:
    # 1. Fewer than 3 tool calls -> None
    assert should_suggest_learn(LEARN_TURNS[1], config_dir=tmp_path) is None

    # 2. 3 tool calls, but 1 failed -> only 2 successful -> None
    turn_with_failure = {
        "user": "Deploy staging container and verify health",
        "tools": [
            {"tool_name": "execute_command", "arguments": {"command": "docker compose pull"}, "output": "pulled"},
            {"tool_name": "execute_command", "arguments": {"command": "docker compose up -d"}, "output": "ERROR: daemon down"},
            {"tool_name": "manage_workspace_file", "arguments": {"action": "read", "path": "compose.yml"}, "output": "services:"},
        ],
        "response": "Failed.",
    }
    assert should_suggest_learn(turn_with_failure, config_dir=tmp_path) is None

    # 3. 3 successful calls, but only 1 distinct tool and <= 1 distinct command -> None
    repeated_single_tool = {
        "user": "Inspect config files across workspace",
        "tools": [
            {"tool_name": "read_file", "arguments": {"path": "a.toml"}, "output": "a"},
            {"tool_name": "read_file", "arguments": {"path": "b.toml"}, "output": "b"},
            {"tool_name": "read_file", "arguments": {"path": "c.toml"}, "output": "c"},
        ],
        "response": "Read all three.",
    }
    assert should_suggest_learn(repeated_single_tool, config_dir=tmp_path) is None

    repeated_same_cmd = {
        "user": "Check current directory three times",
        "tools": [
            {"tool_name": "execute_command", "arguments": {"command": "pwd"}, "output": "/tmp"},
            {"tool_name": "execute_command", "arguments": {"command": "pwd"}, "output": "/tmp"},
            {"tool_name": "execute_command", "arguments": {"command": "pwd"}, "output": "/tmp"},
        ],
        "response": "Checked.",
    }
    assert should_suggest_learn(repeated_same_cmd, config_dir=tmp_path) is None

    # 4. 3 successful execute_command calls with >= 2 distinct commands -> suggests slug
    multi_cmd_turn = {
        "user": "Audit staging nginx systemd unit and error logs",
        "tools": [
            {"tool_name": "execute_command", "arguments": {"command": "systemctl status nginx --no-pager"}, "output": "active"},
            {"tool_name": "execute_command", "arguments": {"command": "nginx -t"}, "output": "syntax is ok"},
            {"tool_name": "execute_command", "arguments": {"command": "journalctl -u nginx -n 20 --no-pager"}, "output": "no errors"},
        ],
        "response": "Nginx is healthy.",
    }
    cmd_slug = should_suggest_learn(multi_cmd_turn, config_dir=tmp_path)
    assert cmd_slug == "audit-staging-nginx-systemd-unit"

    # 5. Novel 3-call multi-tool turn -> suggests slug; once saved in <config_dir>/skills/, returns None
    invoice_slug = should_suggest_learn(LEARN_TURNS[0], config_dir=tmp_path)
    assert invoice_slug == "organize-downloaded-pdf-invoices-monthly"

    distill_session_to_skill(LEARN_TURNS, "invoice-runbook", config_dir=tmp_path)
    assert should_suggest_learn(LEARN_TURNS[0], config_dir=tmp_path) is None
    # Unrelated novel workflow still suggests its own slug
    assert should_suggest_learn(multi_cmd_turn, config_dir=tmp_path) == "audit-staging-nginx-systemd-unit"
