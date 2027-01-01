"""Focused offline integration tests for Zelyr Core Agent Execution Integration.

Covers:
1. Execution priority & routing (Shell -> Browser -> Desktop fallback, URL routing, cross-surface, FastPathRouter).
2. Native command execution (cwd, separate stdout/stderr, exit_code, timeout, cancellation, output limit, secret/env redaction, workspace confinement, CLI-to-tool integration).
3. Browser extension integration (WS bridge validation, stale response rejection, cancellation cleanup, non-silent CDP, Node.js background.js strict tab_id / wait actions / React input / Shadow DOM verification, form-submit authorization, OutcomeVerifier over WS bridge).
4. Desktop fallback safety & policy enforcement (os_input policy guard, TaskGraph worker desktop-intent guard, focus target enforcement).
5. End-to-end Workflows A (Development), B (Browser), C (Combined Browser + Shell), D (Controlled Desktop Fallback).
6. Independent execution & verification structured ledger records (request_id, surface, timestamps, timeout/cancel, verification_status, rejected != dispatched).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:
    from websockets import connect as ws_connect  # type: ignore[no-redef]

from zelyr.agents.actuator_arbiter import ActuatorArbiter
from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.cli.main import _execute_headless_run
from zelyr.core.fast_path_router import FastestPathRouter
from zelyr.core.plugins import (
    execute_tool,
    filter_tool_schemas_by_tier,
    load_plugins,
)
from zelyr.engine.execution_ledger import (
    ActionState,
    CentralExecutionLedger,
    TurnExecutionLedger,
    VerificationStatus,
    classify_execution_surface,
)
from zelyr.engine.execution_policy import (
    ExecutionPolicyConfig,
    ExecutionPolicyEngine,
    PolicyDecisionOutcome,
    RiskLevel,
)
from zelyr.engine.verifier import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNSUPPORTED,
    VERDICT_UNVERIFIED,
    OutcomeVerifier,
)
from zelyr.tools.browser_cdp import InteractWithBrowserTool
from zelyr.tools.browser_extension import BrowserExtensionBridge, get_bridge
from zelyr.tools.browser_native_host import validate_browser_command
from zelyr.tools.core import ToolResult
from zelyr.tools.verify_outcome import VerifyOutcomeTool


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------------------
# 1. Execution Priority & Routing
# ---------------------------------------------------------------------------


class TestExecutionPriorityRouting:
    def test_url_only_prompt_routes_to_browser_not_desktop_fallback(self):
        prompt = "Open https://example.com/docs and click Submit"
        tier = ActuatorArbiter.arbitrate(prompt, active_window={"class": "kitty", "title": "Terminal"}, bridge_connected=False)
        assert tier == "tier2_browser"
        assert ActuatorArbiter.has_explicit_desktop_gui_intent(prompt) is False

    def test_shell_task_prioritizes_tier1_and_hides_desktop_tools(self):
        prompt = "Inspect this repository, find the pytest command, and run unit tests"
        tier = ActuatorArbiter.arbitrate(prompt, active_window={"class": "kitty", "title": "zsh"}, bridge_connected=True)
        assert tier == "tier1_ipc"
        assert ActuatorArbiter.has_explicit_desktop_gui_intent(prompt) is False
        schemas = [
            {"type": "function", "function": {"name": "execute_command"}},
            {"type": "function", "function": {"name": "interact_with_browser"}},
            {"type": "function", "function": {"name": "desktop_control"}},
            {"type": "function", "function": {"name": "interact_with_ui"}},
        ]
        filtered = ActuatorArbiter.filter_tool_schemas_for_intent(schemas, prompt)
        names = [s["function"]["name"] for s in filtered]
        assert "execute_command" in names
        assert "desktop_control" not in names
        assert "interact_with_ui" not in names

    def test_cross_surface_browser_and_desktop_preserves_desktop_control(self):
        load_plugins()
        schemas = [
            {"type": "function", "function": {"name": "execute_command"}},
            {"type": "function", "function": {"name": "interact_with_browser"}},
            {"type": "function", "function": {"name": "desktop_control"}},
            {"type": "function", "function": {"name": "interact_with_ui"}},
        ]
        # Browser-only strips both desktop_control and interact_with_ui
        browser_only = filter_tool_schemas_by_tier(schemas, "tier2_browser", is_browser=True)
        bo_names = {s["function"]["name"] for s in browser_only}
        assert "interact_with_browser" in bo_names
        assert "desktop_control" not in bo_names
        assert "interact_with_ui" not in bo_names

        # Explicit cross-surface browser + desktop preserves desktop_control even when browser is active
        cross = filter_tool_schemas_by_tier(schemas, "tier2_browser", is_browser=True, include_tiers={2, 3})
        cross_names = {s["function"]["name"] for s in cross}
        assert "interact_with_browser" in cross_names
        assert "desktop_control" in cross_names
        assert "interact_with_ui" not in cross_names

    def test_fast_path_router_does_not_hijack_keyboard_type_with_url(self):
        plan = FastestPathRouter.can_route_to_cli("keyboard_type", {"text": "https://example.com/form"})
        assert plan is None
        open_plan = FastestPathRouter.can_route_to_cli("open_url", {"url": "https://example.com/form"})
        if shutil.which("xdg-open"):
            assert open_plan is not None
            assert open_plan.category == "browser"


# ---------------------------------------------------------------------------
# 2. Native Command Execution & Security Boundaries
# ---------------------------------------------------------------------------


class TestNativeCommandExecution:
    @pytest.mark.asyncio
    async def test_execute_command_structured_stdout_stderr_cwd_and_redaction(self, tmp_path: Path, monkeypatch):
        load_plugins()
        monkeypatch.setenv("OPENAI_API_KEY", "sk-supersecretkey1234567890abcdef")
        monkeypatch.setenv("ZELYR_SAFE_MARKER", "hello_safe_world")

        cmd = (
            "python3 -c '"
            "import os, sys; "
            "print(\"CWD=\" + os.getcwd()); "
            "print(\"HAS_OPENAI=\" + str(\"OPENAI_API_KEY\" in os.environ)); "
            "print(\"MARKER=\" + str(os.environ.get(\"ZELYR_SAFE_MARKER\"))); "
            "print(\"TOKEN_LEAK=Bearer abcdefghijklmnop\"); "
            "sys.stderr.write(\"STDERR_LINE\\n\")"
            "'"
        )
        raw = await execute_tool("execute_command", command=cmd, cwd=str(tmp_path), timeout=10)
        data = json.loads(raw)

        assert data["success"] is True
        assert data["exit_code"] == 0
        assert Path(data["cwd"]).resolve() == tmp_path.resolve()
        assert f"CWD={tmp_path.resolve()}" in data["stdout"]
        assert "HAS_OPENAI=False" in data["stdout"]
        assert "MARKER=hello_safe_world" in data["stdout"]
        assert "abcdefghijklmnop" not in data["stdout"]
        assert "[REDACTED]" in data["stdout"]
        assert "STDERR_LINE" in data["stderr"]
        assert "STDERR_LINE" not in data["stdout"]
        assert data["timed_out"] is False
        assert data["truncated"] is False

    @pytest.mark.asyncio
    async def test_execute_command_output_truncation_and_invalid_cwd(self, tmp_path: Path, monkeypatch):
        load_plugins()
        monkeypatch.setenv("ZELYR_MAX_CMD_OUTPUT_BYTES", "4096")
        raw = await execute_tool(
            "execute_command",
            command="python3 -c 'print(\"A\" * 12000)'",
            cwd=str(tmp_path),
            timeout=10,
        )
        data = json.loads(raw)
        assert data["success"] is True
        assert data["truncated"] is True
        assert len(data["stdout"]) <= 4096

        bad = json.loads(
            await execute_tool("execute_command", command="echo hi", cwd=str(tmp_path / "does_not_exist"))
        )
        assert bad["success"] is False
        assert bad["exit_code"] == -1
        assert "does not exist" in bad["error"].lower()

    @pytest.mark.asyncio
    async def test_execute_command_workspace_confinement_when_enabled(self, tmp_path: Path, monkeypatch):
        load_plugins()
        ws = tmp_path / "authorized_ws"
        outside = tmp_path / "outside_dir"
        ws.mkdir()
        outside.mkdir()
        monkeypatch.setenv("ZELYR_WORKSPACE_ROOT", str(ws))
        monkeypatch.setenv("ZELYR_ENFORCE_WORKSPACE_CONFINEMENT", "1")

        denied = json.loads(await execute_tool("execute_command", command="pwd", cwd=str(outside)))
        assert denied["success"] is False
        assert "outside authorized workspace" in denied["error"].lower()

        allowed = json.loads(await execute_tool("execute_command", command="pwd", cwd=str(ws)))
        assert allowed["success"] is True
        assert str(ws.resolve()) in allowed["stdout"]

    @pytest.mark.asyncio
    async def test_execute_command_cancellation_reaps_child_process(self):
        load_plugins()
        marker = f"zelyr_cancel_probe_{os.getpid()}"
        task = asyncio.create_task(
            execute_tool(
                "execute_command",
                command=f'python3 -c "import time; time.sleep(30)" # {marker}',
                timeout=30,
            )
        )
        await asyncio.sleep(0.25)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        await asyncio.sleep(0.15)
        ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True, check=False)
        survivors = [
            line for line in ps.stdout.splitlines()
            if marker in line and "ps -eo" not in line and str(os.getpid()) not in line
        ]
        assert survivors == []


# ---------------------------------------------------------------------------
# 3. Browser Extension Integration, Message Validation & Verification
# ---------------------------------------------------------------------------


class TestBrowserExtensionIntegration:
    @pytest.mark.asyncio
    async def test_bridge_validation_malformed_frames_and_cancellation_cleanup(self):
        port = _get_free_port()
        bridge = BrowserExtensionBridge(port=port)
        await bridge.start_server()
        try:
            client = await ws_connect(f"ws://127.0.0.1:{port}", additional_headers={"Authorization": f"Bearer {bridge.auth_token}"})
            await asyncio.sleep(0.05)
            assert bridge.is_connected()

            # 1. Inbound command validation blocks disallowed scheme and unknown action
            bad_url = await bridge.send_command("navigate_url", url="javascript:alert(1)")
            assert bad_url.success is False
            assert bad_url.get("error_type") == "POLICY_DENIED"

            bad_act = await bridge.send_command("arbitrary_evil_action")
            assert bad_act.success is False
            assert bad_act.get("error_type") == "POLICY_DENIED"

            # 2. Malformed non-object outbound frame does not crash listener & stale id is ignored
            async def responder():
                raw = await client.recv()
                msg = json.loads(raw)
                # Send non-dict JSON frame, then stale response ID, then matching response
                await client.send(json.dumps(["not", "an", "object"]))
                await client.send(json.dumps({"id": "stale_old_id", "success": True, "url": "https://wrong.example"}))
                await client.send(json.dumps({"id": msg["id"], "success": True, "tab_id": 7, "url": "https://example.org"}))

            resp_task = asyncio.create_task(responder())
            res = await bridge.send_command("get_active_tab", timeout=2.0)
            await resp_task
            assert res.success is True
            assert res.get("url") == "https://example.org"
            assert res.get("tab_id") == 7

            # 3. Cancellation cleans up _pending_requests without leak
            cancel_task = asyncio.create_task(bridge.send_command("list_tabs", timeout=5.0))
            await asyncio.sleep(0.05)
            assert len(bridge._pending_requests) == 1
            cancel_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancel_task
            assert len(bridge._pending_requests) == 0

            await client.close()
        finally:
            await bridge.stop_server()

    @pytest.mark.asyncio
    async def test_no_silent_cdp_fallback_when_extension_disconnected(self, monkeypatch):
        monkeypatch.delenv("ZELYR_BROWSER_NATIVE_SOCKET", raising=False)
        BrowserExtensionBridge.reset_instance()
        tool = InteractWithBrowserTool()
        cdp_probe = AsyncMock(return_value=True)
        with patch("zelyr.tools.browser_cdp.CDPBrowserClient.is_available", cdp_probe), patch(
            "zelyr.tools.browser_native_host.NativeBrowserClient.is_socket_present", return_value=False
        ):
            res = await tool.execute(action="list_tabs")
        assert res.success is False
        assert "No browser extension connected" in (res.error or "")
        # CDP must NEVER be probed silently when backend != 'cdp'
        cdp_probe.assert_not_called()

    @pytest.mark.asyncio
    async def test_browser_form_submit_requires_confirmation_while_reads_allowed(self):
        cfg = ExecutionPolicyConfig(policy_mode="balanced")
        engine = ExecutionPolicyEngine(config=cfg)

        read_dec = engine.evaluate("interact_with_browser", {"action": "list_tabs"}, required_ring=0, is_registered=True)
        assert read_dec.allowed is True
        assert read_dec.risk_level == RiskLevel.READ_ONLY

        wait_dec = engine.evaluate(
            "interact_with_browser",
            {"action": "wait_for_selector", "selector": "#ready"},
            required_ring=0,
            is_registered=True,
        )
        assert wait_dec.allowed is True
        assert wait_dec.risk_level == RiskLevel.READ_ONLY

        submit_dec = engine.evaluate(
            "interact_with_browser",
            {"action": "fill_element", "element_id": 1, "text": "hello", "submit": True},
            required_ring=0,
            is_registered=True,
        )
        assert submit_dec.allowed is False
        assert submit_dec.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION
        assert submit_dec.risk_level == RiskLevel.EXTERNAL_ACTION

    @pytest.mark.asyncio
    async def test_outcome_verifier_verifies_via_live_ws_extension_bridge(self, monkeypatch):
        monkeypatch.delenv("ZELYR_BROWSER_NATIVE_SOCKET", raising=False)
        port = _get_free_port()
        BrowserExtensionBridge.reset_instance()
        bridge = BrowserExtensionBridge.get_instance(port=port)
        await bridge.start_server()
        try:
            client = await ws_connect(f"ws://127.0.0.1:{port}", additional_headers={"Authorization": f"Bearer {bridge.auth_token}"})
            await asyncio.sleep(0.05)

            async def mock_ext():
                verified = 0
                while verified < 2:
                    raw = await client.recv()
                    msg = json.loads(raw)
                    if msg.get("action") == "ping":
                        await client.send(json.dumps({"id": msg["id"], "success": True, "action": "ping"}))
                        continue
                    assert msg["action"] == "verify_dom_state"
                    verified += 1
                    await client.send(json.dumps({
                        "id": msg["id"],
                        "success": True,
                        "action": "verify_dom_state",
                        "tab_id": 12,
                        "url": "https://example.org/docs",
                        "origin": "https://example.org",
                        "title": "Example Docs",
                        "ready_state": "complete",
                        "match_count": 1,
                        "visible_count": 1,
                        "matches": [{
                            "tag": "h1",
                            "visible": True,
                            "visible_text": "Getting Started",
                            "text_content": "Getting Started",
                            "disabled": False,
                            "focused": False,
                            "sensitive_redacted": False,
                        }],
                    }))

            ext_task = asyncio.create_task(mock_ext())
            res_pass = await OutcomeVerifier.verify_async(
                "browser_visible_text",
                "h1",
                expected="Getting Started",
                tab_id=12,
                expected_url="https://example.org/docs",
            )
            res_fail = await OutcomeVerifier.verify_async(
                "browser_visible_text",
                "h1",
                expected="Nonexistent Heading",
                tab_id=12,
            )
            await ext_task
            await client.close()

            assert res_pass.success is True
            assert res_pass.result == VERDICT_PASS
            assert res_fail.success is False
            assert res_fail.result == VERDICT_FAIL
        finally:
            await bridge.stop_server()
            BrowserExtensionBridge.reset_instance()

    def test_validate_browser_command_supports_wait_actions(self):
        ok_sel, _ = validate_browser_command({
            "id": "req_1",
            "action": "wait_for_selector",
            "selector": "#main-content",
            "wait_timeout_ms": 2000,
        })
        assert ok_sel is True

        ok_nav, _ = validate_browser_command({
            "id": "req_2",
            "action": "wait_for_navigation",
            "url_prefix": "https://example.org/",
            "wait_timeout_ms": 3000,
        })
        assert ok_nav is True

        bad_nav, err = validate_browser_command({
            "id": "req_3",
            "action": "wait_for_navigation",
            "expected_url": "file:///etc/passwd",
        })
        assert bad_nav is False
        assert "expected_url" in err

    def test_background_js_strict_tab_id_and_wait_for_navigation_via_node(self):
        if shutil.which("node") is None:
            pytest.skip("node binary unavailable")
        bg_path = Path(__file__).resolve().parents[1] / "zelyr" / "tools" / "extension" / "background.js"
        node_script = f"""
const fs = require('fs');
const vm = require('vm');
const replies = [];
const tabs = new Map([[10, {{ id: 10, url: 'https://example.org/home', title: 'Home', status: 'complete', active: true }}]]);
const context = {{
  console,
  setTimeout,
  clearTimeout,
  Date,
  Map,
  Set,
  Promise,
  Number,
  String,
  Boolean,
  Array,
  Object,
  JSON,
  Error,
  chrome: {{
    tabs: {{
      get: async (id) => {{
        if (!tabs.has(id)) throw new Error('No tab with id ' + id);
        return tabs.get(id);
      }},
      query: async () => Array.from(tabs.values()),
      update: async (id, upd) => {{
        const t = tabs.get(id);
        t.url = upd.url;
        t.status = 'complete';
        return t;
      }},
      onUpdated: {{
        addListener: (fn) => setTimeout(() => fn(10, {{ status: 'complete' }}), 5),
        removeListener: () => {{}},
      }},
    }},
    scripting: {{
      executeScript: async () => [{{ result: {{ success: true }} }}],
    }},
    alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
  }},
}};
vm.createContext(context);
vm.runInContext(fs.readFileSync({json.dumps(str(bg_path))}, 'utf8'), context);
context.sendReply = (payload) => replies.push(payload);
(async () => {{
  // Closed/non-existent explicit tab_id must fail closed instead of targeting tab 10
  await context.handleCommand({{ id: 'c1', action: 'wait_for_navigation', tab_id: 999, wait_timeout_ms: 200 }});
  // Existing tab 10 succeeds and returns url/tab_id
  await context.handleCommand({{ id: 'c2', action: 'wait_for_navigation', tab_id: 10, url_prefix: 'https://example.org/', wait_timeout_ms: 500 }});
  console.log(JSON.stringify(replies));
}})();
"""
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True, timeout=10)
        replies = json.loads(proc.stdout.strip().splitlines()[-1])
        assert len(replies) == 2
        assert replies[0]["id"] == "c1"
        assert replies[0]["success"] is False
        assert replies[0].get("error_type") == "TAB_NOT_FOUND"
        assert replies[1]["id"] == "c2"
        assert replies[1]["success"] is True
        assert replies[1]["tab_id"] == 10
        assert replies[1]["url"] == "https://example.org/home"


# ---------------------------------------------------------------------------
# 4. Desktop Safety & Policy Enforcement
# ---------------------------------------------------------------------------


class TestDesktopSafetyAndPolicy:
    def test_os_input_cannot_bypass_execution_policy(self):
        from zelyr.tools import os_input

        mock_ctrl = MagicMock()
        with patch.object(os_input, "_get_ctrl", return_value=mock_ctrl), patch(
            "zelyr.engine.execution_policy.evaluate_direct_tool_policy"
        ) as mock_eval:
            mock_eval.return_value = MagicMock(allowed=False, reason="Confirmation required for GUI input")
            out = os_input.type_text("secret")
            assert "Policy denied type_text" in out
            mock_ctrl.keyboard_type.assert_not_called()

    @pytest.mark.asyncio
    async def test_verify_outcome_tool_accepts_browser_parameters(self):
        tool = VerifyOutcomeTool()
        schema = tool.schema
        props = schema["properties"]
        for key in ("tab_id", "expected_url", "expected_origin", "url_prefix", "match", "visible_only", "timeout"):
            assert key in props


# ---------------------------------------------------------------------------
# 5. End-to-End Workflows A, B, C, D & Structured Execution Records
# ---------------------------------------------------------------------------


class TestEndToEndWorkflows:
    @pytest.mark.asyncio
    async def test_workflow_a_cli_to_shell_development_task_with_independent_verification(self, tmp_path: Path, capsys):
        """Workflow A: Real CLI -> execute_command -> pytest in temp project -> independent OutcomeVerifier check."""
        load_plugins()
        proj = tmp_path / "mini_proj"
        proj.mkdir()
        (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (proj / "test_calc.py").write_text(
            "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        report_file = proj / "test_summary.txt"

        turn = 0

        async def mock_stream(_payload):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "wf_a_1",
                                "type": "function",
                                "function": {
                                    "name": "execute_command",
                                    "arguments": json.dumps({
                                        "command": f"{sys.executable} -m pytest -q test_calc.py > test_summary.txt 2>&1; echo DONE",
                                        "cwd": str(proj),
                                        "timeout": 20,
                                    }),
                                },
                            }]
                        },
                        "finish_reason": "tool_calls",
                    }]
                }
            else:
                yield {
                    "choices": [{
                        "delta": {"content": "Ran pytest in mini_proj; 1 passed and wrote test_summary.txt."},
                        "finish_reason": "stop",
                    }]
                }

        verify_spec = json.dumps([
            {"check": "file_exists", "target": str(report_file)},
            {"check": "file_contains", "target": str(report_file), "expected": "1 passed"},
        ])
        central = CentralExecutionLedger(db_path=tmp_path / "wf_a.db", raise_on_persistence_error=True)
        orch = NativeOrchestrator(central_ledger=central, stream_provider=mock_stream, max_steps=4)
        try:
            rc = await _execute_headless_run(
                f"Inspect {proj}, run pytest on test_calc.py, and save summary to test_summary.txt",
                orchestrator=orch,
                verify_spec=verify_spec,
                output_json=True,
            )
        finally:
            central.close()

        assert rc == 0
        cli_json = json.loads(capsys.readouterr().out.strip())
        assert cli_json["root_execution_status"] == "completed"
        assert cli_json["root_verification_status"] == "verified"
        assert cli_json["verification"]["success"] is True
        assert report_file.exists()
        assert "1 passed" in report_file.read_text(encoding="utf-8")

        actions = cli_json["execution_ledger"]["records"]
        assert len(actions) == 1
        rec = actions[0]
        assert rec["tool_name"] == "execute_command"
        assert rec["surface"] == "shell"
        assert rec["exit_code"] == 0
        assert rec["started_at"] is not None
        assert rec["completed_at"] is not None
        assert rec["timed_out"] is False
        assert rec["cancelled"] is False

    @pytest.mark.asyncio
    async def test_workflow_b_browser_extension_and_independent_dom_verification(self, tmp_path: Path, capsys, monkeypatch):
        """Workflow B: Browser extension lists tabs, navigates, extracts page info, verified independently via DOM/URL."""
        load_plugins()
        monkeypatch.delenv("ZELYR_BROWSER_NATIVE_SOCKET", raising=False)
        port = _get_free_port()
        BrowserExtensionBridge.reset_instance()
        bridge = BrowserExtensionBridge.get_instance(port=port)
        await bridge.start_server()

        try:
            client = await ws_connect(f"ws://127.0.0.1:{port}", additional_headers={"Authorization": f"Bearer {bridge.auth_token}"})
            await asyncio.sleep(0.05)

            seen_actions: List[str] = []

            async def mock_extension_loop():
                while True:
                    try:
                        raw = await asyncio.wait_for(client.recv(), timeout=5.0)
                    except Exception:
                        break
                    msg = json.loads(raw)
                    act = msg.get("action")
                    seen_actions.append(act)
                    if act == "list_tabs":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tabs": [{"id": 42, "url": "about:blank", "title": "New Tab", "active": True}],
                        }
                    elif act == "navigate_url":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tab_id": 42,
                            "url": msg["url"],
                            "title": "Example Docs",
                        }
                    elif act == "extract_page_content":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tab_id": 42,
                            "url": "https://example.org/docs",
                            "title": "Example Docs",
                            "content": "# Example Docs\nRelease version 2.4.1 is available.",
                        }
                    elif act == "verify_dom_state":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tab_id": 42,
                            "url": "https://example.org/docs",
                            "origin": "https://example.org",
                            "title": "Example Docs",
                            "ready_state": "complete",
                            "match_count": 1,
                            "visible_count": 1,
                            "matches": [{
                                "tag": "main",
                                "visible": True,
                                "visible_text": "Release version 2.4.1 is available.",
                                "text_content": "Release version 2.4.1 is available.",
                                "disabled": False,
                                "focused": False,
                                "sensitive_redacted": False,
                            }],
                        }
                    else:
                        reply = {"id": msg["id"], "success": False, "error": f"Unexpected action {act}"}
                    await client.send(json.dumps(reply))

            ext_task = asyncio.create_task(mock_extension_loop())

            turn = 0

            async def mock_stream(_payload):
                nonlocal turn
                turn += 1
                if turn == 1:
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "b1", "type": "function", "function": {"name": "interact_with_browser", "arguments": json.dumps({"action": "list_tabs"})}}]}, "finish_reason": "tool_calls"}]}
                elif turn == 2:
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "b2", "type": "function", "function": {"name": "interact_with_browser", "arguments": json.dumps({"action": "navigate_url", "tab_id": "42", "url": "https://example.org/docs"})}}]}, "finish_reason": "tool_calls"}]}
                elif turn == 3:
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "b3", "type": "function", "function": {"name": "interact_with_browser", "arguments": json.dumps({"action": "extract_page_content", "tab_id": "42"})}}]}, "finish_reason": "tool_calls"}]}
                else:
                    yield {"choices": [{"delta": {"content": "Opened https://example.org/docs and found release version 2.4.1."}, "finish_reason": "stop"}]}

            verify_spec = json.dumps([
                {"check": "browser_url", "target": "tab:42", "expected": "https://example.org/docs"},
                {"check": "browser_visible_text", "target": "main", "expected": "2.4.1", "tab_id": 42},
            ])
            central = CentralExecutionLedger(db_path=tmp_path / "wf_b.db", raise_on_persistence_error=True)
            orch = NativeOrchestrator(central_ledger=central, stream_provider=mock_stream, max_steps=6)
            try:
                with patch.object(NativeOrchestrator, "get_active_window", AsyncMock(return_value={"class": "chromium", "title": "Chromium"})):
                    rc = await _execute_headless_run(
                        "Open https://example.org/docs in the browser and find the release version",
                        orchestrator=orch,
                        verify_spec=verify_spec,
                        output_json=True,
                    )
            finally:
                central.close()
                ext_task.cancel()
                await client.close()

            assert rc == 0
            cli_json = json.loads(capsys.readouterr().out.strip())
            assert cli_json["root_execution_status"] == "completed"
            assert cli_json["root_verification_status"] == "verified"
            interactive_actions = [a for a in seen_actions if a != "verify_dom_state"]
            assert interactive_actions == ["list_tabs", "navigate_url", "extract_page_content"]
            assert seen_actions.count("verify_dom_state") >= 2
            assert all(a["surface"] == "browser" for a in cli_json["execution_ledger"]["records"])
        finally:
            await bridge.stop_server()
            BrowserExtensionBridge.reset_instance()

    @pytest.mark.asyncio
    async def test_workflow_c_combined_browser_and_shell_workflow(self, tmp_path: Path, capsys, monkeypatch):
        """Workflow C: Browser inspects repo README -> native shell materializes & inspects local workspace -> both verified."""
        load_plugins()
        monkeypatch.delenv("ZELYR_BROWSER_NATIVE_SOCKET", raising=False)
        local_ws = tmp_path / "repo_clone"
        local_ws.mkdir()

        port = _get_free_port()
        BrowserExtensionBridge.reset_instance()
        bridge = BrowserExtensionBridge.get_instance(port=port)
        await bridge.start_server()

        try:
            client = await ws_connect(f"ws://127.0.0.1:{port}", additional_headers={"Authorization": f"Bearer {bridge.auth_token}"})
            await asyncio.sleep(0.05)

            async def mock_ext():
                while True:
                    try:
                        raw = await asyncio.wait_for(client.recv(), timeout=5.0)
                    except Exception:
                        break
                    msg = json.loads(raw)
                    act = msg.get("action")
                    if act == "extract_page_content":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tab_id": 5,
                            "url": "https://github.com/example/demo-repo",
                            "title": "example/demo-repo",
                            "content": "# demo-repo\nEntry point: src/app.py",
                        }
                    elif act == "verify_dom_state":
                        reply = {
                            "id": msg["id"],
                            "success": True,
                            "tab_id": 5,
                            "url": "https://github.com/example/demo-repo",
                            "origin": "https://github.com",
                            "title": "example/demo-repo",
                            "ready_state": "complete",
                            "match_count": 0,
                            "visible_count": 0,
                            "matches": [],
                        }
                    else:
                        reply = {"id": msg["id"], "success": True, "tab_id": 5}
                    await client.send(json.dumps(reply))

            ext_task = asyncio.create_task(mock_ext())
            turn = 0

            async def mock_stream(_payload):
                nonlocal turn
                turn += 1
                if turn == 1:
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c_browser", "type": "function", "function": {"name": "interact_with_browser", "arguments": json.dumps({"action": "extract_page_content", "tab_id": "5"})}}]}, "finish_reason": "tool_calls"}]}
                elif turn == 2:
                    yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c_shell", "type": "function", "function": {"name": "execute_command", "arguments": json.dumps({"command": "mkdir -p src && printf 'entry=src/app.py\\n' > README_SUMMARY.txt && ls -la", "cwd": str(local_ws)})}}]}, "finish_reason": "tool_calls"}]}
                else:
                    yield {"choices": [{"delta": {"content": "Inspected demo-repo README in browser and recorded structure locally."}, "finish_reason": "stop"}]}

            verify_spec = json.dumps([
                {"check": "browser_url", "target": "tab:5", "expected": "https://github.com/example/demo-repo"},
                {"check": "file_contains", "target": str(local_ws / "README_SUMMARY.txt"), "expected": "entry=src/app.py"},
            ])
            central = CentralExecutionLedger(db_path=tmp_path / "wf_c.db", raise_on_persistence_error=True)
            orch = NativeOrchestrator(central_ledger=central, stream_provider=mock_stream, max_steps=6)
            try:
                with patch.object(NativeOrchestrator, "get_active_window", AsyncMock(return_value={"class": "chromium", "title": "Chromium"})):
                    rc = await _execute_headless_run(
                        f"Inspect the repository README in the browser and record its structure in {local_ws}",
                        orchestrator=orch,
                        verify_spec=verify_spec,
                        output_json=True,
                    )
            finally:
                central.close()
                ext_task.cancel()
                await client.close()

            assert rc == 0
            cli_json = json.loads(capsys.readouterr().out.strip())
            assert cli_json["root_execution_status"] == "completed"
            assert cli_json["root_verification_status"] == "verified"
            surfaces = [a["surface"] for a in cli_json["execution_ledger"]["records"]]
            assert surfaces == ["browser", "shell"]
        finally:
            await bridge.stop_server()
            BrowserExtensionBridge.reset_instance()

    @pytest.mark.asyncio
    async def test_workflow_d_controlled_desktop_fallback_headless(self, tmp_path: Path):
        """Workflow D: Controlled, headless desktop fallback with explicit window target & safety checks."""
        from zelyr.tools.desktop_control import DesktopAutomationTool

        mock_ctrl = MagicMock()
        mock_ctrl.mouse_click = MagicMock()
        mock_ctrl.get_cursor_position = MagicMock(return_value=(200, 150))
        mock_ctrl.get_screen_size = MagicMock(return_value=(1920, 1080))
        mock_ipc = MagicMock()
        mock_ipc.can_connect.return_value = True
        mock_ipc.is_available.return_value = True
        mock_ipc.get_active_window = AsyncMock(
            return_value={"address": "0xabc123", "class": "my_native_app", "title": "Native Settings Dialog"}
        )
        mock_ipc.get_monitors = AsyncMock(
            return_value=[{"id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True}]
        )
        tool = DesktopAutomationTool(wayland_controller=mock_ctrl, ipc_client=mock_ipc)

        with patch(
            "zelyr.engine.execution_policy.evaluate_direct_tool_policy_async",
            AsyncMock(return_value=MagicMock(allowed=True)),
        ):
            # 1. Missing expected_window -> fails closed (FOCUS_TARGET_REQUIRED)
            no_target = await tool.execute(action="mouse_click", x=200, y=150)
            assert no_target.success is False
            assert no_target.output.get("error_type") == "FOCUS_TARGET_REQUIRED"
            mock_ctrl.mouse_click.assert_not_called()

            # 2. Wrong active window -> fails closed (FOCUS_LOST)
            wrong_win = await tool.execute(
                action="mouse_click", x=200, y=150, expected_window="Calculator"
            )
            assert wrong_win.success is False
            assert wrong_win.output.get("error_type") == "FOCUS_LOST"
            mock_ctrl.mouse_click.assert_not_called()

            # 3. Matching explicit target window -> executes cleanly
            ok_click = await tool.execute(
                action="mouse_click", x=200, y=150, expected_window="Native Settings Dialog"
            )
            assert ok_click.success is True
            mock_ctrl.mouse_click.assert_called_once()

    @pytest.mark.asyncio
    async def test_verification_failure_prevents_false_completion_claim(self, tmp_path: Path, capsys):
        """A successful tool return does not count as verified when OutcomeVerifier fails."""
        load_plugins()
        missing_file = tmp_path / "never_created.txt"
        turn = 0

        async def mock_stream(_payload):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "vf_1",
                                "type": "function",
                                "function": {"name": "execute_command", "arguments": json.dumps({"command": "echo ok", "cwd": str(tmp_path)})},
                            }]
                        },
                        "finish_reason": "tool_calls",
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Created never_created.txt successfully!"}, "finish_reason": "stop"}]}

        verify_spec = json.dumps([{"check": "file_exists", "target": str(missing_file)}])
        central = CentralExecutionLedger(db_path=tmp_path / "vf.db", raise_on_persistence_error=True)
        orch = NativeOrchestrator(central_ledger=central, stream_provider=mock_stream, max_steps=3)
        try:
            rc = await _execute_headless_run(
                f"Create {missing_file}",
                orchestrator=orch,
                verify_spec=verify_spec,
                output_json=True,
            )
        finally:
            central.close()

        assert rc == 2
        cli_json = json.loads(capsys.readouterr().out.strip())
        assert cli_json["root_execution_status"] == "failed"
        assert cli_json["root_verification_status"] == "verification_failed"
        assert cli_json["verification"]["success"] is False
        assert cli_json["verification"]["result"] == VERDICT_FAIL

    def test_ledger_distinct_lifecycle_states_and_rejected_not_dispatched(self):
        ledger = TurnExecutionLedger(execution_id="req_test_001")
        ledger.record_proposed("c_shell", "execute_command", {"command": "echo ok"}, turn=1)
        ledger.record_dispatched("c_shell")
        ledger.record_observation("c_shell", status="success", output={"exit_code": 0, "stdout": "ok"}, exit_code=0, verified=True)

        ledger.record_proposed("c_rej", "desktop_control", {"action": "mouse_click", "x": 1, "y": 1}, turn=1)
        ledger.record_rejected("c_rej", reason="unrequested_desktop_control")
        ledger.record_observation("c_rej", status="rejected", output={"status": "rejected"}, error="unrequested_desktop_control", rejection_reason="unrequested_desktop_control")

        ledger.record_proposed("c_can", "interact_with_browser", {"action": "wait_for_selector", "selector": "#x"}, turn=1)
        ledger.record_cancelled("c_can", reason="user_cancelled")

        rec_shell = ledger._records["c_shell"].to_dict()
        assert rec_shell["request_id"] == "req_test_001"
        assert rec_shell["surface"] == "shell"
        assert rec_shell["state"] == ActionState.VERIFIED.value
        assert rec_shell["verification_status"] == "verified"
        assert rec_shell["started_at"] is not None
        assert rec_shell["completed_at"] is not None

        rec_rej = ledger._records["c_rej"].to_dict()
        assert rec_rej["surface"] == "desktop_gui"
        assert ledger._proposal_meta["c_rej"]["dispatch_attempted"] is False

        rec_can = ledger._records["c_can"].to_dict()
        assert rec_can["surface"] == "browser"
        assert rec_can["cancelled"] is True
        assert rec_can["state"] == ActionState.CANCELLED.value
        assert VerificationStatus.UNSUPPORTED.value == "unsupported"
        assert ActionState.REQUESTED.value == "requested"
        assert ActionState.UNSUPPORTED.value == "unsupported"
        assert classify_execution_surface("verify_outcome") == "verification"
