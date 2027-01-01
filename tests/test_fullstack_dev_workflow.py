"""Focused unit/integration tests for the full-stack dev workflow.

Covers:
1. ``manage_dev_server`` start/status/logs/stop lifecycle with a real local HTTP
   server and structured ``SERVER_START_FAILED`` diagnostics on early exit.
2. ``ExecutionPolicyEngine`` loopback allow vs public ``0.0.0.0`` bind
   confirmation under balanced policy.
3. ``TaskProgressTracker`` checkpoint persistence and ``[TASK PROGRESS]``
   injection into ``NativeOrchestrator`` turn context.
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.engine.checkpoint import CheckpointManager
from zelyr.engine.execution_ledger import (
    CentralExecutionLedger,
    ExecutionStatus,
    TurnExecutionLedger,
    VerificationStatus,
)
from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine
from zelyr.engine.task_progress import TaskProgressTracker
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.dev_server import ManageDevServerTool


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _write_health_server(workspace: Path, port: int) -> Path:
    script = workspace / "app.py"
    script.write_text(
        "import http.server\n"
        "import socketserver\n"
        "import sys\n"
        "\n"
        f"PORT = {port}\n"
        "\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'text/html')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'<html><body>dev-ready</body></html>')\n"
        "\n"
        "    def log_message(self, fmt, *args):\n"
        "        print('http:', fmt % args, flush=True)\n"
        "\n"
        "with socketserver.TCPServer(('127.0.0.1', PORT), Handler) as httpd:\n"
        "    print(f'dev server ready on {PORT}', flush=True)\n"
        "    httpd.serve_forever()\n",
        encoding="utf-8",
    )
    return script


@pytest.mark.integration
@pytest.mark.asyncio
async def test_manage_dev_server_lifecycle_with_http_health_check(tmp_path: Path) -> None:
    """Start a real HTTP server, verify readiness/status/logs, then stop its process group."""
    port = _free_port()
    _write_health_server(tmp_path, port)
    tool = ManageDevServerTool()
    server_id = ""

    try:
        start = await tool.execute(
            {
                "action": "start",
                "command": f"{sys.executable} app.py",
                "cwd": str(tmp_path),
                "workspace_root": str(tmp_path),
                "port": port,
                "health_url": f"http://127.0.0.1:{port}/",
                "ready_timeout_s": 15,
            }
        )
        assert start.success is True, start.error
        server_id = start.output["server_id"]
        assert start.output["ready"] is True
        assert start.output["status"] == "running"
        assert start.output["pid"] > 0
        assert _port_open(port) is True

        status = await tool.execute({"action": "status", "server_id": server_id})
        assert status.success is True
        assert status.output["process_alive"] is True
        assert status.output["port_listening"] is True
        assert status.output["health_ok"] is True

        logs = await tool.execute({"action": "logs", "server_id": server_id, "max_chars": 400})
        assert logs.success is True
        assert "dev server ready" in logs.output["tail"]
        assert logs.output["truncated"] is False

        stop = await tool.execute({"action": "stop", "server_id": server_id})
        assert stop.success is True
        assert stop.output["terminated"] is True
        server_id = ""
        time.sleep(0.3)
        assert _port_open(port) is False

        missing = await tool.execute({"action": "status", "server_id": "srv_missing"})
        assert missing.success is False
        assert missing.error_type == "SERVER_NOT_FOUND"
    finally:
        if server_id:
            await tool.execute({"action": "stop", "server_id": server_id})
        await tool.execute({"action": "stop_all"})


@pytest.mark.integration
@pytest.mark.asyncio
async def test_manage_dev_server_structured_start_failure(tmp_path: Path) -> None:
    """An early-exiting/broken command returns SERVER_START_FAILED with a stderr tail."""
    (tmp_path / "broken.py").write_text(
        "import sys\nsys.stderr.write('traceback: simulated backend import failure\\n')\nsys.exit(7)\n",
        encoding="utf-8",
    )
    tool = ManageDevServerTool()
    try:
        res = await tool.execute(
            {
                "action": "start",
                "command": f"{sys.executable} broken.py",
                "cwd": str(tmp_path),
                "workspace_root": str(tmp_path),
                "ready_timeout_s": 10,
            }
        )
        assert res.success is False
        assert res.error_type == "SERVER_START_FAILED"
        assert "SERVER_START_FAILED" in (res.error or "")
        assert res.output["exit_code"] == 7
        assert "simulated backend import failure" in res.output["stderr_tail"]

        syntax = tmp_path / "syntax_error.py"
        syntax.write_text("def broken(:\n    pass\n", encoding="utf-8")
        res_syntax = await tool.execute(
            {
                "action": "start",
                "command": f"{sys.executable} syntax_error.py",
                "cwd": str(tmp_path),
                "workspace_root": str(tmp_path),
                "ready_timeout_s": 10,
            }
        )
        assert res_syntax.success is False
        assert res_syntax.error_type == "SERVER_START_FAILED"
        assert "SyntaxError" in res_syntax.output["stderr_tail"]
    finally:
        await tool.execute({"action": "stop_all"})


def test_dev_server_policy_loopback_allow_public_bind_confirmation(tmp_path: Path) -> None:
    """Balanced policy allows loopback dev servers but requires confirmation for 0.0.0.0."""
    engine = ExecutionPolicyEngine(config=ExecutionPolicyConfig(policy_mode="balanced"))

    loopback = engine.evaluate(
        "manage_dev_server",
        {
            "action": "start",
            "command": f"{sys.executable} app.py",
            "cwd": str(tmp_path),
            "host": "127.0.0.1",
            "port": 8123,
        },
        workspace_root=tmp_path,
        record_to_ledger=False,
    )
    assert loopback.outcome == "allow"
    assert "risk:dev_server_loopback_start" in loopback.rule_ids

    public = engine.evaluate(
        "manage_dev_server",
        {
            "action": "start",
            "command": f"{sys.executable} app.py --host 0.0.0.0",
            "cwd": str(tmp_path),
            "host": "0.0.0.0",
            "port": 8123,
        },
        workspace_root=tmp_path,
        record_to_ledger=False,
    )
    assert public.outcome == "require_confirmation"
    assert "risk:dev_server_public_bind_requires_confirmation" in public.rule_ids

    status = engine.evaluate(
        "manage_dev_server",
        {"action": "status", "server_id": "srv_x"},
        workspace_root=tmp_path,
        record_to_ledger=False,
    )
    assert status.outcome == "allow"
    assert "risk:dev_server_read_only:status" in status.rule_ids


@pytest.mark.asyncio
async def test_task_progress_persists_across_checkpoints_and_orchestrator_context(tmp_path: Path) -> None:
    """Milestones survive checkpoint reload and are injected as [TASK PROGRESS] context."""
    db_path = tmp_path / "progress.db"
    central = CentralExecutionLedger(db_path=db_path, raise_on_persistence_error=True)
    try:
        exec_id = "exec_fullstack_progress"
        central.create_execution("Build full-stack app", execution_id=exec_id)
        turn = TurnExecutionLedger(execution_id=exec_id, central_ledger=central)
        tracker = turn.get_task_progress()
        tracker.set_objective("Build a full-stack issue tracker")
        tracker.upsert_milestone("backend", "Write app.py backend", status="completed", evidence="app.py")
        tracker.upsert_milestone("frontend", "Write static/index.html", status="in_progress")
        tracker.upsert_milestone("verify", "Verify UI in Chromium", status="pending")
        assert tracker.is_active() is True
        assert tracker.summary()["completed"] == 1

        cp = CheckpointManager.capture_checkpoint(
            central,
            exec_id,
            turn_ledger=turn,
            status=ExecutionStatus.RUNNING,
            verification_status=VerificationStatus.NOT_VERIFIED,
            planning_state={"depth": 1, "task_progress": tracker.to_dict()},
            emit_event=False,
        )
        assert cp is not None

        loaded = central.get_latest_checkpoint(exec_id)
        assert loaded is not None
        restored_payload = loaded["planning_state"]["task_progress"]
        restored = TaskProgressTracker.from_dict(restored_payload)
        assert restored.objective == "Build a full-stack issue tracker"
        assert restored.get_milestone("backend").status == "completed"
        assert restored.get_milestone("frontend").status == "in_progress"
        assert restored.summary()["total"] == 3

        # Resume into a fresh turn ledger and verify the orchestrator injects the block.
        resumed = TurnExecutionLedger(execution_id=exec_id, central_ledger=central)
        resumed.set_task_progress(restored)
        captured_messages: List[List[Dict[str, Any]]] = []

        async def provider(payload: Dict[str, Any]):
            captured_messages.append(payload.get("messages") or [])
            yield {"choices": [{"delta": {"content": "Resuming full-stack build."}}]}

        orch = NativeOrchestrator(
            stream_provider=provider,
            tool_registry=ToolRegistry(),
            caller_ring=0,
        )
        request = {
            "model": "qwen3.5:4b",
            "messages": [{"role": "user", "content": "Continue the full-stack build"}],
            "options": {"num_ctx": 8192},
        }
        async for _ in orch.generate_stream(request, ledger=resumed, disable_tools=True):
            pass

        assert captured_messages, "orchestrator never called the stream provider"
        system_content = captured_messages[0][0]["content"]
        assert "[TASK PROGRESS]" in system_content
        assert "Build a full-stack issue tracker" in system_content
        assert "[completed] Write app.py backend" in system_content
        assert "[in_progress] Write static/index.html" in system_content
        assert "do not repeat steps already marked [completed]" in system_content
    finally:
        central.close()
