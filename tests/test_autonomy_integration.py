"""End-to-end offline integration audit for the autonomy feature wave.

Exercises the real cross-module chain inside isolated ``tmp_path`` config and
workspace directories. Only outbound channel transports and LLM streams are
mocked; persistence, policy, checkpoint, MCP, and workflow engines are real.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client.session import ClientSession

from zelyr.engine import approvals
from zelyr.engine import workflows as wf
from zelyr.engine.briefing import bootstrap_workstation
from zelyr.engine.checkpoints import diff_checkpoint, undo_last_checkpoint
from zelyr.engine.goals import create_goal
from zelyr.mcp.server import ZelyrMCPServerGateway
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.edit_file import EditFileTool
from zelyr.tools.repo_map import RepoMapTool
from zelyr.tools.run_tests import RunTestsTool
from zelyr.tools.search_codebase import SearchCodebaseTool

EXPECTED_MCP_TOOLS = {
    "repo_map",
    "search_codebase",
    "edit_file",
    "run_tests",
    "git_workspace",
    "run_workflow",
    "manage_goal",
    "spawn_subagent",
    "parallel_subagents",
}


@pytest.fixture(autouse=True)
def _restore_workspace_edit_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent legacy bare-/undo workspace state from leaking across modules."""
    from zelyr.tools import workspace_file

    monkeypatch.setattr(
        workspace_file,
        "_last_modified_file",
        workspace_file.get_last_modified_file(),
    )


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every default config lookup at an isolated temporary directory."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    return config_dir


def _write_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "engine.py").write_text(
        "class Engine:\n"
        "    def run(self):\n"
        "        return 'needle'\n\n"
        "def helper():\n"
        "    needle = 1\n"
        "    return needle\n",
        encoding="utf-8",
    )
    checker = workspace / "check.py"
    checker.write_text("print('3 passed')\n", encoding="utf-8")
    return workspace


def test_bootstrap_generate_graph_run_retries_branch_and_notify(
    tmp_path: Path, isolated_config: Path
) -> None:
    """zelyr init -> flow generate -> graph -> retry/branch/notify execution."""
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    boot = bootstrap_workstation(isolated_config)
    assert boot["ok"] is True
    assert (isolated_config / "SOUL.md").is_file()
    assert (isolated_config / "HEARTBEAT.md").is_file()
    assert stat.S_IMODE((isolated_config / "SOUL.md").stat().st_mode) == 0o600
    assert stat.S_IMODE((isolated_config / "HEARTBEAT.md").stat().st_mode) == 0o600
    assert len(wf.WorkflowStore(isolated_config).names()) >= 2

    counter = tmp_path / "counter.txt"
    flaky = tmp_path / "flaky.py"
    flaky.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        "if n < 1:\n"
        "    raise SystemExit(1)\n"
        "print('hello ready')\n",
        encoding="utf-8",
    )
    generated = wf.generate_workflow_from_prompt(
        f"run `python {flaky}` and if output contains hello notify telegram",
        name="integration-alert",
        config_dir=isolated_config,
    )
    assert generated["ok"] is True
    workflow = generated["workflow"]
    assert [node["type"] for node in workflow["nodes"]] == ["tool", "branch", "notify"]
    workflow["nodes"][0]["retries"] = 1
    workflow["nodes"][0]["retry_delay_ms"] = 0
    saved_path = wf.WorkflowStore(isolated_config).save("integration-alert", workflow)
    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

    unicode_graph = wf.render_workflow_graph(workflow)
    mermaid_graph = wf.render_workflow_graph(workflow, mermaid=True)
    assert "check" in unicode_graph and "condition" in unicode_graph and "alert" in unicode_graph
    assert "true ─▶ alert (notify)" in unicode_graph
    assert mermaid_graph.startswith("flowchart TD")
    assert "condition -->|true| alert" in mermaid_graph

    TelegramConfigStore(isolated_config).setup("integration-token", "42")
    sent: list[dict[str, Any]] = []

    def telegram_transport(url: str, data: Any = None, timeout: float = 30.0) -> dict:
        sent.append(dict(data or {}))
        return {"ok": True}

    result = asyncio.run(
        wf.run_workflow(
            "integration-alert",
            config_dir=isolated_config,
            notification_transports={"telegram": telegram_transport},
        )
    )
    assert result["status"] == "completed", result
    check_step = result["steps"][0]
    assert check_step["status"] == "ok"
    assert check_step["attempt"] == 2
    assert "hello ready" in check_step["output"]
    assert result["steps"][1]["condition"] is True
    assert result["steps"][2]["type"] == "notify"
    assert sent and "hello ready" in sent[-1].get("text", "")


def test_edit_checkpoint_undo_repo_map_search_and_run_tests(
    tmp_path: Path, isolated_config: Path
) -> None:
    """Checkpointed edit/undo preserves bytes/mode; coding tools inspect the result."""
    workspace = _write_workspace(tmp_path)
    target = workspace / "pkg" / "engine.py"
    original_bytes = target.read_bytes()
    os.chmod(target, 0o640)

    edit = EditFileTool().execute(
        {
            "path": str(target),
            "old_text": "    needle = 1\n",
            "new_text": "    needle = 2\n",
            "workspace_root": str(workspace),
        }
    )
    assert edit.success is True, edit.error
    checkpoint_id = edit.metadata["checkpoint_id"]
    assert checkpoint_id and checkpoint_id.startswith("cp_")
    assert target.read_text(encoding="utf-8") != original_bytes.decode("utf-8")

    diff = diff_checkpoint(checkpoint_id, config_dir=isolated_config)
    assert diff["ok"] is True and diff["changed"] is True
    assert "-    needle = 1" in diff["diff"] and "+    needle = 2" in diff["diff"]

    undone = undo_last_checkpoint(checkpoint_id, config_dir=isolated_config)
    assert undone["ok"] is True
    assert target.read_bytes() == original_bytes
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert diff_checkpoint(checkpoint_id, config_dir=isolated_config)["changed"] is False

    outline = RepoMapTool().execute({"path": str(workspace)})
    assert outline.success is True
    assert "pkg/engine.py: Engine (L1)" in outline.output
    assert "helper (L5)" in outline.output

    search = SearchCodebaseTool().execute({"query": "needle", "path": str(workspace)})
    assert search.success is True
    assert "engine.py:6" in search.output and "needle = 1" in search.output

    tests = RunTestsTool().execute(
        {"path": str(workspace), "command": f"python {workspace / 'check.py'}"}
    )
    assert tests.success is True
    assert json.loads(tests.output)["passed"] == 3


def test_headless_approval_handoff_remote_approve_and_hard_deny(
    tmp_path: Path, isolated_config: Path
) -> None:
    """Headless confirmation -> 0o600 ticket -> /approve executes; destructive stays blocked."""
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine
    from zelyr.engine.remote_router import dispatch_remote_message

    policy = ExecutionPolicyEngine(config=ExecutionPolicyConfig(policy_mode="conservative"))
    executed: list[tuple[str, dict]] = []

    async def _exec(tool_name: str, args: dict) -> dict:
        executed.append((tool_name, args))
        return {"status": "success", "output": "should-not-run"}

    turns = 0

    async def _stream(_payload: dict):
        nonlocal turns
        turns += 1
        if turns == 1:
            yield {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_integration_1",
                                    "type": "function",
                                    "function": {
                                        "name": "manage_workspace_file",
                                        "arguments": json.dumps(
                                            {
                                                "action": "write",
                                                "path": str(tmp_path / "approved.txt"),
                                                "content": "approved payload",
                                            }
                                        ),
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        else:
            yield {"choices": [{"delta": {"content": "Paused for approval."}}]}

    orchestrator = NativeOrchestrator(
        stream_provider=_stream,
        tool_executor=_exec,
        max_steps=2,
        headless_approval=True,
        approval_source="integration",
        config=None,
    )
    orchestrator.execution_policy_engine = policy
    orchestrator.workspace_root = tmp_path
    schema = {
        "type": "function",
        "function": {
            "name": "manage_workspace_file",
            "description": "write files",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
            },
        },
    }
    payload = {
        "messages": [{"role": "user", "content": "Write approved.txt"}],
        "tools": [schema],
    }
    asyncio.run(_drain_stream(orchestrator, payload))

    assert executed == []
    pending = approvals.list_pending_approvals(isolated_config)
    assert len(pending) == 1
    ticket_id = pending[0]["id"]
    approval_path = isolated_config / "pending_approvals.json"
    assert stat.S_IMODE(approval_path.stat().st_mode) == 0o600
    assert not (tmp_path / "approved.txt").exists()

    routed = dispatch_remote_message(f"/approve {ticket_id}", config_dir=isolated_config)
    assert "execution=completed" in routed
    assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "approved payload"
    assert approvals.list_pending_approvals(isolated_config) == []

    dangerous = approvals.create_approval_request(
        "execute_command",
        {"command": "rm -rf / --no-preserve-root"},
        "Destructive command",
        config_dir=isolated_config,
    )["approval"]
    blocked = dispatch_remote_message(f"/approve {dangerous['id']}", config_dir=isolated_config)
    assert "blocked" in blocked
    assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "approved payload"
    assert approvals.list_pending_approvals(isolated_config) == []


async def _drain_stream(orchestrator: Any, payload: dict) -> None:
    async for _chunk in orchestrator.generate_stream(payload):
        pass


async def _connected_client(gateway: ZelyrMCPServerGateway):
    server_to_client_send, server_to_client_recv = anyio.create_memory_object_stream[Any](20)
    client_to_server_send, client_to_server_recv = anyio.create_memory_object_stream[Any](20)
    task_group = anyio.create_task_group()
    await task_group.__aenter__()
    task_group.start_soon(
        gateway.server.run,
        client_to_server_recv,
        server_to_client_send,
        gateway.server.create_initialization_options(),
    )
    client = ClientSession(server_to_client_recv, client_to_server_send)
    await client.__aenter__()
    return client, task_group


async def _close_connected(client: ClientSession, task_group: Any) -> None:
    try:
        await client.__aexit__(None, None, None)
    finally:
        task_group.cancel_scope.cancel()
        try:
            await task_group.__aexit__(None, None, None)
        except Exception:
            pass


@pytest.mark.asyncio
async def test_mcp_stdio_protocol_round_trip_exposes_autonomy_tools(
    tmp_path: Path, isolated_config: Path
) -> None:
    """MCP initialize/tools.list/tools.call round-trips against real registry tools."""
    workspace = _write_workspace(tmp_path)
    gateway = ZelyrMCPServerGateway(registry=ToolRegistry(), expose_memory=False)
    client, task_group = await _connected_client(gateway)
    try:
        init = await client.initialize()
        assert init.serverInfo.name == "zelyr"
        tools = await client.list_tools()
        names = {tool.name for tool in tools.tools}
        assert EXPECTED_MCP_TOOLS.issubset(names)

        repo = await client.call_tool("repo_map", {"path": str(workspace)})
        assert repo.isError is False, repo.content
        assert "Engine (L1)" in repo.content[0].text

        search = await client.call_tool(
            "search_codebase", {"query": "needle", "path": str(workspace)}
        )
        assert search.isError is False, search.content
        assert "engine.py:3" in search.content[0].text

        missing = await client.call_tool("not_a_registered_tool", {})
        assert missing.isError is True
        assert "ToolNotFound" in missing.content[0].text
    finally:
        await _close_connected(client, task_group)


def test_doctor_json_reports_secret_free_autonomy_readiness(
    tmp_path: Path, isolated_config: Path
) -> None:
    """doctor --json reports autonomy state without leaking any configured secret."""
    from zelyr.engine.chat_bridges import DiscordConfigStore, StoatConfigStore
    from zelyr.engine.gateway import GatewayConfigStore, WhatsAppConfigStore
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    workspace = _write_workspace(tmp_path)
    bootstrap_workstation(isolated_config)
    wf.generate_workflow_from_prompt(
        "run `echo doctor` and if output contains doctor notify telegram",
        name="doctor-audit",
        config_dir=isolated_config,
    )
    goal = create_goal("Integration doctor goal", config_dir=isolated_config)["goal"]
    assert goal["status"] == "active"
    approvals.create_approval_request(
        "echo", {"text": "doctor-ticket"}, "Pending doctor ticket", config_dir=isolated_config
    )
    EditFileTool().execute(
        {
            "path": str(workspace / "pkg" / "engine.py"),
            "old_text": "    needle = 1\n",
            "new_text": "    needle = 3\n",
            "workspace_root": str(workspace),
        }
    )

    secret = "SUPER-SECRET-TOKEN-DO-NOT-LEAK"
    TelegramConfigStore(isolated_config).setup(secret, "42")
    DiscordConfigStore(isolated_config).save({"bot_token": secret, "channel_id": "chan"})
    StoatConfigStore(isolated_config).save({"bot_token": secret, "channel_id": "chan"})
    WhatsAppConfigStore(isolated_config).save(
        {"api_token": secret, "allowed_phone_numbers": ["15550001111"]}
    )
    GatewayConfigStore(isolated_config).setup(host="127.0.0.1", port=41146)

    env = os.environ.copy()
    env["ZELYR_CONFIG_DIR"] = str(isolated_config)
    env["ZELYR_MEMORY_DB"] = str(tmp_path / "memory.db")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg-config")
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg-data")
    env["ZELYR_DISABLE_NOTIFY"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("COV_CORE_SOURCE", None)
    env.pop("COVERAGE_PROCESS_START", None)

    proc = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    for legacy_key in ("memory", "skills", "routines", "mcp_servers", "pty_sessions"):
        assert legacy_key in payload
        assert legacy_key in payload["subsystems"]
    autonomy = payload["autonomy"]
    assert autonomy == payload["subsystems"]["autonomy"]
    assert autonomy["soul_present"] is True
    assert autonomy["heartbeat_present"] is True
    assert autonomy["workflow_count"] >= 3
    assert autonomy["active_goals"] == 1
    assert autonomy["pending_approvals"] == 1
    assert autonomy["checkpoint_count"] >= 1
    assert autonomy["remote_channels"] == {
        "gateway": True,
        "telegram": True,
        "discord": True,
        "stoat": True,
        "whatsapp": True,
    }
    assert set(autonomy["configured_channels"]) == set(autonomy["remote_channels"])
    assert secret not in proc.stdout
    assert secret not in proc.stderr
    assert "rm -rf / --no-preserve-root" not in proc.stdout
